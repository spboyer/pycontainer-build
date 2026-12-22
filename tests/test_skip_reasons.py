from pathlib import Path
from textwrap import dedent

import pytest

from skip_policy import imperative_violations

pytest_plugins = ("pytester",)


@pytest.fixture
def policy_run(pytester):
    source = Path(__file__).with_name("skip_policy.py")
    pytester.makepyfile(skip_policy=source.read_text(encoding="utf-8"))
    pytester.makeconftest('pytest_plugins = ("skip_policy",)')
    return pytester


def test_collection_reports_all_bad_markers_even_on_deselected_items(policy_run):
    policy_run.makeini("[pytest]\nmarkers = opt_in: requires explicit selection")
    policy_run.makepyfile(
        test_examples=dedent("""
            import pytest

            @pytest.mark.opt_in
            @pytest.mark.skip
            def test_missing():
                pass

            @pytest.mark.skipif(True, reason="disabled for now")
            def test_constant():
                pass

            @pytest.mark.skipif("True or platform", reason="disabled for now")
            def test_constant_expression():
                pass
        """).strip()
    )

    result = policy_run.runpytest_subprocess("--collect-only", "-m", "not opt_in")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines_random([
        "*test_examples.py:3: skip needs a nonempty reason.*",
        "*test_examples.py:8: skipif needs a runtime condition or issue reference.*",
        "*test_examples.py:12: skipif needs a runtime condition or issue reference.*",
    ])


def test_collection_accepts_runtime_conditions_and_issue_references(policy_run):
    policy_run.makeini("[pytest]\nmarkers = opt_in: requires explicit selection")
    policy_run.makepyfile(test_examples="""
        import sys

        import pytest

        @pytest.mark.skipif(sys.platform != "fictional-os", reason="fictional OS only")
        def test_python_condition():
            pytest.fail("the skip condition should be interpreted by pytest")

        @pytest.mark.skipif("sys.platform != 'fictional-os'", reason="fictional OS only")
        def test_string_condition():
            pytest.fail("the skip condition should be interpreted by pytest")

        @pytest.mark.xfail(reason="Tracked in #277", strict=True)
        def test_known_failure():
            pytest.fail("known failure")

        @pytest.mark.opt_in
        def test_opt_in():
            pytest.fail("optional test ran")
    """)

    result = policy_run.runpytest_subprocess("-m", "not opt_in")

    result.assert_outcomes(skipped=2, xfailed=1, deselected=1)


def test_imperative_calls_require_a_reason_and_condition_or_issue():
    source = """\
import pytest
pytest.skip()
pytest.xfail("later")
pytest.importorskip("optional")
if True:
    pytest.skip("work in progress")
if tool is None:
    pytest.skip("tool is not installed")
pytest.importorskip("optional", reason="install optional for these tests")
pytest.xfail("Tracked in https://github.com/spboyer/pycontainer-build/issues/277")
# Moving this fixture to the standard test dependencies is tracked in #277.
pytest.importorskip("another_optional")
sample = "pytest.skip()"
# pytest.xfail()
"""

    assert [line for line, _ in imperative_violations(source)] == [2, 3, 4, 6]


def test_imperative_guards_distinguish_runtime_conditions_from_fixed_ones():
    source = """\
if unsupported:
    pytest.skip(f" {reason} ")
if unsupported:
    pytest.skip(f"Feature is unavailable: {reason}")
pytest.skip("Unsupported platform") if unsupported else None
unsupported and pytest.skip("Unsupported platform")
supported or pytest.skip("Unsupported platform")
True and pytest.skip("Unconditional")
while not supported:
    pytest.skip("Unsupported platform")
match sys.platform:
    case "win32":
        pytest.skip("Not supported on Windows")
    case _:
        pytest.xfail("Expected outside Windows")
match sys.platform:
    case _:
        pytest.xfail("Needs an issue or a runtime guard")
"""
    assert [line for line, _ in imperative_violations(source)] == [2, 8, 18]


def test_repository_imperative_skip_reasons():
    root = Path(__file__).parent
    violations = [
        f"{path.relative_to(root)}:{line}: {message}"
        for path in sorted(root.rglob("*.py"))
        for line, message in imperative_violations(path.read_text(encoding="utf-8"))
    ]
    assert not violations, "\n".join(violations)
