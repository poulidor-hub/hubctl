# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Le job CI ``version-sync`` (.github/workflows/test.yml) garde ce qu'il doit
garder (conception T3, task-12 §3.2).

Le dépôt se contrôle lui-même avec le module livré (``hubctl release check``,
type D : pyproject et badge README dérivés compris) ; C2/C3 sont doublés en
inline bloquant en tête de job. Lecture de texte brute : aucune dépendance
YAML, le fichier reste exécutable partout.
"""

from __future__ import annotations

import re
from pathlib import Path

RACINE = Path(__file__).resolve().parents[2]
WORKFLOW = RACINE / ".github" / "workflows" / "test.yml"


def _job_version_sync() -> str:
    """Le bloc YAML du job ``version-sync`` (de sa clé au job suivant)."""
    texte = WORKFLOW.read_text(encoding="utf-8")
    m = re.search(r"(?ms)^  version-sync:\n.*?(?=^  \w|\Z)", texte)
    assert m, "le job « version-sync » a disparu de .github/workflows/test.yml"
    return m.group(0)


def test_le_job_version_sync_existe() -> None:
    assert WORKFLOW.is_file(), ".github/workflows/test.yml absent"
    assert "version-sync:" in WORKFLOW.read_text(encoding="utf-8")


def test_c2_tete_du_changelog_egale_version_bloquant() -> None:
    job = _job_version_sync()
    assert "Tête du CHANGELOG = VERSION (C2)" in job
    pas_c2 = job.split("Tête du CHANGELOG")[1].split("- name: Entrée")[0]
    # Le PREMIER en-tête seulement (la position compte, pas la présence)…
    assert "head -n1" in pas_c2
    # … et bloquant.
    assert "exit 1" in pas_c2


def test_c3_placeholder_bloquant() -> None:
    job = _job_version_sync()
    assert "Entrée de tête rédigée (C3)" in job
    assert "À compléter" in job and "créée automatiquement par" in job


def test_le_module_se_controle_lui_meme() -> None:
    job = _job_version_sync()
    assert "python3 -m hubctl_cli release check" in job, \
        "le contrôle complet du dépôt (type D) doit passer par le module livré"


def test_c4_non_bloquant_dans_le_job() -> None:
    # C4 (ordre du CHANGELOG) reste informationnel : le mode par défaut du
    # module ne le rend pas bloquant et le job ne doit pas le durcir.
    job = _job_version_sync()
    assert "--strict" not in job
