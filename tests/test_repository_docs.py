"""Keep authoritative Markdown and the evaluated instruction sources."""
from collections import defaultdict
from fnmatch import fnmatch
import hashlib
import json
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]
# Squad SDK upgrade source; `squad upgrade` mirrors it into the live team files.
SQUAD_TEMPLATES = ".squad/templates/"


def _tracked_paths():
    tracked = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=ROOT, check=True, capture_output=True, timeout=10,
    )
    return [name for name in tracked.stdout.decode("utf-8").split("\0")
            if name and not name.startswith(SQUAD_TEMPLATES) and (ROOT / name).is_file()]


def test_markdown_documents_are_not_byte_identical_copies():
    copies = defaultdict(list)
    for name in _tracked_paths():
        if not name.lower().endswith(".md"):
            continue
        content = (ROOT / name).read_bytes()
        if content.strip():
            copies[hashlib.sha256(content).digest()].append(name)
    duplicates = [paths for paths in copies.values() if len(paths) > 1]
    assert not duplicates, f"Keep one authoritative document and link to it: {duplicates}"


def test_agent_instruction_text_matches_evaluated_sources():
    evidence = json.loads((ROOT / "tests" / "fixtures" / "agent-context.json").read_text(encoding="utf-8"))
    patterns = (
        ".github/copilot-instructions.md", ".github/instructions/*.instructions.md",
        ".github/agents/*.md", ".claude/rules/*.md", ".claude/agents/*.md",
        ".cursor/rules/*",
    )
    actual = {}
    for name in _tracked_paths():
        lower = name.lower()
        if (Path(lower).name not in {"agents.md", "claude.md", "gemini.md", "skill.md", ".cursorrules"}
                and not any(fnmatch(lower, pattern) for pattern in patterns)):
            continue
        text = (ROOT / name).read_text(encoding="utf-8")
        actual[name] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    squad = evidence.get("squad_sources", {})
    squad_patterns = (".github/agents/squad.agent.md", ".github/skills/*/SKILL.md")
    unexpected = [name for name in squad if not any(fnmatch(name, pattern) for pattern in squad_patterns)]
    assert not unexpected, f"Only Squad-owned files may be pinned outside the evaluated sources: {unexpected}"
    assert actual == {**evidence["sources"], **squad}, (
        "Agent text differs from the evaluated sources. Re-evaluate the changed "
        "instruction set and update tests/fixtures/agent-context.json with the evidence."
    )


def test_squad_policy_text_matches_reviewed_sources():
    evidence = json.loads((ROOT / "tests" / "fixtures" / "agent-context.json").read_text(encoding="utf-8"))
    for name, expected in evidence["squad_policy_sources"].items():
        assert name.startswith(".squad/") and name.endswith(".md"), name
        text = (ROOT / name).read_text(encoding="utf-8")
        assert hashlib.sha256(text.encode("utf-8")).hexdigest() == expected, (
            f"Re-review changed Squad policy before updating its pin: {name}"
        )


if __name__ == "__main__":
    test_markdown_documents_are_not_byte_identical_copies()
    test_agent_instruction_text_matches_evaluated_sources()
    test_squad_policy_text_matches_reviewed_sources()
