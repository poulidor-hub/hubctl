# Doctor hubctl : fetchs apps parallèles + ciblage CLI — design

Date : 13 décembre 2026 · Statut : approuvé (choix A + B validé en session)

## Intention et pourquoi

`hubctl doctor` fetch séquentiellement chaque app du parc (1 `git fetch`/app,
timeout 120 s/fetch borné par `HUBCTL_GIT_TIMEOUT`). À 40+ apps : 2-5 min
nominal, et en réseau dégradé le pire cas est N × 120 s — dépassé en pratique
(un parc client : > 180 s, exécution basculée en arrière-plan ; parc de dev :
~120 s, idem). Doctor devient inutilisable sous timeout externe dès que la
flotte grandit.

**But** : doctor complet ≈ 10-20 s nominal sur 40 apps ; pire cas borné à
⌈N/workers⌉ × timeout ; possibilité de ne vérifier que ce que l'on veut.

## Goals / non-goals / anti-goals

- **Goals** : boucle apps parallélisée (pattern maison), ciblage CLI, zéro
  changement de sémantique des findings, ordre de sortie identique.
- **Non-goals** : pas de cache TTL, pas de changement du démon
  (`update_serve`) ni du Hub (le cockpit passe par le démon, jamais doctor),
  pas de réécriture des remèdes.
- **Anti-goals** : réordonner la sortie, casser la catégorisation
  `repair_engine` (elle lit les findings — inchangés), fetch non borné.

## Contraintes

- Style maison : `ThreadPoolExecutor` + `pool.map` ordre préservé, jamais de
  levée vers l'appelant (précédent : `update_serve.py:409-414`).
- Timeout par fetch inchangé : 120 s défaut / `HUBCTL_GIT_TIMEOUT`
  (park_checks._run, non-interactif `GIT_TERMINAL_PROMPT=0`).
- `run_checks` gardé rétrocompatible : appelants existants = `actions.py`
  (×2, action_doctor), `repair_engine.py` (×3), tests (×3) — nouveaux
  paramètres keyword-only avec défauts.
- Workers bornés : défaut `max(1, min(8, len(apps)))`, surcharge
  `HUBCTL_DOCTOR_WORKERS` (invalide/≤ 0 → défaut).

## Approches considérées

| Approche | Verdict |
|---|---|
| A. Paralléliser la boucle apps | Retenu — gain ÷ ~8, pattern existant, pire cas borné |
| B. Ciblage CLI `--app` / `--apps-only` | Retenu — le paramètre `apps` existe dans `action_doctor`, seul le câblage manque |
| C. Cache TTL des fetchs | Écarté — aucun appelant récurrent (le Hub n'appelle jamais doctor), état supplémentaire sans justification |

## Décisions (le « comment » tranché)

1. `park_checks.run_checks(parc_root, apps, *, include_static: bool = True)`.
   `include_static=False` saute `run_update_prechecks` + `check_env_applied`
   + `check_toolchain` (le fetch HUB_base coûteux inclus). Défaut True :
   `repair_engine` et les tests existants ne changent pas de comportement.
2. Nouveau helper `_doctor_workers(n_apps: int) -> int` : lit
   `HUBCTL_DOCTOR_WORKERS`, invalide/≤ 0 → défaut `max(1, min(8, n_apps))`.
3. Boucle apps : `ThreadPoolExecutor` + `pool.map` sur la liste triée ;
   exception d'un worker → `Finding(check=f"app.{slug}", ok=False,
   detail="erreur interne : …", remedy=None)` — doctor continue sur les
   autres apps.
4. CLI : `doctor --app SLUG` (répétable, `dest=doctor_apps`) et
   `--apps-only` (`dest=doctor_apps_only`) ; `action_doctor` gagne
   `include_static: bool = True` et le transmet à ses DEUX appels
   `run_checks` (rapport initial + verdict post-fix). Le fake
   `test_doctor.py:56` est mis à jour pour accepter le kwarg.
5. Sortie inchangée : les findings sont collectés puis imprimés par
   `action_doctor` — aucun affichage incrémental à préserver.

## Laissé au builder

Nom exact du wrapper interne (`_check_app_safe`), messages de détail des
erreurs internes, placement du helper dans park_checks.py. Tests : voir plan
(2026-12-13-doctor-parallel-fetch.md), section Review Focus pour les
input classes pinnées.

## Release

feat → **minor** : `0.33.3 → 0.34.0` (VERSION + pyproject.toml — resynchroniser
le pyproject qui dérive à 0.33.2), entrée CHANGELOG en tête. Push hubctl_src
puis bump méta POULIDOR obligatoire (règle pointeur de sous-module) dans la
même session.
