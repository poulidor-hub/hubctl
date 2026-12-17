# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Contract tests des unités systemd verify + ligne `vault status`
(chantier C4, tâche 3 — miroir de test_packaging_repair.py).

Le rendu réel (`_render_unit`) dépend de Docker/docker0 : on teste ici le
CONTRAT STATIQUE des gabarits — placeholders substituables, clés systemd
requises, cohérence avec `_ensure_verify_service`/`_ensure_verify_timer`
(constantes présentes dans actions.py) — et la ligne « dernier test
restaurabilité » lue depuis le marker.
"""

import json
from pathlib import Path

from hubctl_cli import actions, vault_manager

_PACKAGING = Path(actions.__file__).resolve().parent.parent / "packaging"


def _read(name: str) -> str:
    return (_PACKAGING / name).read_text(encoding="utf-8")


# ── Gabarits ──

def test_verify_service_gabarit_exists_with_placeholders():
    svc = _read("hubctl-verify.service")
    assert "@REAL_USER@" in svc
    assert "@PARC_ROOT@" in svc


def test_verify_service_is_oneshot_running_vault_verify():
    svc = _read("hubctl-verify.service")
    assert "Type=oneshot" in svc
    assert "hubctl vault verify" in svc


def test_verify_service_sandbox_hardening_mirror_repair():
    svc = _read("hubctl-verify.service")
    assert "ProtectSystem=strict" in svc
    assert "NoNewPrivileges=true" in svc
    assert "ReadWritePaths=@PARC_ROOT@" in svc
    assert "/home/@REAL_USER@/.config/hubctl" in svc
    # PrivateTmp : c'est POURQUOI le workspace verify vit sous PARC_ROOT,
    # jamais /tmp (les binds docker seraient invisibles au dockerd).
    assert "PrivateTmp=true" in svc


def test_verify_service_after_includes_docker():
    """Miroir repair : le test démarre des conteneurs — au boot, ne pas
    démarrer avant que le daemon soit prêt."""
    svc = _read("hubctl-verify.service")
    assert "After=network-online.target docker.service" in svc


def test_verify_timer_weekly_sunday_0330_persistent():
    timer = _read("hubctl-verify.timer")
    assert "OnCalendar=@VERIFY_ONCALENDAR@" in timer
    assert "Persistent=true" in timer
    assert "Unit=hubctl-verify.service" in timer
    assert "WantedBy=timers.target" in timer


# ── Rendu ──

def test_verify_oncalendar_default(monkeypatch):
    monkeypatch.setattr(actions, "_read_hub_env_value", lambda k, d="": d)
    assert actions._verify_oncalendar() == "Sun *-*-* 03:30"


def test_verify_oncalendar_env_override(monkeypatch):
    def fake_env(key, default=""):
        return "Sat *-*-* 05:00" if key == "VERIFY_TIMER_ONELINER" else default
    monkeypatch.setattr(actions, "_read_hub_env_value", fake_env)
    assert actions._verify_oncalendar() == "Sat *-*-* 05:00"


def test_render_unit_substitutes_verify_oncalendar(monkeypatch, tmp_path):
    gab = tmp_path / "gabarit.timer"
    gab.write_text("OnCalendar=@VERIFY_ONCALENDAR@\nUser=@REAL_USER@\n", encoding="utf-8")
    ren = tmp_path / "rendu.timer"
    monkeypatch.setattr(actions, "_atelier_user", lambda: "parcuser")
    monkeypatch.setattr(actions, "docker0_gateway", lambda con: "172.17.0.1")
    monkeypatch.setattr(actions, "_read_hub_env_value", lambda k, d="": d)
    out = actions._render_unit(None, gab, ren)
    assert out == ren
    texte = ren.read_text(encoding="utf-8")
    assert "OnCalendar=Sun *-*-* 03:30" in texte
    assert "@VERIFY_ONCALENDAR@" not in texte


def test_ensure_verify_timer_uses_timer_unit_name(monkeypatch):
    """systemctl doit cibler hubctl-verify.timer (pas
    hubctl-verify-timer.service, inexistante)."""
    captured = {}

    def fake_ensure_unit(con, nom, *, gabarit, rendu, unite, dry_run=False):
        captured["nom"] = nom
        captured["unite"] = unite

    monkeypatch.setattr(actions, "_ensure_unit", fake_ensure_unit)
    actions._ensure_verify_timer(console=None)
    assert captured["nom"] == "verify.timer"
    assert captured["unite"] == Path("/etc/systemd/system/hubctl-verify.timer")


def test_ensure_verify_service_uses_unit_name(monkeypatch):
    captured = {}

    def fake_ensure_unit(con, nom, *, gabarit, rendu, unite, dry_run=False):
        captured["nom"] = nom
        captured["unite"] = unite

    monkeypatch.setattr(actions, "_ensure_unit", fake_ensure_unit)
    actions._ensure_verify_service(console=None)
    assert captured["nom"] == "verify"
    assert captured["unite"] == Path("/etc/systemd/system/hubctl-verify.service")


def test_actions_constants_wired_for_verify_units():
    assert actions._VERIFY_UNIT == Path("/etc/systemd/system/hubctl-verify.service")
    assert actions._VERIFY_TIMER == Path("/etc/systemd/system/hubctl-verify.timer")
    assert actions._VERIFY_UNIT_GABARIT.name == "hubctl-verify.service"
    assert actions._VERIFY_TIMER_GABARIT.name == "hubctl-verify.timer"
    assert actions._VERIFY_UNIT_RENDERED.parent.name == ".rendered"
    assert actions._VERIFY_TIMER_RENDERED.parent.name == ".rendered"


def test_action_bootstrap_ensures_verify_units():
    """Même chemin que le repair : une installation fraîche pose les units
    verify (sinon aucune vérification hebdo avant le premier `update hub`)."""
    import inspect

    src = inspect.getsource(actions.action_bootstrap)
    assert "_ensure_verify_service" in src
    assert "_ensure_verify_timer" in src


# ── `vault status` : ligne dernier test restaurabilité ──

def test_last_verify_summary_jamais_execute(tmp_path, monkeypatch):
    monkeypatch.setattr(actions.hub_state, "vault_dir", lambda *a, **k: tmp_path)
    assert vault_manager.last_verify_summary() == \
        "dernier test restaurabilité : jamais exécuté"


def test_last_verify_summary_verdict_line(tmp_path, monkeypatch):
    monkeypatch.setattr(actions.hub_state, "vault_dir", lambda *a, **k: tmp_path)
    marker = tmp_path / "last_verify.json"
    marker.write_text(json.dumps({
        "date": "2026-12-17T03:31:00+00:00", "verdict": "pass",
        "cause": None, "snapshot_id": "abc", "steps": {},
        "db_full": {"tables": 30, "users": 2, "applications": 1},
        "durations": {}}), encoding="utf-8")
    line = vault_manager.last_verify_summary()
    assert line == "dernier test restaurabilité : PASS (2026-12-17T03:31:00+00:00)"


def test_last_verify_summary_marker_illisible_ne_leve_pas(tmp_path, monkeypatch):
    """Un marker corrompu (écriture interrompue, disque plein) ne doit pas
    faire échouer `vault status`."""
    monkeypatch.setattr(actions.hub_state, "vault_dir", lambda *a, **k: tmp_path)
    (tmp_path / "last_verify.json").write_text("{corrompu", encoding="utf-8")
    assert "jamais exécuté" in vault_manager.last_verify_summary()
