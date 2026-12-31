# SPDX-License-Identifier: Apache-2.0
"""``athenaeum serve`` — start the MCP memory server.

Factoring rule (L5 presentation): a self-contained CLI subcommand lives in
its own ``_cmd_<name>.py`` and registers via ``add_<name>_subparser`` — this
is where a NEW subcommand goes, not inline in ``cli.py``'s ``main()``. This
module may import library modules (L4/L3) but ``cli.py`` only imports the
``add_*_subparser`` entry point, kept lazy/local to keep top-level import cost
down.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import ipaddress
import os
import sys
from collections.abc import Iterator
from pathlib import Path

from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT
from athenaeum.logconf import configure_logging, through_the_root
from athenaeum.serve_settings import SERVE_TRANSPORTS
from athenaeum.storage import local

#: Default URL path the streamable-HTTP endpoint is mounted at (issue
#: athenaeum#2382). CLI-only, deliberately: ``--transport``/``--host``/
#: ``--port`` each resolve CLI > env > yaml because an operator plausibly
#: pins them per deployment, whereas the mount path is a property of the
#: client registration and has no yaml key or env var in this issue's scope.
DEFAULT_SERVE_PATH_PREFIX = "/mcp"

#: The ``athenaeum.yaml`` setting an operator must supply before athenaeum
#: will bind anything other than a loopback address (issues athenaeum#2382,
#: athenaeum#2384). Issue athenaeum#2384 wired it: ``cmd_serve`` resolves the
#: whole ``serve.auth.*`` block into an
#: :class:`athenaeum.access.serve_auth.ServeAuth` before the bind guard runs, and
#: :func:`_non_loopback_bind_refusal` lifts the refusal when one was built.
#: Configuring an issuer therefore does TWO things at once, which is the
#: point: it permits a routable bind, and it is also the thing that makes
#: every request to that bind carry a verified bearer token. There is no
#: ordering in which one happens without the other.
AUTH_ISSUER_SETTING = "serve.auth.issuer"


def add_serve_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``athenaeum serve`` and its flags on *subparsers*."""
    serve_parser = subparsers.add_parser("serve", help="Start the MCP memory server")
    serve_parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_KNOWLEDGE_ROOT,
        help="Knowledge directory (default: ~/knowledge). The raw/wiki roots default to <path>/raw "
        "and <path>/wiki; the KNOWLEDGE_RAW_PATH / KNOWLEDGE_WIKI_PATH environment variables "
        "override them individually (drop-in parity with the legacy knowledge-mcp server). "
        "KNOWLEDGE_RAW_PATH must be <path>/raw.",
    )
    # Issue athenaeum#2383: the three serve-time remote-profile pins. Help text
    # carries no issue ref on purpose -- `scripts/gen_cli_reference.py` strips
    # the ref out of `docs/reference/cli.md` and would leave a dangling "Issue
    # :" prefix on the operator-facing row.
    serve_parser.add_argument(
        "--profile",
        type=str,
        default=None,
        help="Apply a serve-time profile preset. "
        "'remote' pins this server for exposure to a third-party host: the "
        "three owner-only decision-queue mutators (resolve_question, "
        "resolve_merge, review_audit_item) are not registered at all, while "
        "remember, raise_decision and set_capture_rule (which over HTTP only "
        "files a proposal into the decision queue) stay registered, and "
        "sensitive fields are withheld (see --sensitive-reads). Under an access: "
        "policy the caller also needs the right each tool uses: remember needs write, "
        "while raise_decision and set_capture_rule write into the wiki and need "
        "compile, so a caller without it is refused. Overrides ATHENAEUM_SERVE_PROFILE "
        "and serve.profile in athenaeum.yaml. Unset = no preset = unchanged "
        "behaviour.",
    )
    serve_parser.add_argument(
        "--tools",
        type=str,
        default=None,
        help="Pin this server to an ALLOWLIST of MCP "
        "tools. Comma-separated tool names (e.g. 'recall,read_entity'). A "
        "tool outside the list is never registered, so it is absent from "
        "tools/list rather than refusing when called; a name that is not a "
        "tool of this deployment fails startup. Composes with --profile (a "
        "tool must clear both). Overrides ATHENAEUM_SERVE_TOOLS and "
        "serve.tools in athenaeum.yaml. Unset = no allowlist.",
    )
    serve_parser.add_argument(
        "--sensitive-reads",
        type=str,
        default=None,
        choices=["off", "on"],
        help="Whether this server may resolve sensitive "
        "(off-corpus) fields such as a person's contact data. 'on' is the "
        "historical behaviour -- recall(include_sensitive=True) and "
        "read_entity(include_sensitive=True) return the values. 'off' "
        "withholds them: recall returns a withheld notice instead, "
        "read_entity returns none, and enumerate_entities refuses a "
        "PII-scoped predicate or output field. Defaults to 'off' under "
        "--profile remote, otherwise 'on'. Overrides "
        "ATHENAEUM_SERVE_SENSITIVE_READS and serve.sensitive_reads in "
        "athenaeum.yaml.",
    )
    serve_parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Cache directory holding the compiled index (default: ATHENAEUM_CACHE_DIR env, else "
        "~/.cache/athenaeum). Point it at the directory the compiler writes to, so recall "
        "does not serve a stale or empty index.",
    )
    serve_parser.add_argument(
        "--transport",
        choices=SERVE_TRANSPORTS,
        default=None,
        help="MCP transport (default: stdio). 'stdio' speaks MCP over this "
        "process's own stdin/stdout and binds no socket -- the historical, "
        "unchanged behaviour. 'http' serves FastMCP's streamable HTTP "
        "transport on --host/--port under --path-prefix. HTTP is opt-in "
        "because it binds a listening socket, and while no auth issuer is "
        "configured it refuses any non-loopback --host before binding. "
        "Overrides ATHENAEUM_SERVE_TRANSPORT and serve.transport in "
        "athenaeum.yaml.",
    )
    serve_parser.add_argument(
        "--host",
        type=str,
        default=None,
        help="Bind address for --transport http (default: 127.0.0.1). While "
        "no auth issuer is configured only a loopback address literal is "
        "accepted: any 127.0.0.0/8 address, the IPv6 loopback [::1] (brackets "
        "optional), or an IPv4-mapped IPv6 loopback. Every other address, and "
        "every hostname (names are never resolved), is refused with a "
        "non-zero exit before anything binds. Ignored under stdio. Overrides "
        "ATHENAEUM_SERVE_HOST and serve.host in athenaeum.yaml.",
    )
    serve_parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="TCP port for --transport http (default: 8000, FastMCP's own "
        "default). Ignored under stdio. Overrides ATHENAEUM_SERVE_PORT and "
        "serve.port in athenaeum.yaml.",
    )
    serve_parser.add_argument(
        "--path-prefix",
        type=str,
        default=DEFAULT_SERVE_PATH_PREFIX,
        help="URL path the streamable HTTP endpoint is mounted at (default: "
        "/mcp). Ignored under stdio. CLI-only: unlike --transport, --host and "
        "--port this knob has no environment variable and no athenaeum.yaml "
        "key.",
    )
    # Issue athenaeum#2384: the four OAuth 2.1 resource-server pins. Help text
    # carries no issue ref, same as the athenaeum#2383 block above --
    # `scripts/gen_cli_reference.py` strips the ref and would leave a dangling
    # "Issue :" prefix on the operator-facing row.
    serve_parser.add_argument(
        "--auth-issuer",
        type=str,
        default=None,
        help="Make --transport http an OAuth 2.1 RESOURCE "
        "SERVER delegating to this external authorization server. The value "
        "is the issuer identifier a bearer token's `iss` claim must carry; "
        "its key set is read from <issuer>/.well-known/jwks.json. athenaeum "
        "never issues a token, stores a credential or shows a consent "
        "screen. Setting this (with --auth-resource and "
        "--auth-allowed-identities) is also what lifts the loopback-only "
        "bind restriction. Overrides ATHENAEUM_SERVE_AUTH_ISSUER and "
        "serve.auth.issuer in athenaeum.yaml. Unset = no auth = loopback "
        "only.",
    )
    serve_parser.add_argument(
        "--auth-resource",
        type=str,
        default=None,
        help="This server's canonical public URL -- the ONE "
        "audience this process serves. Every token's `aud` claim must equal "
        "it, it is the `resource` advertised in the RFC 9728 protected "
        "resource metadata, and it is what a client passes as the `resource` "
        "parameter when requesting a token. Never read back from a token "
        "claim or a request parameter: one process, one audience. Required "
        "with --auth-issuer. Overrides ATHENAEUM_SERVE_AUTH_RESOURCE and "
        "serve.auth.resource in athenaeum.yaml.",
    )
    serve_parser.add_argument(
        "--auth-allowed-identities",
        type=str,
        default=None,
        help="Comma-separated allowlist of identities "
        "permitted to use this server: `sub` claim values, or email "
        "addresses the issuer marked verified. A token that verifies but "
        "presents no allowlisted identity is refused with the same 401 an "
        "invalid token gets. Required with --auth-issuer; an empty list is "
        "refused rather than read as 'anyone the issuer vouches for'. "
        "Overrides ATHENAEUM_SERVE_AUTH_ALLOWED_IDENTITIES and "
        "serve.auth.allowed_identities in athenaeum.yaml.",
    )
    serve_parser.add_argument(
        "--auth-scopes",
        type=str,
        default=None,
        help="Rename the two OAuth scopes this server "
        "requires, as `read=<name>,write=<name>`. A read tool call must "
        "carry the read scope and a write tool call the write scope, where "
        "read/write is each tool's own readOnlyHint annotation. Both roles "
        "are required and must differ. Overrides "
        "ATHENAEUM_SERVE_AUTH_SCOPES and serve.auth.scopes in "
        "athenaeum.yaml. Unset = athenaeum:read / athenaeum:write.",
    )
    serve_parser.add_argument(
        "--audit-log",
        type=str,
        default=None,
        help="Path to the per-call remote audit log. "
        "Only written under --transport http with auth configured: one JSON "
        "line per tool call naming the verified caller, the tool, a digest "
        "of its arguments (never the argument text) and which page uids "
        "came back (never page text). Refused calls (bad token, scope, "
        "non-allowlisted identity) are recorded too. Overrides "
        "ATHENAEUM_SERVE_AUDIT_LOG and serve.audit_log in athenaeum.yaml. "
        "Unset = <cache-dir>/remote-audit.jsonl.",
    )
    serve_parser.set_defaults(func=cmd_serve)


def _resolve_serve_roots(target: Path) -> tuple[Path, Path]:
    """Resolve the raw/wiki roots for ``athenaeum serve``.

    Defaults to ``<target>/raw`` and ``<target>/wiki``. When set, the
    ``KNOWLEDGE_RAW_PATH`` / ``KNOWLEDGE_WIKI_PATH`` environment variables
    override the respective root INDEPENDENTLY. This preserves drop-in parity
    with the legacy standalone ``knowledge-mcp`` server this command supersedes
    (issue athenaeum#355): an existing MCP config (or ``start.sh``) that pins those env
    vars to the folders of the ``--path`` store keeps working. ``--path`` is where
    config (``athenaeum.yaml``), the store and extra intake roots resolve.
    ``cmd_serve`` then takes each folder as a location of that store: a wiki is
    ``<target>/wiki`` or the root of another location holding pages, and a raw
    intake is ``<target>/raw`` (athenaeum#3919). A
    ``KNOWLEDGE_RAW_PATH`` that is not ``<target>/raw`` or a folder inside it raises
    :class:`athenaeum._cli_shared.RawRootOutsideStore` (athenaeum#3919).
    """
    raw_env = os.environ.get("KNOWLEDGE_RAW_PATH")
    wiki_env = os.environ.get("KNOWLEDGE_WIKI_PATH")
    if raw_env:
        # athenaeum#3919: a store owns its raw intake; the same rule as ``--raw-root``.
        from athenaeum._cli_shared import checked_raw_root

        checked_raw_root("`serve` KNOWLEDGE_RAW_PATH", Path(raw_env), target)
    raw_root = local.probe(Path(raw_env).expanduser()).resolved if raw_env else target / "raw"
    wiki_root = local.probe(Path(wiki_env).expanduser()).resolved if wiki_env else target / "wiki"
    return raw_root, wiki_root


def _parse_bind_address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse *host* as an IP address literal, or ``None`` if it is not one.

    Accepts the bracketed IPv6 form (``[::1]``) a URL or a copy-pasted
    endpoint carries, since that is what an operator reads off a client
    configuration. A name is NEVER resolved: resolution would make the
    loopback decision depend on ``/etc/hosts``, DNS and search domains, so a
    hostname that resolves to ``127.0.0.1`` today could resolve elsewhere
    tomorrow with no change to athenaeum's configuration. Anything that is
    not an address literal returns ``None`` and is therefore not loopback --
    which is also what makes a name that merely LOOKS loopback
    (``127.0.0.1.example.invalid``) and a non-literal numeric form
    (``0177.0.0.1``, which the dotted-octal reading would make loopback)
    refusals rather than accidental allowances.
    """
    candidate = host.strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


def _is_loopback_bind_address(host: str) -> bool:
    """True only for an address literal that is definitely loopback.

    A positive allowlist, deliberately -- the question asked is "is this one
    of the addresses we permit", never "does this look dangerous". The three
    accepted shapes are IPv4 loopback (``127.0.0.0/8``), IPv6 loopback
    (``::1``, bare or bracketed) and an IPv4-MAPPED IPv6 loopback
    (``::ffff:127.0.0.1``). The last needs its own branch:
    ``IPv6Address.is_loopback`` is ``True`` only for ``::1`` itself, so
    ``::ffff:127.0.0.1`` -- which binds the IPv4 loopback interface -- would
    otherwise be refused as if it were routable. Every other input,
    ``0.0.0.0`` and ``::`` included, is False.
    """
    address = _parse_bind_address(host)
    if address is None:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped.is_loopback
    return address.is_loopback


def _normalized_bind_host(host: str) -> str:
    """The form of *host* the socket layer can actually bind.

    :func:`_parse_bind_address` deliberately accepts the BRACKETED IPv6
    literal, because that is the shape an operator copies out of a URL or a
    client configuration -- but ``[::1]`` is a URL authority, not an address:
    ``getaddrinfo`` rejects it, so passing it through would turn an accepted
    host into an ugly bind failure. Normalising through the parsed literal
    hands ``::1`` to uvicorn instead. A value that does not parse is returned
    trimmed and unchanged; that path is unreachable while the loopback guard
    holds, and guessing at a non-literal is not this function's business.
    """
    address = _parse_bind_address(host)
    return str(address) if address is not None else host.strip()


def http_host_origin_kwargs(*, authenticated: bool) -> dict[str, bool]:
    """FastMCP's Host/Origin guard setting for the HTTP transport (athenaeum#2605).

    Without auth the server can only bind loopback, so the guard is forced on
    (strict): a browser page that rebinds a hostname to 127.0.0.1 arrives with
    a foreign ``Host`` and is refused before it reaches any tool. With auth the
    guard is off, because tunnel / proxy ingress arrives with the public
    hostname and strict mode would answer 421 to all of it; there every request
    must carry a verified bearer token, which a rebinding page cannot supply.
    Passed explicitly so an ambient FastMCP setting cannot change either arm.
    """
    return {"host_origin_protection": not authenticated}


def _non_loopback_bind_refusal(host: str, *, authenticated: bool = False) -> str | None:
    """The refusal message for binding *host*, or ``None`` if it may be bound.

    This is the security property ``--transport http`` exists behind: an
    UNAUTHENTICATED streamable-HTTP endpoint on a routable address publishes
    the whole knowledge store to whoever can reach it. The refusal is
    evaluated BEFORE ``server.run`` is called, so a refused invocation never
    opens a listening socket, and it names the missing setting
    (:data:`AUTH_ISSUER_SETTING`) rather than only reporting that the address
    is not allowed.

    *authenticated* is issue athenaeum#2384's half: ``True`` means
    ``cmd_serve`` successfully built an
    :class:`athenaeum.access.serve_auth.ServeAuth` from the ``serve.auth.*`` block,
    so every request to this endpoint will carry a bearer token verified
    against the configured issuer and pinned to the configured audience —
    which is exactly the premise the refusal exists for the absence of. It
    defaults to ``False`` so a caller that has not established that premise
    gets the refusal, rather than the lift, by omission.

    Note what this is NOT keyed on: the address. A loopback bind stays
    permitted with or without auth (``_is_loopback_bind_address`` is checked
    first), because the pre-athenaeum#2384 local-only server must keep
    working untouched. The lift is strictly additive.
    """
    if _is_loopback_bind_address(host):
        return None
    if authenticated:
        return None
    message = (
        f"[transport] refusing to bind {host!r}: with no auth issuer configured, "
        f"`athenaeum serve --transport http` accepts only a loopback bind address. "
        f"Nothing was bound.\n"
        f"       Set `{AUTH_ISSUER_SETTING}` in athenaeum.yaml to serve a "
        f"non-loopback address, or bind a loopback one: 127.0.0.0/8 "
        f"(e.g. 127.0.0.1), ::1 or [::1], or an IPv4-mapped loopback such as "
        f"::ffff:127.0.0.1."
    )
    if _parse_bind_address(host) is None:
        message += (
            f"\n       {host!r} is not an IP address literal: the bind address is "
            f"matched against a loopback allowlist and no name is ever resolved, "
            f"so even `localhost` is refused -- pass 127.0.0.1 or ::1 instead."
        )
    return message


@contextlib.contextmanager
def _process_cache_dir(cache_dir: Path | None) -> Iterator[None]:
    """Make *cache_dir* the cache directory of this whole process while the block runs.

    Much of what a server writes asks for the process's cache directory rather than
    being handed one: decision and audit logs of stores it opens itself, head records,
    locks and caches. ``--cache-dir`` would otherwise move only part of them. The
    environment variable carries it, so a program the server starts follows too.
    """
    if cache_dir is None:
        yield
        return
    name = "ATHENAEUM_CACHE_DIR"
    before = os.environ.get(name)
    os.environ[name] = str(cache_dir)
    try:
        yield
    finally:
        if before is None:
            del os.environ[name]
        else:
            os.environ[name] = before


def _refuse_storage(target: Path, reason: object) -> int:
    """Say on stderr why *target*'s storage cannot be served; stdout is the protocol."""
    print(f"[storage] cannot serve {target}: {reason}", file=sys.stderr)
    return 1


def cmd_serve(args: argparse.Namespace) -> int:
    given = getattr(args, "cache_dir", None)
    if given is not None:
        # One spelling for every part, whatever the working directory becomes.
        args.cache_dir = Path(os.path.abspath(os.path.expanduser(given)))
    with _process_cache_dir(args.cache_dir if given is not None else None):
        return _serve(args)


def _serve(args: argparse.Namespace) -> int:
    from athenaeum.access import (
        build_serve_auth,
        fetch_discovery_document,
        resolve_audit_log_file,
    )
    from athenaeum.config_core import HARMLESS_SETTING, UnusableConfig, resolve_cache_dir
    from athenaeum.mcp_server import create_server
    from athenaeum.recall_settings import resolve_search_backend
    from athenaeum.remote_policy import RemotePolicyError, build_remote_policy
    from athenaeum.serve_settings import (
        ServeAuthError,
        resolve_serve_audit_log,
        resolve_serve_auth_allowed_clients,
        resolve_serve_auth_allowed_identities,
        resolve_serve_auth_clock_leeway,
        resolve_serve_auth_issuer,
        resolve_serve_auth_jwks_refetch_interval,
        resolve_serve_auth_jwks_uri,
        resolve_serve_auth_max_token_lifetime,
        resolve_serve_auth_resource,
        resolve_serve_auth_scopes,
        resolve_serve_host,
        resolve_serve_port,
        resolve_serve_profile,
        resolve_serve_sensitive_reads,
        resolve_serve_tools,
        resolve_serve_transport,
    )
    from athenaeum.storage import load_config
    from athenaeum.storage_settings import resolve_screening

    # Issue athenaeum#540 (M25): the MCP server process previously configured NO logging
    # at all — every mcp_server log line was dropped. Configure the shared
    # ISO-dated, name-tagged, run-id format here so the server's lines are
    # attributable, same as the CLI's.
    configure_logging(verbose=getattr(args, "verbose", False))

    target = local.probe(args.path.expanduser()).resolved
    from athenaeum._cli_shared import RawRootOutsideStore

    try:
        raw_root, wiki_root = _resolve_serve_roots(target)
    except RawRootOutsideStore as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if not local.probe(target).exists:
        print(f"Knowledge directory not found: {target}")
        print(f"Run 'athenaeum init --path {args.path}' first, then retry.")
        return 1

    cfg = load_config(target)

    # Issue athenaeum#2382: resolve the transport (CLI > env > yaml) and, for
    # the HTTP transport, settle the bind address BEFORE any other work --
    # earliest possible failure, and in particular before `server.run` could
    # open a listening socket.
    transport = resolve_serve_transport(cfg, getattr(args, "transport", None))
    if transport == "http" and isinstance(cfg, UnusableConfig):
        # Who may connect and what they may read is in that file.
        note = (
            " With that key the server starts with no `access:` block."
            if HARMLESS_SETTING in cfg.reason
            else ""
        )
        print(f"error: {cfg.reason}. The server was not started.{note}", file=sys.stderr)
        return 1
    serve_host = resolve_serve_host(cfg, getattr(args, "host", None))
    serve_port = resolve_serve_port(cfg, getattr(args, "port", None))
    path_prefix = getattr(args, "path_prefix", DEFAULT_SERVE_PATH_PREFIX)

    # Issue athenaeum#2384: resolve the OAuth 2.1 resource-server pins (CLI >
    # env > yaml, per pin) BEFORE the bind guard, because whether one was
    # built is what the guard asks. Fails fast on a half-configured or
    # malformed block, for the same reason `resolve_screening` and
    # `build_remote_policy` do below -- except the stake is higher here: a
    # mis-set pin that fell through to "no auth" would not merely serve a
    # wider surface, it would publish an unauthenticated one on whatever
    # address the operator asked for, believing it was protected. Nothing has
    # been bound at this point.
    try:
        serve_auth = build_serve_auth(
            issuer=resolve_serve_auth_issuer(cfg, getattr(args, "auth_issuer", None)),
            resource=resolve_serve_auth_resource(cfg, getattr(args, "auth_resource", None)),
            allowed_identities=resolve_serve_auth_allowed_identities(
                cfg, getattr(args, "auth_allowed_identities", None)
            ),
            scopes=resolve_serve_auth_scopes(cfg, getattr(args, "auth_scopes", None)),
            clock_leeway=resolve_serve_auth_clock_leeway(cfg),
            max_token_lifetime=resolve_serve_auth_max_token_lifetime(cfg),
            jwks_uri=resolve_serve_auth_jwks_uri(cfg),
            jwks_refetch_interval=resolve_serve_auth_jwks_refetch_interval(cfg),
            discovery_fetcher=fetch_discovery_document,
            allowed_clients=resolve_serve_auth_allowed_clients(cfg),
        )
    except ServeAuthError as exc:
        print(f"[auth] invalid configuration: {exc}", file=sys.stderr)
        return 1

    if transport == "http":
        refusal = _non_loopback_bind_refusal(serve_host, authenticated=serve_auth is not None)
        if refusal is not None:
            print(refusal, file=sys.stderr)
            return 1
        serve_host = _normalized_bind_host(serve_host)
        if serve_auth is not None:
            # No token, no subject, no scope value -- the issuer and the
            # audience are the operator's own configuration, and the line is
            # what they check a client registration against.
            print(
                f"[auth] OAuth 2.1 resource server: issuer {serve_auth.issuer}, "
                f"audience {serve_auth.resource}, "
                f"{len(serve_auth.allowed_identities)} allowed identit"
                f"{'y' if len(serve_auth.allowed_identities) == 1 else 'ies'}, "
                f"scopes {' '.join(serve_auth.scopes_supported)}, "
                f"JWKS {serve_auth.jwks_uri} ({serve_auth.jwks_source})",
                file=sys.stderr,
            )
            if serve_auth.allowed_clients is not None:
                # Issue athenaeum#2602. Counts only: client ids are the
                # operator's own configuration, but the line stays the same
                # shape as the one above it.
                print(
                    f"[auth] client allowlist: {len(serve_auth.allowed_clients)} "
                    f"client{'' if len(serve_auth.allowed_clients) == 1 else 's'}, "
                    f"{len(serve_auth.read_only_clients)} read-only",
                    file=sys.stderr,
                )
    elif serve_auth is not None:
        # An auth block under stdio is inert and must SAY so rather than look
        # applied: stdio binds no socket and carries no bearer token, so there
        # is nothing for a resource server to verify. Warning rather than
        # refusing, because one `athenaeum.yaml` legitimately serves both a
        # local stdio client and a remote HTTP deployment.
        print(
            "[auth] ignoring serve.auth.* under the stdio transport: stdio "
            "binds no socket and carries no bearer token, so nothing is "
            "verified. Pass --transport http to use it.",
            file=sys.stderr,
        )
        serve_auth = None

    # Issue athenaeum#2458: the MCP recall surface resolves the backend the
    # same way every other surface does — `resolve_search_backend`.
    backend = resolve_search_backend(cfg)
    # Issue athenaeum#521 (H9): route serve's cache dir through the shared resolver so
    # ATHENAEUM_CACHE_DIR (and --cache-dir) are honoured — previously hardcoded,
    # so recall served a stale/empty index when the compiler wrote elsewhere.
    cache_dir = resolve_cache_dir(getattr(args, "cache_dir", None))
    from athenaeum.config_core import StorageConfigError
    from athenaeum.storage import resolve_indexed_surfaces

    try:
        indexed_roots = resolve_indexed_surfaces(target, cfg)
    except StorageConfigError as exc:
        return _refuse_storage(target, exc)

    # Issue athenaeum#2603: the per-call remote audit log. Resolved whenever
    # *serve_auth* is set (the stdio branch above has already nulled it out
    # for that transport) -- the location is folded against *cache_dir* here
    # because `resolve_serve_audit_log` only ever returns an explicit
    # override or `None`, and the cache directory it defaults against is not
    # known inside `config.py`'s own resolvers.
    audit_log_path = None
    if serve_auth is not None:
        audit_log_path = resolve_audit_log_file(
            resolve_serve_audit_log(cfg, getattr(args, "audit_log", None)),
            cache_dir,
        )
        print(f"[audit] per-call remote audit log: {audit_log_path}", file=sys.stderr)

    # Issue athenaeum#320: resolve intake screening (env > yaml > off). Fails fast with
    # a clear message on a mis-set screening block rather than serving with a
    # silently inert classifier.
    from athenaeum.screening import ScreeningConfigError

    try:
        screening = resolve_screening(cfg)
    except ScreeningConfigError as exc:
        print(f"[screening] invalid configuration: {exc}", file=sys.stderr)
        return 1
    if screening["medical"]["action"] != "off":
        print(
            "[screening] medical intake → "
            f"{screening['medical']['action']} "
            f"(access: {screening['medical']['access']})",
            file=sys.stderr,
        )

    # Issue athenaeum#2383: resolve the serve-time remote-profile pins (CLI >
    # env > yaml, per pin). Fails fast on an invalid value for the same reason
    # `resolve_screening` above does -- the only direction a mis-set safety pin
    # must never fail in is "wider than the operator asked for".
    try:
        remote_policy = build_remote_policy(
            profile=resolve_serve_profile(cfg, getattr(args, "profile", None)),
            tools=resolve_serve_tools(cfg, getattr(args, "tools", None)),
            sensitive_reads=resolve_serve_sensitive_reads(
                cfg,
                getattr(args, "sensitive_reads", None),
            ),
        )
    except RemotePolicyError as exc:
        print(f"[remote-policy] invalid configuration: {exc}", file=sys.stderr)
        return 1
    # Issue athenaeum#3305: a removed access setting still set (the audience pin, the
    # writer-identity flag, the authority-grant map) refuses to start -- ignoring it
    # would silently change who can read what. Before binding.
    from athenaeum.config_core import (
        format_removed_access_refusal,
        removed_access_settings,
    )

    removed_access = removed_access_settings(cfg)
    if removed_access:
        print(f"[access] {format_removed_access_refusal(removed_access)}", file=sys.stderr)
        return 1
    # Issue athenaeum#3304: a deployment that can admit more than one principal
    # refuses to start without an access: policy and an explicit
    # contact_details choice. Before binding, like every refusal above.
    from athenaeum import access
    from athenaeum.storage import (
        DEFAULT_ADAPTER_NAME,
        BackendKeyError,
        location_of,
        open_facade,
    )
    from athenaeum.vault_grant import caller_vault_read_check

    wiki_folder = target / "wiki"
    linked_wiki = (
        local.probe(wiki_folder).is_symlink
        and local.probe(wiki_root).resolved == local.probe(wiki_folder).resolved
    )
    linked_reason = f"{wiki_folder} is a link; serve needs a real folder there"
    # athenaeum#3919: the store this server runs on, opened from its own settings.
    # Bad storage settings, and a KNOWLEDGE_RAW_PATH / KNOWLEDGE_WIKI_PATH folder that
    # is no location of that store, stop the command here, before anything is served.
    #
    # athenaeum#4276: this store stays open while the server runs, and every open
    # store over a root is asked about a vault read, so it carries the server's own
    # per-caller check. One without a check refuses everybody; one that allows
    # everything would let ``remember``, which uses this store, past the grant.
    try:
        store = open_facade(
            cfg,
            target,
            cache_dir=cache_dir,
            vault_read_allowed=caller_vault_read_check(
                enforce=serve_auth is not None,
                config=cfg,
                store=lambda: store,
            ),
        )
        wiki_location = location_of(store, wiki_root, "wiki")
    except StorageConfigError as exc:
        return _refuse_storage(target, exc)
    except TypeError as exc:
        return _refuse_storage(target, linked_reason if linked_wiki else exc)
    # The server reads the schema and names pages from the wiki's parent folder, so a
    # surface elsewhere cannot be served (athenaeum#3919).
    probed_parent = local.probe(wiki_root.parent).resolved
    if wiki_location != DEFAULT_ADAPTER_NAME and probed_parent != local.probe(target).resolved:
        return _refuse_storage(
            target, f"the wiki surface {wiki_root} is not directly under the knowledge root"
        )
    # A store files into its own ``raw/`` only. Both folders are resolved, so a
    # ``raw/`` that is itself a link is served as before.
    if local.probe(raw_root).resolved != local.probe(target / "raw").resolved:
        return _refuse_storage(
            target, f"KNOWLEDGE_RAW_PATH {raw_root} is not {target / 'raw'}"
        )

    startup_refusal = access.startup_refusal(
        cfg,
        store=store,
        transport=transport,
        authenticated=serve_auth is not None,
    )
    if startup_refusal is not None:
        print(startup_refusal, file=sys.stderr)
        return 1
    # The remote profile over HTTP serves callers other than the local owner, so it
    # needs an access: policy to say what they may read. (A remote server that has an
    # auth issuer is also refused above when it has no policy; this covers the rest.)
    if transport == "http" and remote_policy is not None and remote_policy.profile == "remote":
        try:
            no_policy = access.load_policy(cfg).is_single_owner
        except access.PolicyError:
            no_policy = True  # the principals-only block that predates the schema is no policy
        if no_policy:
            print(
                "[access] refusing to serve --profile remote over HTTP with no access: "
                "policy: without one every authenticated caller reads the whole corpus. "
                "Run `athenaeum access migrate` to plan a policy; see "
                "docs/guides/access-migration.md.",
                file=sys.stderr,
            )
            return 1
    shared = access.shared_reasons(
        cfg,
        transport=transport,
        authenticated=serve_auth is not None,
    )
    # athenaeum#3293: say at the start that local drops would be left alone.
    try:
        held_policy = access.load_policy(cfg)
    except access.PolicyError:
        held_policy = None
    if held_policy is not None and not held_policy.is_single_owner:
        if held_policy.data.get("drops") is None:
            print(
                "[access] local drops are held: files that other programs put under raw/ "
                "are not taken in until access: drops: says whose they are "
                "(for yourself, `drops: owner`).",
                file=sys.stderr,
            )
    contact = access.contact_details_choice(cfg)
    if contact.choice != "unset":
        print(f"[access] contact details: {contact.describe()}", file=sys.stderr)
    elif not shared:
        notice = access.contact_policy_notice(cfg, cache_dir=cache_dir)
        if notice is not None:
            print(notice, file=sys.stderr)

    if remote_policy is not None:
        print(
            "[remote-policy] sensitive reads: "
            f"{'on' if remote_policy.sensitive_reads else 'off (withheld)'}"
            + (
                ""
                if remote_policy.allowed_tools is None
                else f"; tool allowlist: {', '.join(sorted(remote_policy.allowed_tools))}"
            )
            + (
                ""
                if not remote_policy.disabled_tools
                else "; tools not served: "
                f"{', '.join(sorted(remote_policy.disabled_tools))}"
            ),
            file=sys.stderr,
        )

    # Warn on config/cache mismatch. The recall tool silently returns zero
    # hits when the configured backend's index is missing, so users with
    # `search_backend: vector` but an fts5-only cache (common when you flip
    # backends in athenaeum.yaml but forget to rebuild) see recall "work"
    # but return nothing. Catch that up front.
    _warn_if_backend_cache_missing(backend, cache_dir)

    # The tool allowlist is validated INSIDE create_server, against the tools
    # it actually registered -- the only drift-free place to check a name
    # (issue athenaeum#2383).
    try:
        server = create_server(
            store=store,
            wiki_location=wiki_location,
            search_backend=backend,
            cache_dir=cache_dir,
            indexed_roots=indexed_roots,
            screening=screening,
            remote_policy=remote_policy,
            serve_auth=serve_auth,
            config=cfg,
            # Issue athenaeum#2385: the resolved transport, threaded in so
            # `create_server` can pick HOST-NEUTRAL provenance defaults for a
            # multi-client process (`remote:inferred` / `raw/remote-session`,
            # and no env-based push attribution). It governs defaults only —
            # the registered tool set and every tool's schema are identical
            # on both transports.
            transport=transport,
            audit_log_path=audit_log_path,
        )
    except RemotePolicyError as exc:
        print(f"[remote-policy] invalid configuration: {exc}", file=sys.stderr)
        return 1
    except BackendKeyError as exc:
        return _refuse_storage(target, linked_reason if linked_wiki else exc)
    if transport == "http" or (remote_policy is not None and not remote_policy.sensitive_reads):
        # Callers of such a server are shown keyed ids, and a listing makes no key.
        from athenaeum.access import context as access_context
        from athenaeum.queue_ids import make_key
        from athenaeum.request_context import acting_as

        with acting_as(access_context.cli()):
            make_key(store, cfg)
    # athenaeum#4295: build the record indexes now, so no caller waits on a cold one.
    from athenaeum.identity_resolution import start_warming_record_indexes
    from athenaeum.storage import content_reader_for, resolve_locator_surfaces

    # A server that returns no sensitive value looks up no record, so it opens none.
    pinned_off = (
        transport == "http" and remote_policy is not None and not remote_policy.sensitive_reads
    )
    start_warming_record_indexes(
        store,
        cfg,
        surfaces=resolve_locator_surfaces(target, cfg),
        reader=content_reader_for(target, cfg),
        cache_dir=cache_dir,
        records=not pinned_off,
    )
    if transport == "http":
        # athenaeum#4410: an update under a server that runs for days cannot reach it.
        # Not on stdio: a client starts one server per session, and the load would
        # cost each of them about 145 MB.
        from athenaeum.preload import start_loading

        start_loading()
    through_the_root("fastmcp")  # it set up its own output when it was imported
    try:
        if transport == "http":
            # A bare IPv6 literal needs bracketing to be a valid URL
            # authority, and this line is what an operator copies into a
            # client's server configuration.
            authority = f"[{serve_host}]" if ":" in serve_host else serve_host
            print(
                f"[transport] streamable HTTP on "
                f"http://{authority}:{serve_port}{path_prefix}",
                file=sys.stderr,
            )
            http_guard = http_host_origin_kwargs(authenticated=serve_auth is not None)
            print(
                "[transport] Host/Origin guard: "
                + (
                    "on (loopback names only; DNS-rebinding protection)"
                    if http_guard["host_origin_protection"]
                    else "off (bearer-token auth configured)"
                ),
                file=sys.stderr,
            )
            server.run(
                transport="http",
                host=serve_host,
                port=serve_port,
                path=path_prefix,
                # Its own set-up would print errors past this process's log format.
                uvicorn_config={"log_config": None},
                **http_guard,
            )
        else:
            # stdio stays byte-identical to the pre-athenaeum#2382 call: no
            # transport argument, no host/port, nothing bound.
            server.run()
    except KeyboardInterrupt:
        pass
    return 0


def _resolved_search_backend(backend: str) -> str:
    """The backend that will actually answer a recall (athenaeum#2780).

    ``vector`` without ``chromadb`` installed degrades to ``fts5`` at query time
    (``VectorBackend.query``) and at ``reindex``; the same ``find_spec`` probe
    ``librarian`` uses to mirror that decision, which does not import chromadb.
    """
    if backend == "vector" and importlib.util.find_spec("chromadb") is None:
        return "fts5"
    return backend


def _warn_if_backend_cache_missing(backend: str, cache_dir: Path) -> None:
    """Print a warning if the backend that will serve has no cache on disk.

    The keyword backend has no cache. FTS5 expects ``wiki-index.db``;
    vector expects ``wiki-vectors/``. When either is missing, recall
    silently returns empty — the warning tells the user to run
    ``athenaeum reindex``. The check runs against the backend that resolves
    after the chromadb fallback, so a plain install configured for ``vector``
    is judged by its FTS5 index, the one ``reindex`` built for it.
    """
    backend = _resolved_search_backend(backend)
    if backend == "keyword":
        return
    if backend == "fts5":
        if not local.probe(cache_dir / "wiki-index.db").is_file:
            print(
                f"[warn] search_backend=fts5 but no index at "
                f"{cache_dir / 'wiki-index.db'}.\n"
                f"       Run `athenaeum reindex --path <knowledge>` "
                f"before relying on recall.",
                file=sys.stderr,
            )
        return
    if backend == "vector":
        if not local.probe(cache_dir / "wiki-vectors").is_dir:
            print(
                f"[warn] search_backend=vector but no index at "
                f"{cache_dir / 'wiki-vectors'}.\n"
                f"       Run `athenaeum reindex --path <knowledge>` "
                f"before relying on recall.",
                file=sys.stderr,
            )
        return
    print(
        f"[warn] unknown search_backend {backend!r}; "
        f"recall will fail until this is fixed in athenaeum.yaml.",
        file=sys.stderr,
    )
