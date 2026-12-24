# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Lecture des interfaces réseau de l'hôte pour GET /interfaces.

Sources sans privilège :
- ``/sys/class/net/<if>/statistics/{rx,tx}_bytes`` : compteurs cumulés ;
- ``/sys/class/net/<if>/{wireguard,bridge,device}`` : nature de l'interface ;
- ``/proc/net/route`` : préfixes connectés (routes avec passerelle nulle et
  masque non nul ; la route par défaut et les routes via passerelle sont
  exclues).

Aucune commande netlink (``ip``, ``ss``) : l'unit système est verrouillée par
``RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6``, qui interdit les
sockets netlink utilisés par ces outils. Les adresses se lisent donc dans
``/proc`` et ``/sys``, en lecture seule.

Toutes les fonctions sont pures et paramétrées par chemin (même discipline
que ``stats.read_*``) pour rester testables avec des arborescences factices.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# Sections d'erreur possibles du collect (cf. collect_interfaces).
_SECTIONS = ("interfaces", "prefixes")


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_counter(path: Path) -> Optional[int]:
    """Compteur cumulé lu d'un fichier sysfs ; None si absent ou non numérique."""
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def interface_kind(name: str, net_dir: Path) -> str:
    """Nature d'une interface, d'après /sys et son nom.

    wireguard (dossier ``wireguard``) > pont noyau (dossier ``bridge``) >
    loopback > veth > pont Docker (préfixe de nom) > physique (lien
    ``device``) > autre. Les inconnues (lxdbr0, tun0…) sont ``other``, jamais
    ``physical`` : les préfixes « réseau local » ne doivent pas être pris sur
    un réseau de conteneurs.
    """
    entry = net_dir / name
    if (entry / "wireguard").is_dir():
        return "wireguard"
    if (entry / "bridge").is_dir():
        return "bridge"
    if name == "lo":
        return "loopback"
    if name.startswith("veth"):
        return "veth"
    if name.startswith(("br-", "docker")):
        return "bridge"
    if (entry / "device").exists():
        return "physical"
    return "other"


def read_interfaces(net_dir: Path = Path("/sys/class/net")) -> list[dict]:
    """Compteurs cumulés et nature de chaque interface, triées par nom.

    Statistiques absentes ou illisibles → compteurs ``None`` (jamais
    d'exception : une interface sans ``statistics`` ne doit pas priver la
    vue des autres).
    """
    out: list[dict] = []
    for entry in sorted(net_dir.iterdir(), key=lambda p: p.name):
        name = entry.name
        out.append({
            "name": name,
            "kind": interface_kind(name, net_dir),
            "rx_bytes": _read_counter(entry / "statistics" / "rx_bytes"),
            "tx_bytes": _read_counter(entry / "statistics" / "tx_bytes"),
        })
    return out


def _hex_le_to_ip(hexle: str) -> str:
    """IP pointée depuis la valeur hexadécimale little-endian de /proc."""
    raw = bytes.fromhex(hexle.zfill(8))[::-1]
    return ".".join(str(b) for b in raw)


def _mask_to_prefixlen(mask_hex: str) -> int:
    return bin(int(mask_hex, 16)).count("1")


def parse_proc_net_route(text: str) -> dict[str, list[str]]:
    """Préfixes connectés par interface, depuis /proc/net/route.

    Une route « connectée » a une passerelle nulle et un masque non nul :
    la route par défaut et les routes via passerelle sont exclues. L'entrée
    ``lo`` est ignorée. Liste triée, sans doublon.
    """
    out: dict[str, list[str]] = {}
    for line in text.splitlines()[1:]:
        parts = line.split("\t") if "\t" in line else line.split()
        if len(parts) < 8:
            continue
        iface, dest, gw, _flags, _refcnt, _use, _metric, mask = parts[:8]
        if iface == "lo" or gw != "00000000" or mask == "00000000":
            continue
        prefix = f"{_hex_le_to_ip(dest)}/{_mask_to_prefixlen(mask)}"
        prefixes = out.setdefault(iface, [])
        if prefix not in prefixes:
            prefixes.append(prefix)
    return {name: sorted(values) for name, values in out.items()}


def read_prefixes(route_file: Path = Path("/proc/net/route")) -> dict[str, list[str]]:
    """Préfixes connectés lus du fichier de routes ; {} si illisible."""
    try:
        return parse_proc_net_route(route_file.read_text(encoding="utf-8"))
    except OSError:
        return {}


def collect_interfaces(net_dir: Path = Path("/sys/class/net"),
                       route_file: Path = Path("/proc/net/route")) -> dict:
    """Charge utile de GET /interfaces. Ne lève jamais : une section en
    échec passe le service en ``degraded`` et alimente ``errors``."""
    errors: dict[str, str] = {}
    interfaces: list[dict] = []
    prefixes: dict[str, list[str]] = {}
    try:
        interfaces = read_interfaces(net_dir)
    except Exception as exc:  # noqa: BLE001 — dégradation explicite, jamais fatal
        errors["interfaces"] = str(exc)
    try:
        route_text = route_file.read_text(encoding="utf-8")
    except OSError as exc:
        errors["prefixes"] = str(exc)
    else:
        try:
            kinds = {i["name"]: i["kind"] for i in interfaces}
            prefixes = {name: values
                        for name, values in parse_proc_net_route(route_text).items()
                        if kinds.get(name) == "physical"}
        except Exception as exc:  # noqa: BLE001
            errors["prefixes"] = str(exc)
            prefixes = {}

    out: dict = {
        "service": "degraded" if errors else "ok",
        "timestamp": _utcnow_iso(),
        "interfaces": interfaces,
        "prefixes": prefixes,
    }
    if errors:
        out["errors"] = errors
    return out
