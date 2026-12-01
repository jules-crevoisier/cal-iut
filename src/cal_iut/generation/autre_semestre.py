"""Ce que l'AUTRE groupe de semestres occupe encore pendant celui qu'on calcule.

Les deux groupes se recouvrent : le semestre impair des alternants court
jusqu'à la mi-mars, alors que le pair commence le 1er février. Le calcul du
pair ne voyait rien de l'impair en service — run réel du 01/12/2026 : 38
créneaux en double pour les étudiants en alternance, 49 pour des enseignants,
74 pour des salles, sur les six premières semaines.

Le serveur relève donc, dans l'emploi du temps EN SERVICE de l'autre groupe,
les séances qui tombent dans la période du groupe à calculer, et les range
dans `data/state/occupations_autre_semestre.json` :

- `evenements` : enseignants et salles pris, à la forme du relevé Celcat
  (`celcat/occupations.py`) — `api/occupations_externes.py::index` les
  ajoute au relevé, ils deviennent des indisponibilités datées (dures) et
  des salles réservées ;
- `promotions` : créneaux où une promotion a déjà cours, et journées de SAE
  de l'autre groupe — `ingestion/planning_loader.py::load_fixed_events` en
  fait des événements fixes de la promotion.

Rien de tout cela ne s'applique à l'affichage ni aux déplacements à la main :
seul un calcul lancé par `generation/ouvrier.py` les lit, parce qu'il pose
`CAL_IUT_AUTRE_SEMESTRE=<groupe calculé>` (hérité par `cal-iut solve`). Sans
cela, l'impair en service se verrait en conflit avec lui-même.
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime
from pathlib import Path

from cal_iut.generation import taches

NOM_FICHIER = "occupations_autre_semestre.json"
VARIABLE = "CAL_IUT_AUTRE_SEMESTRE"
ANCRES = {"odd": "S1", "even": "S2"}
LIBELLES = {"odd": "semestre impair", "even": "semestre pair"}
# Mêmes horaires que `api/occupations_externes.py::_CRENEAUX_MIN`.
_HORAIRES = [("08:00", "09:30"), ("09:30", "11:00"), ("11:00", "12:30"),
             ("14:00", "15:30"), ("15:30", "17:00"), ("17:00", "18:30")]
_JOURNEE = list(range(len(_HORAIRES)))


def chemin(state_dir: Path | None = None) -> Path:
    return (state_dir or taches.STATE_DIR) / NOM_FICHIER


def autre(groupe: str) -> str:
    return "even" if groupe == "odd" else "odd"


# ── Lecture, côté calcul ────────────────────────────────────────────────


def groupe_calcule() -> str | None:
    """Le groupe dont un calcul est en cours dans CE processus, sinon `None`."""
    valeur = (os.environ.get(VARIABLE) or "").strip().lower()
    return valeur if valeur in ANCRES else None


def pour_le_calcul(state_dir: Path | None = None) -> dict | None:
    """Les occupations à appliquer au calcul en cours, ou `None` (pas de
    calcul, pas de fichier, fichier illisible, rien pour ce groupe)."""
    groupe = groupe_calcule()
    if groupe is None:
        return None
    try:
        contenu = json.loads(chemin(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    bloc = contenu.get(groupe) if isinstance(contenu, dict) else None
    return bloc if isinstance(bloc, dict) else None


def signature(state_dir: Path | None = None) -> tuple | None:
    """Pour les caches : change dès que le fichier ou le groupe calculé change."""
    groupe = groupe_calcule()
    if groupe is None:
        return None
    try:
        st = chemin(state_dir).stat()
    except OSError:
        return (groupe, None)
    return (groupe, st.st_mtime_ns, st.st_size)


# ── Relevé, côté serveur ────────────────────────────────────────────────


def construire(groupe: str, etat_source, debut: date, fin: date, fenetres_sae=()) -> dict:
    """Le bloc d'un groupe à calculer, d'après `etat_source` : l'état de
    l'emploi du temps en service de l'AUTRE groupe.

    `fenetres_sae` : fenêtres SAE de l'autre groupe (`SaeWindow`). Leurs
    journées sont fermées à la promotion entière, comme pour ses propres SAE.
    """
    from cal_iut.calendar.academic import semester_week_offset

    source = autre(groupe)
    libelle = f"MMI {LIBELLES[source]}"
    decalage = semester_week_offset(etat_source.calendar, ANCRES[source])
    par_id = etat_source.sessions_by_id
    evenements: list[dict] = []
    creneaux: dict[tuple[str, str], set[int]] = {}
    motifs: dict[tuple[str, str], set[str]] = {}
    seances = 0
    for p in etat_source.timetable:
        jour = etat_source.calendar.week_day_to_date(decalage + p.week, p.day)
        if jour is None or not (debut <= jour <= fin):
            continue
        seance = par_id.get(p.session_id)
        duree = max(1, int(getattr(seance, "duration_slots", 1) or 1))
        pris = [s for s in range(p.slot, p.slot + duree) if 0 <= s < len(_HORAIRES)]
        if not pris:
            continue
        seances += 1
        iso = jour.isoformat()
        horaire = {"date": iso, "debut": _HORAIRES[pris[0]][0], "fin": _HORAIRES[pris[-1]][1],
                   "departement": libelle, "libelle": p.course_code}
        evenements.extend(
            {"type": "enseignant", "code": code, **horaire} for code in (p.teacher_codes or [])
        )
        if p.room_id:
            evenements.append({"type": "salle", "code": p.room_id, **horaire})
        parcours = getattr(seance, "parcours", None)
        if parcours:
            creneaux.setdefault((parcours, iso), set()).update(pris)
            motifs.setdefault((parcours, iso), set()).add(p.course_code)
    codes_par_parcours: dict[str, set[str]] = {}
    for seance in par_id.values():
        codes_par_parcours.setdefault(seance.course_code, set()).add(seance.parcours)
    for fenetre in fenetres_sae:
        concernes = {fenetre.parcours} if fenetre.parcours else set()
        for code in fenetre.course_codes:
            concernes |= codes_par_parcours.get(code, set())
        for jour in fenetre.dates:
            if not (debut <= jour <= fin):
                continue
            for parcours in sorted(c for c in concernes if c):
                creneaux.setdefault((parcours, jour.isoformat()), set()).update(_JOURNEE)
                motifs.setdefault((parcours, jour.isoformat()), set()).update(fenetre.course_codes)
    promotions = [
        {"parcours": parcours, "date": iso, "slots": sorted(pris),
         "motif": f"Cours du {LIBELLES[source]} ({', '.join(sorted(motifs[(parcours, iso)]))})"}
        for (parcours, iso), pris in sorted(creneaux.items())
    ]
    return {
        "source": source,
        "releve_le": datetime.now().astimezone().isoformat(timespec="seconds"),
        "du": debut.isoformat(),
        "au": fin.isoformat(),
        "seances": seances,
        "evenements": evenements,
        "promotions": promotions,
    }


def _etat_en_service(groupe: str):
    """L'état de l'emploi du temps en service du groupe, ou `None`."""
    from cal_iut.api import brouillons
    from cal_iut.api.state import etat_principal, get_repo

    principal = etat_principal()
    if getattr(principal, "semestre_group", None) == groupe and principal.timetable:
        return principal
    for run, _ in get_repo().runs_en_service():
        if brouillons.groupe_du_run(run) == groupe:
            return brouillons.etat(run.id)
    return None


def relever(state_dir: Path | None = None) -> dict:
    """Refait le fichier pour les deux groupes, depuis le serveur. Rend, par
    groupe à calculer, le nombre de séances de l'autre groupe retenues."""
    from cal_iut.calendar.academic import periode_des_cours
    from cal_iut.ingestion.pipeline import SEMESTRE_GROUPS
    from cal_iut.ingestion.planning_loader import load_sae_windows

    contenu: dict[str, dict] = {}
    for groupe in ANCRES:
        source = _etat_en_service(autre(groupe))
        if source is None or source.calendar is None:
            continue
        debut, fin = periode_des_cours(source.calendar, groupe)
        fenetres = load_sae_windows(taches.RACINE, SEMESTRE_GROUPS[autre(groupe)])
        bloc = construire(groupe, source, debut, fin, fenetres)
        if bloc["evenements"] or bloc["promotions"]:
            contenu[groupe] = bloc
    cible = chemin(state_dir)
    if contenu:
        cible.parent.mkdir(parents=True, exist_ok=True)
        cible.write_text(json.dumps(contenu, ensure_ascii=False, indent=1), encoding="utf-8")
    else:
        cible.unlink(missing_ok=True)
    return {groupe: bloc["seances"] for groupe, bloc in contenu.items()}


def relever_sans_bloquer() -> dict:
    """Comme `relever`, mais une erreur ne doit jamais empêcher d'exporter
    le dossier ni de lancer un calcul : on garde alors le fichier d'avant."""
    try:
        return relever()
    except Exception as exc:  # noqa: BLE001
        print(f"Occupations de l'autre semestre non relevées : {exc.__class__.__name__} : {exc}", flush=True)
        return {}
