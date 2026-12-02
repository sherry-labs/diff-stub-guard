from textwrap import dedent

import pytest

from diff_stub_guard import Config, Severity, analyze_files

from .helpers import change, findings

PRODUCTION = "src/litellm/proxy/processing.py"
TEST = "tests/test_processing.py"
BEFORE = dedent("""\
    class Processor:
        def handle(self, request):
            return route(request)
""")
AFTER = BEFORE.replace("route(request)", "route(request, validate=True)")
PATCHED = dedent("""\
    async def test_proxy(monkeypatch):
        from litellm.proxy.processing import Processor as LocalProcessor

        async def fake(self, request):
            return request

        monkeypatch.setattr(
            LocalProcessor,
            "handle",
            fake,
        )
        assert await LocalProcessor().handle("request") == "request"
""")


def test_local_import_identity_deduplicates_litellm_style_monkeypatches():
    another = PATCHED.replace("test_proxy", "test_other")
    (first,) = findings(
        "DSG007", change(PRODUCTION, BEFORE, AFTER), change(TEST, None, PATCHED + another)
    )
    assert (first.path, first.line, first.severity) == (TEST, 7, Severity.MEDIUM)
    assert first.metadata == {
        "target": "litellm.proxy.processing.Processor.handle",
        "prod_path": PRODUCTION,
        "prod_symbol": "Processor.handle",
    }
    assert first.message == (
        f"Test mocks `litellm.proxy.processing.Processor.handle` (modified in `{PRODUCTION}`); "
        "no unpatched invocation found in analyzed tests"
    )


@pytest.mark.parametrize(
    "patch",
    [
        'mocker.patch("litellm.proxy.processing.Processor.handle")',
        'mocker.patch.object(Processor, "handle")',
        'monkeypatch.setattr("litellm.proxy.processing.Processor.handle", fake)',
        'monkeypatch.setattr(module.Processor, "handle", fake)',
    ],
)
def test_fixture_patch_variants(patch):
    test = f"""\
        from litellm.proxy import processing as module
        from litellm.proxy.processing import Processor

        def test_proxy(mocker, monkeypatch):
            {patch}
            assert Processor().handle("request")
    """
    assert findings("DSG007", change(PRODUCTION, BEFORE, AFTER), change(TEST, None, test))


@pytest.mark.parametrize(
    "test",
    [
        """\
            from unittest.mock import patch as replace
            from litellm.proxy.processing import Processor

            @replace("litellm.proxy.processing.Processor.handle")
            def test_proxy(mocked):
                assert Processor().handle("request")
        """,
        """\
            import unittest.mock as mock
            import litellm.proxy.processing

            def test_proxy():
                with mock.patch.object(litellm.proxy.processing.Processor, "handle"):
                    assert litellm.proxy.processing.Processor().handle("request")
        """,
        """\
            from litellm.proxy.processing import Processor

            def test_proxy(monkeypatch):
                with monkeypatch.context() as patches:
                    patches.setattr(Processor, "handle", fake)
                    assert Processor().handle("request")
        """,
    ],
)
def test_patch_decorator_and_contexts_cover_only_their_scope(test):
    assert findings("DSG007", change(PRODUCTION, BEFORE, AFTER), change(TEST, None, test))


def test_unpatched_invocation_in_a_default_counts():
    existing = (
        "from litellm.proxy.processing import Processor\n"
        "def test_uses_default(result=Processor().handle('request')):\n"
        "    assert result\n"
    )
    assert not findings(
        "DSG007", change(PRODUCTION, BEFORE, AFTER), change(TEST, existing, existing + PATCHED)
    )


def test_reexports_can_reuse_the_module_basename():
    init = change("pkg/__init__.py", "", "from pkg.ops import ops")
    test = "from pkg import ops\ndef test_example():\n    ops()"
    fallback = change("pkg/other.py", "def f():\n    run()", "def f():\n    run(1)")
    assert not findings("DSG007", init, fallback, change("test_ops.py", None, test))


def test_unchanged_test_in_touched_file_counts_actual_invocation():
    existing = """\
        def test_real():
            from litellm.proxy.processing import Processor
            api = Processor()
            assert api.handle("request")
    """
    existing = dedent(existing)
    assert not findings(
        "DSG007", change(PRODUCTION, BEFORE, AFTER), change(TEST, existing, existing + PATCHED)
    )
    reference_only = existing.replace('assert api.handle("request")', "assert api.handle")
    assert findings(
        "DSG007",
        change(PRODUCTION, BEFORE, AFTER),
        change(TEST, reference_only, reference_only + PATCHED),
    )


def test_unpatched_invocation_in_a_second_touched_test_file_counts():
    existing = """\
        from litellm.proxy.processing import Processor
        def test_real():
            assert Processor().handle("request")
    """
    other = change("tests/test_other.py", existing, dedent(existing) + "\n# touched file")
    assert not findings(
        "DSG007", change(PRODUCTION, BEFORE, AFTER), change(TEST, None, PATCHED), other
    )


@pytest.mark.parametrize(
    "body",
    [
        'with patch.object(Processor, "handle", wraps=Processor.handle):\n        Processor().handle("request")',
        'mocker.patch.object(Processor, "handle", wraps=Processor.handle)',
        'with patch.object(Processor, "handle"):\n        pass\n    Processor().handle("real request")',
        'Processor().handle("real request")\n    with patch.object(Processor, "handle"):\n        pass',
        'monkeypatch.setattr(Processor, "handle", fake)\n    monkeypatch.undo()\n    Processor().handle("real request")',
        'with monkeypatch.context() as mp:\n        mp.setattr(Processor, "handle", fake)\n    Processor().handle("real request")',
        'if enabled:\n        monkeypatch.setattr(Processor, "handle", fake)',
        'patch.object(Processor, "handle")',
    ],
)
def test_pass_through_spies_unpatched_calls_and_uncertain_scope(body):
    test = (
        "from unittest.mock import patch\nfrom litellm.proxy.processing import Processor\n"
        f"def test_proxy(monkeypatch, mocker):\n    {body}"
    )
    assert not findings("DSG007", change(PRODUCTION, BEFORE, AFTER), change(TEST, None, test))


def test_patch_affects_one_instance_and_only_its_calls():
    test = """\
        from litellm.proxy.processing import Processor

        def test_proxy(monkeypatch):
            one = Processor()
            monkeypatch.setattr(one, "handle", fake)
            assert one.handle("request")
    """
    assert findings("DSG007", change(PRODUCTION, BEFORE, AFTER), change(TEST, None, test))
    other = test.replace("assert one.handle", "two = Processor()\n            assert two.handle")
    assert not findings("DSG007", change(PRODUCTION, BEFORE, AFTER), change(TEST, None, other))


def test_patch_original_slot_does_not_mask_earlier_from_import():
    prod = change(
        "pkg/core.py", "def run():\n    return fetch()", "def run():\n    return fetch(timeout=2)"
    )
    test = """\
        from unittest.mock import patch
        from pkg.core import run as imported_run

        def test_run():
            with patch("pkg.core.run"):
                assert imported_run()
    """
    assert not findings("DSG007", prod, change("tests/test_core.py", None, test))
    test = test.replace('patch("pkg.core.run")', 'patch("tests.test_core.imported_run")')
    assert findings("DSG007", prod, change("tests/test_core.py", None, test))


def test_patch_resolves_local_imports_inside_context_and_module_imports_after_test():
    prod = change(
        "pkg/core.py", "def run():\n    return fetch()", "def run():\n    return fetch(timeout=2)"
    )
    context = """\
        from unittest.mock import patch
        def test_run():
            with patch("pkg.core.run"):
                from pkg.core import run
                assert run()
    """
    assert findings("DSG007", prod, change("tests/test_core.py", None, context))
    late_global = """\
        from unittest.mock import patch
        def test_run():
            with patch("pkg.core.run"):
                assert run()
        from pkg.core import run
    """
    assert not findings("DSG007", prod, change("tests/test_core.py", None, late_global))


def test_shadowed_patch_api_and_nonliteral_targets_are_ignored():
    test = """\
        from unittest.mock import patch

        def test_proxy(patch, monkeypatch):
            with patch("litellm.proxy.processing.Processor.handle"):
                run()
            target = "litellm.proxy.processing.Processor.handle"
            monkeypatch.setattr(target, fake)
    """
    assert not findings("DSG007", change(PRODUCTION, BEFORE, AFTER), change(TEST, None, test))


@pytest.mark.parametrize(
    ("before", "after", "has_finding"),
    [
        (
            BEFORE,
            BEFORE.replace(
                "return route(request)", '"New documentation."\n        return route(request)'
            ),
            False,
        ),
        (
            "from typing import cast as coerce\n" + BEFORE,
            "from typing import cast as coerce\n"
            + BEFORE.replace("route(request)", "coerce(list[str | int], route(request))"),
            False,
        ),
        (
            "import typing_extensions as te\n" + BEFORE,
            "import typing_extensions as te\n"
            + BEFORE.replace("route(request)", "te.cast(str, route(request))"),
            False,
        ),
        (
            BEFORE,
            BEFORE.replace(
                "return route(request)",
                "from typing import cast\n        return cast(str, route(request))",
            ),
            False,
        ),
        (
            "from typing import cast\n" + BEFORE.replace("request):", "request=default):"),
            "from typing import cast\n"
            + BEFORE.replace("request):", "request=cast(str, default)):"),
            True,
        ),
        (
            "from typing import cast\n" + BEFORE,
            "from typing import cast\n"
            + BEFORE.replace("route(request)", "cast(type_factory(), route(request))"),
            True,
        ),
        (
            "from custom import cast\n" + BEFORE,
            "from custom import cast\n"
            + BEFORE.replace("route(request)", "cast(str, route(request))"),
            True,
        ),
        (BEFORE, BEFORE.replace("self, request", "self, request=None"), True),
        (BEFORE, BEFORE.replace("def handle", "@runtime_hook\n    def handle"), True),
        (BEFORE, BEFORE.replace("request):", "request: Request):"), True),
        (
            BEFORE,
            BEFORE.replace(
                "return route(request)", "answer: Request = route(request)\n        return answer"
            ),
            True,
        ),
    ],
)
def test_substantive_ast_comparison_preserves_runtime_behavior(before, after, has_finding):
    assert (
        bool(findings("DSG007", change(PRODUCTION, before, after), change(TEST, None, PATCHED)))
        is has_finding
    )


def test_only_changed_patch_lines_trigger_and_only_changed_production_symbols_match():
    assert not findings(
        "DSG007", change(PRODUCTION, BEFORE, AFTER), change(TEST, PATCHED, PATCHED + "\n# touched")
    )
    other_change = BEFORE + "\n    def unrelated(self):\n        return new_behavior()"
    assert not findings(
        "DSG007", change(PRODUCTION, BEFORE, other_change), change(TEST, None, PATCHED)
    )


def test_stub_escalates_and_suppressed_patch_does_not_claim_deduplication_slot():
    stub = BEFORE.replace("return route(request)", "return None")
    suppressed = PATCHED.replace(
        "async def test_proxy(monkeypatch):",
        "async def test_proxy(monkeypatch):  # dsg: ignore[DSG007]",
    )
    other = PATCHED.replace("test_proxy", "test_another")
    result = analyze_files(
        [change(PRODUCTION, BEFORE, stub), change(TEST, None, suppressed + other)], Config()
    )
    for rule in ("DSG005", "DSG007"):
        (found,) = [finding for finding in result.findings if finding.rule_id == rule]
        assert found.severity == Severity.HIGH
    assert (
        next(finding.symbol for finding in result.findings if finding.rule_id == "DSG007")
        == "test_another"
    )
