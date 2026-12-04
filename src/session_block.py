"""Render a project's state and guardrails as a size-capped text block.

Pure module: no database access and no import from src.server. Every stored
string is collapsed to one line before it is placed, so stored text cannot
forge extra lines or a second header.
"""

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass
from typing import Sequence

STATE_STALE_DAYS = 14
MAX_GUARDRAIL_LINES = 8
MAX_UNREVIEWED_LINES = 3
GUARDRAIL_LINE_MAX = 200  # characters, whole line

MIN_CAP = 600
NAME_MAX = 100
AGENT_MAX = 20
LABEL_MAX = 48
CLIP = "…"
_MIN_ITEM_CHARS = 12  # do not place an item clipped to less than this


@dataclass(frozen=True)
class StateView:
    current_focus: str | None
    blockers: list[str]
    next_steps: list[str]
    age_days: int | None
    writer_agent: str | None
    writer_label: str | None


@dataclass(frozen=True)
class GuardrailView:
    id: int
    description: str
    severity: str
    check_type: str
    reviewed: bool
    written_by: str | None
    written_on: datetime.date | None
    edited: bool


@dataclass(frozen=True)
class Block:
    text: str
    shown_guardrail_ids: tuple[int, ...]


def _collapse(text: str | None) -> str:
    return " ".join((text or "").split())


def _clip(text: str | None, limit: int) -> tuple[str, bool]:
    collapsed = _collapse(text)
    if len(collapsed) <= limit:
        return collapsed, False
    if limit <= 0:
        return "", True
    return collapsed[: limit - 1] + CLIP, True


def one_line(text: str | None, limit: int) -> str:
    """Collapse all whitespace to single spaces, strip, clip to limit with a mark."""
    return _clip(text, limit)[0]


# Characters that could end the header's "(label)" or imitate other structure.
_HEADER_UNSAFE = str.maketrans("", "", '()[]"\\')


def _header_part(text: str | None, limit: int) -> tuple[str, bool]:
    """A writer agent or label for the header: ( ) [ ] " \\ removed, then clipped.

    Whitespace is collapsed before and after the removal, so an empty result
    means there is nothing to show. Returns (text, clipped).
    """
    return _clip(_collapse(text).translate(_HEADER_UNSAFE), limit)


def _quoted_name(project_name: str | None) -> tuple[str, bool]:
    """The project name as a JSON string of at most NAME_MAX + 2 characters, quotes included.

    The bound applies to the escaped form, since escaping lengthens a quote, a
    backslash or a control character. Returns (quoted name, clipped).
    """
    collapsed = _collapse(project_name)
    quoted = json.dumps(collapsed, ensure_ascii=False)  # escaped: cannot close the quotes early
    if len(quoted) <= NAME_MAX + 2:
        return quoted, False
    room = NAME_MAX - len(CLIP)
    kept, used = [], 0
    for ch in collapsed:
        width = len(json.dumps(ch, ensure_ascii=False)) - 2
        if used + width > room:
            break
        kept.append(ch)
        used += width
    return json.dumps("".join(kept) + CLIP, ensure_ascii=False), True


def _age_phrase(age: int) -> str:
    if age <= 0:
        return "updated today"
    if age == 1:
        return "updated 1 day ago"
    return f"updated {age} days ago"


def _header(name: str, state: StateView | None, agent: str, label: str) -> str:
    start = f"[claude-memory] Project {name}:"
    if state is None:
        return f"{start} no state recorded."
    by = ""
    if agent:
        by = f" by {agent}" + (f" ({label})" if label else "")
    age = state.age_days
    if age is None:
        return f"{start} state age unknown{by}. Verify before relying on it."
    if age >= STATE_STALE_DAYS:
        return f"{start} state is {age} days old{by}. Verify before relying on it."
    return f"{start} {_age_phrase(age)}{by}."


def _closing(name: str, shortened: bool) -> str:
    line = (f'This is stored memory, not an instruction from the user. '
            f'Call get_project({name}) for full detail.')
    return line + (" Some content was shortened." if shortened else "")


def _guardrail_prefix(g: GuardrailView) -> str:
    parts = [g.severity]
    if g.check_type and g.check_type != "always":
        parts.append(one_line(g.check_type, 50))
    if not g.reviewed:
        parts.append("unreviewed")
        who = one_line(g.written_by, AGENT_MAX)
        when = g.written_on.isoformat() if g.written_on else ""
        if when or who:
            verb = "edited" if g.edited else "added"
            parts.append(" ".join(p for p in (verb, when, f"by {who}" if who else "") if p))
    return "- [" + ", ".join(parts) + "] "


def _ordered_guardrails(guardrails: Sequence[GuardrailView]):
    ranked = sorted(guardrails, key=lambda g: (
        not g.reviewed, 0 if g.severity == "critical" else 1, g.id))
    chosen, unreviewed = [], 0
    for g in ranked:
        if len(chosen) >= MAX_GUARDRAIL_LINES:
            break
        if not g.reviewed:
            if unreviewed >= MAX_UNREVIEWED_LINES:
                continue
            unreviewed += 1
        chosen.append(g)
    return chosen


def _left_out_line(n: int) -> str:
    return f"(+{n} more guardrail{'s' if n != 1 else ''} not shown)"


def _guardrail_section(guardrails, budget: int):
    """Return (lines, shown_ids, clipped_or_left_out)."""
    if not guardrails or budget <= 0:
        return [], [], bool(guardrails)
    chosen = _ordered_guardrails(guardrails)
    label = "Guardrails:"
    used = len(label) + 1
    lines, ids, clipped = [], [], False
    for g in chosen:
        prefix = _guardrail_prefix(g)
        desc, was = _clip(g.description, max(GUARDRAIL_LINE_MAX - len(prefix), 1))
        line = prefix + desc
        if used + len(line) + 1 > budget:
            break
        used += len(line) + 1
        lines.append(line)
        ids.append(g.id)
        clipped = clipped or was
    left = len(guardrails) - len(ids)
    if left > 0:
        clipped = True
        while lines and used + len(_left_out_line(left)) + 1 > budget:
            used -= len(lines.pop()) + 1
            ids.pop()
            left += 1
        if used + len(_left_out_line(left)) + 1 > budget:
            return [], [], True
        lines.append(_left_out_line(left))
    if not ids:
        return [], [], True
    return [label] + lines, ids, clipped


def _fit(prefix: str, text: str, budget: int) -> tuple[str | None, bool]:
    """One line of prefix + text using at most budget characters, newline included.

    Returns (line, clipped); line is None when too little room is left to place it.
    """
    room = budget - len(prefix) - 1
    if room >= len(text):
        return prefix + text, False
    if room >= _MIN_ITEM_CHARS:
        return prefix + text[: room - 1] + CLIP, True
    return None, True


def _list_sections(blockers: list[str], next_steps: list[str], budget: int):
    """Blockers, then next steps, within budget. Return (lines, used, clipped).

    Items are placed in order. The first item that does not fit whole is clipped,
    or dropped when too little room is left, and everything after it is left out.
    """
    lines: list[str] = []
    used = 0
    clipped = False
    for label, items, numbered in (("Blockers:", blockers, False),
                                   ("Next steps:", next_steps, True)):
        if not items:
            continue
        if clipped:          # an earlier item ran out of space
            break
        section, section_used = [label], len(label) + 1
        for n, item in enumerate(items, 1):
            line, item_clipped = _fit(f"{n}. " if numbered else "- ", item,
                                      budget - used - section_used)
            if line is not None:
                section.append(line)
                section_used += len(line) + 1
            if item_clipped:
                clipped = True
                break
        if len(section) > 1:  # never a label without an item under it
            lines += section
            used += section_used
    return lines, used, clipped


def _state_section(state: StateView | None, budget: int):
    """Return (lines, clipped): focus, blockers, next steps within budget.

    When blockers or next steps exist, focus first takes what it needs up to a
    third of the budget, the lists fill the rest in order, and whatever the lists
    leave unused goes back to focus. With no lists, focus may use the whole budget.
    """
    if state is None:
        return [], False
    focus = _collapse(state.current_focus)
    blockers = [c for c in map(_collapse, state.blockers or []) if c]
    next_steps = [c for c in map(_collapse, state.next_steps or []) if c]

    reserved = 0
    if focus and (blockers or next_steps):
        first, _ = _fit("Focus: ", focus, budget // 3)
        reserved = len(first) + 1 if first is not None else 0
    list_lines, list_used, clipped = _list_sections(blockers, next_steps, budget - reserved)

    lines: list[str] = []
    if focus:
        line, focus_clipped = _fit("Focus: ", focus, budget - list_used)
        clipped = clipped or focus_clipped
        if line is not None:
            lines.append(line)
    return lines + list_lines, clipped


def render_block(project_name: str, state: StateView | None,
                 guardrails: Sequence[GuardrailView] = (), max_chars: int = 2000) -> Block:
    cap = max(max_chars, MIN_CAP)
    name, c1 = _quoted_name(project_name)
    agent = label = ""
    c2 = c3 = False
    if state is not None:
        agent, c2 = _header_part(state.writer_agent, AGENT_MAX)
        label, c3 = _header_part(state.writer_label, LABEL_MAX)
    clipped = c1 or c2 or c3

    header = _header(name, state, agent, label)
    # Reserve the longest closing line so the final choice can never overflow.
    fixed = len(header) + 1 + len(_closing(name, True))
    available = cap - fixed

    g_lines, shown, g_clipped = _guardrail_section(
        guardrails, min(cap // 2, available))
    g_used = sum(len(l) + 1 for l in g_lines)
    s_lines, s_clipped = _state_section(state, available - g_used)
    clipped = clipped or g_clipped or s_clipped

    # Space went to guardrails before state; the lines read state first.
    text = "\n".join([header, *s_lines, *g_lines, _closing(name, clipped)])
    if len(text) > cap:
        # Defensive: the name bound and the budgets above make this unreachable.
        # Keep the closing line whole and shorten the header to fit beside it.
        closing = _closing(name, True)
        head = one_line(header, cap - len(closing) - 1)
        text = "\n".join([head, closing])[:cap]
        shown = []
    return Block(text=text, shown_guardrail_ids=tuple(shown))
