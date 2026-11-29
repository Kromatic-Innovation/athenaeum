# SPDX-License-Identifier: Apache-2.0
"""Removed-key severity and unknown-key detection tables (athenaeum#3460)."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from athenaeum import config as config_mod
from athenaeum.config import (
    _REFUSING_REMOVED_CONFIG_KEYS,
    _REMOVED_CONFIG_KEYS,
    KNOWN_CONFIG_SECTIONS,
    find_refusing_removed_config_keys,
    find_unknown_config_keys,
    write_default_config,
)

_REPO = Path(__file__).resolve().parent.parent


def test_refusing_keys_are_a_subset_of_removed_keys() -> None:
    assert set(_REFUSING_REMOVED_CONFIG_KEYS) <= set(_REMOVED_CONFIG_KEYS)


def test_the_four_stage_stopping_keys_are_classified_refusing() -> None:
    assert set(_REFUSING_REMOVED_CONFIG_KEYS) == {
        "librarian.corrections.sensitive_fields",
        "storage.excluded_fields",
        "storage.excluded_read_mapping",
        "serve.excluded_fields",
    }


def test_ignored_only_key_is_not_refusing() -> None:
    cfg = {"contradiction": {"resolved_similarity_threshold": 0.9}}
    assert find_refusing_removed_config_keys(cfg) == []


def test_refusing_key_is_found_with_its_stage() -> None:
    cfg = {"serve": {"excluded_fields": "on"}}
    assert find_refusing_removed_config_keys(cfg) == [
        ("serve.excluded_fields", _REFUSING_REMOVED_CONFIG_KEYS["serve.excluded_fields"])
    ]


def test_find_unknown_config_keys() -> None:
    cfg = {"librarian": {}, "recal": {}, "zzz": 1, "serve": {}}
    assert find_unknown_config_keys(cfg) == ["recal", "zzz"]
    assert find_unknown_config_keys({}) == []
    assert find_unknown_config_keys("not a dict") == []  # type: ignore[arg-type]


def test_removed_key_sections_are_known_sections() -> None:
    # A removed key lives under a section that is itself still read.
    assert {k.partition(".")[0] for k in _REMOVED_CONFIG_KEYS} <= KNOWN_CONFIG_SECTIONS


def test_defaults_seed_only_known_sections() -> None:
    assert set(config_mod._DEFAULTS) <= KNOWN_CONFIG_SECTIONS


def test_default_config_file_sections_are_known(tmp_path: Path) -> None:
    path = write_default_config(tmp_path)
    text = path.read_text(encoding="utf-8")
    active = yaml.safe_load(text)
    assert set(active) <= KNOWN_CONFIG_SECTIONS
    # Commented-out example sections (column-0 `# name:`) must be known too, or
    # an operator who uncomments one gets a false unknown-key warning.
    commented = set(re.findall(r"^#([a-z_]+):", text, re.M))
    assert commented <= KNOWN_CONFIG_SECTIONS, commented - KNOWN_CONFIG_SECTIONS


def test_generated_configuration_reference_sections_are_known() -> None:
    # Every `## `section`` heading in the generated reference names a yaml
    # top-level section; a new resolver under a new section must join the set.
    doc = (_REPO / "docs" / "reference" / "configuration.md").read_text(encoding="utf-8")
    sections = set(re.findall(r"^## `([a-z_]+)`", doc, re.M))
    assert sections, "no sections parsed from the configuration reference"
    assert sections <= KNOWN_CONFIG_SECTIONS, sections - KNOWN_CONFIG_SECTIONS


#: ``config.get("<name>")`` with a literal name, where ``config`` is the
#: top-level ``athenaeum.yaml`` mapping by convention across ``src/``.
_TOP_LEVEL_GET = re.compile(r'\bconfig\.get\(\s*"([a-z_]+)"')


def test_every_top_level_section_the_source_reads_is_known() -> None:
    # The reference covers only `resolve_*` functions in config.py, so a section
    # read elsewhere (`max_tokens`, read by `provider.resolve_max_tokens`) slipped
    # past it and was reported as an unknown key (athenaeum#3460 follow-up).
    # Every literal `config.get("<name>")` in src/ must name a known section.
    src = _REPO / "src" / "athenaeum"
    read: dict[str, str] = {}
    for path in sorted(src.rglob("*.py")):
        for name in _TOP_LEVEL_GET.findall(path.read_text(encoding="utf-8")):
            read.setdefault(name, str(path.relative_to(_REPO)))
    assert "max_tokens" in read, "scan found no `config.get(\"max_tokens\")`; regex broken?"
    unknown = {name: where for name, where in read.items() if name not in KNOWN_CONFIG_SECTIONS}
    assert not unknown, unknown


def test_max_tokens_section_is_not_reported_unknown() -> None:
    assert find_unknown_config_keys({"max_tokens": {"tier3": 8000}}) == []
