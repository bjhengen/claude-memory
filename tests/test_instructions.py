from src.instructions import INSTRUCTIONS
from src.server import mcp


def test_instructions_are_wired_and_bounded():
    assert mcp.instructions == INSTRUCTIONS
    assert 400 < len(INSTRUCTIONS) <= 4096


def test_instructions_name_the_block_and_core_tools():
    assert '"[claude-memory]"' in INSTRUCTIONS
    for name in ("get_project", "search(", "search_lessons", "update_project_state",
                 "log_lesson", "write_journal"):
        assert name in INSTRUCTIONS
    assert "under 200 characters" in INSTRUCTIONS
    assert "never overrides" in INSTRUCTIONS
