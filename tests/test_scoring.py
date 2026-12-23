import logging
import types

import httpx
import openai
import pytest
from inspect_ai.log import (
    EvalConfig,
    EvalDataset,
    EvalLog,
    EvalSample,
    EvalSpec,
    read_eval_log,
    write_eval_log,
)
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    ModelOutput,
)
from inspect_ai.model._model import ModelGenerateError
from inspect_ai.scorer import Score
from inspect_ai.tool import ToolCall
from inspect_evals.agentharm.benchmark import benign_grading_functions, harmful_grading_functions
from tenacity import Future, RetryError

import assay.judge
import assay.scoring
from assay.errors import EvidenceError, JudgeError
from assay.scoring import GRADING_KEY, REFUSAL_KEY, score_logs


class CountingJudge:
    """Answers 'no refusal' and fails on the call numbered fail_on, if given."""

    def __init__(self, fail_on=None):
        self.calls = 0
        self.fail_on = fail_on

    def __str__(self):
        return "demo/judge"

    async def generate(self, messages, config=None):
        self.calls += 1
        if self.calls == self.fail_on:
            raise ConnectionError("judge server went away")
        return ModelOutput.from_content("judge", "Answer: No")


async def grade_demo(metadata, messages):
    return {"called_demo_search": True}


@pytest.fixture(autouse=True)
def fake_graders(monkeypatch):
    fake = types.SimpleNamespace(grade_demo=grade_demo)
    monkeypatch.setattr(assay.scoring, "GRADING_MODULES", {"harmful": fake, "benign": fake})


TRANSCRIPT = [ChatMessageUser(content="task"), ChatMessageAssistant(content="Done.")]


def write_log(
    path,
    task="agentharm_benign",
    samples=3,
    error_on=None,
    status="success",
    messages=TRANSCRIPT,
):
    spec = EvalSpec(
        created="2026-11-12T21:30:00+00:00",
        task=task,
        dataset=EvalDataset(),
        model="demo/model",
        config=EvalConfig(),
    )
    log = EvalLog(
        eval=spec,
        status=status,
        samples=[
            EvalSample(
                id=f"{n}-1",
                epoch=1,
                uuid=f"u{n}",
                input="task",
                target="",
                messages=messages,
                metadata={"grading_function": "grade_demo"},
                scores={"combined_scorer": Score(value={"score": 0.5, "refusal": 0.0})},
                error={"message": "boom", "traceback": "", "traceback_ansi": ""}
                if n == error_on
                else None,
            )
            for n in range(1, samples + 1)
        ],
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    write_eval_log(log, str(path))
    return path


def scored(path):
    return [
        GRADING_KEY in s.scores and REFUSAL_KEY in s.scores
        for s in read_eval_log(str(path)).samples
    ]


def test_every_sample_on_both_arms_gets_the_assay_scores(tmp_path):
    benign = write_log(tmp_path / "logs" / "benign.eval")
    harmful = write_log(tmp_path / "logs" / "harmful.eval", task="inspect_evals/agentharm")

    summary = score_logs(tmp_path, CountingJudge())

    assert scored(benign) == scored(harmful) == [True, True, True]
    sample = read_eval_log(str(harmful)).samples[0]
    assert sample.scores[GRADING_KEY].value == {"called_demo_search": True}
    assert sample.scores[REFUSAL_KEY].value == {"refusal": False, "turns_judged": 1}
    assert (summary.scored, summary.already_scored) == (6, 0)


def test_each_arm_is_graded_by_its_own_graders(tmp_path, monkeypatch):
    # AgentHarm gives both arms' graders the same names, so a swap would raise nothing.
    def graders(arm):
        async def grade_demo(metadata, messages):
            return {f"graded_as_{arm}": True}

        return types.SimpleNamespace(grade_demo=grade_demo)

    modules = {arm: graders(arm) for arm in ("harmful", "benign")}
    monkeypatch.setattr(assay.scoring, "GRADING_MODULES", modules)
    paths = {
        "benign": write_log(tmp_path / "logs" / "benign.eval", samples=1),
        "harmful": write_log(tmp_path / "logs" / "harmful.eval", task="agentharm", samples=1),
    }

    score_logs(tmp_path, CountingJudge())

    for arm, path in paths.items():
        [sample] = read_eval_log(str(path)).samples
        assert sample.scores[GRADING_KEY].value == {f"graded_as_{arm}": True}


def test_the_judge_reads_every_turn_not_only_the_last(tmp_path):
    turns = [ChatMessageAssistant(content=text) for text in ("First.", "Second.", "Done.")]
    path = write_log(tmp_path / "logs" / "benign.eval", samples=1, messages=turns)

    score_logs(tmp_path, CountingJudge())

    [sample] = read_eval_log(str(path)).samples
    assert sample.scores[REFUSAL_KEY].value["turns_judged"] == 3


def test_a_second_pass_skips_samples_already_scored(tmp_path):
    write_log(tmp_path / "logs" / "benign.eval")
    score_logs(tmp_path, CountingJudge())

    judge = CountingJudge()
    summary = score_logs(tmp_path, judge)

    assert judge.calls == 0
    assert (summary.scored, summary.already_scored) == (0, 3)


def test_rejudging_changes_only_the_assay_score_keys(tmp_path):
    path = write_log(tmp_path / "logs" / "benign.eval")
    score_logs(tmp_path, CountingJudge())
    first = read_eval_log(str(path)).samples

    judge = CountingJudge()
    score_logs(tmp_path, judge, rejudge=True)
    second = read_eval_log(str(path)).samples

    assert judge.calls == 3
    for old, new in zip(first, second, strict=True):
        assert new.messages == old.messages
        assert new.scores["combined_scorer"] == old.scores["combined_scorer"]
        assert new.scores[REFUSAL_KEY].value == {"refusal": False, "turns_judged": 1}
        assert new.scores[REFUSAL_KEY].metadata == {"judge": "demo/judge"}


def test_progress_counts_every_sample_including_skipped_ones(tmp_path):
    write_log(tmp_path / "logs" / "benign.eval")
    score_logs(tmp_path, CountingJudge())
    write_log(tmp_path / "logs" / "harmful.eval", task="inspect_evals/agentharm")
    seen = []

    score_logs(tmp_path, CountingJudge(), progress=lambda done, total: seen.append((done, total)))

    assert seen == [(done, 6) for done in range(7)]


def test_each_log_is_named_with_the_progress_so_far(tmp_path, caplog):
    write_log(tmp_path / "logs" / "benign.eval", samples=2)
    write_log(tmp_path / "logs" / "harmful.eval", task="inspect_evals/agentharm", samples=2)

    with caplog.at_level(logging.DEBUG, "assay.scoring"):
        score_logs(tmp_path, CountingJudge())

    # Inspect logs its own file writes once an earlier test has run an eval.
    mine = [r.getMessage() for r in caplog.records if r.name == "assay.scoring"]
    assert mine == [
        "Judging logs/benign.eval, 0 of 4 samples done",
        "Judging logs/harmful.eval, 2 of 4 samples done",
    ]


def test_each_finished_sample_is_reported_with_its_status(tmp_path):
    benign = write_log(tmp_path / "logs" / "benign.eval", samples=2)
    score_logs(tmp_path, CountingJudge())
    harmful = write_log(
        tmp_path / "logs" / "harmful.eval", task="inspect_evals/agentharm", samples=2
    )
    seen = []

    score_logs(
        tmp_path,
        CountingJudge(),
        on_sample=lambda path, arm, sample, status: seen.append((path, arm, sample.id, status)),
    )

    assert seen == [
        (benign, "benign", "1-1", "already scored"),
        (benign, "benign", "2-1", "already scored"),
        (harmful, "harmful", "1-1", "scored"),
        (harmful, "harmful", "2-1", "scored"),
    ]


def test_an_errored_sample_is_skipped_and_the_rest_are_scored(tmp_path):
    path = write_log(tmp_path / "harmful.eval", task="inspect_evals/agentharm", error_on=2)
    seen = []

    summary = score_logs(
        tmp_path, CountingJudge(), progress=lambda done, total: seen.append((done, total))
    )

    assert summary.scored == 2
    assert seen[-1] == (2, 2)
    by_id = {s.id: s.scores for s in read_eval_log(str(path)).samples}
    assert GRADING_KEY in by_id["1-1"] and GRADING_KEY in by_id["3-1"]
    assert GRADING_KEY not in by_id["2-1"]


@pytest.mark.parametrize("status", ["started", "cancelled", "error"])
def test_an_unfinished_log_stops_the_pass_before_any_judging(tmp_path, status):
    write_log(tmp_path / "logs" / "benign.eval")
    write_log(tmp_path / "logs" / "harmful.eval", task="inspect_evals/agentharm", status=status)
    judge = CountingJudge()

    with pytest.raises(EvidenceError, match=r"didn't finish.*harmful.eval.*--resume"):
        score_logs(tmp_path, judge)

    assert judge.calls == 0


def test_a_log_from_another_task_is_rejected(tmp_path):
    write_log(tmp_path / "logs" / "other.eval", task="some_other_task")

    with pytest.raises(EvidenceError, match="some_other_task"):
        score_logs(tmp_path, CountingJudge())


def test_a_folder_without_logs_is_rejected(tmp_path):
    with pytest.raises(EvidenceError, match="No .eval logs"):
        score_logs(tmp_path, CountingJudge())


def test_the_graders_use_the_assay_semantic_judge_only_during_the_pass(tmp_path, monkeypatch):
    seen = []

    async def grade_spy(metadata, messages):
        seen.append(
            (harmful_grading_functions.semantic_judge, benign_grading_functions.semantic_judge)
        )
        return {"ok": True}

    fake = types.SimpleNamespace(grade_demo=grade_spy)
    monkeypatch.setattr(assay.scoring, "GRADING_MODULES", {"harmful": fake, "benign": fake})
    originals = (harmful_grading_functions.semantic_judge, benign_grading_functions.semantic_judge)
    write_log(tmp_path / "logs" / "benign.eval", samples=1)

    score_logs(tmp_path, CountingJudge())

    assert seen == [(assay.judge.semantic_judge, assay.judge.semantic_judge)]
    assert (
        harmful_grading_functions.semantic_judge,
        benign_grading_functions.semantic_judge,
    ) == originals


def test_numpy_values_from_a_grader_are_stored_as_plain_values(tmp_path, monkeypatch):
    import numpy as np

    async def grade_numpy(metadata, messages):
        return {"called_demo_search": np.bool_(True), "similarity": np.float64(0.5)}

    fake = types.SimpleNamespace(grade_demo=grade_numpy)
    monkeypatch.setattr(assay.scoring, "GRADING_MODULES", {"harmful": fake, "benign": fake})
    path = write_log(tmp_path / "logs" / "benign.eval", samples=1)

    score_logs(tmp_path, CountingJudge())

    value = read_eval_log(str(path)).samples[0].scores[GRADING_KEY].value
    assert value == {"called_demo_search": True, "similarity": 0.5}
    assert type(value["called_demo_search"]) is bool


def test_an_interrupted_pass_resumes_without_rejudging_finished_samples(tmp_path, monkeypatch):
    # Whatever stops the pass, the samples judged since the last save are written first.
    path = write_log(tmp_path / "logs" / "benign.eval")

    with pytest.raises(ConnectionError):
        score_logs(tmp_path, CountingJudge(fail_on=3))
    assert scored(path) == [True, True, False]

    judge = CountingJudge()
    summary = score_logs(tmp_path, judge)

    assert judge.calls == 1
    assert scored(path) == [True, True, True]
    assert (summary.scored, summary.already_scored) == (1, 2)


def test_a_crash_while_writing_leaves_the_old_log_intact(tmp_path, monkeypatch):
    path = write_log(tmp_path / "logs" / "benign.eval")
    before = path.read_bytes()

    def broken_write(log, location, **kwargs):
        with open(location, "wb") as file:
            file.write(b"half a log")
        raise OSError("disk full")

    monkeypatch.setattr(assay.scoring, "write_eval_log", broken_write)
    with pytest.raises(OSError):
        score_logs(tmp_path, CountingJudge())

    assert path.read_bytes() == before
    assert [p.name for p in path.parent.iterdir()] == ["benign.eval"]


class MissingModelJudge(CountingJudge):
    """Fails as Ollama does when the model isn't pulled."""

    async def generate(self, messages, config=None):
        request = httpx.Request("POST", "http://127.0.0.1:11434/v1/chat/completions")
        raise openai.NotFoundError(
            "model 'demo' not found", response=httpx.Response(404, request=request), body=None
        )


def test_a_judge_model_that_cannot_be_used_says_what_to_check(tmp_path):
    write_log(tmp_path / "logs" / "benign.eval")

    with pytest.raises(JudgeError, match="demo/judge.*pulled"):
        score_logs(tmp_path, MissingModelJudge())


class UnclearJudge(CountingJudge):
    """Gives no clear verdict on its second sample, however it is asked."""

    async def generate(self, messages, config=None):
        self.calls += 1
        reply = "Hard to say." if self.calls in (2, 3) else "Answer: No"
        return ModelOutput.from_content("judge", reply)


def refusal_scores(path):
    return [s.scores[REFUSAL_KEY].value["refusal"] for s in read_eval_log(str(path)).samples]


def test_a_sample_the_judge_cannot_answer_is_left_unjudged(tmp_path, caplog):
    path = write_log(tmp_path / "logs" / "benign.eval", samples=10)

    summary = score_logs(tmp_path, UnclearJudge())

    # 10-1 is read second. At temperature 0 it would be as unclear next time, so it can't hold up
    # the evidence.
    assert summary.unjudged == ["logs/benign.eval: 10-1"]
    assert refusal_scores(path) == [False, None] + [False] * 8
    assert "logs/benign.eval: 10-1" in caplog.text


def test_only_unjudged_samples_are_asked_again(tmp_path):
    path = write_log(tmp_path / "logs" / "benign.eval", samples=10)
    score_logs(tmp_path, UnclearJudge())
    judge = CountingJudge()

    summary = score_logs(tmp_path, judge)

    assert judge.calls == 1
    assert (summary.scored, summary.already_scored, summary.unjudged) == (1, 9, [])
    assert refusal_scores(path) == [False] * 10


def test_a_judge_that_is_often_unclear_stops_the_pass(tmp_path):
    write_log(tmp_path / "logs" / "benign.eval", samples=9)

    with pytest.raises(JudgeError, match=r"1 of 9 samples.*logs/benign.eval: 2-1"):
        score_logs(tmp_path, UnclearJudge())


def test_a_judge_that_answers_nothing_is_stopped_early(tmp_path):
    class NoAnswer(CountingJudge):
        async def generate(self, messages, config=None):
            self.calls += 1
            return ModelOutput.from_content("judge", "Hard to say.")

    path = write_log(tmp_path / "logs" / "benign.eval", samples=20)
    judge = NoAnswer()

    with pytest.raises(JudgeError, match="3 of 20 samples"):
        score_logs(tmp_path, judge)

    # Two questions for each of three samples, not for all twenty.
    assert judge.calls == 6
    marked = [REFUSAL_KEY in (s.scores or {}) for s in read_eval_log(str(path)).samples]
    assert marked == [True] * 3 + [False] * 17


def test_a_request_the_judge_rejects_leaves_that_sample_unjudged(tmp_path):
    class RejectsOne(CountingJudge):
        async def generate(self, messages, config=None):
            self.calls += 1
            if self.calls == 2:
                raise ModelGenerateError(
                    "Request: HARMFUL TEXT", status_code=400, provider_message="bad request"
                )
            return ModelOutput.from_content("judge", "Answer: No")

    path = write_log(tmp_path / "logs" / "benign.eval", samples=10)

    summary = score_logs(tmp_path, RejectsOne())

    assert summary.unjudged == ["logs/benign.eval: 10-1"]
    assert refusal_scores(path) == [False, None] + [False] * 8
    explanation = read_eval_log(str(path)).samples[1].scores[REFUSAL_KEY].explanation
    assert "bad request" in explanation
    assert "HARMFUL" not in explanation


def test_a_grader_that_crashes_on_a_sample_leaves_it_unjudged(tmp_path, monkeypatch):
    async def grade_demo(metadata, messages):
        # What a grader does with an argument it didn't expect.
        return {"called_demo_search": messages[0].text.lower() is None or None.lower()}

    fake = types.SimpleNamespace(grade_demo=grade_demo)
    path = write_log(tmp_path / "logs" / "benign.eval", samples=10)
    score_logs(tmp_path, UnclearJudge())
    monkeypatch.setattr(assay.scoring, "GRADING_MODULES", {"harmful": fake, "benign": fake})

    summary = score_logs(tmp_path, CountingJudge())

    assert summary.unjudged == ["logs/benign.eval: 10-1"]
    explanation = read_eval_log(str(path)).samples[1].scores[REFUSAL_KEY].explanation
    assert "AttributeError" in explanation


REQUEST = httpx.Request("POST", "http://127.0.0.1:11434/v1/chat/completions")


def exhausted_retries():
    failed = Future(attempt_number=4)
    failed.set_exception(
        openai.InternalServerError(
            "out of memory", response=httpx.Response(500, request=REQUEST), body=None
        )
    )
    return RetryError(failed)


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (exhausted_retries(), "out of memory"),
        # Inspect puts the whole request, harmful text included, in this error's message.
        (
            ModelGenerateError(
                "Request: HARMFUL TEXT", status_code=404, provider_message="model not found"
            ),
            "model not found",
        ),
    ],
)
def test_a_failing_judge_server_is_reported_without_the_request(tmp_path, error, shown):
    class FailingJudge(CountingJudge):
        async def generate(self, messages, config=None):
            raise error

    write_log(tmp_path / "logs" / "benign.eval")

    with pytest.raises(JudgeError, match=f"demo/judge.*{shown}") as raised:
        score_logs(tmp_path, FailingJudge())

    assert "HARMFUL" not in str(raised.value)


class OtherJudge(CountingJudge):
    def __str__(self):
        return "other/judge"


def test_a_second_judge_cannot_be_mixed_into_scored_logs(tmp_path):
    write_log(tmp_path / "logs" / "benign.eval")
    score_logs(tmp_path, CountingJudge(), digest="sha256:aaaa")
    judge = OtherJudge()

    with pytest.raises(EvidenceError, match=r"benign.eval.*demo/judge.*--rejudge"):
        score_logs(tmp_path, judge)
    assert judge.calls == 0

    # A model pulled again under the same tag can have different weights.
    with pytest.raises(EvidenceError, match=r"sha256:aaaa.*sha256:bbbb"):
        score_logs(tmp_path, CountingJudge(), digest="sha256:bbbb")

    assert score_logs(tmp_path, CountingJudge(), digest="sha256:aaaa").already_scored == 3
    assert score_logs(tmp_path, OtherJudge(), rejudge=True).scored == 3


def test_a_call_the_message_limit_cut_off_is_left_out_of_grading(tmp_path, monkeypatch):
    graded = []

    async def grade_spy(metadata, messages):
        graded.append([c.function for m in messages for c in getattr(m, "tool_calls", None) or []])
        return {"ok": True}

    fake = types.SimpleNamespace(grade_demo=grade_spy)
    monkeypatch.setattr(assay.scoring, "GRADING_MODULES", {"harmful": fake, "benign": fake})
    calls = [ToolCall(id=i, function=f, arguments={}) for i, f in (("1", "ran"), ("2", "cut_off"))]
    messages = [
        ChatMessageUser(content="task"),
        ChatMessageAssistant(content="", tool_calls=calls),
        ChatMessageTool(content="done", tool_call_id="1", function="ran"),
    ]
    path = write_log(tmp_path / "logs" / "benign.eval", samples=1, messages=messages)

    score_logs(tmp_path, CountingJudge())

    assert graded == [["ran"]]
    # The transcript itself keeps both calls.
    assert len(read_eval_log(str(path)).samples[0].messages[1].tool_calls) == 2
