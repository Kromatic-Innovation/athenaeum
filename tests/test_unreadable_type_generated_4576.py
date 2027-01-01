# SPDX-License-Identifier: Apache-2.0
"""Generated blocks against the rule for a block YAML cannot read (athenaeum#4576).

Each block has one broken line, a plain ``type: concept`` and, in one of many spellings, a
second type that may be private. The judge is the same text with the broken line corrected:
when that says ``person``, the broken one must have counted as private. Seed and number are
fixed. Everything here is invented.
"""

from __future__ import annotations

import json
import random

from athenaeum.models import note_blocks
from athenaeum.storage.declared_type import raw_file_types

SEED, CASES = 4576, 4000

BROKEN = [
    "description: Kettle: how it boils",
    "description: `k` b",
    "note: a: b",
    "title: @x",
    "x: %y",
    "hook: - a: b",
    "summary: 'it's'",
]
KEYS = [
    "type", "Type", "TYPE", "entity_type", " type", "type ", "ty\u200bpe", "\uff54ype",
    "type\u00a0", "type\t", "type\u3000", "\u2003type", "typ\u0435", "type\ufe0f", "type\u0301",
]  # fmt: skip
VALUES = [
    "person", "Person", "person ", "[person]", "{person: 1}", "!!str person", "&a person",
    "\uff50erson", "per\u00adson", "|\n    person", ">-\n    person", '"person"', "'person'",
    "person # x", "concept, person", "concept and person",
]  # fmt: skip
FILL = [
    "name: Tea", "tags: [a, b]", "# remark", "", 'name: "T"', "s: |\n  text",
    "s: >\n  text\n\n  more", "n: 'Tea''", "m: x'", 'a:\n  b: "open', 'c: d"', "l:\n- a",
    "l:\n  - [a,", "  ]",
]  # fmt: skip
ENDS = ["---", "---", "---", "--- ", "----", "...\n---", "---\r", "\u2028---"]
SAID = [
    "type: person",
    '"type ": person',
    "metadata: {type: person}",
    "name: Kit\ntype: person",
    "uid: x\nentity_type: person",
]


class Blocks:
    def __init__(self, seed: int) -> None:
        self.pick = random.Random(seed).choice
        self.random = random.Random(seed + 1)

    def quoted(self, key: str) -> str:
        return self.pick(["{}", '"{}"', "'{}'"]).format(key)

    def key_line(self, ind: str) -> str:
        key, value = self.quoted(self.pick(KEYS)), self.pick(VALUES)
        return self.pick(
            [
                f"{ind}{key}: {value}",
                f"{ind}? {key}\n{ind}: {value}",
                f"{ind}{{{key}: person}}",
                f"{ind}a: {{b: 1, {key}: person}}",
                f"{ind}a: &k {key}\n{ind}*k : person",
                f"{ind}!!str {key}: {value}",
                f"{ind}&z {key}: {value}",
                f"{ind}? >-\n{ind}  type\n{ind}: person",
                f"{ind}? |-\n{ind}  type\n{ind}: person",
                f"{ind}? # c\n{ind}  {key}\n{ind}# d\n{ind}: {value}",
                f'{ind}"ty\\\n{ind}  pe": person',
                f'{ind}? "type\n{ind}   "\n{ind}: person',
                f"{ind}a: b",
            ]
        )

    def meta(self) -> str:
        part = self.random.random()
        if part < 0.6:
            lines = [self.key_line("  ") for _ in range(self.pick([1, 1, 2]))]
            return "metadata:\n" + "\n".join(lines)
        if part < 0.8:
            key = self.quoted(self.pick(KEYS))
            return self.pick(
                [
                    f"metadata: {{{key}: person}}",
                    f"metadata: {{? {key} : person}}",
                    f"Metadata: {{a: {{{key}: person}}}}",
                    "metadata: {a: &k type, *k : person}",
                ]
            )
        return self.key_line("")

    def below(self) -> str:
        said = self.pick(SAID)
        return self.pick(
            ["\nText.\n"] * 6
            + [
                f"\nText\n---\n{said}\n---\n",
                f"\n---\n{said}\n---\n",
                f"{said}\n---\nx\n",
                f"# H\n{said}\n---\n",
                f"# H\n---\n{said}\n---\n",
                f"\n\n{said}\n",
                f"<!-- c -->\n---\n{said}\n---\n",
                f"\ufeff---\n{said}\n---\n",
                f"\u200b\n---\n{said}\n---\n",
                f"- a\n{said}\n---\n",
                f"> x\n---\n{said}\n---\n",
                f"x\n{said}\n---\n",
            ]
        )

    def one(self) -> tuple[str, list[str]]:
        """A text, and the same with its broken line corrected in each way people do it."""
        broken = self.pick(BROKEN)
        parts = [broken, self.pick(["type: concept"] * 5 + ["type: auto-memory", "Type: concept"])]
        parts += [self.meta() for _ in range(self.pick([0, 1, 1]))]
        parts += [self.pick(FILL) for _ in range(self.pick([0, 0, 1, 2]))]
        self.random.shuffle(parts)
        before = self.pick([""] * 6 + ["\n", "\ufeff", " ", "<!-- x -->\n"])
        after = f"\n{self.pick(ENDS)}\n{self.below()}"
        line_end = self.pick(["\n"] * 4 + ["\r\n"])

        def text(instead: str | None) -> str:
            lines = [instead if part is broken else part for part in parts]
            inner = "\n".join(line for line in lines if line is not None)
            return f"{before}---\n{inner}{after}".replace("\n", line_end)

        key, _, value = broken.partition(": ")
        doubled = value.replace("'", "''")
        quoted = (json.dumps(value), f"'{doubled}'", f">-\n  {value}")
        fixed = [None, *(f"{key}: {each}" for each in quoted)]
        return text(broken), [text(line) for line in fixed]


def test_no_generated_block_hides_a_private_type() -> None:
    blocks = Blocks(SEED)
    decided = judged = 0
    hidden: list[str] = []
    for _ in range(CASES):
        text, corrected = blocks.one()
        said, sure = raw_file_types("sessions/a.md", text)
        if note_blocks(text)[1] is None or not sure or "person" in said:
            continue  # it can be read, or counts as private
        decided += 1
        for other in corrected:
            if note_blocks(other)[1] is None:
                judged += 1
                if "person" in raw_file_types("sessions/a.md", other)[0]:
                    hidden.append(text)
                    break
    assert hidden == []
    # The test says nothing when hardly a block gets as far as the rule.
    assert decided > CASES // 50
    assert judged > decided


def test_the_judge_sees_a_type_in_each_spelling_that_counts() -> None:
    """Else the test above would pass for a reader that is as blind as the rule."""
    spelled = ['"type "', "'type\t'", '"type\u00a0"', "TYPE", "ty\u200bpe", "entity_type"]
    for key in spelled:
        text = f"---\ntype: concept\nmetadata:\n  {key}: person\n---\n\nText.\n"
        assert raw_file_types("sessions/a.md", text) == ({"concept", "person"}, True), key
