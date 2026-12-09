"""Salle prise par un autre département dans Celcat (09/12/2026).

Le relevé des occupations externes (`occupations.py`, rafraîchi par le
sidecar) dit quelles salles de l'IUT sont occupées ailleurs. Une séance
placée dans une telle salle ne peut pas être saisie proprement dans Celcat :
jusqu'ici personne n'en était prévenu, la séance restait sans salle au bon
endroit (A.018, mercredi 27/01/2027, RHU).

`traiter` passe en revue les séances à venir en conflit de SALLE :
- toujours : une ligne « blocked » dans le journal Celcat, avec l'occupant et
  la salle de remplacement trouvée (`regrouper=True` : une ligne par séance,
  pas une par passage) ;
- si `CAL_IUT_CELCAT_REATTRIBUTION_SALLE=on` : la salle est remplacée par une
  salle libre, compatible (capacité, type, continuité), puis la séance est
  remise en file Celcat (`ops.apres_ecriture_planning`). Sans salle libre
  compatible : on n'invente rien, l'alerte reste dans le journal.

Les séances verrouillées et les semaines passées ne sont jamais touchées.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from cal_iut.celcat import automatisation
from cal_iut.celcat.logs import append as journaliser

logger = logging.getLogger(__name__)

INTERVALLE_S = 600
_fil: threading.Thread | None = None


def _semestre(state: Any) -> str:
    return "S2" if getattr(state, "semestre_group", None) == "even" else "S1"


def _a_venir(state: Any, semaine: int) -> bool:
    from cal_iut.calendar.academic import week_status

    return week_status(state.calendar, _semestre(state), int(semaine)) != "past"


def traiter(
    state: Any,
    *,
    chercher_salle: Callable[[Any, Any, int, int, int], Any | None],
    enregistrer: Callable[[Any, str | None, str | None], None],
    apres_ecriture: Callable[[str, str], None],
    appliquer: bool | None = None,
) -> list[dict[str, str]]:
    """Rend un compte rendu par séance concernée.

    `chercher_salle(state, session, week, day, slot)` rend une salle libre ou
    None ; `enregistrer(placement, room_id, room_label)` écrit le changement ;
    `apres_ecriture(session_id, "update")` remet la séance en file Celcat.
    Ces trois fonctions viennent du backend (`api/main.py`) pour ne pas
    dupliquer la recherche de salle."""
    from cal_iut.api import occupations_externes

    if appliquer is None:
        appliquer = automatisation.reattribution_salle_active()
    bilan: list[dict[str, str]] = []
    try:
        conflits = [
            c for c in occupations_externes.seances_en_conflit(state)
            if c.get("ressource_type") == "salle"
        ]
    except Exception:
        logger.exception("Surveillance des salles prises : lecture impossible")
        return bilan

    vus: set[str] = set()
    for c in conflits:
        sid = str(c["seance_id"])
        if sid in vus or not _a_venir(state, c["semaine"]):
            continue
        vus.add(sid)
        placement = next((p for p in state.timetable if p.session_id == sid), None)
        session = state.sessions_by_id.get(sid)
        if placement is None or session is None:
            continue
        occupant = f"{c.get('departement') or 'autre département'} ({c.get('debut')}-{c.get('fin')})"
        ancienne = c.get("ressource_libelle") or str(c.get("ressource"))
        entete = f"salle {ancienne} prise dans Celcat par {occupant} le {c.get('date')}"
        if getattr(session, "locked", False):
            journaliser(kind="blocked", session_id=sid, motif=f"{entete} ; séance verrouillée, rien changé",
                        course_code=c.get("course_code"), regrouper=True)
            bilan.append({"seance": sid, "etat": "verrouillée"})
            continue
        trouvee = None
        try:
            trouvee = chercher_salle(state, session, placement.week, placement.day, placement.slot)
        except Exception:
            logger.exception("Recherche de salle de remplacement impossible (%s)", sid)
        if trouvee is None:
            journaliser(kind="blocked", session_id=sid,
                        motif=f"{entete} ; aucune salle libre compatible, à traiter à la main",
                        course_code=c.get("course_code"), regrouper=True)
            bilan.append({"seance": sid, "etat": "sans solution"})
            continue
        if not appliquer:
            journaliser(kind="blocked", session_id=sid,
                        motif=f"{entete} ; salle de remplacement possible : {trouvee.label}",
                        course_code=c.get("course_code"), regrouper=True)
            bilan.append({"seance": sid, "etat": f"proposée : {trouvee.label}"})
            continue
        enregistrer(placement, trouvee.id, trouvee.label)
        apres_ecriture(sid, "update")
        journaliser(kind="modified", session_id=sid,
                    motif=f"{entete} ; remplacée par {trouvee.label}",
                    course_code=c.get("course_code"))
        bilan.append({"seance": sid, "etat": f"remplacée par {trouvee.label}"})
    return bilan


def surveiller(passe: Callable[[], Any], *, intervalle_s: int = INTERVALLE_S) -> threading.Thread:
    """Fil de fond du backend : `passe()` toutes les `intervalle_s` secondes."""

    global _fil
    if _fil is not None and _fil.is_alive():
        return _fil

    def _boucle() -> None:
        time.sleep(60)  # laisser le démarrage finir
        while True:
            try:
                passe()
            except Exception:
                logger.exception("Surveillance des salles prises : passage en échec")
            time.sleep(intervalle_s)

    _fil = threading.Thread(target=_boucle, daemon=True, name="celcat-salles-prises")
    _fil.start()
    return _fil
