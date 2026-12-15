# SPDX-License-Identifier: Apache-2.0
"""``athenaeum writers`` -- who writes to a shared store (issue athenaeum#3301).

Presentation for :mod:`athenaeum.access.writers`, reached through the
``athenaeum.access`` facade. ``accept``, ``remove`` and ``link`` are acts: they need the
``manage-identities`` right on a local channel, and the command line is one.

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser``.

Exit codes: 0 done; 1 refused or the store cannot be read; 2 bad input.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from athenaeum._cli_shared import _resolve_knowledge_root
from athenaeum.config import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.storage import DEFAULT_ADAPTER_NAME, load_config


def _session(args: argparse.Namespace) -> tuple[Path, dict[str, Any], str, Path, Any]:
    """``(knowledge root, config, store id, store root, cache dir)``; raises ``WritersError``."""
    from athenaeum import access

    knowledge_root = _resolve_knowledge_root(args)
    unusable = access.acts.config_unusable(knowledge_root)
    if unusable is not None:
        raise access.writers.WritersRefused("refused: athenaeum.yaml cannot be trusted")
    config = load_config(knowledge_root)
    store_id = args.store
    root = access.writers.store_root_for(store_id, config, knowledge_root)
    return knowledge_root, config, store_id, root, getattr(args, "cache_dir", None)


def _print_rows(rows: list[dict[str, Any]], store_id: str) -> None:
    if not rows:
        print(f"no writers known in store {store_id}.")
        return
    for row in rows:
        state = f"accepted as {row['accepted_as']}" if row["accepted_as"] else "not accepted"
        print(f"{row['fingerprint']}  {state}")
        label = row["label"] or "-"
        print(
            f"  first seen {row['first_seen'] or '-'}  label {label} (unverified)  "
            f"introduced by {row['introducer'] or '-'}"
        )
        if row["clone_flag"]:
            print("  key in use in two places; new items from it are held")
        elif row["held"]:
            print("  held")


def cmd_writers(args: argparse.Namespace) -> int:
    from athenaeum import access

    action = getattr(args, "writers_action", None)
    if action is None:
        print("usage: athenaeum writers {list,accept,remove,link}", file=sys.stderr)
        return 2
    w = access.writers
    try:
        knowledge_root, config, store_id, root, cache_dir = _session(args)
        ctx = access.context.cli()
        common: dict[str, Any] = {
            "store_id": store_id,
            "store_root": root,
            "context": ctx,
            "config": config,
            "knowledge_root": knowledge_root,
            "cache_dir": cache_dir,
        }
        if action == "list":
            rows = w.writer_rows(
                store_id, config=config, knowledge_root=knowledge_root, cache_dir=cache_dir
            )
            _print_rows(rows, store_id)
            return 0
        if action == "accept":
            intro = w.accept(args.fingerprint, args.person, **common)
            if intro.effective:
                print(f"Accepted {intro.fingerprint} as {intro.person} in store {store_id}.")
            else:
                print(
                    f"Recorded your introduction of {intro.fingerprint} in store {store_id}; "
                    "the acceptance quorum is not met yet, so it is not honoured."
                )
            print(
                f"The signed introduction ({intro.id}) is in the store; "
                "peers honour it by their own policy."
            )
            return 0
        if action == "remove":
            intro = w.remove(args.fingerprint, **common)
            print(f"Removed {intro.fingerprint} from store {store_id} (introduction {intro.id}).")
            if not intro.was_member:
                print(
                    "It was not a member of this store; the removal still counts, and drops "
                    "any acceptance of it that was waiting for its signer."
                )
            print(
                "Records it pushed before this removal stay honoured; later ones are not. "
                "Revoke its push access where the store is hosted, ideally before running "
                "this: removing it here does not stop it pushing, and a key that can still "
                "push can front-run the removal."
            )
            return 0
        if action == "link":
            if args.countersign:
                link = w.countersign_link(args.countersign, **common)
                print(
                    f"Countersigned link {link.id}: {link.a} and {link.b} are both {link.person}."
                )
                return 0
            if not args.fingerprint or not args.person:
                print(
                    "error: pass the other installation's full fingerprint and --as <person>, "
                    "or --countersign <id>",
                    file=sys.stderr,
                )
                return 2
            link_id = w.start_link(args.fingerprint, args.person, **common)
            print(
                f"Wrote link {link_id}; run `athenaeum writers link --countersign {link_id}` "
                "on the other installation to complete it."
            )
            return 0
    except w.WritersRefused as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except w.WritersError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print("usage: athenaeum writers {list,accept,remove,link}", file=sys.stderr)
    return 2


def add_writers_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum writers`` with ``list``, ``accept``, ``remove`` and ``link``."""
    parser = subparsers.add_parser(
        "writers",
        help="List, accept, remove or link the installations that write to a shared store. "
        "Accepting is a deliberate local act on a full fingerprint.",
    )
    parser.set_defaults(func=cmd_writers)
    sub = parser.add_subparsers(dest="writers_action")

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--store",
            default=DEFAULT_ADAPTER_NAME,
            help=f"Store id (default: {DEFAULT_ADAPTER_NAME}); its location comes from the "
            "access policy's stores block.",
        )
        p.add_argument(
            "--path",
            type=Path,
            default=DEFAULT_KNOWLEDGE_ROOT,
            help="Knowledge root (default: ~/knowledge).",
        )
        p.add_argument(
            "--cache-dir", type=Path, default=None, help="Machine-local cache directory."
        )
        p.set_defaults(func=cmd_writers)

    listing = sub.add_parser(
        "list",
        help="List the writers seen in a store: full fingerprint, first-seen date, "
        "self-given label (unverified), introducer and state.",
    )
    common(listing)
    accept = sub.add_parser(
        "accept",
        help="Accept a writer by its FULL fingerprint (SHA256:...); writes a signed "
        "introduction to the store. Needs the manage-identities right on a local channel.",
    )
    accept.add_argument("fingerprint", help="The full SHA256:<43 characters> fingerprint.")
    accept.add_argument(
        "--as", dest="person", required=True, help="The person this installation belongs to."
    )
    common(accept)
    remove = sub.add_parser(
        "remove", help="Remove a writer by its FULL fingerprint (a signed removal introduction)."
    )
    remove.add_argument("fingerprint", help="The full SHA256:<43 characters> fingerprint.")
    common(remove)
    link = sub.add_parser(
        "link",
        help="Tie two installations of one person with a countersigned statement: run it "
        "here with the other's full fingerprint, then with --countersign there.",
    )
    link.add_argument("fingerprint", nargs="?", help="The other installation's full fingerprint.")
    link.add_argument("--as", dest="person", help="The person both installations belong to.")
    link.add_argument(
        "--countersign", metavar="ID", help="Add this installation's signature to link ID."
    )
    common(link)
