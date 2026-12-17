# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests pra_restore — résistance à l'expiration du token admin (chantier 2).

Le Hub délivre des access tokens courts (480 → 15 min, chantier 2) : le
pra-restore ne doit PLUS faire un seul login et réutiliser le token sur
toute la séquence de restores (300 s de timeout chacun — tout PRA dépassant
le TTL cassait sur 401, réinjection silencieusement perdue).

Deux mécanismes, miroirs de `_HubAdminSession` (actions.py, « expiré en
cours de commande : on recommence ») :

- `_AdminSession.ensure_fresh()` : avant chaque appel de la séquence, token
  absent, expiré ou à moins de 60 s de l'expiration (marge) → re-login
  transparent ; `expires_at` absent ou illisible → token présumé DÉJÀ COURT
  (re-login systématique, jamais de confiance aveugle sur une heure inconnue).
- re-login sur 401 avec retry UNIQUE par appel API (un 401 persistant est
  une vraie erreur d'auth, pas une expiration — jamais de boucle).

Tous les scénarios injectent `admin_login` et `restore_app_data` : zéro
réseau, zéro hub réel (pattern « login injecté, réponses HTTP factices »).
"""
import time

import pytest

from hubctl_cli import pra_restore


class _LoginRecorder:
    """`admin_login` injecté : payloads (token, expires_at) programmables,
    compteur de logins. Au-delà de la liste, le dernier payload est réutilisé."""

    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.logins = 0
        self.tokens: list[str] = []

    def __call__(self, base_url, username, password):
        i = min(self.logins, len(self.payloads) - 1)
        token, expires = self.payloads[i]
        self.logins += 1
        self.tokens.append(token)
        return token, expires


def _session(monkeypatch, logins, fake_restore):
    monkeypatch.setattr(pra_restore, "admin_login", logins)
    monkeypatch.setattr(pra_restore, "restore_app_data", fake_restore)
    return pra_restore._AdminSession("http://localhost:8000", "admin", "pw")


def test_restore_continues_apres_expiration(monkeypatch):
    """1er login → token qui PARAÎT frais (horloge locale) mais que le hub
    refuse (401 : clé JWT renouvelée, décalage d'horloge…) ; re-login → 200 ;
    le restore se poursuit et la suite de la séquence ne re-login PAS."""
    logins = _LoginRecorder([("tok-1", time.time() + 900),    # paraît frais
                             ("tok-2", time.time() + 900)])
    calls: list[str] = []

    def fake_restore(base_url, token, slug, backup_id, *, timeout_s=300):
        calls.append(token)
        if len(calls) == 1:
            raise pra_restore._TokenExpired()      # hub : 401
        return True

    session = _session(monkeypatch, logins, fake_restore)
    session.ensure_fresh()                          # login initial (run_pra_restore)
    assert session.restore("app-a", "bk-a") is True
    assert logins.logins == 2                       # re-login après le 401
    assert calls == ["tok-1", "tok-2"]              # retry avec le NOUVEAU token

    # La séquence continue : l'app suivante réutilise tok-2, aucun login de plus
    assert session.restore("app-b", "bk-b") is True
    assert logins.logins == 2
    assert calls == ["tok-1", "tok-2", "tok-2"]


def test_expires_at_absent_est_traite_comme_court(monkeypatch):
    """Payload login SANS expires_at (→ 0.0) : token présumé déjà court,
    ensure_fresh re-login AVANT le premier appel de la séquence."""
    logins = _LoginRecorder([("tok-1", 0.0),        # expires_at absent/illisible
                             ("tok-2", 0.0)])
    calls: list[str] = []

    def fake_restore(base_url, token, slug, backup_id, *, timeout_s=300):
        calls.append(token)
        return True

    session = _session(monkeypatch, logins, fake_restore)
    session.ensure_fresh()                          # login 1 (run_pra_restore)
    assert session.restore("app-a", "bk-a") is True
    assert logins.logins == 2                       # re-login avant le 1er appel
    assert calls == ["tok-2"]                       # l'appel part avec le token re-obtenu


def test_marge_60_s_declenche_re_login_avant_appel(monkeypatch):
    """expires_at dans 30 s (< marge 60 s) → re-login AVANT l'appel :
    la réinjection ne part jamais avec un token sur le point de mourir."""
    logins = _LoginRecorder([("tok-1", time.time() + 30),     # < marge 60 s
                             ("tok-2", time.time() + 900)])
    calls: list[str] = []

    def fake_restore(base_url, token, slug, backup_id, *, timeout_s=300):
        calls.append(token)
        return True

    session = _session(monkeypatch, logins, fake_restore)
    session.ensure_fresh()                          # login 1 : expire dans 30 s
    assert session.restore("app-a", "bk-a") is True
    assert logins.logins == 2                       # re-login préventif
    assert calls == ["tok-2"]


def test_re_login_impossible_ne_tue_pas_la_sequence(monkeypatch):
    """Hub momentanément indisponible AU re-login (PRA > TTL, hub qui
    redémarre entre deux apps) : l'app passe en échec, PAS de crash du PRA
    entier — et la séquence reprend dès que le hub revient."""
    import urllib.error

    logins = _LoginRecorder([("tok-1", time.time() + 900)])
    calls: list[str] = []

    def failing_login(base_url, username, password):
        logins.logins += 1
        raise urllib.error.URLError("hub momentanément indisponible")

    def fake_restore(base_url, token, slug, backup_id, *, timeout_s=300):
        calls.append(token)
        if len(calls) == 1:
            raise pra_restore._TokenExpired()       # 401 → re-login nécessaire
        return True

    monkeypatch.setattr(pra_restore, "admin_login", logins)
    monkeypatch.setattr(pra_restore, "restore_app_data", fake_restore)
    session = pra_restore._AdminSession("http://localhost:8000", "admin", "pw")
    session.ensure_fresh()                          # login initial OK

    monkeypatch.setattr(pra_restore, "admin_login", failing_login)   # le hub tombe
    assert session.restore("app-a", "bk-a") is False    # échec d'app, pas de crash

    monkeypatch.setattr(pra_restore, "admin_login", logins)          # le hub revient
    assert session.restore("app-b", "bk-b") is True     # la séquence reprend


def test_401_persistant_retry_unique_puis_abandon(monkeypatch):
    """401 même après re-login : UN seul retry (pas de boucle infinie),
    l'app est déclarée échouée et la séquence peut continuer."""
    logins = _LoginRecorder([("tok-1", time.time() + 900),
                             ("tok-2", time.time() + 900)])
    calls: list[str] = []

    def fake_restore(base_url, token, slug, backup_id, *, timeout_s=300):
        calls.append(token)
        raise pra_restore._TokenExpired()           # 401 persistent

    session = _session(monkeypatch, logins, fake_restore)
    session.ensure_fresh()
    assert session.restore("app-a", "bk-a") is False
    assert logins.logins == 2                       # 1 re-login, pas plus
    assert len(calls) == 2                          # 1 appel + 1 retry unique


def test_token_frais_reutilise_sans_re_login(monkeypatch):
    """Chemin nominal : token valable (marge 60 s comprise) → AUCUN re-login
    supplémentaire sur toute la séquence (limite anti-bruteforce du hub : 5
    logins/min/IP — on ne spamme pas le login à chaque app)."""
    logins = _LoginRecorder([("tok-1", time.time() + 900)])
    calls: list[str] = []

    def fake_restore(base_url, token, slug, backup_id, *, timeout_s=300):
        calls.append(token)
        return True

    session = _session(monkeypatch, logins, fake_restore)
    session.ensure_fresh()
    assert session.restore("app-a", "bk-a") is True
    assert session.restore("app-b", "bk-b") is True
    assert logins.logins == 1                       # le token frais suffit
    assert calls == ["tok-1", "tok-1"]


def test_restore_app_data_401_leve_token_expired(monkeypatch):
    """Contrat : restore_app_data signale le 401 (HTTPError.code == 401) par
    _TokenExpired — c'est le déclencheur du re-login + retry unique."""
    import urllib.error as ue
    import urllib.request as ur

    def fake_urlopen(req, timeout=None):
        raise ue.HTTPError(req.full_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(ur, "urlopen", fake_urlopen)
    with pytest.raises(pra_restore._TokenExpired):
        pra_restore.restore_app_data("http://x", "TOK", "app", "bk-1")


def test_admin_login_sans_expires_at_renvoie_expiration_nulle(monkeypatch):
    """Fallback durci : payload sans expires_at (ou illisible) → (token, 0.0).
    0.0 = « déjà court » pour _AdminSession — jamais de +3600 s inventé."""
    import json as _json
    import urllib.request as ur

    class FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return _json.dumps({"access_token": "TOK"}).encode()   # pas d'expires_at

    monkeypatch.setattr(ur, "urlopen", lambda req, timeout=None: FakeResp())
    token, expires = pra_restore.admin_login("http://localhost:8000", "admin", "pw")
    assert token == "TOK"
    assert expires == 0.0
