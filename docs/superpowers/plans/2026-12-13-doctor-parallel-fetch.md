# Doctor parallèle + ciblage CLI — Plan d'implémentation

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Rendre `hubctl doctor` insensible à la taille de la flotte : fetchs apps parallèles bornés (≈10-20 s pour 40 apps au lieu de 2-5 min) et ciblage CLI `--app`/`--apps-only`.

**Architecture:** La boucle séquentielle `for slug in apps` de `park_checks.run_checks` passe sous `ThreadPoolExecutor.pool.map` (ordre préservé, exceptions converties en findings) ; `action_doctor` gagne un paramètre `include_static` et le CLI expose `--app` (répétable) + `--apps-only`. Sémantique des findings inchangée.

**Tech Stack:** Python 3 stdlib (`concurrent.futures`, `threading`), pytest. Pas de nouvelle dépendance.

**Spec:** `docs/superpowers/specs/2026-12-13-doctor-parallel-fetch-design.md` (même branche)

## Global Constraints

- Style maison : `ThreadPoolExecutor` + `pool.map` ordre préservé, jamais de levée vers l'appelant (précédent : `hubctl_cli/update_serve.py:409-414`).
- Timeout par fetch inchangé : `_run` (120 s défaut / `HUBCTL_GIT_TIMEOUT`) — ne pas toucher.
- Workers : défaut `max(1, min(8, len(apps)))` ; `HUBCTL_DOCTOR_WORKERS` invalide ou ≤ 0 → défaut.
- `run_checks` rétrocompatible : nouveaux paramètres keyword-only avec défauts ; appelants existants = actions.py:3636/3659, repair_engine.py:581/625/630, tests test_park_checks.py:703/942/1148 — AUCUN ne doit être modifié.
- Ordre de sortie = ordre de la liste `apps` fournie (déjà triée en amont par action_doctor).
- Aucun nom de client dans les messages de commit (garde OSS).

## Review Focus

1. **Parc sans app (`apps=[]`)** → pas de pool vide, retour sans erreur : test `test_run_checks_parallele_barriere` couvre via liste non vide ; `max(1, …)` garantit ≥ 1 worker — pinné par `test_doctor_workers_env`.
2. **`--app` slug inexistant** → Finding `app.<slug>` ok=False « dépôt git absent », jamais un crash : pinné par `test_action_doctor_app_inconnue` (Task 2).
3. **`HUBCTL_DOCTOR_WORKERS` invalide / 0 / négatif** → fallback défaut, jamais 0 worker : pinné par `test_doctor_workers_env` (Task 1).
4. **Exception inattendue dans un check app** (bug, disque) → Finding « erreur interne », les autres apps continuent : pinné par `test_run_checks_exception_app_devenue_finding` (Task 1).
5. **Flow `--fix`** : le second `run_checks` (verdict post-fix) reçoit les MÊMES `apps`/`include_static` que le premier — rapport cohérent : pinné par `test_action_doctor_include_static_passthrough` + relecture du double appel (Task 2).

---

### Task 1: `run_checks` parallèle + workers bornés

**Files:**
- Modify: `hubctl_cli/park_checks.py:667-680` (run_checks) + nouveau helper `_doctor_workers` juste au-dessus
- Test: `hubctl_cli/tests/test_park_checks.py` (ajouts en fin de fichier)

**Interfaces:**
- Consumes: `check_app_repo(app_path: Path) -> Finding` (existant), `run_update_prechecks(parc_root)`, `check_env_applied(parc_root)`, `check_toolchain()` (existants, inchangés).
- Produces: `run_checks(parc_root: Path, apps: list[str], *, include_static: bool = True) -> list[Finding]` ; `_doctor_workers(n_apps: int) -> int` (Task 2 ne les consomme pas directement mais Task 2 dépend de la nouvelle signature).

- [ ] **Step 1: Écrire les tests qui échouent** — ajouter en fin de `tests/test_park_checks.py` (imports en tête de fichier : ajouter `import threading` à côté des imports existants) :

```python
# ── Doctor parallèle : boucle apps sous ThreadPool borné (plan 2026-12-13) ──


def _stub_static_checks(monkeypatch) -> None:
    """Neutralise les checks statiques (méta/HUB_base/env/toolchain) : focus boucle apps."""
    monkeypatch.setattr(park_checks, "run_update_prechecks", lambda root: [])
    monkeypatch.setattr(park_checks, "check_env_applied", lambda root: [])
    monkeypatch.setattr(park_checks, "check_toolchain", lambda: [])


def test_run_checks_parallele_barriere(tmp_path, monkeypatch):
    """3 apps : chaque check attend sur une barrière de 3 — ne passe que si parallèle."""
    barrier = threading.Barrier(3, timeout=10)

    def fake_check(app_path):
        slug = app_path.name
        barrier.wait()
        return Finding(check=f"app.{slug}", ok=True, detail="ok")

    monkeypatch.setattr(park_checks, "check_app_repo", fake_check)
    _stub_static_checks(monkeypatch)
    findings = park_checks.run_checks(tmp_path, ["a", "b", "c"])
    assert [f.check for f in findings] == ["app.a", "app.b", "app.c"]


def test_run_checks_exception_app_devenue_finding(tmp_path, monkeypatch):
    """Une app qui lève devient un finding « erreur interne » — les autres continuent."""
    calls = []

    def boom(app_path):
        calls.append(app_path.name)
        if app_path.name == "x":
            raise RuntimeError("réseau hs")
        return Finding(check=f"app.{app_path.name}", ok=True, detail="ok")

    monkeypatch.setattr(park_checks, "check_app_repo", boom)
    _stub_static_checks(monkeypatch)
    findings = park_checks.run_checks(tmp_path, ["x", "y"])
    assert sorted(calls) == ["x", "y"]
    bad = [f for f in findings if f.check == "app.x"]
    assert len(bad) == 1 and not bad[0].ok
    assert "erreur interne" in bad[0].detail
    assert [f for f in findings if f.check == "app.y"] and \
        [f.ok for f in findings if f.check == "app.y"] == [True]


def test_run_checks_apps_only_saute_statiques(tmp_path, monkeypatch):
    """include_static=False : AUCUN finding statique ; défaut True : comportement actuel."""
    monkeypatch.setattr(park_checks, "run_update_prechecks",
                        lambda root: [Finding(check="meta.branch", ok=True, detail="ok")])
    monkeypatch.setattr(park_checks, "check_env_applied",
                        lambda root: [Finding(check="hub_base.env_applied", ok=True, detail="ok")])
    monkeypatch.setattr(park_checks, "check_toolchain",
                        lambda: [Finding(check="toolchain.compose", ok=True, detail="ok")])
    monkeypatch.setattr(park_checks, "check_app_repo",
                        lambda p: Finding(check=f"app.{p.name}", ok=True, detail="ok"))
    full = park_checks.run_checks(tmp_path, ["a"])
    assert {f.check for f in full} == {"meta.branch", "hub_base.env_applied",
                                       "toolchain.compose", "app.a"}
    apps_only = park_checks.run_checks(tmp_path, ["a"], include_static=False)
    assert [f.check for f in apps_only] == ["app.a"]


def test_doctor_workers_env(monkeypatch):
    """Cap 8 par défaut, cap bas = n apps, HUBCTL_DOCTOR_WORKERS prioritaire s'il est sain."""
    monkeypatch.delenv("HUBCTL_DOCTOR_WORKERS", raising=False)
    assert park_checks._doctor_workers(3) == 3
    assert park_checks._doctor_workers(40) == 8
    assert park_checks._doctor_workers(0) == 1
    monkeypatch.setenv("HUBCTL_DOCTOR_WORKERS", "2")
    assert park_checks._doctor_workers(10) == 2
    monkeypatch.setenv("HUBCTL_DOCTOR_WORKERS", "invalide")
    assert park_checks._doctor_workers(10) == 8
    monkeypatch.setenv("HUBCTL_DOCTOR_WORKERS", "0")
    assert park_checks._doctor_workers(10) == 8
```

- [ ] **Step 2: Vérifier l'échec** — Run: `cd hubctl_cli && .venv/bin/python -m pytest tests/test_park_checks.py -k "parallele or exception_app or apps_only or doctor_workers" -v` — Expected: FAIL (`_doctor_workers` introuvable / TypeError `include_static` inattendu).

- [ ] **Step 3: Implémenter dans `park_checks.py`** — au-dessus de `run_checks` (ligne ~666), ajouter :

```python
def _doctor_workers(n_apps: int) -> int:
    """Workers du fetch apps doctor : défaut max(1, min(8, n)) — HUBCTL_DOCTOR_WORKERS prioritaire s'il est sain."""
    default = max(1, min(8, max(0, n_apps)))
    raw = os.environ.get("HUBCTL_DOCTOR_WORKERS", "")
    try:
        v = int(raw)
    except ValueError:
        return default
    return v if v > 0 else default
```

Puis remplacer le corps de `run_checks` par (signature étendue, imports `os` déjà présents ? vérifier en tête de fichier — ajouter `from concurrent.futures import ThreadPoolExecutor` en tête si absent) :

```python
def run_checks(parc_root: Path, apps: list[str],
               *, include_static: bool = True) -> list[Finding]:
    """Pré-checks complets : méta + HUB_base + configuration en service + toolchain docker + chaque app demandée.

    (``check_toolchain`` : plancher compose des builds d'apps fines —
    consommé par ``doctor``, jamais par les pré-checks ``update hub`` qui
    passent par :func:`run_update_prechecks`.)

    ``include_static=False`` : saute les checks statiques (méta/HUB_base/env/
    toolchain) — le fetch HUB_base coûteux en tête. Boucle apps sous
    ThreadPool borné (``_doctor_workers``) : ordre de la liste préservé,
    exception d'un check → finding ``app.<slug>`` « erreur interne ».
    """
    parc_root = Path(parc_root)
    findings: list[Finding] = []
    if include_static:
        findings += run_update_prechecks(parc_root)
        findings += check_env_applied(parc_root)
        findings += check_toolchain()

    def _check_app_safe(slug: str) -> Finding:
        try:
            return check_app_repo(parc_root / "APPS" / slug)
        except Exception as e:  # noqa: BLE001 — doctor ne meurt jamais sur une app
            return Finding(check=f"app.{slug}", ok=False,
                           detail=f"erreur interne : {e}", remedy=None)

    if apps:
        with ThreadPoolExecutor(max_workers=_doctor_workers(len(apps))) as pool:
            findings += list(pool.map(_check_app_safe, apps))
    return findings
```

- [ ] **Step 4: Vérifier le vert** — Run: `cd hubctl_cli && .venv/bin/python -m pytest tests/test_park_checks.py -q` — Expected: PASS (nouveaux tests + régression complète du fichier, y compris :703/942/1148 qui utilisent l'ancienne signature).

- [ ] **Step 5: Commit**

```bash
git add hubctl_cli/park_checks.py hubctl_cli/tests/test_park_checks.py
git commit -m "feat(doctor): fetch apps en parallele — ThreadPool borne, ordre preserve"
```

### Task 2: Ciblage CLI `--app` / `--apps-only`

**Files:**
- Modify: `hubctl_cli/actions.py:3617-3636` (signature + 2 appels run_checks) et `hubctl_cli/__main__.py:158-165` (argparse) + `:710-715` (dispatch)
- Test: `hubctl_cli/tests/test_doctor.py` (ajouts + mise à jour du fake :56)

**Interfaces:**
- Consumes: `run_checks(parc_root, apps, *, include_static=True)` (Task 1).
- Produces: `action_doctor(console=None, *, fix=False, assume_yes=False, parc_root=None, apps=None, include_static=True) -> int` ; CLI `doctor --app SLUG` (répétable) et `--apps-only`.

- [ ] **Step 1: Écrire les tests qui échouent** — dans `tests/test_doctor.py` : mettre à jour le fake existant ligne ~56 en `def fake_run_checks(root, apps, *, include_static=True):` puis ajouter en fin de fichier :

```python
# ── Doctor ciblé : --app / --apps-only (plan 2026-12-13) ────────────────────


def test_action_doctor_include_static_passthrough(monkeypatch, tmp_path):
    """include_static est transmis aux DEUX appels run_checks (rapport + verdict post-fix)."""
    calls: list[dict] = []

    def fake_run_checks(root, apps, *, include_static=True):
        calls.append({"apps": list(apps), "include_static": include_static})
        return []

    monkeypatch.setattr(actions.park_checks, "run_checks", fake_run_checks)
    rc = actions.action_doctor(include_static=False, apps=["x"],
                               parc_root=tmp_path)
    assert rc == 0
    assert calls == [{"apps": ["x"], "include_static": False}]


def test_action_doctor_app_inconnue(tmp_path):
    """--app slug inexistant : finding « dépôt git absent », exit 1, jamais de crash."""
    rc = actions.action_doctor(apps=["app-inexistante"], parc_root=tmp_path)
    assert rc == 1
```

- [ ] **Step 2: Vérifier l'échec** — Run: `cd hubctl_cli && .venv/bin/python -m pytest tests/test_doctor.py -k "include_static or app_inconnue" -v` — Expected: FAIL (TypeError kwarg `include_static` inconnu de action_doctor ; le second test échoue sur le scan APPS_DIR/exit code).

- [ ] **Step 3: Implémenter** —
  - `actions.py` : signature `action_doctor(..., apps=None, include_static: bool = True)` ; les deux appels deviennent `park_checks.run_checks(root, apps, include_static=include_static)` (lignes 3636 et 3659).
  - `__main__.py` argparse (bloc doctor ~158-165) : `doctor_parser.add_argument("--app", dest="doctor_apps", action="append", metavar="SLUG", help="limiter le diagnostic à ces apps (répétable)")` et `doctor_parser.add_argument("--apps-only", dest="doctor_apps_only", action="store_true", help="sauter méta/HUB_base/env/toolchain (apps seules)")` ; dispatch :710-715 : `return action_doctor(console=console, fix=args.doctor_fix, assume_yes=args.doctor_yes, apps=args.doctor_apps, include_static=not args.doctor_apps_only)`.

- [ ] **Step 4: Vérifier le vert** — Run: `cd hubctl_cli && .venv/bin/python -m pytest tests/test_doctor.py tests/test_park_checks.py -q` — Expected: PASS (y compris tests de repair_engine qui consomment run_checks).

- [ ] **Step 5: Commit**

```bash
git add hubctl_cli/actions.py hubctl_cli/__main__.py hubctl_cli/tests/test_doctor.py
git commit -m "feat(doctor): ciblage --app/--apps-only — diagnostic sans fetch complet"
```

### Task 3: Vérification d'ensemble (recette)

**Files:** aucun (vérifications only)

- [ ] **Step 1: Suite complète** — Run: `cd hubctl_cli && .venv/bin/python -m pytest tests/ -q` — Expected: 100 % PASS.

- [ ] **Step 2: Recette réelle chronométrée** — Run depuis le checkout principal (hors worktree) : `time (cd hubctl_cli && .venv/bin/python -m hubctl_cli doctor --apps-only --app <slug>)` — Expected: < 5 s, sortie `✓ app.<slug>` ou remède pertinent ; puis `time (cd hubctl_cli && .venv/bin/python -m hubctl_cli doctor | tail -3)` — Expected: durée totale ≪ baseline (~120 s), verdict final identique à l'ancien doctor (même nombre de ✓/✗/ℹ).
