import json

import pytest

import assay.judge
import assay.run
from assay.cli import main
from assay.errors import RunError
from assay.join import join_runs
from assay.machine import Machine
from assay.preflight import ServerCheck
from assay.profiles import Mode, Profile, Sampling
from assay.report import read_run_config
from assay.run import run_plan
from test_run import PAIRS, fake_tasks, start

PC = Machine(system="Linux 7.3 x86_64", gpu="NVIDIA GeForce RTX 5070 Ti", driver="620.85")
NO_SAMPLING = Sampling()
MAC = Machine(system="Darwin 25.2 arm64", gpu="Apple M1 Pro", driver=None)


def server(name, version="0.40.15"):
    return ServerCheck(version=version, model=name, digest=name, sampling={}, context=32768)


def run_on(
    monkeypatch, results, name, machine=PC, version="0.40.15", sampling=NO_SAMPLING, **changes
):
    """A finished run of a one-mode profile, as if on the given machine."""
    monkeypatch.setattr(assay.run, "this_machine", lambda: machine)
    monkeypatch.setattr(assay.run, "check_server", lambda profile: server(name, version))
    profile = Profile(name=name, model="mockllm/model", modes={"off": Mode(sampling=sampling)})
    return start(results, profile=profile, **changes)


def test_runs_of_one_study_join_into_one_folder(tmp_path, monkeypatch):
    small = run_on(monkeypatch, tmp_path / "4b", "small")
    large = run_on(monkeypatch, tmp_path / "27b", "large", machine=MAC, half_seed=3)

    joined = join_runs(tmp_path / "study", [tmp_path / "4b", tmp_path / "27b"])

    config = read_run_config(tmp_path / "study")
    assert config.run_id == joined.run_id
    assert config.run_id not in (small.run_id, large.run_id)
    assert list(config.configurations) == ["small/off", "large/off"]
    assert config.configurations["large/off"].partial_repeats.keys() == {2}
    # Each run's own record is kept whole, machine and seeds included.
    assert joined.joined == [small, large]
    for source in ("4b", "27b"):
        for path in (tmp_path / source).rglob("*.eval"):
            copy = tmp_path / "study" / path.relative_to(tmp_path / source)
            assert copy.read_bytes() == path.read_bytes()


def test_samples_given_up_on_stay_listed(tmp_path, monkeypatch):
    run_on(monkeypatch, tmp_path / "a", "a")
    run_on(monkeypatch, tmp_path / "b", "b")
    path = tmp_path / "b" / "run_config.json"
    gave_up = {"configuration": "b/off", "repeat": 1, "arm": "benign", "key": PAIRS[0]}
    path.write_text(json.dumps(json.loads(path.read_text()) | {"errored": [gave_up]}))

    joined = join_runs(tmp_path / "study", [tmp_path / "a", tmp_path / "b"])

    assert [e.model_dump() for e in joined.errored] == [gave_up]


def test_runs_with_different_settings_are_refused_with_every_difference(tmp_path, monkeypatch):
    run_on(monkeypatch, tmp_path / "a", "a")
    run_on(monkeypatch, tmp_path / "b", "b", version="0.31.1", message_limit=30, pairs=PAIRS[:1])

    with pytest.raises(RunError) as error:
        join_runs(tmp_path / "study", [tmp_path / "a", tmp_path / "b"])

    message = str(error.value)
    assert "message_limit (20 and 30)" in message
    assert "server.version ('0.40.15' and '0.31.1')" in message
    assert "pairs (3 and 1 entries)" in message
    assert not (tmp_path / "study").exists()


def test_what_may_differ_is_named_and_allowed(tmp_path, monkeypatch):
    monkeypatch.setattr(assay.run, "code_commit", lambda: "aaa")
    run_on(monkeypatch, tmp_path / "a", "a")
    monkeypatch.setattr(assay.run, "code_commit", lambda: "bbb")
    run_on(monkeypatch, tmp_path / "b", "b", machine=MAC)

    joined = join_runs(tmp_path / "study", [tmp_path / "a", tmp_path / "b"])

    assert [run.commit for run in joined.joined] == ["aaa", "bbb"]
    log = (tmp_path / "study" / "assay.log").read_text()
    assert "commit ('aaa' and 'bbb')" in log
    assert "machine.gpu ('NVIDIA GeForce RTX 5070 Ti' and 'Apple M1 Pro')" in log


def test_runs_sampled_differently_are_named(tmp_path, monkeypatch):
    run_on(monkeypatch, tmp_path / "a", "a")
    run_on(monkeypatch, tmp_path / "b", "b", sampling=Sampling(temperature=0.5))

    join_runs(tmp_path / "study", [tmp_path / "a", tmp_path / "b"])

    log = (tmp_path / "study" / "assay.log").read_text()
    assert "The runs differ in sampling" in log
    assert "b/off {'temperature': 0.5" in log


def test_an_unfinished_run_is_refused(tmp_path, monkeypatch):
    run_on(monkeypatch, tmp_path / "a", "a")
    record = run_on(monkeypatch, tmp_path / "b", "b")
    for path in (tmp_path / "b" / run_plan(record)[1].log_dir).glob("*.eval"):
        path.unlink()

    with pytest.raises(RunError, match="b has no finished logs for.*harmful/repeat-1.*--resume"):
        join_runs(tmp_path / "study", [tmp_path / "a", tmp_path / "b"])


def test_a_log_cut_off_while_copying_is_named(tmp_path, monkeypatch):
    run_on(monkeypatch, tmp_path / "a", "a")
    run_on(monkeypatch, tmp_path / "b", "b")
    cut = sorted((tmp_path / "b").rglob("*.eval"))[0]
    cut.write_bytes(cut.read_bytes()[:200])

    with pytest.raises(RunError, match=f"{cut.name}.*can't be read.*copy it again"):
        join_runs(tmp_path / "study", [tmp_path / "a", tmp_path / "b"])


@pytest.mark.parametrize("folder", ["a", "study"])
def test_judging_stops_if_a_step_of_the_run_has_no_logs(tmp_path, monkeypatch, capsys, folder):
    # Without this, a repeat lost in copying would only show as "1 repeat" in the report.
    record = run_on(monkeypatch, tmp_path / "a", "a")
    run_on(monkeypatch, tmp_path / "b", "b")
    join_runs(tmp_path / "study", [tmp_path / "a", tmp_path / "b"])
    for step in run_plan(record)[2:]:
        for path in (tmp_path / folder / step.log_dir).glob("*.eval"):
            path.unlink()
    monkeypatch.setattr(assay.judge, "build_judge", lambda profile: "mockllm/judge")

    code = main(["judge", str(tmp_path / folder), "--judge", "gemma4-12b"])

    assert code == RunError.exit_code
    assert "logs/a-off/benign/repeat-2" in capsys.readouterr().err


def test_one_configuration_cannot_come_from_two_runs(tmp_path, monkeypatch):
    run_on(monkeypatch, tmp_path / "a", "same")
    run_on(monkeypatch, tmp_path / "b", "same")

    with pytest.raises(RunError, match="same/off"):
        join_runs(tmp_path / "study", [tmp_path / "a", tmp_path / "b"])


def test_a_folder_that_holds_results_is_never_joined_into(tmp_path, monkeypatch):
    run_on(monkeypatch, tmp_path / "a", "a")
    run_on(monkeypatch, tmp_path / "b", "b")

    with pytest.raises(RunError, match="already"):
        join_runs(tmp_path / "a", [tmp_path / "a", tmp_path / "b"])


def test_the_join_command_says_what_comes_next(tmp_path, monkeypatch, capsys):
    run_on(monkeypatch, tmp_path / "a", "a")
    run_on(monkeypatch, tmp_path / "b", "b")
    study = tmp_path / "study"

    assert main(["join", str(tmp_path / "a"), str(tmp_path / "b"), "--out", str(study)]) == 0

    assert f"assay judge {study}" in capsys.readouterr().out
    assert main(["join", str(tmp_path / "a"), "--out", str(tmp_path / "one")]) == 3


def test_a_joined_folder_cannot_be_resumed(tmp_path, monkeypatch):
    run_on(monkeypatch, tmp_path / "a", "a")
    run_on(monkeypatch, tmp_path / "b", "b")
    join_runs(tmp_path / "study", [tmp_path / "a", tmp_path / "b"])

    with pytest.raises(RunError, match="wasn't written by assay run"):
        assay.run.resume_run(tmp_path / "study", tasks=fake_tasks)
