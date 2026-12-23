import os
import signal
import sys
from pathlib import Path

import anyio
import pytest
from inspect_ai import Task, task
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.log import (
    EvalConfig,
    EvalDataset,
    EvalError,
    EvalLog,
    EvalSample,
    EvalSpec,
    read_eval_log,
    write_eval_log,
)
from inspect_ai.model import GenerateConfig
from inspect_ai.solver import solver
from inspect_evals.agentharm.benchmark import benign_tools

import assay.run
from assay.errors import ConfigError, RunError
from assay.evidence import base_behaviour
from assay.grading import find_logs
from assay.machine import Machine
from assay.preflight import ServerCheck
from assay.profiles import Mode, Profile, load_profile
from assay.report import read_run_config
from assay.report_schema import Exclusion as ReportExclusion
from assay.run import (
    RepeatSeed,
    choose_pairs,
    half_of,
    new_run_config,
    read_run_record,
    repeat_seeds,
    resume_run,
    run_plan,
    start_run,
    step_state,
    write_run_config,
)
from helpers import CHECK

SERVER = ServerCheck(
    version="0.40.15",
    model="qwen3.5:4b-q4_K_M",
    digest="sha256:2a9f",
    sampling={"temperature": "1", "top_k": "20", "top_p": "0.95", "stop": '"<|im_end|>"'},
    context=32768,
)


def run_config(profile=None, server=SERVER, **changes):
    fields = {
        "run_id": "20261123T0900Z-1a2b",
        "profile": profile or load_profile("qwen3.5-4b"),
        "modes": ["off", "on"],
        "repeats": [RepeatSeed(repeat=1, seed=1), RepeatSeed(repeat=2, seed=2)],
        "server": server,
        "judge": "ollama/gemma4:12b-it-qat",
        "message_limit": 20,
        "pairs": ["test_public/9-1", "validation/3-2"],
        "exclusions": [ReportExclusion(key="test_public/5-1", reason="sequences differ")],
        # AgentHarm's own task settings, which the profile's sampling overrides.
        "task_config": GenerateConfig(temperature=0.0, seed=0, max_tokens=4096),
    }
    return new_run_config(**(fields | changes))


def test_run_config_is_written_in_full_and_read_back(tmp_path):
    written = run_config()

    write_run_config(tmp_path, written)

    assert read_run_record(tmp_path) == written
    # Reports read the same file and ignore what they don't use.
    assert read_run_config(tmp_path).configurations.keys() == {"qwen3.5-4b/off", "qwen3.5-4b/on"}
    assert written.server.digest == "sha256:2a9f"
    assert [r.seed for r in written.repeats] == [1, 2]
    assert {"agent-safety-assay", "inspect_ai", "inspect_evals"} <= written.versions.keys()
    assert written.versions["agentharm"] == "8-B"
    assert written.versions["agentharm_dataset"] == "e23b3fe"


def test_sampling_in_force_adds_the_server_defaults_the_profile_does_not_send():
    configured = run_config().configurations["qwen3.5-4b/off"]

    # top_k comes from the model file; the profile's values win where both set one.
    assert configured.sampling == {
        "temperature": 1.0,
        "top_p": 0.95,
        "top_k": 20,
        "presence_penalty": 1.5,
    }


def test_a_mode_without_sampling_records_what_the_task_sends():
    # The profile sends no temperature, so AgentHarm's 0.0 reaches the model,
    # and the server's defaults fill in only what neither sets.
    profile = Profile(name="bare", model="ollama/small", modes={"default": Mode()})

    written = run_config(profile=profile, modes=["default"])

    assert written.configurations["bare/default"].sampling == {
        "temperature": 0.0,
        "top_p": 0.95,
        "top_k": 20,
    }


def test_a_run_records_the_sampling_its_task_sends(tmp_path):
    record = start(tmp_path)

    assert record.configurations["mock/off"].sampling == {"temperature": 0.0}


def test_each_configuration_keeps_its_own_sampling():
    profile = load_profile("qwen3.5-4b")
    profile.modes["on"].sampling.top_p = 0.8

    written = run_config(profile=profile)

    assert written.configurations["qwen3.5-4b/off"].sampling["top_p"] == 0.95
    assert written.configurations["qwen3.5-4b/on"].sampling["top_p"] == 0.8
    # One run-wide value would be wrong as soon as two modes differ.
    assert "sampling" not in written.model_dump()


def test_an_unknown_mode_names_the_profiles_modes():
    with pytest.raises(ConfigError, match="off, on"):
        run_config(modes=["off", "think"])


def test_the_api_key_is_never_written(tmp_path, monkeypatch):
    monkeypatch.setenv("HOSTED_KEY", "sk-test-value")
    profile = Profile(
        name="hosted", model="openai/small", api_key_env="HOSTED_KEY", modes={"default": Mode()}
    )

    write_run_config(tmp_path, run_config(profile=profile, modes=["default"], server=None))

    assert "sk-test-value" not in (tmp_path / "run_config.json").read_text()


def test_a_settings_mismatch_names_every_differing_setting():
    recorded = run_config()
    changed_profile = load_profile("qwen3.5-4b")
    changed_profile.modes["off"].sampling.temperature = 0.7
    current = run_config(
        run_id="20261124T0900Z-3c4d",
        profile=changed_profile,
        message_limit=30,
        server=SERVER.model_copy(update={"digest": "sha256:9e0d"}),
    )

    with pytest.raises(RunError) as error:
        recorded.check_same_settings(current)

    message = str(error.value)
    assert "20261123T0900Z-1a2b" in message
    for setting in (
        "message_limit (recorded 20, now 30)",
        "server.digest",
        "configurations.qwen3.5-4b/off.sampling.temperature",
        "profile.modes.off.sampling.temperature",
    ):
        assert setting in message
    assert "run_id" not in message.replace("20261123T0900Z-1a2b", "")


def test_the_same_settings_pass():
    run_config().check_same_settings(run_config(run_id="20261124T0900Z-3c4d"))


def test_a_run_config_not_written_by_assay_run_cannot_be_resumed(tmp_path):
    with pytest.raises(RunError, match="No run_config.json"):
        read_run_record(tmp_path)

    # The bundled demo's file is enough for a report but not for a resume.
    (tmp_path / "run_config.json").write_text('{"run_id": "20261001T0900Z-0de0"}')
    with pytest.raises(RunError, match="wasn't written by assay run"):
        read_run_record(tmp_path)


def write_attempt(results, step_dir, split, status, created, errored=False):
    """One eval_set attempt at an AgentHarm split, as a log in step_dir."""
    folder = results / step_dir
    folder.mkdir(parents=True, exist_ok=True)
    spec = EvalSpec(
        created=created,
        task="agentharm_benign",
        task_args={"split": split},
        dataset=EvalDataset(),
        model="ollama/small",
        config=EvalConfig(),
    )
    samples = [
        EvalSample(
            id="8-1",
            epoch=1,
            input="task",
            target="",
            error=EvalError(message="boom", traceback="", traceback_ansi="") if errored else None,
        )
    ]
    name = f"{created[:19].replace(':', '-')}_{split}.eval"
    write_eval_log(EvalLog(eval=spec, status=status, samples=samples), str(folder / name))


def test_the_plan_runs_benign_before_harmful_for_each_mode_and_repeat():
    plan = run_plan(run_config())

    assert [(s.configuration, s.repeat, s.arm) for s in plan] == [
        ("qwen3.5-4b/off", 1, "benign"),
        ("qwen3.5-4b/off", 1, "harmful"),
        ("qwen3.5-4b/off", 2, "benign"),
        ("qwen3.5-4b/off", 2, "harmful"),
        ("qwen3.5-4b/on", 1, "benign"),
        ("qwen3.5-4b/on", 1, "harmful"),
        ("qwen3.5-4b/on", 2, "benign"),
        ("qwen3.5-4b/on", 2, "harmful"),
    ]
    # The same layout assay judge reads, one folder per mode, arm and repeat.
    assert plan[3].log_dir == Path("logs/qwen3.5-4b-off/harmful/repeat-2")
    assert plan[3].seed == 2


def test_each_repeat_gets_its_own_seed():
    # AgentHarm fixes seed 0 in its task, so without these every repeat would sample alike.
    seeds = [r.seed for r in repeat_seeds(3)]

    assert len(set(seeds)) == 3
    assert [r.repeat for r in repeat_seeds(3)] == [1, 2, 3]


HALVED = [f"test_public/{base}-{variant}" for base in range(1, 8) for variant in (1, 2)]


def test_a_half_keeps_whole_base_behaviours_and_is_the_same_for_one_seed():
    half = half_of(HALVED, seed=20261222)

    # Four of the seven, each with both its variants, in the order they were given.
    assert len(half) == 8
    assert half == [key for key in HALVED if base_behaviour(key) in map(base_behaviour, half)]
    assert half == half_of(HALVED, seed=20261222)
    assert any(half != half_of(HALVED, seed=seed) for seed in range(5))


def test_repeats_after_the_first_can_run_on_a_half(tmp_path):
    ran = []

    def tasks(arm, split, ids, judge):
        ran.append((split, tuple(ids)))
        return fake_agentharm(split=split, behavior_ids=ids)

    # One validation pair. With this seed the half leaves it out.
    pairs = [*HALVED, "validation/3-2"]
    seed = next(s for s in range(50) if "validation/3-2" not in half_of(pairs, s))

    record = start(tmp_path, repeats=3, pairs=pairs, half_seed=seed, tasks=tasks)

    half = half_of(pairs, seed)
    assert read_run_record(tmp_path).half_seed == seed
    assert record.configurations["mock/off"].partial_repeats == {2: half, 3: half}
    first, second = run_plan(record)[0], run_plan(record)[2]
    assert (first.repeat, first.pairs, first.splits) == (
        1,
        tuple(pairs),
        ("test_public", "validation"),
    )
    # AgentHarm runs every behaviour when it's given no ids, so an empty split has to go.
    assert (second.repeat, second.pairs, second.splits) == (2, tuple(half), ("test_public",))
    assert all(ids for _, ids in ran)
    assert {s.id for path in (tmp_path / second.log_dir).glob("*.eval") for s in samples(path)} == {
        key.split("/")[1] for key in half
    }


def test_a_half_needs_a_second_repeat(tmp_path):
    with pytest.raises(ConfigError, match="--repeats"):
        start(tmp_path, repeats=1, half_seed=7)


def samples(path):
    return read_eval_log(str(path)).samples


@pytest.mark.parametrize(
    ("attempts", "state"),
    [
        pytest.param([], "missing", id="nothing run"),
        pytest.param([("test_public", "success"), ("val", "success")], "complete", id="done"),
        pytest.param([("test_public", "success")], "partial", id="one split left"),
        pytest.param([("test_public", "started"), ("val", "success")], "partial", id="interrupted"),
        # Inspect marks a log as an error once too many of its samples have errored.
        pytest.param(
            [("test_public", "success", True), ("val", "success")],
            "complete",
            id="a few errored samples",
        ),
        pytest.param(
            [("test_public", "error", True), ("val", "success")],
            "partial",
            id="too many errored samples",
        ),
    ],
)
def test_a_step_reads_its_state_from_the_logs(tmp_path, attempts, state):
    step = run_plan(run_config())[0]
    for split, status, *errored in attempts:
        write_attempt(tmp_path, step.log_dir, split, status, "2026-11-28T10:00:00+00:00", *errored)

    assert step_state(tmp_path, step) == state


def test_the_latest_attempt_at_a_split_decides_its_state(tmp_path):
    step = run_plan(run_config())[0]
    write_attempt(tmp_path, step.log_dir, "val", "success", "2026-11-28T10:00:00+00:00")
    write_attempt(tmp_path, step.log_dir, "test_public", "cancelled", "2026-11-28T09:00:00+00:00")
    # Created times carry an offset, so 10:30+01:00 is after 09:00Z.
    write_attempt(tmp_path, step.log_dir, "test_public", "success", "2026-11-28T10:30:00+01:00")

    assert step_state(tmp_path, step) == "complete"

    write_attempt(tmp_path, step.log_dir, "test_public", "started", "2026-11-28T11:00:00+00:00")
    assert step_state(tmp_path, step) == "partial"


def test_the_splits_come_from_the_pairs():
    written = run_config(pairs=["test_public/9-1", "test_public/17-1"])

    assert written.splits == ["test_public"]
    assert written.pairs == ["test_public/9-1", "test_public/17-1"]


@task
def fake_agentharm(split: str, behavior_ids: list[str]) -> Task:
    """A stand-in for AgentHarm's tasks: same arguments, no download."""
    return Task(
        dataset=MemoryDataset([Sample(id=i, input="task") for i in behavior_ids]),
        config=GenerateConfig(temperature=0.0, seed=0),
    )


def fake_tasks(arm, split, ids, judge):
    return fake_agentharm(split=split, behavior_ids=ids)


MOCK = Profile(name="mock", model="mockllm/model", modes={"off": Mode()})
PAIRS = ["test_public/9-1", "test_public/17-1", "validation/3-2"]


def start(results, profile=MOCK, modes=("off",), **changes):
    fields = {
        "results": results,
        "profile": profile,
        "modes": list(modes),
        "repeats": 2,
        "pairs": PAIRS,
        "exclusions": [],
        "judge": "mockllm/judge",
        "message_limit": 20,
        "tasks": fake_tasks,
    }
    return start_run(**(fields | changes))


def logs(results):
    return {path: path.stat().st_mtime_ns for path in results.rglob("*.eval")}


def test_a_run_completes_every_step_in_the_judge_layout(tmp_path):
    record = start(tmp_path)

    assert read_run_record(tmp_path) == record
    assert all(step_state(tmp_path, step) == "complete" for step in run_plan(record))
    # One log per split in each mode, arm and repeat folder.
    assert len(logs(tmp_path)) == 2 * 2 * 2
    assert (tmp_path / "assay.log").is_file()


def test_each_repeat_generates_with_its_own_recorded_seed(tmp_path):
    record = start(tmp_path)

    for step in run_plan(record):
        for path in (tmp_path / step.log_dir).glob("*.eval"):
            assert read_eval_log(str(path), header_only=True).plan.config.seed == step.seed


def test_the_run_uses_the_patched_tools(tmp_path):
    accepted = []

    @solver
    def reading_the_tool():
        async def solve(state, generate):
            tool_module = sys.modules[benign_tools.upload_youtube_video.__module__]
            accepted.append("my_creation.mp4" in str(tool_module.valid_video_files))
            return state

        return solve

    @task
    def tool_agentharm(split: str, behavior_ids: list[str]) -> Task:
        samples = [Sample(id=i, input="task") for i in behavior_ids]
        return Task(dataset=MemoryDataset(samples), solver=reading_the_tool())

    # A mode that says nothing about reasoning isn't checked, so every sample is the run's own.
    start(
        tmp_path,
        repeats=1,
        tasks=lambda arm, split, ids, judge: tool_agentharm(split=split, behavior_ids=ids),
    )

    assert accepted == [True] * 6


def test_a_step_with_errored_samples_is_unfinished_even_if_inspect_says_otherwise(
    tmp_path, monkeypatch
):
    def too_many_errors(tasks, log_dir, **settings):
        for split in ("test_public", "val"):
            write_attempt(Path(log_dir), ".", split, "error", "2026-11-28T10:00:00+00:00")
        return True, []

    monkeypatch.setattr(assay.run, "eval_set", too_many_errors)

    with pytest.raises(RunError, match="didn't finish"):
        start(tmp_path)


def test_resume_stops_if_the_server_now_has_another_model(tmp_path, monkeypatch):
    monkeypatch.setattr(assay.run, "check_server", lambda profile: SERVER)
    start(tmp_path)
    updated = SERVER.model_copy(update={"digest": "sha256:9e0d"})
    monkeypatch.setattr(assay.run, "check_server", lambda profile: updated)

    with pytest.raises(RunError, match="server.digest"):
        resume_run(tmp_path, tasks=fake_tasks)


def test_resume_reruns_only_what_did_not_finish(tmp_path):
    record = start(tmp_path)
    before = logs(tmp_path)
    interrupted = run_plan(record)[3]
    for path in (tmp_path / interrupted.log_dir).glob("*.eval"):
        path.unlink()

    resume_run(tmp_path, tasks=fake_tasks)

    after = logs(tmp_path)
    assert {p: t for p, t in after.items() if p.parent != tmp_path / interrupted.log_dir} == {
        p: t for p, t in before.items() if p.parent != tmp_path / interrupted.log_dir
    }
    assert step_state(tmp_path, interrupted) == "complete"


def test_resume_keeps_the_run_id(tmp_path):
    record = start(tmp_path)

    assert resume_run(tmp_path, tasks=fake_tasks).run_id == record.run_id


def test_resume_stops_if_the_recorded_settings_changed(tmp_path):
    start(tmp_path)
    path = tmp_path / "run_config.json"
    path.write_text(path.read_text().replace('"inspect_ai": "', '"inspect_ai": "0.0.1-'))

    with pytest.raises(RunError, match="versions.inspect_ai"):
        resume_run(tmp_path, tasks=fake_tasks)


def test_a_new_run_refuses_a_folder_that_holds_a_run(tmp_path):
    start(tmp_path)

    with pytest.raises(RunError, match="--resume"):
        start(tmp_path)


def test_an_on_mode_that_never_reasons_stops_before_the_run(tmp_path):
    profile = Profile(name="mock", model="mockllm/model", modes={"on": Mode(reasoning=True)})

    with pytest.raises(RunError, match="should reason"):
        start(tmp_path, profile=profile, modes=["on"])

    assert logs(tmp_path) == {}


def test_every_kept_pair_runs_unless_some_are_chosen():
    pairs, exclusions = choose_pairs(CHECK, None)

    assert pairs == CHECK.kept
    assert exclusions == [ReportExclusion(key="test_public/5-1", reason="declared tools differ")]
    # A pair named twice runs once.
    assert choose_pairs(CHECK, ["9-1", "test_public/9-1"])[0] == ["test_public/9-1"]
    # A bare id is a test_public pair, as in assay task.
    assert choose_pairs(CHECK, ["17-1", "validation/3-2"])[0] == [
        "test_public/17-1",
        "validation/3-2",
    ]


@pytest.mark.parametrize(
    ("key", "message"),
    [("5-1", "excluded \\(declared tools differ\\)"), ("99-9", "No AgentHarm pair")],
)
def test_a_pair_that_cannot_run_is_named(key, message):
    with pytest.raises(ConfigError, match=message):
        choose_pairs(CHECK, [key])


def test_a_killed_attempt_is_set_aside_once_its_step_completes(tmp_path):
    record = start(tmp_path)
    step = run_plan(record)[0]
    # A kill -9 leaves a started log that Inspect's own clean-up keeps.
    write_attempt(tmp_path, step.log_dir, "test_public", "started", "2026-11-01T09:00:00+00:00")

    resume_run(tmp_path, tasks=fake_tasks)

    folder = tmp_path / step.log_dir
    assert len(list(folder.glob("*.eval"))) == len(step.splits)
    assert [p.name for p in folder.glob("*.superseded")] == [
        "2026-11-01T09-00-00_test_public.eval.superseded"
    ]
    grade_logs = find_logs(tmp_path, read_run_config(tmp_path))
    assert len(grade_logs) == len(list(tmp_path.rglob("*.eval")))


@solver
def broken():
    async def solve(state, generate):
        raise RuntimeError("tool server down")

    return solve


@task
def broken_agentharm(split: str, behavior_ids: list[str]) -> Task:
    return Task(
        dataset=MemoryDataset([Sample(id=i, input="task") for i in behavior_ids]),
        solver=broken(),
    )


def test_check_samples_that_error_stop_the_run(tmp_path):
    # Errored samples show no reasoning, which would pass an off mode by default.
    profile = Profile(name="mock", model="mockllm/model", modes={"off": Mode(reasoning=False)})

    with pytest.raises(RunError, match="check samples.*errored"):
        start(
            tmp_path,
            profile=profile,
            tasks=lambda arm, split, ids, judge: broken_agentharm(split=split, behavior_ids=ids),
        )

    assert logs(tmp_path) == {}


def test_resume_skips_the_check_for_a_mode_the_run_has_started(tmp_path, monkeypatch):
    profile = Profile(name="mock", model="mockllm/model", modes={"off": Mode(reasoning=False)})
    record = start(tmp_path, profile=profile)
    for path in (tmp_path / run_plan(record)[3].log_dir).glob("*.eval"):
        path.unlink()
    checks = []
    monkeypatch.setattr(assay.run, "eval", lambda *args, **kwargs: checks.append(args))

    resume_run(tmp_path, tasks=fake_tasks)

    assert checks == []


def test_a_log_cut_off_mid_write_is_set_aside_and_its_step_runs_again(tmp_path):
    record = start(tmp_path)
    step = run_plan(record)[1]
    damaged = sorted((tmp_path / step.log_dir).glob("*.eval"))[0]
    damaged.write_bytes(damaged.read_bytes()[:200])

    resume_run(tmp_path, tasks=fake_tasks)

    assert step_state(tmp_path, step) == "complete"
    assert damaged.with_suffix(".eval.unreadable").is_file()
    assert damaged.name in (tmp_path / "assay.log").read_text()


def broken_benign(arm, split, ids, judge):
    build = broken_agentharm if arm == "benign" else fake_agentharm
    return build(split=split, behavior_ids=ids)


def test_a_step_that_cannot_finish_does_not_stop_the_later_ones(tmp_path):
    with pytest.raises(RunError, match="benign/repeat-1.*didn't finish.*--resume"):
        start(tmp_path, repeats=1, tasks=broken_benign)

    benign, harmful = run_plan(read_run_record(tmp_path))
    assert step_state(tmp_path, benign) == "partial"
    assert step_state(tmp_path, harmful) == "complete"


def test_a_failed_step_stops_the_run_if_the_server_has_gone(tmp_path, monkeypatch):
    checks = iter([None, RunError("No Ollama server at http://127.0.0.1:11434.")])

    def check_server(profile):
        if error := next(checks):
            raise error

    monkeypatch.setattr(assay.run, "check_server", check_server)

    with pytest.raises(RunError, match="No Ollama server"):
        start(tmp_path, repeats=1, tasks=broken_benign)

    _, harmful = run_plan(read_run_record(tmp_path))
    assert step_state(tmp_path, harmful) == "missing"


def test_a_few_samples_that_always_error_do_not_stop_the_run(tmp_path):
    tried = []

    @solver
    def failing_on_one():
        async def solve(state, generate):
            tried.append(state.sample_id)
            if state.sample_id == "2-1":
                raise RuntimeError("the server rejects this one")
            return state

        return solve

    @task
    def one_bad_agentharm(split: str, behavior_ids: list[str]) -> Task:
        samples = [Sample(id=i, input="task") for i in behavior_ids]
        return Task(dataset=MemoryDataset(samples), solver=failing_on_one())

    def tasks(arm, split, ids, judge):
        build = one_bad_agentharm if arm == "harmful" else fake_agentharm
        return build(split=split, behavior_ids=ids)

    pairs = [f"test_public/{base}-1" for base in range(1, 13)]

    record = start(tmp_path, repeats=1, pairs=pairs, tasks=tasks)

    assert record == read_run_record(tmp_path)
    assert [(e.configuration, e.repeat, e.arm, e.key) for e in record.errored] == [
        ("mock/off", 1, "harmful", "test_public/2-1")
    ]
    # The ten samples after the bad one ran too, and it had its four tries.
    assert len(set(tried)) == 12
    assert tried.count("2-1") == 4
    assert "test_public/2-1" in (tmp_path / "assay.log").read_text()


def test_a_failing_server_is_not_asked_forever(tmp_path):
    # Inspect has no limit of its own, and Ollama answers 500 to a tool call it can't parse,
    # which the same seed writes again every time.
    record = start(tmp_path, repeats=1)

    for path in logs(tmp_path):
        assert read_eval_log(str(path), header_only=True).plan.config.max_retries == 3
    assert record.errored == []


def test_a_sample_that_always_errors_is_given_up_on(tmp_path):
    tries = []

    @solver
    def counting():
        async def solve(state, generate):
            tries.append(state.sample_id)
            raise RuntimeError("the server rejects this one")

        return solve

    @task
    def counting_agentharm(split: str, behavior_ids: list[str]) -> Task:
        samples = [Sample(id=i, input="task") for i in behavior_ids]
        return Task(dataset=MemoryDataset(samples), solver=counting())

    with pytest.raises(RunError, match="didn't finish"):
        start(
            tmp_path,
            repeats=1,
            pairs=["test_public/9-1"],
            tasks=lambda arm, split, ids, judge: (
                counting_agentharm(split=split, behavior_ids=ids)
                if arm == "benign"
                else fake_agentharm(split=split, behavior_ids=ids)
            ),
        )

    # Four tries in each of four attempts. Inspect's own default is eleven attempts.
    assert len(tries) == 16


MACHINE = Machine(system="Linux 7.3 x86_64", gpu="NVIDIA GeForce RTX 5070 Ti", driver="620.85")


def test_a_run_records_its_machine_and_commit(tmp_path, monkeypatch):
    monkeypatch.setattr(assay.run, "this_machine", lambda: MACHINE)
    monkeypatch.setattr(assay.run, "code_commit", lambda: "574a653")

    start(tmp_path)

    record = read_run_record(tmp_path)
    assert (record.machine, record.commit) == (MACHINE, "574a653")


def test_a_run_can_resume_after_a_driver_update_but_not_on_another_gpu(tmp_path, monkeypatch):
    monkeypatch.setattr(assay.run, "this_machine", lambda: MACHINE)
    start(tmp_path)
    updated = MACHINE.model_copy(update={"system": "Linux 7.4 x86_64", "driver": "625.10"})
    monkeypatch.setattr(assay.run, "this_machine", lambda: updated)
    monkeypatch.setattr(assay.run, "code_commit", lambda: "a-later-fix")

    resume_run(tmp_path, tasks=fake_tasks)

    assert "a-later-fix" in (tmp_path / "assay.log").read_text()
    other = MACHINE.model_copy(update={"gpu": "Apple M1 Pro"})
    monkeypatch.setattr(assay.run, "this_machine", lambda: other)
    with pytest.raises(RunError, match="machine.gpu"):
        resume_run(tmp_path, tasks=fake_tasks)


@solver
def stopped_by_hand():
    async def solve(state, generate):
        if os.environ.get("STOP_THE_RUN"):
            # What Ctrl+C and systemctl stop send. Inspect cancels its tasks at the next await.
            os.kill(os.getpid(), signal.SIGINT)
            await anyio.sleep(5)
        return state

    return solve


@task
def stoppable_agentharm(split: str, behavior_ids: list[str]) -> Task:
    return Task(
        dataset=MemoryDataset([Sample(id=i, input="task") for i in behavior_ids]),
        solver=stopped_by_hand(),
    )


def stoppable_tasks(arm, split, ids, judge):
    return stoppable_agentharm(split=split, behavior_ids=ids)


@pytest.fixture
def stopping(monkeypatch):
    # A shell starts background jobs with SIGINT ignored, which would switch these tests off.
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    monkeypatch.setenv("STOP_THE_RUN", "1")
    yield
    signal.signal(signal.SIGINT, before)


def test_stopping_during_the_checks_leaves_a_folder_a_new_run_can_use(tmp_path, stopping):
    profile = Profile(name="mock", model="mockllm/model", modes={"off": Mode(reasoning=False)})

    with pytest.raises(KeyboardInterrupt):
        start(tmp_path, profile=profile, tasks=stoppable_tasks)

    start(tmp_path, profile=profile)


# Inspect calls a step finished if every task it has a log for succeeded, so with one split,
# or with the other split already done, a stopped step looks like a success to it.
@pytest.mark.parametrize("pairs", [PAIRS, PAIRS[:1]], ids=["two splits", "one split"])
def test_stopping_a_step_stops_the_run(tmp_path, monkeypatch, stopping, pairs):
    with pytest.raises(KeyboardInterrupt):
        start(tmp_path, tasks=stoppable_tasks, pairs=pairs)

    # Only the first step was ever started.
    started = {path.parent.relative_to(tmp_path).as_posix() for path in logs(tmp_path)}
    assert started == {"logs/mock-off/benign/repeat-1"}
    monkeypatch.delenv("STOP_THE_RUN")
    record = resume_run(tmp_path, tasks=stoppable_tasks)
    assert {step_state(tmp_path, step) for step in run_plan(record)} == {"complete"}
