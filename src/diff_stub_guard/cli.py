import argparse
import sys
from pathlib import Path

from . import __version__, analyze_files
from .config import FAIL_LEVELS, ConfigError, load_config, merge_config, parse_config
from .formatters import format_github, format_json, format_markdown, format_text
from .git_diff import GitDiffError, collect_changes, repository_root, staged_config
from .models import Severity


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="diff-stub-guard",
        description="Check changed Python code for weakened tests and stubbed implementations.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--staged", action="store_true", help="compare HEAD with the index")
    mode.add_argument(
        "--working-tree",
        action="store_true",
        help="compare the index with tracked working-tree files (default)",
    )
    mode.add_argument("--base", help="base commit for an exact comparison")
    parser.add_argument("--head", help="head commit for an exact comparison")
    parser.add_argument("--format", choices=("text", "json", "github", "markdown"), default="text")
    parser.add_argument(
        "--fail-on", choices=FAIL_LEVELS, help="minimum severity for exit 1 (default: high)"
    )
    parser.add_argument("--select", help="comma-separated rule IDs to enable")
    parser.add_argument("--ignore", help="comma-separated rule IDs to ignore")
    parser.add_argument("--exclude", action="append", help="glob to exclude (repeatable)")
    parser.add_argument("--config", type=Path, help="path to an explicit pyproject.toml")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--no-color", action="store_true")
    parser.add_argument("--version", action="version", version=__version__)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
        if (args.base is None) != (args.head is None):
            parser.error("--base and --head must be supplied together")
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        root = repository_root(args.repo_root)
        if args.config is not None:
            config = load_config(args.config)
        else:
            indexed = staged_config(root) if args.staged else None
            config = (
                parse_config(indexed)
                if indexed is not None
                else load_config(root / "pyproject.toml", optional=True)
            )
        config = merge_config(
            config,
            select=args.select,
            ignore=args.ignore,
            exclude=args.exclude,
            fail_on=args.fail_on,
        )
        changes = collect_changes(
            root, staged=args.staged, base=args.base, head=args.head, config=config
        )
    except (GitDiffError, ConfigError) as exc:
        print(f"diff-stub-guard: {exc}", file=sys.stderr)
        return 2

    result = analyze_files(changes.files, config)
    result.errors.extend(changes.errors)
    if args.format == "text":
        report = format_text(result, color=not args.no_color and sys.stdout.isatty())
    else:
        report = {"json": format_json, "github": format_github, "markdown": format_markdown}[
            args.format
        ](result)
    if report:
        print(report)
    if result.errors:
        return 2
    if config.fail_on == "none":
        return 0
    return int(
        (config.fail_on == "medium" and bool(result.findings))
        or any(finding.severity == Severity.HIGH for finding in result.findings)
    )


if __name__ == "__main__":
    sys.exit(main())
