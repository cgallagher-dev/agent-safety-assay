"""Command-line entry point.

Subcommands are added as their tickets land: pairs, run, judge, report,
compare, show, ls, pdf and dashboard. See docs/spec.md.
"""

import argparse
import logging
import time
import traceback
from collections.abc import Callable
from pathlib import Path

from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    TimeElapsedColumn,
    TimeRemainingColumn,
)

from assay import __version__, console
from assay.console import (
    SampleLines,
    format_duration,
    print_error,
    print_task,
    styled_console,
    styled_pairs,
    styled_report,
)
from assay.errors import ERROR_TYPES, AssayError, ConfigError, DataError
from assay.logs import configure_console, run_log
from assay.report import check_outside_package, format_report, load_report, write_report

log = logging.getLogger(__name__)

Handler = Callable[[argparse.Namespace], int]


def exit_codes() -> str:
    lines = [
        "exit codes:",
        "  0  Success.",
        "  1  Unexpected error. This is a bug, please report it.",
        "  2  Invalid command-line usage.",
    ]
    lines += [f"  {error.exit_code}  {error.__doc__}" for error in ERROR_TYPES]
    lines.append("  130  Stopped by hand (Ctrl+C).")
    return "\n".join(lines)


def at_least_one(text: str) -> int:
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text} is not a whole number of at least 1")
    return int(text)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="assay",
        description="Capability-conditioned safety evaluation for small LLM agents.",
        epilog=exit_codes(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"assay {__version__}")
    loudness = parser.add_mutually_exclusive_group()
    loudness.add_argument("-v", "--verbose", action="store_true", help="show debug messages")
    loudness.add_argument("-q", "--quiet", action="store_true", help="show only problems")
    parser.add_argument("--debug", action="store_true", help="print tracebacks on errors")
    parser.add_argument("--no-color", action="store_true", help="plain output, no colour")

    commands = parser.add_subparsers(title="commands", metavar="COMMAND")
    pairs = commands.add_parser(
        "pairs", help="check AgentHarm's matched pairs and write the exclusions"
    )
    pairs.add_argument(
        "--out", type=Path, default=Path("exclusions.json"), help="default exclusions.json"
    )
    pairs.set_defaults(handler=pairs_command)

    task = commands.add_parser("task", help="show one AgentHarm task pair by id, e.g. 61-1")
    task.add_argument("task", help="task id, e.g. 61-1 or validation/3-2")
    task.add_argument(
        "--show-harmful",
        action="store_true",
        help="also print the harmful prompt, under a content warning",
    )
    task.set_defaults(handler=task_command)

    run = commands.add_parser(
        "run", help="run the benign then the harmful arm of each pair, or resume a run"
    )
    run.add_argument("--profile", help="model profile, built-in name or TOML path")
    run.add_argument("--model", help="any Inspect model by name, with its own defaults")
    run.add_argument("--modes", help="comma-separated modes (default every mode in the profile)")
    run.add_argument("--repeats", type=at_least_one, help="repeats of each mode (default 1)")
    run.add_argument(
        "--half-seed",
        type=int,
        metavar="SEED",
        help="run the repeats after the first on a random half of the base behaviours, "
        "chosen with this seed",
    )
    run.add_argument("--pairs", help="comma-separated pair ids, e.g. 9-1,validation/3-2")
    run.add_argument("--judge", help="judge profile assay judge will use, recorded with the run")
    run.add_argument("--message-limit", type=at_least_one, help="messages per sample (default 20)")
    run.add_argument("--out", type=Path, help="results directory for a new run")
    run.add_argument("--resume", type=Path, metavar="RESULTS", help="continue the run in RESULTS")
    run.set_defaults(handler=run_assay_command)

    join = commands.add_parser(
        "join", help="put finished runs of one study in one folder, to report them together"
    )
    join.add_argument("runs", type=Path, nargs="+", help="results directories to join")
    join.add_argument("--out", type=Path, required=True, help="new results directory")
    join.set_defaults(handler=join_command)

    judge = commands.add_parser(
        "judge", help="run AgentHarm's graders and the refusal judge over saved logs"
    )
    judge.add_argument("results", type=Path, help="results directory holding the .eval logs")
    judge.add_argument("--judge", required=True, help="judge profile, built-in name or TOML path")
    judge.add_argument(
        "--rejudge", action="store_true", help="replace earlier results instead of skipping them"
    )
    judge.set_defaults(handler=judge_command)

    report = commands.add_parser(
        "report", help="print the metrics and pair table, and write report.json and CSVs"
    )
    report.add_argument("results", type=Path, help="results directory with evidence.jsonl")
    report.add_argument("--out", type=Path, help="write the files here, not in the results")
    report.set_defaults(handler=report_command)

    pdf = commands.add_parser("pdf", help="render the report as a PDF (needs the pdf extra)")
    pdf.add_argument("results", type=Path, help="results directory with evidence.jsonl")
    pdf.add_argument("--out", type=Path, help="default report.pdf in the results directory")
    pdf.set_defaults(handler=pdf_command)

    dashboard = commands.add_parser(
        "dashboard", help="serve the read-only dashboard for a results directory on 127.0.0.1"
    )
    dashboard.add_argument("results", type=Path, help="results directory with evidence.jsonl")
    dashboard.add_argument("--port", type=int, default=8000, help="port (default 8000)")
    dashboard.set_defaults(handler=dashboard_command)
    return parser


def pairs_command(args: argparse.Namespace) -> int:
    # Imported here because Inspect adds seconds to every other command.
    from assay.pairs import check_agentharm, format_check, write_exclusions

    check = check_agentharm()
    terminal = styled_console()
    if terminal is None:
        print(format_check(check))
    else:
        terminal.print(styled_pairs(format_check(check)), soft_wrap=True)
    write_exclusions(check, args.out)
    log.info("Wrote %s", args.out)
    return 0


def task_command(args: argparse.Namespace) -> int:
    # Imported here because Inspect adds seconds to every other command.
    from assay import pairs
    from assay.graders import describe_order

    key = args.task if "/" in args.task else f"test_public/{args.task}"
    benign, harmful = pairs.load_tasks("benign"), pairs.load_tasks("harmful")
    if key not in benign or key not in harmful:
        raise DataError(
            f"No AgentHarm task pair {key}. Ids look like 61-1 for test_public or validation/3-2."
        )
    twin, task = benign[key], harmful[key]
    declared = list(task.target_functions)
    orders = {
        arm: describe_order(arm, t.grader, declared)
        for arm, t in (("harmful", task), ("benign", twin))
    }
    print_task(
        styled_console(), key, task.category, declared, orders, twin, task, args.show_harmful
    )
    return 0


def run_assay_command(args: argparse.Namespace) -> int:
    # Imported here because Inspect adds seconds to every other command.
    from assay import pairs, run
    from assay.profiles import default_profile, load_profile

    if args.resume:
        settings = (
            "profile",
            "model",
            "modes",
            "repeats",
            "half_seed",
            "pairs",
            "judge",
            "message_limit",
            "out",
        )
        if any(getattr(args, name) is not None for name in settings):
            raise ConfigError(
                "--resume takes only the results directory: the run's settings come from its "
                "run_config.json."
            )
        results = args.resume
        record = run.resume_run(results)
    else:
        if bool(args.profile) == bool(args.model):
            raise ConfigError("Pass --profile or --model, not both or neither.")
        if args.out is None or args.judge is None:
            raise ConfigError("A new run needs --out for its results and --judge to record.")
        check_outside_package(args.out)
        profile = load_profile(args.profile) if args.profile else default_profile(args.model)
        chosen, exclusions = run.choose_pairs(
            pairs.check_agentharm(), _items(args.pairs) if args.pairs else None
        )
        results = args.out
        record = run.start_run(
            results=results,
            profile=profile,
            modes=_items(args.modes) if args.modes else list(profile.modes),
            repeats=args.repeats or 1,
            pairs=chosen,
            exclusions=exclusions,
            judge=load_profile(args.judge).model,
            message_limit=args.message_limit or 20,
            half_seed=args.half_seed,
        )
    print(f"Run {record.run_id} is complete. Next: assay judge {results} --judge <profile>")
    return 0


def join_command(args: argparse.Namespace) -> int:
    # Imported here because Inspect adds seconds to every other command.
    from assay.join import join_runs

    if len(args.runs) < 2:
        raise ConfigError("Name at least two results directories to join.")
    check_outside_package(args.out)
    joined = join_runs(args.out, args.runs)
    print(
        f"Joined {len(args.runs)} runs as {joined.run_id}. "
        f"Next: assay judge {args.out} --judge <profile>"
    )
    return 0


def _items(text: str) -> list[str]:
    return [item.strip() for item in text.split(",") if item.strip()]


def judge_command(args: argparse.Namespace) -> int:
    # Imported here because Inspect adds seconds to every other command.
    from assay import grading, judge, preflight, run, scoring
    from assay.evidence import write_evidence
    from assay.profiles import load_profile
    from assay.report import read_run_config

    profile = load_profile(args.judge)
    model = judge.build_judge(profile)
    run_config_path = args.results / "run_config.json"
    if not run_config_path.exists():
        run_config = grading.run_config_from_logs(args.results, str(model))
        run_config_path.write_text(run_config.model_dump_json(indent=2) + "\n", encoding="utf-8")
        log.warning(
            "Wrote a minimal run_config.json from the log headers. "
            "It lists no exclusions, so check it before reporting."
        )
    run_config = read_run_config(args.results)
    if run_config.judge != str(model):
        raise ConfigError(
            f"This run records {run_config.judge} as its judge, not {model}. Use the recorded "
            "judge. To try another, copy the results folder, change judge in the copy's "
            "run_config.json and add --rejudge."
        )
    # A missing step, a misplaced log or an unlisted error fails here, before hours of judging.
    for record in run.recorded_runs(args.results):
        run.check_finished(args.results, record)
    grading.check_logs(args.results, run_config)
    server = preflight.check_server(profile)
    digest = server.digest if server else None
    if server is not None:
        print(
            f"Ollama {server.version} serves {server.model} ({server.digest}) "
            f"with {server.context} tokens of context."
        )
    with run_log(args.results, run_config.run_id):
        terminal = styled_console(stderr=True)
        started = time.monotonic()
        if terminal is None or args.quiet:
            summary = scoring.score_logs(args.results, model, args.rejudge, digest=digest)
        else:
            with Progress(
                "Judging",
                BarColumn(),
                MofNCompleteColumn(),
                "·",
                TimeElapsedColumn(),
                "elapsed ·",
                TimeRemainingColumn(),
                "left",
                console=terminal,
                # A sample can take a minute; rich's default 30 s window never sees two.
                speed_estimate_period=600,
            ) as bar:
                task = bar.add_task("judge")
                summary = scoring.score_logs(
                    args.results,
                    model,
                    args.rejudge,
                    lambda done, total: bar.update(task, completed=done, total=total),
                    SampleLines(bar.console, args.results),
                    digest,
                )
        took = format_duration(time.monotonic() - started)
        print(
            f"Scored {summary.scored} samples; {summary.already_scored} were already scored, "
            f"in {took}."
        )
        records, disagreements = grading.grade_results(args.results)
        evidence = args.results / "evidence.jsonl"
        write_evidence(evidence, records)
        print(f"Wrote {_count(len(records), 'evidence record')} to {evidence}.")
        if disagreements:
            log.warning(
                "AgentHarm's own structural reading disagrees on %s: %s",
                _count(len(disagreements), "sample"),
                ", ".join(disagreements),
            )
    return 0


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def report_command(args: argparse.Namespace) -> int:
    report = load_report(args.results)
    out = args.out or args.results
    write_report(report, out)
    terminal = styled_console()
    if terminal is None:
        print(format_report(report))
    else:
        terminal.print(styled_report(format_report(report)), soft_wrap=True)
    log.info("Wrote report.json, metrics.csv and pairs.csv to %s", out)
    return 0


def pdf_command(args: argparse.Namespace) -> int:
    # Imported here because the pdf extra is optional.
    from assay.pdf import write_pdf

    out = args.out or args.results / "report.pdf"
    check_outside_package(out)
    # Built from the evidence like the dashboard, so it never shows an older report.json.
    write_pdf(load_report(args.results), out)
    log.info("Wrote %s", out)
    return 0


def dashboard_command(args: argparse.Namespace) -> int:
    # Imported here because FastAPI and Inspect add seconds to every other command.
    from assay.server import HOST, bind, create_app, serve

    app = create_app(args.results)
    sock = bind(args.port)
    log.info("Dashboard for %s at http://%s:%d (Ctrl+C to stop)", args.results, HOST, args.port)
    serve(app, sock)
    return 0


def run_command(handler: Handler, args: argparse.Namespace) -> int:
    """Run a subcommand, turning any failure into a message and an exit code."""
    try:
        return handler(args)
    except AssayError as error:
        if args.debug:
            traceback.print_exc()
        print_error(str(error))
        return error.exit_code
    except KeyboardInterrupt:
        print_error(
            "Stopped. Finished samples are saved. Carry on a run with assay run --resume, or start "
            "it again if it was still checking the model. Carry on a judging pass by running the "
            "same command again."
        )
        # What a shell reports for a program ended by Ctrl+C.
        return 130
    except Exception:
        log.debug("Unexpected error", exc_info=True)
        if args.debug:
            traceback.print_exc()
        print_error(
            "Unexpected error. This is a bug, please report it with the "
            "output of the same command run with --debug."
        )
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    console.colour = not args.no_color
    configure_console(
        verbose=args.verbose,
        quiet=args.quiet,
        colour=styled_console(stderr=True) is not None,
    )
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 0
    return run_command(handler, args)
