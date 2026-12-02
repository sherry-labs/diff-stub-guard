import pytest

from diff_stub_guard import Severity

from .helpers import change, findings


@pytest.mark.parametrize(
    ("decorator", "severity"),
    [
        ("@pt.mark.skip", Severity.HIGH),
        ("@pt.mark.skip(reason='missing service')", Severity.HIGH),
        ("@pt.mark.xfail(run=False)", Severity.HIGH),
        ("@pt.mark.xfail(reason='bug')", Severity.MEDIUM),
        ("@pt.mark.skipif(sys.platform == 'win32', reason='OS')", None),
        ("@pt.mark.xfail(condition=flag, run=False)", None),
        ("@pt.mark.xfail(flag, run=False)", None),
        ("@ut.skip('bug')", Severity.HIGH),
        ("@ut.skipIf(flag, 'bug')", None),
        ("@ut.skipUnless(flag, 'bug')", None),
    ],
)
def test_decorator_marks(decorator, severity):
    imports = "import pytest as pt\nimport unittest as ut\n"
    test = "def test_example():\n    assert answer == 42"
    result = findings(
        "DSG004", change("tests/test_marks.py", imports + test, imports + decorator + "\n" + test)
    )
    assert [finding.severity for finding in result] == ([severity] if severity else [])
    if result:
        assert result[0].line == 3


def test_module_and_class_marks_use_effective_before_state():
    before = """\
        from pytest import mark
        class TestExisting:
            @mark.skip
            def test_already_skipped(self):
                assert available

            def test_used_to_run(self):
                assert available
    """
    for after in (
        before.replace(
            "        class TestExisting:",
            "        pytestmark = [mark.skip]\n        class TestExisting:",
        ),
        before.replace(
            "        class TestExisting:", "        @mark.skip\n        class TestExisting:"
        ),
        before.replace(
            "class TestExisting:\n", "class TestExisting:\n            pytestmark = (mark.skip,)\n"
        ),
    ):
        (found,) = findings("DSG004", change("test_marks.py", before, after))
        assert (found.severity, found.symbol) == (Severity.HIGH, "TestExisting.test_used_to_run")
        assert "mark.skip" in found.after_snippet


def test_transferring_an_existing_skip_to_module_does_not_add_it_again():
    before = "import pytest\n@pytest.mark.skip\ndef test_example():\n    assert available"
    after = before.replace("@pytest.mark.skip", "pytestmark = pytest.mark.skip")
    assert not findings("DSG004", change("test_marks.py", before, after))


@pytest.mark.parametrize("prefix", ["_", "disabled_", "skip_"])
def test_renamed_out_of_discovery_anchors_to_surviving_definition(prefix):
    old = "class TestExample:\n    def test_behavior(self):\n        assert run() == 42"
    new = old.replace("def test_behavior", f"def {prefix}test_behavior")
    (found,) = findings("DSG004", change("test_rename.py", old, new))
    assert (found.line, found.symbol, found.severity) == (
        2,
        f"TestExample.{prefix}test_behavior",
        Severity.HIGH,
    )


def test_renaming_to_another_discoverable_name_is_allowed():
    before = "def test_example():\n    assert answer == 42"
    assert not findings(
        "DSG004", change("test_rename.py", before, before.replace("test_example", "test_result"))
    )


@pytest.mark.parametrize(
    ("body", "flagged"),
    [
        ("pt.skip('later')", True),
        ("if unavailable:\n        pt.skip('later')", False),
        ("for item in items:\n        pt.skip('later')", False),
        ("def helper():\n        pt.skip('later')", False),
        ("return\n    pt.skip('unreachable')", False),
    ],
)
def test_skip_calls_need_unconditional_execution(body, flagged):
    prefix = "import pytest as pt\ndef test_example():\n    "
    assert (
        bool(
            findings("DSG004", change("test_marks.py", prefix + "assert available", prefix + body))
        )
        is flagged
    )


def test_unittest_skiptest_and_new_module_mark_severity():
    prefix = "from unittest import TestCase\nclass TestExample(TestCase):\n    def test_example(self):\n        "
    (found,) = findings(
        "DSG004",
        change("test_marks.py", prefix + "assert available", prefix + "self.skipTest('later')"),
    )
    assert found.severity == Severity.HIGH

    for added in (
        "import pytest\npytestmark = pytest.mark.skip\ndef test_example(): pass",
        "import pytest\n@pytest.mark.xfail(run=False)\ndef test_example(): pass",
        "import pytest\npytestmark = pytest.mark.xfail",
    ):
        (found,) = findings("DSG004", change("test_marks.py", None, added))
        assert found.severity == Severity.MEDIUM


@pytest.mark.parametrize(
    "stub",
    [
        "pass",
        "...",
        "raise NotImplementedError",
        "raise NotImplementedError('later')",
        "return",
        "return None",
        "return True",
        "return False",
        "return 0",
        'return ""',
        "return []",
        "return {}",
        "return ()",
    ],
)
def test_existing_meaningful_function_replaced_with_stub(stub):
    old = "def fetch():\n    return service.fetch()"
    new = f'def fetch():\n    """Fetch the result."""\n    {stub}'
    (found,) = findings("DSG005", change("src/example.py", old, new))
    assert (found.severity, found.line, found.symbol) == (Severity.HIGH, 1, "fetch")


def test_existing_function_gutted_by_deleting_logic_only():
    old = (
        "def calculate_discount(subtotal: int, tier: str) -> int:\n"
        '    if tier == "enterprise":\n'
        "        return int(subtotal * 0.2)\n"
        "    return 0\n"
    )
    new = "def calculate_discount(subtotal: int, tier: str) -> int:\n    return 0\n"
    (found,) = findings("DSG005", change("src/billing.py", old, new))
    assert (found.severity, found.line, found.symbol) == (
        Severity.HIGH,
        1,
        "calculate_discount",
    )


def test_abc_concrete_methods_retained_and_declarations_exempt():
    before = """\
        from abc import ABC, abstractmethod as abstract
        from typing import Protocol as Interface, overload

        class Service(ABC):
            def __init__(self):
                initialize(self)

            def execute(self):
                return interact()

            @abstract
            def declared(self):
                return interact()

        class Contract(Interface):
            def act(self):
                return interact()

        @overload
        def overloaded(arg: int):
            return interact()
    """
    after = before.replace("return interact()", "pass").replace("initialize(self)", "pass")
    assert [
        (finding.symbol, finding.severity)
        for finding in findings("DSG005", change("src/service.py", before, after))
    ] == [
        ("Service.execute", Severity.HIGH),
    ]


@pytest.mark.parametrize(
    ("path", "body", "flagged"),
    [
        ("service.py", "pass", True),
        ("service.py", "...", True),
        ("service.py", "raise NotImplementedError()", True),
        ("service.py", "return False", False),
        ("service.py", "return []", False),
        ("service.py", "if unavailable:\n        raise NotImplementedError", False),
        ("service.py", "pass\n    return persist()", False),
        ("service.pyi", "...", False),
        ("testing/nested/test_service.py", "pass", False),
        ("tests/helpers.py", "pass", False),
    ],
)
def test_only_new_concrete_placeholder_bodies_are_advisory(path, body, flagged):
    result = findings("DSG005", change(path, None, f"def is_enabled() -> bool:\n    {body}"))
    assert [finding.severity for finding in result] == ([Severity.MEDIUM] if flagged else [])


def test_preexisting_stubs_and_shadowed_notimplementederror_abstain():
    assert not findings("DSG005", change("service.py", "def fetch(): pass", "def fetch(): ..."))
    assert not findings(
        "DSG005",
        change(
            "service.py",
            None,
            "class NotImplementedError(RuntimeError): pass\ndef fetch():\n    raise NotImplementedError",
        ),
    )


@pytest.mark.parametrize("broad", ["Exception", "BaseException", ""])
def test_specific_handler_broadened_to_real_builtin_or_bare(broad):
    old = "from errors import SpecificError as Error\ndef load():\n    try:\n        fetch()\n    except Error:\n        recover()"
    new = old.replace("except Error:", f"except {broad}:" if broad else "except:")
    (found,) = findings("DSG006", change("pkg/client.py", old, new))
    assert (found.line, found.symbol, found.severity) == (5, "load", Severity.HIGH)


def test_except_handler_splits_merges_and_reordering_abstain():
    old = """\
        def run():
            try:
                do()
            except ValueError:
                recover()
            except RuntimeError:
                log()
    """
    for new in (
        old.replace("except ValueError:", "except Exception:").replace(
            "    except RuntimeError:\n                log()", ""
        ),
        old.replace("except ValueError:", "except Exception:").replace(
            "except RuntimeError:", "except ValueError:"
        ),
        old.replace(
            "                log()",
            "                log()\n            except TypeError:\n                recover()",
        ).replace("except ValueError:", "except Exception:"),
    ):
        assert not findings("DSG006", change("service.py", old, new))


def test_except_guard_and_shadowed_exception_abstain():
    before = (
        "def load():\n    try:\n        read()\n    except ValueError as err:\n        repair()"
    )
    after = before.replace("ValueError as", "Exception as").replace(
        "        repair()",
        "        if not isinstance(err, ValueError):\n            raise\n        repair()",
    )
    assert not findings("DSG006", change("service.py", before, after))
    after = "from domain import Exception\n" + before.replace("ValueError as", "Exception as")
    assert not findings("DSG006", change("service.py", before, after))


def test_distinct_try_blocks_paired_even_when_another_is_added():
    prior = "def load():\n    try:\n        read()\n    except ValueError:\n        repair()"
    next_ = (
        prior.replace("except ValueError:", "except Exception:")
        + "\n    try:\n        query()\n    except ValueError:\n        reset()"
    )
    (found,) = findings("DSG006", change("service.py", prior, next_))
    assert found.line == 4


def test_except_star_and_tests_are_outside_production_rule():
    prior = "def load():\n    try:\n        read()\n    except* ValueError:\n        repair()"
    assert not findings(
        "DSG006", change("service.py", prior, prior.replace("ValueError", "Exception"))
    )
    prior = prior.replace("except*", "except")
    assert not findings(
        "DSG006", change("test_service.py", prior, prior.replace("ValueError", "Exception"))
    )


def test_except_widens_when_handler_adds_exception_binding():
    prior = "def load():\n    try:\n        read()\n    except ValueError:\n        repair()"
    new = prior.replace("ValueError:", "Exception as error:").replace("repair()", "repair(error)")
    assert findings("DSG006", change("service.py", prior, new))
