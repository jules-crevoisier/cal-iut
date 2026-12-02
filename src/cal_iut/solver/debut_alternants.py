"""Première semaine de cours d'un semestre pour chaque parcours en alternance.

Les deux groupes de semestres se recouvrent : les alternants suivent encore
le semestre impair jusqu'à la mi-mars, alors que le pair commence le 1er
février. Demande du 02/12/2026 : « on commence bien le placement des séances
des FC après le 12 mars » — le pair ne se glisse pas autour des cours de
l'impair, il commence quand l'impair est fini.

Sans réglage, la date se déduit donc de l'emploi du temps en service de
l'autre groupe (`generation/autre_semestre.py`) : la semaine qui suit le
dernier jour où la promotion y a encore cours. Elle se règle par groupe de
semestres et par parcours (`ingestion/reglages.py`) : une date, le premier
jour où le parcours peut avoir cours, ou `None` pour ne rien imposer.

Au grain de la semaine : le parcours commence le premier lundi de cours à
partir de cette date.

C'est une règle dure quand les semaines qui restent peuvent recevoir toutes
les séances du parcours, une préférence très forte sinon (cf.
`decomposed.py::assign_weeks`, `debut_alternants`).
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

_CONFIG = Path(__file__).resolve().parents[3] / "data" / "config"


def valider(valeurs: object) -> dict[str, str | None]:
    """`{parcours: date ISO ou None}` tel que saisi. `ValueError` avec un
    message à afficher."""
    if not isinstance(valeurs, dict):
        raise ValueError("Les débuts des alternants doivent être un objet {parcours: date}.")  # noqa: TRY004
    sortie: dict[str, str | None] = {}
    for parcours, valeur in valeurs.items():
        if not isinstance(parcours, str) or "FC" not in parcours:
            raise ValueError(f"{parcours} n'est pas un parcours en alternance.")
        if valeur is None:
            sortie[parcours] = None
            continue
        try:
            sortie[parcours] = date.fromisoformat(str(valeur)).isoformat()
        except ValueError:
            raise ValueError(f"{parcours} : la date doit être au format AAAA-MM-JJ.") from None
    return sortie


def saisis(groupe: str | None, config_dir: Path | None = None) -> dict[str, date | None]:
    """Ce qui a été saisi pour ce groupe (« odd », « even »)."""
    if not groupe:
        return {}
    try:
        from cal_iut.ingestion import reglages

        brut = reglages.debuts_alternants(config_dir or _CONFIG).get(str(groupe).lower()) or {}
        return {p: (date.fromisoformat(v) if v else None) for p, v in valider(brut).items()}
    except Exception:  # noqa: BLE001 — un réglage illisible ne doit pas empêcher de calculer
        return {}


def deduits(state_dir: Path | None = None) -> dict[str, date]:
    """Par parcours en alternance, le dernier jour où la promotion a encore
    cours dans l'autre groupe de semestres. Vide hors d'un calcul."""
    from cal_iut.generation import autre_semestre

    derniers: dict[str, date] = {}
    for entree in (autre_semestre.pour_le_calcul(state_dir) or {}).get("promotions") or []:
        parcours = str(entree.get("parcours") or "")
        if "FC" not in parcours:
            continue
        try:
            jour = date.fromisoformat(str(entree.get("date")))
        except ValueError:
            continue
        if parcours not in derniers or jour > derniers[parcours]:
            derniers[parcours] = jour
    return derniers


def semaines_de_debut(
    semestre: str | None,
    lundis: list[date],
    week_offset: int,
    config_dir: Path | None = None,
    state_dir: Path | None = None,
) -> dict[str, int]:
    """`{parcours: semaine du calcul}` (0 : la première du semestre) à partir
    de laquelle le parcours peut avoir cours. `lundis` : les lundis des
    semaines de cours de l'année (`AcademicCalendar.teaching_mondays`).
    Un parcours absent n'a pas de début imposé."""
    if not semestre:
        return {}
    from cal_iut.calendar.academic import groupe_du_semestre

    racine = (config_dir or _CONFIG).parents[1]
    premiers: dict[str, tuple[date, bool]] = {
        # Le lendemain du dernier cours : strictement après.
        p: (jour, True) for p, jour in deduits(state_dir or racine / "data" / "state").items()
    }
    for parcours, jour in saisis(groupe_du_semestre(semestre), config_dir).items():
        if jour is None:
            premiers.pop(parcours, None)
        else:
            premiers[parcours] = (jour, False)
    sortie: dict[str, int] = {}
    for parcours, (jour, apres) in premiers.items():
        rang = next(
            (i for i, lundi in enumerate(lundis) if (lundi > jour if apres else lundi >= jour)),
            None,
        )
        if rang is not None and rang - week_offset > 0:
            sortie[parcours] = rang - week_offset
    return sortie
