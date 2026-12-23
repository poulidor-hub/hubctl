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

import pytest

from hubctl_cli import release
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
    root = make_type_d("c11-ok")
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
