# diff-stub-guard

**Deterministic, zero-dependency Python git-diff AST guardrail for weakened tests, tautological asserts, skipped tests, gutted stubs, and mocked-out SUT changes.**

`diff-stub-guard` compares **before vs. after Python ASTs** across a `git diff` (and across production + test files together) to catch PR-level semantic regressions and AI coding-agent shortcuts that single-snapshot linters (`Ruff`, `flake8`, `diff-quality`) cannot see.

![diff-stub-guard terminal output](docs/demo.png)

## Why not just Ruff + `diff-quality`?

Single-snapshot linters are essential — modern `Ruff` (0.17+) already catches `S110` (`try-except-pass`), `BLE001` (blind `except Exception`), and `PLR0124` (`x == x`) out of the box, and `diff-quality --violations=ruff.check` scopes them to modified lines.

What they **cannot** see is how a change **regressed relative to the previous commit** or **bypassed tests across files**:

| Risk pattern in a PR / AI-assisted edit | `Ruff` + `diff-quality` | `diff-stub-guard` |
| --- | :---: | :---: |
| `except Exception: pass` / `return None` (single snapshot) | Covered (`S110` / `BLE001`) | Intentionally omitted (no duplicate noise) |
| Existing test loses all assertions (`N → 0`) | Missed | **`DSG001`** (`high`) |
| `assert total == 20` weakened to `assert total is not None` | Missed | **`DSG002`** (`high`) |
| `pytest.raises(ValueError, match=...)` broadened or `match=` dropped | Missed | **`DSG002`** (`high`) |
| `assert True` / `assert 1` / `self.assertTrue(True)` added | Missed | **`DSG003`** (`high`) |
| Existing test unconditionally skipped or renamed `_test_*` | Missed | **`DSG004`** (`high`) |
| Existing function gutted to `pass` / `...` / `return 0` / `NotImplementedError` | Missed | **`DSG005`** (`high`) |
| Existing `except ValueError:` broadened to `except Exception:` | Only if `BLE001` enabled | **`DSG006`** (`high`, diff-only) |
| Test mocks a production function modified in the same PR (zero unpatched calls) | Missed | **`DSG007`** (`medium`, `high` if gutted) |

## Rules (`DSG001`–`DSG007`)

By default, `--fail-on high` exits `1` only on high-confidence regressions while still reporting `medium` findings as advisory warnings.

| Rule | Name | Default severity | What it catches (and what it intentionally ignores) |
| --- | --- | --- | --- |
| `DSG001` | `test-assertions-removed` | `high` | Existing `test_*` function loses all verification statements (`N → 0`), including 1-level same-file helper inspection. Abstains if rewritten to delegate to an external helper or new fixture. |
| `DSG002` | `test-assertion-weakened` | `high` | Exact equality replaced by a weaker predicate on the same target (only when the old expectation implies the new one — ignores behavior flips like `x == 0 → assert x`), exception class broadened or `match=` dropped, or strict mock assertions weakened (`assert_called_once_with → assert_called`). |
| `DSG003` | `tautological-assert` | `high` | Newly added statically always-true assertions (`assert True`, `assert 1`, `assert not False`, `assert 1 == 1`, `self.assertTrue(True)`). Omits `x == x` (Ruff `PLR0124`). |
| `DSG004` | `test-skipped-or-disabled` | `high` / `medium` | Existing test unconditionally disabled via `@pytest.mark.skip`, `@unittest.skip`, `xfail(run=False)`, unguarded `pytest.skip()`, module `pytestmark`, or rename to `_test_*` (`high`). New unconditional skip/xfail or existing `xfail` without `run=False` (`medium`). Ignores OS/version `skipif` and conditional skips. |
| `DSG005` | `stub-implementation` | `high` / `medium` | Existing concrete production function gutted to `pass`, `...`, `NotImplementedError`, or constant return (`high`). Newly added concrete production function with only `pass`, `...`, or `NotImplementedError` (`medium`). Ignores `@abstractmethod`, `@overload`, `Protocol`, `.pyi`, dunders, and new constant returns (e.g. `def is_enabled(self) -> bool: return False`). |
| `DSG006` | `except-broadened` | `high` | Existing `except SpecificError:` inside an unambiguously matched `try` block widened to `Exception`, `BaseException`, or bare `except:`. Ignores handler splits/reordering and guards that immediately re-raise unexpected types. |
| `DSG007` | `test-mocks-modified-sut` | `medium` (`high` with `DSG005`) | Cross-file check: added/modified test patches (`patch`, `patch.object`, `monkeypatch.setattr`, `mocker.patch`) a production symbol substantively modified in the same diff, with no unpatched invocation found in analyzed tests. Ignores `wraps=` spies, docstring-only edits, and resolved `typing.cast()`-only edits. |

## Quickstart

### 1. CLI

Requires **Python 3.11+** and `git`. Zero third-party runtime dependencies.

```bash
# Run immediately with uvx (no checkout needed)
uvx --from git+https://github.com/sherry-labs/diff-stub-guard.git diff-stub-guard --staged

# Or install directly via pip
pip install git+https://github.com/sherry-labs/diff-stub-guard.git

# Compare working tree against index (default)
diff-stub-guard

# Compare staged changes against HEAD (ideal before committing)
diff-stub-guard --staged

# Compare an exact PR diff range (CI mode)
diff-stub-guard --base origin/main --head HEAD

# Output formats: text (default), json, github, markdown
diff-stub-guard --base origin/main --head HEAD --format markdown --fail-on medium
```

**Exit codes:**
- `0`: Clean (no errors and no findings at or above `--fail-on`).
- `1`: Findings detected at or above `--fail-on` (`high` by default).
- `2`: Invalid CLI usage, Git error (missing ref / unmerged index), config error, or changed Python file failed UTF-8 / syntax parsing.

### 2. `pre-commit`

Add to `.pre-commit-config.yaml`:

```yaml
repos:
  - repo: https://github.com/sherry-labs/diff-stub-guard
    rev: v0.1.0
    hooks:
      - id: diff-stub-guard
```

> **Note:** The bundled `.pre-commit-hooks.yaml` sets `pass_filenames: false` and runs `diff-stub-guard --staged` so cross-file checks (`DSG007`) always see both production and test changes in the staged diff. Running `pre-commit run --all-files` still inspects the staged delta.

### 3. GitHub Actions

Add to `.github/workflows/diff-stub-guard.yml`:

```yaml
name: diff-stub-guard

on:
  pull_request:

permissions:
  contents: read

jobs:
  guard:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0 # required to resolve PR merge-base and base commit blobs

      - uses: sherry-labs/diff-stub-guard@v0.1.0
        with:
          fail-on: high # high | medium | none
          post-summary: "true"
```

The composite Action automatically computes `git merge-base` on pull requests, emits native GitHub file annotations (`::error` / `::warning`), and appends a Markdown summary table to `$GITHUB_STEP_SUMMARY`.

## Configuration & Suppressions

Configure defaults in `pyproject.toml`:

```toml
[tool.diff-stub-guard]
fail-on = "high" # "high" | "medium" | "none"
select = ["DSG001", "DSG002", "DSG003", "DSG004", "DSG005", "DSG006", "DSG007"]
ignore = []
exclude = ["migrations/**", "docs/**"]
assert-helpers = ["assert_valid_payload"]
```

Suppress an intentional case inline on the reported line (or enclosing `def` line):

```python
def on_shutdown(self) -> None:  # dsg: ignore[DSG005]
    pass

# Also supported:
# # dsg: ignore
# # diff-stub-guard: ignore[DSG007]
# # noqa: DSG005
```

## Real-World Validation & Benchmarks

Before finalizing v0.1.0, we replayed `diff-stub-guard` across **134 recent real Python PRs** (`40 open`, `45 merged`, `49 closed-unmerged`; **539 analyzed Python files**) sampled from `fastapi/fastapi`, `pydantic/pydantic-ai`, `BerriAI/litellm`, `pytest-dev/pytest`, and `pallets/flask`:

- **Analysis errors**: `0 / 539` files
- **False positives on the 134-PR corpus**: **`0`** (`0%` noise on mature human OSS PRs)
- **Real catch missed by Ruff + `diff-quality`**: **`BerriAI/litellm#26402`** (`DSG007`, advisory) — `base_process_llm_request` added 5 new Azure container file routes, while all 3 new tests mocked `base_process_llm_request` via `monkeypatch.setattr` with zero unpatched invocations in the PR (`diff-quality --violations=ruff.check` scored the PR **99%** and did not flag the mock bypass).

### Measured Performance (`hyperfine`, Windows x64, Python 3.13)

| Workload | Mean ± σ | Min … Max | Notes |
| --- | ---: | ---: | --- |
| Cold Python + AST diff engine (2 changed files, 3 findings) | **75.3 ms ± 1.4 ms** | 73.1 ms … 78.2 ms | `hyperfine --warmup 3 --runs 20` |
| End-to-end CLI (`--base main --head feat`, incl. `git` subprocesses) | **769.6 ms ± 16.6 ms** | 749.4 ms … 808.7 ms | Windows `git.exe` spawn overhead dominates |
| Full corpus replay (134 real OSS PRs, 539 `.py` files) | **352.9 ms / PR** | — | Includes multi-thousand-line `litellm` modules |

## Development

```bash
# Run full test suite (222 unit + real-Git integration tests)
PYTHONPATH=src pytest -v

# Lint, format, and type check
ruff check src tests
ruff format --check src tests
ty check src tests
```

## License

[MIT](LICENSE)
