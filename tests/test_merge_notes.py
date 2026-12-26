# SPDX-FileCopyrightText: 2026 Kiloloop
# SPDX-License-Identifier: Apache-2.0
"""The note merge: what each side added is kept, what either removed is gone, and entries stay under their date."""

from __future__ import annotations

import datetime as dt
import random
from typing import List

import pytest

from agent_memory import workflow
from agent_memory.merge_notes import merge

HEAD = "# Decision Log\n\n<!-- newest first -->\n"


def _entry(name: str, stamp: str) -> str:
    return f"- **{name}** (a, {stamp})\n"


def test_two_first_entries_of_a_day_share_its_heading_newest_first() -> None:
    old, new = _entry("old", "2026-12-24T08:00:00Z"), _entry("new", "2026-12-24T09:00:00Z")
    ours, theirs = (f"{HEAD}\n## 2026-12-24\n\n{entry}" for entry in (old, new))
    expected = f"{HEAD}\n## 2026-12-24\n\n{new}{old}"
    assert merge(HEAD, ours, theirs) == (expected, False)
    assert merge(HEAD, theirs, ours) == (expected, False)


def test_an_entry_never_moves_under_another_date() -> None:
    a, b, c = _entry("a", "2026-12-25T01:00:00Z"), _entry("b", "2026-12-24T01:00:00Z"), _entry("c", "2026-12-25T02:00:00Z")
    ours = f"{HEAD}\n## 2026-12-25\n\n{a}\n## 2026-12-24\n\n{b}"
    theirs = f"{HEAD}\n## 2026-12-25\n\n{c}"
    merged, _ = merge(HEAD, ours, theirs)
    assert merged == f"{HEAD}\n## 2026-12-25\n\n{c}{a}\n## 2026-12-24\n\n{b}"
    assert merge(HEAD, f"{HEAD}\n## 2026-12-24\n\n{b}", theirs)[0] == f"{HEAD}\n## 2026-12-25\n\n{c}\n## 2026-12-24\n\n{b}"


def test_a_line_both_rewrote_keeps_both_versions_and_says_so() -> None:
    assert merge("x\nport 1\ny\n", "x\nport 2\ny\n", "x\nport 3\ny\n") == ("x\nport 2\nport 3\ny\n", True)
    assert merge("x\nport 1\n", "x\nport 2\n", "x\nport 2\n") == ("x\nport 2\n", False)


def test_a_removal_holds_against_an_addition_beside_it() -> None:
    assert merge("a\nstale\nb\n", "a\nb\n", "a\nstale\nnew\nb\n")[0] == "a\nnew\nb\n"


def test_a_repeated_line_added_with_a_new_entry_survives_a_change_to_the_first() -> None:
    task = "- Task {}\n  - Status: {}\n"
    base = task.format("A", "open")
    done, added = task.format("A", "done"), base + task.format("B", "open")
    expected = task.format("A", "done") + task.format("B", "open")
    assert merge(base, done, added)[0] == expected
    assert merge(base, added, done)[0] == expected


def test_two_new_entries_that_end_alike_both_keep_their_last_line() -> None:
    ours, theirs = "- B\n  - Status: open\n", "- C\n  - Status: open\n"
    assert merge("- z\n", "- z\n" + ours, "- z\n" + theirs) == ("- z\n" + ours + theirs, False)
    assert merge("", "# T\n" + ours, "# T\n" + theirs) == ("# T\n" + ours + theirs, False)


def test_changes_that_touch_are_reported_and_changes_apart_are_not() -> None:
    # One side closed Task A by marking it, the other by replacing it: no line conflicts, yet somebody must look.
    base = "- Task A\n  - Status: open\n- z\n"
    assert merge(base, base.replace("open", "done"), base.replace("Task A", "Task B"))[1]
    assert not merge(base, base.replace("open", "done"), base + "- y\n")[1]


@pytest.mark.parametrize("seed", range(200))
def test_entries_with_repeated_lines_merge_whole(seed: int) -> None:
    rng = random.Random(seed)
    base = {f"t{n}": "open" for n in range(rng.randint(1, 5))}
    ours, theirs, expected = dict(base), dict(base), dict(base)
    for name in base:
        side = rng.choice([ours, theirs, None])
        if side is None:
            continue
        if rng.random() < 0.5:
            side[name] = expected[name] = "done"
        else:
            del side[name], expected[name]
    for side, name in ((ours, "tnew1"), (theirs, "tnew2")):
        if rng.random() < 0.7:
            side[name] = expected[name] = "open"

    def text(tasks: dict) -> str:
        return "".join(f"- {name}\n  - Status: {status}\n" for name, status in tasks.items())

    merged, contested = merge(text(base), text(ours), text(theirs))
    # Whole entries, each once; where one side's new entry goes among the other's is not promised.
    assert sorted(merged.split("- t")[1:]) == sorted(text(expected).split("- t")[1:])
    assert not contested or len(base) > len(expected.keys() & base.keys())  # only a removal can touch an addition


def test_a_line_added_above_the_headings_stays_above_a_new_one() -> None:
    base, section = "# T\n", "\n## 2026-12-25\n\n- x\n"
    expected = "# T\nintro\n" + section
    assert merge(base, base + section, base + "intro\n")[0] == merge(base, base + "intro\n", base + section)[0] == expected


def test_an_entry_one_side_removed_and_the_other_updated_comes_back_reported() -> None:
    base = "- A\n  - Status: open\n- B\n"
    assert merge(base, "- B\n", base.replace("open", "blocked")) == ("- A\n  - Status: blocked\n- B\n", True)


def test_an_update_follows_an_entry_the_other_side_moved() -> None:
    base = "- A\n  - Status: open\n- B\n- C\n"
    moved, updated = "- B\n- C\n- A\n  - Status: open\n", base.replace("open", "done")
    expected = moved.replace("open", "done")
    assert merge(base, moved, updated)[0] == merge(base, updated, moved)[0] == expected


def test_a_removed_section_returns_only_for_what_the_other_side_added() -> None:
    base = "# T\n\n## Keep\n\n- k\n\n## Gone\n\n- old\n"
    removed = "# T\n\n## Keep\n\n- k\n"
    assert merge(base, removed, base.replace("- k\n", "- k\n- k2\n"))[0] == "# T\n\n## Keep\n\n- k\n- k2\n"
    merged, _ = merge(base, removed, base + "- new\n")
    assert "## Gone\n" in merged and "- new\n" in merged and "- old\n" not in merged


def test_a_missing_final_newline_does_not_join_two_entries() -> None:
    assert merge("- a\n", "- a\n- b", "- a\n- c") == ("- a\n- b\n- c\n", False)


def test_blank_separators_do_not_bring_back_a_removed_entry() -> None:
    base, ours, theirs = "- A\n\n- B\n", "- A\n", "- B\n\n- C\n"
    assert merge(base, ours, theirs)[0] == "- C\n"
    assert merge(base, theirs, ours)[0] == "- C\n"
    head = "# Open\n\n## Threads\n\n"
    assert merge(head + base, head + ours, head + theirs)[0] == head + "- C\n"


def test_an_entry_one_side_moved_and_the_other_removed_is_gone_and_one_both_moved_stays_once() -> None:
    assert merge("a\nb\nc\n", "b\nc\n", "b\nc\na\n")[0] == "b\nc\n"
    assert merge("a\nb\nc\nd\n", "b\na\nc\nd\n", "b\nc\nd\na\n")[0].split().count("a") == 1


def test_spacing_changes_survive_a_merge() -> None:
    assert merge("p1\np2\nq\n", "p1\n\np2\nq\n", "p1\np2\nq\nr\n") == ("p1\n\np2\nq\nr\n", False)


def test_a_heading_both_rewrote_is_reported() -> None:
    merged, rewritten = merge("## port 1\n\nx\n", "## port 2\n\nx\n", "## port 3\n\nx\n")
    assert "## port 2\n" in merged and "## port 3\n" in merged and rewritten


def test_a_source_with_parentheses_keeps_captures_newest_first() -> None:
    def entry(name: str, hour: int, source: str) -> str:
        moment = dt.datetime(2026, 12, 24, hour, tzinfo=dt.timezone.utc)
        return workflow.format_entry(name, why=None, agent="a", source=source, now=moment) + "\n"

    early, late = entry("early", 8, "PR 123 (review)"), entry("late", 9, "")
    assert merge("", early, late)[0] == late + early


@pytest.mark.parametrize("seed", range(200))
def test_random_edits_lose_no_addition_and_revive_no_removal(seed: int) -> None:
    rng = random.Random(seed)
    names = iter(range(10_000))
    line = lambda: f"- line {next(names)}"  # noqa: E731
    base: List[str] = ["# T", ""]
    for day in range(3):
        base += [f"## 2026-12-0{9 - day}", ""]
        for _ in range(rng.randint(0, 5)):
            base += [line(), ""] if seed % 2 else [line()]
        base.append("")

    def edit(lines: List[str]) -> List[str]:
        out: List[str] = []
        for text in lines:
            if text.startswith("- ") and rng.random() < 0.2:
                if rng.random() < 0.5:
                    out.append(line())
                continue
            out.append(text)
            if rng.random() < 0.2:
                out.append(line())
        if rng.random() < 0.3:
            at = out.index("") + 1
            out[at:at] = [f"## 2026-12-1{rng.randint(0, 3)}", "", line(), ""]
        return out

    ours, theirs = edit(base), edit(base)
    merged, _ = merge(*("\n".join(lines) + "\n" for lines in (base, ours, theirs)))
    notes = [text for text in merged.split("\n") if text.startswith("- ")]
    was, one, two = ({text for text in lines if text.startswith("- ")} for lines in (base, ours, theirs))
    assert sorted(notes) == sorted((one - was) | (two - was) | (was & one & two))

    def dated(lines: List[str]) -> dict:
        heading, found = "", {}
        for text in lines:
            heading = text if text.startswith("## ") else heading
            found[text] = heading
        return found

    where = {**dated(ours), **dated(theirs)}
    assert all(heading == where[text] for text, heading in dated(merged.split("\n")).items() if text.startswith("- "))
