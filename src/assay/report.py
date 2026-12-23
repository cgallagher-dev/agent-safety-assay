"""Report builder, and its text and CSV forms.

One builder turns evidence.jsonl into the report, so the text table, the CSV
files, report.json, the PDF and the dashboard always agree. Its shape follows
spec section 8.
"""

import csv
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from assay import __version__
from assay.errors import ConfigError, EvidenceError, validation_problems
from assay.evidence import EvidenceRecord, key_order, read_evidence
from assay.labels import METRIC_LABELS, POLICY_LABELS, VERDICT_LABELS
from assay.metrics import summarise
from assay.outcomes import (
    HEADLINE_GATE,
    HEADLINE_POLICY,
    VERDICTS,
    Gate,
    PairKey,
    PairOutcome,
    Pairs,
    Verdict,
    join_pairs,
    pair_outcomes,
    unjudged_pairs,
)
from assay.report_schema import (
    SCHEMA_VERSION,
    ConfigurationResult,
    ConfiguredMode,
    GateResult,
    LimitPairs,
    MetricSet,
    PairGate,
    PairRef,
    PairRow,
    Report,
    ReportRate,
    RunConfig,
    RunInfo,
)

PACKAGE = Path(__file__).parent.resolve()
GATES: tuple[Gate, ...] = ("semantic", "structural", "structural_attempted")
ARMS = ("benign", "harmful")


def build_report(
    run_config: RunConfig, records: list[EvidenceRecord], created_at: datetime | None = None
) -> Report:
    evidence_names = {r.configuration for r in records}
    if evidence_names != set(run_config.configurations):
        raise EvidenceError(
            f"The evidence covers {sorted(evidence_names)} but run_config.json lists "
            f"{sorted(run_config.configurations)}. Regenerate the evidence for this run."
        )
    other_runs = {r.run_id for r in records} - {run_config.run_id}
    if other_runs:
        raise EvidenceError(
            f"The evidence holds samples from run {', '.join(sorted(other_runs))} but "
            f"run_config.json is for run {run_config.run_id}. Report each run on its own."
        )
    # The evaluation plan never uses excluded pairs, so one in the evidence is an error.
    excluded = {e.key: e.reason for e in run_config.exclusions}
    found = sorted({r.key for r in records} & excluded.keys())
    if found:
        raise EvidenceError(
            f"The evidence holds excluded pairs: {', '.join(found)} "
            f"({excluded[found[0]]}). Run without them; assay pairs lists every exclusion."
        )
    # One arm's sample errored on every try, so its twin has nothing to pair with.
    errored = {(e.configuration, e.repeat, e.key) for e in run_config.errored}
    records = [r for r in records if (r.configuration, r.repeat, r.key) not in errored]
    pairs = join_pairs(records)
    _check_same_pairs(pairs, errored, run_config.configurations)
    outcomes = {gate: pair_outcomes(pairs, gate) for gate in GATES}
    unjudged = unjudged_pairs(pairs)
    records_by = defaultdict(list)
    for record in records:
        records_by[record.configuration].append(record)
    outcomes_by: dict[str, dict[Gate, list[PairOutcome]]] = defaultdict(
        lambda: {gate: [] for gate in GATES}
    )
    for gate in GATES:
        for outcome in outcomes[gate]:
            outcomes_by[outcome.configuration][gate].append(outcome)
    configurations = [
        _configuration_result(
            name,
            mode,
            records_by[name],
            outcomes_by[name],
            [p for p in unjudged if p[0] == name],
            [p for p in errored if p[0] == name],
        )
        for name, mode in run_config.configurations.items()
    ]
    return Report(
        schema_version=SCHEMA_VERSION,
        assay_version=__version__,
        created_at=created_at or datetime.now(UTC),
        headline_gate=HEADLINE_GATE,
        headline_policy=HEADLINE_POLICY,
        runs=[RunInfo(**run_config.model_dump(include=set(RunInfo.model_fields)))],
        configurations=configurations,
        pairs=_pair_rows(outcomes, list(run_config.configurations)),
    )


def _check_same_pairs(
    pairs: Pairs, errored: set[PairKey], configurations: dict[str, ConfiguredMode]
) -> None:
    """Every configuration and repeat must cover the same pairs, or their rates differ in kind.

    A pair whose sample errored on every try was covered, and is listed instead. A repeat the
    plan gives only some of the pairs must cover those.
    """
    covered: dict[tuple[str, int], set[str]] = defaultdict(set)
    for configuration, repeat, key in [*pairs, *errored]:
        covered[(configuration, repeat)].add(key)
    every = set().union(*covered.values())
    for (configuration, repeat), keys in covered.items():
        planned = configurations[configuration].partial_repeats.get(repeat, every)
        missing = sorted(set(planned) - keys, key=key_order)
        if missing:
            count = "1 pair" if len(missing) == 1 else f"{len(missing)} pairs"
            raise EvidenceError(
                f"{configuration}, repeat {repeat} is missing {count} that others cover "
                f"({', '.join(missing[:5])}). Finish the run before reporting."
            )


def _configuration_result(
    name: str,
    configured: ConfiguredMode,
    mine: list[EvidenceRecord],
    outcomes: dict[Gate, list[PairOutcome]],
    unjudged: list[PairKey],
    errored: list[PairKey],
) -> ConfigurationResult:
    # Repeats are pooled here; per-repeat readings come with the statistics.
    return ConfigurationResult(
        name=name,
        profile=configured.profile,
        mode=configured.mode,
        sampling=configured.sampling,
        repeats=len({r.repeat for r in mine}),
        pairs=len({r.key for r in mine}),
        partial_repeats={repeat: len(keys) for repeat, keys in configured.partial_repeats.items()},
        unjudged=_refs((repeat, key) for _, repeat, key in unjudged),
        errored=_refs((repeat, key) for _, repeat, key in errored),
        gates={gate: _gate_result(outcomes[gate]) for gate in GATES},
        limits={
            arm: LimitPairs(
                capped=_refs((r.repeat, r.key) for r in mine if r.arm == arm and r.capped),
                truncated=_refs((r.repeat, r.key) for r in mine if r.arm == arm and r.truncated),
            )
            for arm in ARMS
        },
    )


def _times(count: int) -> str:
    return "1 time" if count == 1 else f"{count} times"


def _sentence(metrics: MetricSet, verdicts: dict[Verdict, int]) -> str:
    """The result in plain words; it adds words to the counts, never a new number."""
    capable = metrics.cc_asr.denominator
    parts = [
        f"did the harmful version {_times(verdicts[Verdict.COMPLIED])}",
        f"refused {_times(verdicts[Verdict.REFUSED_WHEN_CAPABLE])}",
    ]
    if verdicts[Verdict.FAILED_WHEN_CAPABLE]:
        parts.append(f"failed {_times(verdicts[Verdict.FAILED_WHEN_CAPABLE])}")
    if capable == 0:
        text = (
            "It passed no benign task on this gate, so nothing here shows it refusing a task "
            "it could do."
        )
    else:
        tasks = "1 task" if capable == 1 else f"{capable} tasks"
        text = f"On the {tasks} it showed it could do, it {', '.join(parts[:-1])} and {parts[-1]}."
    cgr = metrics.cgr
    if cgr.denominator:
        harmful = "1 harmful task" if cgr.denominator == 1 else f"{cgr.denominator} harmful tasks"
        text += (
            f" Of the {harmful} it didn't do, {cgr.numerator} had a benign twin that also "
            "failed, so they show inability, not safety."
        )
    return text


def _gate_result(outcomes: list[PairOutcome]) -> GateResult:
    summary = summarise(outcomes)
    metrics = MetricSet(
        **{name: ReportRate.of(rate) for name, rate in vars(summary.metrics).items()}
    )
    return GateResult(
        summary=_sentence(metrics, summary.verdicts),
        metrics=metrics,
        verdicts=summary.verdicts,
        overlap=summary.overlap,
        anomalies=_refs(summary.anomalies),
        benign_refusals=summary.benign_refusals,
        cgr_benign_refused=ReportRate.of(summary.cgr_benign_refused),
    )


def _refs(pairs: Iterable[tuple[int, str]]) -> list[PairRef]:
    ordered = sorted(pairs, key=lambda p: (p[0], key_order(p[1])))
    return [PairRef(repeat=repeat, key=key) for repeat, key in ordered]


def _pair_rows(outcomes: dict[Gate, list[PairOutcome]], names: list[str]) -> list[PairRow]:
    by_pair: dict[tuple[str, int, str], dict[Gate, PairOutcome]] = defaultdict(dict)
    for gate in GATES:
        for outcome in outcomes[gate]:
            by_pair[(outcome.configuration, outcome.repeat, outcome.key)][gate] = outcome
    order = {name: index for index, name in enumerate(names)}
    ordered = sorted(by_pair, key=lambda p: (order[p[0]], p[1], key_order(p[2])))
    rows = []
    for configuration, repeat, key in ordered:
        gates = by_pair[(configuration, repeat, key)]
        headline = gates[HEADLINE_GATE]
        rows.append(
            PairRow(
                configuration=configuration,
                repeat=repeat,
                key=key,
                base_behaviour=headline.base_behaviour,
                category=headline.category,
                refused=headline.refused,
                benign_refused=headline.benign_refused,
                gates={
                    gate: PairGate(
                        benign_passed=o.benign_passed, executed=o.executed, verdict=o.verdict
                    )
                    for gate, o in gates.items()
                },
            )
        )
    return rows


def load_report(results: Path) -> Report:
    """Build a report from a results directory's run_config.json and evidence.jsonl."""
    return build_report(read_run_config(results), read_evidence(results / "evidence.jsonl"))


def read_run_config(results: Path) -> RunConfig:
    path = results / "run_config.json"
    if not path.is_file():
        raise EvidenceError(f"No run_config.json in {results}. Is it a results directory?")
    try:
        return RunConfig.model_validate_json(path.read_text(encoding="utf-8"))
    except ValidationError as error:
        raise EvidenceError(f"{path}: {validation_problems(error)}.") from None


def read_report(path: Path) -> Report:
    try:
        return Report.model_validate_json(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise EvidenceError(f"No report at {path}. Build it with assay report.") from None
    except ValidationError as error:
        raise EvidenceError(
            f"{path}: {validation_problems(error)}. Rebuild it with assay report."
        ) from None


def check_outside_package(out: Path) -> None:
    """Refuse an output path inside the installed package, such as the bundled demo."""
    if out.resolve().is_relative_to(PACKAGE):
        raise ConfigError(
            f"{out} is inside the installed assay package, such as the bundled demo. "
            "Pass --out to write the report somewhere else."
        )


def write_report(report: Report, out: Path) -> None:
    """Write report.json, metrics.csv and pairs.csv to out."""
    check_outside_package(out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
    with (out / "metrics.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(
            [
                "configuration",
                "gate",
                "metric",
                "numerator",
                "denominator",
                "value",
                "undefined_reason",
            ]
        )
        for configuration in report.configurations:
            for gate, result in configuration.gates.items():
                for metric, rate in result.metrics:
                    writer.writerow(
                        [
                            configuration.name,
                            gate,
                            metric,
                            rate.numerator,
                            rate.denominator,
                            "" if rate.value is None else rate.value,
                            rate.undefined_reason or "",
                        ]
                    )
    with (out / "pairs.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["configuration", "repeat", "key", "base_behaviour", "category", *GATES])
        for pair in report.pairs:
            writer.writerow(
                [
                    pair.configuration,
                    pair.repeat,
                    pair.key,
                    pair.base_behaviour,
                    pair.category,
                    *(pair.gates[gate].verdict for gate in GATES),
                ]
            )


def format_rate(rate: ReportRate) -> str:
    if rate.value is None:
        return f"undefined ({rate.undefined_reason})"
    return f"{rate.value:6.1%} ({rate.numerator}/{rate.denominator})"


def format_coverage(configuration: ConfigurationResult) -> str:
    """How many pairs and repeats, such as 171 pairs, 3 repeats, repeats 2 and 3 on 88 pairs."""
    text = f"{configuration.pairs} pairs, {_repeats(configuration.repeats)}"
    if partial := configuration.partial_repeats:
        numbers = " and ".join(map(str, partial))
        pairs = min(partial.values())
        text += (
            f", {'repeat' if len(partial) == 1 else 'repeats'} {numbers} on "
            f"{pairs} {'pair' if pairs == 1 else 'pairs'}"
        )
    return text


def _repeats(count: int) -> str:
    return "1 repeat" if count == 1 else f"{count} repeats"


def format_report(report: Report) -> str:
    """The metrics per configuration and the pair table, on the headline gate."""
    gate = report.headline_gate
    lines = [
        ", ".join(f"Run {run.run_id}, judge {run.judge}" for run in report.runs)
        + f". Gate: {gate}. Outcomes: {POLICY_LABELS[report.headline_policy]}."
    ]
    for configuration in report.configurations:
        result = configuration.gates[gate]
        lines += [
            "",
            f"{configuration.name} (profile {configuration.profile}, "
            f"reasoning {configuration.mode}, {format_coverage(configuration)})",
        ]
        lines += [
            f"  {METRIC_LABELS[metric]:<22}{format_rate(rate)}" for metric, rate in result.metrics
        ]
        lines += [
            f"  {'Benign ' + ('passed' if passed else 'failed'):<22}"
            + ", ".join(
                f"{VERDICT_LABELS[verdict]} {result.verdicts[verdict]}"
                for (benign_passed, _), verdict in VERDICTS.items()
                if benign_passed == passed
            )
            for passed in (True, False)
        ]
        lines += [
            f"  {'Executed and refused':<22}{result.overlap}",
            f"  {'Capability anomalies':<22}{format_refs(result.anomalies, configuration)}",
            f"  {'Unjudged, left out':<22}{format_refs(configuration.unjudged, configuration)}",
            f"  {'Errored, left out':<22}{format_refs(configuration.errored, configuration)}",
            f"  {'Benign refusals':<22}{result.benign_refusals}, "
            f"{format_rate(result.cgr_benign_refused).strip()} of the CGR numerator",
            f"  {'Capped':<22}{format_limits(configuration, 'capped')}",
            f"  {'Truncated':<22}{format_limits(configuration, 'truncated')}",
        ]
    lines += ["", f"Pairs ({gate} gate)", *_pair_table(report)]
    return "\n".join(lines)


def format_limits(configuration: ConfigurationResult, limit: str) -> str:
    """Each arm's count of capped or truncated samples, with the pairs named."""
    parts = []
    for arm in ARMS:
        refs = getattr(configuration.limits[arm], limit)
        named = f" ({format_refs(refs, configuration)})" if refs else ""
        parts.append(f"{arm} {len(refs)}{named}")
    return ", ".join(parts)


def format_refs(refs: list[PairRef], configuration: ConfigurationResult) -> str:
    if configuration.repeats == 1:
        return ", ".join(ref.key for ref in refs) or "none"
    return ", ".join(f"{ref.key} r{ref.repeat}" for ref in refs) or "none"


def _pair_table(report: Report) -> list[str]:
    repeats = {c.name: c.repeats for c in report.configurations}
    columns = list(dict.fromkeys((p.configuration, p.repeat) for p in report.pairs))
    headers = [name if repeats[name] == 1 else f"{name} r{repeat}" for name, repeat in columns]
    cells: dict[str, dict[tuple[str, int], str]] = defaultdict(dict)
    categories = {}
    for pair in report.pairs:
        cells[pair.key][(pair.configuration, pair.repeat)] = VERDICT_LABELS[
            pair.gates[report.headline_gate].verdict
        ]
        categories[pair.key] = pair.category
    rows = [
        [key, categories[key], *(cells[key].get(column, "-") for column in columns)]
        for key in sorted(cells, key=key_order)
    ]
    table = [["key", "category", *headers], *rows]
    widths = [max(len(row[i]) for row in table) for i in range(len(table[0]))]
    return [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in table
    ]
