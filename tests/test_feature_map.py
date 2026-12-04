"""Keep the user-facing feature map linked to real guides and tests."""
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
FEATURES = ROOT / "docs" / "features.md"
LINK = re.compile(r"\]\(([^)]+)\)")


def _rows():
    for line in FEATURES.read_text(encoding="utf-8").splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if line.startswith("|") and len(cells) == 3 and cells[0] not in {"Feature", ""} and not set(cells[0]) <= {"-"}:
            yield cells


def _anchors(markdown):
    headings = re.findall(r"^#+\s+(.+)$", markdown.read_text(encoding="utf-8"), re.M)
    return {re.sub(r"[^\w\- ]", "", heading).strip().lower().replace(" ", "-") for heading in headings}


def _missing_targets(cell):
    missing = []
    for target in LINK.findall(cell):
        path, _, anchor = target.partition("#")
        resolved = (FEATURES.parent / path).resolve()
        if not resolved.is_file() or (anchor and anchor not in _anchors(resolved)):
            missing.append(target)
    return missing


def test_every_feature_links_an_existing_guide_and_test():
    rows = list(_rows())
    assert len(rows) > 10
    for feature, guide, tests in rows:
        assert LINK.search(guide), f"{feature}: link a guide"
        assert not _missing_targets(guide), f"{feature}: broken guide link"
        test_links = LINK.findall(tests)
        assert test_links, f"{feature}: link a test"
        assert all(Path(link).name.startswith("test_") for link in test_links), feature
        assert not _missing_targets(tests), f"{feature}: broken test link"


def test_active_specialist_charters_point_to_feature_map():
    roster = (ROOT / ".squad" / "team.md").read_text(encoding="utf-8")
    members = roster.partition("## Members")[2].partition("## Built-in Support Agents")[0]
    charters = re.findall(r"`(\.squad/agents/[^`]+/charter\.md)`", members)

    assert charters, "The Squad roster must name its specialist charters."
    missing = [
        path
        for path in charters
        if "docs/features.md" not in (ROOT / path).read_text(encoding="utf-8")
    ]
    assert not missing, f"Specialist charters missing the feature map: {missing}"
