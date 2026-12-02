from textwrap import dedent, indent

import pytest

from diff_stub_guard import Config, Severity, analyze_files

from .helpers import change, findings


def test_removed_verification_pairs_qualified_name_across_rename():
    before = """\
        import pytest as pt
        class TestChecks:
            def test_example(self):
                with pt.raises(ValueError):
                    run()
    """
    after = before.replace("with pt.raises(ValueError):\n                    run()", "run()")
    # The formerly nested invocation is still present after flattening its block.
    (found,) = findings(
        "DSG001", change("tests/test_new.py", before, after, before_path="tests/test_old.py")
    )
    assert (found.path, found.line, found.symbol, found.severity) == (
        "tests/test_new.py",
        3,
        "TestChecks.test_example",
        Severity.HIGH,
    )
    assert "pt.raises" in found.before_snippet


@pytest.mark.parametrize("api", ["raises", "warns", "deprecated_call", "fail"])
def test_removed_pytest_verification_via_local_alias(api):
    before = f"""\
        def test_example():
            from pytest import {api} as check
            check(ValueError)
    """
    assert findings("DSG001", change("example_test.py", before, "def test_example(): pass"))


def test_one_level_same_file_helpers_and_unittest_method_resolution():
    before = """\
        from unittest import TestCase as Case
        class Base(Case):
            def check(self, value):
                self.assertEqual(value, 1)

        class TestMath(Base):
            def test_math(self):
                self.assertEqual(1, calc())

        def check_math(value):
            assert value == 1

        def test_helper():
            check_math(calc())
    """
    after = before.replace("self.assertEqual(1, calc())", "pass").replace(
        "check_math(calc())", "calc()"
    )
    assert [
        finding.symbol for finding in findings("DSG001", change("test_math.py", before, after))
    ] == [
        "TestMath.test_math",
        "test_helper",
    ]
    indirect = (
        "def check():\n    assert calc()\ndef proxy():\n    check()\ndef test_math():\n    proxy()"
    )
    assert not findings(
        "DSG001", change("test_math.py", indirect, indirect.replace("    proxy()", "    pass"))
    )


def test_explicit_assert_helper_and_no_name_substring_heuristics():
    before = """\
        from agents.checks import ModelRateLimitingCheck
        from tests.helpers import verify_output as verify
        def test_model():
            ModelRateLimitingCheck()
        def test_output():
            verify()
    """
    after = before.replace("    ModelRateLimitingCheck()", "    pass").replace(
        "    verify()", "    pass"
    )
    diff = change("test_agents.py", before, after)
    assert not findings("DSG001", diff)
    result = analyze_files([diff], Config(assert_helpers={"tests.helpers.verify_output"}))
    assert [(finding.rule_id, finding.symbol) for finding in result.findings] == [
        ("DSG001", "test_output")
    ]


@pytest.mark.parametrize(
    "after",
    [
        "from external import check as verify\ndef test_example():\n    verify()",
        "def test_example():\n    mystery_helper()",
        "def test_example(check_fixture):\n    observed = check_fixture.validate()",
        "def test_other():\n    pass",
        "def test_example():\n    fake = object()\n    fake.assert_called()",
        "def test_example():\n    def inner():\n        assert True\n    inner()\n    assert value",
    ],
)
def test_removed_assertion_abstains_or_recognizes_replacement(after):
    assert not findings(
        "DSG001", change("test_example.py", "def test_example():\n    assert value", after)
    )


def test_nested_assertion_does_not_replace_parent_verification():
    before = "def test_example():\n    assert value"
    after = "def test_example():\n    def inner():\n        assert value"
    assert findings("DSG001", change("test_example.py", before, after))


@pytest.mark.parametrize(
    ("expectation", "new", "weaker"),
    [
        ("42", "x is not None", True),
        ("0", "x is not None", True),
        ("None", "x is not None", False),
        ("42", "x", True),
        ("0", "x", False),
        ("False", "x", False),
        ("''", "bool(x)", False),
        ("'value'", "bool(x)", True),
        ("'value'", "isinstance(x, (bytes, str))", True),
        ("1", "isinstance(x, str)", False),
        ("[1, 2]", "2 in x", True),
        ("[1, 2]", "3 in x", False),
        ("{'ok': 2}", "len(x) > 0", True),
        ("(1,)", "len(x) >= 1", True),
        ("[]", "len(x) >= 1", False),
        ("unknown", "x", False),
        ("42", "y", False),
    ],
)
def test_equality_weakening_requires_implication_and_same_target(expectation, new, weaker):
    diff = change(
        "test_example.py",
        f"def test_check():\n    assert x == {expectation}",
        f"def test_check():\n    assert {new}",
    )
    assert bool(findings("DSG002", diff)) is weaker


@pytest.mark.parametrize("same_branch", [True, False])
def test_only_exact_assertion_in_same_branch_blocks_weakening(same_branch):
    existing = "        assert x == 5\n"
    before = "def test_check():\n    if flag:\n        assert x == 4\n"
    after = "def test_check():\n    if flag:\n        assert x\n"
    branch = "" if same_branch else "    else:\n"
    diff = change("test_branch.py", before + branch + existing, after + branch + existing)
    assert bool(findings("DSG002", diff)) is not same_branch


def test_branch_move_is_not_paired():
    assert not findings(
        "DSG002",
        change(
            "test_branch.py",
            "def test_check():\n    if flag:\n        assert x == 4\n    else:\n        other()",
            "def test_check():\n    if flag:\n        other()\n    else:\n        assert x",
        ),
    )


@pytest.mark.parametrize(
    "weaker",
    [
        "assertIsNotNone(value)",
        "assertTrue(value)",
        "assertIsInstance(value, list)",
        "assertIn(1, value)",
    ],
)
def test_unittest_equality_to_weaker_predicate(weaker):
    context = "from unittest import TestCase\nclass TestList(TestCase):\n    def test_list(self):\n        "
    assert findings(
        "DSG002",
        change(
            "test_list.py", context + "self.assertEqual(value, [1])", context + f"self.{weaker}"
        ),
    )


@pytest.mark.parametrize(
    ("old", "new", "suffix", "weaker"),
    [
        ("ValueError", "Exception", "", True),
        ("ValueError", "BaseException", "", True),
        ("SystemExit", "Exception", "", False),
        ("Exception", "ValueError", "", False),
        ("ValueError, match='bad'", "ValueError", "", True),
        ("ValueError, match='bad'", "ValueError", "\n    assert 'bad' in str(exc.value)", False),
        ("ValueError, match='bad'", "ValueError", "\n    exc.match('bad')", False),
        (
            "ValueError, match='bad'",
            "ValueError",
            "\n    assert 'different' in str(exc.value)",
            True,
        ),
        ("ValueError, match='bad'", "ValueError", "\n    assert 'bad' not in str(exc.value)", True),
        (
            "ValueError, match='bad'",
            "ValueError",
            "\n    if cond:\n        assert 'bad' in str(exc.value)",
            True,
        ),
        ("ValueError, match='bad'", "ValueError, match='new'", "", False),
        ("ValueError, match='bad'", "TypeError", "", False),
    ],
)
def test_pytest_exception_weakening(old, new, suffix, weaker):
    prefix = "from pytest import raises as check\ndef test_check():\n    with check("
    tail = ") as exc:\n        invoke()"
    assert (
        bool(
            findings(
                "DSG002", change("test_error.py", prefix + old + tail, prefix + new + tail + suffix)
            )
        )
        is weaker
    )


def test_unittest_regex_drop_and_functional_exception_call():
    prefix = "from unittest import TestCase\nclass TestErrors(TestCase):\n    def test_check(self):\n        "
    before = prefix + "self.assertRaisesRegex(ValueError, 'bad', run, 'item')"
    assert findings(
        "DSG002",
        change("test_error.py", before, prefix + "self.assertRaises(ValueError, run, 'item')"),
    )
    assert not findings(
        "DSG002",
        change("test_error.py", before, prefix + "self.assertRaises(ValueError, run, 'different')"),
    )


@pytest.mark.parametrize(
    ("before", "after", "weaker"),
    [
        ("m.assert_called_once_with(1)", "m.assert_called_once()", True),
        ("m.assert_called_once_with(1)", "m.assert_called()", True),
        ("m.assert_called_with(1)", "m.assert_called()", True),
        ("m.assert_called_once_with(1)", "m.assert_any_call(1)", True),
        ("m.assert_called_with(1)", "m.assert_any_call(1)", True),
        ("m.assert_called_with(1)", "m.assert_any_call(2)", False),
        ("m.assert_called_with(1)", "m.assert_called_once()", False),
        ("m.assert_called_once_with(1)", "other.assert_called()", False),
    ],
)
def test_mock_weakening_requires_same_receiver_and_dropped_constraints(before, after, weaker):
    prefix = "def test_check(m, other):\n    "
    assert (
        bool(findings("DSG002", change("test_mock.py", prefix + before, prefix + after))) is weaker
    )


@pytest.mark.parametrize(
    ("expr", "tautological"),
    [
        ("True", True),
        ("1", True),
        ("-2.5", True),
        ("'a'", True),
        ("b'a'", True),
        ("(0,)", True),
        ("[False]", True),
        ("{0: None}", True),
        ("{0}", True),
        ("not False", True),
        ("not None", True),
        ("True and 1", True),
        ("1 == 1", True),
        ("'a' == 'a'", True),
        ("False", False),
        ("[]", False),
        ("0", False),
        ("''", False),
        ("x == x", False),
        ("x or True", False),
        ("len(x) >= 0", False),
        ("isinstance(x, object)", False),
        ("[compute()]", False),
    ],
)
def test_tautology_narrow_folding(expr, tautological):
    assert (
        bool(
            findings(
                "DSG003",
                change("test_constants.py", None, f"def test_example():\n    assert {expr}"),
            )
        )
        is tautological
    )


def test_tautology_uses_unittest_equivalents_and_changed_lines():
    base = """\
        import unittest as ut
        class TestExample(ut.TestCase):
            def test_example(self):
                assert True
    """
    assertions = 'self.assertTrue(1)\nself.assertFalse(False)\nself.assertIsNotNone("")\nself.assertEqual(0, 0)\nself.assertEqual(result, result)\n'
    assertions += "self.assertEqual(True and 2, 1)\n"
    after = dedent(base) + indent(assertions, " " * 8)
    result = findings("DSG003", change("test_example.py", base, after))
    assert [finding.line for finding in result] == [5, 6, 7, 8]
    assert not findings(
        "DSG003",
        change("test_example.py", None, "def test_example(self):\n    self.assertTrue(True)"),
    )


def test_multiline_assertion_anchors_to_changed_line():
    old = "def test_example():\n    assert (\n        answer\n    )"
    new = old.replace("answer", "True")
    assert findings("DSG003", change("test_example.py", old, new))[0].line == 3


def test_tautology_checks_python_asserts_in_production_and_module_scope():
    old = "assert expected\nclass Construct:\n    assert check()\n    def build(self):\n        assert True"
    new = (
        old.replace("assert expected", "assert 1")
        .replace("assert check()", "assert 'ok'")
        .replace("assert True", "assert True  # Existing assertion")
    )
    assert [
        (finding.line, finding.symbol)
        for finding in findings("DSG003", change("pkg/construct.py", old, new))
    ] == [
        (1, "<module>"),
        (3, "Construct"),
    ]
