from difflib import SequenceMatcher
from textwrap import dedent

from diff_stub_guard import FileDiff, Finding, analyze_files


def change(
    path: str, before: str | None, after: str | None, *, before_path: str | None = None
) -> FileDiff:
    before = dedent(before).strip("\n") + "\n" if before else before
    after = dedent(after).strip("\n") + "\n" if after else after
    matcher = SequenceMatcher(
        a=(before or "").splitlines(), b=(after or "").splitlines(), autojunk=False
    )
    added, deleted = set(), set()
    for tag, left, left_end, right, right_end in matcher.get_opcodes():
        if tag != "equal":
            added.update(range(right + 1, right_end + 1))
            deleted.update(range(left + 1, left_end + 1))
    status = (
        "added"
        if before is None
        else "removed"
        if after is None
        else "renamed"
        if before_path
        else "modified"
    )
    return FileDiff(
        path,
        before_path or (path if before is not None else None),
        status,
        before,
        after,
        frozenset(added),
        frozenset(deleted),
    )


def findings(rule: str, *files: FileDiff) -> list[Finding]:
    result = analyze_files(files)
    assert not result.errors, result.errors
    return [finding for finding in result.findings if finding.rule_id == rule]
