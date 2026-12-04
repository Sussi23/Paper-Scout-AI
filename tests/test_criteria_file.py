"""The shipped screening criteria file must exist, load without fallback and define the four labels."""
from pathlib import Path

from backend.agent.instructions import build_system_instruction, load_criteria
from backend.agent.schemas import RelevanceLabel

ROOT = Path(__file__).resolve().parent.parent
CRITERIA = ROOT / "evaluation" / "screening_criteria.md"
MAX_CHARS = 4000  # the text is sent with every model call, so keep it short


def test_criteria_file_loads_without_fallback():
    text, warning = load_criteria(CRITERIA)
    assert warning is None
    assert text.strip()


def test_criteria_define_exactly_the_four_labels():
    text, _ = load_criteria(CRITERIA)
    for label in RelevanceLabel:
        assert f"- {label.value}:" in text, label.value


def test_criteria_keep_key_safety_and_boundary_rules():
    text, _ = load_criteria(CRITERIA)
    lowered = text.lower()
    assert "without an abstract a paper can never be" in lowered  # boundary rule used by the agent
    assert "untrusted" in lowered  # prompt-injection reminder
    assert "never inflate" in lowered  # honesty about fewer results


def test_criteria_are_appended_to_the_system_instruction_and_stay_short():
    text, _ = load_criteria(CRITERIA)
    assert len(text) <= MAX_CHARS
    assert text in build_system_instruction(text)
