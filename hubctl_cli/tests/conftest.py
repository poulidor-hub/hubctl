# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Gardes communes à la suite de ``hubctl_cli/tests``.

**Aucun test n'atteint jamais le coffre réel du poste.** Sur un checkout de
développement, ``hubctl_cli/vault/`` contient le VRAI ``parc.vault.enc``, sa
clé ``parc.vault.key`` et ``pra_location.json`` : un code de production qui
lit ``hub_state.vault_path()`` depuis un test y trouverait un coffre
DÉVERROUILLABLE — une sauvegarde écrirait le vrai coffre, puis le
répliquerait vers l'emplacement PRA (``pra_config`` lit sa config dans le
même dossier). Depuis la livraison 3 (tâche 1), le JOB d'installation
synchronise le coffre : tout test qui mène une installation à son verdict
passe par là.

La garde que les tests du coffre posaient chacun (``vault_dir`` hermétique :
``test_atelier_serve``, ``test_pra_replicate``, ``test_pra_config``…) est
donc ici un réflexe par défaut : ``hub_state.vault_dir`` désigne un dossier
sous la racine temporaire de pytest, où aucun coffre n'existe. Seule cette
fonction est remplacée — ``hub_state.vault_path`` reste celle du paquet et en
dérive, comme en production ; un test qui repoint ``vault_dir`` (ou
``vault_path``) vers le sien garde donc la cohérence des deux. Un test qui a
besoin d'un coffre en crée un réel sous ``tmp_path``.

Marqueur :attr:`REAL_VAULT_MARKER` (``real_vault_path``) : le test éprouve la
résolution RÉELLE du chemin du coffre (``test_vault_path``) — la garde ne
s'applique pas à lui.
"""
import os
import tempfile
from pathlib import Path

import pytest

from hubctl_cli import hub_state, park_checks

REAL_VAULT_MARKER = "real_vault_path"

# Config git GLOBALE de test : identité neutre, `protocol.file` autorisé,
# pas de signature. Posée via `GIT_CONFIG_GLOBAL` (git ≥ 2.32) dans
# `pytest_configure` ci-dessous — elle REMPLACE la config globale du poste
# pour tous les subprocess git de la suite, y compris les clones enfants
# que `git submodule update` lance lui-même.
_TEST_GITCONFIG = """\
[user]
\tname = test
\temail = test@test.local
[commit]
\tgpgsign = false
[tag]
\tgpgsign = false
[protocol "file"]
\tallow = always
[init]
\tdefaultBranch = main
"""


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        f"{REAL_VAULT_MARKER} : le test éprouve la résolution RÉELLE du chemin "
        "du coffre — la garde « aucun coffre réel » ne s'applique pas à lui.")
    config.addinivalue_line(
        "markers",
        "docker : le test démarre de vrais conteneurs (docker CLI) — sauté "
        "si docker est absent/injoignable (convention test_compose_socket_proxy).")
    # Herméticité git (39 échecs CI du 23/12, run 51240031275) : les fixtures
    # git des tests s'appuient sans le savoir sur la config git GLOBALE du
    # poste de développement — `protocol.file.allow = always` (sinon le clone
    # du sous-module par `git submodule update` meurt : « transport 'file'
    # not allowed », la config repo-locale du parent ne se propage pas aux
    # processus enfants) et `user.name`/`user.email` (sinon tout commit dans
    # un sous-module cloné par git meurt en exit 128). Le runner CI n'a ni
    # l'un ni l'autre. `GIT_CONFIG_GLOBAL` remplace la config globale du poste
    # pour toute la suite : même environnement partout, poste de dev comme
    # runner vierge.
    cfg = Path(tempfile.gettempdir()) / f"hubctl-tests-gitconfig-{os.getpid()}.ini"
    cfg.write_text(_TEST_GITCONFIG, encoding="utf-8")
    os.environ["GIT_CONFIG_GLOBAL"] = str(cfg)


@pytest.fixture(autouse=True)
def _no_real_vault(request, monkeypatch, tmp_path_factory):
    """Le dossier du coffre que voient les tests vit sous la racine temporaire
    de pytest, et aucun coffre n'y existe — jamais celui du poste, jamais sa
    config PRA."""
    if request.node.get_closest_marker(REAL_VAULT_MARKER) is not None:
        return None
    coffre = tmp_path_factory.mktemp("coffre-absent")
    monkeypatch.setattr(hub_state, "vault_dir", lambda *a, **k: coffre)
    return coffre


@pytest.fixture(autouse=True)
def _host_toolchain_deterministe(monkeypatch):
    """Sondes toolchain docker simulées À LEUR SOURCE (``park_checks``) :
    la suite ne lit plus les versions réelles de ``docker compose``/``buildx``
    de l'hôte. Sur le runner CI (ubuntu-latest : compose v5.1.3, buildx
    v0.39.1), le finding ``toolchain.compose`` du précheck fuyait dans la
    sortie d'install/doctor/status/categorize/atelier/update/meta et faisait
    échouer ~22 tests qui supposent une sortie propre (run 51232404586) —
    en local, un compose ≥ 5.7.0 rendait ces mêmes tests verts : la suite
    n'était pas hermétique. Combo simulé conforme (5.8.1 + 0.39.1, versions
    réelles du labo cadrage-d29) → silence partout, sur tout hôte.

    Les tests du COMPORTEMENT du check re-simulent leurs propres versions
    après cette garde — leur patch, posé plus tard, gagne : ``TestToolchain``
    (test_park_checks), ``_patch_precheck_env`` (test_actions), et le cas
    « hôte en retard » de test_app_install qui prouve que le ⚠ reste rendu
    dans le flow d'installation réel.
    """
    monkeypatch.setattr(park_checks, "_compose_version", lambda: (5, 8, 1))
    monkeypatch.setattr(park_checks, "_buildx_version", lambda: (0, 39, 1))
