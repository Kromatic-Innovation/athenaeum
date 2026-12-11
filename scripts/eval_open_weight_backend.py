#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Offline eval: an open-weight model vs. the current model as compile backend (athenaeum#2314).

Runs the PRODUCTION prompts unchanged, through two arms, over two existing
labelled sets:

- ``claim_kind``: :func:`athenaeum.claim_kind.classify_claim_kind` over the
  stratified, author-labelled memory sample that
  ``scripts/eval_jev_claim_kind.py`` draws (same discovery and sampling code,
  imported, same seed).
- ``comparator``: the Gate-2 judgement
  :func:`athenaeum.comparator.content_relation` over the recorded ``v1.gate2``
  pairs that ``scripts/eval_jev_comparator.py`` selects (same selection code,
  imported). The answer key is the recorded verdict mapped to its content
  relation: ``duplicate`` -> ``equivalent``, ``distinct`` -> ``compatible``,
  ``underdetermined`` -> ``conflicting``. A **false merge** is an
  ``equivalent`` answer where the recorded verdict is not ``duplicate``.

Arms:

- ``current``: the Anthropic client, built from ``ANTHROPIC_API_KEY`` with the
  default model routing (``config=None``, as the earlier evals did).
- ``open``: :class:`OllamaMessagesClient`, a local adapter that serves the
  ``messages.create`` surface the production call sites use, backed by an
  Ollama server. It sends the same system prompt and user message, at
  temperature 0, and ignores the ``model`` the call site passes (it always
  uses ``--open-model``).

**No corpus mutation.** Only read-only call paths are used (never
``stamp_claim_kind``, never a ledger append). **No corpus content in the
output**: the report and the per-case log hold labels, predictions, counts,
tokens and latencies only; case and pair identifiers are opaque.

Usage::

    ANTHROPIC_API_KEY=... python scripts/eval_open_weight_backend.py \\
        --sample-dir <memory dir> --wiki-root <wiki dir> \\
        --open-model gemma3:27b --output <report.md> --log <cases.jsonl>
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import statistics
import sys
import time
import urllib.request
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

SCRIPTS = Path(__file__).resolve().parent

VERDICT_TO_RELATION = {
    "duplicate": "equivalent",
    "distinct": "compatible",
    "underdetermined": "conflicting",
}


def _load_script(name: str) -> Any:
    """Import a sibling script as a module (scripts/ is not a package)."""
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load scripts/{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Local-model adapter
# ---------------------------------------------------------------------------


def _system_text(system: Any) -> str:
    """Flatten a Messages ``system`` value (string or text blocks) to text."""
    if system is None:
        return ""
    if isinstance(system, str):
        return system
    parts = []
    for block in system:
        text = block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
        if text:
            parts.append(text)
    return "\n\n".join(parts)


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n\n".join(
        b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
    )


Post = Callable[[str, dict[str, Any], float], dict[str, Any]]


def _http_post(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class _Messages:
    def __init__(self, owner: OllamaMessagesClient) -> None:
        self._owner = owner

    def create(self, **params: Any) -> SimpleNamespace:
        return self._owner._create(**params)


class OllamaMessagesClient:
    """Serve ``messages.create`` from an Ollama server's ``/api/chat``.

    Returns an object shaped like an Anthropic Messages response: ``content``
    is one ``text`` block, ``usage`` carries ``input_tokens`` /
    ``output_tokens`` (Ollama's prompt and eval counts) and zero cache
    counters, and ``stop_reason`` is ``max_tokens`` when the reply was cut.
    ``thinking`` and ``model`` from the call site are ignored.
    """

    def __init__(
        self,
        model: str,
        base_url: str = "http://127.0.0.1:11434",
        *,
        timeout: float = 600.0,
        post: Post | None = None,
    ) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._post = post or _http_post
        self.messages = _Messages(self)

    def _create(self, **params: Any) -> SimpleNamespace:
        chat: list[dict[str, str]] = []
        system = _system_text(params.get("system"))
        if system:
            chat.append({"role": "system", "content": system})
        for message in params.get("messages") or []:
            chat.append({"role": message["role"], "content": _message_text(message["content"])})
        options: dict[str, Any] = {"temperature": 0}
        if params.get("max_tokens"):
            options["num_predict"] = int(params["max_tokens"])
        body = self._post(
            f"{self.base_url}/api/chat",
            {"model": self.model, "messages": chat, "stream": False, "options": options},
            self.timeout,
        )
        text = (body.get("message") or {}).get("content", "")
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=text)],
            usage=SimpleNamespace(
                input_tokens=int(body.get("prompt_eval_count") or 0),
                output_tokens=int(body.get("eval_count") or 0),
                cache_creation_input_tokens=0,
                cache_read_input_tokens=0,
            ),
            stop_reason="max_tokens" if body.get("done_reason") == "length" else "end_turn",
            model=self.model,
        )


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


@dataclass
class CaseRow:
    task: str
    case_id: str
    truth: str
    current: str
    current_s: float
    open: str
    open_s: float


def _timed(fn: Callable[[], str]) -> tuple[str, float]:
    start = time.perf_counter()
    out = fn()
    return out, time.perf_counter() - start


def run_claim_kind(cases: Sequence[Any], current: Any, open_client: Any) -> list[CaseRow]:
    from athenaeum.claim_kind import classify_claim_kind

    rows = []
    for i, case in enumerate(cases):
        cur, cur_s = _timed(lambda: classify_claim_kind(case.text, current, config=None))
        opn, opn_s = _timed(lambda: classify_claim_kind(case.text, open_client, config=None))
        rows.append(CaseRow("claim_kind", f"case-{i + 1:02d}", case.label, cur, cur_s, opn, opn_s))
    return rows


def run_comparator(pairs: Sequence[Any], current: Any, open_client: Any) -> list[CaseRow]:
    from athenaeum.comparator import content_relation

    rows = []
    for i, pair in enumerate(pairs):
        truth = VERDICT_TO_RELATION.get(pair.claude_verdict, f"other:{pair.claude_verdict}")
        cur, cur_s = _timed(
            lambda: content_relation(pair.page_a, pair.page_b, current, None).relation
        )
        opn, opn_s = _timed(
            lambda: content_relation(pair.page_a, pair.page_b, open_client, None).relation
        )
        rows.append(CaseRow("comparator", f"pair-{i + 1:03d}", truth, cur, cur_s, opn, opn_s))
    return rows


# ---------------------------------------------------------------------------
# Metrics and report
# ---------------------------------------------------------------------------


def arm_stats(rows: Sequence[CaseRow], arm: str) -> dict[str, Any]:
    preds = [getattr(r, arm) for r in rows]
    secs = sorted(getattr(r, f"{arm}_s") for r in rows)
    correct = sum(p == r.truth for p, r in zip(preds, rows, strict=True))
    stats: dict[str, Any] = {
        "n": len(rows),
        "correct": correct,
        "accuracy": correct / len(rows) if rows else 0.0,
        "failed": sum(p in ("", "unavailable") for p in preds),
        "median_s": statistics.median(secs) if secs else 0.0,
        "total_s": sum(secs),
    }
    if rows and rows[0].task == "comparator":
        non_dup = [r for r in rows if r.truth != "equivalent"]
        stats["non_duplicate_pairs"] = len(non_dup)
        stats["false_merges"] = sum(getattr(r, arm) == "equivalent" for r in non_dup)
    return stats


def confusion(rows: Sequence[CaseRow], arm: str) -> Counter[tuple[str, str]]:
    return Counter((r.truth, getattr(r, arm) or "(none)") for r in rows)


def verdict(
    ck: dict[str, dict[str, Any]], cmp: dict[str, dict[str, Any]], majority: float
) -> list[tuple[str, bool]]:
    """The three pre-registered pass-bar checks (athenaeum#2314 comment of 2026-12-10)."""
    checks = [
        (
            "claim_kind accuracy >= current - 0.05 and above the majority-class baseline",
            ck["open"]["accuracy"] >= ck["current"]["accuracy"] - 0.05
            and ck["open"]["accuracy"] > majority,
        ),
        (
            "comparator agreement >= current re-run - 0.05",
            cmp["open"]["accuracy"] >= cmp["current"]["accuracy"] - 0.05,
        ),
    ]
    non_dup = cmp["open"].get("non_duplicate_pairs", 0)
    checks.append(
        (
            "false merges <= current re-run and <= 2% of non-duplicate pairs",
            cmp["open"]["false_merges"] <= cmp["current"]["false_merges"]
            and cmp["open"]["false_merges"] <= 0.02 * non_dup,
        )
    )
    return checks


def _confusion_table(rows: Sequence[CaseRow], arm: str, labels: Sequence[str]) -> list[str]:
    conf = confusion(rows, arm)
    cols = list(labels) + sorted({p for (_t, p) in conf} - set(labels))
    out = ["| true \\ pred | " + " | ".join(cols) + " |", "|" + "---|" * (len(cols) + 1)]
    for t in labels:
        out.append(f"| {t} | " + " | ".join(str(conf.get((t, c), 0)) for c in cols) + " |")
    return out


def render(
    *,
    open_model: str,
    ck_rows: Sequence[CaseRow],
    cmp_rows: Sequence[CaseRow],
    ck_available: dict[str, int],
    cmp_selection: dict[str, int],
    host_note: str,
) -> str:
    ck = {a: arm_stats(ck_rows, a) for a in ("current", "open")}
    cmp = {a: arm_stats(cmp_rows, a) for a in ("current", "open")}
    truth_counts = Counter(r.truth for r in ck_rows)
    majority = max(truth_counts.values()) / len(ck_rows) if ck_rows else 0.0
    checks = verdict(ck, cmp, majority)
    go = all(ok for _n, ok in checks)
    lines = [
        f"## Results: `{open_model}`",
        "",
        f"Host: {host_note}",
        "",
        f"**Outcome: {'GO' if go else 'NO-GO'}** against the pass bar fixed before the run.",
        "",
        "| check | result |",
        "|---|---|",
    ]
    lines += [f"| {name} | {'pass' if ok else 'fail'} |" for name, ok in checks]
    lines += [
        "",
        "### claim_kind",
        "",
        f"Sample: {len(ck_rows)} cases. Labelled pool by kind: "
        + ", ".join(f"{k}={v}" for k, v in ck_available.items())
        + f". Majority-class baseline: {majority:.3f}.",
        "",
        "| arm | accuracy | correct | unclassified | median s/call | total s |",
        "|---|---|---|---|---|---|",
    ]
    for arm, label in (("current", "current model"), ("open", open_model)):
        s = ck[arm]
        lines.append(
            f"| {label} | {s['accuracy']:.3f} | {s['correct']}/{s['n']} | {s['failed']} | "
            f"{s['median_s']:.2f} | {s['total_s']:.0f} |"
        )
    kinds = ("fact", "observation", "opinion", "decision", "policy", "definition")
    for arm, label in (("current", "current model"), ("open", open_model)):
        lines += ["", f"Confusion, {label}:", ""] + _confusion_table(ck_rows, arm, kinds)
    lines += [
        "",
        "### Comparator (Gate-2 content relation)",
        "",
        "Pair selection: " + ", ".join(f"{k}={v}" for k, v in cmp_selection.items()) + ".",
        "",
        "| arm | agreement with recorded verdict | correct | unavailable | false merges | "
        "median s/call | total s |",
        "|---|---|---|---|---|---|---|",
    ]
    for arm, label in (("current", "current model (re-run)"), ("open", open_model)):
        s = cmp[arm]
        lines.append(
            f"| {label} | {s['accuracy']:.3f} | {s['correct']}/{s['n']} | {s['failed']} | "
            f"{s.get('false_merges', 0)}/{s.get('non_duplicate_pairs', 0)} | "
            f"{s['median_s']:.2f} | {s['total_s']:.0f} |"
        )
    rels = ("equivalent", "compatible", "conflicting")
    for arm, label in (("current", "current model (re-run)"), ("open", open_model)):
        lines += ["", f"Confusion, {label}:", ""] + _confusion_table(cmp_rows, arm, rels)
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--sample-dir", type=Path, required=True)
    p.add_argument("--wiki-root", type=Path, required=True)
    p.add_argument("--open-model", required=True)
    p.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    p.add_argument("--sample-size", type=int, default=50)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--max-pairs", type=int, default=200)
    p.add_argument("--host-note", default="(not given)")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--log", type=Path, help="per-case JSONL (labels and timings only)")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        print(
            "refusing to run: ANTHROPIC_API_KEY is unset (the current-model arm needs it)",
            file=sys.stderr,
        )
        return 1
    from athenaeum.provider import build_llm_client

    # Provider seam (athenaeum#780): never construct the SDK client directly.
    current = build_llm_client(None, aspect="compile", api_key=key, max_retries=3)
    if current is None:
        print("refusing to run: no current-model client could be built", file=sys.stderr)
        return 1
    open_client = OllamaMessagesClient(args.open_model, args.ollama_url)

    ck_mod = _load_script("eval_jev_claim_kind")
    by_label = ck_mod.discover_cases(args.sample_dir)
    cases, available = ck_mod.sample_stratified(by_label, args.sample_size, args.seed)

    cmp_mod = _load_script("eval_jev_comparator")
    pairs, sel = cmp_mod.select_gate2_pairs(args.wiki_root)
    pairs = pairs[: args.max_pairs]

    if not cases or not pairs:
        print(
            f"refusing to run: {len(cases)} claim_kind cases, {len(pairs)} comparator pairs",
            file=sys.stderr,
        )
        return 2

    ck_rows = run_claim_kind(cases, current, open_client)
    cmp_rows = run_comparator(pairs, current, open_client)

    if args.log:
        args.log.parent.mkdir(parents=True, exist_ok=True)
        with args.log.open("w", encoding="utf-8") as fh:
            for row in [*ck_rows, *cmp_rows]:
                fh.write(json.dumps(asdict(row)) + "\n")

    report = render(
        open_model=args.open_model,
        ck_rows=ck_rows,
        cmp_rows=cmp_rows,
        ck_available=available,
        cmp_selection={k: v for k, v in asdict(sel).items()},
        host_note=args.host_note,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(report, encoding="utf-8")
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
