"""Deterministic gardening counts used by the weekly gardening report."""
import importlib.util
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("gardening_report", ROOT / "scripts" / "gardening_report.py")
report = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(report)


def test_counts_comment_tokens_but_not_markers_inside_strings():
    source = (
        "import pytest\n"
        "# explains why\n"
        "value = 1  # noqa: F841 -- reason\n"
        "text = 'pytest.mark.skip # noqa'\n"
        "@pytest.mark.skipif(True, reason='x')\n"
        "def test_a():\n"
        "    pytest.xfail('later')\n"
    )

    counts = report.source_counts(source, test_file=True)

    assert counts == {"noqa": 1, "type_ignores": 0, "skip_xfail_markers": 2, "comment_lines": 2}
    assert report.source_counts(source, test_file=False)["skip_xfail_markers"] == 0


def test_trend_reports_deltas_only_for_previously_recorded_metrics():
    current = {"metrics": dict.fromkeys(report.METRICS, 5)}
    previous = {"metrics": {"noqa": 7, "comment_lines": 2}}

    assert report.trend(current, previous) == {"noqa": -2, "comment_lines": 3}


def _commit(repo, subject):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", "commit", "--no-verify",
         "--allow-empty", "-q", "-m", subject],
        cwd=repo, check=True, timeout=30,
    )


def test_revert_rate_divides_reverts_by_merged_pull_requests(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=30)
    for subject in ("feat: one (#1)", "fix: two (#2)", 'Revert "feat: one (#1)"', "chore: local"):
        _commit(tmp_path, subject)

    rate = report.revert_rate(tmp_path, 30, "HEAD")

    assert rate == {"days": 30, "ref": "HEAD", "reverts": 1, "merged_prs": 2, "rate": 0.5}
    assert report.revert_rate(tmp_path, 30, "missing")["rate"] is None


def test_report_covers_every_metric_for_this_repository():
    collected = report.collect(ROOT, 30, "HEAD")

    assert set(collected["metrics"]) == set(report.METRICS)
    assert collected["metrics"]["type_baseline_diagnostics"] > 0
