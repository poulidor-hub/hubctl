# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Cœur pur du test de restaurabilité (chantier C4, tâche 1).

Sans docker, sans réseau : plan de vérification (résolution du dernier
snapshot + garde fraîcheur + pré-checks disque/artefacts), verdict,
marker JSON (contrat gelé), parse de ``pg_restore --list``.
"""

import json
import os
import time
from pathlib import Path

import pytest

from hubctl_cli import vault_verify
from hubctl_cli.vault_verify import (
    EXIT_CODES,
    TOKEN_MARGIN_S,
    VERDICTS,
    build_verify_plan,
    evaluate_checks,
    new_report,
    parse_pg_restore_list,
    pgdump_checksum_check,
    row_counts_check,
    write_marker,
)


# ── Fixtures ──

@pytest.fixture
def snaps(tmp_path):
    d = tmp_path / "snapshots"
    d.mkdir()
    return d


def _make_snapshot(snaps: Path, name: str = "snapshot_abc-123.tar.zst.enc",
                   *, age_s: float = 3600, size: int = 4096, now: float | None = None) -> Path:
    p = snaps / name
    p.write_bytes(os.urandom(64) * (size // 64))
    stamp = (now if now is not None else time.time()) - age_s
    os.utime(p, (stamp, stamp))
    return p


@pytest.fixture
def vault_ok():
    """Coffre + clé présents dans le dossier coffre (garde conftest : tmp)."""
    from hubctl_cli import hub_state
    vdir = hub_state.vault_dir()
    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / "parc.vault.enc").write_bytes(b"HUBCTLV1" + os.urandom(64))
    (vdir / "parc.vault.key").write_text("passphrase-factice\n")
    return vdir


@pytest.fixture
def secrets_ok(tmp_path):
    d = tmp_path / "secrets"
    d.mkdir()
    (d / "backup_private_key.pem").write_text("-----BEGIN PRIVATE KEY-----\n")
    return d


def _plan(snaps, secrets, *, free_space=None, now=None, db_snapshot_id=None):
    return build_verify_plan(
        snapshots_dir=snaps,
        secrets_dir=secrets,
        db_snapshot_id=db_snapshot_id,
        free_space=free_space,
        now=now,
    )


# ── Constantes figées (taxonomie C4) ──

def test_taxonomie_verdicts_et_exit_codes_geles():
    assert VERDICTS == ("pass", "fail", "error", "skipped")
    assert EXIT_CODES == {"pass": 0, "skipped": 0, "fail": 1, "error": 2}


def test_token_margin_s_120():
    """Garde fraîcheur : marge arbitrée à 120 s (écart explicite au
    « suivre pra_replicate l.71-82 exactement », cf. plan Global Constraints)."""
    assert TOKEN_MARGIN_S == 120


# ── build_verify_plan : fraîcheur, disque, artefacts ──

def test_snapshot_frais_120s_produit_skipped(snaps, secrets_ok, vault_ok):
    """Snapshot modifié il y a 30 s (< TOKEN_MARGIN_S) : écriture possiblement
    en cours → verdict skipped, JAMAIS un fail sur déchiffrement tronqué
    (review Focus 2)."""
    now = time.time()
    _make_snapshot(snaps, age_s=30, now=now)
    plan = _plan(snaps, secrets_ok, now=now)
    assert plan["verdict"] == "skipped"
    assert plan["cause"] == "écriture en cours"


def test_disque_insuffisant_produit_error_disk(snaps, secrets_ok, vault_ok):
    """Libre < 3× taille .enc → error/disk distinct (review Focus 3) —
    jamais un crash ambigu à 3 h du matin."""
    now = time.time()
    snap = _make_snapshot(snaps, age_s=3600, size=10_000_000, now=now)
    free = 3 * snap.stat().st_size - 1
    plan = _plan(snaps, secrets_ok, free_space=free, now=now)
    assert plan["verdict"] == "error"
    assert plan["cause"] == "disk"


def test_verdict_fail_si_cle_coffre_absente(snaps, secrets_ok):
    """Clé du coffre absente → fail (artefact), exit 1 — le test de
    restaurabilité échoue quand la chaîne de déchiffrement est cassée."""
    from hubctl_cli import hub_state
    now = time.time()
    _make_snapshot(snaps, age_s=3600, now=now)
    vdir = hub_state.vault_dir()
    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / "parc.vault.enc").write_bytes(b"HUBCTLV1" + os.urandom(64))
    # parc.vault.key volontairement absente
    plan = _plan(snaps, secrets_ok, now=now)
    assert plan["verdict"] == "fail"
    assert plan["cause"] == "artefact"
    assert EXIT_CODES[plan["verdict"]] == 1


def test_plan_nominal_ne_court_circuite_pas(snaps, secrets_ok, vault_ok):
    """Snapshot ancien + disque suffisant + clés présentes : aucun verdict
    court-circuit — la chaîne complète s'exécute."""
    now = time.time()
    snap = _make_snapshot(snaps, age_s=3600, now=now)
    plan = _plan(snaps, secrets_ok, free_space=3 * snap.stat().st_size + 1, now=now)
    assert plan["verdict"] is None
    assert plan["cause"] is None
    assert plan["snapshot"] == snap
    assert plan["snapshot_id"] == "abc-123"
    assert plan["fresh"] is False
    assert all(plan["artefacts"].values())


def test_plan_aucun_snapshot_est_un_artefact_fail(snaps, secrets_ok, vault_ok):
    now = time.time()
    plan = _plan(snaps, secrets_ok, now=now)
    assert plan["verdict"] == "fail"
    assert plan["cause"] == "artefact"
    assert "snapshot" in plan["missing_artefacts"]


def test_resolve_snapshot_db_id_fait_foi_puis_mtime(snaps, secrets_ok, vault_ok):
    """Règle pra_replicate : l'id ``hub_snapshots`` fait foi (mtime trompeur
    observé en réel), fallback mtime si la ligne/le fichier manque."""
    now = time.time()
    old = _make_snapshot(snaps, "snapshot_old-id.tar.zst.enc", age_s=7200, now=now)
    new = _make_snapshot(snaps, "snapshot_new-id.tar.zst.enc", age_s=3600, now=now)
    # id en base → fichier correspondant, PAS le plus récent mtime
    plan = _plan(snaps, secrets_ok, now=now, db_snapshot_id="old-id")
    assert plan["snapshot"] == old
    # id en base mais fichier absent (purge hub) → mtime
    plan = _plan(snaps, secrets_ok, now=now, db_snapshot_id="ghost-id")
    assert plan["snapshot"] == new
    # pas d'id (DB injoignable) → mtime
    plan = _plan(snaps, secrets_ok, now=now)
    assert plan["snapshot"] == new


# ── evaluate_checks : verdict global ──

def test_evaluate_checks_tout_ok_est_pass():
    assert evaluate_checks({"restore_full": "ok", "counts": "ok"}) == "pass"


def test_evaluate_checks_skipped_ne_degrade_pas():
    """Checksum indisponible → étape skipped, PAS un échec (spec §8.1)."""
    checks = {"decrypt": "ok", "checksum_enc": "skipped", "checksum_pgdump": "skipped",
              "restore_full": "ok", "counts": "ok"}
    assert evaluate_checks(checks) == "pass"


def test_evaluate_checks_fail_artefact():
    checks = {"decrypt": "ok", "restore_full": "ok", "counts": "fail"}
    assert evaluate_checks(checks) == "fail"


def test_evaluate_checks_error_environnement_passe_devant_fail():
    """Environnement (error) prioritaire sur l'artefact (fail) — taxonomie
    distincte : docker injoignable ≠ dump cassé."""
    assert evaluate_checks({"restore_full": "fail", "docker": "error"}) == "error"


def test_row_counts_dvergents_produit_fail():
    """Counts attendus (dump coffre) ≠ post-replay → check fail → verdict
    fail (issue Hubctl#1 : un restore partiel ne doit jamais déclarer un
    succès silencieux)."""
    assert row_counts_check({"users": 3}, {"users": 3, "applications": 1}) == "ok"
    assert row_counts_check({"users": 3}, {"users": 2}) == "fail"
    # table attendue absente du replay = fail
    assert row_counts_check({"users": 3}, {}) == "fail"
    checks = {"counts_coffre": row_counts_check({"users": 3}, {"users": 2})}
    assert evaluate_checks(checks) == "fail"


# ── Marker JSON : contrat gelé ──

def test_marker_json_contrat_gele(tmp_path):
    report = new_report(date="2026-12-17T03:30:00+00:00")
    report["verdict"] = "pass"
    report["cause"] = None
    report["snapshot_id"] = "abc-123"
    report["steps"]["decrypt"] = {"status": "ok", "duration_s": 1.5}
    report["steps"]["checksum_enc"] = {"status": "skipped", "duration_s": None}
    report["db_full"] = {"tables": 12, "users": 3, "applications": 2}
    report["durations"] = {"total_s": 42.0, "decrypt": 1.5}
    p = tmp_path / "last_verify.json"
    write_marker(p, report)
    data = json.loads(p.read_text(encoding="utf-8"))
    assert set(data) == {"date", "verdict", "cause", "snapshot_id",
                         "steps", "db_full", "durations"}
    assert data["date"] == "2026-12-17T03:30:00+00:00"
    assert data["verdict"] == "pass"
    assert data["cause"] is None
    assert data["snapshot_id"] == "abc-123"
    assert data["steps"]["decrypt"] == {"status": "ok", "duration_s": 1.5}
    assert data["db_full"] == {"tables": 12, "users": 3, "applications": 2}
    assert data["durations"]["total_s"] == 42.0
    # mapping verdict→exit figé (taxonomie C4 : pass|skipped=0, fail=1, error=2)
    assert EXIT_CODES["pass"] == 0 and EXIT_CODES["skipped"] == 0
    assert EXIT_CODES["fail"] == 1 and EXIT_CODES["error"] == 2


def test_new_report_squelette_contrat(tmp_path):
    """new_report() pose exactement les clés du contrat (jamais de clé
    improvisée par l'orchestration)."""
    report = new_report()
    assert set(report) == {"date", "verdict", "cause", "snapshot_id",
                           "steps", "db_full", "durations"}
    assert report["verdict"] is None
    assert report["cause"] is None
    assert report["snapshot_id"] is None
    assert report["steps"] == {}
    assert report["db_full"] == {"tables": None, "users": None, "applications": None}


def test_write_marker_ecriture_atomique(tmp_path):
    """Un crash pendant l'écriture ne corrompt jamais le marker précédent
    (miroir pra_replicate._write_marker : tmp → os.replace)."""
    p = tmp_path / "last_verify.json"
    r1 = new_report(date="d1")
    r1["verdict"] = "pass"
    write_marker(p, r1)
    assert "d1" in p.read_text(encoding="utf-8")
    # réécriture : pas de .tmp orphelin, contenu remplacé
    r2 = new_report(date="d2")
    r2["verdict"] = "fail"
    write_marker(p, r2)
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["date"] == "d2" and data["verdict"] == "fail"
    assert not list(tmp_path.glob(".*tmp*"))


# ── parse_pg_restore_list ──

_TOC = """\
;
; Archive created at 2026-12-17 03:30:00
;
5; 1259 16456 TABLE public users hubadmin
6; 1259 16457 SEQUENCE public users_id_seq hubadmin
10; 1259 16460 TABLE public applications hubadmin
205; 0 16456 TABLE DATA public users hubadmin
210; 0 16460 TABLE DATA public applications hubadmin
4001; 2606 16499 CONSTRAINT public users users_pkey hubadmin
;
"""


def test_parse_pg_restore_list_tables():
    names = parse_pg_restore_list(_TOC)
    assert names == ["users", "applications"]


def test_parse_pg_restore_list_vide_ou_comments():
    assert parse_pg_restore_list("") == []
    assert parse_pg_restore_list(";\n; entete seul\n;\n") == []
    # contenu non TOC (binaire, autre format) → [] : l'appelant en déduit un fail
    assert parse_pg_restore_list("\x00\x01garbage") == []


def test_parse_pg_restore_list_contient_au_moins_les_tables_coffre():
    """Le check C4 : le TOC du dump full doit couvrir au moins les tables
    parsées du dump coffre (référence auto-actualisée, pas de liste en dur)."""
    vault_tables = ["users", "applications", "service_accounts",
                    "service_account_app_access", "app_settings",
                    "user_app_roles", "schema_migrations"]
    toc_lines = [f"{i}; 1259 16{i} TABLE public {t} hubadmin"
                 for i, t in enumerate(vault_tables)]
    toc_lines += [f"{i}; 0 16{i} TABLE DATA public {t} hubadmin"
                  for i, t in enumerate(vault_tables)]
    parsed = parse_pg_restore_list("\n".join(toc_lines))
    assert set(vault_tables).issubset(set(parsed))


# ── _db_snapshot_checksum : sanitisation + lecture SQL seule ──

def test_db_snapshot_checksum_id_invalide_ne_execunte_jamais_docker(monkeypatch):
    """L'id vient d'un NOM DE FICHIER : tout caractère hors
    [A-Za-z0-9._-]+ → None sans AUCUN appel docker (pas d'injection SQL)."""
    import subprocess as _sp
    calls: list = []
    monkeypatch.setattr(vault_verify.subprocess, "run",
                        lambda *a, **k: calls.append(a))
    assert vault_verify._db_snapshot_checksum("abc'; DROP TABLE hub_snapshots; --") is None
    assert vault_verify._db_snapshot_checksum("") is None
    assert vault_verify._db_snapshot_checksum(None) is None
    assert calls == []


def test_db_snapshot_checksum_lecture_sql_seule_hub_db(monkeypatch):
    import subprocess as _sp
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return _sp.CompletedProcess(cmd, 0, stdout="deadbeef\n", stderr="")

    monkeypatch.setattr(vault_verify.subprocess, "run", fake_run)
    assert vault_verify._db_snapshot_checksum("uuid-valide") == "deadbeef"
    cmd = seen["cmd"]
    assert cmd[:3] == ["docker", "exec", "hub-db"]  # lecture SQL SEULE (pattern pra_replicate)
    assert "-c" in cmd and any("SELECT checksum_sha256" in c for c in cmd)


def test_db_snapshot_checksum_db_ko_ou_ligne_absente(monkeypatch):
    """DB injoignable (rc≠0) / stdout vide → None : l'étape sera skipped,
    jamais un fail (taxonomie)."""
    import subprocess as _sp
    monkeypatch.setattr(vault_verify.subprocess, "run",
                        lambda cmd, **k: _sp.CompletedProcess(cmd, 1, stdout="", stderr="err"))
    assert vault_verify._db_snapshot_checksum("uuid") is None
    monkeypatch.setattr(vault_verify.subprocess, "run",
                        lambda cmd, **k: _sp.CompletedProcess(cmd, 0, stdout="", stderr=""))
    assert vault_verify._db_snapshot_checksum("uuid") is None


# ── pgdump_checksum_check : checksum du dump via le manifest snapshot ──

def test_pgdump_checksum_match_produit_ok():
    """Manifest snapshot avec checksums.pg_dump == sha256 du dump extrait
    → ok (producteur HUB_base ≥ 3.137.2 : checksum persisté à la création)."""
    manifest = {"version": "1.0", "checksums": {"pg_dump": "a" * 64}}
    assert pgdump_checksum_check(manifest, "a" * 64) == "ok"


def test_pgdump_checksum_mismatch_produit_fail():
    """Dump extrait ≠ manifest.checksums.pg_dump → fail (artefact corrompu),
    verdict global dégradé en fail (evaluate_checks, jamais un pass
    silencieux sur un dump altéré)."""
    manifest = {"version": "1.0", "checksums": {"pg_dump": "a" * 64}}
    status = pgdump_checksum_check(manifest, "b" * 64)
    assert status == "fail"
    assert evaluate_checks({"checksum_pgdump": status}) == "fail"


def test_pgdump_checksum_cle_absente_ou_manifest_absent_produit_skipped():
    """Snapshots anciens (pré-3.137.2, manifest {} ou sans la clé) et
    manifest absent du tar → skipped : checksum indisponible ≠ dump cassé
    (taxonomie — skipped ne dégrade jamais le verdict)."""
    assert pgdump_checksum_check({"version": "1.0", "checksums": {}}, "a" * 64) == "skipped"
    assert pgdump_checksum_check({"version": "1.0"}, "a" * 64) == "skipped"
    assert pgdump_checksum_check(None, "a" * 64) == "skipped"


# ── Nettoyage du workspace horodaté (fix review round 1) ──

def _fake_docker_env(monkeypatch):
    """Environnement docker simulé : utilisable, image ok — pour atteindre
    le corps du run (après création du workspace) sans docker réel."""
    monkeypatch.setattr(vault_verify, "_docker_usable", lambda: True)

    class _R:
        returncode = 0
        stdout = b""
        stderr = b""

    monkeypatch.setattr(vault_verify, "_docker", lambda *a, **k: _R())
    monkeypatch.setattr(vault_verify, "_db_snapshot_checksum", lambda sid: None)


def test_workspace_supprime_apres_run(tmp_path, monkeypatch, snaps, secrets_ok, vault_ok):
    """Fix review round 1 (Important) : le répertoire de travail horodaté
    est créé PENDANT le run et supprimé dans le finally — sinon accumulation
    de plusieurs Go par run hebdo sous PARC_ROOT (pgdump extrait jamais
    effacé), disque saturé silencieusement."""
    import shutil as _shutil
    now = time.time()
    _make_snapshot(snaps, age_s=3600, now=now)
    # Workspace SOUS le runtime dir (contrat du finally : il ne nettoie que
    # ce qui vit sous _runtime_dir("verify") — cf. garde C4-bis #3).
    work = tmp_path / "work"
    from hubctl_cli import hub_state
    monkeypatch.setattr(hub_state, "_runtime_dir",
                        lambda name, *a, **k: tmp_path if name == "verify" else tmp_path / name)
    seen = {}

    def fake_crypto(_root):
        seen["existed_pendant_run"] = work.exists()
        raise RuntimeError("boom simulé")

    # zstd simulé présent (contrat, pas la dépendance réelle) ; decrypt
    # simulé en échec : chemin le plus court APRÈS création du workspace.
    monkeypatch.setattr(vault_verify.shutil, "which",
                        lambda p: "/usr/bin/zstd" if p == "zstd" else _shutil.which(p))
    monkeypatch.setattr(vault_verify, "_load_snapshot_crypto", fake_crypto)
    _fake_docker_env(monkeypatch)

    report = vault_verify.verify_restoration(
        snapshots_dir=snaps, secrets_dir=secrets_ok,
        db_snapshot_id=None, workdir=work)
    assert report["verdict"] == "fail"
    assert seen["existed_pendant_run"] is True, \
        "le workspace doit être créé pendant le run (sinon le test ne prouve rien)"
    assert not work.exists(), "workspace horodaté non supprimé dans le finally"


def test_workspace_injecte_hors_runtime_dir_conserve(tmp_path, monkeypatch, snaps, secrets_ok, vault_ok):
    """C4-bis #3 : garde du finally — un workdir INJECTÉ hors du runtime
    dir n'est JAMAIS supprimé (au cas où un futur caller injecte un
    workdir ; la prod n'en injecte pas). Le nettoyage ne vise que ce qui
    vit sous ``_runtime_dir("verify")``."""
    import shutil as _shutil
    _make_snapshot(snaps, age_s=3600)
    base = tmp_path / "verify"          # runtime dir simulé : PAS le parent de work
    work = tmp_path / "injection-hors-runtime"
    work.mkdir()
    (work / "precieux.txt").write_text("à ne pas perdre")

    from hubctl_cli import hub_state
    monkeypatch.setattr(hub_state, "_runtime_dir",
                        lambda name, *a, **k: base if name == "verify" else tmp_path / name)

    def fake_crypto(_root):
        raise RuntimeError("boom simulé")

    monkeypatch.setattr(vault_verify.shutil, "which",
                        lambda p: "/usr/bin/zstd" if p == "zstd" else _shutil.which(p))
    monkeypatch.setattr(vault_verify, "_load_snapshot_crypto", fake_crypto)
    _fake_docker_env(monkeypatch)

    report = vault_verify.verify_restoration(
        snapshots_dir=snaps, secrets_dir=secrets_ok,
        db_snapshot_id=None, workdir=work)
    assert report["verdict"] == "fail"
    assert (work / "precieux.txt").read_text() == "à ne pas perdre", \
        "workdir injecté hors runtime dir supprimé par le finally"


def test_purge_stamps_anciens_bornee(tmp_path, monkeypatch):
    """Purge au démarrage : les workspaces des runs précédents (> 24 h)
    sont supprimés ; le stamp courant/récent et les entrées non
    conventionnelles sont intacts (miroir best-effort _remove_container)."""
    import datetime as _dt
    import os as _os
    base = tmp_path / "verify"
    base.mkdir()
    old = base / "20260101-030000"
    old.mkdir()
    (old / "postgres").mkdir()
    (old / "postgres" / "full_dump.pgdump").write_bytes(b"x" * 1024)
    _os.utime(old, (time.time() - 25 * 3600, time.time() - 25 * 3600))
    recent = base / _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    recent.mkdir()
    alien = base / "pas-un-stamp"
    alien.mkdir()

    from hubctl_cli import hub_state
    monkeypatch.setattr(hub_state, "_runtime_dir",
                        lambda name, *a, **k: base if name == "verify" else tmp_path / name)
    vault_verify._purge_old_workspaces()
    assert not old.exists(), "stamp > 24 h non purgé"
    assert recent.exists(), "stamp récent supprimé à tort"
    assert alien.exists(), "entrée non conventionnelle supprimée à tort"
    assert base.exists()


def _runtime_verify(monkeypatch, tmp_path, base):
    """La purge voit ``base`` comme runtime dir ``verify`` (pattern des
    tests de purge ci-dessus) ; ``base`` peut être un vrai dossier ou un
    objet duck-typé donnant l'ordre de parcours via ``iterdir()``."""
    from hubctl_cli import hub_state
    monkeypatch.setattr(hub_state, "_runtime_dir",
                        lambda name, *a, **k: base if name == "verify" else tmp_path / name)


def test_purge_espaces_debug_anciens_bornee(tmp_path, monkeypatch):
    """Espace de travail de débogage ``debug-<suffixe>`` (nommé hors de la
    convention ``\\d{8}-\\d{6}``) : même rétention que les stamps — ancien
    (> 24 h) purgé, récent (< 24 h) conservé. Seuls des DOSSIERS sont des
    espaces de travail : un fichier ``debug-*`` n'est pas touché."""
    base = tmp_path / "verify"
    base.mkdir()
    old = base / "debug-c4"
    (old / "postgres").mkdir(parents=True)
    (old / "postgres" / "full_dump.pgdump").write_bytes(b"x" * 1024)
    vieux = time.time() - 25 * 3600
    os.utime(old, (vieux, vieux))
    recent = base / "debug-en-cours"
    recent.mkdir()
    fraiche = time.time() - 23 * 3600          # juste sous la rétention
    os.utime(recent, (fraiche, fraiche))
    fichier = base / "debug-journal.log"
    fichier.write_text("trace")

    _runtime_verify(monkeypatch, tmp_path, base)
    vault_verify._purge_old_workspaces()
    assert not old.exists(), "espace debug-* > 24 h non purgé"
    assert recent.exists(), "espace debug-* récent supprimé à tort"
    assert fichier.exists(), \
        "fichier debug-* supprimé à tort (la purge ne vise que des dossiers)"
    assert base.exists()


def test_purge_espace_debug_illisible_ne_bloque_pas_la_purge(tmp_path, monkeypatch):
    """Même comportement sur erreur que les stamps (best-effort, miroir
    ``_remove_container``) : une erreur d'exploration sur un espace
    ``debug-*`` — ici un dossier disparu entre ``iterdir()`` et
    ``stat()`` — n'est jamais fatale et n'arrête pas la purge des autres
    entrées."""
    casse = tmp_path / "verify" / "debug-casse"
    casse.mkdir(parents=True)
    old = tmp_path / "verify" / "20260101-030000"
    old.mkdir()
    vieux = time.time() - 25 * 3600
    os.utime(casse, (vieux, vieux))
    os.utime(old, (vieux, vieux))

    # Parcours déterministe : l'entrée cassée AVANT le stamp, sinon le test
    # ne prouverait rien (le stamp serait purgé avant que l'erreur survienne).
    parcours = [casse, old]

    class _Runtime:
        def iterdir(self):
            return iter(parcours)

    _runtime_verify(monkeypatch, tmp_path, _Runtime())
    vrai_stat = Path.stat

    def stat_vole(self, *args, **kwargs):
        if self.name == "debug-casse":
            raise FileNotFoundError(2, "No such file or directory (simulé)")
        return vrai_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat_vole)

    vault_verify._purge_old_workspaces()  # ne lève jamais

    assert not old.exists(), \
        "une erreur sur un espace debug-* a bloqué la purge des stamps"
    monkeypatch.undo()
    assert casse.exists(), "espace debug-* illisible supprimé à tort"


def test_run_purge_les_stamps_anciens_au_demarrage(tmp_path, monkeypatch, snaps, secrets_ok, vault_ok):
    """verify_restoration déclenche la purge au début du run (chemin par
    défaut, workspace non injecté)."""
    import shutil as _shutil
    now = time.time()
    _make_snapshot(snaps, age_s=3600, now=now)
    calls: list = []
    monkeypatch.setattr(vault_verify, "_purge_old_workspaces",
                        lambda *a, **k: calls.append(1))

    def fake_crypto(_root):
        raise RuntimeError("boom simulé")

    monkeypatch.setattr(vault_verify.shutil, "which",
                        lambda p: "/usr/bin/zstd" if p == "zstd" else _shutil.which(p))
    monkeypatch.setattr(vault_verify, "_load_snapshot_crypto", fake_crypto)
    _fake_docker_env(monkeypatch)

    report = vault_verify.verify_restoration(
        snapshots_dir=snaps, secrets_dir=secrets_ok, db_snapshot_id=None)
    assert report["verdict"] == "fail"
    assert calls, "la purge des anciens stamps n'a pas été déclenchée"


def test_purge_avant_le_precheck_disque(tmp_path, monkeypatch, snaps, secrets_ok, vault_ok):
    """C4-bis #1 : un disque saturé PAR les restes de runs précédents ne
    ferme pas le chemin de récupération — la purge passe AVANT le
    pré-check disque de build_verify_plan (3× la taille du .enc) ; sinon
    error/disk retourne avant d'avoir purgé et chaque run suivant hérite
    du même disque saturé, à jamais."""
    import shutil as _shutil
    import types as _types

    base = tmp_path / "verify"
    base.mkdir()
    leftover = base / "20260101-030000"
    leftover.mkdir()
    (leftover / "postgres").mkdir()
    (leftover / "postgres" / "full_dump.pgdump").write_bytes(b"x" * 1024)
    old = time.time() - 25 * 3600
    os.utime(leftover, (old, old))

    from hubctl_cli import hub_state
    monkeypatch.setattr(hub_state, "_runtime_dir",
                        lambda name, *a, **k: base if name == "verify" else tmp_path / name)
    # Disque saturé (libre = 0, quel que soit le vrai disque) : le pré-check
    # 3× court-circuite en error/disk — APRÈS être passé par la purge.
    usage = _types.SimpleNamespace(total=1, used=1, free=0)
    monkeypatch.setattr(vault_verify.shutil, "disk_usage", lambda _p: usage)

    _make_snapshot(snaps, age_s=3600)
    report = vault_verify.verify_restoration(
        snapshots_dir=snaps, secrets_dir=secrets_ok, db_snapshot_id=None)
    assert report["verdict"] == "error"
    assert report["cause"] == "disk"
    assert not leftover.exists(), \
        "restes > 24 h non purgés : error/disk retourne AVANT la purge " \
        "(chemin de récupération fermé)"
