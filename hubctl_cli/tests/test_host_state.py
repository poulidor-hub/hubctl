# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de hubctl_cli.host_state — état de l'hôte pour la vue pare-feu.

Plan 2026-12-24-hubctl-host-routes (Task 2) :
- /etc/ufw/ufw.conf : ENABLED=yes → True, ENABLED=no → False, absente → None
  (jamais False : l'absence du fichier ne prouve pas que le pare-feu est
  éteint) ;
- /etc/default/ufw : politiques par défaut sans guillemets ;
- unités systemd : `systemctl is-enabled|is-active` par unité, échec → None ;
- faits noyau : ip_forward (fichier), noyau (uname), version d'iptables de
  l'hôte (commande sans netlink) ;
- collect_host_state : jamais d'exception, sections indépendantes en
  `errors`, service `degraded`.
"""

import subprocess

from hubctl_cli import host_state as hs


def test_parse_ufw_conf():
    assert hs.parse_ufw_conf("ENABLED=yes\n") is True
    assert hs.parse_ufw_conf("ENABLED=no\n") is False
    assert hs.parse_ufw_conf("# ENABLED=yes\n") is None      # commentée → absente
    assert hs.parse_ufw_conf("") is None


def test_parse_ufw_defaults():
    got = hs.parse_ufw_defaults(
        'IPV6=yes\nDEFAULT_INPUT_POLICY="DROP"\n'
        'DEFAULT_OUTPUT_POLICY="ACCEPT"\nDEFAULT_FORWARD_POLICY="ACCEPT"\n')
    assert got == {"ipv6": True, "default_input": "DROP",
                   "default_output": "ACCEPT", "default_forward": "ACCEPT"}
    assert hs.parse_ufw_defaults("") == {"ipv6": None, "default_input": None,
                                         "default_output": None, "default_forward": None}


def test_read_text_absent(tmp_path):
    assert hs.read_text(tmp_path / "rien") is None


def _runner(res: dict[str, tuple[int, str]]):
    def run(cmd, **kwargs):
        key = cmd[0] + " " + cmd[1]
        rc, out = res.get(key, (1, ""))
        return subprocess.CompletedProcess(cmd, rc, out, "")
    return run


def test_unit_states():
    r = _runner({"systemctl is-enabled": (0, "enabled\n"), "systemctl is-active": (0, "active\n")})
    got = hs.unit_states(("hub-vpn-firewall",), runner=r)
    assert got == {"hub-vpn-firewall": {"enabled": "enabled", "active": "active"}}


def test_unit_states_systemctl_failure():
    def run(cmd, **kwargs):
        raise FileNotFoundError("systemctl")
    got = hs.unit_states(("ufw",), runner=run)
    assert got == {"ufw": {"enabled": None, "active": None}}


def test_host_facts(tmp_path):
    f = tmp_path / "ip_forward"
    f.write_text("1\n")
    r = _runner({"iptables --version": (0, "iptables v1.8.10 (nf_tables)\n")})
    got = hs.host_facts(f, runner=r)
    assert got["ip_forward"] == 1 and got["iptables_version"] == "iptables v1.8.10 (nf_tables)"
    assert got["kernel"]


def test_collect_host_state_undecodable_ufw(tmp_path):
    bad = tmp_path / "ufw.conf"
    bad.write_bytes(b"ENABLED=yes\n\xff\xfe\n")   # octets non UTF-8 (édition à la main)
    out = hs.collect_host_state(ufw_conf=bad, ufw_defaults=tmp_path / "defaults",
                                ip_forward_file=tmp_path / "ipf", runner=_runner({}))
    assert out["service"] == "degraded"
    assert "ufw" in out["errors"]
    assert out["ufw"]["enabled"] is None


def test_collect_host_state_iptables_missing(tmp_path):
    conf = tmp_path / "ufw.conf"; conf.write_text("ENABLED=no\n")
    dfl = tmp_path / "defaults"; dfl.write_text('DEFAULT_INPUT_POLICY="DROP"\n')
    ipf = tmp_path / "ipf"; ipf.write_text("1\n")
    out = hs.collect_host_state(ufw_conf=conf, ufw_defaults=dfl,
                                ip_forward_file=ipf, runner=_runner({}))
    assert out["facts"]["iptables_version"] is None
    assert "facts" in out["errors"] and out["service"] == "degraded"


def test_collect_host_state_ufw_absent(tmp_path):
    out = hs.collect_host_state(ufw_conf=tmp_path / "a", ufw_defaults=tmp_path / "b",
                                ip_forward_file=tmp_path / "c", runner=_runner({}))
    assert out["service"] == "degraded"
    assert out["ufw"]["enabled"] is None          # jamais False
    assert out["ufw"]["policies"]["default_input"] is None
    assert out["facts"]["ip_forward"] is None
    assert "ufw" in out["errors"] and "units" in out["errors"] and "facts" in out["errors"]
