from collections.abc import Iterable

from ._mocking import mock_findings
from .ast_utils import Source, is_test_file
from .config import is_excluded
from .models import AnalysisError, AnalysisResult, Config, FileDiff, Finding
from .rules import AnalyzedFile, local_findings
from .suppression import Suppressions


def finding_key(finding: Finding) -> tuple[str, int, str, str]:
    return finding.path, finding.line, finding.rule_id, finding.symbol


def analyze_files(files: Iterable[FileDiff], config: Config | None = None) -> AnalysisResult:
    """Analyze changed Python snapshots, including unchanged tests in touched files."""
    config = config or Config()
    result = AnalysisResult()
    parsed = []
    suppressions = {}
    stubs = set()
    for diff in files:
        if (
            diff.after_src is None
            or not diff.path.endswith((".py", ".pyi"))
            or is_excluded(diff.path, config)
        ):
            continue
        before = after = None
        for side, path, src in (
            ("before", diff.before_path or diff.path, diff.before_src),
            ("after", diff.path, diff.after_src),
        ):
            if src is None:
                continue
            try:
                snapshot = Source(path, src)
            except (SyntaxError, ValueError, RecursionError) as exc:
                message = (
                    f"line {exc.lineno}: {exc.msg}" if isinstance(exc, SyntaxError) else str(exc)
                )
                result.errors.append(
                    AnalysisError(diff.path, f"{side} snapshot ({path}): {message}")
                )
            else:
                if side == "before":
                    before = snapshot
                else:
                    after = snapshot
        if after is None or (diff.before_src is not None and before is None):
            continue
        result.files_analyzed += 1
        file = AnalyzedFile(diff, before, after, is_test_file(diff.path))
        parsed.append(file)
        suppress = Suppressions(diff.after_src)
        suppressions[diff.path] = suppress
        for finding in local_findings(file, config):
            info = after.functions.get(finding.symbol)
            def_line = (
                info.node.lineno
                if info and finding.rule_id in {"DSG001", "DSG002", "DSG004", "DSG005", "DSG006"}
                else None
            )
            if suppress.ignores(finding, def_line):
                continue
            if finding.rule_id == "DSG005":
                stubs.add((finding.path, finding.symbol))
            result.findings.append(finding)

    if (config.select is None or "DSG007" in config.select) and "DSG007" not in config.ignore:
        result.findings.extend(mock_findings(parsed, stubs, suppressions))
    result.findings = sorted(
        (
            finding
            for finding in result.findings
            if (config.select is None or finding.rule_id in config.select)
            and finding.rule_id not in config.ignore
        ),
        key=finding_key,
    )
    result.errors.sort(key=lambda error: (error.path, error.message))
    return result
