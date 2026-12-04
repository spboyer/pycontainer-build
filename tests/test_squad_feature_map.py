import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_feature_map_references_existing_paths():
    text = (ROOT / ".squad" / "feature-map.md").read_text(encoding="utf-8")
    rows = (line for line in text.splitlines() if line.startswith("| ") and "`" in line)
    paths = [path for row in rows for path in re.findall(r"`([^`]+)`", row)]

    assert paths, "The feature map must contain code and test references."
    missing = [path for path in paths if not (ROOT / path).exists()]
    assert not missing, f"Feature map references missing paths: {missing}"


def test_active_specialist_charters_point_to_feature_map():
    roster = (ROOT / ".squad" / "team.md").read_text(encoding="utf-8")
    members = roster.partition("## Members")[2].partition("## Built-in Support Agents")[0]
    charters = re.findall(r"`(\.squad/agents/[^`]+/charter\.md)`", members)

    assert charters, "The Squad roster must name its specialist charters."
    missing = [
        path
        for path in charters
        if ".squad/feature-map.md" not in (ROOT / path).read_text(encoding="utf-8")
    ]
    assert not missing, f"Specialist charters missing the feature map: {missing}"
