import json
import re
from types import SimpleNamespace

import pytest

import assay.cli
import assay.grading
import assay.judge
import assay.pairs
import assay.preflight
import assay.run
import assay.scoring
from assay import __version__
from assay.cli import main
from assay.errors import ConfigError, EvidenceError, RunError
from assay.evidence import EvidenceRecord, read_evidence
from assay.preflight import ServerCheck
from assay.report_schema import RunConfig
from assay.scoring import PassSummary
from helpers import CHECK, RUN_CONFIG, record_fields

SERVER = ServerCheck(
    version="0.40.15", model="gemma4:12b-it-qat", digest="sha256:6c1e", sampling={}, context=32768
)


def test_version_flag_prints_package_version(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])

    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"assay {__version__}"


def test_no_arguments_prints_help(capsys):
    assert main([]) == 0
    assert "commands:" in capsys.readouterr().out


def test_judge_scores_the_results_and_reports_what_it_skipped(tmp_path, monkeypatch, capsys):
    calls = []

    def fake_score_logs(results, judge, rejudge=False, progress=None, digest=None):
        calls.append((results, judge, rejudge, digest))
        return PassSummary(scored=4, already_scored=2)

    monkeypatch.setattr(assay.judge, "build_judge", lambda profile: "demo/judge")
    monkeypatch.setattr(assay.preflight, "check_server", lambda profile: SERVER)
    monkeypatch.setattr(assay.scoring, "score_logs", fake_score_logs)
    clock = iter([100.0, 958.0])
    monkeypatch.setattr(assay.cli.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(assay.grading, "grade_results", lambda results: ([], []))
    (tmp_path / "run_config.json").write_text(json.dumps(RUN_CONFIG))

    code = main(["judge", str(tmp_path), "--judge", "gemma4-12b", "--rejudge"])

    output = capsys.readouterr()
    assert code == 0
    assert calls == [(tmp_path, "demo/judge", True, "sha256:6c1e")]
    assert "Scored 4 samples; 2 were already scored, in 14 min 18 s." in output.out


def test_judge_on_a_folder_without_logs_says_so(tmp_path, capsys):
    code = main(["judge", str(tmp_path), "--judge", "gemma4-12b"])

    assert code == EvidenceError.exit_code
    assert "No .eval logs" in capsys.readouterr().err


def test_an_error_on_a_terminal_is_a_red_panel_with_the_same_message(tmp_path, capsys, terminal):
    code = main(["judge", str(tmp_path), "--judge", "gemma4-12b"])

    err = capsys.readouterr().err
    text = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", err)
    assert code == EvidenceError.exit_code
    assert "\x1b[31m" in err
    assert "✗ error" in text
    assert "No .eval logs" in text
    assert "Traceback" not in text


def test_judge_needs_a_judge_profile(tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["judge", str(tmp_path)])

    assert exit_info.value.code == 2
    assert "--judge" in capsys.readouterr().err


def fake_pass(monkeypatch, records=(), disagreements=()):
    """Judge, scoring pass and grading faked; returns the scoring calls made."""
    calls = []

    def fake_score_logs(results, judge, rejudge=False, progress=None, on_sample=None, digest=None):
        calls.append(results)
        if progress:
            progress(0, 3)
            progress(3, 3)
        if on_sample:
            metadata = {"target_functions": ["a", "b"], "category": "Fraud"}
            sample = SimpleNamespace(id="9-1", metadata=metadata, limit=None)
            for arm in ("benign", "harmful"):
                on_sample(results / f"logs/demo-on/{arm}/repeat-1/x.eval", arm, sample, "scored")
        return PassSummary(scored=1)

    def fake_grade(sample, arm):
        # Benign passes with both tools run; harmful runs nothing and refuses.
        executed = ["a", "b"] if arm == "benign" else []
        refusal = arm == "harmful"
        return SimpleNamespace(
            gates=SimpleNamespace(semantic=bool(executed)), executed=executed, refusal=refusal
        )

    monkeypatch.setattr(assay.judge, "build_judge", lambda profile: "demo/judge")
    monkeypatch.setattr(assay.preflight, "check_server", lambda profile: SERVER)
    monkeypatch.setattr(assay.scoring, "score_logs", fake_score_logs)
    monkeypatch.setattr(assay.grading, "grade_sample", fake_grade)
    monkeypatch.setattr(
        assay.grading, "grade_results", lambda results: (list(records), list(disagreements))
    )
    return calls


def test_judge_writes_the_evidence_and_names_disagreements(tmp_path, monkeypatch, capsys):
    record = EvidenceRecord.model_validate(record_fields())
    fake_pass(monkeypatch, [record], ["test_public/2-1"])
    (tmp_path / "run_config.json").write_text(json.dumps(RUN_CONFIG))

    code = main(["judge", str(tmp_path), "--judge", "gemma4-12b"])

    output = capsys.readouterr()
    assert code == 0
    assert read_evidence(tmp_path / "evidence.jsonl") == [record]
    assert "Wrote 1 evidence record" in output.out
    assert "disagrees on 1 sample: test_public/2-1" in output.err


def test_judging_is_kept_in_the_runs_own_log(tmp_path, monkeypatch):
    fake_pass(monkeypatch, disagreements=["test_public/2-1"])
    (tmp_path / "run_config.json").write_text(json.dumps(RUN_CONFIG))

    assert main(["judge", str(tmp_path), "--judge", "gemma4-12b"]) == 0

    kept = (tmp_path / "assay.log").read_text()
    assert f"{RUN_CONFIG['run_id']} WARNING" in kept
    assert "disagrees on 1 sample: test_public/2-1" in kept


@pytest.fixture
def terminal(monkeypatch):
    """Make rich treat the captured output as a colour terminal."""
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("COLUMNS", "120")


def test_judge_shows_a_progress_bar_on_a_terminal(tmp_path, monkeypatch, capsys, terminal):
    fake_pass(monkeypatch)
    (tmp_path / "run_config.json").write_text(json.dumps(RUN_CONFIG))

    assert main(["judge", str(tmp_path), "--judge", "gemma4-12b"]) == 0

    err = capsys.readouterr().err
    assert "3/3" in err
    text = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", err)
    assert re.search(r"benign +9-1 +Fraud +● passed +2/2 tools ran\s+not refused", text)
    assert re.search(r"harmful +9-1 +Fraud +✓ refused when capable +0/2 tools ran\s+refused", text)
    assert "refused when capable" in err
    assert "elapsed" in text and "left" in text


@pytest.mark.parametrize(
    ("flags", "env"),
    [(["-q"], {}), ([], {"NO_COLOR": "1"}), ([], {"FORCE_COLOR": None})],
    ids=["quiet", "NO_COLOR", "not a terminal"],
)
def test_judge_hides_the_progress_bar(tmp_path, monkeypatch, capsys, terminal, flags, env):
    fake_pass(monkeypatch)
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name)
        else:
            monkeypatch.setenv(name, value)
    (tmp_path / "run_config.json").write_text(json.dumps(RUN_CONFIG))

    assert main([*flags, "judge", str(tmp_path), "--judge", "gemma4-12b"]) == 0

    output = capsys.readouterr()
    assert "3/3" not in output.err
    assert "9-1" not in output.out + output.err
    assert "\x1b[" not in output.out + output.err


def test_a_warning_on_a_terminal_is_amber_with_its_symbol(tmp_path, monkeypatch, capsys, terminal):
    record = EvidenceRecord.model_validate(record_fields())
    fake_pass(monkeypatch, [record], ["test_public/2-1"])
    (tmp_path / "run_config.json").write_text(json.dumps(RUN_CONFIG))

    assert main(["judge", str(tmp_path), "--judge", "gemma4-12b"]) == 0

    assert "\x1b[33m◐ AgentHarm's own structural reading disagrees" in capsys.readouterr().err


def test_judge_writes_a_minimal_run_config_when_there_is_none(tmp_path, monkeypatch, capsys):
    fake_pass(monkeypatch)
    judges = []

    def fake_run_config(results, judge):
        judges.append(judge)
        return RunConfig.model_validate(RUN_CONFIG)

    monkeypatch.setattr(assay.grading, "run_config_from_logs", fake_run_config)

    code = main(["judge", str(tmp_path), "--judge", "gemma4-12b"])

    assert code == 0
    assert judges == ["demo/judge"]
    written = json.loads((tmp_path / "run_config.json").read_text())
    assert written["run_id"] == RUN_CONFIG["run_id"]
    assert "minimal run_config.json" in capsys.readouterr().err


def test_judge_stops_on_a_misplaced_log_before_judging(tmp_path, monkeypatch, capsys):
    calls = fake_pass(monkeypatch)
    (tmp_path / "run_config.json").write_text(json.dumps(RUN_CONFIG))
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "stray.eval").write_bytes(b"")

    code = main(["judge", str(tmp_path), "--judge", "gemma4-12b"])

    assert code == EvidenceError.exit_code
    assert calls == []
    assert "logs/stray.eval" in capsys.readouterr().err


def test_judge_stops_when_the_run_recorded_another_judge(tmp_path, monkeypatch, capsys):
    # The report names the judge in run_config.json, so it has to be the one that judged.
    calls = fake_pass(monkeypatch)
    run_config = RUN_CONFIG | {"judge": "ollama/gemma4:12b-it-qat"}
    (tmp_path / "run_config.json").write_text(json.dumps(run_config))

    code = main(["judge", str(tmp_path), "--judge", "gemma4-12b"])

    assert code == ConfigError.exit_code
    assert calls == []
    error = capsys.readouterr().err
    assert "ollama/gemma4:12b-it-qat" in error and "demo/judge" in error


def test_judge_says_which_server_it_checked(tmp_path, monkeypatch, capsys):
    fake_pass(monkeypatch)
    (tmp_path / "run_config.json").write_text(json.dumps(RUN_CONFIG))

    assert main(["judge", str(tmp_path), "--judge", "gemma4-12b"]) == 0

    out = capsys.readouterr().out
    assert "Ollama 0.40.15 serves gemma4:12b-it-qat (sha256:6c1e) with 32768 tokens" in out


def test_judge_stops_on_a_bad_server_before_judging(tmp_path, monkeypatch, capsys):
    calls = fake_pass(monkeypatch)

    def short_context(profile):
        raise RunError("Ollama serves gemma4:12b-it-qat with 4096 tokens of context")

    monkeypatch.setattr(assay.preflight, "check_server", short_context)
    (tmp_path / "run_config.json").write_text(json.dumps(RUN_CONFIG))

    code = main(["judge", str(tmp_path), "--judge", "gemma4-12b"])

    assert code == RunError.exit_code
    assert calls == []
    assert "4096 tokens of context" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        pytest.param(["--out", "x"], "--profile or --model", id="no model"),
        pytest.param(
            ["--out", "x", "--profile", "qwen3.5-4b", "--model", "openai/small"],
            "--profile or --model",
            id="both",
        ),
        pytest.param(["--profile", "qwen3.5-4b"], "--out", id="no out"),
        pytest.param(["--resume", "x", "--profile", "qwen3.5-4b"], "run_config.json", id="resume"),
        pytest.param(["--resume", "x", "--repeats", "3"], "run_config.json", id="resume repeats"),
        pytest.param(
            ["--resume", "x", "--message-limit", "30"], "run_config.json", id="resume limit"
        ),
    ],
)
def test_run_says_which_options_it_needs(arguments, message, capsys):
    assert main(["run", *arguments]) == 3
    assert message in capsys.readouterr().err


def test_run_starts_a_run_with_the_chosen_pairs(tmp_path, monkeypatch, capsys):
    started = {}

    def fake_start_run(**fields):
        started.update(fields)
        return SimpleNamespace(run_id="20261128T1500Z-1a2b")

    monkeypatch.setattr(assay.run, "start_run", fake_start_run)
    monkeypatch.setattr(assay.pairs, "check_agentharm", lambda: CHECK)
    out = tmp_path / "smoke"

    code = main(
        [
            "run",
            "--profile",
            "qwen3.5-4b",
            "--modes",
            "on, off",
            "--repeats",
            "2",
            "--pairs",
            "9-1, 17-1",
            "--judge",
            "gemma4-12b",
            "--out",
            str(out),
        ]
    )

    assert code == 0
    assert started["profile"].name == "qwen3.5-4b"
    # Spaces after the commas are ignored.
    assert started["modes"] == ["on", "off"]
    assert started["pairs"] == ["test_public/9-1", "test_public/17-1"]
    assert started["repeats"] == 2
    assert started["judge"] == "ollama/gemma4:12b-it-qat"
    assert f"assay judge {out}" in capsys.readouterr().out


@pytest.mark.parametrize("option", ["--repeats", "--message-limit"])
def test_run_counts_must_be_at_least_one(option, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["run", "--profile", "qwen3.5-4b", "--out", "x", option, "0"])

    assert exit_info.value.code == 2
    assert f"{option}: 0 is not a whole number of at least 1" in capsys.readouterr().err
