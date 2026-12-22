# SPDX-License-Identifier: Apache-2.0
"""``athenaeum access migrate``: the first policy from today's settings (athenaeum#3303)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum.access.migrate import (
    MigrationRefused,
    PageInfo,
    Subject,
    apply_migration,
    check_read_sets,
    plan_migration,
)
from athenaeum.access.policy import compile_policy, load_policy
from athenaeum.cli import main
from athenaeum.storage import load_config

ISS = "https://idp.example.org"


def _page(root: Path, name: str, **meta: Any) -> None:
    front = {"uid": name.removesuffix(".md"), "type": "note", "name": name, **meta}
    wiki = root / "wiki"
    wiki.mkdir(parents=True, exist_ok=True)
    (wiki / name).write_text(
        f"---\n{yaml.safe_dump(front, sort_keys=False)}---\n\nBody of {name}.\n", encoding="utf-8"
    )


def _config(root: Path, **doc: Any) -> dict[str, Any]:
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    return load_config(root)


def _principals(root: Path) -> None:
    (root / "principals.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 2,
                "people": [
                    {
                        "id": "ada",
                        "label": "Ada Example",
                        "email": "ada@example.org",
                        "email_verified": True,
                        "identities": [{"iss": ISS, "sub": "u-ada"}],
                    },
                    {
                        "id": "bram",
                        "label": "Bram Example",
                        "email": "bram@example.org",
                        "identities": [{"iss": ISS, "sub": "u-bram"}],
                    },
                    {
                        "id": "cora",
                        "label": "Cora Example",
                        "identities": [{"iss": ISS, "sub": "u-cora"}],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )


def _audience_root(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    """An audience-using deployment: open, role-tagged, restricted and untagged pages."""
    root = tmp_path / "kb"
    _page(root, "open-1.md", access="open")
    _page(root, "ops-1.md", audience=["ops"])
    _page(root, "ops-2.md", audience=["ops"], access="confidential")
    _page(root, "both-1.md", audience=["ops", "finance"])
    _page(root, "finance-1.md", audience=["finance"])
    _page(root, "secret-1.md", access="confidential")
    _page(root, "untagged-1.md")
    _page(root, "untagged-2.md", note="no access field")
    _page(root, "typo-1.md", access="intern")
    _principals(root)
    config = _config(
        root,
        serve={
            "audience": ["ops"],
            "auth": {
                "issuer": ISS,
                "allowed_identities": [
                    "ada@example.org",
                    "u-bram",
                    "bram@example.org",
                    "ghost@example.org",
                ],
                "allowed_clients": ["client-a", {"id": "client-b", "read_only": True}],
            },
        },
    )
    return root, config


def _layout(root: Path) -> dict[str, str]:
    """Page file name -> the location directory it sits in."""
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*.md")):
        rel = path.relative_to(root)
        if rel.parts[0] == "wiki":
            out[path.name] = "wiki"
        elif rel.parts[0] == "locations":
            out[path.name] = rel.parts[1]
    return out


def _tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and not str(p.relative_to(root)).startswith(".athenaeum")
    }


# -- AC: dry run prints the plan --------------------------------------------------


def test_dry_run_prints_the_plan_and_changes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _ = _audience_root(tmp_path)
    before = _tree(root)
    assert main(["access", "migrate", "--path", str(root)]) == 0
    out = capsys.readouterr().out
    assert "access migrate plan" in out
    assert "unclassified" in out and "aud-ops" in out
    assert "read-set check" in out and "PASS" in out
    assert "ghost@example.org" in out  # the unmapped entry is named
    assert "nothing was changed" in out
    assert _tree(root) == before


def test_dry_run_json_is_the_same_plan(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root, _ = _audience_root(tmp_path)
    assert main(["access", "migrate", "--path", str(root), "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["can_apply"] is True
    assert plan["read_set_check"]["ok"] is True
    assert {m["to"] for m in plan["moves"]} >= {"unclassified", "owner-only", "aud-ops"}
    assert plan["access"]["version"] == 2


def test_nothing_to_migrate_on_a_single_user_install(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], open_test_store: Any
) -> None:
    root = tmp_path / "kb"
    _page(root, "one.md")
    _page(root, "two.md", access="confidential")
    config = _config(root, owner={"asserter": {"iss": ISS, "sub": "u-ada"}})
    plan = plan_migration(config, open_test_store(root))
    assert plan.nothing_to_do and not plan.moves and not plan.block
    before = _tree(root)
    assert main(["access", "migrate", "--path", str(root), "--apply"]) == 0
    assert "nothing to migrate" in capsys.readouterr().out
    assert _tree(root) == before


# -- AC: --apply writes the block and moves pages ----------------------------------


def test_apply_writes_the_block_and_moves_the_pages(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, config = _audience_root(tmp_path)
    cache = tmp_path / "cache"
    assert (
        main(["access", "migrate", "--path", str(root), "--apply", "--cache-dir", str(cache)]) == 0
    )
    assert "applied" in capsys.readouterr().out
    written = load_config(root)
    policy = load_policy(written)  # the written block compiles
    assert not policy.is_single_owner
    assert written["serve"] == config["serve"]  # the old settings are left alone
    assert set(_layout(root).values()) == {
        "shared",
        "unclassified",
        "owner-only",
        "aud-ops",
        "aud-finance",
        "aud-finance+ops",
    }
    assert [n for n, loc in _layout(root).items() if loc == "shared"] == ["open-1.md"]
    assert "wiki" not in _layout(root).values()  # main holds nothing: it is owner-only
    assert (root / "locations" / "aud-ops" / "ops-1.md").is_file()
    assert (root / "locations" / "aud-ops" / "ops-2.md").is_file()
    assert (root / "locations" / "aud-finance+ops" / "both-1.md").is_file()
    # the config it replaced is kept
    kept = list((cache / "storage_moves").glob("access-migrate-*.athenaeum.yaml.before"))
    assert len(kept) == 1 and "access" not in yaml.safe_load(kept[0].read_text(encoding="utf-8"))


def test_apply_keeps_page_bytes(tmp_path: Path, open_test_store: Any) -> None:
    root, config = _audience_root(tmp_path)
    before = {n: p.read_bytes() for n, p in ((p.name, p) for p in (root / "wiki").glob("*.md"))}
    apply_migration(
        plan_migration(config, open_test_store(root)),
        config,
        open_test_store(root),
        cache_dir=tmp_path / "cache",
    )
    after = {p.name: p.read_bytes() for p in root.rglob("*.md")}
    assert after == before


def test_a_second_run_refuses_an_already_migrated_install(
    tmp_path: Path, open_test_store: Any
) -> None:
    root, config = _audience_root(tmp_path)
    apply_migration(
        plan_migration(config, open_test_store(root)),
        config,
        open_test_store(root),
        cache_dir=tmp_path / "cache",
    )
    with pytest.raises(MigrationRefused, match="already migrated"):
        plan_migration(load_config(root), open_test_store(root))


def test_apply_refuses_a_plan_whose_check_failed(tmp_path: Path, open_test_store: Any) -> None:
    root, config = _audience_root(tmp_path)
    plan = plan_migration(config, open_test_store(root))
    bad = dataclasses.replace(
        plan,
        check=dataclasses.replace(
            plan.check, rows=(dataclasses.replace(plan.check.rows[0], widened=("x.md",)),)
        ),
    )
    before = _tree(root)
    with pytest.raises(MigrationRefused, match="read-set check"):
        apply_migration(bad, config, open_test_store(root), cache_dir=tmp_path / "cache")
    assert _tree(root) == before


def test_a_failed_move_puts_everything_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store: Any
) -> None:
    from athenaeum.storage.filestore import FilesystemStore

    root, config = _audience_root(tmp_path)
    before = _tree(root)
    real_move = FilesystemStore.move
    calls = {"n": 0}

    def flaky(self: Any, src: Any, dst: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 3:
            raise OSError("disk went away")
        real_move(self, src, dst)

    monkeypatch.setattr(FilesystemStore, "move", flaky)
    with pytest.raises(OSError, match="disk went away"):
        apply_migration(
            plan_migration(config, open_test_store(root)),
            config,
            open_test_store(root),
            cache_dir=tmp_path / "cache",
        )
    monkeypatch.setattr(FilesystemStore, "move", real_move)
    after = _tree(root)
    assert {k: v for k, v in after.items() if k.startswith("wiki/") or k == "athenaeum.yaml"} == {
        k: v for k, v in before.items() if k.startswith("wiki/") or k == "athenaeum.yaml"
    }
    assert not any(k.startswith("locations/") for k in after)


# -- AC: untagged pages land in unclassified --------------------------------------


def test_untagged_pages_land_in_unclassified(tmp_path: Path, open_test_store: Any) -> None:
    root, config = _audience_root(tmp_path)
    plan = plan_migration(config, open_test_store(root))
    dst = {m.key: m.dst for m in plan.moves}
    assert dst["untagged-1.md"] == dst["untagged-2.md"] == "unclassified"
    # a tag the reader does not understand fails closed into the same place
    assert dst["typo-1.md"] == "unclassified"
    # a deliberate restriction without an audience is owner-only, apart from the untagged
    assert dst["secret-1.md"] == "owner-only"
    assert dst["open-1.md"] == "shared"
    apply_migration(plan, config, open_test_store(root), cache_dir=tmp_path / "cache")
    layout = _layout(root)
    assert layout["untagged-1.md"] == layout["untagged-2.md"] == "unclassified"
    # and nobody but the owner holds a grant on it
    policy = load_policy(load_config(root))
    on_unclassified = [g for g in policy.grants if "unclassified" in g.on]
    assert [g.to for g in on_unclassified] == ["owner"]


def test_a_deployment_without_audience_moves_no_pages(tmp_path: Path, open_test_store: Any) -> None:
    root = tmp_path / "kb"
    _page(root, "a.md")
    _page(root, "b.md", access="confidential")
    _principals(root)
    config = _config(root, serve={"auth": {"issuer": ISS, "allowed_identities": ["u-ada"]}})
    plan = plan_migration(config, open_test_store(root))
    assert not plan.audience_using and not plan.moves and not plan.adapters
    assert "unclassified" not in plan.block["stores"]
    assert plan.check.ok


# -- AC: the read-set checker passes on fixture deployments ------------------------


def _check_deployment(config: dict[str, Any], root: Path, open_test_store: Any) -> Any:
    plan = plan_migration(config, open_test_store(root))
    assert plan.check.ok, [r for r in plan.check.rows if r.widened]
    assert plan.check.rows and plan.check.rows[0].subject == "owner"
    apply_migration(
        plan, config, open_test_store(root), cache_dir=root.parent / "cache"
    )  # re-checks the real layout
    return plan


def test_checker_passes_on_an_audience_deployment(tmp_path: Path, open_test_store: Any) -> None:
    root, config = _audience_root(tmp_path)
    plan = _check_deployment(config, root, open_test_store=open_test_store)
    rows = {r.subject: r for r in plan.check.rows}
    assert set(rows) == {
        "owner",
        "person:ada",
        "person:bram",
        "any-other-principal",
        "member-of-every-group",
    }
    # the owner keeps every page
    assert rows["owner"].before == rows["owner"].after == 9
    # an identity pinned to `ops` reads open + ops pages + the shared ops/finance page
    ada = {
        p.key
        for p in plan.pages
        if p.meta.get("access") == "open" or "ops" in p.meta.get("audience", ())
    }
    assert rows["person:ada"].before == len(ada) == rows["person:ada"].after
    assert not rows["person:ada"].widened and not rows["person:ada"].narrowed


def test_checker_passes_when_the_audience_is_unset(tmp_path: Path, open_test_store: Any) -> None:
    root = tmp_path / "kb"
    _page(root, "open-1.md", access="open")
    _page(root, "ops-1.md", audience=["ops"])
    _page(root, "plain.md")
    _principals(root)
    config = _config(root, serve={"auth": {"issuer": ISS, "allowed_identities": ["u-ada"]}})
    plan = _check_deployment(config, root, open_test_store=open_test_store)
    ada = next(r for r in plan.check.rows if r.subject == "person:ada")
    # pages carry audience tags but the file pins nothing, so the served audience is
    # unknown: the proof is against the pages every audience reads, the open page
    assert ada.before == 1 and ada.after == 1
    assert not ada.widened


def test_checker_passes_for_a_service_identity(tmp_path: Path, open_test_store: Any) -> None:
    root = tmp_path / "kb"
    _page(root, "open-1.md", access="open")
    _page(root, "ops-1.md", audience=["ops"])
    (root / "principals.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 2,
                "people": [{"id": "ada", "identities": [{"iss": ISS, "sub": "u-ada"}]}],
                "services": [
                    {
                        "id": "sync-bot",
                        "owner": "ada",
                        "identities": [{"iss": ISS, "sub": "svc-sync"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    config = _config(
        root,
        serve={"audience": ["ops"], "auth": {"issuer": ISS, "allowed_identities": ["svc-sync"]}},
    )
    plan = _check_deployment(config, root, open_test_store=open_test_store)
    assert "person:ada" not in {g["to"] for g in plan.block["grants"]}


def test_checker_catches_a_widened_read(tmp_path: Path, open_test_store: Any) -> None:
    root, config = _audience_root(tmp_path)
    plan = plan_migration(config, open_test_store(root))
    widened = json.loads(json.dumps(plan.block))
    widened["grants"].append({"to": "person:ada", "role": "reader", "on": ["unclassified"]})
    result = check_read_sets(widened, plan.pages, plan.layout, plan.subjects)
    assert not result.ok
    row = next(r for r in result.rows if r.subject == "person:ada")
    assert set(row.widened) == {"untagged-1.md", "untagged-2.md", "typo-1.md"}


def test_checker_counts_a_narrowed_read_as_safe(tmp_path: Path, open_test_store: Any) -> None:
    root, config = _audience_root(tmp_path)
    plan = plan_migration(config, open_test_store(root))
    narrowed = json.loads(json.dumps(plan.block))
    narrowed["grants"] = [g for g in narrowed["grants"] if g["to"] != "person:ada"]
    result = check_read_sets(narrowed, plan.pages, plan.layout, plan.subjects)
    assert result.ok
    assert next(r for r in result.rows if r.subject == "person:ada").narrowed


def test_checker_rejects_an_invalid_block(tmp_path: Path, open_test_store: Any) -> None:
    root, config = _audience_root(tmp_path)
    plan = plan_migration(config, open_test_store(root))
    with pytest.raises(MigrationRefused, match="invalid"):
        check_read_sets({"version": 2, "bogus": 1}, plan.pages, plan.layout, plan.subjects)


def test_checker_on_a_declared_store(tmp_path: Path, open_test_store: Any) -> None:
    root = tmp_path / "kb"
    _page(root, "wiki-1.md", access="open")
    team = root / "team"
    team.mkdir()
    (team / "t-1.md").write_text(
        "---\nuid: t-1\ntype: note\nname: t\n---\n\nBody.\n", encoding="utf-8"
    )
    (team / "_store").mkdir()
    (team / "_store" / "access.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "store_id": "st_q7m2xk4vwz5d",
                "directory": "static",
                "groups": {"leads": [{"iss": ISS, "sub": "u-ada"}]},
                "roles": {
                    "owners": {
                        "rights": ["read", "propose", "compile", "answer"],
                        "members": [{"iss": ISS, "sub": "u-owner"}],
                    },
                    "editor": {"rights": ["read", "propose"], "members": ["group:leads"]},
                    "reviewer": {
                        "rights": ["read"],
                        "members": [{"iss": ISS, "sub": "u-bram"}],
                    },
                    "outsider": {
                        "rights": ["read"],
                        "members": [{"iss": ISS, "sub": "u-nobody"}],
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    _principals(root)
    config = _config(
        root,
        owner={"asserter": {"iss": ISS, "sub": "u-owner"}},
        storage={
            "adapters": {
                "team": {
                    "backing_store": "markdown",
                    "surface_root": "team",
                    "corpus_policy": {"embedded": True, "recallable": True, "merge_eligible": True},
                }
            }
        },
    )
    plan = plan_migration(config, open_test_store(root))
    assert plan.check.ok
    rows = {r.subject: r for r in plan.check.rows}
    assert rows["person:ada"].before == rows["person:ada"].after == 1  # through the group
    assert rows["person:bram"].after == 1
    grants = {(g["to"], tuple(g["rights"])) for g in plan.block["grants"] if g["on"] == ["team"]}
    assert ("person:bram", ("read",)) in grants
    assert ("person:ada", ("propose", "read")) in grants
    assert not any(g["to"].startswith("group:") for g in plan.block["grants"])
    # the answer right has no equivalent and is dropped, and said so
    assert any("answer" in note for note in plan.notes)
    # a declared identity the registry does not know is reported, not granted
    assert any(u.entry == f"{ISS}/u-nobody" for u in plan.unmapped)
    compile_policy(plan.block)


def _declared_store_root(tmp_path: Path, rights: list[str]) -> tuple[Path, dict[str, Any]]:
    root = tmp_path / "kb"
    _page(root, "wiki-1.md", access="open")
    team = root / "team"
    (team / "_store").mkdir(parents=True)
    (team / "t-1.md").write_text(
        "---\nuid: t-1\ntype: note\nname: t\n---\n\nBody.\n", encoding="utf-8"
    )
    (team / "_store" / "access.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "store_id": "st_q7m2xk4vwz5d",
                "directory": "static",
                "roles": {"editor": {"rights": rights, "members": [{"iss": ISS, "sub": "u-ada"}]}},
            }
        ),
        encoding="utf-8",
    )
    _principals(root)
    config = _config(
        root,
        serve={
            "auth": {
                "issuer": ISS,
                "allowed_clients": [{"id": "client-b", "read_only": True}],
            }
        },
        storage={
            "adapters": {
                "team": {
                    "backing_store": "markdown",
                    "surface_root": "team",
                    "corpus_policy": {"embedded": True, "recallable": True, "merge_eligible": True},
                }
            }
        },
    )
    return root, config


def test_read_only_client_with_a_declared_propose_right_is_flagged(
    tmp_path: Path, open_test_store: Any
) -> None:
    root, config = _declared_store_root(tmp_path, ["read", "propose"])
    plan = plan_migration(config, open_test_store(root))
    grants = {(g["to"], tuple(g["rights"])) for g in plan.block["grants"] if g["on"] == ["team"]}
    assert ("person:ada", ("propose", "read")) in grants
    notes = [n for n in plan.notes if "client-b" in n]
    assert len(notes) == 1
    assert "WARNING" in notes[0] and "person:ada (propose)" in notes[0]
    assert not any("cap is kept" in n or "read right only" in n for n in plan.notes)


def test_read_only_client_with_only_declared_reads_says_no_write_right(
    tmp_path: Path, open_test_store: Any
) -> None:
    root, config = _declared_store_root(tmp_path, ["read"])
    plan = plan_migration(config, open_test_store(root))
    notes = [n for n in plan.notes if "client-b" in n]
    assert len(notes) == 1
    assert (
        "WARNING" not in notes[0] and "no declared grant holds a right other than read" in notes[0]
    )


# -- mappings -----------------------------------------------------------------------


def test_emails_map_through_the_registry_and_need_email_verified(
    tmp_path: Path, open_test_store: Any
) -> None:
    root, config = _audience_root(tmp_path)
    plan = plan_migration(config, open_test_store(root))
    reasons = {u.entry: u.reason for u in plan.unmapped}
    # ada: a verified email maps; bram: the email is listed unverified, but his sub maps
    assert "ada@example.org" not in reasons
    assert "without email_verified" in reasons["bram@example.org"]
    assert "u-bram" not in reasons
    assert "no registry person lists this email" in reasons["ghost@example.org"]
    granted = {g["to"] for g in plan.block["grants"]}
    assert {"person:ada", "person:bram"} <= granted
    assert "person:cora" not in granted  # a known principal nobody allow-listed reads nothing
    cora = [r for r in plan.check.rows if r.subject == "person:cora"]
    assert not cora


def test_an_unverified_email_alone_gets_no_grant(tmp_path: Path, open_test_store: Any) -> None:
    root, _ = _audience_root(tmp_path)
    config = _config(
        root,
        serve={
            "audience": ["ops"],
            "auth": {"issuer": ISS, "allowed_identities": ["bram@example.org"]},
        },
    )
    plan = plan_migration(config, open_test_store(root))
    assert [u.entry for u in plan.unmapped] == ["bram@example.org"]
    assert not any(g["to"].startswith("person:") for g in plan.block["grants"])
    assert plan.check.ok


def test_an_email_two_people_list_is_ambiguous(tmp_path: Path, open_test_store: Any) -> None:
    root, _ = _audience_root(tmp_path)
    doc = yaml.safe_load((root / "principals.yaml").read_text(encoding="utf-8"))
    for person in doc["people"]:
        person["email"] = "shared@example.org"
        person["email_verified"] = True
    (root / "principals.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    config = _config(
        root,
        serve={
            "audience": ["ops"],
            "auth": {"issuer": ISS, "allowed_identities": ["shared@example.org"]},
        },
    )
    plan = plan_migration(config, open_test_store(root))
    assert "more than one" in plan.unmapped[0].reason


def test_a_sub_without_an_issuer_is_reported(tmp_path: Path, open_test_store: Any) -> None:
    root, _ = _audience_root(tmp_path)
    config = _config(root, serve={"audience": ["ops"], "auth": {"allowed_identities": ["u-ada"]}})
    plan = plan_migration(config, open_test_store(root))
    assert "serve.auth.issuer" in plan.unmapped[0].reason


def test_allowed_clients_become_hosts(tmp_path: Path, open_test_store: Any) -> None:
    root, config = _audience_root(tmp_path)
    plan = plan_migration(config, open_test_store(root))
    assert plan.block["hosts"] == {
        "client-a": {"client": "client-a", "type": "public"},
        "client-b": {"client": "client-b", "type": "public"},
    }
    # the read-only marker is dropped, and the plan says so rather than claiming a cap
    notes = [n for n in plan.notes if "client-b" in n]
    assert notes and "not carried" in notes[0]
    assert not any("cap is kept" in n for n in plan.notes)
    assert compile_policy(plan.block).hosts


def test_audience_roles_become_explicit_grants_never_group_grants(
    tmp_path: Path, open_test_store: Any
) -> None:
    root = tmp_path / "kb"
    _page(root, "a.md", audience=["ops", "finance"])
    _page(root, "b.md", audience=["ops"])
    _page(root, "c.md", audience=["legal"])
    _principals(root)
    config = _config(
        root,
        serve={
            "audience": ["ops", "finance"],
            "auth": {"issuer": ISS, "allowed_identities": ["u-ada"]},
        },
    )
    plan = plan_migration(config, open_test_store(root))
    on = {g["to"]: g["on"] for g in plan.block["grants"]}
    assert on["person:ada"] == ["shared", "aud-finance+ops", "aud-ops"]
    assert not any(
        g["to"].startswith("group:") or g["to"] == "everyone" for g in plan.block["grants"]
    )
    # the synthetic subjects prove a stranger and a member of every group read nothing extra
    rows = {r.subject: r for r in plan.check.rows}
    assert rows["any-other-principal"].after == 0 == rows["member-of-every-group"].after
    assert plan.check.ok


def test_a_group_grant_is_caught_by_the_directory_subjects(
    tmp_path: Path, open_test_store: Any
) -> None:
    root, config = _audience_root(tmp_path)
    plan = plan_migration(config, open_test_store(root))
    risky = json.loads(json.dumps(plan.block))
    risky["grants"].append({"to": "group:ops", "role": "reader", "on": ["aud-ops"]})
    result = check_read_sets(risky, plan.pages, plan.layout, plan.subjects)
    assert not result.ok
    row = next(r for r in result.rows if r.subject == "member-of-every-group")
    assert set(row.widened) == {"ops-1.md", "ops-2.md"}
    risky = json.loads(json.dumps(plan.block))
    risky["grants"].append({"to": "everyone", "role": "reader", "on": ["shared"]})
    result = check_read_sets(risky, plan.pages, plan.layout, plan.subjects)
    assert next(r for r in result.rows if r.subject == "any-other-principal").widened == (
        "open-1.md",
    )


def test_everyone_is_proved_harmless_where_a_declaration_opens_a_store(
    tmp_path: Path, open_test_store: Any
) -> None:
    root = tmp_path / "kb"
    _page(root, "wiki-1.md", access="open")
    team = root / "team"
    (team / "_store").mkdir(parents=True)
    (team / "t-1.md").write_text(
        "---\nuid: t-1\ntype: note\nname: t\n---\n\nB.\n", encoding="utf-8"
    )
    (team / "_store" / "access.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "store_id": "st_q7m2xk4vwz5d",
                "directory": "static",
                "groups": {"leads": [{"iss": ISS, "sub": "u-ada"}, {"iss": ISS, "sub": "u-gone"}]},
                "roles": {
                    "all": {"rights": ["read"], "members": ["*"]},
                    "owners": {"rights": ["read"], "members": [{"iss": ISS, "sub": "u-owner"}]},
                },
            }
        ),
        encoding="utf-8",
    )
    _principals(root)
    config = _config(
        root,
        owner={"asserter": {"iss": ISS, "sub": "u-owner"}},
        storage={
            "adapters": {
                "team": {
                    "backing_store": "markdown",
                    "surface_root": "team",
                    "corpus_policy": {"embedded": True, "recallable": True, "merge_eligible": True},
                }
            }
        },
    )
    plan = plan_migration(config, open_test_store(root))
    assert plan.check.ok
    rows = {r.subject: r for r in plan.check.rows}
    assert rows["any-other-principal"].before == rows["any-other-principal"].after == 1
    assert {"to": "everyone", "rights": ["read"], "on": ["team"]} in plan.block["grants"]
    assert any(u.entry == f"{ISS}/u-gone" for u in plan.unmapped)  # a group member nobody maps


def test_unclassified_and_owner_only_stay_owner_only_when_the_audience_is_unset(
    tmp_path: Path, open_test_store: Any,
) -> None:
    root = tmp_path / "kb"
    _page(root, "open-1.md", access="open")
    _page(root, "ops-1.md", audience=["ops"])
    _page(root, "secret-1.md", access="confidential")
    _page(root, "plain.md")
    _principals(root)
    config = _config(root, serve={"auth": {"issuer": ISS, "allowed_identities": ["u-ada"]}})
    plan = plan_migration(config, open_test_store(root))
    assert plan.check.ok
    for store in ("unclassified", "owner-only"):
        assert [g["to"] for g in plan.block["grants"] if store in g["on"]] == ["owner"]
    ada = next(r for r in plan.check.rows if r.subject == "person:ada")
    assert ada.before == 1 and ada.after == 1  # the open page: the served audience is unknown
    assert any("narrows" in n for n in plan.notes)
    assert not ada.widened


def test_a_failing_reverse_move_still_restores_the_config_and_names_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store: Any
) -> None:
    from athenaeum.storage.filestore import FilesystemStore

    root, config = _audience_root(tmp_path)
    before_config = (root / "athenaeum.yaml").read_bytes()
    real_move = FilesystemStore.move
    state = {"n": 0}

    def flaky(self: Any, src: Any, dst: Any) -> None:
        state["n"] += 1
        if state["n"] == 4:
            raise OSError("forward failure")
        if state["n"] == 5:  # the first reverse move
            raise OSError("reverse failure")
        real_move(self, src, dst)

    monkeypatch.setattr(FilesystemStore, "move", flaky)
    with pytest.raises(MigrationRefused, match="not restored") as caught:
        apply_migration(
            plan_migration(config, open_test_store(root)),
            config,
            open_test_store(root),
            cache_dir=tmp_path / "cache",
        )
    monkeypatch.setattr(FilesystemStore, "move", real_move)
    assert (root / "athenaeum.yaml").read_bytes() == before_config
    assert "reverse failure" in str(caught.value) and ".md" in str(caught.value)
    # every other page that moved was moved back
    assert sum(1 for p in (root / "locations").rglob("*.md")) == 1


def test_the_written_block_round_trips_through_compile_policy(
    tmp_path: Path, open_test_store: Any
) -> None:
    root, config = _audience_root(tmp_path)
    plan = plan_migration(config, open_test_store(root))
    text = yaml.safe_dump({"access": dict(plan.block)}, sort_keys=False)
    policy = compile_policy(yaml.safe_load(text)["access"])
    assert policy.version == 2
    assert set(policy.stores) >= {"main", "unclassified", "owner-only", "aud-ops"}
    assert all(store in policy.stores for g in policy.grants for store in g.on)


def test_an_existing_storage_section_is_merged(tmp_path: Path, open_test_store: Any) -> None:
    root, _ = _audience_root(tmp_path)
    config = _config(
        root,
        serve={"audience": ["ops"], "auth": {"issuer": ISS, "allowed_identities": ["u-ada"]}},
        storage={"history": "none"},
    )
    apply_migration(
        plan_migration(config, open_test_store(root)),
        config,
        open_test_store(root),
        cache_dir=tmp_path / "cache",
    )
    written = load_config(root)
    assert written["storage"]["history"] == "none"
    assert "unclassified" in written["storage"]["adapters"]
    load_policy(written)


def test_an_access_section_holding_only_the_registry_path_is_kept(
    tmp_path: Path, open_test_store: Any
) -> None:
    root, _ = _audience_root(tmp_path)
    config = _config(root, serve={"audience": ["ops"]}, access={"principals": "principals.yaml"})
    apply_migration(
        plan_migration(config, open_test_store(root)),
        config,
        open_test_store(root),
        cache_dir=tmp_path / "cache",
    )
    assert load_config(root)["access"]["principals"] == "principals.yaml"
    assert load_policy(load_config(root)).version == 2


def test_a_location_name_clash_is_refused(tmp_path: Path, open_test_store: Any) -> None:
    root, _ = _audience_root(tmp_path)
    config = _config(
        root,
        serve={"audience": ["ops"]},
        storage={"adapters": {"unclassified": {"backing_store": "markdown", "surface_root": "u"}}},
    )
    with pytest.raises(MigrationRefused, match="unclassified"):
        plan_migration(config, open_test_store(root))


def test_every_known_principal_is_checked_including_owner(
    tmp_path: Path, open_test_store: Any
) -> None:
    root, config = _audience_root(tmp_path)
    plan = plan_migration(config, open_test_store(root))
    labels = [s.label for s in plan.subjects]
    assert labels[0] == "owner" and set(labels[1:]) == {
        "person:ada",
        "person:bram",
        "any-other-principal",
        "member-of-every-group",
    }
    subject = Subject("person:zed", False, (), lambda page: False)
    page = PageInfo("x.md", "wiki-markdown-embedded", "x.md", {})
    result = check_read_sets(plan.block, [page], {"x.md": "main"}, [subject])
    assert result.ok and result.rows[0].after == 0


# -- apply under the lock, the real post-apply check, and an owner-only main -------


def test_apply_plans_under_the_lock_so_a_late_page_is_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import _cmd_access

    root, _ = _audience_root(tmp_path)
    real = _cmd_access._acquire_or_exit

    def acquire_then_a_page_lands(*args: Any, **kwargs: Any) -> Any:
        lock = real(*args, **kwargs)
        _page(root, "late-1.md", audience=["finance"])  # written after any earlier plan
        return lock

    monkeypatch.setattr(_cmd_access, "_acquire_or_exit", acquire_then_a_page_lands)
    assert (
        main(
            [
                "access",
                "migrate",
                "--path",
                str(root),
                "--apply",
                "--cache-dir",
                str(tmp_path / "cache"),
            ]
        )
        == 0
    )
    assert _layout(root)["late-1.md"] == "aud-finance"
    assert not (root / "wiki" / "late-1.md").exists()


def test_apply_rolls_back_when_the_produced_layout_widens_a_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store: Any
) -> None:
    from athenaeum.storage.filestore import FilesystemStore, StoreKey

    root, config = _audience_root(tmp_path)
    before = _tree(root)
    real_move = FilesystemStore.move

    def misplace(self: Any, src: Any, dst: Any) -> None:
        if src.key == "secret-1.md" and src.surface != "owner-only":
            dst = StoreKey("aud-ops", dst.key)  # an owner-only page lands where `ops` reads
        elif src.key == "secret-1.md":
            src = StoreKey("aud-ops", src.key)  # the rollback finds it where it really is
        real_move(self, src, dst)

    monkeypatch.setattr(FilesystemStore, "move", misplace)
    with pytest.raises(
        MigrationRefused, match="read-set check failed on what the migration produced"
    ):
        apply_migration(
            plan_migration(config, open_test_store(root)),
            config,
            open_test_store(root),
            cache_dir=tmp_path / "cache",
        )
    monkeypatch.setattr(FilesystemStore, "move", real_move)
    assert _tree(root) == before


def test_apply_rolls_back_when_the_written_config_widens_a_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store: Any
) -> None:
    from athenaeum.access import migrate as migrate_mod

    root, config = _audience_root(tmp_path)
    before = _tree(root)
    real_write = migrate_mod.local.write_config

    def widened(root_arg: Any, text: str) -> None:
        doc = yaml.safe_load(text)
        if "access" in doc and doc["access"].get("grants"):
            doc["access"]["grants"].append(
                {"to": "person:ada", "role": "reader", "on": ["unclassified"]}
            )
            text = yaml.safe_dump(doc, sort_keys=False)
        real_write(root_arg, text)

    monkeypatch.setattr(migrate_mod.local, "write_config", widened)
    with pytest.raises(MigrationRefused, match="rolled back"):
        apply_migration(
            plan_migration(config, open_test_store(root)),
            config,
            open_test_store(root),
            cache_dir=tmp_path / "cache",
        )
    monkeypatch.setattr(migrate_mod.local, "write_config", real_write)
    assert _tree(root) == before


def test_a_new_untagged_page_in_main_is_readable_by_no_identity(
    tmp_path: Path, open_test_store: Any
) -> None:
    from athenaeum.access.decision import AccessContext, decide
    from athenaeum.access.vocab import Channel, IdentityProof, PrincipalKind, Right

    root, config = _audience_root(tmp_path)
    apply_migration(
        plan_migration(config, open_test_store(root)),
        config,
        open_test_store(root),
        cache_dir=tmp_path / "cache",
    )
    _page(root, "new-1.md")  # compiled into the default wiki after the migration
    policy = load_policy(load_config(root))
    assert [g.to for g in policy.grants if "main" in g.on] == ["owner"]

    def reads(label: str | None, location: str, *, owner: bool = False) -> bool:
        ctx = AccessContext(
            policy=policy,
            principal_id=label,
            kind=PrincipalKind.PERSON,
            known=True,
            active=True,
            is_owner=owner,
            channel=Channel.HTTP,
            proof=IdentityProof.TOKEN_VERIFIED,
            host="client-a",
            client_type="public",
        )
        return decide(ctx, Right.READ, f"loc:{location}").allowed

    for who in ("person:ada", "person:bram"):
        assert not reads(who, "wiki-markdown-embedded")  # where the new page sits
        assert reads(who, "shared")  # the open pages they read today
    assert reads(None, "wiki-markdown-embedded", owner=True)


def test_a_non_audience_install_keeps_identities_on_main(
    tmp_path: Path, open_test_store: Any
) -> None:
    root = tmp_path / "kb"
    _page(root, "a.md")
    _principals(root)
    config = _config(root, serve={"auth": {"issuer": ISS, "allowed_identities": ["u-ada"]}})
    plan = plan_migration(config, open_test_store(root))
    # audience unset and no tagged page: the whole corpus is served today, so main is not a widening
    ada = next(g for g in plan.block["grants"] if g["to"] == "person:ada")
    assert "main" in ada["on"]
    assert plan.check.ok


# -- an audience pinned somewhere other than the file ------------------------------


def _ada_grants(plan: Any) -> list[str]:
    return [store for g in plan.block["grants"] if g["to"] == "person:ada" for store in g["on"]]


def test_tagged_pages_without_a_file_pin_grant_no_audience_location(
    tmp_path: Path, open_test_store: Any
) -> None:
    # A server pinned to `ops` by a flag would serve ops-1 but not finance-1. The file does
    # not say which pin is in use, so no identity may gain either audience location.
    root = tmp_path / "kb"
    _page(root, "open-1.md", access="open")
    _page(root, "ops-1.md", audience=["ops"])
    _page(root, "finance-1.md", audience=["finance"])
    _principals(root)
    config = _config(root, serve={"auth": {"issuer": ISS, "allowed_identities": ["u-ada"]}})
    plan = _check_deployment(config, root, open_test_store=open_test_store)
    assert plan.audience_using
    assert _ada_grants(plan) == ["shared"]
    assert not any(s.startswith("aud-") for s in _ada_grants(plan))
    assert any("unknown" in n and "audience: tags" in n for n in plan.notes)
    ada = next(r for r in plan.check.rows if r.subject == "person:ada")
    assert ada.before == ada.after == 1


def test_an_audience_location_grant_is_caught_when_the_pin_is_unknown(
    tmp_path: Path, open_test_store: Any
) -> None:
    # The checker, not only the planner, holds the bound: an aud-* grant widens a read.
    root = tmp_path / "kb"
    _page(root, "ops-1.md", audience=["ops"])
    _principals(root)
    config = _config(root, serve={"auth": {"issuer": ISS, "allowed_identities": ["u-ada"]}})
    plan = plan_migration(config, open_test_store(root))
    block = yaml.safe_load(yaml.safe_dump(plan.block))
    aud = next(s for s in block["stores"] if s.startswith("aud-"))
    block["grants"].append({"to": "person:ada", "role": "reader", "on": [aud]})
    result = check_read_sets(block, list(plan.pages), dict(plan.layout), list(plan.subjects))
    assert not result.ok
    assert "ops-1.md" in next(r for r in result.rows if r.subject == "person:ada").widened


def test_a_remote_profile_without_a_file_pin_is_treated_as_pinned_elsewhere(
    tmp_path: Path, open_test_store: Any,
) -> None:
    # No page is tagged, but a remote profile refuses to start without a pin, so one is
    # set outside the file: untagged pages are split off and identities keep only `shared`.
    root = tmp_path / "kb"
    _page(root, "open-1.md", access="open")
    _page(root, "plain.md")
    _principals(root)
    config = _config(
        root,
        serve={"profile": "remote", "auth": {"issuer": ISS, "allowed_identities": ["u-ada"]}},
    )
    plan = _check_deployment(config, root, open_test_store=open_test_store)
    assert plan.audience_using
    assert {m.key: m.dst for m in plan.moves} == {
        "open-1.md": "shared",
        "plain.md": "unclassified",
    }
    assert _ada_grants(plan) == ["shared"]
    assert any("remote serve profile" in n for n in plan.notes)


def test_an_environment_pin_that_differs_from_the_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store: Any
) -> None:
    root, config = _audience_root(tmp_path)
    monkeypatch.setenv("ATHENAEUM_AUDIENCE", "finance")
    with pytest.raises(MigrationRefused, match="ATHENAEUM_AUDIENCE pins this process to finance"):
        plan_migration(config, open_test_store(root))


def test_an_environment_pin_with_no_file_pin_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store: Any
) -> None:
    root = tmp_path / "kb"
    _page(root, "plain.md")
    _principals(root)
    config = _config(root, serve={"auth": {"issuer": ISS, "allowed_identities": ["u-ada"]}})
    monkeypatch.setenv("ATHENAEUM_AUDIENCE", "ops")
    with pytest.raises(MigrationRefused, match="serve.audience in athenaeum.yaml says nothing"):
        plan_migration(config, open_test_store(root))


def test_an_environment_pin_matching_the_file_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store: Any
) -> None:
    root, config = _audience_root(tmp_path)
    monkeypatch.setenv("ATHENAEUM_AUDIENCE", " OPS ")
    assert plan_migration(config, open_test_store(root)).check.ok


def test_a_non_audience_install_notes_the_unseen_pin_assumption(
    tmp_path: Path, open_test_store: Any
) -> None:
    root = tmp_path / "kb"
    _page(root, "plain.md")
    _principals(root)
    config = _config(root, serve={"auth": {"issuer": ISS, "allowed_identities": ["u-ada"]}})
    plan = plan_migration(config, open_test_store(root))
    assert any("ATHENAEUM_AUDIENCE set only in its own environment" in n for n in plan.notes)


def test_rollback_leaves_the_store_marker_where_the_migration_created_the_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store: Any
) -> None:
    """The migration's config is taken back, but the store's marker stays: a store root
    without its athenaeum.yaml would no longer refuse unbound writes (athenaeum#3646)."""
    from athenaeum.storage import local
    from athenaeum.storage.filestore import FilesystemStore

    root = tmp_path / "kb"
    _page(root, "ops-1.md", audience=["ops"])
    _page(root, "plain.md")
    config = load_config(root)
    assert not (root / "athenaeum.yaml").exists()
    real_move = FilesystemStore.move

    def failing(self: Any, src: Any, dst: Any) -> None:
        raise OSError("disk went away")

    monkeypatch.setattr(FilesystemStore, "move", failing)
    with pytest.raises(OSError, match="disk went away"):
        apply_migration(
            plan_migration(config, open_test_store(root)),
            config,
            open_test_store(root),
            cache_dir=tmp_path / "cache",
        )
    monkeypatch.setattr(FilesystemStore, "move", real_move)
    assert local.is_config_marker(root)
    assert "access" not in (yaml.safe_load((root / "athenaeum.yaml").read_text()) or {})


# -- identity links in force, declared stores under a pin, the record ----------------


def _principals_with_links(root: Path, people: list[dict[str, Any]]) -> None:
    (root / "principals.yaml").write_text(
        yaml.safe_dump({"version": 2, "people": people}), encoding="utf-8"
    )


def test_a_sub_whose_link_is_not_yet_valid_gets_no_grant(
    tmp_path: Path, open_test_store: Any
) -> None:
    root = tmp_path / "kb"
    _page(root, "plain.md")
    _principals_with_links(
        root,
        [
            {
                "id": "ada",
                "label": "Ada Example",
                "identities": [
                    {"iss": ISS, "sub": "u-later", "valid_from": "2999-01-01T00:00:00Z"}
                ],
            }
        ],
    )
    config = _config(root, serve={"auth": {"issuer": ISS, "allowed_identities": ["u-later"]}})
    plan = plan_migration(config, open_test_store(root))
    assert not any(g["to"] == "person:ada" for g in plan.block["grants"])
    assert any(u.entry == "u-later" and "not in force" in u.reason for u in plan.unmapped)


def test_a_rebound_sub_maps_only_to_the_principal_it_is_linked_to_now(
    tmp_path: Path, open_test_store: Any
) -> None:
    root = tmp_path / "kb"
    _page(root, "plain.md")
    _principals_with_links(
        root,
        [
            {
                "id": "ada",
                "label": "Ada Example",
                "identities": [{"iss": ISS, "sub": "u-desk", "valid_from": "2026-01-01T00:00:00Z"}],
            },
            {
                "id": "cora",
                "label": "Cora Example",
                "identities": [{"iss": ISS, "sub": "u-desk", "valid_from": "2026-06-01T00:00:00Z"}],
            },
        ],
    )
    config = _config(root, serve={"auth": {"issuer": ISS, "allowed_identities": ["u-desk"]}})
    plan = plan_migration(config, open_test_store(root))
    named = {g["to"] for g in plan.block["grants"]}
    assert "person:cora" in named and "person:ada" not in named
    assert plan.check.ok


def _pinned_declared_store(
    tmp_path: Path,
    *team_pages: tuple[str, list[str]],
    allow_list: bool = True,
    open_test_store: Any,
) -> Any:
    """`serve.audience: [ops]`, ada allow-listed and a declared reader of the team store."""
    root = tmp_path / "kb"
    _page(root, "wiki-1.md", access="open")
    team = root / "team"
    (team / "_store").mkdir(parents=True)
    for name, roles in team_pages:
        front = {"uid": name, "type": "note", "name": name, "audience": roles}
        (team / f"{name}.md").write_text(
            f"---\n{yaml.safe_dump(front, sort_keys=False)}---\n\nB.\n", encoding="utf-8"
        )
    (team / "_store" / "access.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "store_id": "st_q7m2xk4vwz5d",
                "directory": "static",
                "roles": {
                    "owners": {"rights": ["read"], "members": [{"iss": ISS, "sub": "u-owner"}]},
                    "reader": {"rights": ["read"], "members": [{"iss": ISS, "sub": "u-ada"}]},
                },
            }
        ),
        encoding="utf-8",
    )
    _principals(root)
    config = _config(
        root,
        owner={"asserter": {"iss": ISS, "sub": "u-owner"}},
        serve={
            "audience": ["ops"],
            "auth": {"issuer": ISS, **({"allowed_identities": ["u-ada"]} if allow_list else {})},
        },
        storage={
            "adapters": {
                "team": {
                    "backing_store": "markdown",
                    "surface_root": "team",
                    "corpus_policy": {"embedded": True, "recallable": True, "merge_eligible": True},
                }
            }
        },
    )
    return plan_migration(config, open_test_store(root))


def test_the_pin_still_bounds_an_identity_on_a_declared_store(
    tmp_path: Path, open_test_store: Any
) -> None:
    # The server pinned to `ops` hides t-fin from ada today, so a declared grant on the
    # whole store would show her a page she cannot read now: the check must fail.
    plan = _pinned_declared_store(
        tmp_path, ("t-ops", ["ops"]), ("t-fin", ["finance"]), open_test_store=open_test_store
    )
    assert not plan.check.ok
    ada = next(r for r in plan.check.rows if r.subject == "person:ada")
    assert "t-fin.md" in " ".join(ada.widened)
    assert any("_store/access.yaml" in n and "audience pin" in n for n in plan.notes)


def test_a_pin_without_a_file_allow_list_bounds_every_declared_principal(
    tmp_path: Path, open_test_store: Any,
) -> None:
    # No allow-list in the file: it may come from the environment, so ada may be a served
    # identity. The pin hides t-fin from her today, so the declared grant must fail the check.
    plan = _pinned_declared_store(
        tmp_path, ("t-ops", ["ops"]), ("t-fin", ["finance"]), allow_list=False
    , open_test_store=open_test_store)
    assert not plan.check.ok
    ada = next(r for r in plan.check.rows if r.subject == "person:ada")
    assert "t-fin.md" in " ".join(ada.widened)
    assert any("allowed_identities is not set" in n for n in plan.notes)


def test_a_pin_without_a_file_allow_list_still_migrates_when_the_pin_shows_the_store(
    tmp_path: Path, open_test_store: Any,
) -> None:
    plan = _pinned_declared_store(
        tmp_path, ("t-ops", ["ops"]), allow_list=False, open_test_store=open_test_store
    )
    assert plan.check.ok, [r for r in plan.check.rows if r.widened]


def test_a_declared_store_the_pin_fully_shows_still_migrates(
    tmp_path: Path, open_test_store: Any
) -> None:
    plan = _pinned_declared_store(tmp_path, ("t-ops", ["ops"]), open_test_store=open_test_store)
    assert plan.check.ok, [r for r in plan.check.rows if r.widened]


def test_the_migration_record_is_json(tmp_path: Path, open_test_store: Any) -> None:
    root, config = _audience_root(tmp_path)
    cache = tmp_path / "cache"
    result = apply_migration(
        plan_migration(config, open_test_store(root)),
        config,
        open_test_store(root),
        cache_dir=cache,
    )
    record = json.loads((cache / "storage_moves" / f"{result.record_id}.json").read_text())
    assert record["record_id"] == result.record_id and record["moved"]


def _declared_store_with_unmapped_entry(
    tmp_path: Path, members: list[Any], pages: list[tuple[str, list[str]]], open_test_store: Any
) -> Any:
    """`serve.audience: [ops]`; bram is allow-listed by an unverified email (unmapped)."""
    root = tmp_path / "kb"
    _page(root, "wiki-1.md", access="open")
    team = root / "team"
    (team / "_store").mkdir(parents=True)
    for name, roles in pages:
        front = {"uid": name, "type": "note", "name": name, "audience": roles}
        (team / f"{name}.md").write_text(
            f"---\n{yaml.safe_dump(front, sort_keys=False)}---\n\nB.\n", encoding="utf-8"
        )
    (team / "_store" / "access.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "store_id": "st_q7m2xk4vwz5d",
                "directory": "static",
                "roles": {
                    "owners": {"rights": ["read"], "members": [{"iss": ISS, "sub": "u-owner"}]},
                    "reader": {"rights": ["read"], "members": members},
                },
            }
        ),
        encoding="utf-8",
    )
    _principals(root)
    config = _config(
        root,
        owner={"asserter": {"iss": ISS, "sub": "u-owner"}},
        serve={
            "audience": ["ops"],
            "auth": {"issuer": ISS, "allowed_identities": ["bram@example.org"]},
        },
        storage={
            "adapters": {
                "team": {
                    "backing_store": "markdown",
                    "surface_root": "team",
                    "corpus_policy": {"embedded": True, "recallable": True, "merge_eligible": True},
                }
            }
        },
    )
    return plan_migration(config, open_test_store(root))


def test_an_unmapped_allow_list_entry_puts_every_declared_principal_under_the_pin(
    tmp_path: Path, open_test_store: Any,
) -> None:
    # Bram is allow-listed by an email the registry does not verify, so the entry is
    # unmapped; the declaration names him by sub. The pinned server hides t-fin from him
    # today, so a declared grant on the whole store must fail the check.
    plan = _declared_store_with_unmapped_entry(
        tmp_path, [{"iss": ISS, "sub": "u-bram"}], [("t-ops", ["ops"]), ("t-fin", ["finance"])]
    , open_test_store=open_test_store)
    assert any(u.entry == "bram@example.org" for u in plan.unmapped)
    assert not plan.check.ok
    bram = next(r for r in plan.check.rows if r.subject == "person:bram")
    assert "t-fin.md" in " ".join(bram.widened)
    assert any("could not be mapped" in n for n in plan.notes)
    with pytest.raises(MigrationRefused, match="read-set check failed"):
        apply_migration(plan, None, tmp_path / "kb", cache_dir=tmp_path / "cache")


def test_an_everyone_member_is_put_under_the_pin_when_an_entry_is_unmapped(
    tmp_path: Path, open_test_store: Any,
) -> None:
    plan = _declared_store_with_unmapped_entry(
        tmp_path, ["*"], [("t-ops", ["ops"]), ("t-fin", ["finance"])]
    , open_test_store=open_test_store)
    assert not plan.check.ok
    other = next(r for r in plan.check.rows if r.subject == "any-other-principal")
    assert "t-fin.md" in " ".join(other.widened)


def test_an_unmapped_entry_with_a_store_the_pin_fully_shows_still_migrates(
    tmp_path: Path, open_test_store: Any,
) -> None:
    plan = _declared_store_with_unmapped_entry(
        tmp_path, [{"iss": ISS, "sub": "u-bram"}], [("t-ops", ["ops"])]
    , open_test_store=open_test_store)
    assert plan.check.ok, [r for r in plan.check.rows if r.widened]


def _surface_root(
    tmp_path: Path, adapters: dict[str, Any], serve: dict[str, Any] | None = None
) -> tuple[Path, dict[str, Any]]:
    root = tmp_path / "kb"
    _page(root, "wiki-1.md", access="open")
    for name in adapters:
        (root / name).mkdir(parents=True)
        (root / name / f"{name}-1.md").write_text(
            f"---\nuid: {name}-1\ntype: note\nname: {name}\n---\n\nB.\n", encoding="utf-8"
        )
    _principals(root)
    config = _config(
        root,
        serve=serve or {"auth": {"issuer": ISS, "allowed_identities": ["u-ada"]}},
        storage={
            "adapters": {
                name: {"backing_store": "markdown", "surface_root": name, "corpus_policy": policy}
                for name, policy in adapters.items()
            }
        },
    )
    return root, config


def test_a_non_recallable_surface_gets_no_read_grant_and_is_not_readable_before(
    tmp_path: Path, open_test_store: Any,
) -> None:
    all_true = {"embedded": True, "recallable": True, "merge_eligible": True}
    root, config = _surface_root(
        tmp_path, {"notes": all_true, "vault": {**all_true, "recallable": False}}
    )
    plan = plan_migration(config, open_test_store(root))
    granted = {g["to"]: g["on"] for g in plan.block["grants"] if g["to"] == "person:ada"}
    assert "notes" in granted["person:ada"] and "vault" not in granted["person:ada"]
    ada = next(r for r in plan.check.rows if r.subject == "person:ada")
    assert ada.before == 2  # the wiki page and the notes page; the vault page is not counted
    assert plan.check.ok
    assert any("recallable: false" in n and "vault" in n for n in plan.notes)
    # the baseline is what protects: a grant on the vault would be caught as a widened read
    block = {
        **plan.block,
        "grants": [*plan.block["grants"], {"to": "person:ada", "role": "reader", "on": ["vault"]}],
    }
    bad = check_read_sets(block, plan.pages, plan.layout, plan.subjects)
    assert not bad.ok
    assert any("vault-1.md" in " ".join(r.widened) for r in bad.rows)


def test_a_declared_read_on_a_non_recallable_surface_is_dropped(
    tmp_path: Path, open_test_store: Any
) -> None:
    root, config = _declared_store_root(tmp_path, ["read", "propose"])
    config["storage"]["adapters"]["team"]["corpus_policy"]["recallable"] = False
    plan = plan_migration(config, open_test_store(root))
    grants = {(g["to"], tuple(g["rights"])) for g in plan.block["grants"] if g["on"] == ["team"]}
    assert ("person:ada", ("propose",)) in grants
    assert not any("read" in rights for _, rights in grants)
    assert any("not recallable" in n for n in plan.notes)
    assert plan.check.ok


def test_an_existing_location_named_main_is_refused(tmp_path: Path, open_test_store: Any) -> None:
    all_true = {"embedded": True, "recallable": True, "merge_eligible": True}
    root, config = _surface_root(tmp_path, {"main": all_true})
    with pytest.raises(MigrationRefused, match="'main' already exists"):
        plan_migration(config, open_test_store(root))


# -- a vault holding classes with different read audiences (athenaeum#4013) ----------------

_NOT_CORPUS = {"embedded": False, "recallable": False, "merge_eligible": False}


def _vault_classes_root(
    tmp_path: Path,
    policies: dict[str, dict[str, Any]],
    *,
    pinned: bool = True,
    tagged: bool = False,
) -> tuple[Path, dict[str, Any]]:
    """Every class in *policies* routes to the one out-of-corpus location ``vault``."""
    root = tmp_path / "kb"
    _page(root, "one.md", **({"audience": ["ops"]} if tagged else {}))
    _page(root, "two.md")
    doc: dict[str, Any] = {
        "sensitivity": {
            "classes": {
                name: {"recognizers": [], "read_policy": rp} for name, rp in policies.items()
            }
        },
        "storage": {
            "adapters": {
                "vault": {
                    "backing_store": "markdown",
                    "surface_root": "vault",
                    "corpus_policy": _NOT_CORPUS,
                    "sensitive": True,
                }
            },
            "routes": [{"sensitivity_class": name, "to": ["vault"]} for name in policies],
        },
    }
    # an allow-listed identity, so an unpinned plan is a real plan, not "nothing to do"
    _principals(root)
    doc["serve"] = {"auth": {"issuer": ISS, "allowed_identities": ["u-ada"]}}
    if pinned:
        doc["serve"]["audience"] = ["ops"]
    config = _config(root, **doc)
    from athenaeum.sensitivity import available_classes
    from athenaeum.storage import route_for_sensitivity_class

    for name in policies:  # the refusal below is not vacuous: each class resolves to the vault
        assert available_classes(config)[name].read_policy is not None
        decision = route_for_sensitivity_class(name, config)
        assert decision is not None and decision.targets == ("vault",)
    return root, config


_OPS = {"access": "confidential", "audience": ["ops"]}
_FINANCE = {"access": "confidential", "audience": ["finance"]}


def test_a_vault_mixing_classes_with_different_audiences_is_refused(
    tmp_path: Path, open_test_store: Any
) -> None:
    root, config = _vault_classes_root(tmp_path, {"ops-notes": _OPS, "budget": _FINANCE})
    with pytest.raises(MigrationRefused) as err:
        plan_migration(config, open_test_store(root))
    message = str(err.value)
    assert "'vault'" in message and "ops-notes" in message and "budget" in message
    assert "separate vault locations" in message


def test_a_vault_whose_classes_share_an_audience_is_not_refused(
    tmp_path: Path, open_test_store: Any
) -> None:
    root, config = _vault_classes_root(
        tmp_path, {"ops-notes": _OPS, "ops-tickets": {"access": "personal", "audience": ["OPS"]}}
    )
    assert plan_migration(config, open_test_store(root)).audience_using is True


def test_a_vault_mixing_an_open_class_with_an_audience_class_is_refused(
    tmp_path: Path, open_test_store: Any
) -> None:
    root, config = _vault_classes_root(
        tmp_path, {"public-notes": {"access": "open"}, "budget": _FINANCE}
    )
    with pytest.raises(MigrationRefused, match="public-notes \\(open\\)"):
        plan_migration(config, open_test_store(root))


def test_a_mixed_vault_is_not_refused_when_no_pin_or_audience_tags_exist(
    tmp_path: Path, open_test_store: Any
) -> None:
    root, config = _vault_classes_root(
        tmp_path, {"ops-notes": _OPS, "budget": _FINANCE}, pinned=False
    )
    plan = plan_migration(config, open_test_store(root))
    assert plan.audience_using is False and not plan.nothing_to_do
    assert plan.check.ok


def test_a_mixed_vault_is_refused_when_pages_carry_audience_tags(
    tmp_path: Path, open_test_store: Any
) -> None:
    root, config = _vault_classes_root(
        tmp_path, {"ops-notes": _OPS, "budget": _FINANCE}, pinned=False, tagged=True
    )
    with pytest.raises(MigrationRefused, match="budget"):
        plan_migration(config, open_test_store(root))


def test_the_cli_prints_the_vault_refusal_and_exits_non_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _ = _vault_classes_root(tmp_path, {"ops-notes": _OPS, "budget": _FINANCE})
    assert main(["access", "migrate", "--path", str(root)]) != 0
    captured = capsys.readouterr()
    assert "budget" in captured.out + captured.err


def test_an_invalid_class_storage_rule_refuses_rather_than_skipping_the_check(
    tmp_path: Path, open_test_store: Any,
) -> None:
    root, config = _vault_classes_root(tmp_path, {"ops-notes": _OPS, "budget": _FINANCE})
    config["storage"]["routes"].append({"sensitivity_class": "budget", "to": ["nowhere"]})
    with pytest.raises(MigrationRefused, match="'budget' has an invalid storage rule"):
        plan_migration(config, open_test_store(root))


def test_a_vault_mixing_a_class_with_no_read_policy_and_an_audience_class_is_refused(
    tmp_path: Path, open_test_store: Any,
) -> None:
    # The built-in ``pii`` class has no read policy, so every caller read its values
    # before; sharing a vault with an audience class would widen that class's read.
    root, config = _vault_classes_root(tmp_path, {"budget": _FINANCE})
    config["storage"]["routes"].append({"sensitivity_class": "pii", "to": ["vault"]})
    from athenaeum.sensitivity import available_classes
    from athenaeum.storage import route_for_sensitivity_class

    assert available_classes(config)["pii"].read_policy is None
    decision = route_for_sensitivity_class("pii", config)
    assert decision is not None and decision.targets == ("vault",)
    with pytest.raises(MigrationRefused, match="pii \\(no read policy"):
        plan_migration(config, open_test_store(root))
