import json
from dataclasses import asdict
from html import escape

from . import __version__
from .analysis import finding_key
from .models import AnalysisError, AnalysisResult, Severity


def _summary(result: AnalysisResult) -> dict[str, int]:
    return {
        "files_analyzed": result.files_analyzed,
        "total_findings": len(result.findings),
        "high": sum(finding.severity == Severity.HIGH for finding in result.findings),
        "medium": sum(finding.severity == Severity.MEDIUM for finding in result.findings),
        "errors": len(result.errors),
    }


def _footer(result: AnalysisResult) -> str:
    summary = _summary(result)

    def count(key: str, noun: str) -> str:
        total = summary[key]
        return f"{total} {noun}{'' if total == 1 else 's'}"

    return (
        f"{count('files_analyzed', 'file')} analyzed, {count('total_findings', 'finding')} "
        f"({summary['high']} high, {summary['medium']} medium), {count('errors', 'error')}."
    )


def format_text(result: AnalysisResult, *, color: bool = False) -> str:
    lines = []
    for finding in sorted(result.findings, key=finding_key):
        label = f"[{finding.severity.value.upper()}]"
        if color:
            label = f"\x1b[{31 if finding.severity == Severity.HIGH else 33}m{label}\x1b[0m"
        lines.append(
            f"{finding.path}:{finding.line}: {label} {finding.rule_id} ({finding.rule_name}) "
            f"{finding.symbol}: {finding.message}"
        )
        if finding.before_snippet:
            lines.append(f"  - {finding.before_snippet}")
        if finding.after_snippet:
            lines.append(f"  + {finding.after_snippet}")
    lines.extend(f"{error.path}: [ERROR] {error.message}" for error in _sorted_errors(result))
    if lines:
        lines.append("")
    return "\n".join([*lines, _footer(result)])


def _sorted_errors(result: AnalysisResult) -> list[AnalysisError]:
    return sorted(result.errors, key=lambda error: (error.path, error.message))


def format_json(result: AnalysisResult) -> str:
    return json.dumps(
        {
            "version": __version__,
            "summary": _summary(result),
            "findings": [finding.to_dict() for finding in sorted(result.findings, key=finding_key)],
            "errors": [asdict(error) for error in _sorted_errors(result)],
        },
        indent=2,
    )


def _command_escape(value: str, *, property_value: bool = False) -> str:
    value = value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return value.replace(",", "%2C").replace(":", "%3A") if property_value else value


def format_github(result: AnalysisResult) -> str:
    lines = []
    for finding in sorted(result.findings, key=finding_key):
        level = "error" if finding.severity == Severity.HIGH else "warning"
        path = _command_escape(finding.path, property_value=True)
        message = _command_escape(finding.message)
        lines.append(
            f"::{level} file={path},line={finding.line},title={finding.rule_id}::{message}"
        )
    for error in _sorted_errors(result):
        path = _command_escape(error.path, property_value=True)
        lines.append(f"::error file={path},title=Analysis error::{_command_escape(error.message)}")
    return "\n".join(lines)


def _cell(value: str) -> str:
    return (
        escape(value, quote=False)
        .replace("|", "&#124;")
        .replace("\r\n", "<br>")
        .replace("\n", "<br>")
        .replace("\r", "<br>")
    )


def format_markdown(result: AnalysisResult) -> str:
    lines = ["## diff-stub-guard", "", _footer(result)]
    if result.findings or result.errors:
        lines.extend(["", "| Severity | Rule | Location | Message |", "| --- | --- | --- | --- |"])
    for finding in sorted(result.findings, key=finding_key):
        location = _cell(f"{finding.path}:{finding.line} ({finding.symbol})")
        lines.append(
            f"| {finding.severity.value.capitalize()} | {finding.rule_id} | <code>{location}</code> | {_cell(finding.message)} |"
        )
    for error in _sorted_errors(result):
        lines.append(
            f"| Error | Analysis | <code>{_cell(error.path)}</code> | {_cell(error.message)} |"
        )
    return "\n".join(lines)
