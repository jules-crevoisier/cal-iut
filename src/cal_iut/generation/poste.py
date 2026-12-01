"""Calculer un semestre sur un poste, avec les données de la production.

Le serveur de production n'a que deux cœurs : une génération y prend des
heures. Un poste de bureau va bien plus vite, à condition de calculer sur
EXACTEMENT les mêmes données que la production — or une partie n'est pas
dans le dépôt : les réglages saisis à l'écran (`reglages.json`), les vrais
fichiers des enseignants (`prive/`, cf. docs/DONNEES-PRIVEES.md), la maquette
récupérée depuis MMI Prévi (`sources/`) et le relevé de l'occupation Celcat.

Trois gestes, tous explicites (`cal-iut poste …`) :

- `exporter` (serveur) : une archive de ces fichiers, `GET /generations/dossier` ;
- `installer` (poste) : la déposer dans `data/state/` et appliquer les
  fichiers privés par-dessus le dépôt, comme le fait le conteneur au
  démarrage (`scripts/docker-entrypoint.sh`) ;
- `generer` (poste) : la même recette que l'écran « Nouveau semestre »
  (`generation/ouvrier.py`), au premier plan.

Le résultat (`planning.json`) repart vers la production par
`POST /brouillons/importer` : c'est un BROUILLON, rien n'entre en service
et rien ne part vers Celcat.

L'archive contient des données personnelles d'enseignants : elle ne sort
que pour un administrateur, et les fichiers privés appliqués sur le poste
sont masqués à git (`skip-worktree`) pour ne jamais partir dans le dépôt,
qui est public.
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath

from cal_iut.generation import taches

MANIFESTE = "manifeste.json"
# Ce dont le calcul a besoin dans `data/state/`. Jamais la base, la clé de
# session, les journaux ni les pièces jointes.
FICHIERS = (
    "reglages.json",
    "references.json",
    "custom_rooms.json",
    "custom_sessions.json",
    "session_overrides.json",
    "celcat_occupations_externes.json",
    "celcat_mappings.json",
    # Ce que l'autre groupe de semestres occupe encore (autre_semestre.py).
    "occupations_autre_semestre.json",
)
DOSSIERS = ("prive", "sources")
# Repère posé par le conteneur, sans intérêt ailleurs.
_IGNORES = {".copie_ok"}


class ArchiveInvalide(ValueError):
    pass


def _fichiers_a_exporter(state_dir: Path) -> list[tuple[str, Path]]:
    trouves: list[tuple[str, Path]] = []
    for nom in FICHIERS:
        if (state_dir / nom).is_file():
            trouves.append((nom, state_dir / nom))
    for dossier in DOSSIERS:
        base = state_dir / dossier
        if not base.is_dir():
            continue
        for chemin in sorted(base.rglob("*")):
            if chemin.is_file() and chemin.name not in _IGNORES:
                trouves.append((chemin.relative_to(state_dir).as_posix(), chemin))
    return trouves


def exporter(state_dir: Path | None = None) -> bytes:
    """L'archive zip de ce qu'il faut pour calculer ailleurs."""
    state_dir = state_dir or taches.STATE_DIR
    fichiers = _fichiers_a_exporter(state_dir)
    tampon = io.BytesIO()
    with zipfile.ZipFile(tampon, "w", zipfile.ZIP_DEFLATED) as archive:
        for nom, chemin in fichiers:
            archive.write(chemin, nom)
        archive.writestr(
            MANIFESTE,
            json.dumps(
                {
                    "exporte_le": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "fichiers": [nom for nom, _ in fichiers],
                },
                ensure_ascii=False,
                indent=1,
            ),
        )
    return tampon.getvalue()


def _autorise(nom: str) -> bool:
    chemin = PurePosixPath(nom)
    if chemin.is_absolute() or ".." in chemin.parts or "\\" in nom or ":" in nom:
        return False
    if len(chemin.parts) == 1:
        return nom in FICHIERS
    return chemin.parts[0] in DOSSIERS


def installer(contenu: bytes, racine: Path | None = None) -> dict:
    """Dépose l'archive dans `data/state/` du poste, puis applique les
    fichiers privés par-dessus le dépôt. Rend ce qui a été fait.

    Les dossiers `prive/` et `sources/` sont REMPLACÉS (un fichier supprimé
    en production ne doit pas survivre ici) ; les fichiers d'état absents
    de l'archive sont retirés pour la même raison.
    """
    racine = racine or taches.RACINE
    state_dir = racine / "data" / "state"
    try:
        archive = zipfile.ZipFile(io.BytesIO(contenu))
    except zipfile.BadZipFile as exc:
        raise ArchiveInvalide("Ce n'est pas une archive zip.") from exc
    with archive:
        noms = [n for n in archive.namelist() if not n.endswith("/")]
        if MANIFESTE not in noms:
            raise ArchiveInvalide("Archive sans manifeste : ce n'est pas un dossier de génération.")
        manifeste = json.loads(archive.read(MANIFESTE).decode("utf-8"))
        utiles = [n for n in noms if n != MANIFESTE]
        refuses = [n for n in utiles if not _autorise(n)]
        if refuses:
            raise ArchiveInvalide(f"Fichier inattendu dans l'archive : {refuses[0]}")
        state_dir.mkdir(parents=True, exist_ok=True)
        for dossier in DOSSIERS:
            shutil.rmtree(state_dir / dossier, ignore_errors=True)
        for nom in FICHIERS:
            if nom not in utiles:
                (state_dir / nom).unlink(missing_ok=True)
        for nom in utiles:
            cible = state_dir / Path(*PurePosixPath(nom).parts)
            cible.parent.mkdir(parents=True, exist_ok=True)
            cible.write_bytes(archive.read(nom))
    prives = appliquer_les_fichiers_prives(racine)
    return {
        "exporte_le": manifeste.get("exporte_le"),
        "fichiers": len(utiles),
        "prives_appliques": prives,
        "masques_a_git": masquer_a_git(racine, prives),
    }


def appliquer_les_fichiers_prives(racine: Path) -> list[str]:
    """`data/state/prive/<chemin>` remplace `<chemin>` dans le dépôt, comme
    au démarrage du conteneur. Rend les chemins remplacés."""
    base = racine / "data" / "state" / "prive"
    appliques: list[str] = []
    if not base.is_dir():
        return appliques
    for source in sorted(base.rglob("*")):
        if not source.is_file() or source.name in _IGNORES:
            continue
        relatif = source.relative_to(base)
        cible = racine / relatif
        cible.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, cible)
        appliques.append(relatif.as_posix())
    return appliques


def masquer_a_git(racine: Path, chemins: list[str]) -> bool:
    """Le dépôt est public : les vrais fichiers des enseignants, posés sur
    les versions anonymisées, ne doivent pas apparaître comme modifiés (un
    `git add -A` les enverrait). Sans effet hors d'un dépôt git."""
    if not chemins or not (racine / ".git").exists():
        return False
    try:
        suivis = subprocess.run(
            ["git", "ls-files", "-z", "--", *chemins],
            cwd=racine, capture_output=True, check=True,
        ).stdout.decode("utf-8").split("\0")
        suivis = [c for c in suivis if c]
        if suivis:
            subprocess.run(
                ["git", "update-index", "--skip-worktree", "--", *suivis],
                cwd=racine, capture_output=True, check=True,
            )
    except (OSError, subprocess.CalledProcessError):
        return False
    return True


def generer(parametres: dict, par: str = "poste") -> dict:
    """Une génération complète, au premier plan. Rend son état final."""
    from cal_iut.generation.ouvrier import Ouvrier

    etat = taches.creer(parametres, par)
    dossier = taches.dossier(etat["id"])
    Ouvrier(dossier).executer()
    return taches.lire_dossier(dossier)


def derniere_terminee(groupe: str | None = None) -> dict | None:
    for etat in taches.lister():
        if etat.get("statut") != "terminee":
            continue
        if groupe and etat["parametres"]["semestre_group"] != groupe:
            continue
        if (taches.GENERATIONS_DIR / etat["id"] / "planning.json").exists():
            return etat
    return None


def planning_a_envoyer(etat: dict) -> dict:
    """Le corps de `POST /brouillons/importer` pour cette génération."""
    donnees = json.loads(
        (taches.GENERATIONS_DIR / etat["id"] / "planning.json").read_text(encoding="utf-8")
    )
    return {
        "semestre_group": etat["parametres"]["semestre_group"],
        "status": str(donnees.get("status") or "FEASIBLE"),
        "objective_value": donnees.get("objective_value"),
        "gap_penalty": int(donnees.get("gap_penalty") or 0),
        "placements": donnees["placements"],
        "origine": {
            "generation": etat["id"],
            "termine_le": etat.get("termine_le"),
            "seances_total": etat.get("seances_total"),
        },
    }
