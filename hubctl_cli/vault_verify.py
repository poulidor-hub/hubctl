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

import json
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

from hubctl_cli import hub_state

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
VERIFY_CONTAINER = "hub-verify-db"
VERIFY_NETWORK = "hub-verify-net"
VERIFY_IMAGE = "postgres:16-alpine"

#: Durée du seuil dur db_full : tables ≥ 7 (les 7 tables du dump coffre) et
#: users ≥ 1 (un hub sans user = restore cassé). applications = informationnel.
MIN_TABLES = 7
MIN_USERS = 1

_ONCALENDAR_DEFAULT = "Sun *-*-* 03:30"  # cf. packaging/hubctl-verify.timer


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
    dump : lignes ``<id>; <oid> <oid> TABLE <nom> <owner>`` et TABLE DATA.
    Commentaires (lignes commençant par ``;`` seul) et autres types
    (CONSTRAINT, FK, INDEX…) ignorés. Vide si non parsable (binaire,
    autre format) — l'appelant en déduit un fail."""
    names: list[str] = []
    for line in text.splitlines():
        if ";" not in line:
            continue
        # Format TOC : "5; 1259 16456 TABLE users hubadmin"
        #              "205; 0 16456 TABLE DATA users hubadmin"
        fields = line.split(";", 1)[1].split()
        if len(fields) >= 4 and fields[2] == "TABLE":
            # TABLE DATA : le nom vient après le mot-clé DATA.
            name = fields[4] if fields[3] == "DATA" else fields[3]
            if name and name not in names:
                names.append(name)
    return names


def marker_path(parc_root: Path | None = None, pkg_dir: Path | None = None) -> Path:
    """Chemin du marker ``last_verify.json`` (dossier du coffre — même
    résolution runtime que vault/backups/recovery, sous PARC_ROOT)."""
    return hub_state.vault_dir(parc_root, pkg_dir) / MARKER_FILENAME


# ══════════════════════════════════════════════════════════════════
#  ORCHESTRATION (tâche 2) — décrite ici pour la lisibilité, implémentée
#  dans le commit suivant : verify_restoration() + commande `vault verify`.
# ══════════════════════════════════════════════════════════════════
