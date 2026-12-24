# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de hubctl_cli.net_interfaces — parseurs purs et collecte dégradée.

Plan 2026-12-24-hubctl-host-routes (Task 1) :
- kind d'interface déterminé par /sys (wireguard/bridge/veth/lo/device), les
  inconnues (lxdbr0, tun0…) classées « other », jamais « physical » ;
- statistiques manquantes → compteurs None, pas d'exception ;
- /proc/net/route : seules les routes connectées (Gateway nul, masque non
  nul) donnent des préfixes, la route par défaut et les routes via passerelle
  sont exclues ;
- collect_interfaces : préfixes des seules interfaces physiques, dégradé
  proprement quand /proc/net/route est absent.
"""

from pathlib import Path

from hubctl_cli import net_interfaces as ni


def _iface(net_dir, name, *, kind_dir=None, device=False, rx=None, tx=None):
    d = net_dir / name
    d.mkdir(parents=True)
    if kind_dir:
        (d / kind_dir).mkdir()
    if device:
        (d / "device").mkdir()
    stats = d / "statistics"
    stats.mkdir()
    if rx is not None:
        (stats / "rx_bytes").write_text(f"{rx}\n")
    if tx is not None:
        (stats / "tx_bytes").write_text(f"{tx}\n")


def test_read_interfaces_kinds_and_counters(tmp_path):
    net = tmp_path / "net"
    _iface(net, "lo", rx=10, tx=20)
    _iface(net, "enp6s0", device=True, rx=100, tx=200)
    _iface(net, "br-563c0395cdcb", kind_dir="bridge")
    _iface(net, "veth41028a5")
    _iface(net, "wg0", kind_dir="wireguard")
    got = {i["name"]: i for i in ni.read_interfaces(net)}
    assert got["lo"]["kind"] == "loopback"
    assert got["enp6s0"]["kind"] == "physical"
    assert got["br-563c0395cdcb"]["kind"] == "bridge"
    assert got["veth41028a5"]["kind"] == "veth"
    assert got["wg0"]["kind"] == "wireguard"
    assert (got["enp6s0"]["rx_bytes"], got["enp6s0"]["tx_bytes"]) == (100, 200)


def test_read_interfaces_missing_statistics(tmp_path):
    net = tmp_path / "net"
    _iface(net, "eth9", device=True)          # aucune statistique écrite
    [got] = ni.read_interfaces(net)
    assert got["rx_bytes"] is None and got["tx_bytes"] is None


def test_read_interfaces_unknown_kind_is_other(tmp_path):
    net = tmp_path / "net"
    _iface(net, "lxdbr0")                     # ni pont noyau, ni device
    _iface(net, "tun0")
    assert {i["kind"] for i in ni.read_interfaces(net)} == {"other"}


ROUTE_FILE = (
    "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
    "enp6s0\t0001A8C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0\n"
    "enp6s0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
    "wg0\t0000080A\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
    "br-563c0395cdcb\t0004320A\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
    "docker0\t000011AC\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
)


def test_parse_proc_net_route_connected_prefixes():
    got = ni.parse_proc_net_route(ROUTE_FILE)
    # route par défaut (masque nul) et route via passerelle exclus
    assert got == {
        "enp6s0": ["192.168.1.0/24"],
        "wg0": ["10.8.0.0/24"],
        "br-563c0395cdcb": ["10.50.4.0/24"],
        "docker0": ["172.17.0.0/24"],
    }


def test_collect_interfaces_only_physical_prefixes(tmp_path):
    net = tmp_path / "net"
    _iface(net, "enp6s0", device=True, rx=1, tx=2)
    _iface(net, "br-563c0395cdcb", kind_dir="bridge")
    _iface(net, "wg0", kind_dir="wireguard")
    route = tmp_path / "route"
    route.write_text(ROUTE_FILE)
    out = ni.collect_interfaces(net, route)
    assert out["service"] == "ok"
    assert out["prefixes"] == {"enp6s0": ["192.168.1.0/24"]}
    assert [i["name"] for i in out["interfaces"]] == ["br-563c0395cdcb", "enp6s0", "wg0"]


def test_read_interfaces_wg_name_fallback(tmp_path):
    net = tmp_path / "net"
    _iface(net, "wg1")                      # pas de dossier sysfs « wireguard »
    [got] = ni.read_interfaces(net)
    assert got["kind"] == "wireguard"


def test_collect_interfaces_undecodable_route_file(tmp_path):
    net = tmp_path / "net"
    _iface(net, "enp6s0", device=True)
    route = tmp_path / "route"
    route.write_bytes(b"\xff\xfe junk\n")   # octets non UTF-8 (nom d'interface exotique)
    out = ni.collect_interfaces(net, route)
    assert out["service"] == "degraded"
    assert "prefixes" in out["errors"]
    assert out["prefixes"] == {}


def test_collect_interfaces_degraded_without_route_file(tmp_path):
    net = tmp_path / "net"
    _iface(net, "enp6s0", device=True)
    out = ni.collect_interfaces(net, tmp_path / "absent")
    assert out["service"] == "degraded"
    assert out["prefixes"] == {}
    assert "prefixes" in out["errors"]
