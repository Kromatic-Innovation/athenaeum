# SPDX-License-Identifier: Apache-2.0
"""``athenaeum axiom {promote,demote,list}`` — axiom governance CLI (issue athenaeum#434).

Axiom assignment (``memory_class: axiom``) must be an explicit,
human-approved act, never something the librarian/LLM write path mints
silently. This CLI is the sanctioned authorization surface (see
:mod:`athenaeum.axiom_governance`'s module docstring for why a direct CLI
acknowledgement was chosen over routing through the athenaeum#401 decisions-queue):

- ``promote``  record a promotion: ``--slug``, ``--reason``, ``--by``,
                 optional ``--scope``. Appends to the append-only ledger
                 (``wiki/_axiom_governance.jsonl``); never mutates the page
                 itself (setting ``memory_class: axiom`` on the frontmatter
                 is a separate, ordinary edit — this command only records
                 the human authorization for it).
- ``demote``   symmetric: record a demotion with ``--slug``, ``--reason``,
                 ``--by``. No dogma without an exit.
- ``list``     the assignment audit — every slug's current status (active
                 promotion or not) plus its full promote/demote history
                 (when/why/by-whom), oldest-first.

Mirrors ``athenaeum decisions provenance`` in shape (a thin CLI dispatcher over
:mod:`athenaeum.axiom_governance`, no logic of its own).

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` — this
is where a NEW subcommand goes, not inline in ``cli.py``'s ``main()``. This
module may import library modules (L4/L3) but ``cli.py`` only imports the
``add_*_subparser`` entry point, kept lazy/local to keep top-level import cost
down.
"""

from __future__ import annotations

import argparse
import json
import sys

from athenaeum._cli_shared import _resolve_wiki_root, add_path_json_args, read_store
from athenaeum.axiom_governance import list_axiom_audit, record_demotion, record_promotion
from athenaeum.storage import facade_for


def _format_audit_entry(entry: dict) -> str:
    status = "ACTIVE" if entry["active"] else "inactive"
    lines = [f"## {entry['slug']} ({status})"]
    for record in entry["history"]:
        scope = f", scope={record['scope']!r}" if record.get("scope") else ""
        lines.append(
            f"  [{record.get('at', '?')}] {record.get('action', '?')} "
            f"by {record.get('by', '?')}: {record.get('reason', '?')}{scope}"
        )
    return "\n".join(lines)


def cmd_axiom(args: argparse.Namespace) -> int:
    """Dispatch ``athenaeum axiom {promote,demote,list}``."""
    sub = getattr(args, "axiom_target", None)
    if sub not in ("promote", "demote", "list"):
        print("usage: athenaeum axiom {promote,demote,list} [...]", file=sys.stderr)
        return 2

    knowledge_root = _resolve_wiki_root(args).parent
    if sub == "list":
        # A read-only command: an invalid storage config did not stop it before, so it
        # reads through a store over the default layout instead (athenaeum#3919).
        opened = read_store(lambda: facade_for(knowledge_root), None)
        store = facade_for(knowledge_root, {}) if opened is None else opened
    else:
        # Open the store of the knowledge root so the ledger append is gated by it.
        store = facade_for(knowledge_root)

    if sub == "promote":
        record = record_promotion(
            store,
            slug=args.slug,
            reason=args.reason,
            by=args.by,
            scope=getattr(args, "scope", None),
        )
        if args.json:
            sys.stdout.write(json.dumps(record) + "\n")
        else:
            print(f"promoted {record['slug']!r} (by {record['by']}: {record['reason']})")
        return 0

    if sub == "demote":
        record = record_demotion(
            store,
            slug=args.slug,
            reason=args.reason,
            by=args.by,
        )
        if args.json:
            sys.stdout.write(json.dumps(record) + "\n")
        else:
            print(f"demoted {record['slug']!r} (by {record['by']}: {record['reason']})")
        return 0

    # sub == "list"
    audit = list_axiom_audit(store)
    if args.json:
        sys.stdout.write(json.dumps(audit) + "\n")
        return 0
    if not audit:
        print("0 axioms on record")
        return 0
    for idx, entry in enumerate(audit):
        if idx > 0:
            print()
        print(_format_audit_entry(entry))
    return 0


def add_axiom_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum axiom`` and its three modes on ``subparsers``."""
    a_parser = subparsers.add_parser(
        "axiom",
        help=(
            "Axiom governance: explicit human-approved promotion/demotion of memory_class: axiom "
            "pages, plus the assignment audit."
        ),
    )
    a_parser.set_defaults(func=cmd_axiom)
    a_sub = a_parser.add_subparsers(dest="axiom_target")

    promote_p = a_sub.add_parser(
        "promote",
        help="Record a human-approved axiom promotion for a wiki page slug.",
    )
    add_path_json_args(promote_p)
    promote_p.add_argument("--slug", required=True, help="The wiki page slug being promoted.")
    promote_p.add_argument(
        "--reason", required=True, help="Why this page is being promoted to axiom."
    )
    promote_p.add_argument("--by", required=True, help="Who is authorizing the promotion.")
    promote_p.add_argument(
        "--scope",
        default=None,
        help='Optional context scope (e.g. "applies to resume work"). Stored + surfaced; '
        "enforcement is a consumer's concern.",
    )

    demote_p = a_sub.add_parser(
        "demote",
        help="Record a human-approved axiom demotion for a wiki page slug.",
    )
    add_path_json_args(demote_p)
    demote_p.add_argument("--slug", required=True, help="The wiki page slug being demoted.")
    demote_p.add_argument("--reason", required=True, help="Why this axiom is being demoted.")
    demote_p.add_argument("--by", required=True, help="Who is authorizing the demotion.")

    list_p = a_sub.add_parser(
        "list",
        help="Assignment audit: every slug's current status + full "
        "promote/demote history (when/why/by-whom).",
    )
    add_path_json_args(list_p)
