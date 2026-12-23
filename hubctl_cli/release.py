# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""``hubctl release`` — gardes de version du parc (chantier T3, option A).

Industrialise la procédure du skill ``release-on-main`` : contrôle de la
cohérence version/CHANGELOG/dérivés/badge/pointeurs, bump gardé, pointeur
méta, archivage des CHANGELOGs. Conception : ``task-12-proposition-t3-release.md``
(contrôles C1–C11, dessin §4, archivage §5.2).

Principes :

- **Lecture seule par défaut** : ``release check`` ne touche à rien ; un
  constat par contrôle, style :class:`~hubctl_cli.park_checks.Finding`
  (``remedy`` = commande exacte à copier).
- **Position, jamais présence** : la TÊTE du CHANGELOG (premier ``## [v]``)
  est comparée à la source ; l'ordre des en-têtes (C4) est INFORMATIONNEL
  par défaut (22 entrées historiques hors d'ordre sur le parc) et bloquant
  avec ``--strict``.
- **Pas de duplication des outils natifs** : le contrôle les appelle
  (C7 : ``sync-parc-version.sh --check``) et le bump délègue l'écriture à
  l'écrivain du type (A : ``sync_version.py``, B : ``bump_version.py``,
  C : ``scripts/sync_version.py`` après écriture de VERSION par hubctl) ;
  hubctl n'écrit seul que ce que personne ne couvre (badge, types D/E/F/G).
- **L'entrée d'abord, le bump ensuite** : le placeholder inséré EN TÊTE fait
  que les outils natifs le datent au lieu d'insérer (le défaut d'insertion
  en 2e position de ``HUB_base/sync_version.py`` est corrigé en amont).
- **Aucun commit, aucun push, aucun tag** : la release reste un geste du
  mainteneur ; ``bump``/``pointer`` affichent le ``git add`` exact.
- **Refus hors développement** : les commandes mutantes exigent un dépôt
  git, une branche attachée et une source propre (check, lecture seule,
  reste utilisable partout).

Non-objectifs (conception §4) : rédiger les entrées (``bump`` pose un
placeholder que ``check`` refuse), déduire le niveau de bump, poser des
tags, lire ``.env``/secrets/certificats.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from hubctl_cli.park_checks import Finding

# ── constantes de la conception (§5.2 : archivage) ───────────────────────

ARCHIVE_THRESHOLD = 100 * 1024   # R1 : check signale au-delà de 100 Ko
ARCHIVE_TARGET = 50 * 1024       # R2 : garder les entrées récentes jusqu'à 50 Ko
ARCHIVE_NAME = "CHANGELOG-ARCHIVE.md"

SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
HEAD_ENTRY_RE = re.compile(r"(?m)^## \[(\d+\.\d+\.\d+)\]")

# Marqueurs de placeholder (C3) : le nôtre et celui de HUB_base/sync_version.py
PLACEHOLDER_MARKERS = ("À compléter", "créée automatiquement par")

MONTHS_FR = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet",
             "août", "septembre", "octobre", "novembre", "décembre")

# ── écritures atomiques (revue I1) ───────────────────────────────────────


def _atomic_write(path: Path, content: str) -> None:
    """Écriture atomique : le contenu est écrit dans un fichier temporaire
    AU MÊME emplacement (donc même filesystem), puis ``os.replace`` — un
    renommage atomique. Une interruption (Ctrl-C, disque plein, erreur
    d'encodage) laisse la cible intacte au lieu de la tronquer (un
    CHANGELOG de plusieurs centaines de Ko n'est jamais perdu) et le
    temporaire est nettoyé. TOUTE écriture du module passe par ici."""
    tmp = path.with_name(f"{path.name}.hubctl-tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise

# ── dérivés contrôlés (C5) par type (conception §4) ─────────────────────
# ancre = regex dont le groupe 1 est la version ; plusieurs correspondances
# attendues si ``multiple`` (les ?v= de index.html, les pages du méta).

@dataclass
class DerivSpec:
    path: str
    anchors: tuple[re.Pattern, ...]
    multiple: bool = False


ASSET_VERSION_RE = re.compile(r"(\?v=)(?P<v>\d+\.\d+\.\d+)")
NAVBAR_VERSION_RE = re.compile(r'(class="navbar-version[^"]*"[^>]*>\s*v)(?P<v>\d+\.\d+\.\d+)')
MAIN_PY_VERSION_RE = re.compile(r'(version\s*=\s*["\'])(?P<v>\d+\.\d+\.\d+)(["\'])')
APP_VERSION_RE = re.compile(r"(?m)^(APP_VERSION=)(?P<v>\d+\.\d+\.\d+)$")
PYPROJECT_VERSION_RE = re.compile(r'(?m)^(version\s*=\s*")(?P<v>\d+\.\d+\.\d+)(")')
PACKAGE_VERSION_RE = re.compile(r'("version"\s*:\s*")(?P<v>\d+\.\d+\.\d+)(")')
PY_VERSION_RE = re.compile(r'^(__version__\s*=\s*")(?P<v>\d+\.\d+\.\d+)(")', re.M)
BADGE_VERSION_RE = re.compile(r"badge/version-(?P<v>\d+\.\d+\.\d+)-blue")
PARC_JS_VERSION_RE = re.compile(r'(var PARC_VERSION = ")(?P<v>\d+\.\d+\.\d+)(")')
PARC_ATTR_RE = re.compile(r"(data-parc-version>)(?P<v>\d+\.\d+\.\d+)(<)")
INTEGRATION_VERSION_RE = re.compile(r"(\*\*Version\*\*\s*:\s*)(?P<v>\d+\.\d+\.\d+)")

DERIVATIVES: dict[str, tuple[DerivSpec, ...]] = {
    "A": (DerivSpec("INTEGRATION.md", (INTEGRATION_VERSION_RE,)),
          DerivSpec("frontend/public/index.html",
                    (ASSET_VERSION_RE, NAVBAR_VERSION_RE), multiple=True)),
    "B": (DerivSpec("frontend/package.json", (PACKAGE_VERSION_RE,)),
          DerivSpec("backend/main.py", (MAIN_PY_VERSION_RE,)),
          DerivSpec(".env.example", (APP_VERSION_RE,)),
          DerivSpec("docs/API.md", (BADGE_VERSION_RE,))),
    # G : les fichiers affichés sont contrôlés par C7 (script natif) et le
    # badge méta par C6 ; guide.js / pages data-parc-version sont réécrits
    # par le bump et revus par C7 — pas de double contrôle C5.
    "G": (),
    "D": (DerivSpec("hubctl_cli/pyproject.toml", (PYPROJECT_VERSION_RE,)),),
    "C": (DerivSpec("backend/hub_socle/__version.py", (PY_VERSION_RE,)),
          DerivSpec("frontend/package.json", (PACKAGE_VERSION_RE,))),
    "E": (),
    # package-lock.json a son contrôle dédié (versions racine + packages[""],
    # jamais celles des dépendances) — voir check_package_lock.
    "F": (),
}


@dataclass
class Layout:
    """Type de dépôt détecté (conception §4, ordre de détection respecté)."""

    kind: str      # A, B, C, D, E, F, G
    root: Path
    source: str    # chemin relatif de la source de version

    @property
    def source_path(self) -> Path:
        return self.root / self.source

    @property
    def label(self) -> str:
        return {
            "A": "sync_version (HUB_base)",
            "B": "bump_version (gabarit/apps)",
            "C": "socle (HUBsocle)",
            "D": "hubctl",
            "E": "pyproject (hub-mcp)",
            "F": "package.json (HUBCSS)",
            "G": "méta (pointeurs)",
        }[self.kind]


# ── helpers git (lecture ; zéro fetch — les refs remote-tracking font foi) ─


def _run(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(list(args), cwd=str(cwd), capture_output=True,
                              text=True)
    except FileNotFoundError:
        # cwd absent (sous-module non initialisé, etc.) : échec explicite,
        # jamais une exception traverse le contrôle.
        r = subprocess.CompletedProcess(args, returncode=128)
        r.stdout, r.stderr = "", f"chemin inexistant : {cwd}"
        return r


def _git_out(*args: str, cwd: Path) -> str | None:
    r = _run(*args, cwd=cwd)
    return r.stdout.strip() if r.returncode == 0 else None


# ── détection du type (conception §4 : ordre A, B, G, D, C, E, F) ─────────


def _makefile_has_bump_patch(root: Path) -> bool:
    mk = root / "Makefile"
    if not mk.is_file():
        return False
    return bool(re.search(r"(?m)^bump-patch\s*:", mk.read_text(encoding="utf-8")))


def _pyproject_version(path: Path) -> str | None:
    if not path.is_file():
        return None
    m = re.search(r'(?m)^version\s*=\s*"(\d+\.\d+\.\d+)"', path.read_text(encoding="utf-8"))
    return m.group(1) if m else None


def _package_json_version(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    v = data.get("version") if isinstance(data, dict) else None
    return v if isinstance(v, str) and SEMVER_RE.match(v) else None


def detect_layout(root: Path) -> Layout | None:
    """Détecte le type du dépôt racine (conception §4). ``None`` = inconnu."""
    root = Path(root)
    has = lambda *parts: (root.joinpath(*parts)).exists()  # noqa: E731

    if has("sync_version.py"):
        return Layout("A", root, "VERSION")
    if has("scripts", "bump_version.py") or _makefile_has_bump_patch(root):
        return Layout("B", root, "VERSION")
    if has(".gitmodules") and has("VERSION"):
        return Layout("G", root, "VERSION")
    if has("hubctl_cli", "pyproject.toml") and has("VERSION"):
        return Layout("D", root, "VERSION")
    if has("VERSION") and has("scripts", "sync_version.py"):
        return Layout("C", root, "VERSION")
    if _pyproject_version(root / "pyproject.toml"):
        return Layout("E", root, "pyproject.toml")
    if _package_json_version(root / "package.json"):
        return Layout("F", root, "package.json")
    return None


# ── lecture de la source ──────────────────────────────────────────────────


def read_source_version(layout: Layout) -> str | None:
    """Version de la source, ``None`` si absente ou non x.y.z stricte."""
    p = layout.source_path
    if not p.is_file():
        return None
    raw = p.read_text(encoding="utf-8").strip()
    if layout.kind == "E":
        return _pyproject_version(p)
    if layout.kind == "F":
        return _package_json_version(p)
    return raw if SEMVER_RE.match(raw) else None


def bump_level(current: str, level: str) -> str:
    """patch|minor|major → numéro cible (x.y.z explicite : tel quel)."""
    if SEMVER_RE.match(level):
        return level
    major, minor, patch = (int(x) for x in current.split("."))
    if level == "patch":
        return f"{major}.{minor}.{patch + 1}"
    if level == "minor":
        return f"{major}.{minor + 1}.0"
    if level == "major":
        return f"{major + 1}.0.0"
    raise ValueError(f"niveau inconnu : {level}")


def _date_fr(d: datetime | None = None) -> str:
    d = d or datetime.now()
    return f"{d.day} {MONTHS_FR[d.month - 1]} {d.year}"


# ── parsing CHANGELOG ─────────────────────────────────────────────────────


def _changelog_paths(root: Path) -> list[Path]:
    """CHANGELOG.md puis archive (R5 : C4 et C10 lisent les deux)."""
    paths = [root / "CHANGELOG.md"]
    archive = root / ARCHIVE_NAME
    if archive.is_file():
        paths.append(archive)
    return paths


def _entries(text: str) -> list[tuple[str, str]]:
    """Entrées d'un CHANGELOG : [(version, bloc)] — en-têtes recopiés tels quels."""
    matches = list(HEAD_ENTRY_RE.finditer(text))
    out = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        out.append((m.group(1), text[m.start():end]))
    return out


def _versions_in_order(root: Path) -> list[str]:
    """En-têtes dans l'ordre de lecture : CHANGELOG.md, puis archive (R5)."""
    out: list[str] = []
    for path in _changelog_paths(root):
        if path.is_file():
            out.extend(v for v, _ in _entries(path.read_text(encoding="utf-8")))
    return out


def _vkey(v: str) -> tuple[int, int, int]:
    return tuple(int(x) for x in v.split("."))  # type: ignore[return-value]


def _bump_placeholder(version: str, titre: str | None) -> str:
    """Entrée placeholder posée EN TÊTE par ``bump`` (marqueur C3 « À
    compléter ») — définition unique, partagée par insert_entry et le
    rapport de bump."""
    title = titre or "À compléter"
    return (f"## [{version}] - {_date_fr()}\n\n"
            f"### {title}\n\n"
            f"> ⚠️ Entrée posée par `hubctl release bump` — À compléter avant "
            f"le commit (`hubctl release check` reste rouge tant que l'entrée "
            f"n'est pas rédigée).\n\n---\n\n")


def insert_entry(root: Path, version: str, *, titre: str | None = None) -> bool:
    """Insère l'entrée placeholder EN TÊTE (avant le premier ``## [``).

    Le corps contient volontairement un marqueur « À compléter » : C3
    (``release check``) reste rouge jusqu'à rédaction — c'est le contrat
    ``bump``/``check`` (conception §4, non-objectifs).
    """
    path = root / "CHANGELOG.md"
    content = path.read_text(encoding="utf-8") if path.is_file() else "# Changements\n\n"
    entry = _bump_placeholder(version, titre)
    m = HEAD_ENTRY_RE.search(content)
    if m:
        new = content[:m.start()] + entry + content[m.start():]
    else:
        new = content.rstrip("\n") + "\n\n" + entry
    # Garde anti-duplication (revue I1) : le bloc inséré doit apparaître
    # EXACTEMENT une fois dans le résultat — vérifié AVANT l'écriture, une
    # reprise après crash ne doit jamais ré-insérer l'entrée.
    fois = new.count(entry)
    assert fois == 1, (
        f"bloc {version} présent {fois} fois dans le résultat — écriture "
        f"refusée : le bloc inséré doit apparaître exactement une fois")
    _atomic_write(path, new)
    return True


def _info(check: str, detail: str) -> Finding:
    """Constat d'information : rapporté, jamais un problème (convention
    park_checks : un constat info est toujours ok=True)."""
    return Finding(check=check, ok=True, detail=detail, info=True)


# ── C5 : lecture/écriture générique des dérivés ───────────────────────────


def _deriv_versions(path: Path, spec: DerivSpec) -> list[str] | None:
    """Versions vues aux ancres du dérivé ; ``[]`` = ancre absente ;
    ``None`` = fichier absent."""
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    out: list[str] = []
    for anchor in spec.anchors:
        out.extend(m.group("v") for m in anchor.finditer(text))
    return out


def _deriv_write(path: Path, spec: DerivSpec, new: str) -> bool:
    """Réécrit les ancres du dérivé avec ``new``. Retourne True si écrit."""
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    out = text
    for anchor in spec.anchors:
        out = anchor.sub(lambda m: m.group(0).replace(m.group("v"), new), out)
    if out != text:
        _atomic_write(path, out)
        return True
    return False


# ── C6 : badge README ─────────────────────────────────────────────────────

POULIDOR_LINE_RE = re.compile(r"\*\*POULIDOR\*\*")
SUB_BADGE_LINE_RE = re.compile(r"\]\(https://github\.com/poulidor-hub/[^)]+\)")


def _readme_badge_version(root: Path, kind: str) -> str | None:
    """Version affichée par le badge README ; None = pas de badge.

    Type G : le badge de la ligne ``**POULIDOR**`` (VERSION méta) — les
    badges des sous-modules suivent les pointeurs (C7), pas VERSION.
    Autres types : premier badge du fichier."""
    readme = root / "README.md"
    if not readme.is_file():
        return None
    lines = readme.read_text(encoding="utf-8").splitlines()
    if kind == "G":
        for line in lines:
            if POULIDOR_LINE_RE.search(line):
                m = BADGE_VERSION_RE.search(line)
                return m.group(1) if m else None
        return None
    for line in lines:
        m = BADGE_VERSION_RE.search(line)
        if m:
            return m.group(1)
    return None


def badge_file_for(root: Path, kind: str) -> Path | None:
    """Fichier badge à réécrire pour ce type (None = rien à faire)."""
    if (root / "README.md").is_file() and _readme_badge_version(root, kind) is not None:
        return root / "README.md"
    return None


def update_badge(root: Path, kind: str, new: str) -> bool:
    """Met le badge README à la version cible. False = pas de badge.

    Type G : seule la ligne ``**POULIDOR**`` est réécrite (les badges des
    sous-modules suivent les pointeurs, pas VERSION)."""
    readme = badge_file_for(root, kind)
    if readme is None:
        return False
    text = readme.read_text(encoding="utf-8")
    if kind == "G":
        lines = []
        for line in text.splitlines(keepends=True):
            if POULIDOR_LINE_RE.search(line):
                line = BADGE_VERSION_RE.sub(f"badge/version-{new}-blue", line)
            lines.append(line)
        new_text = "".join(lines)
    else:
        new_text = BADGE_VERSION_RE.sub(f"badge/version-{new}-blue", text, count=1)
    if new_text != text:
        _atomic_write(readme, new_text)
        return True
    return False


# ── préflight des commandes mutantes ──────────────────────────────────────


def preflight(root: Path) -> list[Finding]:
    """Refus hors développement (conception §4, non-objectifs) : dépôt git,
    branche attachée, fichier source propre. ``check`` n'y passe pas."""
    root = Path(root)
    findings: list[Finding] = []
    if not ((root / ".git").exists() or (root / ".git").is_file()):
        findings.append(Finding(
            check="release.preflight", ok=False,
            detail=f"{root} n'est pas un dépôt git — hubctl release ne sert "
                   "que sur un checkout de développement",
            remedy="placez-vous à la racine du dépôt (ou --root D)"))
        return findings
    branch = _git_out("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=root)
    if branch == "HEAD":
        findings.append(Finding(
            check="release.preflight", ok=False,
            detail="HEAD détaché — une release se prépare sur une branche",
            remedy="git checkout main (ou une branche de release)"))
        return findings
    layout = detect_layout(root)
    if layout is not None:
        r = _run("git", "status", "--porcelain", "--", layout.source, cwd=root)
        if r.returncode == 0 and r.stdout.strip():
            findings.append(Finding(
                check="release.preflight", ok=False,
                detail=f"{layout.source} est modifié sans être commité — "
                       "le bump partirait d'une source sale",
                remedy=f"commitez ou annulez {layout.source} avant le bump"))
    return findings


# ── contrôles C1–C8, C11, archive-due ────────────────────────────────────


def check_source(layout: Layout) -> Finding:  # C1
    raw = layout.source_path.read_text(encoding="utf-8").strip() \
        if layout.source_path.is_file() else None
    version = read_source_version(layout)
    if version is None:
        return Finding(
            check="release.source", ok=False,
            detail=f"source {layout.source} absente ou non x.y.z stricte"
                   + (f" (trouvé : « {raw} »)" if raw else ""),
            remedy=f"alignez {layout.source} sur un numéro x.y.z strict")
    return Finding(
        check="release.source", ok=True,
        detail=f"source {layout.source} = {version} "
               f"(type {layout.kind} : {layout.label})")


def check_changelog_head(root: Path, layout: Layout, version: str) -> Finding:  # C2
    """Le PREMIER ``## [`` du CHANGELOG.md (jamais l'archive) = source."""
    path = root / "CHANGELOG.md"
    if not path.is_file():
        return Finding(check="release.changelog-head", ok=False,
                       detail="CHANGELOG.md absent",
                       remedy="créez CHANGELOG.md avec l'entrée de la version")
    entries = _entries(path.read_text(encoding="utf-8"))
    if not entries:
        return Finding(check="release.changelog-head", ok=False,
                       detail="CHANGELOG.md sans entrée « ## [x.y.z] »",
                       remedy="insérez l'entrée de la version en tête")
    head = entries[0][0]
    ok = head == version
    return Finding(
        check="release.changelog-head", ok=ok,
        detail=f"tête du CHANGELOG = {head}, source = {version}"
               + ("" if ok else " — en retard ou en avance"),
        remedy=None if ok else
        f"insérez l'entrée « ## [{version}] » en tête "
        "(hubctl release bump le fait, ou complétez l'entrée existante)")


def check_changelog_placeholder(root: Path) -> Finding:  # C3
    path = root / "CHANGELOG.md"
    if not path.is_file():
        return _info("release.changelog-placeholder", "CHANGELOG.md absent (déjà signalé)")
    entries = _entries(path.read_text(encoding="utf-8"))
    if not entries:
        return _info("release.changelog-placeholder", "pas d'entrée de tête (déjà signalé)")
    body = entries[0][1]
    hits = [m for m in PLACEHOLDER_MARKERS if m in body]
    if hits:
        return Finding(
            check="release.changelog-placeholder", ok=False,
            detail=f"l'entrée de tête est un placeholder ({', '.join(hits)})",
            remedy="rédigez l'entrée de tête (C3) avant le commit")
    return Finding(check="release.changelog-placeholder", ok=True,
                   detail="entrée de tête rédigée")


def check_changelog_order(root: Path, *, strict: bool) -> Finding:  # C4
    versions = _versions_in_order(root)
    inversions: list[str] = []
    for a, b in zip(versions, versions[1:]):
        if _vkey(a) <= _vkey(b):
            inversions.append(f"{b} après {a}")
    if not inversions:
        return Finding(check="release.changelog-order", ok=True,
                       detail=f"{len(versions)} en-têtes strictement décroissants")
    detail = (f"{len(inversions)} en-tête(s) hors d'ordre "
              f"(première inversion : {inversions[0]})")
    if strict:
        return Finding(check="release.changelog-order", ok=False, detail=detail,
                       remedy="réordonnez les entrées historiques "
                              "(commit docs à part), puis relancez avec --strict")
    return _info("release.changelog-order",
                 detail + " — informationnel (lancez check --strict pour bloquer)")


def check_derivatives(root: Path, layout: Layout, version: str) -> Finding:  # C5
    specs = DERIVATIVES[layout.kind]
    drifts: list[str] = []
    absent: list[str] = []
    for spec in specs:
        seen = _deriv_versions(root / spec.path, spec)
        if seen is None:
            absent.append(spec.path)
            continue
        if not seen:
            # pas de version aux ancres : mode légitime du natif (ex.
            # backend/main.py avec version=APP_VERSION) — signalé, pas une
            # dérive (bump_version.py : « version via APP_VERSION » = ✅)
            absent.append(spec.path)
            continue
        bad = sorted({v for v in seen if v != version})
        if bad:
            drifts.append(f"{spec.path} : {'/'.join(bad)} au lieu de {version}")
    if layout.kind == "F":
        lock_finding = check_package_lock(root, version)
        if not lock_finding.ok:
            drifts.append(lock_finding.detail)
        elif lock_finding.info:
            absent.append("package-lock.json")
    if drifts:
        return Finding(
            check="release.derivatives", ok=False,
            detail=" ; ".join(drifts),
            remedy="resynchronisez les dérivés (outil natif du type ou "
                   "hubctl release bump)")
    if absent:
        return _info("release.derivatives",
                     "dérivé(s) absent(s) ou sans version aux ancres "
                     "(mode APP_VERSION légitime), non contrôlé(s) : "
                     + ", ".join(absent))
    return Finding(check="release.derivatives", ok=True,
                   detail="dérivés alignés" if specs else "pas de dérivé pour ce type")


def check_package_lock(root: Path, version: str) -> Finding:
    """package-lock.json : versions racine et packages[""] seulement —
    jamais celles des dépendances (faux positif de l'ancre générique)."""
    path = root / "package-lock.json"
    if not path.is_file():
        return _info("release.package-lock", "package-lock.json absent")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return Finding(check="release.package-lock", ok=False,
                       detail="package-lock.json illisible (JSON invalide)",
                       remedy="regénérez le lock (npm install) avant la release")
    seen: dict = {"racine": data.get("version")
                  if isinstance(data, dict) else None}
    pkgs = data.get("packages") if isinstance(data, dict) else None
    if isinstance(pkgs, dict) and isinstance(pkgs.get(""), dict):
        seen['packages[""]'] = pkgs[""].get("version")
    bad = {k: v for k, v in seen.items() if v != version}
    if bad:
        return Finding(
            check="release.package-lock", ok=False,
            detail="package-lock.json : "
                   + ", ".join(f"{k}={v}" for k, v in bad.items())
                   + f" au lieu de {version}",
            remedy="npm install (resync du lock) puis relancez le bump")
    return Finding(check="release.package-lock", ok=True,
                   detail='package-lock.json aligné (racine + packages[""])')


def check_badge(root: Path, layout: Layout, version: str) -> Finding:  # C6
    shown = _readme_badge_version(root, layout.kind)
    if shown is None:
        return _info("release.badge", "pas de badge version dans README.md")
    ok = shown == version
    return Finding(
        check="release.badge", ok=ok,
        detail=f"badge README = {shown}, source = {version}"
               + ("" if ok else " — en retard"),
        remedy=None if ok else "mettez le badge README à jour "
                               "(hubctl release bump le fait)")


def run_checks(root: Path, *, staged: bool = False, strict: bool = False
               ) -> list[Finding]:
    """C1..C8 (+ C11 si ``staged``, C4 bloquant si ``strict``). Lecture seule."""
    root = Path(root)
    findings: list[Finding] = []
    layout = detect_layout(root)
    if layout is None:
        return [Finding(
            check="release.source", ok=False,
            detail=f"{root} : type de dépôt inconnu (ni VERSION, ni "
                   "pyproject.toml, ni package.json, ni .gitmodules)",
            remedy="vérifiez --root ; hubctl release couvre les types A–G "
                   "(conception task-12 §4)")]
    c1 = check_source(layout)
    findings.append(c1)
    if not c1.ok:
        return findings
    version = read_source_version(layout)
    findings.append(check_changelog_head(root, layout, version))       # C2
    findings.append(check_changelog_placeholder(root))                  # C3
    findings.append(check_changelog_order(root, strict=strict))         # C4
    findings.append(check_derivatives(root, layout, version))           # C5
    findings.append(check_badge(root, layout, version))                 # C6
    if layout.kind == "G":
        findings.append(check_display(root, version))                   # C7
        findings.append(check_pointers(root))                           # C8
    findings.append(_archive_due_finding(root))                        # R1
    if staged:
        findings.append(check_commit_scope(root, layout))               # C11
    return [f for f in findings if f is not None]


# ── C7 : affichage du méta (contrôle natif appelé, pas dupliqué) ──────────


def check_display(root: Path, version: str) -> Finding:  # C7, type G seul
    script = root / "scripts" / "sync-parc-version.sh"
    if not script.is_file():
        return _info("release.display",
                     "scripts/sync-parc-version.sh absent — affichage non "
                     "contrôlé (hors méta réel)")
    r = _run("bash", str(script), "--check", cwd=root)
    if r.returncode == 0:
        return Finding(check="release.display", ok=True,
                       detail="version affichée en phase "
                              "(sync-parc-version.sh --check)")
    reason = (r.stderr.strip().splitlines() or ["?"])[-1]
    return Finding(
        check="release.display", ok=False,
        detail=f"affichage en retard : {reason}",
        remedy=f"bash scripts/sync-parc-version.sh {version}")


# ── C8 : pointeurs de sous-modules (type G seul) ──────────────────────────


def submodule_paths(root: Path) -> list[str]:
    """Chemins déclarés dans ``.gitmodules`` (git config, zéro parsing main)."""
    r = _run("git", "config", "--file", ".gitmodules", "--get-regexp",
             r"^submodule\..*\.path$", cwd=Path(root))
    if r.returncode != 0:
        return []
    out = []
    for line in r.stdout.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2:
            out.append(parts[1].strip())
    return out


def iter_parc_roots(root: Path) -> list[Path]:
    """Le méta puis ses sous-modules (``release check --all``)."""
    root = Path(root)
    return [root] + [root / p for p in submodule_paths(root)]


def _recorded_gitlink(root: Path, path: str) -> str | None:
    """Sha gitlink ENREGISTRÉ : l'index d'abord (celui que `release pointer`
    vient de poser), HEAD ensuite."""
    r = _run("git", "ls-files", "-s", "--", path, cwd=root)
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.split()[1]
    r = _run("git", "ls-tree", "HEAD", "--", path, cwd=root)
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.split()[2]
    return None


def display_files(root: Path) -> list[Path]:
    """Fichiers « version affichée » du méta (type G, conception §4) :
    guide.js et les pages HTML portant ``data-parc-version``."""
    root = Path(root)
    out: list[Path] = []
    guide = root / "docs" / "guide-hub" / "assets" / "guide.js"
    if guide.is_file():
        out.append(guide)
    hub_docs = root / "docs" / "guide-hub"
    if hub_docs.is_dir():
        for p in sorted(hub_docs.rglob("*.html")):
            try:
                if "data-parc-version" in p.read_text(encoding="utf-8"):
                    out.append(p)
            except OSError:
                continue
    return out


def check_pointers(root: Path) -> Finding:  # C8, type G seul
    problems: list[str] = []
    unverifiable: list[str] = []
    ok_count = 0
    for path in submodule_paths(root):
        sha = _recorded_gitlink(root, path)
        if sha is None:
            problems.append(f"{path} : pas de gitlink enregistré")
            continue
        sub = root / path
        if not sub.is_dir():
            problems.append(f"{path} : sous-module non initialisé")
            continue
        tip = _git_out("git", "rev-parse", "origin/main", cwd=sub)
        if tip is None:
            unverifiable.append(path)
            continue
        r = _run("git", "merge-base", "--is-ancestor", sha, tip, cwd=sub)
        if r.returncode == 0:
            ok_count += 1
        else:
            problems.append(
                f"{path} : gitlink {sha[:7]} absent de origin/main "
                f"(pointeur oublié ?)")
    if problems:
        return Finding(
            check="release.pointers", ok=False,
            detail=" ; ".join(problems),
            remedy="poussez le sous-module, ou ramenez le gitlink : "
                   "git -C <méta> submodule update --init <path>")
    if unverifiable:
        return _info("release.pointers",
                     "origin/main inconnu (aucun fetch), pointeur(s) non "
                     "vérifiable(s) : " + ", ".join(unverifiable))
    return Finding(check="release.pointers", ok=True,
                   detail=f"{ok_count} pointeur(s) contenu(s) dans origin/main"
                   if ok_count else "pas de sous-module")


# ── R1 : constat d'archivage ──────────────────────────────────────────────


def _archive_due_finding(root: Path) -> Finding | None:
    path = root / "CHANGELOG.md"
    if not path.is_file():
        return None
    size = path.stat().st_size
    if size <= ARCHIVE_THRESHOLD:
        return None
    return _info("release.archive-due",
                 f"CHANGELOG.md à {size // 1024} Ko (> 100 Ko) — archivage "
                 f"recommandé : hubctl release archive")


# ── C11 : périmètre du commit de release (--staged) ───────────────────────


def _staged_files(root: Path) -> list[str]:
    r = _run("git", "diff", "--cached", "--name-only", cwd=Path(root))
    if r.returncode != 0:
        return []
    return [line for line in r.stdout.splitlines() if line.strip()]


def check_commit_scope(root: Path, layout: Layout) -> Finding:  # C11
    """Commit de release = { source, CHANGELOG, dérivés, badge, gitlink(s) }.

    ``CHANGELOG-ARCHIVE.md`` n'en fait JAMAIS partie (R4 : commit d'archivage
    à part)."""
    allowed = {layout.source, "CHANGELOG.md"}
    allowed.update(spec.path for spec in DERIVATIVES[layout.kind])
    if badge_file_for(root, layout.kind) is not None:
        allowed.add("README.md")  # le badge fait partie du commit de release
    if layout.kind == "G":
        # fichiers « version affichée » (conception §4 : README, guide.js,
        # pages data-parc-version)
        allowed.update(str(p.relative_to(root)) for p in display_files(root))
        allowed.update(submodule_paths(root))
    staged = _staged_files(root)
    if not staged:
        return _info("release.commit-scope",
                     "index vide — C11 juge les fichiers staged d'un commit "
                     "de release en préparation")
    extra = [p for p in staged if p not in allowed]
    archive_staged = [p for p in extra if p == ARCHIVE_NAME]
    plain_extra = [p for p in extra if p != ARCHIVE_NAME]
    if not extra:
        return Finding(check="release.commit-scope", ok=True,
                       detail=f"{len(staged)} fichier(s) staged, périmètre "
                              "release respecté")
    remedy_bits = []
    if plain_extra:
        remedy_bits.append(f"sortez du commit de release : {', '.join(plain_extra)}")
    if archive_staged:
        remedy_bits.append(f"{ARCHIVE_NAME} part dans un commit d'archivage "
                           "séparé (R4)")
    return Finding(
        check="release.commit-scope", ok=False,
        detail="fichier(s) hors périmètre release : " + ", ".join(extra),
        remedy=" ; ".join(remedy_bits))


# ── commandes mutantes : bump, pointer, archive ───────────────────────────

# dépôt affiché des sous-modules du méta (même table que
# scripts/sync-parc-version.sh : badges README du méta)
SUBMODULE_DISPLAY = {
    "HUB_base": "HUB",
    "HUBsocle": "HUBsocle",
    "HUBapp_TEMPLATE_base": "HUBapp-template",
    "HUBCSS": "HUBCSS",
    "hubctl_src": "hubctl",
    "hub-mcp": "hub-mcp",
}


def _check_regression(root: Path, layout: Layout, target: str) -> Finding:  # C9
    """La cible ne régresse pas derrière origin/main (lecture du
    remote-tracking, sans fetch : le mainteneur a poussé sa release)."""
    r = _run("git", "show", f"origin/main:{layout.source}", cwd=root)
    if r.returncode != 0:
        return _info("release.regression",
                     "origin/main inconnu — régression non vérifiable "
                     "(premier push ?)")
    text = r.stdout
    if layout.kind == "E":
        m = re.search(r'(?m)^version\s*=\s*"(\d+\.\d+\.\d+)"', text)
        origin = m.group(1) if m else None
    elif layout.kind == "F":
        m = re.search(r'"version"\s*:\s*"(\d+\.\d+\.\d+)"', text)
        origin = m.group(1) if m else None
    else:
        origin = text.strip() or None
    if origin is None or not SEMVER_RE.match(origin):
        return _info("release.regression",
                     "source sur origin/main illisible — régression non "
                     "vérifiable")
    if _vkey(target) < _vkey(origin):
        return Finding(
            check="release.regression", ok=False,
            detail=f"cible {target} < origin/main {origin} — régression",
            remedy="git pull (origin a une release que vous n'avez pas) ou "
                   "choisissez un numéro plus grand")
    return Finding(check="release.regression", ok=True,
                   detail=f"cible {target} ≥ origin/main {origin}")


def _check_collision(root: Path, target: str) -> Finding:  # C10
    """La cible n'existe dans aucun CHANGELOG (courant ni archive, R5)."""
    taken: list[str] = []
    for path in _changelog_paths(root):
        if path.is_file() and any(v == target
                                  for v, _ in _entries(path.read_text(encoding="utf-8"))):
            taken.append(path.name)
    if taken:
        return Finding(
            check="release.collision", ok=False,
            detail=f"{target} figure déjà dans {' et '.join(taken)}",
            remedy="choisissez un autre numéro (double bump ?)")
    return Finding(check="release.collision", ok=True,
                   detail=f"{target} libre (CHANGELOG et archive)")


def _write_version_file(path: Path, target: str) -> None:
    _atomic_write(path, f"{target}\n")


def _run_tool(args: list[str], cwd: Path) -> Finding:
    """Délégation à l'outil natif du type. Un Finding problème si échec."""
    r = _run(*args, cwd=cwd)
    if r.returncode == 0:
        return Finding(check="release.writer", ok=True,
                       detail=f"outil natif : {' '.join(args[1:])}")
    reason = (r.stderr.strip().splitlines() or r.stdout.strip().splitlines()
              or ["?"])[-1]
    return Finding(
        check="release.writer", ok=False,
        detail=f"échec de {' '.join(args[1:])} (rc {r.returncode}) : {reason}",
        remedy="corrigez la cause puis relancez hubctl release bump "
               "(état partiel : entrée déjà insérée)")


def _version_at_pointer(root: Path, path: str) -> str | None:
    """Version du sous-module AU GITLINK (index d'abord — l'algorithme de
    version_au_pointeur, sync-parc-version.sh)."""
    sha = _recorded_gitlink(root, path)
    if sha is None:
        return None
    sub = root / path
    for cmd in (["git", "show", f"{sha}:VERSION"],
                ["git", "show", f"{sha}:pyproject.toml"],
                ["git", "show", f"{sha}:package.json"]):
        r = _run(*cmd, cwd=sub)
        if r.returncode != 0:
            continue
        if cmd[-1].endswith("VERSION"):
            v = r.stdout.strip().splitlines()[0] if r.stdout.strip() else ""
            if SEMVER_RE.match(v):
                return v
        else:
            m = (re.search(r'(?m)^version\s*=\s*"(\d+\.\d+\.\d+)"', r.stdout)
                 if cmd[-1].endswith("pyproject.toml")
                 else re.search(r'"version"\s*:\s*"(\d+\.\d+\.\d+)"', r.stdout))
            if m:
                return m.group(1)
    return None


def _update_submodule_badges(root: Path, changed: set[str]) -> bool:
    """Badges sous-modules du README méta = versions aux pointeurs."""
    readme = root / "README.md"
    if not readme.is_file():
        return False
    text = readme.read_text(encoding="utf-8")
    new_text = text
    for path in submodule_paths(root):
        display = SUBMODULE_DISPLAY.get(Path(path).name)
        if display is None:
            continue  # fork/fixture : pas de badge déclaré
        v = _version_at_pointer(root, path)
        if v is None:
            continue
        needle = f"](https://github.com/poulidor-hub/{display})"
        lines = new_text.splitlines(keepends=True)
        rebuilt = []
        hit = False
        for line in lines:
            if needle in line:
                hit = True
                line = BADGE_VERSION_RE.sub(f"badge/version-{v}-blue", line)
            rebuilt.append(line)
        if hit:
            new_text = "".join(rebuilt)
            changed.add("README.md")
    if new_text != text:
        _atomic_write(readme, new_text)
        return True
    return False


def _write_display(root: Path, target: str, changed: set[str]) -> None:
    """Fichiers « version affichée » du méta (type G) : badge POULIDOR,
    guide.js, pages data-parc-version, badges sous-modules aux pointeurs."""
    update_badge(root, "G", target)
    changed.add("README.md")
    for path in display_files(root):
        spec = DerivSpec(str(path.relative_to(root)),
                         ((PARC_JS_VERSION_RE, PARC_ATTR_RE)
                          if path.suffix == ".js" else (PARC_ATTR_RE,)),
                         multiple=True)
        if _deriv_write(path, spec, target):
            changed.add(str(path.relative_to(root)))
    _update_submodule_badges(root, changed)


def _write_package_lock(path: Path, target: str) -> bool:
    """package-lock.json : machine-generated, round-trip JSON indent 2."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict):
        return False
    data["version"] = target
    pkgs = data.get("packages")
    if isinstance(pkgs, dict) and isinstance(pkgs.get(""), dict):
        pkgs[""]["version"] = target
    _atomic_write(path, json.dumps(data, indent=2) + "\n")
    return True


def _write_source(layout: Layout, level: str, target: str) -> tuple[set[str], Finding | None]:
    """Écrivain du type (conception §4) : l'entrée est DÉJÀ en tête.

    A/B : délégation à l'outil natif (bump <n> ou --set x.y.z) ; C : hubctl
    écrit VERSION puis resync natif ; D/E/F/G : hubctl seul."""
    root = layout.root
    changed: set[str] = set()
    python = sys.executable or "python3"
    if layout.kind == "A":
        if SEMVER_RE.match(level):
            _write_version_file(root / "VERSION", target)
            changed.add("VERSION")
            f = _run_tool([python, "sync_version.py", "sync"], root)
        else:
            f = _run_tool([python, "sync_version.py", "bump", level], root)
        if f.ok:
            changed.update({"VERSION", "INTEGRATION.md",
                            "frontend/public/index.html"})
        return changed, (None if f.ok else f)
    if layout.kind == "B":
        if SEMVER_RE.match(level):
            f = _run_tool([python, "scripts/bump_version.py", "--set", target], root)
        else:
            f = _run_tool([python, "scripts/bump_version.py", level], root)
        if f.ok:
            changed.update({"VERSION", "frontend/package.json",
                            "backend/main.py", ".env.example", "docs/API.md"})
        return changed, (None if f.ok else f)
    if layout.kind == "C":
        _write_version_file(root / "VERSION", target)
        changed.add("VERSION")
        f = _run_tool([python, "scripts/sync_version.py"], root)
        if f.ok:
            changed.update({"backend/hub_socle/__version.py",
                            "frontend/package.json"})
        return changed, (None if f.ok else f)
    if layout.kind == "D":
        _write_version_file(root / "VERSION", target)
        changed.add("VERSION")
        pyproject = root / "hubctl_cli" / "pyproject.toml"
        if pyproject.is_file():
            _deriv_write(pyproject, DERIVATIVES["D"][0], target)
            changed.add("hubctl_cli/pyproject.toml")
        return changed, None
    if layout.kind == "E":
        text = (root / "pyproject.toml").read_text(encoding="utf-8")
        new = PYPROJECT_VERSION_RE.sub(
            lambda m: m.group(0).replace(m.group("v"), target), text, count=1)
        _atomic_write(root / "pyproject.toml", new)
        changed.add("pyproject.toml")
        return changed, None
    if layout.kind == "F":
        pkg = root / "package.json"
        text = pkg.read_text(encoding="utf-8")
        _atomic_write(pkg, PACKAGE_VERSION_RE.sub(
            lambda m: m.group(0).replace(m.group("v"), target), text, count=1))
        changed.add("package.json")
        lock = root / "package-lock.json"
        if lock.is_file() and _write_package_lock(lock, target):
            changed.add("package-lock.json")
        return changed, None
    # G
    _write_version_file(root / "VERSION", target)
    changed.add("VERSION")
    _write_display(root, target, changed)
    return changed, None


def _expected_release_files(layout: Layout, changed: set[str],
                            gitlinks: list[str]) -> list[str]:
    """Le ``git add`` exact : source, CHANGELOG, dérivés, badge, gitlinks."""
    files = {"CHANGELOG.md", layout.source}
    files.update(spec.path for spec in DERIVATIVES[layout.kind])
    if layout.kind == "G":
        files.add("README.md")
        files.update(str(p.relative_to(layout.root))
                     for p in display_files(layout.root))
    files.update(changed)
    files.update(gitlinks)
    existing = sorted(f for f in files if (layout.root / f).exists())
    return existing


def cmd_bump(root: Path, level: str, *, titre: str | None = None,
             dry_run: bool = False) -> tuple[int, dict]:
    """``release bump`` : gardes C1/C9/C10 → placeholder EN TÊTE → écrivain
    du type → badge → check. Aucun commit, aucun push, aucun tag.

    Retour : (rc, rapport) ; rapport = findings, files, git_add, entry.
    Le check post-écriture est RAPPORTÉ sans faire échouer le bump : le
    placeholder C3 y est attendu (contrat bump/check, conception §4)."""
    root = Path(root)
    report: dict = {"findings": [], "files": [], "git_add": [], "entry": None,
                    "plan": None}
    if level not in ("patch", "minor", "major") and not SEMVER_RE.match(level):
        report["findings"].append(Finding(
            check="release.usage", ok=False,
            detail=f"niveau invalide : {level!r}",
            remedy="patch | minor | major | x.y.z"))
        return 2, report
    layout = detect_layout(root)
    if layout is None:
        report["findings"].append(Finding(
            check="release.source", ok=False,
            detail=f"{root} : type de dépôt inconnu", remedy="voir --help"))
        return 1, report
    pre = preflight(root)
    report["findings"].extend(pre)
    if any(not f.ok for f in pre):
        return 1, report
    version = read_source_version(layout)
    if version is None:
        report["findings"].append(check_source(layout))
        return 1, report
    try:
        target = bump_level(version, level)
    except ValueError as e:
        report["findings"].append(Finding(check="release.usage", ok=False,
                                          detail=str(e),
                                          remedy="patch | minor | major | x.y.z"))
        return 2, report
    for garde in (_check_regression(root, layout, target),
                  _check_collision(root, target)):
        report["findings"].append(garde)
    if any(not f.ok for f in report["findings"]):
        report["findings"].insert(0, Finding(
            check="release.source", ok=True,
            detail=f"source = {version}, cible = {target} — aucune écriture, "
                   "gardes rouges"))
        return 1, report
    entry = _bump_placeholder(target, titre)
    report["entry"] = entry
    if dry_run:
        planned = set()
        if badge_file_for(root, layout.kind) is not None:
            planned.add("README.md")
        report["plan"] = (f"entrée insérée en tête + écriture de "
                          f"{layout.source} = {target} + badge + dérivés\n"
                          f"git add <fichiers ci-dessous> puis rédigez "
                          f"l'entrée (C3) puis commit")
        report["git_add"] = _expected_release_files(layout, planned, [])
        return 0, report
    insert_entry(root, target, titre=titre)
    changed, writer_finding = _write_source(layout, level, target)
    if writer_finding is not None:
        report["findings"].append(writer_finding)
        report["files"] = sorted(changed | {"CHANGELOG.md"})
        return 1, report
    if layout.kind != "G" and update_badge(root, layout.kind, target):
        changed.add("README.md")
    gitlinks: list[str] = []
    if layout.kind == "G":
        gitlinks = submodule_paths(root)
    report["files"] = sorted(changed | {"CHANGELOG.md"})
    report["git_add"] = _expected_release_files(layout, changed, gitlinks)
    # check post-écriture : rapporté, non bloquant (placeholder attendu)
    report["findings"].extend(run_checks(root))
    return 0, report


def cmd_pointer(root: Path, names: list[str],
                *, dry_run: bool = False) -> tuple[int, dict]:
    """``release pointer`` : gitlink(s) posés par ``update-index --cacheinfo``
    (sha complet contrôlé par cat-file, poussé sur origin/main) puis bump
    patch. Rien n'est écrit si un sous-module échoue aux gardes."""
    root = Path(root)
    report: dict = {"findings": [], "files": [], "git_add": [], "entry": None,
                    "plan": None}
    layout = detect_layout(root)
    if layout is None or layout.kind != "G":
        report["findings"].append(Finding(
            check="release.pointer", ok=False,
            detail=f"{root} n'est pas un méta (type G : .gitmodules + VERSION)",
            remedy="lancez hubctl release pointer à la racine du méta"))
        return 1, report
    pre = preflight(root)
    report["findings"].extend(pre)
    if any(not f.ok for f in pre):
        return 1, report
    wanted: list[str] = []
    for raw in names:
        wanted.extend(part.strip() for part in raw.split(",") if part.strip())
    paths = submodule_paths(root)
    declared = {Path(p).name: p for p in paths}
    declared.update({p: p for p in paths})
    resolved: list[tuple[str, str, str]] = []  # (path, sha, update-index cmd)
    problems: list[Finding] = []
    for name in wanted:
        path = declared.get(name) or (name if name in declared.values() else None)
        if path is None:
            problems.append(Finding(
                check="release.pointer", ok=False,
                detail=f"sous-module inconnu : {name}",
                remedy="choisissez dans .gitmodules : "
                       + ", ".join(sorted(declared.values()))))
            continue
        sub = root / path
        if not sub.is_dir():
            problems.append(Finding(
                check="release.pointer", ok=False,
                detail=f"{path} : sous-module non initialisé",
                remedy=f"git -C {root} submodule update --init {path}"))
            continue
        sha = _git_out("git", "rev-parse", "HEAD", cwd=sub)
        if not sha or _run("git", "cat-file", "-e", f"{sha}^{{commit}}",
                           cwd=sub).returncode != 0:
            problems.append(Finding(
                check="release.pointer", ok=False,
                detail=f"{path} : HEAD illisible",
                remedy=f"vérifiez git -C {sub} status"))
            continue
        tip = _git_out("git", "rev-parse", "origin/main", cwd=sub)
        if tip is None:
            problems.append(Finding(
                check="release.pointer", ok=False,
                detail=f"{path} : origin/main inconnu",
                remedy=f"git -C {sub} fetch origin"))
            continue
        if _run("git", "merge-base", "--is-ancestor", sha, tip,
                cwd=sub).returncode != 0:
            problems.append(Finding(
                check="release.pointer", ok=False,
                detail=f"{path} : sha {sha[:7]} pas sur origin/main",
                remedy=f"git -C {sub} push origin HEAD:main"))
            continue
        resolved.append((path, sha,
                         f"git update-index --cacheinfo 160000,{sha},{path}"))
    if problems:
        report["findings"].extend(problems)
        return 1, report
    if dry_run:
        report["plan"] = "\n".join(cmd for _, _, cmd in resolved)
        rc, bump_report = cmd_bump(root, "patch", dry_run=True)
        report["findings"].extend(bump_report["findings"])
        report["entry"] = bump_report["entry"]
        report["git_add"] = [p for p in bump_report["git_add"]
                             if p != "VERSION"] + [p for p, _, _ in resolved]
        return rc, report
    for path, sha, _cmd in resolved:
        _run("git", "update-index", "--add", "--cacheinfo",
             f"160000,{sha},{path}", cwd=root)
    rc, bump_report = cmd_bump(root, "patch")
    report["findings"].extend(bump_report["findings"])
    report["files"] = sorted(set(bump_report["files"])
                             | {p for p, _, _ in resolved})
    report["git_add"] = sorted(set(bump_report["git_add"])
                               | {p for p, _, _ in resolved})
    report["entry"] = bump_report["entry"]
    return rc, report


def cmd_archive(root: Path, *, dry_run: bool = False) -> tuple[int, dict]:
    """``release archive`` (conception §5.2) : CHANGELOG.md > 100 Ko → garder
    les entrées récentes jusqu'à 50 Ko, le reste va SOUS le titre de
    CHANGELOG-ARCHIVE.md, en-têtes recopiés tels quels, lien en bas (R5).
    Commit à part (R4) — hubctl ne committe jamais."""
    root = Path(root)
    report: dict = {"findings": [], "files": [], "moved": 0, "plan": None}
    path = root / "CHANGELOG.md"
    if not path.is_file():
        report["findings"].append(Finding(
            check="release.archive", ok=False, detail="CHANGELOG.md absent",
            remedy="rien à archiver"))
        return 1, report
    text = path.read_text(encoding="utf-8")
    size = path.stat().st_size
    entries = _entries(text)
    header = text[:HEAD_ENTRY_RE.search(text).start()] \
        if entries else text
    if size <= ARCHIVE_THRESHOLD or not entries:
        report["findings"].append(_info(
            "release.archive",
            f"rien à archiver ({size // 1024} Ko ≤ 100 Ko)" if entries
            else "CHANGELOG.md sans entrée — rien à archiver"))
        return 0, report
    kept: list[tuple[str, str]] = []
    total = len(header)
    for item in entries:
        if not kept or total + len(item[1]) <= ARCHIVE_TARGET:
            kept.append(item)
            total += len(item[1])
        else:
            break
    moved = entries[len(kept):]
    if not moved:
        report["findings"].append(_info(
            "release.archive",
            "l'entrée de tête seule dépasse la cible — archivage manuel requis"))
        return 0, report
    report["moved"] = len(moved)
    report["files"] = ["CHANGELOG.md", ARCHIVE_NAME]
    moved_block = "".join(b for _, b in moved)
    link = (f"\n---\n\n_Historique plus ancien : "
            f"[{ARCHIVE_NAME}]({ARCHIVE_NAME})_\n")
    kept_text = header + "".join(b for _, b in kept) + link
    archive_path = root / ARCHIVE_NAME
    title = "# CHANGELOG — archive\n\n"
    if dry_run:
        report["plan"] = (f"{len(moved)} entrée(s) → {ARCHIVE_NAME} (sous le "
                          f"titre) ; {len(kept)} entrée(s) gardées + lien")
        return 0, report
    if archive_path.is_file():
        arch = archive_path.read_text(encoding="utf-8")
        if moved_block in arch:
            # Revue I1 : reprise après interruption entre les DEUX écritures
            # (archive remplacée, CHANGELOG pas encore) — refuser plutôt que
            # dupliquer le bloc ; l'état se règle à la main (R4).
            report["findings"].append(Finding(
                check="release.archive", ok=False,
                detail=f"{ARCHIVE_NAME} contient déjà ce bloc — reprise "
                       "après interruption entre les deux écritures ?",
                remedy=f"vérifiez {ARCHIVE_NAME} et CHANGELOG.md à la main "
                       "(commit d'archivage à part, R4)"))
            return 1, report
        m = re.search(r"(?m)^# .*?\n", arch)
        insert_at = m.end() if m else 0
        sep = "\n" if insert_at < len(arch) and arch[insert_at] != "\n" else ""
        arch = arch[:insert_at] + sep + moved_block + arch[insert_at:]
    else:
        arch = title + moved_block
    # Deux écritures atomiques successives : une interruption entre les
    # deux os.replace laisse l'archive à jour et le CHANGELOG ancien —
    # la garde ci-dessus refuse alors la reprise au lieu de dupliquer.
    _atomic_write(archive_path, arch)
    _atomic_write(path, kept_text)
    report["git_add"] = ["CHANGELOG.md", ARCHIVE_NAME]
    return 0, report


# ── codes de sortie et rendu ──────────────────────────────────────────────


def exit_code(findings: list[Finding]) -> int:
    """0 sain (les constats info ne comptent pas), 1 problème."""
    return 1 if any(not f.ok for f in findings) else 0


def _payload(root: Path, *, staged: bool, strict: bool) -> dict:
    layout = detect_layout(root)
    findings = run_checks(root, staged=staged, strict=strict)
    return {
        "root": str(root),
        "kind": layout.kind if layout else None,
        "findings": [dataclasses.asdict(f) for f in findings],
        "exit_code": exit_code(findings),
    }


def _render(con, root: Path, findings: list[Finding]) -> None:
    layout = detect_layout(root)
    if layout:
        con.print(f"[bold]release check — {root} "
                  f"(type {layout.kind} : {layout.label})[/bold]")
    else:
        con.print(f"[bold]release check — {root}[/bold]")
    problems = 0
    for f in findings:
        if f.info:
            mark = "[cyan]ℹ[/cyan]"
        else:
            mark = "[green]✓[/green]" if f.ok else "[red]✗[/red]"
            problems += 0 if f.ok else 1
        line = f"{mark} {f.check} — {f.detail}"
        if not f.ok and f.remedy:
            line += f"\n    [yellow]remède : {f.remedy}[/yellow]"
        con.print(line)
    if problems:
        con.print(f"[red]✗ {problems} contrôle(s) en échec[/red]")
    else:
        con.print("[green]✓ release check : OK[/green]")


def run_cli(args, console=None) -> int:
    """Point d'entrée ``hubctl release`` (dispatch de ``__main__``)."""
    from rich.console import Console as RichConsole

    con = console or RichConsole()
    cmd = getattr(args, "release_command", None)
    root = Path(getattr(args, "root", None) or Path.cwd())
    staged = bool(getattr(args, "staged", False))
    strict = bool(getattr(args, "strict", False))

    if cmd == "check":
        if getattr(args, "release_all", False):
            payloads = [_payload(r, staged=staged, strict=strict)
                        for r in iter_parc_roots(root)]
            rc = max((p["exit_code"] for p in payloads), default=0)
        else:
            payloads = _payload(root, staged=staged, strict=strict)
            rc = payloads["exit_code"]
        if getattr(args, "as_json", False):
            print(json.dumps(payloads, ensure_ascii=False, indent=2))
        else:
            sections = payloads if isinstance(payloads, list) else [payloads]
            for i, p in enumerate(sections):
                if i:
                    con.print()
                _render(con, Path(p["root"]),
                        [Finding(**f) for f in p["findings"]])
        return rc

    if cmd == "bump":
        rc, rep = cmd_bump(root, args.level, titre=getattr(args, "titre", None),
                           dry_run=bool(getattr(args, "dry_run", False)))
        _render_mutation(con, f"release bump {args.level}", root, rep)
        return rc

    if cmd == "pointer":
        rc, rep = cmd_pointer(root, list(args.submodules),
                              dry_run=bool(getattr(args, "dry_run", False)))
        _render_mutation(con, "release pointer", root, rep)
        return rc

    if cmd == "archive":
        rc, rep = cmd_archive(root, dry_run=bool(getattr(args, "dry_run", False)))
        _render_mutation(con, "release archive", root, rep)
        return rc

    # pas de sous-commande : usage
    con.print("[yellow]hubctl release requiert une sous-commande :[/yellow]")
    con.print("  [bold]check[/bold]   C1–C8 (+C11 avec --staged) — lecture seule")
    con.print("  [bold]bump[/bold]    placeholder en tête + bump gardé (aucun commit)")
    con.print("  [bold]pointer[/bold] gitlink(s) méta posés + bump patch")
    con.print("  [bold]archive[/bold] CHANGELOG.md > 100 Ko → CHANGELOG-ARCHIVE.md")
    return 2


def _render_mutation(con, title: str, root: Path, report: dict) -> None:
    """Rendu des commandes mutantes : gardes, plan, git add exact."""
    con.print(f"[bold]{title} — {root}[/bold]")
    if report.get("plan"):
        con.print(f"[cyan]plan (dry-run) :[/cyan]\n{report['plan']}")
    for f in report.get("findings", []):
        mark = ("[cyan]ℹ[/cyan]" if f.info
                else "[green]✓[/green]" if f.ok else "[red]✗[/red]")
        line = f"{mark} {f.check} — {f.detail}"
        if not f.ok and f.remedy:
            line += f"\n    [yellow]remède : {f.remedy}[/yellow]"
        con.print(line)
    if report.get("entry") and not report.get("plan"):
        con.print("[cyan]entrée posée en tête — rédigez-la puis "
                  "relancez `hubctl release check` (C3 rouge jusqu'à rédaction)"
                  "[/cyan]")
    if report.get("git_add"):
        con.print("[bold]à commiter :[/bold] `git add "
                  + " ".join(report["git_add"]) + "`")
        con.print("[dim]aucun commit, aucun push, aucun tag : la release reste "
                  "un geste du mainteneur.[/dim]")
