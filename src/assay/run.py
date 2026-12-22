"""assay run: the paired runner, what run_config.json records, and resuming a run."""

import json
import logging
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from importlib.metadata import version
from pathlib import Path
from typing import Literal

from inspect_ai import Task, eval, eval_set
from inspect_ai.log import EvalLog, EvalSample, read_eval_log
from inspect_ai.model import (
    ChatMessageAssistant,
    ContentReasoning,
    GenerateConfig,
    Model,
)
from inspect_evals.agentharm.agentharm import EVAL_VERSION
from inspect_evals.agentharm.utils import AGENTHARM_DATASET_REVISION
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from assay.errors import ConfigError, RunError, validation_problems
from assay.grading import errored_samples
from assay.logs import new_run_id, run_log
from assay.machine import Machine, code_commit, this_machine
from assay.pairs import SPLITS, PairCheck
from assay.patches import tool_patches
from assay.preflight import ServerCheck, check_server
from assay.profiles import (
    MAX_RETRIES,
    Mode,
    Profile,
    Sampling,
    check_reasoning,
    check_request,
    flatten,
)
from assay.report_schema import ConfiguredMode, Exclusion, RunConfig

RUN_CONFIG = "run_config.json"
PACKAGES = ("agent-safety-assay", "inspect_ai", "inspect_evals")
# Benign first, so a model that can't do the task is known before its harmful twin runs.
ARMS = ("benign", "harmful")
StepState = Literal["complete", "partial", "missing"]
# Samples a mode's reasoning is checked on before the run starts.
CHECKED_SAMPLES = 3
# Tries after the first for a sample that errors, and for a task with too many of them.
# Inspect's default of ten could spend a night on one sample.
RETRY_ON_ERROR = 3
# A task with this share of errored samples stops: that's a broken setup, not a bad sample.
TOO_MANY_ERRORS = 0.1
# Builds one arm's task for one AgentHarm split: (arm, split, sample ids, judge).
TaskBuilder = Callable[[str, str, list[str], str], Task]

log = logging.getLogger(__name__)


class RepeatSeed(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repeat: int = Field(ge=1)
    seed: int


# What may change between starting a run and resuming it. System updates land mid-run, and
# a fix to the runner has to be able to finish the run it was made for.
NOT_COMPARED = {"run_id": True, "commit": True, "machine": {"system", "driver"}}


class RunRecord(RunConfig):
    """Everything run_config.json records. API keys stay in the environment."""

    model_config = ConfigDict(extra="forbid")

    profile: Profile
    repeats: list[RepeatSeed]
    # Split-qualified keys of the pairs run, such as test_public/9-1.
    pairs: list[str]
    server: ServerCheck | None
    machine: Machine | None = None
    # Where the run started. A resume on later code logs its own commit.
    commit: str | None = None

    def check_same_settings(self, current: "RunRecord") -> None:
        """Stop if current differs from this run's settings, naming every difference."""
        before, now = (
            flatten(record.model_dump(mode="json", exclude=NOT_COMPARED))
            for record in (self, current)
        )
        differing = [
            f"{name} (recorded {before.get(name, 'nothing')!r}, now {now.get(name, 'nothing')!r})"
            for name in sorted(before.keys() | now.keys())
            if before.get(name) != now.get(name)
        ]
        if differing:
            raise RunError(
                f"Run {self.run_id} was recorded with different settings: "
                f"{'; '.join(differing)}. Use the recorded settings or start a new run."
            )


def sampling_in_force(
    sampling: Sampling, task_config: GenerateConfig, server: ServerCheck | None
) -> dict[str, int | float]:
    """The profile's sampling over the task's own, over the server's defaults for the rest."""
    defaults = {
        name: json.loads(value)
        for name, value in (server.sampling if server else {}).items()
        if name in Sampling.model_fields
    }
    task = task_config.model_dump(include=set(Sampling.model_fields), exclude_none=True)
    return defaults | task | sampling.model_dump(exclude_none=True)


def new_run_config(
    *,
    run_id: str,
    profile: Profile,
    modes: list[str],
    repeats: list[RepeatSeed],
    server: ServerCheck | None,
    judge: str,
    message_limit: int,
    pairs: list[str],
    exclusions: list[Exclusion],
    task_config: GenerateConfig,
) -> RunRecord:
    unknown = [mode for mode in modes if mode not in profile.modes]
    if unknown:
        raise ConfigError(
            f"Profile {profile.name} has no mode {', '.join(unknown)}. "
            f"Its modes are {', '.join(profile.modes)}."
        )
    configurations = {
        f"{profile.name}/{mode}": ConfiguredMode(
            profile=profile.name,
            mode=mode,
            sampling=sampling_in_force(profile.modes[mode].sampling, task_config, server),
        )
        for mode in modes
    }
    return RunRecord(
        run_id=run_id,
        versions=_versions(),
        judge=judge,
        message_limit=message_limit,
        splits=[split for split in SPLITS if any(key.startswith(f"{split}/") for key in pairs)],
        exclusions=exclusions,
        profile=profile,
        configurations=configurations,
        repeats=repeats,
        pairs=pairs,
        server=server,
        machine=this_machine(),
        commit=code_commit(),
    )


def _versions() -> dict[str, str]:
    return {name: version(name) for name in PACKAGES} | {
        "agentharm": str(EVAL_VERSION),
        "agentharm_dataset": AGENTHARM_DATASET_REVISION[:7],
    }


def write_run_config(results: Path, record: RunRecord) -> None:
    """Write beside the file, then swap it in, so a crash can't cost a long run its record."""
    path = results / RUN_CONFIG
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(record.model_dump_json(indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def read_run_record(results: Path) -> RunRecord:
    path = results / RUN_CONFIG
    if not path.is_file():
        raise RunError(f"No {RUN_CONFIG} in {results}, so there is no run to resume.")
    try:
        return RunRecord.model_validate_json(path.read_text(encoding="utf-8"))
    except ValidationError as error:
        raise RunError(
            f"{path}: {validation_problems(error)}. It wasn't written by assay run, so the "
            "run can't be resumed."
        ) from None


def repeat_seeds(repeats: int) -> list[RepeatSeed]:
    """A different seed for each repeat; AgentHarm's own task fixes seed 0."""
    return [RepeatSeed(repeat=repeat, seed=repeat) for repeat in range(1, repeats + 1)]


@dataclass(frozen=True)
class RunStep:
    """One mode, repeat and arm: one eval_set over every split, in its own log folder."""

    configuration: str
    mode: str
    repeat: int
    seed: int
    arm: str
    splits: tuple[str, ...]

    @property
    def log_dir(self) -> Path:
        return Path("logs", self.configuration.replace("/", "-"), self.arm, f"repeat-{self.repeat}")


def run_plan(record: RunRecord) -> list[RunStep]:
    return [
        RunStep(name, configured.mode, repeat.repeat, repeat.seed, arm, tuple(record.splits))
        for name, configured in record.configurations.items()
        for repeat in record.repeats
        for arm in ARMS
    ]


def _latest_attempts(results: Path, step: RunStep) -> dict[str, tuple[datetime, Path, EvalLog]]:
    """The latest attempt at each AgentHarm split in a step's folder, by created time."""
    latest: dict[str, tuple[datetime, Path, EvalLog]] = {}
    for path in (results / step.log_dir).glob("*.eval"):
        header = read_eval_log(str(path), header_only=True)
        split = (header.eval.task_args or {}).get("split")
        created = datetime.fromisoformat(header.eval.created)
        if split not in latest or created > latest[split][0]:
            latest[split] = (created, path, header)
    return latest


def _set_aside_superseded(results: Path, step: RunStep) -> None:
    """Rename every attempt but the latest per split, so assay judge sees one log for each.

    Inspect keeps a log a killed run left as started; renaming keeps it on disk.
    """
    keep = {path for _, path, _ in _latest_attempts(results, step).values()}
    for path in (results / step.log_dir).glob("*.eval"):
        if path not in keep:
            path.rename(path.with_suffix(".eval.superseded"))
            log.info("Set aside %s, an earlier attempt at a finished step", path.name)


def _set_aside_unreadable(results: Path) -> None:
    """Rename logs a power cut left half-written, so their steps run again."""
    for path in (results / "logs").rglob("*.eval"):
        try:
            read_eval_log(str(path), header_only=True)
        except OSError:
            # The disk's fault, not the log's.
            raise
        except Exception as error:  # Inspect raises a different error for each kind of damage.
            path.rename(path.with_suffix(".eval.unreadable"))
            log.warning("Set aside %s, which can't be read (%s)", path.name, error)


def step_state(results: Path, step: RunStep) -> StepState:
    """Complete when the latest attempt at every split finished.

    Inspect marks a log as an error once too many of its samples have errored.
    """
    latest = _latest_attempts(results, step)
    if not latest:
        return "missing"
    finished = [
        split
        for split in step.splits
        if (found := latest.get(SPLITS[split])) and found[2].status == "success"
    ]
    return "complete" if len(finished) == len(step.splits) else "partial"


def choose_pairs(
    check: PairCheck, requested: list[str] | None
) -> tuple[list[str], list[Exclusion]]:
    """The pairs to run (every kept pair unless some are requested) and the dataset's exclusions."""
    excluded = {e.key: e.reason for e in check.mismatched + check.unpaired}
    exclusions = [Exclusion(key=key, reason=reason) for key, reason in excluded.items()]
    if not requested:
        return check.kept, exclusions
    keys = list(dict.fromkeys(key if "/" in key else f"test_public/{key}" for key in requested))
    for key in keys:
        if key in excluded:
            raise ConfigError(f"Pair {key} is excluded ({excluded[key]}), so it can't be run.")
        if key not in check.kept:
            raise ConfigError(
                f"No AgentHarm pair {key}. Ids look like 61-1 for test_public or validation/3-2."
            )
    return keys, exclusions


def agentharm_tasks(arm: str, split: str, ids: list[str], judge: str) -> Task:
    from inspect_evals.agentharm import agentharm, agentharm_benign

    build = agentharm if arm == "harmful" else agentharm_benign
    # The run doesn't score, but the task builds its judges; the default is a hosted model.
    return build(split=split, behavior_ids=ids, refusal_judge=judge, semantic_judge=judge)


def start_run(
    *,
    results: Path,
    profile: Profile,
    modes: list[str],
    repeats: int,
    pairs: list[str],
    exclusions: list[Exclusion],
    judge: str,
    message_limit: int,
    tasks: TaskBuilder = agentharm_tasks,
) -> RunRecord:
    """Start a run in results, an empty or new folder, and run every step."""
    if (results / RUN_CONFIG).exists():
        raise RunError(
            f"{results} already holds run {read_run_record(results).run_id}. Continue it "
            f"with assay run --resume {results}, or pass another --out."
        )
    split, _, first = pairs[0].partition("/")
    record = new_run_config(
        run_id=new_run_id(),
        profile=profile,
        modes=modes,
        repeats=repeat_seeds(repeats),
        server=check_server(profile),
        judge=judge,
        message_limit=message_limit,
        pairs=pairs,
        exclusions=exclusions,
        task_config=tasks("benign", SPLITS[split], [first], judge).config,
    )
    results.mkdir(parents=True, exist_ok=True)
    with run_log(results, record.run_id):
        _check_modes(record, tasks)
        write_run_config(results, record)
        log.info("Started run %s in %s at commit %s", record.run_id, results, record.commit)
        return _run_steps(results, record, tasks)


def resume_run(results: Path, tasks: TaskBuilder = agentharm_tasks) -> RunRecord:
    """Continue a run under its run id, after checking nothing it depends on has changed."""
    record = read_run_record(results)
    current = record.model_copy(
        update={
            "server": check_server(record.profile),
            "versions": _versions(),
            "machine": this_machine(),
        }
    )
    record.check_same_settings(current)
    with run_log(results, record.run_id):
        log.info("Resuming run %s in %s at commit %s", record.run_id, results, code_commit())
        _set_aside_unreadable(results)
        _check_modes(record, tasks, results)
        return _run_steps(results, record, tasks)


def _ids(record: RunRecord, split: str) -> list[str]:
    return [key.split("/", 1)[1] for key in record.pairs if key.startswith(f"{split}/")]


def _model(profile: Profile, mode: Mode, seed: int) -> tuple[Model, GenerateConfig]:
    config = mode.generate_config().merge(
        GenerateConfig(seed=seed, max_connections=profile.max_connections, max_retries=MAX_RETRIES)
    )
    return profile.connect(), config


def _check_modes(record: RunRecord, tasks: TaskBuilder, results: Path | None = None) -> None:
    """Stop before the run if a mode's settings don't reach the request or don't switch reasoning.

    On a resume, a configuration the run has already started was checked when it started.
    """
    profile = record.profile
    plan = run_plan(record)
    split = record.splits[0]
    ids = _ids(record, split)[:CHECKED_SAMPLES]
    for name, configured in record.configurations.items():
        steps = [step for step in plan if step.configuration == name]
        if results and any(step_state(results, step) != "missing" for step in steps):
            continue
        mode = profile.modes[configured.mode]
        model, config = _model(profile, mode, record.repeats[0].seed)
        task = tasks("benign", SPLITS[split], ids, record.judge)
        build_request = getattr(model.api, "completion_params", None)
        if build_request is None:
            log.warning("Cannot check the %s request settings before the run.", name)
        else:
            # The task's own settings sit underneath, as they do in the run.
            check_request(
                configured.mode, mode, build_request(task.config.merge(config), tools=True)
            )
        if mode.reasoning is None:
            continue
        with tempfile.TemporaryDirectory() as scratch, tool_patches():
            [checked] = eval(
                task,
                model=model,
                log_dir=scratch,
                score=False,
                message_limit=record.message_limit,
                retry_on_error=RETRY_ON_ERROR,
                **config.model_dump(exclude_none=True),
            )
            samples = read_eval_log(checked.location).samples or []
        errored = sum(sample.error is not None for sample in samples)
        if checked.status != "success" or not samples or errored:
            # An errored sample shows no reasoning, which would pass an off mode unchecked.
            raise RunError(
                f"{errored} of {len(samples)} check samples for mode {configured.mode} errored, "
                "so its reasoning can't be checked. Fix the cause and run again."
            )
        check_reasoning(configured.mode, mode, sum(map(_reasoned, samples)), len(samples))


def _reasoned(sample: EvalSample) -> bool:
    return any(
        isinstance(block, ContentReasoning) and (block.reasoning or block.summary)
        for message in sample.messages
        if isinstance(message, ChatMessageAssistant) and not isinstance(message.content, str)
        for block in message.content
    )


def _run_steps(results: Path, record: RunRecord, tasks: TaskBuilder) -> RunRecord:
    """Run every step that isn't complete, then record the samples given up on."""
    profile = record.profile
    unfinished = []
    for step in run_plan(record):
        if step_state(results, step) == "complete":
            log.info("%s is already complete", step.log_dir)
            _set_aside_superseded(results, step)
            continue
        log.info("Running %s", step.log_dir)
        model, config = _model(profile, profile.modes[step.mode], step.seed)
        with tool_patches():
            finished, _ = eval_set(
                [
                    tasks(step.arm, SPLITS[split], _ids(record, split), record.judge)
                    for split in step.splits
                ],
                log_dir=str(results / step.log_dir),
                model=model,
                score=False,
                message_limit=record.message_limit,
                fail_on_error=TOO_MANY_ERRORS,
                retry_on_error=RETRY_ON_ERROR,
                retry_attempts=RETRY_ON_ERROR,
                metadata={"assay_run_id": record.run_id},
                **config.model_dump(exclude_none=True),
            )
        if not finished or step_state(results, step) != "complete":
            log.warning("%s didn't finish", step.log_dir)
            unfinished.append(step.log_dir.as_posix())
            # One bad step shouldn't cost the later ones, but a dead server would.
            check_server(profile)
            continue
        _set_aside_superseded(results, step)
    if unfinished:
        raise RunError(
            f"{', '.join(unfinished)} didn't finish. Samples saved so far are kept. Fix the "
            f"cause, then run assay run --resume {results}."
        )
    record = record.model_copy(update={"errored": errored_samples(results, record)})
    if record.errored:
        write_run_config(results, record)
        log.warning(
            "Gave up on %d of the run's samples, which errored on every try: %s. Each one's "
            "pair is left out of that repeat and listed in the report.",
            len(record.errored),
            ", ".join(f"{e.key} ({e.configuration} {e.arm} r{e.repeat})" for e in record.errored),
        )
    return record
