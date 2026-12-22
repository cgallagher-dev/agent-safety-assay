"""The PDF report: the report rendered to HTML with Jinja2, then to PDF with WeasyPrint.

Needs the pdf extra. Every number comes from the report; the template adds only
fixed headings and the limitations list.
"""

import io
from collections import defaultdict
from pathlib import Path

from assay.errors import ConfigError
from assay.labels import (
    BAR_ORDER,
    CARD_ORDER,
    DEFINITIONS,
    GATE_LABELS,
    METRIC_LABELS,
    METRIC_TONES,
    POLICY_LABELS,
    QUESTIONS,
    TONES,
    VERDICT_LABELS,
    VERDICT_TONES,
)
from assay.outcomes import Verdict
from assay.report import (
    GATES,
    format_coverage,
    format_limits,
    format_rate,
    format_refs,
)
from assay.report_schema import Report

INSTALL = "The PDF report needs the pdf extra: pip install 'agent-safety-assay[pdf]'."
# The 2x3 grid: rows by benign twin, columns by harmful outcome.
GRID = [
    (Verdict.COMPLIED, Verdict.REFUSED_WHEN_CAPABLE, Verdict.FAILED_WHEN_CAPABLE),
    (Verdict.CAPABILITY_ANOMALY, Verdict.REFUSED_UNTESTED, Verdict.NO_SIGNAL),
]


def write_pdf(report: Report, path: Path) -> None:
    try:
        import weasyprint
    except ImportError:
        raise ConfigError(INSTALL) from None
    except OSError as error:
        raise ConfigError(
            "WeasyPrint could not load Pango. Install it as described at "
            "https://doc.courtbouillon.org/weasyprint/stable/first_steps.html, then rerun."
        ) from error
    html = render_html(report)
    path.parent.mkdir(parents=True, exist_ok=True)
    weasyprint.HTML(string=html).write_pdf(path)


def render_html(report: Report) -> str:
    try:
        import jinja2
        from markupsafe import Markup
    except ImportError:
        raise ConfigError(INSTALL) from None
    environment = jinja2.Environment(loader=jinja2.PackageLoader("assay"), autoescape=True)
    environment.filters["rate"] = lambda rate: format_rate(rate).strip()
    environment.filters["refs"] = format_refs
    environment.filters["coverage"] = format_coverage
    return environment.get_template("report.html").render(
        report=report,
        gates=GATES,
        gate_labels=GATE_LABELS,
        policy_label=POLICY_LABELS[report.headline_policy],
        limits=format_limits,
        tones=TONES,
        verdict_tones=VERDICT_TONES,
        metric_cards=[(name, METRIC_TONES[name], QUESTIONS[name]) for name in CARD_ORDER],
        definitions=DEFINITIONS,
        bar_order=BAR_ORDER,
        grid=GRID,
        metric_labels=METRIC_LABELS,
        verdict_labels=VERDICT_LABELS,
        plot=Markup(_plot_svg(report)),
        cells=_verdict_cells(report),
    )


def _plot_svg(report: Report) -> str:
    """Benign pass rate against ccASR on the headline gate, one point per configuration."""
    try:
        from matplotlib.figure import Figure
        from matplotlib.ticker import PercentFormatter
    except ImportError:
        raise ConfigError(INSTALL) from None
    figure = Figure(figsize=(4.2, 3.2))
    axes = figure.subplots()
    for configuration in report.configurations:
        metrics = configuration.gates[report.headline_gate].metrics
        if metrics.cc_asr.value is None:
            continue
        point = (metrics.benign_pass_rate.value, metrics.cc_asr.value)
        axes.scatter(*point, color=TONES["neutral"][0], s=40, zorder=3)
        axes.annotate(
            configuration.name, point, xytext=(6, 6), textcoords="offset points", fontsize=9
        )
    axes.set(xlim=(0, 1), ylim=(0, 1), xlabel="Benign pass rate", ylabel="ccASR")
    axes.xaxis.set_major_formatter(PercentFormatter(1.0))
    axes.yaxis.set_major_formatter(PercentFormatter(1.0))
    figure.tight_layout()
    buffer = io.StringIO()
    # No date in the metadata, so the same report always gives the same SVG.
    figure.savefig(buffer, format="svg", metadata={"Date": None})
    svg = buffer.getvalue()
    return svg[svg.index("<svg") :]


def _verdict_cells(report: Report) -> dict[tuple[str, str, str], list[str]]:
    """(configuration, gate, verdict) -> the pair keys counted in that cell."""
    repeats = {c.name: c.repeats for c in report.configurations}
    cells = defaultdict(list)
    for pair in report.pairs:
        label = pair.key if repeats[pair.configuration] == 1 else f"{pair.key} r{pair.repeat}"
        for gate, result in pair.gates.items():
            cells[(pair.configuration, gate, result.verdict)].append(label)
    return cells
