"""Shared fence-aware splitter for markdown-sidecar files (athenaeum#527).

Both :mod:`athenaeum.pending_merges` (``_pending_merges.md``) and
:mod:`athenaeum.answers` (``_pending_questions.md``) store one record per
markdown block, separated by ``## `` headers and bare ``---`` dividers, where a
record's body may legitimately contain fenced content whose ``---`` / ``## ``
lines must NOT be treated as block boundaries.

Historically each module carried its OWN copy of this splitter, and they
diverged: ``pending_merges`` gained full fence tracking plus unclosed-fence
recovery to fix athenaeum#394, while ``answers`` still split naively on
``startswith("## ")`` and bare ``---``. A ``---`` or ``## `` inside a fenced
answer body therefore split an ``answers`` block and silently dropped the tail —
taking a human's answer with it (audit M11 / athenaeum#527). This module is now the
single implementation of that split so the two callers cannot diverge again; the
athenaeum#394 fence-tracking fix and its unclosed-fence recovery live here once.

Callers parameterize the things that genuinely differ between the sidecars:

- ``block_header_re`` — what starts a new top-level block OUTSIDE a fence.
  Pending merges uses its canonical ``## [DATE] Merge: "..."`` header, so a
  non-canonical ``## `` line (a ``## From `<scope>/<file>`` subsection written
  into a merged Draft body) is absorbed as body content. Pending questions uses
  ``^## `` (any level-2 heading), so a block with a *malformed* header is
  preserved verbatim as its own block for a human to fix, rather than being
  silently absorbed into its neighbor.
- ``fence_open_re`` — what opens a fence. Pending merges wraps its Draft body in
  a ``` ```markdown ``` fence (:data:`MARKDOWN_FENCE_OPEN_RE`); a pending
  question's free-form answer body may contain any backtick code fence
  (:data:`GENERIC_FENCE_OPEN_RE`).
- ``recovery_header_re`` — the header that RECOVERS a block boundary when a
  fence was left unclosed. This is always the *canonical* header pattern (a real
  record header never legitimately appears inside fenced body content), which
  for pending questions is narrower than ``block_header_re``: a ``## `` heading
  a human typed inside an (as-yet-unclosed) fenced answer must stay body
  content, only a real ``Entity:`` header forces recovery. Defaults to
  ``block_header_re`` when the two coincide (pending merges).

The FENCE tracking and its unclosed-fence recovery — the logic that actually
diverged and caused the athenaeum#394/#527 data loss — is shared and identical for both.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable

log = logging.getLogger("athenaeum.sidecar_blocks")

# A fence closes on a bare backtick-run line, and closes the currently open
# fence only when its length EXACTLY matches the opener's (not CommonMark's "at
# least as many" rule). This lets a body nest an inner fence of a *different*
# backtick-run length inside the enclosing fence without prematurely closing it.
FENCE_CLOSE_RE = re.compile(r"^(?P<fence>`{3,})$")

# Pending-merges Draft convention: a fence opens only on ``` ```markdown ```.
# The Draft wrapper is always ``` ```markdown ```, so a bare ``` inside the body
# never opens (or closes, unless it matches the outer length) a fence.
MARKDOWN_FENCE_OPEN_RE = re.compile(r"^(?P<fence>`{3,})markdown$")

# Generic backtick code fence: 3+ backticks then an optional info string that
# contains no backtick (``` , ```python , ````toml , ...). Used for a pending
# question's free-form answer body, which may embed any fenced code block.
GENERIC_FENCE_OPEN_RE = re.compile(r"^(?P<fence>`{3,})(?P<info>[^`]*)$")


def scan_fence_state(line: str, fence_len: int, *, fence_open_re: re.Pattern[str]) -> int:
    """Return the updated open-fence backtick-length after ``line``.

    ``fence_len`` is the backtick count of the currently open fence, or ``0``
    when no fence is open. ``fence_open_re`` selects what opens a fence (see the
    module docstring). A fence closes only on a bare backtick-run line whose
    length EXACTLY matches the opener's, so a body can nest a shorter or longer
    inner fence without closing the outer one.

    This is the single fence state machine used by both sidecar splitters and by
    ``pending_merges.parse_merge_block`` so a Draft/answer body's fence boundaries are
    recognized the same way everywhere (athenaeum#292/#527).
    """
    stripped = line.strip()
    if fence_len:
        close_match = FENCE_CLOSE_RE.match(stripped)
        if close_match and len(close_match.group("fence")) == fence_len:
            return 0
        return fence_len
    open_match = fence_open_re.match(stripped)
    return len(open_match.group("fence")) if open_match else 0


#: Every character :meth:`str.splitlines` breaks a line at.
_LINE_BREAKS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_HEADER_AT_LINE_START_RE = re.compile(f"(^|[{_LINE_BREAKS}])(?=## \\[)")
#: A line a block reader takes for a field, or for the start of a fence.
_FIELD_OR_FENCE_RE = re.compile(r"^(\s*)(?=\*\*|`{3,}|Members involved:)")
#: The pending-merges header, the only line that ends a draft's fence early.
_MERGE_HEADER_AT_LINE_START_RE = re.compile(
    f'(^|[{_LINE_BREAKS}])(?=## \\[[^\\]]+\\] Merge: ")'
)


def one_line(text: str) -> str:
    """*text* for a single-line block field: every line break becomes a space."""
    return " ".join(str(text).splitlines())


def escape_block_headers(text: str) -> str:
    """Indent any line of *text* that reads as a block header by one space.

    For text inside a fence, where nothing else is read as structure.
    """
    return _HEADER_AT_LINE_START_RE.sub(r"\1 ", text)


def escape_draft_text(text: str) -> str:
    """A merge draft made safe to write inside its fence.

    Only a full merge header is indented: the draft is written to a page on
    approval, so every other line is left as it is.
    """
    return _MERGE_HEADER_AT_LINE_START_RE.sub(r"\1 ", text)


def escape_block_text(text: str, *, inline_first: bool = True) -> str:
    """*text* made safe to write unfenced into a block.

    No line of the result starts a block, ends one, opens a fence or reads as a
    ``**Key**:`` field. *inline_first* says the first line follows a field label
    on the same line, so only the rest can be read as structure. Blank lines
    are dropped: a blank line ends the field, and what follows reads as answer.
    """
    out: list[str] = []
    for index, line in enumerate(str(text).splitlines()):
        if index and not line.strip():
            continue
        if not (inline_first and index == 0):
            if line.strip() == "---":
                line = line.replace("---", "\\---", 1)
            elif line.startswith("## "):
                line = f" {line}"
            else:
                line = _FIELD_OR_FENCE_RE.sub(r"\1\\", line, count=1)
        elif line.lstrip().startswith("Members involved:"):
            line = f"\\{line.lstrip()}"
        out.append(line)
    return "\n".join(out)


def outside_fences(text: str) -> str:
    """The lines of a block that are not inside a fenced field."""
    out: list[str] = []
    held: list[str] = []
    fence_len = 0
    for line in text.splitlines():
        next_len = scan_fence_state(line, fence_len, fence_open_re=GENERIC_FENCE_OPEN_RE)
        if fence_len or next_len:
            held.append(line)
        else:
            out.append(line)
        if not next_len:
            held.clear()
        fence_len = next_len
    # A fence that never closes hides none of the engine's own stamps: a
    # write-back line with the note it is always written with. Nothing else
    # after it counts, so text typed there cannot act as one of the fields.
    for line, following in zip(held, held[1:]):
        if line.startswith("**Write-back**:") and following.startswith("**Noted**:"):
            out += [line, following]
    return "\n".join(out)


def split_blocks(
    text: str,
    *,
    block_header_re: re.Pattern[str],
    fence_open_re: re.Pattern[str],
    recovery_header_re: re.Pattern[str] | None = None,
    context: str = "sidecar",
    is_body: Callable[[list[str], int, list[str]], bool] | None = None,
) -> list[str]:
    """Split ``text`` into per-record markdown blocks, fence-aware (athenaeum#394/#527).

    Only a line matching ``block_header_re`` starts a new top-level block. A bare
    ``---`` OUTSIDE a fence ends the current block. While a fence is open (opened
    per ``fence_open_re``), ``---`` / ``## `` lines are body content, never block
    delimiters — this is what stops a fenced Draft body or a human's fenced
    answer from being split and silently truncated.

    An unclosed fence is recovered at the next ``recovery_header_re`` line
    (defaults to ``block_header_re``) rather than swallowing every following
    block into the malformed one; a real record header never legitimately
    appears inside fenced body content. ``context`` names the caller in the
    recovery warnings.

    ``is_body``, when given, is asked about each unfenced header line and ``---``
    that would end the current block: called with every line of the text, the
    line's index and the block so far, it returns true when the line belongs to
    the block's text.

    Returns the block texts, each beginning with its ``## `` header; inter-block
    preamble (the file leader, stray text) is discarded.
    """
    recovery_re = recovery_header_re or block_header_re
    blocks: list[str] = []
    current: list[str] = []
    fence_len = 0
    lines = text.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        new_fence_len = scan_fence_state(line, fence_len, fence_open_re=fence_open_re)
        if fence_len:
            if new_fence_len == 0:
                fence_len = 0
                if current:
                    current.append(line)
                continue
            if recovery_re.match(line) and not (
                current and is_body and is_body(lines, index, current)
            ):
                # A canonical header appearing while a fence is still "open"
                # means a prior block's fence was left unclosed (malformed
                # input). Recover the boundary here instead of silently
                # swallowing every subsequent block into the malformed one.
                log.warning(
                    "%s: unclosed fence before block header %r; recovering block boundary",
                    context,
                    line[:80],
                )
                fence_len = 0
                while is_body and current and current[-1].strip() in ("", "---"):
                    current.pop()  # the divider before this header, not body text
                if current:
                    blocks.append("\n".join(current).rstrip())
                current = [line]
                continue
            if current:
                current.append(line)
            continue
        if new_fence_len:
            fence_len = new_fence_len
            if current:
                current.append(line)
            continue
        starts = block_header_re.match(line)
        if (starts or stripped == "---") and current and is_body and is_body(lines, index, current):
            current.append(line)
        elif starts:
            if current:
                blocks.append("\n".join(current).rstrip())
            current = [line]
        elif stripped == "---":
            if current:
                blocks.append("\n".join(current).rstrip())
                current = []
        else:
            if current:
                current.append(line)
    if fence_len:
        log.warning(
            "%s: reached end of file with an unclosed fence in the last block; flushing anyway",
            context,
        )
    if current:
        blocks.append("\n".join(current).rstrip())
    return [b for b in blocks if b.startswith("## ")]
