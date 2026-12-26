# SPDX-License-Identifier: Apache-2.0
"""Parse and validate the deployment's ``access:`` block (access epic athenaeum#3282).

Layering: L3 (access). Imports the standard library and
:mod:`athenaeum.access.vocab` only. Nothing here decides anything: the block is
compiled into an immutable :class:`Policy` and the decision function that reads
it is a separate piece of work.

The block lives in ``<knowledge_root>/athenaeum.yaml`` and is read through the
config loader (:func:`athenaeum.storage.load_config`); :func:`load_policy` takes
that loaded config dict. It is never read from inside a store, because a pusher
to a shared store can rewrite a file there.

The schema is closed: an unknown key at the top level, or inside ``stores``,
``hosts``, ``grants``, ``directory``, ``approval``, ``detector`` and
``cross_queues``, fails. Provider settings under ``identity`` are the one open
mapping. Every error is a :class:`PolicyError` whose message starts with the
dotted key path (``access.grants[1].on``), also available as ``.path``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from athenaeum.access.vocab import IdentityProof, Right

__all__ = ["POLICY_VERSION", "Grant", "Policy", "PolicyError", "compile_policy", "load_policy"]

#: The only schema version this module accepts.
POLICY_VERSION = 2

_ROOT = "access"
_TOP_KEYS = frozenset(
    {
        "version",
        "operator",
        "identity",
        "directory",
        "principals",
        "contact_details",
        "drops",
        "approval",
        "hosts",
        "stores",
        "roles",
        "grants",
        "break_glass",
        "detector",
        "cross_queues",
        "arrival",
        "authority",
    }
)
_DIRECTORY_KEYS = frozenset({"source", "cache_ttl", "max_offline", "max_group_staleness"})
_STORE_KEYS = frozenset(
    {
        "scope",
        "location",
        "held",
        "per_principal",
        "publishing",
        "hosts",
        "client_type",
        "identity",
        "llm",
        "audit_reads",
        "auto_file_for",
        "propose",
    }
)
_STORE_BOOL_KEYS = ("held", "per_principal", "audit_reads")
_HOST_TYPES = frozenset({"public", "confidential"})
_APPROVAL_MODES = frozenset({"local-channels"})
_NULLABLE_SECTIONS = frozenset({"hosts", "stores", "roles", "grants", "drops"})
_GRANT_KEYS = frozenset({"to", "role", "rights", "on"})
_GRANT_KINDS = frozenset({"person", "group", "service"})
_GRANT_WORDS = frozenset({"everyone", "anyone", "owner", "operator"})


class PolicyError(ValueError):
    """The ``access:`` block is invalid. ``path`` is the dotted key path at fault."""

    def __init__(self, path: str, message: str) -> None:
        super().__init__(f"{path}: {message}")
        self.path = path
        self.message = message


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _thaw(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw(v) for v in value]
    if isinstance(value, Right | IdentityProof):
        return value.value
    return value


def _hash(data: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        _thaw(data), sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Grant:
    """One compiled grant: ``to`` holds ``rights`` (from ``role`` or directly) on ``on``."""

    to: str
    rights: frozenset[Right]
    on: tuple[str, ...]
    role: str | None = None


@dataclass(frozen=True)
class Policy:
    """The compiled, immutable access policy.

    ``data`` is the validated block, deeply frozen; ``version_hash`` is the
    sha256 of its canonical JSON (sorted keys), so two blocks that differ only
    in key order hash the same. List order is significant: reordering grants,
    or the rights inside one, is a different version.
    """

    version: int
    operator: str | None
    approval_mode: str
    hosts: Mapping[str, Mapping[str, Any]]
    stores: Mapping[str, Mapping[str, Any]]
    roles: Mapping[str, frozenset[Right]]
    grants: tuple[Grant, ...]
    data: Mapping[str, Any]
    version_hash: str
    is_single_owner: bool = False

    def drop_principal(self, name: str) -> str | None:
        """Who a file an outside program dropped at *name* under ``raw/`` belongs to.

        ``drops:`` answers it: ``"owner"`` for every drop, or a mapping of intake
        folder to principal with an optional ``default``. The longest folder that
        holds the file wins. ``None`` when the policy does not say (athenaeum#3293).
        """
        drops = self.data.get("drops")
        if drops is None:
            return None
        if isinstance(drops, str):
            return drops
        folders = name.split("/")[:-1]
        for end in range(len(folders), 0, -1):
            found = drops.get("/".join(folders[:end]))
            if found is not None:
                return str(found)
        default = drops.get("default")
        return None if default is None else str(default)

    @property
    def drops_are_the_owners(self) -> bool:
        """Whether ``drops:`` gives every dropped file, named folders too, to the owner."""
        drops = self.data.get("drops")
        if isinstance(drops, Mapping):
            return "default" in drops and all(who == "owner" for who in drops.values())
        return bool(drops == "owner")

    @classmethod
    def single_owner(cls) -> Policy:
        """The policy of an install with no ``access:`` block: one owner, no grants."""
        data = _freeze({"version": POLICY_VERSION, "single_owner": True})
        return cls(
            version=POLICY_VERSION,
            operator=None,
            approval_mode="local-channels",
            hosts=MappingProxyType({}),
            stores=MappingProxyType({}),
            roles=MappingProxyType({}),
            grants=(),
            data=data,
            version_hash=_hash(data),
            is_single_owner=True,
        )


def _mapping(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise PolicyError(path, f"expected a mapping, got {type(value).__name__}")
    for key in value:
        if not isinstance(key, str):
            raise PolicyError(path, f"keys must be strings, got {key!r}")
    return value


def _closed(value: Any, path: str, allowed: frozenset[str]) -> Mapping[str, Any]:
    mapping = _mapping(value, path)
    for key in mapping:
        if key not in allowed:
            raise PolicyError(
                f"{path}.{key}", f"unknown key (allowed: {', '.join(sorted(allowed))})"
            )
    return mapping


def _string(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PolicyError(path, "expected a non-empty string")
    return value


def _boolean(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        raise PolicyError(path, f"expected true or false, got {value!r}")
    return value


def _string_list(value: Any, path: str) -> tuple[str, ...]:
    if isinstance(value, str):
        return (_string(value, path),)
    if not isinstance(value, Sequence) or isinstance(value, bytes):
        raise PolicyError(path, "expected a string or a list of strings")
    return tuple(_string(item, f"{path}[{i}]") for i, item in enumerate(value))


def _duration(value: Any, path: str) -> None:
    if isinstance(value, bool) or not (
        (isinstance(value, int) and value >= 0) or (isinstance(value, str) and value.strip())
    ):
        raise PolicyError(
            path, "expected a duration (a non-negative number of seconds or text like '12h')"
        )


def _right(value: Any, path: str) -> Right:
    try:
        return Right(value)
    except ValueError:
        known = ", ".join(r.value for r in Right)
        raise PolicyError(path, f"unknown right {value!r} (known: {known})") from None


def _rights(value: Any, path: str) -> frozenset[Right]:
    if isinstance(value, str) or not isinstance(value, Sequence) or not value:
        raise PolicyError(path, "expected a non-empty list of rights")
    return frozenset(_right(item, f"{path}[{i}]") for i, item in enumerate(value))


def _identity(value: Any, path: str) -> None:
    block = _mapping(value, path)
    _string(block.get("provider"), f"{path}.provider")
    if "admission" in block:
        _string(block["admission"], f"{path}.admission")


def _directory(value: Any, path: str) -> None:
    block = _closed(value, path, _DIRECTORY_KEYS)
    if "source" in block:
        _string(block["source"], f"{path}.source")
    for key in ("cache_ttl", "max_offline", "max_group_staleness"):
        if key in block:
            _duration(block[key], f"{path}.{key}")


def _contact_details(value: Any, path: str) -> None:
    if value == "readable":
        return
    if isinstance(value, Mapping) and set(value) == {"protect"}:
        _string(value["protect"], f"{path}.protect")
        return
    raise PolicyError(path, "expected 'readable' or a mapping with exactly one key, 'protect'")


def _drop_owner(value: Any, path: str) -> None:
    if value == "service:librarian":
        raise PolicyError(path, "the librarian is the engine, not the owner of a dropped file")
    if value == "owner":
        return
    kind, sep, ident = str(value).partition(":")
    if not (isinstance(value, str) and sep and kind in ("person", "service") and ident.strip()):
        raise PolicyError(path, f"{value!r} is not owner, person:<id> or service:<id>")


def _drops(value: Any, path: str) -> None:
    if isinstance(value, str):
        if value != "owner":
            raise PolicyError(
                path, "expected 'owner' or a mapping of intake folder to principal"
            )
        return
    for folder, who in _mapping(value, path).items():
        parts = folder.split("/")
        if folder != "default" and (
            folder != folder.strip() or parts[0] == "raw" or {"", ".", ".."} & set(parts)
        ):
            raise PolicyError(
                f"{path}.{folder}", "expected 'default' or a folder under raw/, like 'notes'"
            )
        _drop_owner(who, f"{path}.{folder}")


def _approval(value: Any, path: str) -> str:
    block = _closed(value, path, frozenset({"mode"}))
    mode = block.get("mode")
    if mode is None:
        raise PolicyError(f"{path}.mode", "required")
    if not isinstance(mode, str) or mode not in _APPROVAL_MODES:
        raise PolicyError(
            f"{path}.mode",
            f"{mode!r} is not available in this version (only 'local-channels' is accepted)",
        )
    return str(mode)


def _hosts(value: Any, path: str) -> None:
    for host_id, entry in _mapping(value, path).items():
        host_path = f"{path}.{host_id}"
        block = _closed(entry, host_path, frozenset({"client", "type"}))
        if "type" not in block:
            raise PolicyError(f"{host_path}.type", "required (public or confidential)")
        if block["type"] not in _HOST_TYPES:
            raise PolicyError(
                f"{host_path}.type", f"{block['type']!r} is not one of public, confidential"
            )
        if "client" in block:
            _string(block["client"], f"{host_path}.client")


def _stores(value: Any, path: str, host_ids: frozenset[str]) -> None:
    for name, entry in _mapping(value, path).items():
        _string(name, path)
        store_key = f"{path}.{name}"
        block = _closed(entry, store_key, _STORE_KEYS)
        for key in ("scope", "location"):
            if key in block:
                _string(block[key], f"{store_key}.{key}")
        if "publishing" in block and not isinstance(block["publishing"], bool):
            _string(block["publishing"], f"{store_key}.publishing")
        for key in _STORE_BOOL_KEYS:
            if key in block:
                _boolean(block[key], f"{store_key}.{key}")
        if "hosts" in block:
            for i, host in enumerate(_string_list(block["hosts"], f"{store_key}.hosts")):
                if host not in host_ids:
                    raise PolicyError(f"{store_key}.hosts[{i}]", f"unknown host {host!r}")
        if "client_type" in block:
            for i, ctype in enumerate(
                _string_list(block["client_type"], f"{store_key}.client_type")
            ):
                if ctype not in _HOST_TYPES:
                    raise PolicyError(
                        f"{store_key}.client_type[{i}]",
                        f"{ctype!r} is not one of public, confidential",
                    )
        if "llm" in block:
            _string_list(block["llm"], f"{store_key}.llm")
        if "identity" in block:
            ident = _closed(block["identity"], f"{store_key}.identity", frozenset({"min"}))
            try:
                IdentityProof(ident.get("min"))
            except ValueError:
                known = ", ".join(p.value for p in IdentityProof)
                raise PolicyError(
                    f"{store_key}.identity.min",
                    f"unknown proof {ident.get('min')!r} (known: {known})",
                ) from None
        if "auto_file_for" in block:
            _string_list(block["auto_file_for"], f"{store_key}.auto_file_for")


def _roles(value: Any, path: str) -> dict[str, frozenset[Right]]:
    return {
        name: _rights(rights, f"{path}.{name}") for name, rights in _mapping(value, path).items()
    }


def _grantee(value: Any, path: str) -> str:
    text = _string(value, path)
    if text in _GRANT_WORDS:
        return text
    kind, sep, ident = text.partition(":")
    if sep and kind in _GRANT_KINDS and ident.strip():
        return text
    raise PolicyError(
        path,
        f"{text!r} is not a grantee (person:<id>, group:<id>, service:<id>, "
        "everyone, anyone, owner or operator)",
    )


def _grants(
    value: Any, path: str, roles: Mapping[str, frozenset[Right]], store_names: frozenset[str]
) -> tuple[Grant, ...]:
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise PolicyError(path, "expected a list of grants")
    out: list[Grant] = []
    for i, entry in enumerate(value):
        gpath = f"{path}[{i}]"
        block = _closed(entry, gpath, _GRANT_KEYS)
        to = _grantee(block.get("to"), f"{gpath}.to")
        if ("role" in block) == ("rights" in block):
            raise PolicyError(gpath, "exactly one of 'role' or 'rights' is required")
        role: str | None = None
        if "role" in block:
            role = _string(block["role"], f"{gpath}.role")
            if role not in roles:
                raise PolicyError(f"{gpath}.role", f"unknown role {role!r}")
            rights = roles[role]
        else:
            rights = _rights(block["rights"], f"{gpath}.rights")
        if "on" not in block:
            raise PolicyError(f"{gpath}.on", "required")
        on = _string_list(block["on"], f"{gpath}.on")
        for j, store in enumerate(on):
            if store not in store_names:
                declared = ", ".join(sorted(store_names)) or "none"
                raise PolicyError(
                    f"{gpath}.on" + (f"[{j}]" if len(on) > 1 else ""),
                    f"unknown store {store!r} (declared: {declared})",
                )
        out.append(Grant(to=to, rights=rights, on=on, role=role))
    return tuple(out)


def _unyaml_on(grant: Any) -> Any:
    """Map a boolean ``True`` key back to ``on``.

    YAML 1.1 (PyYAML, which the config loader uses) reads an unquoted ``on:``
    as the boolean ``True``, so ``on: company`` in a grant arrives as
    ``{True: "company"}``. A grant that also spells ``on`` is left alone.
    """
    if isinstance(grant, Mapping) and True in grant and "on" not in grant:
        return {("on" if key is True else key): value for key, value in grant.items()}
    return grant


def compile_policy(raw: Mapping[str, Any] | None) -> Policy:
    """Validate the ``access:`` block *raw* and compile it into a :class:`Policy`.

    ``None`` (no block) gives :meth:`Policy.single_owner`. Anything invalid
    raises :class:`PolicyError` naming the key path.
    """
    if raw is None:
        return Policy.single_owner()
    block = _closed(raw, _ROOT, _TOP_KEYS)
    if isinstance(block.get("grants"), list):
        block = {**block, "grants": [_unyaml_on(g) for g in block["grants"]]}
    # A section left empty in YAML (`hosts:` with its entries commented out)
    # loads as None; it means "none declared", exactly like an absent section, so
    # drop it before the block is frozen and hashed.
    block = {k: v for k, v in block.items() if not (v is None and k in _NULLABLE_SECTIONS)}
    if "version" not in block:
        raise PolicyError(f"{_ROOT}.version", f"required (must be {POLICY_VERSION})")
    version = block["version"]
    if not isinstance(version, int) or isinstance(version, bool) or version != POLICY_VERSION:
        raise PolicyError(
            f"{_ROOT}.version", f"{version!r} is not supported (must be {POLICY_VERSION})"
        )
    operator = _string(block["operator"], f"{_ROOT}.operator") if "operator" in block else None
    if "identity" in block:
        _identity(block["identity"], f"{_ROOT}.identity")
    if "directory" in block:
        _directory(block["directory"], f"{_ROOT}.directory")
    if "principals" in block:
        # The path of the principals registry file (``principals.yaml``,
        # athenaeum#3286), resolved by ``config.resolve_principals_path``. The
        # registry labels identities; it is never inlined here and confers no right.
        _string(block["principals"], f"{_ROOT}.principals")
    if "contact_details" in block:
        _contact_details(block["contact_details"], f"{_ROOT}.contact_details")
    if "drops" in block:
        _drops(block["drops"], f"{_ROOT}.drops")
    approval_mode = (
        _approval(block["approval"], f"{_ROOT}.approval")
        if "approval" in block
        else "local-channels"
    )
    hosts_raw = block.get("hosts", {})
    _hosts(hosts_raw, f"{_ROOT}.hosts")
    stores_raw = block.get("stores", {})
    _stores(stores_raw, f"{_ROOT}.stores", frozenset(_mapping(hosts_raw, f"{_ROOT}.hosts")))
    roles = _roles(block.get("roles", {}), f"{_ROOT}.roles")
    grants = _grants(
        block.get("grants", []),
        f"{_ROOT}.grants",
        roles,
        frozenset(_mapping(stores_raw, f"{_ROOT}.stores")),
    )
    if "detector" in block:
        det = _closed(block["detector"], f"{_ROOT}.detector", frozenset({"read"}))
        if "read" in det:
            _boolean(det["read"], f"{_ROOT}.detector.read")
    if "cross_queues" in block:
        cq = _closed(
            block["cross_queues"], f"{_ROOT}.cross_queues", frozenset({"report_unanswerable"})
        )
        if "report_unanswerable" in cq:
            _boolean(cq["report_unanswerable"], f"{_ROOT}.cross_queues.report_unanswerable")
    for free in ("break_glass", "arrival", "authority"):
        if free in block:
            _mapping(block[free], f"{_ROOT}.{free}")

    data = _freeze(block)
    return Policy(
        version=POLICY_VERSION,
        operator=operator,
        approval_mode=approval_mode,
        hosts=data.get("hosts", MappingProxyType({})),
        stores=data.get("stores", MappingProxyType({})),
        roles=MappingProxyType(roles),
        grants=grants,
        data=data,
        version_hash=_hash(data),
    )


def load_policy(config: Mapping[str, Any] | None) -> Policy:
    """Compile the ``access`` block of a config loaded by ``athenaeum.storage.load_config``.

    A missing or null block gives the single-owner policy. The block is read
    from the loaded config only, never from inside a store.
    """
    if config is None:
        return Policy.single_owner()
    return compile_policy(config.get("access"))
