"""The per-installation Ed25519 key (athenaeum#3290)."""

from __future__ import annotations

import base64
import multiprocessing
import os
import stat
import threading
from pathlib import Path

import pytest

from athenaeum import cli
from athenaeum.access import install_key
from athenaeum.storage import local


def _fp(cache: Path) -> str:
    return install_key.installation_id(cache)[1]


def _race(cache: str, queue: multiprocessing.Queue) -> None:  # type: ignore[type-arg]
    queue.put(install_key.installation_id(cache)[1])


def test_id_shape_and_fingerprint_style(tmp_path: Path) -> None:
    kind, fp = install_key.installation_id(tmp_path)
    assert kind == "install"
    assert fp.startswith("SHA256:") and "=" not in fp
    assert len(base64.b64decode(fp[7:] + "=")) == 32
    assert fp == install_key.fingerprint_of(install_key.public_key(tmp_path))


def test_if_present_never_creates(tmp_path: Path) -> None:
    assert install_key.installation_id_if_present(tmp_path) is None
    assert list(tmp_path.iterdir()) == []
    created = install_key.installation_id(tmp_path)
    assert install_key.installation_id_if_present(tmp_path) == created


def test_init_creates_the_key_and_a_second_init_keeps_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    assert install_key.installation_id_if_present() is None
    kb = tmp_path / "kb"
    assert cli.main(["init", "--path", str(kb), "--no-history"]) == 0
    first = install_key.installation_id_if_present()
    assert first is not None
    assert f"Installation key: {first[1]}" in capsys.readouterr().out
    assert cli.main(["init", "--path", str(kb), "--no-history"]) == 0
    assert install_key.installation_id_if_present() == first


def test_threads_racing_a_first_run_make_one_key(tmp_path: Path) -> None:
    barrier = threading.Barrier(12)
    seen: list[str] = []

    def work() -> None:
        barrier.wait()
        seen.append(_fp(tmp_path))

    threads = [threading.Thread(target=work) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(seen) == 12 and len(set(seen)) == 1
    assert _fp(tmp_path) == seen[0]


def test_processes_racing_a_first_run_make_one_key(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    queue = ctx.Queue()
    procs = [ctx.Process(target=_race, args=(str(tmp_path), queue)) for _ in range(6)]
    for p in procs:
        p.start()
    seen = [queue.get(timeout=60) for _ in procs]
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0
    assert len(set(seen)) == 1
    assert _fp(tmp_path) == seen[0]


def test_exclusive_create_leaves_an_existing_file_alone(tmp_path: Path) -> None:
    sec = local.secret("install_key", cache_dir=tmp_path)
    assert sec.create_exclusive(b"a" * 32) is True
    assert sec.create_exclusive(b"b" * 32) is False
    assert sec.read() == b"a" * 32


def test_config_and_env_do_not_change_the_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    fp = install_key.installation_id()[1]
    (tmp_path / "athenaeum.yaml").write_text("owner:\n  uid: x\naccess:\n  key: other\n")
    for name, value in (
        ("ATHENAEUM_INSTALL_KEY", str(tmp_path / "elsewhere")),
        ("ATHENAEUM_SERVE_AUDIT_LOG", str(tmp_path / "audit")),
        ("ATHENAEUM_KNOWLEDGE_DIR", str(tmp_path)),
        ("HOME", str(tmp_path / "home")),
    ):
        monkeypatch.setenv(name, value)
    assert install_key.installation_id()[1] == fp
    kind = local.kind("install_key")
    assert not kind.overridable and kind.override_env is None
    with pytest.raises(local.KindError, match="not overridable"):
        local.secret("install_key", cache_dir=cache, override=tmp_path / "x")


def test_key_file_is_private_0600(tmp_path: Path) -> None:
    install_key.installation_id(tmp_path)
    mode = stat.S_IMODE(os.stat(tmp_path / "install-key").st_mode)
    assert mode == 0o600
    install_key.rotate(tmp_path)
    assert stat.S_IMODE(os.stat(tmp_path / "install-key").st_mode) == 0o600
    assert stat.S_IMODE(os.stat(tmp_path / "install-key-ledger.jsonl").st_mode) == 0o600


def test_sign_verify_and_domain_separation(tmp_path: Path) -> None:
    fp, pub = _fp(tmp_path), install_key.public_key(tmp_path)
    sig = install_key.sign(b"hello", tmp_path)
    assert install_key.verify(fp, pub, b"hello", sig)
    assert not install_key.verify(fp, pub, b"hellp", sig)
    assert not install_key.verify("SHA256:wrong", pub, b"hello", sig)
    assert not install_key.verify(fp, b"short", b"hello", sig)
    assert not install_key.verify(fp, pub, b"hello", b"junk")
    # The signature covers DOMAIN + payload, so it does not verify as a bare-payload signature.
    ed = install_key._ed25519()
    with pytest.raises(Exception):
        ed.Ed25519PublicKey.from_public_bytes(pub).verify(sig, b"hello")


def test_rotation_record_verifies_under_both_keys(tmp_path: Path) -> None:
    old_fp, old_pub = _fp(tmp_path), install_key.public_key(tmp_path)
    record = install_key.rotate(tmp_path)
    new_fp, new_pub = _fp(tmp_path), install_key.public_key(tmp_path)
    assert new_fp != old_fp
    assert (record["old"], record["new"]) == (old_fp, new_fp)
    assert install_key.verify_rotation(record)
    assert install_key.rotation_records(tmp_path) == [record]
    body = install_key._rotation_body(record)
    assert install_key.verify(old_fp, old_pub, body, base64.b64decode(record["sig_old"]))
    assert install_key.verify(new_fp, new_pub, body, base64.b64decode(record["sig_new"]))
    # Neither signature stands in for the other.
    assert not install_key.verify(old_fp, old_pub, body, base64.b64decode(record["sig_new"]))
    tampered = {**record, "new": old_fp}
    assert not install_key.verify_rotation(tampered)
    # The new key is current and signs.
    sig = install_key.sign(b"x", tmp_path)
    assert install_key.verify(new_fp, new_pub, b"x", sig)


def test_revoke_self_stops_signing_and_rotation_recovers(tmp_path: Path) -> None:
    fp = _fp(tmp_path)
    assert not install_key.is_revoked(tmp_path)
    record = install_key.revoke_self(tmp_path)
    assert record["fingerprint"] == fp and install_key.revoke_self(tmp_path) == record
    assert install_key.is_revoked(tmp_path)
    assert _fp(tmp_path) == fp
    with pytest.raises(install_key.KeyRevokedError):
        install_key.sign(b"x", tmp_path)
    install_key.rotate(tmp_path)
    assert not install_key.is_revoked(tmp_path)
    assert install_key.verify(
        _fp(tmp_path), install_key.public_key(tmp_path), b"x", install_key.sign(b"x", tmp_path)
    )


def test_a_malformed_key_file_is_refused_not_replaced(tmp_path: Path) -> None:
    local.secret("install_key", cache_dir=tmp_path).write(b"short")
    with pytest.raises(install_key.InstallKeyError):
        install_key.installation_id(tmp_path)
    assert local.secret("install_key", cache_dir=tmp_path).read() == b"short"


def test_keys_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    assert cli.main(["keys", "show"]) == 0
    shown = capsys.readouterr().out.strip()
    assert shown == install_key.installation_id()[1]
    assert cli.main(["keys", "rotate"]) == 0
    out = capsys.readouterr().out
    assert shown in out and install_key.installation_id()[1] in out
    assert cli.main(["keys", "revoke"]) == 2
    capsys.readouterr()
    assert cli.main(["keys", "revoke", "--self"]) == 0
    assert install_key.is_revoked()
