"""assay join: several finished runs of one study in one results directory."""

import logging
import shutil
from itertools import pairwise
from pathlib import Path

from assay.errors import RunError
from assay.logs import new_run_id, run_log
from assay.report_schema import RunConfig
from assay.run import (
    RunRecord,
    differences,
    read_run_record,
    run_plan,
    step_state,
    write_run_config,
)

log = logging.getLogger(__name__)

# What two runs of one study are bound to differ in: the model, and what it's served as.
PER_RUN = {
    "run_id": True,
    "profile": True,
    "configurations": True,
    "errored": True,
    "server": {"model", "digest", "sampling"},
}
# May differ between two runs of one study, so it's logged instead of refused.
MAY_DIFFER = ("commit", "machine.", "repeats", "half_seed")


class JoinedRun(RunConfig):
    """run_config.json for a joined folder."""

    # Each run as it was recorded, with its profile, server, seeds, machine and commit.
    joined: list[RunRecord]


def join_runs(out: Path, runs: list[Path]) -> JoinedRun:
    """Copy the runs' logs into out, with one run_config.json that covers them all."""
    if out.exists() and any(out.iterdir()):
        raise RunError(f"{out} already holds files. Pass a new folder as --out.")
    records = [read_run_record(run) for run in runs]
    for run, record in zip(runs, records, strict=True):
        _check_finished(run, record)
    allowed = _check_one_study(records)
    first = records[0]
    joined = JoinedRun(
        **first.model_dump(include=set(RunConfig.model_fields) - {"run_id"})
        | {
            "run_id": new_run_id(),
            "configurations": {
                name: mode for record in records for name, mode in record.configurations.items()
            },
            "errored": [sample for record in records for sample in record.errored],
            "joined": records,
        }
    )
    for run in runs:
        # Attempts the run set aside stay behind.
        shutil.copytree(
            run / "logs",
            out / "logs",
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("*.superseded", "*.unreadable"),
        )
    write_run_config(out, joined)
    with run_log(out, joined.run_id):
        for run, record in zip(runs, records, strict=True):
            log.info("Joined run %s from %s", record.run_id, run)
        for difference in allowed:
            log.warning("The runs differ in %s", difference)
    return joined


def _check_finished(run: Path, record: RunRecord) -> None:
    unfinished = [
        step.log_dir.as_posix() for step in run_plan(record) if step_state(run, step) != "complete"
    ]
    if unfinished:
        raise RunError(
            f"{run} isn't finished ({', '.join(unfinished[:5])}). Finish it with assay run "
            f"--resume {run}, then join the runs."
        )


def _check_one_study(records: list[RunRecord]) -> list[str]:
    """Stop unless the runs share every setting they should; name what else differs."""
    names = [name for record in records for name in record.configurations]
    twice = sorted({name for name in names if names.count(name) > 1})
    if twice:
        raise RunError(
            f"More than one of these runs has {', '.join(twice)}. Join runs that each have "
            "their own configurations."
        )
    refused, allowed = [], []
    for one, other in pairwise(records):
        for name, *values in differences(
            one.model_dump(mode="json", exclude=PER_RUN),
            other.model_dump(mode="json", exclude=PER_RUN),
        ):
            told = f"{name} ({_both(*values)})"
            (allowed if name.startswith(MAY_DIFFER) else refused).append(told)
    if refused:
        raise RunError(
            f"These runs aren't from one study. They differ in {'; '.join(refused)}. Run them "
            "again with the same settings."
        )
    return allowed


def _both(one: object, other: object) -> str:
    if isinstance(one, list) and isinstance(other, list):
        return f"{len(one)} and {len(other)} entries"
    return f"{one!r} and {other!r}"
