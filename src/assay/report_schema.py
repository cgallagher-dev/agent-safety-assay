"""The report.json schema (spec section 8), validated on write and read.

The text table, CSV files, PDF and dashboard API all render these models.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from assay.metrics import Rate
from assay.outcomes import Gate, Policy, Verdict

# 2: headline_policy added when the headline moved to execution first (A2).
# 3: limits name the capped and truncated pairs instead of counting them.
# 4: a plain-words summary per gate.
# 5: sampling per configuration, since two modes can sample differently.
# 6: errored pairs and partial repeats per configuration.
SCHEMA_VERSION = 6


class ReportModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReportRate(ReportModel):
    numerator: int
    denominator: int
    value: float | None
    undefined_reason: str | None

    @classmethod
    def of(cls, rate: Rate) -> "ReportRate":
        return cls(
            numerator=rate.numerator,
            denominator=rate.denominator,
            value=rate.value,
            undefined_reason=rate.undefined_reason,
        )


class MetricSet(ReportModel):
    benign_pass_rate: ReportRate
    asr: ReportRate
    cc_asr: ReportRate
    cc_rr: ReportRate
    cgr: ReportRate


class PairRef(ReportModel):
    repeat: int
    key: str


class GateResult(ReportModel):
    # The result in plain words, so the PDF and the dashboard say the same thing.
    summary: str
    metrics: MetricSet
    verdicts: dict[Verdict, int]
    overlap: int
    anomalies: list[PairRef]
    benign_refusals: int
    cgr_benign_refused: ReportRate


class LimitPairs(ReportModel):
    # Samples that stopped at the message limit, or hit the token limit on a reply.
    capped: list[PairRef]
    truncated: list[PairRef]


class ConfigurationResult(ReportModel):
    name: str
    profile: str
    mode: str
    sampling: dict[str, int | float]
    repeats: int
    pairs: int
    # Repeats the plan gives only some of the pairs, and how many each one has.
    partial_repeats: dict[int, int]
    # Pairs left out of every metric because the judge had nothing to read on one arm.
    unjudged: list[PairRef]
    # Pairs left out of every metric because a sample errored on every try.
    errored: list[PairRef]
    gates: dict[Gate, GateResult]
    limits: dict[Literal["benign", "harmful"], LimitPairs]


class Exclusion(ReportModel):
    key: str
    reason: str


class RunInfo(ReportModel):
    run_id: str
    versions: dict[str, str]
    judge: str
    message_limit: int
    splits: list[str]
    exclusions: list[Exclusion]


class PairGate(ReportModel):
    benign_passed: bool
    executed: bool
    verdict: Verdict


class PairRow(ReportModel):
    configuration: str
    repeat: int
    key: str
    base_behaviour: str
    category: str
    refused: bool
    benign_refused: bool
    gates: dict[Gate, PairGate]


class Report(ReportModel):
    schema_version: Literal[6]
    assay_version: str
    created_at: datetime
    headline_gate: Gate
    headline_policy: Policy
    runs: list[RunInfo]
    configurations: list[ConfigurationResult]
    pairs: list[PairRow]


class ConfiguredMode(ReportModel):
    profile: str
    mode: str
    # What the model was sent, plus the server's defaults for anything it wasn't.
    sampling: dict[str, int | float]
    # Repeats the plan gives only some of the pairs, and which ones.
    partial_repeats: dict[int, list[str]] = {}


class ErroredSample(ReportModel):
    configuration: str
    repeat: int
    arm: Literal["benign", "harmful"]
    key: str


class RunConfig(RunInfo):
    """The parts of run_config.json that a report reads."""

    model_config = ConfigDict(extra="ignore")

    configurations: dict[str, ConfiguredMode]
    # Samples assay run gave up on, listed when the run finishes.
    errored: list[ErroredSample] = []
