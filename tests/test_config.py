"""Parsing of configuration values that come from the environment."""

import pytest

from src.config import parse_session_context_max_chars


@pytest.mark.parametrize("raw, expected", [
    (None, 2000),
    ("", 2000),
    ("  ", 2000),
    ("abc", 2000),
    ("100", 600),
    ("5000", 5000),
    (" 1500 ", 1500),
    ("99999", 8000),
])
def test_session_context_max_chars(raw, expected):
    assert parse_session_context_max_chars(raw) == expected
