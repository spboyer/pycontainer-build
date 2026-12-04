"""Print deterministic code-gardening counts and the trend against a previous report."""
import argparse
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tokenize
import tomllib


ROOT = Path(__file__).resolve().parents[1]
BASELINE = Path("tests") / "fixtures" / "pyright-baseline.json"
EXCLUDED_PREFIXES = (".squad/", "website/")
NOQA = re.compile(r"\bnoqa\b", re.I)
TYPE_IGNORE = re.compile(r"\b(?:type|pyright):\s*ignore\b", re.I)
SKIP_MARKER = re.compile(
    r"pytest\.mark\.(?:skip|skipif|xfail)\b|pytest\.(?:skip|xfail|importorskip)\("
)
# Python 3.12 tokenizes f-string text separately; 3.11 keeps it inside STRING.
STRING_TOKENS = {tokenize.STRING, getattr(tokenize, "FSTRING_MIDDLE", tokenize.STRING)}
MERGED_PR = re.compile(r"\(#\d+\)$")
METRICS = (
    "noqa", "type_ignores", "skip_xfail_markers", "comment_lines",
    "lint_file_exceptions", "type_baseline_diagnostics",
)


def _git(root, *args):
    result = subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True,
        text=True, encoding="utf-8", timeout=60,
    )
    return result.stdout


def tracked_python_files(root):
    names = _git(root, "ls-files", "-z", "--", "*.py").split("\0")
    return sorted(
        name for name in names
        if name and not name.startswith(EXCLUDED_PREFIXES) and (root / name).is_file()
    )


def is_test_file(name):
    return name.startswith("tests/") or "/tests/" in name


def source_counts(source, *, test_file):
    counts = dict.fromkeys(("noqa", "type_ignores", "skip_xfail_markers", "comment_lines"), 0)
    code = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            counts["comment_lines"] += 1
            counts["noqa"] += bool(NOQA.search(token.string))
            counts["type_ignores"] += bool(TYPE_IGNORE.search(token.string))
        elif token.type not in STRING_TOKENS:
            code.append(token.string)
    if test_file:
        counts["skip_xfail_markers"] = len(SKIP_MARKER.findall("".join(code)))
    return counts


def lint_file_exceptions(root):
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    ignores = config["tool"]["ruff"]["lint"].get("per-file-ignores", {})
    return sum(len(rules) for rules in ignores.values())


def type_baseline_diagnostics(root):
    path = root / BASELINE
    if not path.is_file():
        return 0
    return sum(json.loads(path.read_text(encoding="utf-8"))["diagnostics"].values())


def revert_rate(root, days, ref):
    unknown = {"days": days, "ref": ref, "reverts": None, "merged_prs": None, "rate": None}
    if _git(root, "rev-parse", "--is-shallow-repository").strip() == "true":
        return {**unknown, "reason": "shallow clone; fetch full history"}
    try:
        _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    except subprocess.CalledProcessError:
        return {**unknown, "reason": f"ref {ref} not found"}
    subjects = _git(
        root, "log", ref, f"--since={days} days ago", "--first-parent", "--format=%s",
    ).splitlines()
    reverts = sum(subject.startswith("Revert") for subject in subjects)
    merged = sum(bool(MERGED_PR.search(subject.strip())) for subject in subjects)
    return {
        "days": days, "ref": ref, "reverts": reverts, "merged_prs": merged,
        "rate": round(reverts / merged, 4) if merged else None,
    }


def collect(root, days, ref="origin/main"):
    totals = dict.fromkeys(METRICS, 0)
    for name in tracked_python_files(root):
        source = (root / name).read_text(encoding="utf-8")
        for key, value in source_counts(source, test_file=is_test_file(name)).items():
            totals[key] += value
    totals["lint_file_exceptions"] = lint_file_exceptions(root)
    totals["type_baseline_diagnostics"] = type_baseline_diagnostics(root)
    return {"schema_version": 1, "metrics": totals, "revert_rate": revert_rate(root, days, ref)}


def trend(current, previous):
    before = previous.get("metrics", {})
    return {key: current["metrics"][key] - before[key] for key in METRICS if key in before}


def render(report):
    lines = ["Gardening report"]
    deltas = report.get("trend", {})
    for key in METRICS:
        delta = f" ({deltas[key]:+d})" if key in deltas else ""
        lines.append(f"  {key}: {report['metrics'][key]}{delta}")
    rate = report["revert_rate"]
    if rate["rate"] is None:
        shown = f"unknown ({rate.get('reason', 'no merged PRs in window')})"
    else:
        shown = (f"{rate['rate']:.2%} ({rate['reverts']} reverts / "
                 f"{rate['merged_prs']} merged PRs on {rate['ref']})")
    lines.append(f"  revert_rate_{rate['days']}d: {shown}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", type=Path, help="Earlier --json report to compare against")
    parser.add_argument("--days", type=int, default=30, help="Revert-rate window (default: 30)")
    parser.add_argument("--ref", default="origin/main",
                        help="Branch whose first-parent history defines the revert rate")
    parser.add_argument("--json", action="store_true", help="Print the report as JSON")
    args = parser.parse_args(argv)
    report = collect(ROOT, args.days, args.ref)
    if args.previous:
        report["trend"] = trend(report, json.loads(args.previous.read_text(encoding="utf-8")))
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
