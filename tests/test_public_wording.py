"""The public description of ACE stays true to the code.

The README, the agent files and the package and citation metadata all describe ACE in
one sentence. These checks fail the build when that sentence drifts: when the counts no
longer match the code, or when wording returns that claims more than ACE does today.
"""
from pathlib import Path

from ace_engine.countries import COUNTRIES

ROOT = Path(__file__).resolve().parents[1]
FILES = ["README.md", "AGENTS.md", "llms.txt", "pyproject.toml", "CITATION.cff"]
LANGUAGES = 3 + len(list((ROOT / "src" / "ace_engine" / "locales").glob("*.yaml")))

# Each phrase claims more than a preview on a simulated phone can support.
OVERSTATED = [
    "WhatsApp and MCP)",          # MCP is how assistants connect, not a phone channel
    "every phone is reached",     # the design reaches every phone; ACE is not on a live line yet
    "put ACE live",
    "always right for that person",
]


def _text(name: str) -> str:
    return " ".join((ROOT / name).read_text(encoding="utf-8").split())


def test_no_overstated_wording():
    for name in FILES:
        text = _text(name)
        for phrase in OVERSTATED:
            assert phrase not in text, f"{name} says: {phrase}"


def test_counts_match_the_code():
    for name in ["pyproject.toml", "CITATION.cff", "llms.txt", "README.md", "AGENTS.md"]:
        text = _text(name)
        assert f"{LANGUAGES} languages" in text, f"{name} should say {LANGUAGES} languages"
        assert f"{len(COUNTRIES)} " in text, f"{name} should say {len(COUNTRIES)} countries"


def test_preview_status_is_stated():
    for name in ["README.md", "AGENTS.md", "llms.txt"]:
        assert "live short code" in _text(name), f"{name} should say ACE is not on a live short code yet"
