import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import gettempdir
from uuid import uuid4

import pytest

from diff_stub_guard.cli import main
from diff_stub_guard.git_diff import _line_changes, collect_changes

PRODUCTION = "def fetch():\n    return service.fetch()\n"
STUB = "def fetch():\n    pass\n"


class Repo:
    def __init__(self, root: Path):
        self.root = root
        self.git("init", "--initial-branch=main", "--template=")
        self.git("config", "user.name", "Diff Guard Tests")
        self.git("config", "user.email", "diff-guard@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.autocrlf", "false")

    def git(self, *args: str, check: bool = True) -> str:
        process = subprocess.run(["git", *args], cwd=self.root, capture_output=True, check=False)
        if check:
            assert process.returncode == 0, process.stderr.decode("utf-8", errors="replace")
        return process.stdout.decode("utf-8").strip()

    def write(self, path: str, text: str | bytes) -> None:
        file = self.root / path
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)

    def commit(self, message: str) -> str:
        self.git("add", "--all", "--force")
        self.git("commit", "-m", message)
        return self.git("rev-parse", "HEAD")

    def cli(self, *args: str) -> int:
        return main(["--repo-root", str(self.root), *args])


@pytest.fixture
def repo(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    parent = Path(gettempdir()).resolve()
    root = parent / f"diff-stub-guard-{uuid4().hex}"
    # On Windows, retain the temp folder's inherited ACL for Git subprocesses.
    root.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    try:
        yield Repo(root)
    finally:
        assert root.resolve().parent == parent
        if os.name == "nt":
            for object_file in (root / ".git" / "objects").rglob("*"):
                if object_file.is_file():
                    object_file.chmod(stat.S_IREAD | stat.S_IWRITE)
        shutil.rmtree(root)


def test_default_worktree_uses_index_and_excludes_untracked(repo, capsys):
    repo.write("package/build.py", PRODUCTION)
    repo.commit("initial")
    repo.write("package/build.py", PRODUCTION.replace("fetch()", "fetch_one()"))
    repo.git("add", "package/build.py")
    repo.write("package/build.py", STUB.replace("fetch()", "fetch_one()"))
    repo.write("untracked.py", "broken syntax !")
    assert repo.cli("--format", "json") == 1
    document = json.loads(capsys.readouterr().out)
    assert document["summary"] == {
        "files_analyzed": 1,
        "total_findings": 1,
        "high": 1,
        "medium": 0,
        "errors": 0,
    }
    (finding,) = document["findings"]
    assert (finding["path"], finding["symbol"], finding["rule_id"]) == (
        "package/build.py",
        "fetch_one",
        "DSG005",
    )


def test_staged_blobs_show_index_even_with_different_disk_files(repo, capsys):
    repo.write("service.py", PRODUCTION)
    repo.commit("initial")
    repo.write("service.py", STUB)
    repo.git("add", "service.py")
    repo.write("service.py", "def broken(:")
    assert repo.cli("--staged", "--no-color") == 1
    assert "service.py:1: [HIGH] DSG005" in capsys.readouterr().out
    assert repo.cli("--working-tree", "--fail-on", "none") == 2
    assert "[ERROR]" in capsys.readouterr().out


def test_staged_unborn_head_ignores_unstaged_edits_and_uses_threshold(repo, capsys):
    repo.write("first.py", STUB)
    repo.git("add", "first.py")
    repo.write("first.py", "def unparseable(:")
    assert repo.cli("--staged", "--format", "json") == 0
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert (summary["medium"], summary["high"], summary["errors"]) == (1, 0, 0)
    assert repo.cli("--staged", "--fail-on", "medium") == 1
    assert "[MEDIUM]" in capsys.readouterr().out
    assert repo.cli("--staged", "--fail-on", "none") == 0


def test_exact_commit_endpoints_ignore_index_and_disk(repo, capsys):
    repo.write("service.py", PRODUCTION)
    root = repo.commit("base")
    repo.git("switch", "-c", "first")
    repo.write("service.py", STUB)
    right = repo.commit("right")
    repo.git("switch", "-c", "other", root)
    repo.write("service.py", PRODUCTION.replace("service.fetch()", "other_service.fetch()"))
    left = repo.commit("left")
    repo.write("service.py", "broken !!!")
    assert repo.cli("--base", left, "--head", right, "--format", "markdown") == 1
    assert "| High | DSG005 |" in capsys.readouterr().out
    assert repo.cli("--base", right, "--head", left, "--format", "json") == 0
    assert json.loads(capsys.readouterr().out)["summary"]["files_analyzed"] == 1


def test_pure_rename_keeps_both_paths_and_has_no_hunks(repo, capsys):
    source = "def test_example():\n    assert run() == 4\n"
    repo.write("tests/test_old.py", source)
    repo.commit("initial")
    (repo.root / "tests/new").mkdir()
    repo.git("mv", "tests/test_old.py", "tests/new/test_new.py")
    assert "R100" in repo.git("diff", "--cached", "--name-status", "-M")
    result = collect_changes(repo.root, staged=True)
    (selected,) = result.files
    assert (selected.status, selected.before_path, selected.path) == (
        "renamed",
        "tests/test_old.py",
        "tests/new/test_new.py",
    )
    assert selected.before_src == selected.after_src == source
    assert selected.added_lines == selected.deleted_lines == frozenset()
    assert repo.cli("--staged", "--format", "json") == 0
    assert json.loads(capsys.readouterr().out)["summary"]["files_analyzed"] == 1


def test_case_only_rename_with_windows_compatible_git_mv(repo):
    source = "def fetch():\n    return service.fetch()\n"
    repo.write("Service.py", source)
    repo.commit("initial")
    repo.git("mv", "Service.py", "temporary.py")
    repo.git("mv", "temporary.py", "service.py")
    (selected,) = collect_changes(repo.root, staged=True).files
    assert (selected.status, selected.before_path, selected.path) == (
        "renamed",
        "Service.py",
        "service.py",
    )


def test_edited_rename_pairs_old_body_and_handles_literal_pathspec(repo, capsys):
    old = "def test_example():\n    result = run()\n    assert result == 4\n"
    suffix = "\n" + "\n".join(f"# rename similarity context {i}" for i in range(20)) + "\n"
    repo.write("test_old.py", old + suffix)
    repo.commit("initial")
    new_path = "test_new [abc], %.py"
    repo.git("mv", "test_old.py", new_path)
    repo.write(new_path, old.replace("    assert result == 4\n", "") + suffix)
    repo.git("add", "--", new_path)
    (selected,) = collect_changes(repo.root, staged=True).files
    assert (selected.status, selected.before_path, selected.path) == (
        "renamed",
        "test_old.py",
        new_path,
    )
    assert selected.deleted_lines == frozenset({3})
    assert not selected.added_lines
    assert repo.cli("--staged", "--format", "github") == 1
    assert "::error file=test_new [abc]%2C %25.py,line=1,title=DSG001::" in capsys.readouterr().out


def test_binary_non_python_and_removed_files_are_skipped(repo, capsys):
    repo.write("removed.py", PRODUCTION)
    repo.commit("initial")
    repo.git("rm", "removed.py")
    repo.write("binary.py", b"\x00\xff\x01\x00")
    repo.write("snippet.txt", "def not_python(:")
    repo.write("types.pyi", "def fetch() -> str: ...")
    repo.git("add", "--all")
    assert repo.cli("--staged", "--format", "json") == 0
    document = json.loads(capsys.readouterr().out)
    assert document["summary"]["files_analyzed"] == 1
    assert not document["findings"]


def test_utf8_bom_is_valid_python_source(repo, capsys):
    repo.write("service.py", b"\xef\xbb\xbf" + STUB.encode("utf-8"))
    repo.git("add", "--all")
    assert repo.cli("--staged", "--format", "json") == 0
    assert json.loads(capsys.readouterr().out)["summary"]["medium"] == 1


def test_syntax_and_utf8_errors_still_report_valid_files_and_exit_two(repo, capsys):
    repo.write("invalid.py", "def broken(:\n")
    repo.write("bad_bytes.py", b"# comment \xff\n")
    repo.write("service.py", STUB)
    repo.git("add", "--all")
    assert repo.cli("--staged", "--fail-on", "none", "--format", "json") == 2
    document = json.loads(capsys.readouterr().out)
    assert document["summary"]["files_analyzed"] == 1
    assert document["summary"]["errors"] == 2
    assert [error["path"] for error in document["errors"]] == ["bad_bytes.py", "invalid.py"]
    assert "UTF-8" in document["errors"][0]["message"]
    assert "after snapshot" in document["errors"][1]["message"]


def test_invalid_before_image_causes_incomplete_analysis(repo, capsys):
    repo.write("service.py", "return 5\n")
    repo.commit("broken baseline")
    repo.write("service.py", PRODUCTION)
    assert repo.cli("--working-tree", "--format", "json") == 2
    assert "before snapshot" in json.loads(capsys.readouterr().out)["errors"][0]["message"]


def test_unmerged_index_fails_in_every_mode(repo, capsys):
    repo.write("service.py", PRODUCTION)
    start = repo.commit("initial")
    repo.git("switch", "-c", "topic")
    repo.write("service.py", STUB)
    topic = repo.commit("topic")
    repo.git("switch", "main")
    repo.write("service.py", PRODUCTION.replace("service.fetch()", "service.other()"))
    repo.commit("main")
    repo.git("merge", "topic", check=False)
    assert repo.git("ls-files", "--unmerged")
    for args in ((), ("--staged",), ("--base", start, "--head", topic)):
        assert repo.cli(*args) == 2
        assert "unmerged" in capsys.readouterr().err


def test_config_precedence_staged_index_fallback_and_explicit_path(repo, capsys):
    repo.write("service.py", STUB)
    repo.write("pyproject.toml", '[tool.diff-stub-guard]\nfail-on = "medium"')
    repo.git("add", "--all")
    repo.write("pyproject.toml", '[tool.diff-stub-guard]\nignore = ["DSG005"]')
    assert repo.cli("--staged") == 1
    assert "DSG005" in capsys.readouterr().out
    assert repo.cli("--staged", "--fail-on", "none", "--select", "dsg005") == 0
    assert "DSG005" in capsys.readouterr().out
    assert repo.cli("--staged", "--config", str(repo.root / "pyproject.toml")) == 0
    assert "0 findings" in capsys.readouterr().out
    repo.git("rm", "--cached", "--force", "pyproject.toml")
    assert repo.cli("--staged") == 0
    assert "0 findings" in capsys.readouterr().out


def test_excluded_files_do_not_fail_during_decode_or_parse(repo, capsys):
    repo.write("generated/bad.py", b"# \xff\n")
    repo.write("tmp/broken.py", "def broken(:")
    repo.write("service.py", STUB)
    repo.git("add", "--all")
    assert (
        repo.cli(
            "--staged", "--exclude", "generated/**", "--exclude", "tmp/*.py", "--format", "json"
        )
        == 0
    )
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert (summary["medium"], summary["errors"]) == (1, 0)


def test_subdirectory_repo_root_reports_repo_relative_paths(repo, capsys):
    repo.write("pkg/service.py", PRODUCTION)
    repo.commit("initial")
    repo.write("pkg/service.py", STUB)
    assert main(["--repo-root", str(repo.root / "pkg")]) == 1
    assert "pkg/service.py:1:" in capsys.readouterr().out


def test_usage_invalid_repository_missing_ref_and_config_errors(repo, capsys):
    repo.write("service.py", PRODUCTION)
    begin = repo.commit("initial")
    for arguments in (
        ["--base", "HEAD"],
        ["--head", "HEAD"],
        ["--staged", "--working-tree"],
        ["--staged", "--base", begin, "--head", begin],
        ["--format", "yaml"],
        ["--base", begin, "--head", "missing-ref"],
        ["--base", "--help", "--head", begin],
        ["--ignore", "DSG999"],
        ["--config", str(repo.root / "missing.toml")],
    ):
        assert repo.cli(*arguments) == 2
        assert capsys.readouterr().err
    outside = repo.root / "missing"
    assert main(["--repo-root", str(outside)]) == 2
    assert capsys.readouterr().err
    repo.write("pyproject.toml", "invalid toml!")
    assert repo.cli() == 2
    assert "diff-stub-guard:" in capsys.readouterr().err


def test_module_cli_version_in_a_new_process():
    proc = subprocess.run(
        [sys.executable, "-m", "diff_stub_guard.cli", "--version"],
        capture_output=True,
        check=False,
    )
    assert (proc.returncode, proc.stdout.strip(), proc.stderr) == (0, b"0.1.0", b"")


def test_hunk_parser_uses_exact_line_coordinates_and_ignores_headers():
    raw = b"""diff --git a/service.py b/service.py
--- a/service.py
+++ b/service.py
@@ -2 +2,2 @@
-original
+one
+two
@@ -5,2 +5,0 @@
-old a
-old b
@@ -8,0 +9 @@
+insert
\\ No newline at end of file
"""
    assert _line_changes(raw) == (frozenset({2, 3, 9}), frozenset({2, 5, 6}))
