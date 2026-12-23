# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Test automatisé de restaurabilité des sauvegardes (chantier C4).

Vérifie, dans un conteneur postgres éphémère (JAMAIS hub-db), que les deux
artefacts de sauvegarde sont restorables :

- le **snapshot full** (``snapshot_<id>.tar.zst.enc``) : déchiffrement,
  extraction zstd/tar, ``pg_restore --clean --if-exists --no-owner --no-acl``
  dans ``db_full``, puis seuils (tables ≥ 7, users ≥ 1 — applications
  informationnel) ;
- le **dump du coffre** (``hub_dump.sql``, data-only --inserts) : replay
  schéma-seul puis data-only avec ``ON_ERROR_STOP=1`` dans ``db_coffre``,
  puis row counts == ``_dump_row_counts``.

Taxonomie figée (plan C4, Global Constraints) :
- ``pass``   → exit 0 : la chaîne complète est restorable ;
- ``fail``   → exit 1 : problème d'artefact (clé absente, dump non parsable,
  replay cassé, counts divergents) ;
- ``error``  → exit 2 : problème d'environnement (docker injoignable,
  disque insuffisant, timeout) ;
- ``skipped``→ exit 0 : snapshot en cours d'écriture (< TOKEN_MARGIN_S).

Pré-checks : disque libre sous PARC_ROOT ≥ 3× taille du ``.enc`` ; workspace
temporaire sous PARC_ROOT (jamais /tmp : PrivateTmp du gabarit systemd
rendrait les binds docker invisibles au dockerd) ; nettoyage garanti
(``--rm`` + ``finally``, même sur timeout).

Ce module est séparé en deux couches : le **cœur pur** (plan, verdict,
marker, parse du TOC — testable sans docker ni réseau) et l'**orchestration**
(déchiffrement, conteneur éphémère, CLI — tâche 2).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from hubctl_cli import hub_state
from hubctl_cli.vault_manager import _dump_row_counts, _dump_tables

# ── Constantes figées (taxonomie C4 — NE PAS improviser) ──

VERDICTS = ("pass", "fail", "error", "skipped")
EXIT_CODES = {"pass": 0, "skipped": 0, "fail": 1, "error": 2}

#: Garde fraîcheur : un snapshot modifié il y a moins de 120 s est peut-être
#: encore en cours d'écriture par le cron → verdict ``skipped`` (jamais un
#: fail sur déchiffrement tronqué). Écart arbitré au « suivre pra_replicate
#: l.71-82 exactement » (plan C4, Global Constraints).
TOKEN_MARGIN_S = 120

#: Budget par défaut (snapshot réel ≈ 3,5 Go chiffrés).
DEFAULT_TIMEOUT_S = 1800

#: Disque libre requis sous PARC_ROOT : 3× la taille du .enc.
DISK_FACTOR = 3

SNAPSHOT_GLOB = "snapshot_*.tar.zst.enc"
VAULT_DUMP_RELPATH = "HUB_base/backup/hub_dump.sql"
MARKER_FILENAME = "last_verify.json"

# Conteneur éphémère dédié — hub-db n'est JAMAIS ciblé par ce module
# (seule exception, en lecture SQL seule : le checksum hub_snapshots).
# Image 17-alpine (fix premier run réel 17/12/2026) : hub-api produit des
# archives pg_dump en FORMAT 1.16 (client 17, Debian trixie) ; un
# pg_restore 16 (format ≤ 1.15) ne sait pas les lire (« unsupported
# version ») — si le client hub-api repasse à 18 un jour, cette constante
# doit suivre le client qui PRODUIT les dumps.
VERIFY_CONTAINER = "hub-verify-db"
VERIFY_NETWORK = "hub-verify-net"
VERIFY_IMAGE = "postgres:17-alpine"

#: Seuils durs db_full : tables ≥ 7 (les 7 tables du dump coffre) et
#: users ≥ 1 (un hub sans user = restore cassé). applications = informationnel.
MIN_TABLES = 7
MIN_USERS = 1


# ══════════════════════════════════════════════════════════════════
#  CŒUR PUR — plan, verdict, marker, parse (aucun docker, aucun réseau)
# ══════════════════════════════════════════════════════════════════


def snapshot_id_from(filename: str) -> str:
    """'snapshot_<uuid>.tar.zst.enc' → '<uuid>' (miroir pra_restore)."""
    return filename[len("snapshot_"):-len(".tar.zst.enc")]


def resolve_latest_snapshot(snapshots_dir: Path,
                            db_snapshot_id: str | None = None) -> Path | None:
    """Dernier snapshot : l'id ``hub_snapshots`` fait foi (le mtime des
    fichiers peut être trompeur — copies, montages, restaurations, observé
    en réel), fallback mtime si la ligne manque ou le fichier a été purgé.
    Miroir de ``pra_replicate.latest_snapshot`` sans l'appel docker : l'id
    est résolu par l'orchestration (lecture SQL seule) et injecté ici."""
    d = Path(snapshots_dir)
    if not d.is_dir():
        return None
    if db_snapshot_id:
        cand = d / f"snapshot_{db_snapshot_id}.tar.zst.enc"
        if cand.exists():
            return cand
        # Ligne en base mais fichier absent (purge hub locale) → mtime.
    snaps = sorted(d.glob(SNAPSHOT_GLOB), key=lambda p: p.stat().st_mtime, reverse=True)
    return snaps[0] if snaps else None


def _snapshot_key_candidates(secrets_dir: Path) -> list[Path]:
    """Clés privées candidates au déchiffrement du snapshot, dans l'ordre
    d'essai (miroir de ``snapshot_crypto.list_candidate_private_keys`` :
    clé backup dédiée, puis trousseau ``jwt_keys/``, puis JWT legacy)."""
    base = Path(secrets_dir)
    candidates = [base / "backup_private_key.pem"]
    keyring = base / "jwt_keys"
    if keyring.is_dir():
        candidates.extend(sorted(keyring.glob("*.pem")))
    candidates.append(base / "jwt_private_key.pem")
    return candidates


def build_verify_plan(*,
                      parc_root: Path | None = None,
                      snapshots_dir: Path | None = None,
                      secrets_dir: Path | None = None,
                      db_snapshot_id: str | None = None,
                      free_space: int | None = None,
                      now: float | None = None,
                      vault_file: Path | None = None,
                      ) -> dict:
    """Plan de vérification : résolution du dernier snapshot, garde
    fraîcheur, pré-check disque, pré-checks artefacts.

    Retourne un dict plan ; ``plan["verdict"]`` non None = court-circuit
    (la chaîne ne s'exécute pas) : ``skipped`` (écriture en cours),
    ``error`` (disque), ``fail`` (artefact manquant). ``None`` = la chaîne
    complète s'exécute.

    Paramètres injectables pour les tests (défauts : chemins hub_state et
    ``shutil.disk_usage``) — aucun docker, aucun réseau ici : l'id en base
    est résolu par l'orchestration (lecture SQL seule) et passé en
    ``db_snapshot_id``.
    """
    now = time.time() if now is None else now
    root = Path(parc_root) if parc_root is not None else hub_state.PARC_ROOT
    snaps = Path(snapshots_dir) if snapshots_dir is not None \
        else hub_state.HUB_DIR / "storage" / "snapshots"
    secrets = Path(secrets_dir) if secrets_dir is not None else hub_state.HUB_DIR / "secrets"
    vfile = Path(vault_file) if vault_file is not None else hub_state.vault_path()

    snap = resolve_latest_snapshot(snaps, db_snapshot_id)
    plan: dict = {
        "snapshot": snap,
        "snapshot_id": snapshot_id_from(snap.name) if snap else None,
        "enc_size": snap.stat().st_size if snap else None,
        "age_s": (now - snap.stat().st_mtime) if snap else None,
        "fresh": bool(snap and (now - snap.stat().st_mtime) < TOKEN_MARGIN_S),
        "disk_free": None,
        "disk_required": None,
        "disk_ok": None,
        "artefacts": {},
        "missing_artefacts": [],
        "verdict": None,
        "cause": None,
    }

    if snap is not None:
        # ── Garde fraîcheur (< 120 s → skipped) : le cron snapshot écrit
        # peut-être encore le fichier ; un déchiffrement maintenant lirait
        # un .enc tronqué. On diffère, verdict skipped (exit 0).
        if plan["fresh"]:
            plan["verdict"] = "skipped"
            plan["cause"] = "écriture en cours"
            return plan

        # ── Pré-check disque : libre sous PARC_ROOT ≥ 3× taille du .enc —
        # sinon error/disk distinct, jamais un crash ambigu en pleine nuit.
        enc_size = plan["enc_size"] or 0
        if free_space is None:
            try:
                free_space = shutil.disk_usage(root).free
            except OSError:
                free_space = 0
        required = DISK_FACTOR * enc_size
        plan["disk_free"] = int(free_space)
        plan["disk_required"] = int(required)
        plan["disk_ok"] = free_space >= required
        if not plan["disk_ok"]:
            plan["verdict"] = "error"
            plan["cause"] = "disk"
            return plan

    # ── Pré-checks artefacts (clés + fichiers) : absent = fail (exit 1) —
    # la chaîne de restauration est cassée, pas l'environnement.
    vault_key = vfile.with_suffix(".key")  # parc.vault.enc → parc.vault.key
    artefacts = {
        "snapshot": snap is not None,
        "vault": vfile.exists(),
        "vault_key": vault_key.exists(),
        "snapshot_key": any(p.exists() for p in _snapshot_key_candidates(secrets)),
    }
    plan["artefacts"] = artefacts
    plan["missing_artefacts"] = sorted(k for k, ok in artefacts.items() if not ok)
    if not all(artefacts.values()):
        plan["verdict"] = "fail"
        plan["cause"] = "artefact"
    return plan


def evaluate_checks(checks: dict[str, str]) -> str:
    """Verdict global à partir des checks individuels.

    Chaque check : ``ok`` | ``skipped`` | ``fail`` | ``error``.
    - ``error`` (environnement) l'emporte sur ``fail`` (artefact) : la
      taxonomie distingue « docker injoignable » d'un « dump cassé » ;
    - ``skipped`` (checksum indisponible, pgdump non persisté…) est neutre :
      il ne dégrade jamais le verdict ;
    - sinon ``pass``.
    """
    statuses = set(checks.values())
    if "error" in statuses:
        return "error"
    if "fail" in statuses:
        return "fail"
    return "pass"


def row_counts_check(expected: dict[str, int], actual: dict[str, int]) -> str:
    """Compare les counts attendus (parsés du dump coffre) aux counts
    post-replay : ``ok`` si chaque table attendue a exactement le count
    attendu, ``fail`` sinon (table absente du replay incluse)."""
    for table, count in expected.items():
        if actual.get(table) != count:
            return "fail"
    return "ok"


def pgdump_checksum_check(manifest: dict | None, digest: str | None) -> str:
    """Checksum du pgdump via le manifest du snapshot (producteur HUB_base
    ≥ 3.137.2 : ``checksums.pg_dump`` = sha256 du ``postgres/full_dump.pgdump``,
    persisté dans le ``manifest.json`` à la racine du tar).

    - match → ``ok`` ; mismatch → ``fail`` (artefact corrompu) ;
    - manifest absent / clé absente (snapshots anciens, pré-3.137.2) /
      digest indisponible → ``skipped`` (checksum indisponible ≠ dump
      cassé, cf. taxonomie)."""
    expected = None
    if isinstance(manifest, dict):
        checksums = manifest.get("checksums")
        if isinstance(checksums, dict):
            expected = checksums.get("pg_dump")
    if not expected or digest is None:
        return "skipped"
    return "ok" if digest == expected else "fail"


def new_report(*, date: str | None = None) -> dict:
    """Squelette du rapport marker — contrat JSON gelé (plan C4) :
    ``{date, verdict, cause, snapshot_id, steps, db_full, durations}``."""
    return {
        "date": date or datetime.now(timezone.utc).isoformat(),
        "verdict": None,
        "cause": None,
        "snapshot_id": None,
        "steps": {},      # {nom: {"status": "ok"|"skipped"|"fail", "duration_s": float|None}}
        "db_full": {"tables": None, "users": None, "applications": None},
        "durations": {},  # durées réelles pour recalibrer --timeout (premier run)
    }


def write_marker(path: Path, report: dict) -> None:
    """Écrit le marker JSON (contrat gelé) de façon atomique — un crash
    pendant l'écriture ne corrompt jamais le marker précédent (miroir
    ``pra_replicate._write_marker`` : tmp → ``os.replace``). Aucune valeur
    de clé/passphrase ne transite dans le marker (rapport uniquement)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(json.dumps(report, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def parse_pg_restore_list(text: str) -> list[str]:
    """Tables d'une sortie ``pg_restore --list`` (TOC), dans l'ordre du
    dump. Format pg 14+ (schéma qualifié) :
    ``<id>; <oid> <oid> TABLE <schéma> <nom> <owner>`` et
    ``<id>; <oid> <oid> TABLE DATA <schéma> <nom> <owner>`` — le nom est
    l'avant-dernier champ. Commentaires (``;`` seul) et autres types
    (SEQUENCE, CONSTRAINT, FK, INDEX…) ignorés. Vide si non parsable
    (binaire, autre format) — l'appelant en déduit un fail."""
    names: list[str] = []
    for line in text.splitlines():
        if ";" not in line:
            continue
        fields = line.split(";", 1)[1].split()
        if len(fields) >= 5 and fields[2] == "TABLE":
            # "TABLE public users postgres" / "TABLE DATA public users postgres"
            name = fields[-2]
            if name and name not in names:
                names.append(name)
    return names


def marker_path(parc_root: Path | None = None, pkg_dir: Path | None = None) -> Path:
    """Chemin du marker ``last_verify.json`` (dossier du coffre — même
    résolution runtime que vault/backups/recovery, sous PARC_ROOT)."""
    return hub_state.vault_dir(parc_root, pkg_dir) / MARKER_FILENAME


# ══════════════════════════════════════════════════════════════════
#  ORCHESTRATION (tâche 2) — déchiffrement, conteneur éphémère, CLI
# ══════════════════════════════════════════════════════════════════

_AUTO = object()  # sentinelle : résoudre l'id snapshot via la DB (pra_replicate)

_PG_IMAGE_TIMEOUT = 60     # attente initiale : entrypoint postgres alpine
_DOCKER_ADMIN_TIMEOUT = 30  # rm/network/run : admin docker, hors budget pg


def _load_snapshot_crypto(parc_root: Path):
    """Charge ``HUB_base/hub/app/snapshot_crypto.py`` via importlib : le
    module est autonome (aucune dépendance à la DB ni au reste de l'app,
    cf. son en-tête) — hubctl reste un paquet séparé sans copier la crypto.
    ``cryptography`` est déjà une dépendance hubctl."""
    import importlib.util
    path = Path(parc_root) / "HUB_base" / "hub" / "app" / "snapshot_crypto.py"
    if not path.exists():
        raise FileNotFoundError(f"snapshot_crypto introuvable : {path}")
    spec = importlib.util.spec_from_file_location("hub_snapshot_crypto", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _db_snapshot_checksum(snapshot_id: str | None) -> str | None:
    """Checksum au repos du snapshot depuis ``hub_snapshots.checksum_sha256``
    (LECTURE SQL SEULE sur hub-db via docker exec psql, pattern
    pra_replicate — hub-db n'est JAMAIS touché autrement par ce module).
    None si DB injoignable, ligne absente ou checksum null → étape skipped
    (pas un échec, cf. taxonomie)."""
    if not snapshot_id or not re.fullmatch(r"[A-Za-z0-9._-]+", snapshot_id):
        return None
    try:
        r = subprocess.run(
            ["docker", "exec", "hub-db", "psql", "-U", "hubadmin", "-d", "hub_auth",
             "-t", "-A", "-c",
             f"SELECT checksum_sha256 FROM hub_snapshots WHERE snapshot_id = '{snapshot_id}'"],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


class _Environment(Exception):
    """Problème d'environnement (docker, timeout, image) → verdict error,
    distinct d'un problème d'artefact (fail)."""

    def __init__(self, cause: str):
        super().__init__(cause)
        self.cause = cause


def _docker(*args, timeout: int = _DOCKER_ADMIN_TIMEOUT,
            input_bytes: bytes | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["docker", *args], capture_output=True,
                              timeout=timeout, input=input_bytes)
    except subprocess.TimeoutExpired as e:
        raise _Environment("timeout") from e
    except (OSError, subprocess.SubprocessError) as e:
        raise _Environment("docker") from e


def _docker_usable() -> bool:
    try:
        return subprocess.run(["docker", "info"], capture_output=True,
                              timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _container_running() -> bool:
    try:
        r = subprocess.run(["docker", "ps", "-a", "--filter",
                            f"name=^{VERIFY_CONTAINER}$", "-q"],
                           capture_output=True, timeout=15)
        return bool(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def _remove_container() -> None:
    """Tue le conteneur éphémère dans TOUS les cas (--rm + trap) : un
    conteneur qui survit à un timeout/crash fuite à 03:30 dimanche
    (review Focus 1). Best-effort : déjà parti → ignorer."""
    try:
        subprocess.run(["docker", "rm", "-f", VERIFY_CONTAINER],
                       capture_output=True, timeout=_DOCKER_ADMIN_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        pass


_WORKSPACE_STAMP_RE = re.compile(r"\d{8}-\d{6}")
_WORKSPACE_DEBUG_PREFIX = "debug-"  # espace de travail de débogage manuel (ex. debug-c4)
_PURGE_AGE_S = 24 * 3600  # stamps de plus de 24 h : restes de runs passés


def _purge_old_workspaces(max_age_s: int = _PURGE_AGE_S) -> None:
    """Purge les workspaces des runs précédents (> 24 h) — stamps horodatés
    et espaces de débogage ``debug-*``, même rétention — chaque run crée un
    répertoire de plusieurs Go (pgdump extrait ≈ taille du snapshot) : sans
    purge, accumulation NON BORNÉE sous PARC_ROOT, disque saturé
    silencieusement et pré-check 3× en error/disk permanent (fix review
    round 1). Best-effort, miroir ``_remove_container`` : jamais fatal ;
    les entrées non conventionnelles ne sont pas touchées."""
    base = hub_state._runtime_dir("verify")
    try:
        entries = list(base.iterdir())
    except OSError:
        return
    cutoff = time.time() - max_age_s
    for entry in entries:
        try:
            if not entry.is_dir() or not (
                    _WORKSPACE_STAMP_RE.fullmatch(entry.name)
                    or entry.name.startswith(_WORKSPACE_DEBUG_PREFIX)):
                continue
            if entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _step_timeout(payload_len: int, remaining_s: int) -> int:
    """Timeout d'une étape : proportionnel au volume (pattern
    ``vault_manager._replay_timeout`` : plancher 30 s pour les petits
    dumps, ~20 Ko/s conservateur), borné par le budget global restant."""
    proportional = max(30, payload_len // 20_000)
    return max(1, min(remaining_s, proportional))


def verify_restoration(timeout_s: int = DEFAULT_TIMEOUT_S,
                       keep_on_failure: bool = False, *,
                       parc_root: Path | None = None,
                       snapshots_dir: Path | None = None,
                       secrets_dir: Path | None = None,
                       vault_file: Path | None = None,
                       db_snapshot_id=_AUTO,
                       workdir: Path | None = None,
                       on_log: Callable[[str], None] | None = None) -> dict:
    """Test complet de restaurabilité (snapshot full + dump coffre) dans un
    conteneur postgres éphémère — JAMAIS hub-db (réseau dédié, --rm).

    Retourne le rapport marker (contrat JSON gelé) ; exit code =
    ``EXIT_CODES[report["verdict"]]``. ``--keep-on-failure`` conserve le
    conteneur + ses logs pour debug post-mortem (le run suivant le purge).

    Paramètres injectables (tests) ; en CLI réel, ``db_snapshot_id=_AUTO``
    résout l'id via lecture SQL seule (pattern pra_replicate).
    """
    log = on_log or (lambda _m: None)
    t0 = time.monotonic()
    deadline = t0 + max(1, int(timeout_s))

    def remaining() -> int:
        return max(1, int(deadline - time.monotonic()))

    report = new_report()
    checks: dict[str, str] = {}
    steps, durations = report["steps"], report["durations"]

    def record(name: str, status: str, dur: float | None = None) -> None:
        # Statuts du contrat marker : ok | skipped | fail (l'environnement
        # cassé s'exprime via verdict=error + cause, jamais un statut improvisé).
        steps[name] = {"status": status,
                       "duration_s": None if dur is None else round(dur, 3)}
        if dur is not None:
            durations[name] = round(dur, 3)
        checks[name] = status

    def finalize(verdict: str, cause: str | None) -> dict:
        report["verdict"], report["cause"] = verdict, cause
        durations["total_s"] = round(time.monotonic() - t0, 3)
        try:
            write_marker(marker_path(), report)
        except OSError as e:
            log(f"[verify] ⚠ marker non écrit : {e}")
        log(f"[verify] verdict {verdict.upper()} (exit {EXIT_CODES[verdict]})"
            + (f" — {cause}" if cause else ""))
        return report

    # ── Purge des restes de runs précédents AVANT le plan (C4-bis) : si le
    # disque est saturé par ces restes, le pré-check 3× de build_verify_plan
    # retournerait error/disk AVANT la purge — chemin de récupération fermé
    # (chaque run suivant hériterait du même disque saturé). Best-effort,
    # uniquement sur le chemin par défaut : un workdir injecté (tests /
    # usage avancé) ne déclenche pas de nettoyage du runtime dir.
    if workdir is None:
        _purge_old_workspaces()

    # ── (a) Résolution du dernier snapshot + pré-checks (cœur pur) ──
    if db_snapshot_id is _AUTO:
        try:
            from hubctl_cli import pra_replicate  # lecture SQL seule (hub-db)
            db_snapshot_id = pra_replicate._db_latest_snapshot_id()
        except Exception:
            db_snapshot_id = None
    plan = build_verify_plan(parc_root=parc_root, snapshots_dir=snapshots_dir,
                             secrets_dir=secrets_dir, db_snapshot_id=db_snapshot_id,
                             vault_file=vault_file)
    report["snapshot_id"] = plan["snapshot_id"]
    if plan["verdict"]:
        log(f"[verify] {plan['verdict']} : {plan['cause']}")
        return finalize(plan["verdict"], plan["cause"])
    snap: Path = plan["snapshot"]
    enc = snap
    log(f"[verify] snapshot: {snap.name} ({plan['enc_size']} o, "
        f"{plan['age_s']:.0f} s)")

    # ── (b) Environnement ──
    if not _docker_usable():
        return finalize("error", "docker")
    if shutil.which("zstd") is None:
        return finalize("error", "zstd")
    if _docker("image", "inspect", VERIFY_IMAGE,
               timeout=_DOCKER_ADMIN_TIMEOUT).returncode != 0:
        return finalize("error", "image")
    root = Path(parc_root) if parc_root is not None else hub_state.PARC_ROOT
    if workdir is not None:
        work = Path(workdir)
    else:
        # Workspace sous PARC_ROOT, JAMAIS /tmp : PrivateTmp du gabarit
        # systemd rendrait les binds invisibles au dockerd (spec C4). Les
        # restes de runs précédents (> 24 h) sont déjà partis à la poubelle
        # plus haut, AVANT le pré-check disque (3× la taille du .enc).
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        work = hub_state._runtime_dir("verify") / stamp
    try:
        work.mkdir(parents=True, exist_ok=True)
    except OSError:
        return finalize("error", "disk")

    try:
        # ── (c) Checksum au repos du .enc (AVANT tout travail lourd) ──
        t = time.monotonic()
        digest = _sha256_file(enc)
        expected = _db_snapshot_checksum(plan["snapshot_id"])
        if expected is None:
            record("checksum_enc", "skipped", time.monotonic() - t)
            log("[verify] checksum .enc : référence indisponible (hub-db "
                "injoignable ou ligne absente) — étape skipped")
        elif digest != expected:
            record("checksum_enc", "fail", time.monotonic() - t)
            log("[verify] checksum .enc ≠ hub_snapshots.checksum_sha256")
        else:
            record("checksum_enc", "ok", time.monotonic() - t)
        # Checksum du pgdump : vérifié APRÈS extraction (étape e-bis) —
        # le checksum vit dans le manifest.json du tar (HUB_base ≥ 3.137.2).

        # ── (d) Déchiffrement du snapshot (module réel HUB_base) ──
        t = time.monotonic()
        tar_zst = work / "snapshot.tar.zst"
        try:
            crypto = _load_snapshot_crypto(root)
            crypto.decrypt_snapshot_to_file(
                enc, tar_zst, secrets_dir=secrets_dir)
        except FileNotFoundError as e:
            record("decrypt", "fail", time.monotonic() - t)
            return finalize("error", "installation")
        except Exception as e:
            # SnapshotDecryptError (clé absente / .enc corrompu) → artefact.
            record("decrypt", "fail", time.monotonic() - t)
            log(f"[verify] déchiffrement impossible ({type(e).__name__})")
            return finalize("fail", "artefact")
        record("decrypt", "ok", time.monotonic() - t)

        # ── (e) Extraction zstd (system-first /usr/bin/zstd) + tar ──
        t = time.monotonic()
        tar_path = work / "snapshot.tar"
        try:
            r = subprocess.run(["zstd", "-q", "-d", "-f", str(tar_zst),
                                "-o", str(tar_path)],
                               capture_output=True, timeout=remaining())
        except subprocess.TimeoutExpired:
            record("extract", "fail", time.monotonic() - t)
            return finalize("error", "timeout")
        except OSError:
            record("extract", "fail", time.monotonic() - t)
            return finalize("error", "zstd")
        if r.returncode != 0:
            record("extract", "fail", time.monotonic() - t)
            return finalize("fail", "artefact")  # .enc tronqué/corrompu
        tar_zst.unlink(missing_ok=True)  # pic disque : enc + tar (≤ 3× .enc)
        import tarfile
        try:
            with tarfile.open(tar_path, "r:") as tar:
                # Archive produite par notre snapshot engine (de confiance)
                # → filter 'tar', miroir restore_snapshot.py.
                tar.extractall(work, filter="tar")
        except (tarfile.TarError, OSError):
            record("extract", "fail", time.monotonic() - t)
            return finalize("fail", "artefact")
        tar_path.unlink(missing_ok=True)
        pgdump = work / "postgres" / "full_dump.pgdump"
        if not pgdump.exists():
            record("extract", "fail", time.monotonic() - t)
            log("[verify] tar sans postgres/full_dump.pgdump")
            return finalize("fail", "artefact")
        record("extract", "ok", time.monotonic() - t)

        # ── (e-bis) Checksum du pgdump via le manifest du tar (producteur
        # HUB_base ≥ 3.137.2 : ``checksums.pg_dump`` persisté à la création ;
        # snapshots anciens → manifest sans la clé → skipped). Mismatch →
        # fail (artefact corrompu, verdict dégradé). JAMAIS bloquant :
        # toute erreur de lecture (manifest illisible, dump absent) →
        # skipped + warning, jamais de crash du run.
        t = time.monotonic()
        try:
            manifest_path = work / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8")) \
                if manifest_path.exists() else None
            status = pgdump_checksum_check(manifest, _sha256_file(pgdump))
        except (OSError, ValueError):
            status = "skipped"
            log("[verify] ⚠ manifest/checksum illisible — "
                "checksum pgdump non vérifié (étape skipped)")
        record("checksum_pgdump", status, time.monotonic() - t)
        if status == "fail":
            log("[verify] checksum pgdump ≠ manifest.checksums.pg_dump")
            return finalize("fail", "artefact")

        # ── (f) Dump du coffre : déverrouillage + parse (pur vault_manager) ──
        t = time.monotonic()
        from hubctl_cli.coffre import Vault
        vfile = Path(vault_file) if vault_file is not None else hub_state.vault_path()
        vault = Vault(vfile)
        if not vault.unlock_stored():
            record("dump_coffre_parse", "fail", time.monotonic() - t)
            log("[verify] coffre indéchiffrable (clé locale absente/invalide)")
            return finalize("fail", "artefact")
        sql = vault.get_file(VAULT_DUMP_RELPATH)
        if not sql:
            record("dump_coffre_parse", "fail", time.monotonic() - t)
            log(f"[verify] dump coffre absent ({VAULT_DUMP_RELPATH})")
            return finalize("fail", "artefact")
        vault_tables = _dump_tables(sql)
        expected_counts = _dump_row_counts(sql)
        if not vault_tables:
            record("dump_coffre_parse", "fail", time.monotonic() - t)
            log("[verify] dump coffre non parsable (pas un pg_dump --inserts)")
            return finalize("fail", "artefact")
        record("dump_coffre_parse", "ok", time.monotonic() - t)

        # ── (g) Conteneur éphémère (--rm, réseau dédié, JAMAIS hub-db) ──
        t = time.monotonic()
        _remove_container()  # reste d'un run précédent (keep-on-failure)
        if _docker("network", "inspect", VERIFY_NETWORK).returncode != 0:
            _docker("network", "create", VERIFY_NETWORK)
        run = _docker("run", "-d", "--rm", "--name", VERIFY_CONTAINER,
                      "--network", VERIFY_NETWORK,
                      "-v", f"{work.resolve()}:/verify:ro",
                      "-e", "POSTGRES_HOST_AUTH_METHOD=trust", VERIFY_IMAGE,
                      timeout=remaining())
        if run.returncode != 0:
            record("container", "fail", time.monotonic() - t)
            log(f"[verify] docker run en échec : "
                f"{run.stderr.decode(errors='replace')[:200]}")
            return finalize("error", "docker")

        def pg(*args, exec_timeout: int | None = None,
               input_bytes: bytes | None = None) -> subprocess.CompletedProcess:
            # -i requis dès qu'on écrit sur stdin (sinon psql lit EOF
            # immédiatement : replay silencieusement VIDE — miroir
            # vault_manager._restore_db qui utilise docker exec -i).
            prefix = ("exec", "-i", VERIFY_CONTAINER) if input_bytes is not None \
                else ("exec", VERIFY_CONTAINER)
            return _docker(*prefix, *args,
                           timeout=exec_timeout or remaining(),
                           input_bytes=input_bytes)

        ready = False
        # Prêt = une vraie requête psql passe DEUX FOIS à ~2 s d'écart :
        # un simple SELECT (comme pg_isready) peut répondre pendant le
        # serveur temporaire de l'entrypoint postgres (race constatée,
        # notamment machine chargée), qui s'arrête juste avant le démarrage
        # du serveur final.
        wait_deadline = min(deadline, time.monotonic() + _PG_IMAGE_TIMEOUT)

        def _pg_answers() -> bool:
            r = pg("psql", "-U", "postgres", "-d", "postgres",
                   "-t", "-A", "-c", "SELECT 1")
            return r.returncode == 0 \
                and r.stdout.decode(errors="replace").strip() == "1"

        while time.monotonic() < wait_deadline:
            if _pg_answers():
                time.sleep(2)
                if time.monotonic() < wait_deadline and _pg_answers():
                    ready = True
                    break
            time.sleep(1)
        if not ready:
            record("container", "fail", time.monotonic() - t)
            return finalize("error", "timeout")
        for db in ("db_full", "db_coffre"):
            created = False
            create_deadline = min(deadline, time.monotonic() + 30)
            while time.monotonic() < create_deadline:
                if pg("psql", "-U", "postgres", "-d", "postgres",
                      "-c", f"CREATE DATABASE {db}").returncode == 0:
                    created = True
                    break
                time.sleep(1)  # résidu de course entrypoint (jamais vu après ready)
            if not created:
                record("container", "fail", time.monotonic() - t)
                return finalize("error", "timeout")
        record("container", "ok", time.monotonic() - t)

        # ── (h) Restore FULL du snapshot (exit ≤ 1 toléré, > 1 = échec) ──
        t = time.monotonic()
        r = pg("pg_restore", "-U", "postgres", "-d", "db_full",
               "--clean", "--if-exists", "--no-owner", "--no-acl",
               "/verify/postgres/full_dump.pgdump",
               exec_timeout=_step_timeout(pgdump.stat().st_size, remaining()))
        if r.returncode > 1:
            record("restore_full", "fail", time.monotonic() - t)
            log(f"[verify] pg_restore full en échec (code {r.returncode}) : "
                f"{r.stderr.decode(errors='replace')[:200]}")
            return finalize("fail", "artefact")
        record("restore_full", "ok", time.monotonic() - t)

        # ── (i) TOC : couvre au moins les tables du dump coffre ──
        t = time.monotonic()
        r = pg("pg_restore", "--list", "/verify/postgres/full_dump.pgdump",
               exec_timeout=_step_timeout(pgdump.stat().st_size, remaining()))
        toc = parse_pg_restore_list(r.stdout.decode(errors="replace")) \
            if r.returncode == 0 else []
        if not set(vault_tables).issubset(set(toc)):
            record("toc_coffre_tables", "fail", time.monotonic() - t)
            log("[verify] TOC du dump full sans les tables du dump coffre "
                f"(manquantes: {sorted(set(vault_tables) - set(toc))})")
            return finalize("fail", "artefact")
        record("toc_coffre_tables", "ok", time.monotonic() - t)

        # ── (j) Seuils db_full : tables ≥ 7 ET users ≥ 1 (seuls seuils durs ;
        # applications = informationnel — un parc sans app est légitime) ──
        t = time.monotonic()
        def count(db: str, query: str) -> int | None:
            r = pg("psql", "-U", "postgres", "-d", db, "-t", "-A", "-c", query)
            try:
                return int(r.stdout.strip()) if r.returncode == 0 else None
            except ValueError:
                return None
        n_tables = count("db_full",
                         "SELECT count(*) FROM information_schema.tables "
                         "WHERE table_schema = 'public'")
        n_users = count("db_full", "SELECT count(*) FROM users")
        n_apps = count("db_full", "SELECT count(*) FROM applications")
        report["db_full"] = {"tables": n_tables, "users": n_users,
                             "applications": n_apps}
        if n_tables is None or n_users is None or n_tables < MIN_TABLES \
                or n_users < MIN_USERS:
            record("db_full_checks", "fail", time.monotonic() - t)
            log(f"[verify] db_full sous les seuils (tables={n_tables}, "
                f"users={n_users})")
            return finalize("fail", "artefact")
        record("db_full_checks", "ok", time.monotonic() - t)

        # ── (k) Coffre : schéma-seul puis replay data-only ON_ERROR_STOP=1 ──
        t = time.monotonic()
        r = pg("pg_restore", "-U", "postgres", "-d", "db_coffre",
               "--schema-only", "--no-owner", "--no-acl",
               "/verify/postgres/full_dump.pgdump",
               exec_timeout=_step_timeout(pgdump.stat().st_size, remaining()))
        if r.returncode != 0:
            record("schema_coffre", "fail", time.monotonic() - t)
            log(f"[verify] schéma db_coffre en échec : "
                f"{r.stderr.decode(errors='replace')[:200]}")
            return finalize("fail", "artefact")
        record("schema_coffre", "ok", time.monotonic() - t)

        t = time.monotonic()
        r = pg("psql", "-U", "postgres", "-d", "db_coffre",
               "-v", "ON_ERROR_STOP=1",
               exec_timeout=_step_timeout(len(sql), remaining()),
               input_bytes=sql)
        if r.returncode != 0:
            record("replay_coffre", "fail", time.monotonic() - t)
            log(f"[verify] replay data-only en échec (ON_ERROR_STOP) : "
                f"{r.stderr.decode(errors='replace')[:200]}")
            return finalize("fail", "artefact")
        record("replay_coffre", "ok", time.monotonic() - t)

        # ── (l) Row counts : post-replay == dump coffre (issue Hubctl#1) ──
        t = time.monotonic()
        select = " UNION ALL ".join(
            f"SELECT '{tb}', count(*) FROM {tb}" for tb in expected_counts)
        actual: dict[str, int] = {}
        r = pg("psql", "-U", "postgres", "-d", "db_coffre",
               "-v", "ON_ERROR_STOP=1", "-t", "-A", "-F", "|", "-c", select,
               exec_timeout=_step_timeout(len(sql), remaining()))
        for line in r.stdout.decode(errors="replace").splitlines():
            name, sep, n = line.partition("|")
            if sep:
                try:
                    actual[name.strip()] = int(n.strip())
                except ValueError:
                    pass
        status = row_counts_check(expected_counts, actual) \
            if r.returncode == 0 else "fail"
        record("counts_coffre", status, time.monotonic() - t)
        if status != "ok":
            log("[verify] counts post-replay ≠ dump coffre")
            return finalize("fail", "artefact")

        return finalize(evaluate_checks(checks), None)

    except _Environment as e:
        return finalize("error", e.cause)
    finally:
        # ── Trap garanti : le conteneur meurt même sur timeout/crash ──
        if keep_on_failure:
            if _container_running():
                log(f"[verify] conteneur conservé (--keep-on-failure) : "
                    f"docker logs {VERIFY_CONTAINER} ; le détruire avec "
                    f"docker rm -f {VERIFY_CONTAINER} (purgé au prochain run)")
        else:
            _remove_container()
        # ── Workspace horodaté TOUJOURS supprimé (même sur keep-on-failure :
        # --keep-on-failure ne conserve QUE le conteneur et ses logs, brief
        # C4) — sinon le pgdump extrait (plusieurs Go sur un snapshot réel)
        # s'accumule à chaque run hebdo, disque saturé silencieusement.
        # Le pgdump en clair n'a rien à faire sur le disque plus longtemps
        # que le run. Garde (C4-bis) : on ne nettoie que ce qui vit sous le
        # runtime dir — un workdir INJECTÉ hors de ce périmètre (aucun
        # caller en prod) n'est jamais supprimé.
        if work.is_relative_to(hub_state._runtime_dir("verify")):
            shutil.rmtree(work, ignore_errors=True)
        else:
            log(f"[verify] ⚠ workspace hors runtime dir conservé : {work}")


def run_cli(timeout_s: int = DEFAULT_TIMEOUT_S, keep_on_failure: bool = False,
            as_json: bool = False) -> int:
    """Point d'entrée ``hubctl vault verify`` : orchestre, affiche la
    progression et retourne l'exit code de la taxonomie (0/1/2).

    Jamais de prompt : le coffre est déverrouillé par la clé locale
    seulement (``unlock_stored``) — absente = verdict fail/artefact. Un
    timer hebdomadaire à 03:30 ne doit jamais attendre une saisie.
    """
    def log(message: str) -> None:
        print(message, flush=True)

    log("[verify] test de restaurabilité — snapshot full + dump coffre "
        "dans un conteneur postgres éphémère (hub-db jamais touché)")
    try:
        report = verify_restoration(timeout_s=timeout_s,
                                    keep_on_failure=keep_on_failure,
                                    on_log=log)
    except Exception as e:  # filet final : jamais de traceback brut au timer
        log(f"[verify] ⚠ erreur inattendue : {type(e).__name__}")
        return EXIT_CODES["error"]
    if as_json:
        print(json.dumps(report, indent=2))
    return EXIT_CODES[report["verdict"]]
