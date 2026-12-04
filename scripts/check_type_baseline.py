"""Ratchet basic Pyright diagnostics without hiding new errors or stale entries."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "tests" / "fixtures" / "pyright-baseline.json"


def diagnostic_counts(report, root):
    counts = Counter()
    for diagnostic in report["generalDiagnostics"]:
        if diagnostic["severity"] not in {"error", "warning"}:
            continue
        rule = diagnostic.get("rule", "unclassified")
        if rule == "reportUnnecessaryTypeIgnoreComment":
            raise ValueError("Unused type suppressions cannot be baselined")
        path = Path(diagnostic["file"])
        relative = path.relative_to(root).as_posix()
        line = path.read_text(encoding="utf-8").splitlines()[diagnostic["range"]["start"]["line"]]
        # Ignore line movement, but not changed statements, messages or multiplicity.
        fingerprint = hashlib.sha256(
            (line.strip() + "\n" + diagnostic["message"]).encode("utf-8")
        ).hexdigest()
        counts[f"{relative}|{rule}|{fingerprint}"] += 1
    return counts


def compare(current, baseline):
    new = current - baseline
    stale = baseline - current
    return [
        *(f"NEW {key} ({count})" for key, count in sorted(new.items())),
        *(f"STALE {key} ({count}); regenerate the baseline to remove resolved debt"
          for key, count in sorted(stale.items())),
    ]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write-baseline", action="store_true",
                        help="Replace reviewed debt; inspect the diff before committing")
    args = parser.parse_args(argv)
    if sys.version_info[:2] != (3, 11):
        raise SystemExit("Run the type baseline with Python 3.11, matching the required CI job")
    result = subprocess.run(
        ["pyright", "--pythonpath", sys.executable, "--outputjson"],
        cwd=ROOT, capture_output=True, text=True,
        encoding="utf-8", timeout=180, check=False,
    )
    if result.returncode not in {0, 1}:
        raise SystemExit(result.stderr or result.stdout or f"Pyright exited {result.returncode}")
    report = json.loads(result.stdout)
    if result.returncode == 1 and not report["summary"]["errorCount"]:
        raise SystemExit("Pyright failed without reporting type errors")
    current = diagnostic_counts(report, ROOT)
    if args.write_baseline:
        BASELINE.write_text(json.dumps({
            "schema_version": 1,
            "issue": "https://github.com/spboyer/pycontainer-build/issues/278",
            "diagnostics": dict(sorted(current.items())),
        }, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote {sum(current.values())} diagnostics; review every added baseline entry.")
        return
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    if baseline["schema_version"] != 1:
        raise SystemExit("Unsupported Pyright baseline schema")
    differences = compare(current, Counter(baseline["diagnostics"]))
    if differences:
        raise SystemExit("\n".join(differences))
    print(f"Pyright: {sum(current.values())} existing diagnostics, no new or stale entries.")


if __name__ == "__main__":
    main()
