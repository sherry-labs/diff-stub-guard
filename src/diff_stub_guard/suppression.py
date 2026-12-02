import io
import re
import tokenize

from .models import Finding

_DIRECTIVE = re.compile(
    r"^#\s*(?:dsg|diff-stub-guard)\s*:\s*ignore\b\s*(?:\[([^\]]*)\]|(?!\[))", re.I
)
_NOQA = re.compile(r"^#\s*noqa\s*:\s*(.*)$", re.I)
_RULE = re.compile(r"\bDSG\d{3}\b", re.I)


class Suppressions:
    def __init__(self, source: str):
        self.lines: dict[int, set[str] | None] = {}
        for token in tokenize.generate_tokens(io.StringIO(source.removeprefix("\ufeff")).readline):
            if token.type != tokenize.COMMENT:
                continue
            if directive := _DIRECTIVE.match(token.string):
                if directive.group(1) is None:
                    self.lines[token.start[0]] = None
                    continue
            elif not (directive := _NOQA.match(token.string)):
                continue
            self.lines[token.start[0]] = set(_RULE.findall(directive.group(1).upper()))

    def ignores(self, finding: Finding, def_line: int | None = None) -> bool:
        for line in (finding.line, def_line):
            if line is not None and line in self.lines:
                rules = self.lines[line]
                if rules is None or finding.rule_id in rules:
                    return True
        return False
