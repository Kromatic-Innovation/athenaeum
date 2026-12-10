# SPDX-License-Identifier: Apache-2.0
"""``athenaeum keys`` -- the installation key (issue athenaeum#3290).

Presentation for :mod:`athenaeum.access.install_key`, reached through the
``athenaeum.access`` facade. Local-only: nothing here touches a store.

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser``.
"""

from __future__ import annotations

import argparse
import sys


def cmd_keys(args: argparse.Namespace) -> int:
    from athenaeum.access import install_key

    action = getattr(args, "keys_action", None)
    try:
        if action == "show":
            print(install_key.installation_id()[1])
            return 0
        if action == "rotate":
            record = install_key.rotate()
            print(f"Rotated installation key: {record['old']} -> {record['new']}")
            print("The rotation record is signed by both keys and kept in the local ledger.")
            return 0
        if action == "revoke":
            if not getattr(args, "self_key", False):
                print("error: pass --self to revoke this installation's own key", file=sys.stderr)
                return 2
            record = install_key.revoke_self()
            print(f"Revoked installation key {record['fingerprint']} locally.")
            print("It will not sign again; run `athenaeum keys rotate` for a new key.")
            return 0
    except install_key.InstallKeyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print("usage: athenaeum keys {show,rotate,revoke}", file=sys.stderr)
    return 2


def add_keys_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum keys`` and its ``show`` / ``rotate`` / ``revoke`` modes."""
    parser = subparsers.add_parser(
        "keys",
        help="Show, rotate or revoke this installation's signing key (issue athenaeum#3290). "
        "The key is made on first use; its fingerprint is the installation id.",
    )
    parser.set_defaults(func=cmd_keys)
    sub = parser.add_subparsers(dest="keys_action")
    show = sub.add_parser("show", help="Print the full installation key fingerprint.")
    show.set_defaults(func=cmd_keys)
    rotate = sub.add_parser(
        "rotate",
        help="Make a new installation key and record the change, signed by the old and "
        "the new key. The old public key is kept so earlier signatures still verify.",
    )
    rotate.set_defaults(func=cmd_keys)
    revoke = sub.add_parser(
        "revoke",
        help="Mark this installation's key revoked locally; it will not sign again.",
    )
    revoke.add_argument(
        "--self",
        dest="self_key",
        action="store_true",
        help="Revoke this installation's own key (required).",
    )
    revoke.set_defaults(func=cmd_keys)
