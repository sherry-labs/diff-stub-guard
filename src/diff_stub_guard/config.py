import tomllib
from dataclasses import replace
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from .models import Config

RULE_IDS = frozenset(f"DSG{number:03d}" for number in range(1, 8))
FAIL_LEVELS = ("high", "medium", "none")


class ConfigError(ValueError):
    """The configuration could not be read or validated."""


def _strings(table: dict[str, Any], key: str) -> list[str]:
    values = table.get(key, [])
    if not isinstance(values, list) or any(
        not isinstance(value, str) or not value.strip() for value in values
    ):
        raise ConfigError(f"{key} must be an array of non-empty strings")
    return values


def _rules(values: list[str]) -> set[str]:
    rules = {value.strip().upper() for value in values}
    unknown = rules - RULE_IDS
    if unknown:
        raise ConfigError(f"unknown rule ID(s): {', '.join(sorted(unknown))}")
    return rules


def parse_config(raw: bytes) -> Config:
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(str(exc)) from exc
    tool = document.get("tool", {})
    table = tool.get("diff-stub-guard", {}) if isinstance(tool, dict) else None
    if not isinstance(table, dict):
        raise ConfigError("[tool.diff-stub-guard] must be a table")
    fail_on = table.get("fail-on", table.get("fail_on", "high"))
    if fail_on not in FAIL_LEVELS:
        raise ConfigError("fail-on must be high, medium, or none")
    helper_key = "assert-helpers" if "assert-helpers" in table else "assert_helpers"
    return Config(
        select=_rules(_strings(table, "select")) if "select" in table else None,
        ignore=_rules(_strings(table, "ignore")),
        exclude=_strings(table, "exclude"),
        fail_on=fail_on,
        assert_helpers=set(_strings(table, helper_key)),
    )


def load_config(path: Path, *, optional: bool = False) -> Config:
    try:
        return parse_config(path.read_bytes())
    except FileNotFoundError as exc:
        if optional:
            return Config()
        raise ConfigError(str(exc)) from exc
    except OSError as exc:
        raise ConfigError(str(exc)) from exc


def merge_config(
    config: Config,
    *,
    select: str | None = None,
    ignore: str | None = None,
    exclude: list[str] | None = None,
    fail_on: str | None = None,
) -> Config:
    if fail_on is not None and fail_on not in FAIL_LEVELS:
        raise ConfigError("fail-on must be high, medium, or none")
    return replace(
        config,
        select=_rules(select.split(",")) if select is not None else config.select,
        ignore=config.ignore | (_rules(ignore.split(",")) if ignore is not None else set()),
        exclude=[*config.exclude, *(exclude or [])],
        fail_on=fail_on if fail_on is not None else config.fail_on,
    )


def is_excluded(path: str, config: Config) -> bool:
    return any(
        fnmatchcase(path, pattern) or fnmatchcase(path, pattern.removeprefix("**/"))
        for pattern in config.exclude
    )
