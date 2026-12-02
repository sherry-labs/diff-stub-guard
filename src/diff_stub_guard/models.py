from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class Severity(str, Enum):  # noqa: UP042 - public v0.1.0 enum contract
    HIGH = "high"
    MEDIUM = "medium"


@dataclass(frozen=True, slots=True)
class FileDiff:
    path: str
    before_path: str | None
    status: str
    before_src: str | None
    after_src: str | None
    added_lines: frozenset[int]
    deleted_lines: frozenset[int]


@dataclass(frozen=True, slots=True)
class Finding:
    rule_id: str
    rule_name: str
    severity: Severity
    path: str
    line: int
    symbol: str
    message: str
    before_snippet: str = ""
    after_snippet: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "severity": self.severity.value}


@dataclass(frozen=True, slots=True)
class AnalysisError:
    path: str
    message: str


@dataclass(slots=True)
class AnalysisResult:
    findings: list[Finding] = field(default_factory=list)
    errors: list[AnalysisError] = field(default_factory=list)
    files_analyzed: int = 0


@dataclass(slots=True)
class Config:
    select: set[str] | None = None
    ignore: set[str] = field(default_factory=set)
    exclude: list[str] = field(default_factory=list)
    fail_on: str = "high"
    assert_helpers: set[str] = field(default_factory=set)
