# SPDX-FileCopyrightText: 2026 Kiloloop
# SPDX-License-Identifier: Apache-2.0
"""Merge two versions of a Markdown memory file that changed on two machines.

The sync engine registers this file as a git merge driver for the rebase it
runs, so git calls it only for a note both sides changed. The rule: a line
either side added is in the result, and a line either side removed is not.
When both sides rewrote the same line or heading, both new versions stay,
upstream's first.

The unit is the entry, not the line: a ``## `` heading with its section, or a
line with the lines indented under it. Entries are matched by their first line
and merged inside, so a sub-line many entries share (``Status: open``) never
leaves its own. New date headings, and new entries that carry a timestamp, are
ordered newest first.

That rule is about text, not meaning, so whenever the two sides' changes
touch, other than two plain additions, the file is reported for the
coordinator to consolidate.

Run as a script by path, with ``python -I``: standard library only.
"""

from __future__ import annotations

import difflib
import heapq
import json
import re
import sys
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

#: Starts each stderr line that names a merged file; a JSON object follows.
REPORT_PREFIX = "agent-memory-merged: "

_HEADING = "## "
#: What orders a new entry: a heading's date, or the provenance :func:`agent_memory.workflow.format_entry`
#: ends an entry with, whose source is free text.
_STAMP = re.compile(
    r"^(?:## (\d{4}-\d{2}-\d{2})\s*|- .*, (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)(?:, source: .*)?\))$"
)


class _Entry:
    """A line that is not blank, the blank lines before it, and what belongs under it.

    Entries compare by their first line alone, which is what aligns two versions. Blank lines
    never take part: one that matched by chance would make its neighbours look added.
    """

    __slots__ = ("text", "gap", "body")

    def __init__(self, text: str, gap: int, body: List["_Entry"]) -> None:
        self.text = text
        self.gap = gap
        self.body = body

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Entry) and self.text == other.text

    def __hash__(self) -> int:
        return hash(self.text)

    @property
    def is_heading(self) -> bool:
        return self.text.startswith(_HEADING)

    @property
    def stamp(self) -> str:
        match = _STAMP.match(self.text)
        return (match.group(1) or match.group(2)) if match else ""


def merge(base: str, ours: str, theirs: str) -> Tuple[str, bool]:
    """The merged text, and whether the two sides' changes touch, so somebody should read the result."""
    entries, contested = _merge(*(_parse(text) for text in (base, ours, theirs)))
    out: List[str] = []
    _render(entries, out)
    return "\n".join(out) + "\n" if out else "", contested


# --- text to entries and back -------------------------------------------------


def _parse(text: str) -> List[_Entry]:
    opening: List[Tuple[str, int]] = []
    sections: List[Tuple[str, int, List[Tuple[str, int]]]] = []
    lines, blanks = opening, 0
    for line in text.split("\n"):
        if not line.strip():
            blanks += 1
            continue
        if line.startswith(_HEADING):
            lines = []
            sections.append((line, blanks, lines))
        else:
            lines.append((line, blanks))
        blanks = 0
    return _nest(opening) + [_Entry(heading, gap, _nest(body)) for heading, gap, body in sections]


def _nest(lines: Sequence[Tuple[str, int]]) -> List[_Entry]:
    """Each least-indented line with the deeper ones that follow it."""
    if not lines:
        return []
    margin = min(_indent(line) for line, _ in lines)
    groups: List[List[Tuple[str, int]]] = []
    for line in lines:
        if not groups or _indent(line[0]) == margin:
            groups.append([])
        groups[-1].append(line)
    return [_Entry(*group[0], _nest(group[1:])) for group in groups]


def _indent(line: str) -> int:
    expanded = line.expandtabs(4)
    return len(expanded) - len(expanded.lstrip())


def _render(entries: Sequence[_Entry], out: List[str]) -> None:
    for entry in entries:
        out.extend([""] * (entry.gap if out else 0))
        out.append(entry.text)
        _render(entry.body, out)


def _whole(entries: Sequence[_Entry]) -> List[Any]:
    """Entries as plain data, to compare more than their first lines."""
    return [(entry.text, _whole(entry.body)) for entry in entries]


# --- the merge ------------------------------------------------------------------


def _merge(base: List[_Entry], ours: List[_Entry], theirs: List[_Entry]) -> Tuple[List[_Entry], bool]:
    one, two = _Changes(base, ours), _Changes(base, theirs)
    contested = one.touches(two)
    contested |= _settle_moves(one, two, one.moved)
    contested |= _settle_moves(two, one, two.moved - one.moved)
    contested |= _join_headings(one, two)
    out: List[_Entry] = []
    for index in range(len(base) + 1):
        for entry in _combine(one.added.get(index, []), two.added.get(index, []), fresh=not base):
            if entry.is_heading:
                entry.gap = max(entry.gap, 1)
            out.append(entry)
        if index == len(base):
            break
        was, first, second = base[index], one.kept.get(index), two.kept.get(index)
        if first and second:
            body, both = _merge(was.body, first.body, second.body)
            # Whichever side changed the spacing before the entry decides it.
            out.append(_Entry(was.text, first.gap if first.gap != was.gap else second.gap, body))
            contested |= both
        elif first or second:
            left, changes = (first, two) if first else (second, one)
            if was not in changes.moved:
                rest = _additions(was, left)
                out.extend(rest)
                contested |= bool(rest)
    # What stood above the headings must not slip into a section the other side added there.
    out.sort(key=lambda entry: entry.is_heading)
    return out, contested


def _additions(was: _Entry, now: _Entry) -> List[_Entry]:
    """An entry the other side removed comes back only to hold what this side added to it."""
    if _whole(was.body) == _whole(now.body):
        return []
    body, _ = _merge(was.body, now.body, [])
    return [_Entry(now.text, now.gap, body)] if body else []


class _Changes:
    """One side against the base, by base index."""

    def __init__(self, base: Sequence[_Entry], side: Sequence[_Entry]) -> None:
        #: The side's own copy of each entry it kept in place.
        self.kept: Dict[int, _Entry] = {}
        #: Each change as the base range it replaces (empty for a plain addition).
        self.ranges: List[Tuple[int, int]] = []
        #: What the side has before an index that the base does not have there.
        self.added: Dict[int, List[_Entry]] = {}
        for tag, start, end, low, high in difflib.SequenceMatcher(None, base, side, autojunk=False).get_opcodes():
            if tag == "equal":
                self.kept.update(zip(range(start, end), side[low:high]))
                continue
            self.ranges.append((start, end))
            if high > low:
                self.added[start] = list(side[low:high])
        self.base = _single(base)
        self.side = _single(side)
        self.present = set(side)
        #: An entry the base and the side each have once, in different places, was moved, not added.
        self.moved: Set[_Entry] = {
            entry for entries in self.added.values() for entry in entries if entry in self.base and entry in self.side
        }

    def replace(self, entry: _Entry, by: Sequence[_Entry]) -> None:
        self.added = {
            index: [new for old in entries for new in (by if old == entry else [old])]
            for index, entries in self.added.items()
        }

    def touches(self, other: "_Changes") -> bool:
        """Whether a change here overlaps or abuts a different one there, two plain additions or removals aside."""
        for start, end in self.ranges:
            for low, high in other.ranges:
                if start > high or low > end or (start == end and low == high):
                    continue
                mine, yours = self.added.get(start, []), other.added.get(low, [])
                if (mine or yours) and (start, end, _whole(mine)) != (low, high, _whole(yours)):
                    return True
        return False


def _single(entries: Sequence[_Entry]) -> Dict[_Entry, _Entry]:
    counts = Counter(entries)
    return {entry: entry for entry in entries if counts[entry] == 1}


def _settle_moves(mover: _Changes, other: _Changes, moved: Set[_Entry]) -> bool:
    """Give each entry ``mover`` moved the other side's changes: a removal stands, an edit goes with it.
    One that both moved stays where ``mover`` put it."""
    contested = False
    for entry in moved:
        was, now, there = mover.base[entry], mover.side[entry], other.side.get(entry)
        if there is not None:
            body, both = _merge(was.body, now.body, there.body)
            mover.replace(entry, [_Entry(now.text, now.gap, body)])
            if entry in other.moved:
                other.replace(entry, [])
            contested |= both or entry in other.moved
        elif entry in other.present:
            contested = True  # the other side has several now; every copy stays
        else:
            mover.replace(entry, _additions(was, now))
            contested = True
    return contested


def _join_headings(one: _Changes, two: _Changes) -> bool:
    """A heading both sides added is one section."""
    contested = False
    for entries in list(one.added.values()):
        for entry in entries:
            there: Optional[_Entry] = two.side.get(entry)
            if entry.is_heading and there is not None and entry in one.side and entry not in one.base:
                body, both = _merge([], entry.body, there.body)
                one.replace(entry, [_Entry(entry.text, max(entry.gap, there.gap), body)])
                two.replace(entry, [])
                contested |= both
    return contested


def _combine(first: List[_Entry], second: List[_Entry], *, fresh: bool) -> List[_Entry]:
    """Two additions in one place: both, except that a section or file new on both sides (``fresh``) has the
    opening entries they share, a template's, once."""
    if not first or not second or _whole(first) == _whole(second):
        return first or second
    head = 0
    while fresh and head < min(len(first), len(second)) and _whole([first[head]]) == _whole([second[head]]):
        head += 1
    left, right = first[head:], second[head:]
    if all(entry.stamp for entry in (*left, *right)):
        middle = list(heapq.merge(left, right, key=lambda entry: entry.stamp, reverse=True))
    else:
        middle = left + right
    if left and right:
        # Both groups opened with the space that follows what precedes them; only one still does.
        displaced = right[0] if middle[0] is left[0] else left[0]
        before = middle[[entry is displaced for entry in middle].index(True) - 1]
        if displaced.text.startswith("- ") and before.text.startswith("- "):
            displaced.gap = 0
    return first[:head] + middle


def main(argv: Sequence[str]) -> int:
    """``merge_notes.py BASE OURS THEIRS PATH``, git's ``%O %A %B %P``: the result replaces OURS.

    Any failure exits 1 with OURS untouched, which git takes as an ordinary conflict.
    """
    base, ours, theirs, name = argv
    texts = []
    for path in (base, ours, theirs):
        with open(path, encoding="utf-8", newline="") as handle:
            texts.append(handle.read())
    merged, contested = merge(*texts)
    with open(ours, "w", encoding="utf-8", newline="") as handle:
        handle.write(merged)
    print(REPORT_PREFIX + json.dumps({"path": name, "contested": contested}), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
