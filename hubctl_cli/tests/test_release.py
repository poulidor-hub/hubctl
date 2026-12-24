# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de ``hubctl release`` (chantier T3, option A).

Fixtures : dépôts git réels construits sous ``/tmp/opencode/hubctl-release-tests/``
(base unique par test, nettoyée en teardown) — jamais le parc réel, jamais le
réseau (origin = clone ``--bare`` local + ``git fetch``, protocol.file autorisé
par la garde conftest), jamais docker. Chaque contrôle d'abord ROUGE, puis vert.

Rappels du cahier des charges (task-12 §3-§5) :
- ``check`` = C1..C8 lecture seule (+ C11 avec ``--staged``) ; 0 ok, 1 échec ;
- C4 (ordre CHANGELOG) est INFORMATIONNEL par défaut (22 entrées historiques
  hors d'ordre sur le parc), bloquant avec ``--strict`` ;
- ``bump`` refuse de tout faire si C1/C9/C10 sont rouges ; placeholder en tête ;
  aucun commit, aucun push, aucun tag ;
- ``pointer`` pose le gitlink par ``update-index --cacheinfo`` puis bump patch ;
- ``archive`` : > 100 Ko → garder les entrées récentes jusqu'à 50 Ko dans
  CHANGELOG.md, le reste dans CHANGELOG-ARCHIVE.md (bloc sous le titre).
"""
import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path
from unittest import mock

import pytest

from hubctl_cli import release
from hubctl_cli.__main__ import build_parser
from hubctl_cli import __main__ as m
from hubctl_cli.park_checks import Finding

# Fixtures de dépôts sous /tmp/opencode (jamais le parc réel).
FIXTURE_ROOT = Path("/tmp/opencode/hubctl-release-tests")


# ── helpers de fixtures ──────────────────────────────────────────────────


def _fresh_base(name: str) -> Path:
    base = FIXTURE_ROOT / f"{name}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    base.mkdir(parents=True)
    return base


def git(*args: str, cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    if check and r.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} → rc {r.returncode} : {r.stderr}")
    return r


def _write_files(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


def _origin_repo(name: str, files: dict[str, str]) -> tuple[Path, Path, Path]:
    """base/, base/origin.git (bare), base/work (clone de travail + fetch).

    ``work`` porte ``origin/main`` à jour (fetch local) : C8/C9 lisent les
    refs remote-tracking SANS fetch (hermétique, hors ligne)."""
    base = _fresh_base(name)
    work = base / "work"
    work.mkdir()
    git("init", cwd=work)
    _write_files(work, files)
    git("add", "-A", cwd=work)
    git("commit", "-m", "init", cwd=work)
    origin = base / "origin.git"
    git("clone", "--bare", str(work), str(origin), cwd=base)
    git("remote", "add", "origin", str(origin), cwd=work)
    git("fetch", "origin", cwd=work)
    return base, origin, work


def changelog(entries: list[str]) -> str:
    """Un CHANGELOG.md minimal : entrées '## [v] - date' séparées par ---."""
    blocks = []
    for i, v in enumerate(entries):
        blocks.append(f"## [{v}] - 23 décembre 2026\n\n### Titre {v}\n\n- détail\n")
        if i < len(entries) - 1:
            blocks.append("\n---\n\n")
    return "".join(blocks)


def readme_badge(version: str) -> str:
    return f"# X\n\n![version](https://img.shields.io/badge/version-{version}-blue)\n"


def make_type_d(name: str = "d", version: str = "0.35.7") -> Path:
    """Type D (hubctl lui-même) : VERSION + hubctl_cli/pyproject.toml + badge."""
    files = {
        "VERSION": f"{version}\n",
        "hubctl_cli/pyproject.toml": (
            '[project]\nname = "hubctl-cli"\n'
            f'version = "{version}"  # garder synchronisé avec ../VERSION\n'
        ),
        "README.md": readme_badge(version),
        "CHANGELOG.md": changelog([version, "0.35.6", "0.35.5"]),
    }
    _, _, work = _origin_repo(name, files)
    return work


def make_type_g(name: str = "g", meta_version: str = "0.107.40",
                sub_version: str = "3.149.4", init_sub: bool = False) -> Path:
    """Type G (méta) : .gitmodules + VERSION + badges + guide.js + pages.

    Sous-module ``HUB_base`` : dépôt local type E avec son propre origin
    (C8). ``init_sub`` : clone le sous-module dans le méta (comme un deploy)."""
    base = _fresh_base(name)
    sub_files = {
        "VERSION": f"{sub_version}\n",
        "pyproject.toml": f'[project]\nname = "sub"\nversion = "{sub_version}"\n',
        "README.md": readme_badge(sub_version),
        "CHANGELOG.md": changelog([sub_version, "3.149.3"]),
    }
    sub_base, sub_origin, sub_work = _origin_repo(name + "-sub", sub_files)
    sub_sha = git("rev-parse", "HEAD", cwd=sub_work).stdout.strip()
    meta = base / "work"
    meta.mkdir()
    files = {
        ".gitmodules": (
            '[submodule "HUB_base"]\n'
            f"\tpath = HUB_base\n\turl = {sub_origin}\n\tbranch = main\n"
        ),
        "VERSION": f"{meta_version}\n",
        "README.md": (
            "# Méta\n\n| Dépôt | Rôle | Version |\n|---|---|---|\n"
            f"| [`HUB`](https://github.com/poulidor-hub/HUB) | Hub | "
            f"![v](https://img.shields.io/badge/version-{sub_version}-blue) |\n"
            f"| **POULIDOR** (ce dépôt) | Méta | "
            f"![v](https://img.shields.io/badge/version-{meta_version}-blue) |\n"
        ),
        "docs/guide-hub/assets/guide.js": f'var PARC_VERSION = "{meta_version}";\n',
        "docs/guide-hub/page.html": (
            f"<p>guide <span data-parc-version>{meta_version}</span></p>\n"
        ),
        "CHANGELOG.md": changelog([meta_version, "0.107.39"]),
    }
    _write_files(meta, files)
    git("init", cwd=meta)
    git("add", "-A", cwd=meta)
    # gitlink posé comme le fera `release pointer` (update-index --cacheinfo)
    # — APRÈS le add -A (celui-ci écraserait un gitlink sans worktree)
    git("update-index", "--add", "--cacheinfo", f"160000,{sub_sha},HUB_base", cwd=meta)
    git("commit", "-m", "init méta", cwd=meta)
    origin = base / "origin.git"
    git("clone", "--bare", str(meta), str(origin), cwd=base)
    git("remote", "add", "origin", str(origin), cwd=meta)
    git("fetch", "origin", cwd=meta)
    if init_sub:
        git("clone", str(sub_origin), "HUB_base", cwd=meta)
    return meta


def make_type_a(name: str = "a", version: str = "3.149.4") -> Path:
    """Type A (HUB_base) : sync_version.py à la racine (STUB de test)."""
    stub = (
        "#!/usr/bin/env python3\n"
        "import sys\nfrom pathlib import Path\n"
        'ROOT = Path(__file__).resolve().parent\n'
        "cmd = sys.argv[1]\n"
        "if cmd == 'bump':\n"
        "    level = sys.argv[2]\n"
        "    v = (ROOT / 'VERSION').read_text().strip()\n"
        "    m, n, p = (int(x) for x in v.split('.'))\n"
        "    if level == 'patch': p += 1\n"
        "    elif level == 'minor': n, p = n + 1, 0\n"
        "    elif level == 'major': m, n, p = m + 1, 0, 0\n"
        "    new = f'{m}.{n}.{p}'\n"
        "    (ROOT / 'VERSION').write_text(new + '\\n')\n"
        "    (ROOT / 'INTEGRATION.md').write_text("
        "f'**Version** : {new}\\n**Dernière mise à jour** : test\\n')\n"
        "    html = ROOT / 'frontend' / 'public' / 'index.html'\n"
        "    html.write_text(html.read_text().replace("
        "'?v=' + v, '?v=' + new))\n"
        "elif cmd == 'sync':\n"
        "    new = (ROOT / 'VERSION').read_text().strip()\n"
        "    (ROOT / 'INTEGRATION.md').write_text("
        "f'**Version** : {new}\\n**Dernière mise à jour** : test\\n')\n"
    )
    files = {
        "VERSION": f"{version}\n",
        "sync_version.py": stub,
        "INTEGRATION.md": f"**Version** : {version}\n**Dernière mise à jour** : old\n",
        "frontend/public/index.html": (
            f'<link href="app.css?v={version}">'
            f'<span class="navbar-version">v{version}</span>\n'
        ),
        "README.md": readme_badge(version),
        "CHANGELOG.md": changelog([version, "3.149.3"]),
    }
    _, _, work = _origin_repo(name, files)
    return work


def make_type_b(name: str = "b", version: str = "2.44.3") -> Path:
    """Type B (gabarit/apps) : scripts/bump_version.py (STUB de test)."""
    stub = (
        "#!/usr/bin/env python3\n"
        "import sys, json\nfrom pathlib import Path\n"
        'ROOT = Path(__file__).resolve().parent.parent\n'
        "a = sys.argv[1]\n"
        "def sync(v):\n"
        "    pkg = ROOT / 'frontend' / 'package.json'\n"
        "    data = json.loads(pkg.read_text())\n"
        "    data['version'] = v\n"
        "    pkg.write_text(json.dumps(data, indent=2) + '\\n')\n"
        "    env = ROOT / '.env.example'\n"
        "    env.write_text(f'APP_VERSION={v}\\n')\n"
        "    (ROOT / 'backend' / 'main.py').write_text("
        "f'version = \"{v}\"\\n')\n"
        "    api = ROOT / 'docs' / 'API.md'\n"
        "    api.write_text(api.read_text().replace("
        "'badge/version-' + OLD, 'badge/version-' + v))\n"
        "OLD = (ROOT / 'VERSION').read_text().strip()\n"
        "if a == '--set':\n"
        "    (ROOT / 'VERSION').write_text(sys.argv[2] + '\\n')\n"
        "    sync(sys.argv[2])\n"
        "else:\n"
        "    v = OLD\n"
        "    m, n, p = (int(x) for x in v.split('.'))\n"
        "    if a == 'patch': p += 1\n"
        "    elif a == 'minor': n, p = n + 1, 0\n"
        "    elif a == 'major': m, n, p = m + 1, 0, 0\n"
        "    new = f'{m}.{n}.{p}'\n"
        "    (ROOT / 'VERSION').write_text(new + '\\n')\n"
        "    sync(new)\n"
    )
    files = {
        "VERSION": f"{version}\n",
        "scripts/bump_version.py": stub,
        "frontend/package.json": json.dumps({"name": "x", "version": version}) + "\n",
        "backend/main.py": f'version = "{version}"\n',
        ".env.example": f"APP_VERSION={version}\n",
        "docs/API.md": f"# API\n\n![v](https://img.shields.io/badge/version-{version}-blue)\n",
        "README.md": readme_badge(version),
        "CHANGELOG.md": changelog([version, "2.44.2"]),
    }
    _, _, work = _origin_repo(name, files)
    return work


def make_type_c(name: str = "c", version: str = "2.50.2") -> Path:
    """Type C (HUBsocle) : VERSION + scripts/sync_version.py (STUB resync)."""
    stub = (
        "#!/usr/bin/env python3\n"
        "from pathlib import Path\n"
        'ROOT = Path(__file__).resolve().parent.parent\n'
        "v = (ROOT / 'VERSION').read_text().strip()\n"
        "(ROOT / 'backend' / 'hub_socle' / '__version.py').write_text(\n"
        "    f'__version__ = \"{v}\"\\n')\n"
        "pkg = ROOT / 'frontend' / 'package.json'\n"
        "import json\n"
        "data = json.loads(pkg.read_text())\n"
        "data['version'] = v\n"
        "pkg.write_text(json.dumps(data, indent=2) + '\\n')\n"
    )
    files = {
        "VERSION": f"{version}\n",
        "scripts/sync_version.py": stub,
        "backend/hub_socle/__version.py": f'__version__ = "{version}"\n',
        "frontend/package.json": json.dumps({"name": "y", "version": version}) + "\n",
        "README.md": readme_badge(version),
        "CHANGELOG.md": changelog([version, "2.50.1"]),
    }
    _, _, work = _origin_repo(name, files)
    return work


def make_type_e(name: str = "e", version: str = "0.17.2") -> Path:
    """Type E (hub-mcp) : pyproject.toml source."""
    files = {
        "pyproject.toml": f'[project]\nname = "hub-mcp"\nversion = "{version}"\n',
        "README.md": readme_badge(version),
        "CHANGELOG.md": changelog([version, "0.17.1"]),
    }
    _, _, work = _origin_repo(name, files)
    return work


def make_type_f(name: str = "f", version: str = "0.3.9") -> Path:
    """Type F (HUBCSS) : package.json source + package-lock.json."""
    files = {
        "package.json": json.dumps(
            {"name": "@x/y", "version": version}, indent=2) + "\n",
        "package-lock.json": json.dumps(
            {"name": "@x/y", "version": version,
             "packages": {"": {"name": "@x/y", "version": version}}}, indent=2) + "\n",
        "README.md": readme_badge(version),
        "CHANGELOG.md": changelog([version, "0.3.8"]),
    }
    _, _, work = _origin_repo(name, files)
    return work


@pytest.fixture(autouse=True)
def _clean_fixtures():
    """Nettoie, sous /tmp/opencode/hubctl-release-tests, les bases créées par
    le test courant (diff d'inventaire avant/après — uuid par base)."""
    before = set(FIXTURE_ROOT.iterdir()) if FIXTURE_ROOT.is_dir() else set()
    yield
    after = set(FIXTURE_ROOT.iterdir()) if FIXTURE_ROOT.is_dir() else set()
    for p in after - before:
        shutil.rmtree(p, ignore_errors=True)


def _problems(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if not f.ok]


def _checks(findings: list[Finding]) -> dict[str, Finding]:
    return {f.check: f for f in findings}


# ── détection de type ────────────────────────────────────────────────────


@pytest.mark.parametrize("builder,kind,source", [
    (make_type_a, "A", "VERSION"),
    (make_type_b, "B", "VERSION"),
    (make_type_g, "G", "VERSION"),
    (make_type_c, "C", "VERSION"),
    (make_type_d, "D", "VERSION"),
    (make_type_e, "E", "pyproject.toml"),
    (make_type_f, "F", "package.json"),
])
def test_detect_layout_sept_types(builder, kind, source):
    root = builder()
    layout = release.detect_layout(root)
    assert layout is not None
    assert layout.kind == kind
    assert layout.source == source


def test_detect_layout_inconnu(tmp_path):
    (tmp_path / "README.md").write_text("rien")
    assert release.detect_layout(tmp_path) is None


# ── préflights (commandes mutantes) ─────────────────────────────────────


def test_preflight_refuse_hors_git(tmp_path):
    (tmp_path / "VERSION").write_text("1.2.3\n")
    findings = release.preflight(tmp_path)
    assert _problems(findings)


def test_preflight_refuse_head_detache():
    root = make_type_d("preflight-detached")
    sha = git("rev-parse", "HEAD", cwd=root).stdout.strip()
    git("checkout", "--detach", sha, cwd=root)
    findings = release.preflight(root)
    assert _problems(findings)
    assert "détach" in _problems(findings)[0].detail


def test_preflight_refuse_source_sale():
    root = make_type_d("preflight-dirty")
    (root / "VERSION").write_text("9.9.9\n")  # modifié, non commité
    findings = release.preflight(root)
    assert _problems(findings)


def test_preflight_ok_sur_clone_propre():
    root = make_type_d("preflight-clean")
    assert not _problems(release.preflight(root))


# ── C1 : source unique, x.y.z strict ────────────────────────────────────


def test_c1_source_valide():
    root = make_type_d("c1-ok")
    f = _checks(release.run_checks(root))["release.source"]
    assert f.ok and "0.35.7" in f.detail


def test_c1_source_non_semver_est_un_probleme():
    root = make_type_d("c1-bad")
    (root / "VERSION").write_text("v0.35.7\n")  # préfixe v refusé
    f = _checks(release.run_checks(root))["release.source"]
    assert not f.ok and f.remedy


def test_c1_source_absente_est_un_probleme():
    root = make_type_e("c1-missing")
    (root / "pyproject.toml").write_text('[project]\nname = "x"\n')
    f = _checks(release.run_checks(root))["release.source"]
    assert not f.ok


# ── C2 : tête du CHANGELOG ──────────────────────────────────────────────


def test_c2_tete_egale_a_la_source():
    root = make_type_d("c2-ok")
    assert _checks(release.run_checks(root))["release.changelog-head"].ok


def test_c2_tete_en_retard_est_un_probleme():
    root = make_type_d("c2-drift")
    (root / "VERSION").write_text("0.35.8\n")
    f = _checks(release.run_checks(root))["release.changelog-head"]
    assert not f.ok
    assert "0.35.7" in f.detail and "0.35.8" in f.detail


def test_c2_changelog_vide_est_un_probleme():
    root = make_type_d("c2-empty")
    (root / "CHANGELOG.md").write_text("# Changements\n")
    f = _checks(release.run_checks(root))["release.changelog-head"]
    assert not f.ok


# ── C3 : placeholder en tête ────────────────────────────────────────────


def test_c3_entree_redigee_ok():
    root = make_type_d("c3-ok")
    assert _checks(release.run_checks(root))["release.changelog-placeholder"].ok


def test_c3_marqueur_a_completer_refuse():
    """Le placeholder (le nôtre ou celui de sync_version.py) est refusé."""
    root = make_type_d("c3-kw")
    entry = ("## [0.35.8] - 23 décembre 2026\n\n### À compléter\n\n"
             "| **À compléter** | Décrivez les changements |\n\n---\n\n")
    cl = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    (root / "CHANGELOG.md").write_text(cl, encoding="utf-8")  # intact
    # insère le placeholder en tête (comme `release bump` le fera)
    first = cl.index("## [")
    (root / "CHANGELOG.md").write_text(cl[:first] + entry + cl[first:],
                                       encoding="utf-8")
    f = _checks(release.run_checks(root))["release.changelog-placeholder"]
    assert not f.ok and "À compléter" in f.detail


def test_c3_ne_regarde_que_la_tete_pas_les_anciennes_entrees():
    """Une mention « À compléter » dans une VIEILLE entrée ne bloque pas :
    C3 ne juge que l'entrée de tête."""
    root = make_type_d("c3-tete-seule")
    cl = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    cl = cl.replace("### Titre 0.35.6", "### Titre 0.35.6 — À compléter (archivé)")
    (root / "CHANGELOG.md").write_text(cl, encoding="utf-8")
    assert _checks(release.run_checks(root))["release.changelog-placeholder"].ok


# ── C4 : ordre des en-têtes (informationnel, bloquant avec --strict) ────


def test_c4_ordre_correct_est_silencieux_et_ok():
    root = make_type_d("c4-ok")
    f = _checks(release.run_checks(root))["release.changelog-order"]
    assert f.ok and not f.info


def test_c4_inversion_informationnelle_par_defaut():
    """22 entrées historiques hors d'ordre sur le parc : constat, pas échec."""
    root = make_type_d("c4-info")
    cl = changelog(["0.35.7", "0.35.9", "0.35.6"])  # 0.35.9 mal placé
    (root / "CHANGELOG.md").write_text(cl, encoding="utf-8")
    findings = release.run_checks(root)
    f = _checks(findings)["release.changelog-order"]
    assert f.ok and f.info, "C4 hors --strict : information, jamais un échec"
    assert not _problems(findings), "aucune inversion ne bloque check par défaut"


def test_c4_strict_rend_l_inversion_bloquante():
    root = make_type_d("c4-strict")
    cl = changelog(["0.35.7", "0.35.9", "0.35.6"])
    (root / "CHANGELOG.md").write_text(cl, encoding="utf-8")
    findings = release.run_checks(root, strict=True)
    f = _checks(findings)["release.changelog-order"]
    assert not f.ok and _problems(findings)


def test_c4_lit_aussi_l_archive():
    """R5 : C4 enchaîne CHANGELOG.md puis CHANGELOG-ARCHIVE.md."""
    root = make_type_d("c4-archive")
    (root / "CHANGELOG.md").write_text(changelog(["0.35.7"]))
    (root / "CHANGELOG-ARCHIVE.md").write_text(
        "# Archive\n\n" + changelog(["0.35.9", "0.35.6"]))
    f = _checks(release.run_checks(root, strict=True))["release.changelog-order"]
    assert not f.ok, "0.35.9 dans l'archive après 0.35.7 : inversion détectée"


# ── C5 : dérivés du type ────────────────────────────────────────────────


def test_c5_derives_alignes_ok():
    for builder in (make_type_a, make_type_b, make_type_c, make_type_d,
                    make_type_e, make_type_f):
        root = builder(f"c5-ok-{builder.__name__}")
        f = _checks(release.run_checks(root))["release.derivatives"]
        assert f.ok, f"{builder.__name__} : {f.detail}"


def test_c5_pyproject_derive_en_retard_type_d():
    """Le cas réel du parc : hubctl_cli/pyproject.toml en retard sur VERSION."""
    root = make_type_d("c5-drift")
    (root / "hubctl_cli/pyproject.toml").write_text(
        '[project]\nversion = "0.34.0"  # garder synchronisé\n',
        encoding="utf-8")
    f = _checks(release.run_checks(root))["release.derivatives"]
    assert not f.ok
    assert "0.34.0" in f.detail and f.remedy


def test_c5_derive_absent_est_informationnel():
    root = make_type_a("c5-absent")
    (root / "INTEGRATION.md").unlink()
    findings = release.run_checks(root)
    f = _checks(findings)["release.derivatives"]
    assert f.ok and f.info, "dérivé absent : signalé, non bloquant"


# ── C6 : badge README ───────────────────────────────────────────────────


def test_c6_badge_a_jour_ok():
    root = make_type_d("c6-ok")
    assert _checks(release.run_checks(root))["release.badge"].ok


def test_c6_badge_en_retard_est_un_probleme():
    root = make_type_d("c6-drift")
    (root / "README.md").write_text(
        readme_badge("0.33.3"), encoding="utf-8")  # cas réel du parc
    f = _checks(release.run_checks(root))["release.badge"]
    assert not f.ok and "0.33.3" in f.detail


def test_c6_sans_badge_est_informationnel():
    root = make_type_d("c6-sans")
    (root / "README.md").write_text("# X\n\nPas de badge.\n", encoding="utf-8")
    f = _checks(release.run_checks(root))["release.badge"]
    assert f.ok and f.info


def test_c6_meta_regarde_le_badge_poulidor_pas_ceux_des_sous_modules():
    """Type G : le badge ``**POULIDOR**`` est comparé à VERSION méta ; les
    badges sous-modules suivent les pointeurs (C7), jamais VERSION."""
    root = make_type_g("c6-meta")
    f = _checks(release.run_checks(root))["release.badge"]
    assert f.ok, f.detail


def test_c6_meta_badge_poulidor_en_retard():
    root = make_type_g("c6-meta-drift")
    (root / "README.md").write_text(
        "# Méta\n\n| **POULIDOR** (ce dépôt) | Méta | "
        "![v](https://img.shields.io/badge/version-0.107.34-blue) |\n",
        encoding="utf-8")
    f = _checks(release.run_checks(root))["release.badge"]
    assert not f.ok


# ── lecture seule ───────────────────────────────────────────────────────


def test_check_ne_modifie_rien():
    root = make_type_d("readonly")
    before = {p.name: p.read_bytes() for p in sorted(root.rglob("*"))
              if p.is_file() and ".git" not in p.parts}
    release.run_checks(root)
    after = {p.name: p.read_bytes() for p in sorted(root.rglob("*"))
             if p.is_file() and ".git" not in p.parts}
    assert before == after


# ── vague 2 : C7, C8, C11, archive-due, --all, --json, codes de sortie ───


def _write_c7_stub(root: Path, rc: int) -> None:
    """Stube `scripts/sync-parc-version.sh --check` (sortie contrôlée)."""
    d = root / "scripts"
    d.mkdir(exist_ok=True)
    (d / "sync-parc-version.sh").write_text(
        f'#!/bin/bash\n[ "$1" = "--check" ] && exit {rc}\necho stub\n',
        encoding="utf-8")


# ── C7 : affichage du méta (script natif) ────────────────────────────────


def test_c7_meta_sans_script_est_informationnel():
    """Le script natif absent → constat info (fixture = hors méta réel)."""
    root = make_type_g("c7-absent")
    f = _checks(release.run_checks(root))["release.display"]
    assert f.ok and f.info


def test_c7_script_en_place_et_phase_est_ok():
    root = make_type_g("c7-ok")
    _write_c7_stub(root, 0)
    f = _checks(release.run_checks(root))["release.display"]
    assert f.ok and not f.info


def test_c7_drift_d_affichage_est_un_probleme():
    root = make_type_g("c7-drift")
    _write_c7_stub(root, 1)
    f = _checks(release.run_checks(root))["release.display"]
    assert not f.ok and "sync-parc-version.sh" in (f.remedy or "")


def test_c7_hors_meta_pas_de_controle():
    root = make_type_d("c7-nonmeta")
    assert "release.display" not in _checks(release.run_checks(root))


# ── C8 : pointeurs de sous-modules ───────────────────────────────────────


def test_c8_gitlink_contenu_dans_origin_main_ok():
    root = make_type_g("c8-ok", init_sub=True)
    f = _checks(release.run_checks(root))["release.pointers"]
    assert f.ok, f.detail


def test_c8_gitlink_hors_origin_main_est_un_probleme():
    """Le cas que C8 doit relever : un pointeur oublié (commit non poussé)."""
    root = make_type_g("c8-forgotten", init_sub=True)
    sub = root / "HUB_base"
    (sub / "VERSION").write_text("3.149.5\n", encoding="utf-8")
    git("commit", "-am", "release 3.149.5 passee au pointeur, pas poussee",
        cwd=sub)
    new_sha = git("rev-parse", "HEAD", cwd=sub).stdout.strip()
    # pointer avant-coureur : le gitlink de l'index passe au sha non poussé
    git("update-index", "--cacheinfo", f"160000,{new_sha},HUB_base", cwd=root)
    f = _checks(release.run_checks(root))["release.pointers"]
    assert not f.ok and "origin/main" in f.detail


def test_c8_sous_module_non_init_est_un_probleme():
    root = make_type_g("c8-noinit")
    f = _checks(release.run_checks(root))["release.pointers"]
    assert not f.ok and "submodule update --init" in (f.remedy or "")


def test_c8_origin_main_inconnu_est_informationnel():
    root = make_type_g("c8-noorigin", init_sub=True)
    git("remote", "remove", "origin", cwd=root / "HUB_base")
    f = _checks(release.run_checks(root))["release.pointers"]
    assert f.ok and f.info, "pas d'origin/main : impossible de vérifier, pas un échec"


def test_c8_lit_l_index_pas_seulement_head():
    """C8 juge le gitlink de l'INDEX (celui que `release pointer` vient de
    poser) : pointer puis check doit être vert quand le sha est poussé."""
    root = make_type_g("c8-index", init_sub=True)
    sub = root / "HUB_base"
    (sub / "VERSION").write_text("3.149.5\n", encoding="utf-8")
    git("commit", "-am", "3.149.5", cwd=sub)
    git("push", "-q", "origin", "HEAD:main", cwd=sub)
    new_sha = git("rev-parse", "HEAD", cwd=sub).stdout.strip()
    git("update-index", "--cacheinfo", f"160000,{new_sha},HUB_base", cwd=root)
    assert _checks(release.run_checks(root))["release.pointers"].ok


def test_c8_hors_meta_pas_de_controle():
    root = make_type_d("c8-nonmeta")
    assert "release.pointers" not in _checks(release.run_checks(root))


# ── archive-due (R1) ─────────────────────────────────────────────────────


def test_archive_due_informationnel_au_dela_de_100ko():
    root = make_type_d("arch-due")
    big = changelog([f"1.2.{i}" for i in range(60, 2060)])  # > 100 Ko
    (root / "CHANGELOG.md").write_text(big, encoding="utf-8")
    size = (root / "CHANGELOG.md").stat().st_size
    assert size > release.ARCHIVE_THRESHOLD
    f = _checks(release.run_checks(root))["release.archive-due"]
    assert f.ok and f.info


def test_pas_de_archive_due_en_dessous():
    root = make_type_d("arch-undone")
    assert "release.archive-due" not in _checks(release.run_checks(root))


# ── C11 : périmètre du commit (--staged) ─────────────────────────────────


def _stage(root: Path, *paths: str) -> None:
    for p in paths:
        git("add", p, cwd=root)


def test_c11_sans_staged_pas_de_controle():
    root = make_type_d("c11-off")
    assert "release.commit-scope" not in _checks(release.run_checks(root))


def test_c11_staged_dans_le_perimetre_ok():
    """Post-bump simulé : les 4 fichiers du commit de release du type D,
    réellement modifiés (sinon l'index serait vide et C11 info)."""
    root = make_type_d("c11-ok")
    (root / "VERSION").write_text("0.35.8\n", encoding="utf-8")
    cl = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    first = cl.index("## [")
    (root / "CHANGELOG.md").write_text(
        cl[:first] + "## [0.35.8] - date\n\nentrée rédigée\n\n" + cl[first:],
        encoding="utf-8")
    (root / "hubctl_cli/pyproject.toml").write_text(
        '[project]\nname = "hubctl-cli"\nversion = "0.35.8"\n',
        encoding="utf-8")
    (root / "README.md").write_text(readme_badge("0.35.8"), encoding="utf-8")
    _stage(root, "VERSION", "CHANGELOG.md", "hubctl_cli/pyproject.toml",
           "README.md")
    f = _checks(release.run_checks(root, staged=True))["release.commit-scope"]
    assert f.ok, f.detail


def test_c11_fichier_hors_perimetre_refuse():
    root = make_type_d("c11-ko")
    (root / "docs").mkdir(exist_ok=True)
    (root / "docs" / "notes.md").write_text("à part\n", encoding="utf-8")
    _stage(root, "VERSION", "CHANGELOG.md", "docs/notes.md")
    f = _checks(release.run_checks(root, staged=True))["release.commit-scope"]
    assert not f.ok and "docs/notes.md" in f.detail and f.remedy


def test_c11_archive_ne_va_pas_dans_le_commit_de_release():
    """R4 : l'archivage se commit à part, jamais avec la release."""
    root = make_type_d("c11-archive")
    (root / release.ARCHIVE_NAME).write_text("# archive\n", encoding="utf-8")
    _stage(root, "VERSION", "CHANGELOG.md", release.ARCHIVE_NAME)
    f = _checks(release.run_checks(root, staged=True))["release.commit-scope"]
    assert not f.ok and "R4" in (f.remedy or "") + f.detail


def test_c11_meta_gitlink_et_fichiers_affiches_du_perimetre():
    """Post `release pointer` + `bump` : gitlink, VERSION, CHANGELOG, badge
    et fichiers affichés sont exactement le périmètre attendu (C11)."""
    root = make_type_g("c11-meta", init_sub=True)
    sub = root / "HUB_base"
    (sub / "VERSION").write_text("3.149.5\n", encoding="utf-8")
    git("commit", "-am", "3.149.5", cwd=sub)
    git("push", "-q", "origin", "HEAD:main", cwd=sub)
    new_sha = git("rev-parse", "HEAD", cwd=sub).stdout.strip()
    # simule l'état post-bump : tous les fichiers de release modifiés + staged
    (root / "VERSION").write_text("0.107.41\n", encoding="utf-8")
    cl = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    head = cl.index("## [")
    (root / "CHANGELOG.md").write_text(
        cl[:head] + "## [0.107.41] - date\n\nentrée\n\n" + cl[head:],
        encoding="utf-8")
    (root / "README.md").write_text(
        (root / "README.md").read_text(encoding="utf-8")
        .replace("badge/version-0.107.40-blue", "badge/version-0.107.41-blue"),
        encoding="utf-8")
    _stage(root, "VERSION", "CHANGELOG.md", "README.md",
           "docs/guide-hub/assets/guide.js", "docs/guide-hub/page.html")
    git("update-index", "--cacheinfo", f"160000,{new_sha},HUB_base", cwd=root)
    f = _checks(release.run_checks(root, staged=True))["release.commit-scope"]
    assert f.ok, f.detail


# ── --all, --json, codes de sortie ───────────────────────────────────────


def test_iter_parc_roots_meta_puis_sous_modules():
    root = make_type_g("all-roots", init_sub=True)
    roots = release.iter_parc_roots(root)
    assert roots[0] == root
    assert roots[1] == root / "HUB_base"
    assert len(roots) == 2


def test_exit_code_0_sain_1_probleme():
    ok_root = make_type_d("rc-ok")
    assert release.exit_code(release.run_checks(ok_root)) == 0
    ko_root = make_type_d("rc-ko")
    (ko_root / "VERSION").write_text("0.35.8\n", encoding="utf-8")
    assert release.exit_code(release.run_checks(ko_root)) == 1


def test_check_json_sortie_machine(capsys):
    import argparse
    root = make_type_d("json-out")
    args = argparse.Namespace(release_command="check", root=root,
                              release_all=False, staged=False, as_json=True,
                              strict=False)
    assert release.run_cli(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["kind"] == "D"
    checks = {f["check"] for f in payload["findings"]}
    assert "release.source" in checks and "release.badge" in checks


def test_check_json_probleme_sort_rc_1(capsys):
    import argparse
    root = make_type_d("json-ko")
    (root / "VERSION").write_text("0.35.8\n", encoding="utf-8")
    args = argparse.Namespace(release_command="check", root=root,
                              release_all=False, staged=False, as_json=True,
                              strict=False)
    assert release.run_cli(args) == 1


def test_check_all_en_json_couvre_meta_et_sous_module(capsys):
    import argparse
    root = make_type_g("json-all", init_sub=True)
    args = argparse.Namespace(release_command="check", root=root,
                              release_all=True, staged=False, as_json=True,
                              strict=False)
    assert release.run_cli(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, list) and len(payload) == 2
    kinds = {r["kind"] for r in payload}
    assert kinds == {"G", "E"}


# ── vague 3 : bump, pointer, archive, branchement CLI ────────────────────


def _snap(root: Path, exclude: str | None = None) -> dict[str, bytes]:
    out = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file() or ".git" in p.parts:
            continue
        rel = str(p.relative_to(root))
        if exclude and rel.startswith(exclude):
            continue
        out[rel] = p.read_bytes()
    return out


# ── bump : garde et écriture ─────────────────────────────────────────────


def test_bump_type_d_minor_flux_complet():
    root = make_type_d("bump-d")
    rc, report = release.cmd_bump(root, "minor")
    assert rc == 0
    assert (root / "VERSION").read_text().strip() == "0.36.0"
    pyproject = (root / "hubctl_cli/pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "0.36.0"' in pyproject
    assert "badge/version-0.36.0-blue" in (root / "README.md").read_text(encoding="utf-8")
    cl = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert cl.startswith("## [0.36.0]"), "l'entrée placeholder est EN TÊTE"
    assert "À compléter" in cl
    checks = _checks(report["findings"])
    assert not checks["release.changelog-placeholder"].ok, \
        "bump pose un placeholder que check refuse (contrat)"
    assert checks["release.source"].ok and checks["release.badge"].ok \
        and checks["release.derivatives"].ok
    assert sorted(report["git_add"]) == [
        "CHANGELOG.md", "README.md", "VERSION", "hubctl_cli/pyproject.toml"]


def test_bump_rattrape_badge_readme_en_retard():
    """Scénario réel 0.38.0 : le commit de release n'avait pas repris
    README.md — badge (0.34.0) en retard sur la source (0.35.7). ``release
    bump`` rattrape le badge à la CIBLE, pas à la source."""
    root = make_type_d("bump-badge-retard")
    (root / "README.md").write_text(readme_badge("0.34.0"), encoding="utf-8")
    git("commit", "-am", "badge en retard (état réel du parc)", cwd=root)
    rc, _ = release.cmd_bump(root, "patch")
    assert rc == 0
    assert "badge/version-0.35.8-blue" in \
        (root / "README.md").read_text(encoding="utf-8")


def test_bump_sans_badge_nechoue_pas():
    """Badge absent : tolérance (convention HUB_base) — le bump reste vert,
    ne touche pas README.md et ne le liste pas au git_add."""
    root = make_type_d("bump-sans-badge")
    (root / "README.md").write_text("# X\n\nPas de badge.\n", encoding="utf-8")
    git("commit", "-am", "retire le badge", cwd=root)
    rc, report = release.cmd_bump(root, "patch")
    assert rc == 0
    assert "badge/version" not in \
        (root / "README.md").read_text(encoding="utf-8")
    assert "README.md" not in report["git_add"]


def test_bump_sort_zero_malgre_le_placeholder_attendu():
    """C3 rouge après bump est le contrat (placeholder à rédiger) — le bump,
    lui, a réussi : rc 0."""
    root = make_type_d("bump-rc")
    rc, _ = release.cmd_bump(root, "patch")
    assert rc == 0


def test_bump_refuse_si_origin_en_avance_c9():
    root = make_type_d("bump-c9")
    before = _snap(root)
    (root / "VERSION").write_text("0.37.0\n", encoding="utf-8")
    git("commit", "-am", "origin pousse 0.37.0", cwd=root)
    git("push", "-q", "origin", "HEAD:main", cwd=root)
    git("reset", "--hard", "HEAD~1", cwd=root)
    rc, report = release.cmd_bump(root, "minor")  # cible 0.36.0 < origin 0.37.0
    assert rc == 1
    assert _snap(root) == before, "aucune écriture avant gardes rouges"
    assert any(not f.ok and f.check == "release.regression" for f in report["findings"])


def test_bump_refuse_collision_c10():
    root = make_type_d("bump-c10")
    cl = changelog(["0.35.7", "0.36.0", "0.35.5"])  # 0.36.0 déjà pris
    (root / "CHANGELOG.md").write_text(cl, encoding="utf-8")
    rc, report = release.cmd_bump(root, "minor")
    assert rc == 1
    assert any(not f.ok and f.check == "release.collision"
               for f in report["findings"])
    assert "0.36.0" in report["findings"][1].detail or \
        any("0.36.0" in f.detail for f in report["findings"])


def test_bump_lit_aussi_l_archive_pour_la_collision():
    """R5 : C10 cherche le numéro dans CHANGELOG.md ET l'archive."""
    root = make_type_d("bump-c10-arch")
    (root / "CHANGELOG-ARCHIVE.md").write_text(
        "# archive\n\n" + changelog(["0.36.0", "0.35.5"]), encoding="utf-8")
    rc, report = release.cmd_bump(root, "minor")
    assert rc == 1
    assert any(not f.ok and f.check == "release.collision"
               for f in report["findings"])


def test_bump_dry_run_necrit_rien():
    root = make_type_d("bump-dry")
    before = _snap(root)
    rc, report = release.cmd_bump(root, "minor", dry_run=True)
    assert rc == 0
    assert _snap(root) == before
    assert report["entry"] and "0.36.0" in report["entry"]


def test_bump_type_a_delegue_a_l_outil_natif():
    root = make_type_a("bump-a")
    rc, report = release.cmd_bump(root, "minor")
    assert rc == 0, [f.detail for f in report["findings"] if not f.ok]
    assert (root / "VERSION").read_text().strip() == "3.150.0"
    # le STUB sync_version.py a tourné (dérivés resynchronisés par le natif)
    assert "**Version** : 3.150.0" in (root / "INTEGRATION.md").read_text(encoding="utf-8")
    assert "?v=3.150.0" in (root / "frontend/public/index.html").read_text(encoding="utf-8")
    cl = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert cl.startswith("## [3.150.0]"), "entrée posée avant le bump natif"


def test_bump_type_b_delegue_avec_set_explicite():
    root = make_type_b("bump-b")
    rc, report = release.cmd_bump(root, "5.0.0")  # x.y.z explicite → --set
    assert rc == 0, [f.detail for f in report["findings"] if not f.ok]
    assert (root / "VERSION").read_text().strip() == "5.0.0"
    assert '"version": "5.0.0"' in (root / "frontend/package.json").read_text(encoding="utf-8")
    assert "APP_VERSION=5.0.0" in (root / ".env.example").read_text(encoding="utf-8")
    assert "badge/version-5.0.0-blue" in (root / "docs/API.md").read_text(encoding="utf-8")


def test_bump_type_c_hubctl_ecrit_puis_resync_natif():
    root = make_type_c("bump-c")
    rc, report = release.cmd_bump(root, "minor")
    assert rc == 0, [f.detail for f in report["findings"] if not f.ok]
    assert (root / "VERSION").read_text().strip() == "2.51.0"
    assert '__version__ = "2.51.0"' in \
        (root / "backend/hub_socle/__version.py").read_text(encoding="utf-8")
    assert '"version": "2.51.0"' in \
        (root / "frontend/package.json").read_text(encoding="utf-8")


def test_bump_type_g_ecrit_version_et_affichage():
    root = make_type_g("bump-g")
    rc, report = release.cmd_bump(root, "patch")
    assert rc == 0, [f.detail for f in report["findings"] if not f.ok]
    assert (root / "VERSION").read_text().strip() == "0.107.41"
    js = (root / "docs/guide-hub/assets/guide.js").read_text(encoding="utf-8")
    assert 'var PARC_VERSION = "0.107.41";' in js
    html = (root / "docs/guide-hub/page.html").read_text(encoding="utf-8")
    assert "data-parc-version>0.107.41<" in html
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "badge/version-0.107.41-blue" in readme  # badge POULIDOR
    assert "badge/version-3.149.4-blue" in readme, \
        "les badges sous-modules suivent les pointeurs, pas VERSION méta"


def test_bump_type_e_et_f_sources_non_version():
    e = make_type_e("bump-e")
    rc, _ = release.cmd_bump(e, "patch")
    assert rc == 0
    assert 'version = "0.17.3"' in (e / "pyproject.toml").read_text(encoding="utf-8")
    f = make_type_f("bump-f")
    rc, _ = release.cmd_bump(f, "patch")
    assert rc == 0
    pkg = json.loads((f / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((f / "package-lock.json").read_text(encoding="utf-8"))
    assert pkg["version"] == "0.3.10"
    assert lock["version"] == "0.3.10" and lock["packages"][""]["version"] == "0.3.10"


def test_bump_niveau_invalide_rc_2():
    root = make_type_d("bump-bad")
    rc, report = release.cmd_bump(root, "hebdomadaire")
    assert rc == 2 and not report["files"]


def test_bump_preflight_bloque_et_necrit_rien():
    root = make_type_d("bump-preflight")
    (root / "VERSION").write_text("9.9.9\n", encoding="utf-8")  # source sale
    before = _snap(root)
    rc, report = release.cmd_bump(root, "patch")
    assert rc == 1 and _snap(root) == before
    assert any(f.check == "release.preflight" and not f.ok
               for f in report["findings"])


# ── pointer : gitlink méta + bump patch ──────────────────────────────────


def _sub_release(root: Path, new_version: str, *, push: bool) -> str:
    sub = root / "HUB_base"
    (sub / "VERSION").write_text(f"{new_version}\n", encoding="utf-8")
    git("commit", "-am", f"release {new_version}", cwd=sub)
    if push:
        git("push", "-q", "origin", "HEAD:main", cwd=sub)
    return git("rev-parse", "HEAD", cwd=sub).stdout.strip()


def test_pointer_pose_le_gitlink_puis_bumpe_patch():
    root = make_type_g("ptr-ok", init_sub=True)
    new_sha = _sub_release(root, "3.149.5", push=True)
    rc, report = release.cmd_pointer(root, ["HUB_base"])
    assert rc == 0, [f.detail for f in report["findings"] if not f.ok]
    staged = git("ls-files", "-s", "--", "HUB_base", cwd=root).stdout
    assert new_sha in staged, "gitlink de l'index = nouveau sha"
    assert (root / "VERSION").read_text().strip() == "0.107.41"
    assert (root / "CHANGELOG.md").read_text(encoding="utf-8").startswith("## [0.107.41]")
    assert "HUB_base" in report["git_add"]
    # C8 doit passer au check : le nouveau sha est sur origin/main
    checks = _checks(release.run_checks(root))
    assert checks["release.pointers"].ok


def test_pointer_refuse_un_sha_pas_sur_origin_main():
    """Le cas « pointeur oublié » : rien n'est écrit si le sha n'est pas poussé."""
    root = make_type_g("ptr-nosha", init_sub=True)
    before = _snap(root, exclude="HUB_base")
    _sub_release(root, "3.149.5", push=False)
    rc, report = release.cmd_pointer(root, ["HUB_base"])
    assert rc == 1
    assert _snap(root, exclude="HUB_base") == before, \
        "aucun gitlink posé, aucun bump"
    assert any(not f.ok for f in report["findings"])


def test_pointer_sous_module_inconnu_necrit_rien():
    root = make_type_g("ptr-unknown", init_sub=True)
    before = _snap(root)
    rc, report = release.cmd_pointer(root, ["inconnu"])
    assert rc == 1 and _snap(root) == before


def test_pointer_liste_virgule_resolution_nom_ou_chemin():
    root = make_type_g("ptr-comma", init_sub=True)
    new_sha = _sub_release(root, "3.149.5", push=True)
    rc, report = release.cmd_pointer(root, ["HUB_base,HUB_base"])
    assert rc == 0
    assert new_sha in git("ls-files", "-s", "--", "HUB_base",
                          cwd=root).stdout


def test_pointer_dry_run_necrit_rien():
    root = make_type_g("ptr-dry", init_sub=True)
    before = _snap(root, exclude="HUB_base")
    _sub_release(root, "3.149.5", push=True)
    rc, report = release.cmd_pointer(root, ["HUB_base"], dry_run=True)
    assert rc == 0 and _snap(root, exclude="HUB_base") == before
    assert "update-index" in (report["plan"] or ""), \
        "le plan montre la commande exacte update-index --cacheinfo"


def test_pointer_hors_meta_refuse():
    root = make_type_d("ptr-nonmeta")
    rc, report = release.cmd_pointer(root, ["x"])
    assert rc == 1 and any(not f.ok for f in report["findings"])


# ── archive (R1–R6) ──────────────────────────────────────────────────────


def test_archive_en_dessous_du_seuil_ne_rien_fait():
    root = make_type_d("arch-small")
    before = _snap(root)
    rc, report = release.cmd_archive(root)
    assert rc == 0 and _snap(root) == before
    assert report["moved"] == 0


def test_archive_deplace_les_vieilles_entrees():
    root = make_type_d("arch-move")
    # ordre réel d'un CHANGELOG : décroissant, la tête reste = version source
    (root / "CHANGELOG.md").write_text(
        changelog(["0.35.7"] + [f"1.2.{i}" for i in range(2059, 59, -1)]),
        encoding="utf-8")
    rc, report = release.cmd_archive(root)
    assert rc == 0 and report["moved"] > 0
    kept = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    arch = (root / "CHANGELOG-ARCHIVE.md").read_text(encoding="utf-8")
    assert (root / "CHANGELOG.md").stat().st_size <= release.ARCHIVE_THRESHOLD * 2
    assert len(kept) < release.ARCHIVE_TARGET + 4096, \
        "les entrées gardées tiennent sous ~50 Ko"
    assert "CHANGELOG-ARCHIVE.md" in kept, "lien vers l'archive en bas (R5)"
    assert arch.startswith("# "), "l'archive a un titre (R3)"
    first_arch = release.HEAD_ENTRY_RE.search(arch)
    assert first_arch, "le bloc déplacé est inséré sous le titre (R3)"
    assert kept.index("## [") < kept.index("CHANGELOG-ARCHIVE.md"), \
        "le lien est après les entrées gardées"
    # la plus vieille entrée gardée est plus récente que la 1re archivée
    kept_versions = [v for v, _ in release._entries(kept)]
    arch_versions = [v for v, _ in release._entries(arch)]
    assert release._vkey(kept_versions[-1]) > release._vkey(arch_versions[0])
    assert "1.2.60" in arch, "les en-têtes sont recopiés tels quels (R3)"
    # le check passe après archivage (C2/C3 intacts, archive-due parti)
    assert release.exit_code(release.run_checks(root)) == 0


def test_archive_dry_run_necrit_rien():
    root = make_type_d("arch-dry")
    (root / "CHANGELOG.md").write_text(
        changelog([f"1.2.{i}" for i in range(2059, 59, -1)]), encoding="utf-8")
    before = _snap(root)
    rc, report = release.cmd_archive(root, dry_run=True)
    assert rc == 0 and _snap(root) == before and report["moved"] > 0


def test_archive_existant_recoit_le_bloc_sous_son_titre():
    root = make_type_d("arch-append")
    (root / "CHANGELOG.md").write_text(
        changelog([f"1.2.{i}" for i in range(2059, 59, -1)]), encoding="utf-8")
    release.cmd_archive(root)
    # re-gonfle et re-archive : le bloc va SOUS le titre, au-dessus de l'existant
    (root / "CHANGELOG.md").write_text(
        changelog([f"2.4.{i}" for i in range(2059, 9, -1)]), encoding="utf-8")
    rc, report = release.cmd_archive(root)
    assert rc == 0
    arch = (root / "CHANGELOG-ARCHIVE.md").read_text(encoding="utf-8")
    first = release.HEAD_ENTRY_RE.search(arch)
    assert first.group(1).startswith("2.4."), \
        "le nouveau bloc est inséré juste sous le titre (R3)"


# ── écritures atomiques (revue I1) ───────────────────────────────────────


def test_ecriture_interrompue_laisse_le_fichier_intact():
    """I1 : un crash entre l'écriture du temporaire et ``os.replace`` ne
    peut plus tronquer la cible — l'original reste entier, le temporaire
    est nettoyé, l'erreur remonte."""
    root = make_type_d("atomic-crash")
    before = (root / "CHANGELOG.md").read_bytes()
    with mock.patch.object(release.os, "replace",
                           side_effect=InterruptedError("crash simulé")):
        with pytest.raises(InterruptedError):
            release.insert_entry(root, "9.9.9")
    assert (root / "CHANGELOG.md").read_bytes() == before, \
        "le fichier original reste intact si l'écriture échoue avant replace"
    assert list(root.rglob("*.hubctl-tmp")) == [], "pas de temporaire restant"


def test_insert_entry_refuse_le_double_et_necrit_pas():
    """I1 : le bloc inséré doit apparaître exactement UNE fois dans le
    résultat — une reprise (même version rejouée le même jour) est
    refusée AVANT écriture et ne duplique jamais l'entrée."""
    root = make_type_d("atomic-dup")
    v = "0.35.7"
    assert release.insert_entry(root, v)
    once = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert once.count(release._bump_placeholder(v, None)) == 1
    with pytest.raises(AssertionError, match="exactement une fois"):
        release.insert_entry(root, v)  # même jour, même version → bloc identique
    assert (root / "CHANGELOG.md").read_text(encoding="utf-8") == once, \
        "le fichier reste à l'état du 1er appel"


def test_archive_bloque_la_reprise_apres_crash_entre_deux_ecritures():
    """I1 : fenêtre de crash après le replace de l'archive mais avant
    celui du CHANGELOG — une reprise refuse (constat problème) au lieu
    de ré-insérer le bloc en double dans l'archive."""
    root = make_type_d("arch-crash")
    gonfle = changelog(["0.35.7"] + [f"1.2.{i}" for i in range(2059, 59, -1)])
    (root / "CHANGELOG.md").write_text(gonfle, encoding="utf-8")
    assert release.cmd_archive(root)[0] == 0
    archive_apres = (root / "CHANGELOG-ARCHIVE.md").read_bytes()
    (root / "CHANGELOG.md").write_text(gonfle, encoding="utf-8")  # crash simulé
    rc, report = release.cmd_archive(root)
    assert rc == 1 and any(not f.ok for f in report["findings"]), \
        "la reprise est refusée, pas dupliquée"
    assert (root / "CHANGELOG-ARCHIVE.md").read_bytes() == archive_apres, \
        "l'archive reste intacte (aucune seconde insertion)"


def test_toutes_les_ecritures_passent_par_le_remplacement_atomique():
    """I1 : CHAQUE écriture du module passe par le helper atomique
    (temporaire au même emplacement + os.replace) — espion sur un bump
    complet (type D) puis une archive, et aucun temporaire restant."""
    root = make_type_d("atomic-spy")
    (root / "CHANGELOG.md").write_text(
        changelog(["0.35.7"] + [f"1.2.{i}" for i in range(2059, 59, -1)]),
        encoding="utf-8")
    ecrites: list[str] = []
    reel = release._atomic_write

    def espion(path, content):
        ecrites.append(Path(path).name)
        return reel(path, content)

    with mock.patch.object(release, "_atomic_write", espion):
        assert release.cmd_bump(root, "patch")[0] == 0
        rc, report = release.cmd_archive(root)
        assert rc == 0 and report["moved"] > 0
    noms = sorted(ecrites)
    for attendu in ("CHANGELOG.md", "VERSION", "pyproject.toml", "README.md",
                    "CHANGELOG-ARCHIVE.md"):
        assert attendu in noms, f"{attendu} doit passer par _atomic_write"
    assert list(root.rglob("*.hubctl-tmp")) == []


# ── branchement CLI (parseur + dispatch) ─────────────────────────────────


def test_parser_release_sous_commandes():
    p = build_parser()
    a = p.parse_args(["release", "check", "--root", "/x", "--staged",
                      "--json", "--strict"])
    assert a.command == "release" and a.release_command == "check"
    assert str(a.root) == "/x" and a.staged and a.as_json and a.strict
    b = p.parse_args(["release", "bump", "minor", "--titre", "T", "--dry-run"])
    assert b.release_command == "bump" and b.level == "minor"
    assert b.titre == "T" and b.dry_run
    c = p.parse_args(["release", "pointer", "HUB_base,HUBsocle", "--dry-run"])
    assert c.release_command == "pointer" and c.submodules == ["HUB_base,HUBsocle"]
    d = p.parse_args(["release", "pointer", "A", "B"])
    assert d.submodules == ["A", "B"]
    e = p.parse_args(["release", "archive"])
    assert e.release_command == "archive" and e.dry_run is False


def test_release_sans_sous_commande_rc_2(capsys, monkeypatch):
    monkeypatch.setattr(m, "_interactive", lambda: False)
    assert m.main(["release"]) == 2
    out = capsys.readouterr().out
    assert "check" in out and "bump" in out


def test_dispatch_release_appelle_run_cli(monkeypatch):
    from hubctl_cli import release as rel
    spy = mock.Mock(return_value=0)
    monkeypatch.setattr(rel, "run_cli", spy)
    assert m.main(["release", "check"]) == 0
    spy.assert_called_once()
    assert spy.call_args[0][0].release_command == "check"


def test_run_cli_bump_niveau_invalide_est_un_usage(capsys):
    import argparse
    args = argparse.Namespace(release_command="bump", level="hebdo",
                              root=None, titre=None, dry_run=False)
    assert release.run_cli(args) == 2


# ── faux positifs trouvés sur le parc réel (validation --all) ────────────


def test_c5_package_lock_ne_juge_pas_les_versions_des_dependances():
    """Ancre générique sur package-lock = faux positifs (versions des deps
    du vrai HUBCSS). Seules racine et packages[""] sont jugées."""
    root = make_type_f("c5-lock")
    lock = json.loads((root / "package-lock.json").read_text(encoding="utf-8"))
    lock["node_modules/react"] = {"version": "19.3.1"}
    lock["packages"]["node_modules/react"] = {"version": "19.3.1"}
    (root / "package-lock.json").write_text(
        json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    f = _checks(release.run_checks(root))["release.derivatives"]
    assert f.ok, f.detail


def test_c5_package_lock_dedracine_est_un_probleme():
    root = make_type_f("c5-lock-bad")
    lock = json.loads((root / "package-lock.json").read_text(encoding="utf-8"))
    lock["version"] = "0.3.8"  # racine en retard sur package.json 0.3.9
    (root / "package-lock.json").write_text(
        json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    f = _checks(release.run_checks(root))["release.derivatives"]
    assert not f.ok and "0.3.8" in f.detail


def test_c5_backend_main_mode_app_version_est_legitime():
    """bump_version.py : version=APP_VERSION dans backend/main.py est un mode
    supporté (« ✅ version via APP_VERSION ») — pas une dérive."""
    root = make_type_b("c5-appversion")
    (root / "backend/main.py").write_text(
        'version = APP_VERSION  # lu depuis VERSION\n', encoding="utf-8")
    findings = release.run_checks(root)
    f = _checks(findings)["release.derivatives"]
    assert f.ok and f.info, "ancre absente = informationnel, jamais bloquant"
    assert not _problems(findings)
