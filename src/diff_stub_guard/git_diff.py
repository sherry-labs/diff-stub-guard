import os
import re
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .config import is_excluded
from .models import AnalysisError, Config, FileDiff

_DIFF_OPTIONS = ("--no-ext-diff", "--no-textconv", "--no-color", "-M")
_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_STATUS = {"A": "added", "M": "modified", "D": "removed", "R": "renamed", "T": "modified"}


class GitDiffError(RuntimeError):
    """Git could not produce a reliable comparison."""


@dataclass(slots=True)
class GitChanges:
    files: list[FileDiff]
    errors: list[AnalysisError]


def _git(root: Path, *args: str, missing_codes: tuple[int, ...] = ()) -> bytes | None:
    try:
        result = subprocess.run(
            ["git", "--literal-pathspecs", *args], cwd=root, capture_output=True, check=False
        )
    except OSError as exc:
        raise GitDiffError(str(exc)) from exc
    if result.returncode == 0:
        return result.stdout
    if result.returncode in missing_codes:
        return None
    raise GitDiffError(
        result.stderr.decode("utf-8", errors="replace").strip() or f"git {args[0]} failed"
    )


def _required(root: Path, *args: str) -> bytes:
    return _git(root, *args) or b""


def _path(raw: bytes) -> str:
    path = raw.decode("utf-8", errors="surrogateescape")
    return path.replace("\\", "/") if os.name == "nt" else path


def repository_root(path: Path) -> Path:
    return Path(_path(_required(path, "rev-parse", "--show-toplevel").rstrip(b"\r\n")))


def staged_config(root: Path) -> bytes | None:
    entries = _required(root, "ls-files", "--stage", "-z", "--", "pyproject.toml")
    if not entries:
        return None
    if any(
        entry.split(b"\t", 1)[0].rsplit(b" ", 1)[-1] != b"0" for entry in entries[:-1].split(b"\0")
    ):
        raise GitDiffError("the index contains unmerged entries")
    return _required(root, "show", ":pyproject.toml")


def _commit(root: Path, ref: str, *, optional: bool = False) -> str | None:
    raw = _git(
        root,
        "rev-parse",
        "--verify",
        "--end-of-options",
        f"{ref}^{{commit}}",
        missing_codes=(128,) if optional else (),
    )
    return raw.decode("ascii").strip() if raw else None


def _changes(raw: bytes) -> Iterator[tuple[str, str, str]]:
    fields = iter(raw.rstrip(b"\0").split(b"\0") if raw else ())
    for code in fields:
        status = code[:1].decode("ascii")
        original = _path(next(fields))
        path = _path(next(fields)) if status == "R" else original
        if status in _STATUS:
            yield _STATUS[status], original, path


def _text_paths(raw: bytes) -> set[tuple[str, str]]:
    fields = iter(raw[:-1].split(b"\0") if raw else ())
    paths = set()
    for field in fields:
        added, deleted, name = field.split(b"\t", 2)
        original = _path(name or next(fields))
        path = original if name else _path(next(fields))
        if added != b"-" and deleted != b"-":
            paths.add((original, path))
    return paths


def _line_changes(raw: bytes) -> tuple[frozenset[int], frozenset[int]]:
    added, deleted = set(), set()
    old_line = new_line = old_left = new_left = 0
    for line in raw.split(b"\n"):
        if match := _HUNK.match(line):
            old, old_count, new, new_count = match.groups()
            old_line, new_line = int(old), int(new)
            old_left, new_left = int(old_count or b"1"), int(new_count or b"1")
        elif line.startswith(b"+") and new_left:
            added.add(new_line)
            new_line += 1
            new_left -= 1
        elif line.startswith(b"-") and old_left:
            deleted.add(old_line)
            old_line += 1
            old_left -= 1
        elif line.startswith(b" ") and old_left and new_left:
            old_line += 1
            new_line += 1
            old_left -= 1
            new_left -= 1
    return frozenset(added), frozenset(deleted)


def _worktree_blob(root: Path, path: str) -> bytes:
    filename = root / path
    if filename.is_symlink():
        return os.readlink(filename).encode("utf-8", errors="surrogateescape")
    return filename.read_bytes()


def collect_changes(
    root: Path,
    *,
    staged: bool = False,
    base: str | None = None,
    head: str | None = None,
    config: Config | None = None,
) -> GitChanges:
    if _required(root, "diff", "--name-only", "--diff-filter=U", "-z", "--"):
        raise GitDiffError("the index contains unmerged entries")
    if (base is None) != (head is None) or (staged and base is not None):
        raise GitDiffError("choose either staged, working-tree, or both commit endpoints")

    before_ref: str | None = ""
    after_ref: str | None = None
    endpoints: list[str] = []
    if staged:
        before_ref = _commit(root, "HEAD", optional=True)
        if before_ref is None:
            branch = _git(root, "symbolic-ref", "--quiet", "HEAD", missing_codes=(1,))
            if (
                branch is None
                or _git(
                    root,
                    "show-ref",
                    "--verify",
                    "--quiet",
                    _path(branch.strip()),
                    missing_codes=(1,),
                )
                is not None
            ):
                raise GitDiffError("unable to resolve HEAD")
        after_ref = ""
        endpoints = ["--cached", *([before_ref] if before_ref else [])]
    elif base is not None and head is not None:
        before_ref = _commit(root, base)
        after_ref = _commit(root, head)
        assert before_ref is not None and after_ref is not None
        endpoints = [before_ref, after_ref]

    command = ("diff", *_DIFF_OPTIONS, *endpoints)
    changes = _changes(_required(root, *command, "--name-status", "-z", "--"))
    text_paths = _text_paths(_required(root, *command, "--numstat", "-z", "--"))
    result = GitChanges([], [])
    config = config or Config()
    for status, original, path in changes:
        if (
            (original, path) not in text_paths
            or not path.endswith((".py", ".pyi"))
            or is_excluded(path, config)
        ):
            continue
        try:
            before = None
            if status != "added" and before_ref is not None:
                before = _required(root, "show", f"{before_ref}:{original}").decode("utf-8")
            after = None
            if status != "removed":
                blob = (
                    _worktree_blob(root, path)
                    if after_ref is None
                    else _required(root, "show", f"{after_ref}:{path}")
                )
                after = blob.decode("utf-8")
        except UnicodeDecodeError as exc:
            result.errors.append(AnalysisError(path, f"invalid UTF-8 at byte {exc.start}"))
            continue
        except OSError as exc:
            raise GitDiffError(f"{path}: {exc}") from exc

        pathspecs = [original, path] if original != path else [path]
        added, deleted = _line_changes(
            _required(root, *command, "-U0", "--inter-hunk-context=0", "--", *pathspecs)
        )
        result.files.append(
            FileDiff(
                path, original if status != "added" else None, status, before, after, added, deleted
            )
        )
    return result
