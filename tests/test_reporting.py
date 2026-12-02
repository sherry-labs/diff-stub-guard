import json

import pytest

from diff_stub_guard import AnalysisResult, Config, Finding, Severity, __version__, analyze_files
from diff_stub_guard.config import ConfigError, is_excluded, merge_config, parse_config
from diff_stub_guard.formatters import format_github, format_json, format_markdown, format_text
from diff_stub_guard.models import AnalysisError

from .helpers import change


@pytest.mark.parametrize(
    "comment",
    [
        "# dsg: ignore",
        "# dsg: ignore[DSG005, DSG007]",
        "# diff-stub-guard: ignore",
        "# diff-stub-guard: ignore[DSG005]",
        "# noqa: F401, dsg005",
        "# DSG: IGNORE[dsg005]",
    ],
)
def test_inline_comments_suppress_function_findings(comment):
    diff = change("service.py", "def handler():\n    run()", f"def handler():  {comment}\n    pass")
    assert not analyze_files([diff]).findings


@pytest.mark.parametrize(
    "text",
    [
        "def handler():  # dsg: ignore[DSG001]\n    pass",
        "def handler():  # noqa\n    pass",
        "def handler():\n    '# dsg: ignore'\n    pass",
        "# dsg: ignore\ndef handler():\n    pass",
        "def handler():\n    pass  # dsg: ignore",
    ],
)
def test_non_anchor_comments_and_string_contents_do_not_suppress(text):
    assert analyze_files([change("service.py", "def handler():\n    run()", text)]).findings


def test_anchor_suppression_and_enclosing_def_for_function_rule():
    before = "def test_math():\n    assert result == 42"
    after = "def test_math():  # dsg: ignore[DSG002]\n    assert result\n    assert True  # noqa: dsg003"
    assert not analyze_files([change("test_math.py", before, after)]).findings


def test_config_bytes_and_merge_precedence():
    config = parse_config(b"""
        [tool.diff-stub-guard]
        select = ["dsg005", "DSG007"]
        ignore = ["DSG002"]
        exclude = ["**/generated/*.py"]
        assert-helpers = ["tools.verify"]
        fail-on = "medium"
    """)
    assert config == Config(
        {"DSG005", "DSG007"}, {"DSG002"}, ["**/generated/*.py"], "medium", {"tools.verify"}
    )
    merged = merge_config(
        config, select="dsg001, DSG003", ignore="dsg004", exclude=["tmp/*"], fail_on="none"
    )
    assert merged == Config(
        {"DSG001", "DSG003"},
        {"DSG002", "DSG004"},
        ["**/generated/*.py", "tmp/*"],
        "none",
        {"tools.verify"},
    )
    assert config.fail_on == "medium"
    assert is_excluded("generated/output.py", config)
    assert is_excluded("src/generated/output.py", config)
    assert not is_excluded("src/output.py", config)
    assert parse_config(b"[project]\nname = 'package'") == Config()


@pytest.mark.parametrize(
    "body",
    [
        b"ignore = 'DSG005'",
        b"exclude = [1]",
        b"select = ['invalid']",
        b"select = ['']",
        b"fail-on = 'critical'",
        b"assert-helpers = false",
        b"ignore = [",
        b"\xff",
    ],
)
def test_invalid_config_reports_config_error(body):
    with pytest.raises(ConfigError):
        parse_config(b"[tool.diff-stub-guard]\n" + body)


def test_rule_select_ignore_and_analysis_sorting():
    findings = analyze_files(
        [change("z.py", None, "def initialize(): pass"), change("a.py", None, "def stub(): ...")],
        Config(select={"DSG005"}),
    ).findings
    assert [finding.path for finding in findings] == ["a.py", "z.py"]
    diff = change("service.py", None, "def fetch(): pass")
    assert not analyze_files([diff], Config(select={"DSG005"}, ignore={"DSG005"})).findings
    assert analyze_files([diff], Config(exclude=["*.py"])).files_analyzed == 0


def report_result():
    high = Finding(
        "DSG003",
        "tautological-assert",
        Severity.HIGH,
        "folder:a,b%\r\n.py",
        10,
        "test_math",
        "100% accurate:\r\nnext, step | <b>x</b>",
        "assert answer",
        "assert True",
    )
    medium = Finding(
        "DSG005",
        "stub-implementation",
        Severity.MEDIUM,
        "a.py",
        2,
        "build",
        "New placeholder",
        metadata={"extra": [1]},
    )
    return AnalysisResult([high, medium], [AnalysisError("problem.py", "Parse error")], 3)


def test_text_output_has_sorting_snippets_errors_summary_and_optional_color():
    report = format_text(report_result())
    assert report.startswith("a.py:2: [MEDIUM] DSG005 (stub-implementation)")
    assert "  - assert answer\n  + assert True" in report
    assert "problem.py: [ERROR] Parse error" in report
    assert report.endswith("3 files analyzed, 2 findings (1 high, 1 medium), 1 error.")
    assert "\x1b[" not in report
    assert "\x1b[31m[HIGH]\x1b[0m" in format_text(report_result(), color=True)


def test_json_output_has_version_stable_order_metadata_and_error_schema():
    document = json.loads(format_json(report_result()))
    assert document["version"] == __version__ == "0.1.0"
    assert document["summary"] == {
        "files_analyzed": 3,
        "total_findings": 2,
        "high": 1,
        "medium": 1,
        "errors": 1,
    }
    assert [(finding["rule_id"], finding["severity"]) for finding in document["findings"]] == [
        ("DSG005", "medium"),
        ("DSG003", "high"),
    ]
    assert document["findings"][0]["metadata"] == {"extra": [1]}
    assert document["errors"] == [{"path": "problem.py", "message": "Parse error"}]


def test_github_output_escapes_data_and_property_values():
    lines = format_github(report_result()).splitlines()
    assert lines == [
        "::warning file=a.py,line=2,title=DSG005::New placeholder",
        "::error file=folder%3Aa%2Cb%25%0D%0A.py,line=10,title=DSG003::100%25 accurate:%0D%0Anext, step | <b>x</b>",
        "::error file=problem.py,title=Analysis error::Parse error",
    ]
    assert format_github(AnalysisResult()) == ""


def test_markdown_has_summary_table_and_escapes_untrusted_cells():
    report = format_markdown(report_result())
    assert report.startswith("## diff-stub-guard\n\n3 files analyzed")
    assert "| Medium | DSG005 |" in report
    assert "next, step &#124; &lt;b&gt;x&lt;/b&gt;" in report
    assert "| Error | Analysis | <code>problem.py</code> | Parse error |" in report
    assert "| Severity |" not in format_markdown(AnalysisResult())
