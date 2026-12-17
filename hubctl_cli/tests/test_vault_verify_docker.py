# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Orchestration verify — conteneur éphémère réel (chantier C4, tâche 2).

Tests d'intégration docker (marqués ``docker``, sautés si docker absent —
convention repo) : chaîne complète sur un MINI dump custom produit par un
conteneur postgres jetable (``hub-verify-fixture``, distinct de
``hub-verify-db``). Les dumps réels ne sont PAS requis ici — le premier
run réel ``hubctl vault verify`` est une lane du controller.

Les dumps « réels » sont simulés au plus près du vrai snapshot :
- ``full_dump.pgdump`` : ``pg_dump -Fc`` (custom) d'une DB à 7 tables
  (les 7 tables du dump coffre), tar ``postgres/full_dump.pgdump`` →
  zstd (system-first, /usr/bin/zstd) → enc AES-256-GCM+RSA-OAEP via le
  module réel ``snapshot_crypto`` (HUB_base) ;
- dump coffre : ``pg_dump --data-only --inserts`` (même DB), stocké dans
  un coffre réel (``coffre.Vault``) sous la garde conftest.
"""

import json
import os
import shutil
import subprocess
import tarfile
import time
from pathlib import Path

import pytest

from hubctl_cli import coffre, hub_state, vault_verify
from hubctl_cli.vault_verify import EXIT_CODES

# ── Gardes d'environnement (convention repo : sauter si absent) ──


def _docker_usable() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True,
                              timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


DOCKER_OK = _docker_usable()
ZSTD_OK = shutil.which("zstd") is not None
CRYPTO_OK = (hub_state.PARC_ROOT / "HUB_base" / "hub" / "app" / "snapshot_crypto.py").exists()

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(not DOCKER_OK, reason="docker indisponible"),
    pytest.mark.skipif(not ZSTD_OK, reason="zstd absent sur l'hôte"),
    pytest.mark.skipif(not CRYPTO_OK, reason="snapshot_crypto (HUB_base) absent"),
]


# ── Fixtures : DB jetable → mini dumps réels ──

FIXTURE_CONTAINER = "hub-verify-fixture"

_TABLES_SQL = """
CREATE TABLE users (id serial primary key, username text not null, password_hash text, is_active boolean default true);
CREATE TABLE applications (id serial primary key, slug text not null);
CREATE TABLE service_accounts (id serial primary key, name text not null);
CREATE TABLE service_account_app_access (id serial primary key, account_id integer, app_id integer);
CREATE TABLE app_settings (id serial primary key, key text, value text);
CREATE TABLE user_app_roles (id serial primary key, user_id integer, app_id integer, role text);
CREATE TABLE schema_migrations (id serial primary key, version text);
INSERT INTO users (username, password_hash) VALUES ('admin', 'x'), ('viewer', 'y');
INSERT INTO applications (slug) VALUES ('app-exemple');
INSERT INTO service_accounts (name) VALUES ('svc');
INSERT INTO service_account_app_access (account_id, app_id) VALUES (1, 1);
INSERT INTO app_settings (key, value) VALUES ('k', 'v');
INSERT INTO user_app_roles (user_id, app_id, role) VALUES (1, 1, 'admin');
INSERT INTO schema_migrations (version) VALUES ('0001');
"""


def _dk(*args, check=True, timeout=120, input_bytes=None):
    r = subprocess.run(["docker", *args], capture_output=True, timeout=timeout,
                       input=input_bytes)
    if check and r.returncode != 0:
        raise AssertionError(f"docker {' '.join(args)} a échoué (rc={r.returncode}): "
                             f"{r.stderr.decode(errors='replace')[:300]}")
    return r


def _wait_pg(container: str, timeout_s: int = 90) -> None:
    """Prêt = une vraie requête psql passe DEUX FOIS à ~2 s d'écart : un
    SELECT peut répondre pendant le serveur temporaire de l'entrypoint
    (race constatée machine chargée), qui s'arrête avant le serveur final."""
    deadline = time.monotonic() + timeout_s

    def answers() -> bool:
        r = _dk("exec", container, "psql", "-U", "postgres", "-d", "postgres",
                "-t", "-A", "-c", "SELECT 1", check=False, timeout=10)
        return r.returncode == 0 and r.stdout.strip() == b"1"

    while time.monotonic() < deadline:
        if answers():
            time.sleep(2)
            if time.monotonic() < deadline and answers():
                return
        time.sleep(1)
    raise AssertionError(f"{container} pas prêt après {timeout_s} s")


@pytest.fixture(scope="module")
def pg_source():
    """DB jetable dans postgres:17-alpine (VERIFY_IMAGE — suit le client
    pg_dump de hub-api, format 1.16) → mini dumps custom + data-only."""
    _dk("rm", "-f", FIXTURE_CONTAINER, check=False)
    try:
        _dk("run", "-d", "--rm", "--name", FIXTURE_CONTAINER,
            "-e", "POSTGRES_HOST_AUTH_METHOD=trust", vault_verify.VERIFY_IMAGE)
        _wait_pg(FIXTURE_CONTAINER)
        _dk("exec", FIXTURE_CONTAINER, "psql", "-U", "postgres", "-d", "postgres",
            "-v", "ON_ERROR_STOP=1", "-c", _TABLES_SQL)
        full = _dk("exec", FIXTURE_CONTAINER, "pg_dump", "-U", "postgres",
                   "-d", "postgres", "-Fc", "--no-owner", "--no-acl").stdout
        data = _dk("exec", FIXTURE_CONTAINER, "pg_dump", "-U", "postgres",
                   "-d", "postgres", "--data-only", "--inserts").stdout
        assert full.startswith(b"PGDMP"), "pg_dump custom attendu"
        assert b"-- Data for Name:" in data, "dump data-only --inserts attendu"
        yield {"full": full, "data": data}
    finally:
        _dk("rm", "-f", FIXTURE_CONTAINER, check=False)


@pytest.fixture
def artifacts(tmp_path, pg_source):
    """Artefacts réels pour une vérification : snapshot chiffré + coffre.

    - secrets/ : paire RSA générée (backup_private_key.pem + public) ;
    - snapshot_<id>.tar.zst.enc : tar(postgres/full_dump.pgdump) → zstd →
      encrypt_file (module réel snapshot_crypto) ;
    - coffre : parc.vault.enc + parc.vault.key réels avec le dump data-only
      sous HUB_base/backup/hub_dump.sql ;
    - snapshot mtime vieilli (> TOKEN_MARGIN_S) et disque réel (suffisant).
    """
    from hubctl_cli import vault_manager

    snaps = tmp_path / "snapshots"
    snaps.mkdir()
    secrets = tmp_path / "secrets"
    secrets.mkdir()

    # ── Paire RSA + clé publique backup (format snapshot_crypto) ──
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (secrets / "backup_private_key.pem").write_bytes(
        key.private_bytes(serialization.Encoding.PEM,
                          serialization.PrivateFormat.PKCS8,
                          serialization.NoEncryption()))
    (secrets / "backup_public_key.pem").write_bytes(
        key.public_key().public_bytes(serialization.Encoding.PEM,
                                      serialization.PublicFormat.SubjectPublicKeyInfo))

    # ── tar → zstd → enc (module réel snapshot_crypto) ──
    staging = tmp_path / "staging" / "postgres"
    staging.mkdir(parents=True)
    dump = staging / "full_dump.pgdump"
    dump.write_bytes(pg_source["full"])
    tar_path = tmp_path / "snapshot_test-id.tar"
    with tarfile.open(tar_path, "w") as tar:
        tar.add(str(dump), arcname="postgres/full_dump.pgdump")
    subprocess.run(["zstd", "-q", "-f", str(tar_path)], check=True, timeout=60)
    tar_zst = tmp_path / "snapshot_test-id.tar.zst"
    enc = snaps / "snapshot_test-id.tar.zst.enc"
    crypto = vault_verify._load_snapshot_crypto(hub_state.PARC_ROOT)
    crypto.encrypt_file(tar_zst, enc, secrets_dir=secrets)
    # Vieillir le snapshot (> TOKEN_MARGIN_S) : pas d'écriture en cours.
    old = time.time() - vault_verify.TOKEN_MARGIN_S - 60
    os.utime(enc, (old, old))

    # ── Coffre réel avec le dump data-only ──
    vpath = hub_state.vault_path()
    vpath.parent.mkdir(parents=True, exist_ok=True)
    vault = coffre.Vault(vpath)
    assert vault.unlock("passphrase-test-c4")
    vault.set_file(vault_verify.VAULT_DUMP_RELPATH, pg_source["data"])
    vault.save()
    vault.store_passphrase("passphrase-test-c4")

    return {
        "snaps": snaps, "secrets": secrets, "enc": enc,
        "work": tmp_path / "work", "snapshot_id": "test-id",
        "data_dump": pg_source["data"],
    }


def _run_verify(artifacts, monkeypatch, *, timeout_s=900, keep_on_failure=False,
                checksum=None):
    monkeypatch.setattr(vault_verify, "_db_snapshot_checksum",
                        (lambda sid: checksum) if checksum is not None
                        else (lambda sid: None))
    logs: list[str] = []
    report = vault_verify.verify_restoration(
        timeout_s=timeout_s, keep_on_failure=keep_on_failure,
        snapshots_dir=artifacts["snaps"], secrets_dir=artifacts["secrets"],
        db_snapshot_id=None, workdir=artifacts["work"], on_log=logs.append,
    )
    return report, logs


def _container_exists() -> bool:
    r = subprocess.run(["docker", "ps", "-a", "--filter",
                        f"name=^{vault_verify.VERIFY_CONTAINER}$", "-q"],
                       capture_output=True, timeout=15)
    return bool(r.stdout.strip())


@pytest.fixture(autouse=True)
def _no_leftover_container():
    """Filet : aucun conteneur verify ne survit aux tests (même en erreur)."""
    yield
    subprocess.run(["docker", "rm", "-f", vault_verify.VERIFY_CONTAINER],
                   capture_output=True, timeout=30)


# ── Tests (brief tâche 2) ──

def test_verify_full_chain_passe(artifacts, monkeypatch):
    """Chaîne complète : decrypt réel + pg_restore + replay coffre → verdict
    pass, exit 0, db_full.users ≥ 1, marker écrit, conteneur mort."""
    import hashlib
    checksum = hashlib.sha256(artifacts["enc"].read_bytes()).hexdigest()
    report, logs = _run_verify(artifacts, monkeypatch, checksum=checksum)

    assert report["verdict"] == "pass", logs
    assert EXIT_CODES[report["verdict"]] == 0
    assert report["db_full"]["users"] is not None and report["db_full"]["users"] >= 1
    assert report["db_full"]["tables"] >= vault_verify.MIN_TABLES
    # applications = informationnel (présent dans le marker, sans seuil)
    assert report["db_full"]["applications"] >= 1
    # steps attendus, tous ok ou skipped (checksum pgdump jamais persisté)
    for name in ("decrypt", "extract", "checksum_enc", "checksum_pgdump",
                 "restore_full", "toc_coffre_tables", "db_full_checks",
                 "schema_coffre", "replay_coffre", "counts_coffre"):
        assert name in report["steps"], f"step manquant: {name} — {logs}"
        assert report["steps"][name]["status"] in ("ok", "skipped"), \
            f"{name}: {report['steps'][name]} — {logs}"
    assert report["steps"]["checksum_enc"]["status"] == "ok"
    assert report["steps"]["checksum_pgdump"]["status"] == "skipped"
    # Marker (contrat gelé) écrit avec le verdict
    marker = vault_verify.marker_path()
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert data["verdict"] == "pass"
    assert data["snapshot_id"] == "test-id"
    assert set(data) == {"date", "verdict", "cause", "snapshot_id",
                         "steps", "db_full", "durations"}
    # ── Garde-fou Review Focus 1 : le conteneur est mort ──
    assert not _container_exists()


def test_schema_derive_est_detecte_comme_fail(artifacts, monkeypatch):
    """Review Focus 4 : dump data-only avec une colonne absente du schéma
    (INSERT avec colonne fantôme) → replay ON_ERROR_STOP=1 en échec →
    verdict fail (exit 1), jamais un succès silencieux."""
    ghost = (b"INSERT INTO public.users (id, username, colonne_fantome) "
             b"VALUES (999, 'ghost', 'x');\n")
    artifacts["data_dump"] = artifacts["data_dump"] + ghost
    # Réécrire le coffre avec le dump divergent
    vault = coffre.Vault(hub_state.vault_path())
    assert vault.unlock_stored()
    vault.set_file(vault_verify.VAULT_DUMP_RELPATH, artifacts["data_dump"])
    vault.save()

    report, logs = _run_verify(artifacts, monkeypatch)
    assert report["verdict"] == "fail", logs
    assert report["cause"] == "artefact"
    assert EXIT_CODES[report["verdict"]] == 1
    assert report["steps"]["replay_coffre"]["status"] == "fail", logs
    assert not _container_exists()


def test_conteneur_mort_apres_timeout(artifacts, monkeypatch):
    """Review Focus 1 : timeout court → verdict error (exit 2) ET aucun
    conteneur hub-verify-db survivant (``--rm`` + trap garanti)."""
    report, logs = _run_verify(artifacts, monkeypatch, timeout_s=1)
    assert report["verdict"] == "error", logs
    assert report["cause"] == "timeout"
    assert EXIT_CODES[report["verdict"]] == 2
    assert not _container_exists(), "conteneur hub-verify-db survivant au timeout !"
