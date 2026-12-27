# SPDX-License-Identifier: Apache-2.0
"""``python -m field_stewards <log file>``: a summary of the difference log."""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path


def summary(lines: list[str]) -> str:
    """The summary of the log's *lines*.

    One record can have several rows, because athenaeum decides a record again when
    its page changed underneath. Its last row counts.
    """
    records: dict[str, dict] = {}
    unnamed: list[dict] = []
    unreadable = 0
    for line in lines:
        if not line.strip():
            continue
        try:  # every row the policy writes has these four, and each can be a key
            row = json.loads(line)
            reference = row["reference"]
            hash((reference, row["field"], row["engine_outcome"], row["relation"]))
        except (ValueError, KeyError, TypeError):
            unreadable += 1
            continue
        if reference is None:
            unnamed.append(row)
        else:
            records[reference] = row

    counted = [*records.values(), *unnamed]
    out = [f"Records where field stewards would have changed the decision: {len(counted)}"]
    by_field: dict[str, Counter] = {}
    for row in counted:
        split = (row["engine_outcome"], row["relation"])
        by_field.setdefault(row["field"], Counter())[split] += 1
    for field, splits in sorted(by_field.items()):
        out += ["", f"{field}: {splits.total()}"]
        for (outcome, relation), count in sorted(splits.items()):
            out.append(f"  athenaeum: {outcome}, field stewards: {relation}: {count}")
    out += ["", f"Rows with no reference, counted one each: {len(unnamed)}"]
    if unreadable:
        out.append(f"Lines that could not be read, not counted: {unreadable}")
    return "\n".join(out)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m field_stewards <log file>", file=sys.stderr)
        return 2
    try:
        text = Path(argv[0]).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"cannot read {argv[0]}: {exc.strerror}", file=sys.stderr)
        return 1
    print(summary(text.splitlines()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
