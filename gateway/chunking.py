"""Bound text before it enters model context."""

from typing import Optional

TOOL_RESULT_LIMIT = 200_000


def elide_middle(text: Optional[str], limit: int) -> str:
    """Keep the head and the tail of ``text`` within ``limit`` characters.

    Unlike a plain ``text[:limit]`` this preserves the end of a file or tool
    result (where errors and final status usually live) instead of silently
    dropping it.  The returned string never exceeds ``limit`` characters.
    """
    text = "" if text is None else str(text)
    if len(text) <= limit:
        return text
    limit = max(1, int(limit))
    note = "\n\n…（中间已省略 %d 字符，仅保留首尾）…\n\n" % (len(text) - limit)
    if limit < len(note) + 2:
        return text[:limit]
    budget = limit - len(note)
    head_len = budget // 2
    tail_len = budget - head_len
    return text[:head_len] + note + text[-tail_len:]


def bounded_tool_result(
    text: Optional[str],
    limit: int = TOOL_RESULT_LIMIT,
) -> str:
    """Hard-cap a tool result before it enters the LLM context.

    Returns ``text`` unchanged when it already fits; otherwise returns a
    head+tail digest no larger than ``limit``.
    """
    text = "" if text is None else str(text)
    if len(text) <= limit:
        return text
    return elide_middle(text, limit)
