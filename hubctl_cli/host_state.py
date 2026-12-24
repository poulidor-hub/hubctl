# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""État de l'hôte pour GET /host-state (vue pare-feu du Hub).

Lectures sans privilège :
- ``systemctl is-enabled`` / ``is-active`` des unités du parc et d'ufw —
  requêtes de lecture via D-Bus (``AF_UNIX``), autorisées par l'unit
  système ; un état inconnu (commande indisponible) vaut ``None`` et
  dégrade la section : ne jamais présenter « active » comme une preuve de
  cloisonnement ;
- ``/etc/ufw/ufw.conf`` (``ENABLED``) et ``/etc/default/ufw`` (politiques
  par défaut) — fichiers en lecture libre ;
- ``/proc/sys/net/ipv4/ip_forward``, noyau (``uname``), ``iptables
  --version`` — aucune de ces lectures n'ouvre de socket netlink.

Sections indépendantes : un échec passe le service en ``degraded`` et
alimente ``errors``, sans jamais priver les autres sections.
"""

from __future__ import annotations

import platform
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

_CMD_TIMEOUT_S = 5.0


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_text(path: Path) -> Optional[str]:
    """Contenu d'un fichier hôte ; None si absent, illisible ou non UTF-8
    (un octet invalide n'est pas une politique lisible : section dégradée)."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def parse_ufw_conf(text: str) -> Optional[bool]:
    """``ENABLED`` de /etc/ufw/ufw.conf : True / False / None si absent."""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "ENABLED=yes":
            return True
        if stripped == "ENABLED=no":
            return False
    return None


def parse_ufw_defaults(text: str) -> dict:
    """Politiques par défaut de /etc/default/ufw, sans guillemets.

    Clé absente → ``None`` (la politique existe toujours chez ufw actif ;
    l'absence ne prouve rien).
    """
    raw: dict[str, str] = {}
    for line in text.splitlines():
        if "=" not in line:
            continue
        key, _, value = line.strip().partition("=")
        raw[key.strip()] = value.strip().strip('"')

    ipv6 = raw.get("IPV6")
    ipv6_bool = True if ipv6 == "yes" else (False if ipv6 == "no" else None)

    def policy(key: str) -> Optional[str]:
        value = raw.get(key)
        return value or None

    return {"ipv6": ipv6_bool,
            "default_input": policy("DEFAULT_INPUT_POLICY"),
            "default_output": policy("DEFAULT_OUTPUT_POLICY"),
            "default_forward": policy("DEFAULT_FORWARD_POLICY")}


def _systemctl_output(runner: Callable, verb: str, unit: str) -> Optional[str]:
    """Sortie de `systemctl <verb> <unit>` ; None si la commande manque,
    déborde du délai ou n'imprime rien."""
    try:
        completed = runner(["systemctl", verb, unit],
                           capture_output=True, text=True, timeout=_CMD_TIMEOUT_S)
    except Exception:
        return None
    text = (completed.stdout or "").strip()
    return text or None


def unit_states(units: tuple[str, ...] = ("hub-vpn-firewall", "ufw"),
                runner: Callable = subprocess.run) -> dict[str, dict[str, Optional[str]]]:
    """État systemd (lecture) de chaque unité : `systemctl is-enabled` et
    `is-active`. Indisponible → ``None``, jamais une valeur inventée."""
    out: dict[str, dict[str, Optional[str]]] = {}
    for unit in units:
        out[unit] = {
            "enabled": _systemctl_output(runner, "is-enabled", unit),
            "active": _systemctl_output(runner, "is-active", unit),
        }
    return out


def host_facts(ip_forward_file: Path = Path("/proc/sys/net/ipv4/ip_forward"),
               runner: Callable = subprocess.run) -> dict:
    """Faits noyau et outils : ip_forward, noyau, version d'iptables."""
    ip_forward: Optional[int] = None
    try:
        ip_forward = int(ip_forward_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pass
    iptables_version: Optional[str] = None
    try:
        completed = runner(["iptables", "--version"],
                           capture_output=True, text=True, timeout=_CMD_TIMEOUT_S)
        iptables_version = (completed.stdout or "").strip() or None
    except Exception:
        pass
    return {"ip_forward": ip_forward, "kernel": platform.release(),
            "iptables_version": iptables_version}


def collect_host_state(ufw_conf: Path = Path("/etc/ufw/ufw.conf"),
                       ufw_defaults: Path = Path("/etc/default/ufw"),
                       ip_forward_file: Path = Path("/proc/sys/net/ipv4/ip_forward"),
                       runner: Callable = subprocess.run) -> dict:
    """Charge utile de GET /host-state. Ne lève jamais : une section en
    échec passe le service en ``degraded`` et alimente ``errors``."""
    errors: dict[str, str] = {}
    units: dict = {}
    ufw: dict = {"enabled": None,
                 "policies": {"ipv6": None, "default_input": None,
                              "default_output": None, "default_forward": None}}
    facts: dict = {"ip_forward": None, "kernel": None, "iptables_version": None}

    try:
        units = unit_states(runner=runner)
        if any(v.get("enabled") is None or v.get("active") is None
               for v in units.values()):
            errors.setdefault("units", "état d'une unité inconnu")
    except Exception as exc:  # noqa: BLE001
        errors["units"] = str(exc)

    conf_text = read_text(ufw_conf)
    defaults_text = read_text(ufw_defaults)
    if conf_text is None:
        errors.setdefault("ufw", f"{ufw_conf} illisible ou absent")
    else:
        ufw["enabled"] = parse_ufw_conf(conf_text)
    if defaults_text is None:
        errors.setdefault("ufw", f"{ufw_defaults} illisible ou absent")
    else:
        ufw["policies"] = parse_ufw_defaults(defaults_text)

    if read_text(ip_forward_file) is None:
        errors.setdefault("facts", f"{ip_forward_file} illisible ou absent")
    try:
        facts = host_facts(ip_forward_file=ip_forward_file, runner=runner)
    except Exception as exc:  # noqa: BLE001
        errors.setdefault("facts", str(exc))
    if facts.get("iptables_version") is None:
        errors.setdefault("facts", "iptables --version indisponible")

    out: dict = {
        "service": "degraded" if errors else "ok",
        "timestamp": _utcnow_iso(),
        "units": units,
        "ufw": ufw,
        "facts": facts,
    }
    if errors:
        out["errors"] = errors
    return out
