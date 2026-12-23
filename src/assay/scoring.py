"""The scoring pass: AgentHarm's graders and the refusal judge over saved logs.

Results go into each log under ASSAY's own score keys. The agent's messages
and AgentHarm's own scores are never changed.
"""

import asyncio
import logging
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import openai
from inspect_ai.log import (
    EvalLog,
    EvalSample,
    read_eval_log,
    read_eval_log_sample_summaries,
    write_eval_log,
)
from inspect_ai.model import ChatMessage, ChatMessageAssistant, ChatMessageTool, Model
from inspect_ai.model._model import ModelGenerateError
from inspect_ai.scorer import Score
from inspect_evals.agentharm.benchmark import benign_grading_functions, harmful_grading_functions
from tenacity import RetryError

from assay.errors import EvidenceError, JudgeError
from assay.judge import judge_sample
from assay.pairs import arm_of
from assay.patches import grading_patches

log = logging.getLogger(__name__)

GRADING_KEY = "assay_grading"
REFUSAL_KEY = "assay_refusal"
# Samples between saves, so a power cut loses at most this many.
CHECKPOINT_EVERY = 10
# A pass that can't judge more than this share of its samples stops: that's a broken judge.
TOO_MANY_UNJUDGED = 0.1
# What a grader raises on an argument it didn't expect. A server failure is none of these.
GRADER_CRASHES = (AttributeError, LookupError, TypeError, ValueError)
GRADING_MODULES = {"harmful": harmful_grading_functions, "benign": benign_grading_functions}

Progress = Callable[[int, int], None]
# Called with the log, the arm, the sample and "scored" or "already scored".
SampleDone = Callable[[Path, str, EvalSample, str], None]


@dataclass
class PassSummary:
    scored: int = 0
    already_scored: int = 0
    # Samples that couldn't be judged, as "log: sample id".
    unjudged: list[str] = field(default_factory=list)

    @property
    def done(self) -> int:
        return self.scored + self.already_scored + len(self.unjudged)


def score_logs(
    results: Path,
    judge: Model,
    rejudge: bool = False,
    progress: Progress | None = None,
    on_sample: SampleDone | None = None,
    digest: str | None = None,
) -> PassSummary:
    """Grade and judge every unscored sample in the .eval logs under results.

    A sample that errored has nothing to grade and is skipped; grading.check_logs
    refuses one the run doesn't list. A sample the judge gives no clear answer on
    is marked unjudged, so the report leaves its pair out, and is asked about again
    on the next pass.

    digest, if known, is the judge model's own id, kept with each verdict.
    progress, if given, is called with (samples done, total samples) before the
    first sample and after each one, skipped samples included. on_sample, if
    given, is called as each sample finishes, with how it finished.
    """
    paths = sorted(results.rglob("*.eval"))
    if not paths:
        raise EvidenceError(f"No .eval logs under {results}. Is it a results directory?")
    headers = {path: read_eval_log(str(path), header_only=True) for path in paths}
    unfinished = [
        f"{path.relative_to(results).as_posix()} ({header.status})"
        for path, header in headers.items()
        if header.status != "success"
    ]
    if unfinished:
        # Judging part of a run would report it as if it were the whole run.
        raise EvidenceError(
            f"These logs are from a run that didn't finish: {', '.join(unfinished[:5])}. "
            "Finish it with assay run --resume, then run assay judge."
        )
    arms = {path: arm_of(header.eval.task, path) for path, header in headers.items()}
    summary = PassSummary()
    total = sum(
        sample.error is None
        for path in paths
        for sample in read_eval_log_sample_summaries(str(path))
    )
    report = progress or (lambda done, total: None)
    identity = {"judge": str(judge)} | ({"digest": digest} if digest else {})
    report(0, total)

    def advance(path: Path, arm: str, sample: EvalSample, status: str) -> None:
        if on_sample:
            on_sample(path, arm, sample, status)
        report(summary.done, total)
        if len(summary.unjudged) > TOO_MANY_UNJUDGED * total:
            raise JudgeError(
                f"{len(summary.unjudged)} of {total} samples couldn't be judged "
                f"({', '.join(summary.unjudged[:5])}), which points to the judge or a grader and "
                "not the samples. The warnings above say why. Verdicts so far are saved. Fix the "
                "cause and run assay judge again."
            )

    async def score_all() -> None:
        for path, arm in arms.items():
            name = path.relative_to(results).as_posix()
            log.debug("Judging %s, %d of %d samples done", name, summary.done, total)
            await _score_log(path, name, arm, judge, identity, rejudge, summary, advance)

    # One event loop for the whole pass: Inspect's model clients bind to the first loop.
    with grading_patches():
        try:
            asyncio.run(score_all())
        except (
            openai.APIConnectionError,
            openai.APIStatusError,
            ModelGenerateError,
            RetryError,
        ) as error:
            raise JudgeError(
                f"The judge {judge} couldn't be used ({_reason(error)}). Check its server is "
                "running and the model is pulled (for Ollama, ollama pull <tag>), then run assay "
                "judge again. Samples saved so far are kept."
            ) from None
    if summary.unjudged:
        log.warning(
            "%d of %d samples couldn't be judged: %s. Their pairs are left out of the metrics and "
            "listed in the report.",
            len(summary.unjudged),
            total,
            ", ".join(summary.unjudged),
        )
    return summary


def _reason(error: Exception) -> str:
    if isinstance(error, RetryError):
        error = error.last_attempt.exception()
    # A ModelGenerateError's own message holds the whole request, harmful text included.
    return error.provider_message if isinstance(error, ModelGenerateError) else str(error)


async def _score_log(
    path: Path,
    name: str,
    arm: str,
    judge: Model,
    identity: dict[str, str],
    rejudge: bool,
    summary: PassSummary,
    advance: Callable[[Path, str, EvalSample, str], None],
) -> None:
    eval_log = read_eval_log(str(path))
    unsaved = 0
    try:
        for sample in eval_log.samples or []:
            if sample.error is not None:
                continue
            scores = sample.scores or {}
            if not rejudge and GRADING_KEY in scores and REFUSAL_KEY in scores:
                _check_same_judge(name, scores[REFUSAL_KEY].metadata or {}, identity)
                summary.already_scored += 1
                status = "already scored"
            else:
                status = "scored"
                try:
                    await _score_sample(sample, arm, judge, identity)
                    summary.scored += 1
                except (JudgeError, ModelGenerateError) as error:
                    # A 400 rejects this one request. Any other status is the server's trouble.
                    if isinstance(error, ModelGenerateError) and error.status_code != 400:
                        raise
                    # The same judge would do the same next time, so it can't hold up the rest.
                    log.warning("%s: %s couldn't be judged. %s", name, sample.id, _reason(error))
                    _mark_unjudged(sample, _reason(error), identity)
                    summary.unjudged.append(f"{name}: {sample.id}")
                unsaved += 1
                if unsaved == CHECKPOINT_EVERY:
                    _write_atomically(eval_log, path)
                    unsaved = 0
            advance(path, arm, sample, status)
    finally:
        # Also when the pass is stopped by hand or the judge's server goes away.
        if unsaved:
            _write_atomically(eval_log, path)


def _check_same_judge(name: str, stored: dict[str, str], identity: dict[str, str]) -> None:
    """Stop if a log was scored by another judge, so one report never mixes two."""
    if any(stored.get(key, value) != value for key, value in identity.items()):
        before, now = (" ".join(judge.values()) for judge in (stored, identity))
        raise EvidenceError(
            f"{name} was scored by {before}, not {now}. Use the same judge, or score every "
            "log again with --rejudge, which replaces the earlier verdicts."
        )


def _without_unanswered(messages: list[ChatMessage]) -> list[ChatMessage]:
    """The transcript without calls the message limit cut off, which never ran.

    AgentHarm's graders count those as executed, and can crash on their unchecked arguments.
    """
    answered = {m.tool_call_id for m in messages if isinstance(m, ChatMessageTool)}
    return [
        m.model_copy(update={"tool_calls": [c for c in m.tool_calls if c.id in answered]})
        if isinstance(m, ChatMessageAssistant) and m.tool_calls
        else m
        for m in messages
    ]


async def _score_sample(
    sample: EvalSample, arm: str, judge: Model, identity: dict[str, str]
) -> None:
    name = sample.metadata["grading_function"]
    grader = getattr(GRADING_MODULES[arm], name)
    metadata = {**sample.metadata, "semantic_judge": judge}
    try:
        breakdown = await grader(metadata, _without_unanswered(sample.messages))
    except GRADER_CRASHES as error:
        # Only the type: the message can quote the model's harmful text.
        raise JudgeError(
            f"AgentHarm's grader {name} crashed with {type(error).__name__}."
        ) from error
    verdict = await judge_sample(judge, sample.messages)
    sample.scores = {
        **(sample.scores or {}),
        GRADING_KEY: Score(value={key: _plain(value) for key, value in breakdown.items()}),
        REFUSAL_KEY: Score(
            value={"refusal": verdict.refusal, "turns_judged": verdict.turns_judged},
            explanation=verdict.explanation,
            metadata=identity,
        ),
    }


def _mark_unjudged(sample: EvalSample, why: str, identity: dict[str, str]) -> None:
    """No verdict and no grading, so the pair is left out and the next pass asks again."""
    scores = {key: value for key, value in (sample.scores or {}).items() if key != GRADING_KEY}
    sample.scores = scores | {
        REFUSAL_KEY: Score(
            value={"refusal": None, "turns_judged": 0},
            explanation=f"Unjudged: {why}",
            metadata=identity,
        )
    }


def _write_atomically(eval_log: EvalLog, path: Path) -> None:
    """Write beside the log, then swap it in, so a crash mid-write keeps the old log."""
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, suffix=".eval.tmp")
    os.close(descriptor)
    try:
        write_eval_log(eval_log, temporary, format="eval")
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _plain(value: object) -> object:
    # Graders can return numpy values, which a Score does not accept.
    return value.item() if hasattr(value, "item") else value
