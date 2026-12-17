"""Brouillons d'emploi du temps — les relire, puis les publier (lot 3 du
chantier « Nouveau semestre depuis l'interface », 16/11/2026).

Un brouillon (`PlanningRun.etat == "brouillon"`, produit par l'écran
« Nouveau semestre ») n'a que ses placements calculés. Pour le relire dans
les vues habituelles, on construit un ÉTAT À PART, copie de l'état en
service où seuls changent les séances, les placements et le groupe de
semestres : le planning servi à tout le monde n'est pas touché, et rien de
ce qui lit `get_state()` (Celcat, sauvegardes, flux des enseignants) ne voit
le brouillon.
"""

from __future__ import annotations

import dataclasses
import threading

from cal_iut.api.state import AppState, etat_principal, get_repo, get_state
from cal_iut.db.models import PlanningRun
from cal_iut.solver.rooms import PlacedSessionWithRoom

GROUPES = {
    "odd": {"libelle": "Semestre impair", "semestres": ["S1", "S3", "S5"]},
    "even": {"libelle": "Semestre pair", "semestres": ["S2", "S4", "S6"]},
}


class BrouillonIntrouvable(LookupError):
    pass


def groupe_du_run(run: PlanningRun) -> str | None:
    """« odd » / « even » pour un run de groupe de semestres, sinon `None`
    (run historique d'un seul parcours)."""
    cle = (run.semestre or "").strip().lower()
    return cle if cle in GROUPES else None


def libelle_du_run(run: PlanningRun) -> str:
    groupe = groupe_du_run(run)
    if groupe:
        infos = GROUPES[groupe]
        return f"{infos['libelle']} ({', '.join(infos['semestres'])})"
    return f"{run.parcours} {run.semestre}"


def _resume(run: PlanningRun, placements: int) -> dict[str, object]:
    return {
        "run_id": run.id,
        "groupe": groupe_du_run(run),
        "libelle": libelle_du_run(run),
        # Heure UTC enregistrée sans fuseau : le dire, sinon le navigateur la
        # lit comme une heure locale.
        "cree_le": f"{run.created_at.isoformat(timespec='seconds')}+00:00" if run.created_at else None,
        "placements": placements,
    }


def lister() -> dict[str, object]:
    """Ce que montre l'écran : les brouillons, et ce qui est en service."""
    from cal_iut.api import relecture

    repo = get_repo()
    service = get_state()
    partages = relecture.partages()
    return {
        # `partage` : le jeton du lien de relecture donné aux enseignants, ou rien.
        "brouillons": [
            {**_resume(run, nombre), "partage": (partages.get(run.id) or {}).get("jeton")}
            for run, nombre in repo.brouillons()
        ],
        "en_service": [
            {
                **_resume(run, nombre),
                "affiche": run.id == service.current_run_id,
                # Le planning du semestre en cours, servi par défaut : un
                # brouillon de ce semestre ne se publie pas.
                "en_cours": run.id == etat_principal().current_run_id,
            }
            for run, nombre in repo.runs_en_service()
        ],
    }


# ── État à part d'un brouillon ─────────────────────────────────────────

# Un seul brouillon gardé en mémoire : on en relit un à la fois, et l'état
# pèse quelques Mo. La clé porte la révision du planning en service, dont
# l'état du brouillon partage salles, groupes et calendrier.
_memo: tuple[tuple[int, int], AppState, dict[str, object]] | None = None
_verrou = threading.Lock()


def _construire_etat(run: PlanningRun) -> AppState:
    from cal_iut.ingestion.pipeline import run_ingestion

    service = get_state()
    groupe = groupe_du_run(run)
    resultat = run_ingestion(
        service.config_dir,
        parcours=None if groupe else run.parcours,
        semestre=None if groupe else run.semestre,
        semestre_group=groupe,
    )
    par_id = {s.id: s for s in resultat.sessions}
    # Le calcul ne garde que l'identifiant de la salle (« h009 ») ; les vues
    # affichent son libellé (« H.009 »).
    salles = {salle.id: salle.label for salle in service.rooms}
    placements = [
        PlacedSessionWithRoom(
            session_id=p.session_id, week=p.week, day=p.day, slot=p.slot,
            course_code=p.course_code,
            group_ids=par_id[p.session_id].group_ids,
            teacher_codes=par_id[p.session_id].teacher_codes,
            room_id=p.room_id, room_label=salles.get(p.room_id, p.room_id) if p.room_id else None,
        )
        for p in get_repo().placements_calcules(run.id)
        # Séance retirée de la maquette depuis le calcul : elle ne sera pas
        # publiée non plus (même règle qu'à la restauration du planning).
        if p.session_id in par_id
    ]
    return dataclasses.replace(
        service,
        sessions=resultat.sessions,
        courses=resultat.courses,
        sessions_by_id=par_id,
        timetable=placements,
        filter_parcours=None if groupe else run.parcours,
        filter_semestre=None if groupe else run.semestre,
        semestre_group=groupe,
        # Jamais d'écriture en base depuis cet état.
        current_run_id=None,
        last_status=run.status,
        last_objective_value=run.objective_value,
        last_gap_penalty=run.gap_penalty,
        corrections=[],
        restauration_erreur=None,
    )


def _cours_de_l_autre_semestre(run: PlanningRun, resultat: dict[str, object]) -> list[dict[str, object]]:
    """Les cours de l'AUTRE groupe de semestres encore en service pendant les
    semaines du brouillon, sous la forme de repères de créneau (`eventSlotRows`).

    Retour du 02/12/2026 : en février-mars les alternants suivent encore le
    semestre impair. Sans ces repères, leurs séances du pair posées autour
    (8 h et 17 h) se lisaient comme une journée trouée.
    """
    from datetime import date, timedelta

    from cal_iut.calendar.academic import semester_week_offset
    from cal_iut.generation import autre_semestre

    groupe = groupe_du_run(run)
    if groupe not in autre_semestre.ANCRES:
        return []
    source = autre_semestre.autre(groupe)
    try:
        etat_source = autre_semestre._etat_en_service(source)
    except Exception:  # noqa: BLE001 — un repère d'affichage ne doit jamais empêcher la relecture
        return []
    if etat_source is None:
        return []
    semaines = {iso: i for i, iso in enumerate(resultat.get("weekDates") or []) if iso}
    if not semaines:
        return []
    decalage = semester_week_offset(etat_source.calendar, autre_semestre.ANCRES[source])
    salles = {salle.id: salle.label for salle in etat_source.rooms}
    libelle = autre_semestre.LIBELLES[source]
    reperes: list[dict[str, object]] = []
    for p in etat_source.timetable:
        jour = etat_source.calendar.week_day_to_date(decalage + p.week, p.day)
        if not isinstance(jour, date):
            continue
        semaine = semaines.get((jour - timedelta(days=jour.weekday())).isoformat())
        seance = etat_source.sessions_by_id.get(p.session_id)
        parcours = getattr(seance, "parcours", None)
        if semaine is None or not parcours:
            continue
        duree = max(1, int(getattr(seance, "duration_slots", 1) or 1))
        for creneau in range(p.slot, p.slot + duree):
            reperes.append({
                "w": semaine, "d": jour.weekday(), "s": creneau,
                "label": f"{p.course_code} ({libelle})",
                "parcours": [parcours],
                "room": salles.get(p.room_id, p.room_id) if p.room_id else None,
            })
    return reperes


def _charger(run_id: int) -> tuple[AppState, dict[str, object]]:
    global _memo
    from cal_iut.api import main as api
    from cal_iut.api import revision

    run = get_repo().get_brouillon(run_id)
    if run is None:
        raise BrouillonIntrouvable(run_id)
    cle = (run_id, revision.actuelle().numero)
    with _verrou:
        if _memo is not None and _memo[0] == cle:
            return _memo[1], _memo[2]
        a_part = _construire_etat(run)
        resultat = api._calculer_payload_app_state(a_part)
        resultat["brouillon"] = _resume(run, len(a_part.timetable))
        resultat["eventSlotRows"] = [
            *(resultat.get("eventSlotRows") or []),
            *_cours_de_l_autre_semestre(run, resultat),
        ]
        _memo = (cle, a_part, resultat)
        return a_part, resultat


def payload(run_id: int) -> dict[str, object]:
    """Même forme que `/app-state`, pour un brouillon. À ne pas modifier en
    place : partagé entre les requêtes."""
    return _charger(run_id)[1]


def etat(run_id: int) -> AppState:
    """L'état à part du brouillon (lecture seule)."""
    return _charger(run_id)[0]


def oublier() -> None:
    global _memo
    with _verrou:
        _memo = None


def supprimer(run_id: int) -> None:
    from cal_iut.api import relecture

    if not get_repo().supprimer_brouillon(run_id):
        raise BrouillonIntrouvable(run_id)
    relecture.arreter(run_id)
    oublier()


class PublicationRefusee(ValueError):
    pass


def calcule_avec_le_calendrier_actuel(run: object) -> bool:
    """Faux pour un brouillon créé avant le dernier changement de calendrier
    (changement d'année, ou correction de l'année en cours) : ses numéros de
    semaine ne désignent plus les mêmes dates."""
    from datetime import datetime, timezone

    from cal_iut.api import state as etats
    from cal_iut.ingestion import reglages

    try:
        en_cours = reglages.annee_en_cours(etats.etat_principal().config_dir)
        depuis = datetime.fromisoformat(en_cours["depuis"]) if en_cours and en_cours["depuis"] else None
    except (ValueError, TypeError):
        return True
    cree = getattr(run, "created_at", None)
    if depuis is None or cree is None:
        # Jamais changé d'année (ou retour à l'année d'origine sans trace).
        return True
    if cree.tzinfo is None:
        cree = cree.replace(tzinfo=timezone.utc)
    return cree >= depuis


def publier(run_id: int) -> dict[str, object]:
    """Met un brouillon en service : il devient le planning de son groupe
    de semestres, à côté de celui de l'autre groupe (`semestres_charges`).

    Refusé pour le semestre EN COURS : son planning est celui que Celcat
    suit séance par séance, le remplacer d'un coup y ferait partir des
    centaines de créations et de suppressions. Un semestre déjà en service
    se corrige dans les vues, pas en republiant.
    """
    from cal_iut.api import main as api
    from cal_iut.api import revision, sauvegardes_db, semestres_charges
    from cal_iut.api import state as etats

    repo = get_repo()
    run = repo.get_brouillon(run_id)
    if run is None:
        raise BrouillonIntrouvable(run_id)
    groupe = groupe_du_run(run)
    if groupe is None:
        raise PublicationRefusee("Seul un brouillon de semestre impair ou pair se publie depuis l'interface.")
    principal = etats.etat_principal()
    if not calcule_avec_le_calendrier_actuel(run):
        raise PublicationRefusee(
            "Ce brouillon a été calculé avec un autre calendrier (l'année universitaire a changé depuis) : "
            "ses séances tomberaient aux mauvaises dates. Relancez une génération."
        )
    en_service = semestres_charges.runs_par_groupe()
    if en_service:
        en_cours = semestres_charges.groupe_en_cours(
            sorted({*en_service, groupe}), principal.calendar, api._today()
        )
        if groupe == en_cours:
            raise PublicationRefusee(
                f"Le {GROUPES[groupe]['libelle'].lower()} est le semestre en cours : son planning ne se remplace pas "
                "depuis l'interface. Corrigez-le dans les vues."
            )
    sauvegardes_db.sauvegarder_avant_remplacement(principal.db_path)
    remplace = en_service.get(groupe)
    publie = repo.publier_run(run_id, {salle.id: salle.label for salle in principal.rooms})
    oublier()
    semestres_charges.restaurer(principal)
    revision.incrementer("brouillon_publie")
    return {
        "publie": publie.id,
        "groupe": groupe,
        "libelle": libelle_du_run(publie),
        "remplace": remplace.id if remplace is not None else None,
        "semestres_charges": semestres_charges.pour_payload(),
    }


class ImportRefuse(ValueError):
    pass


def importer(
    groupe: str,
    placements: list[dict[str, object]],
    *,
    status: str = "FEASIBLE",
    objective_value: int | None = None,
    gap_penalty: int = 0,
) -> dict[str, object]:
    """Enregistre comme BROUILLON un emploi du temps calculé ailleurs
    (`cal-iut poste envoyer`, cf. `generation/poste.py`).

    Le calcul a dû partir des mêmes données que le serveur : chaque séance
    placée doit exister ici, sinon le brouillon est refusé en entier (un
    planning calculé sur une autre maquette ne se relit pas à moitié).
    Comme toute génération, rien n'entre en service et rien ne part vers
    Celcat.
    """
    from cal_iut.db.repository import ETAT_BROUILLON
    from cal_iut.ingestion.pipeline import run_ingestion

    if groupe not in GROUPES:
        raise ImportRefuse(f"Groupe de semestres inconnu : {groupe!r}")
    if not placements:
        raise ImportRefuse("Aucune séance placée dans cet envoi.")
    service = get_state()
    attendues = {s.id for s in run_ingestion(service.config_dir, semestre_group=groupe).sessions}
    recues = [str(p.get("session_id") or "") for p in placements]
    inconnues = sorted({i for i in recues if i not in attendues})
    if inconnues:
        raise ImportRefuse(
            f"{len(inconnues)} séance(s) de cet envoi n'existent pas sur ce serveur "
            f"(par exemple {inconnues[0]}) : le calcul n'est pas parti des mêmes données. "
            "Récupérez les données du serveur, puis relancez le calcul."
        )
    if len(set(recues)) != len(recues):
        raise ImportRefuse("Une même séance est placée deux fois dans cet envoi.")
    salles = {salle.id for salle in service.rooms}
    for p in placements:
        try:
            semaine, jour, creneau = int(p["week"]), int(p["day"]), int(p["slot"])  # type: ignore[call-overload]
        except (KeyError, TypeError, ValueError) as exc:
            raise ImportRefuse(f"Placement illisible pour la séance {p.get('session_id')}.") from exc
        if not (0 <= semaine < 60 and 0 <= jour < 5 and 0 <= creneau < 6):
            raise ImportRefuse(f"Placement hors de la grille pour la séance {p.get('session_id')}.")
        if not p.get("course_code"):
            raise ImportRefuse(f"Placement sans module pour la séance {p.get('session_id')}.")
        if p.get("room_id") and p["room_id"] not in salles:
            raise ImportRefuse(f"Salle inconnue de ce serveur : {p['room_id']}.")
    run = get_repo().save_run(
        parcours="MMI",
        semestre=groupe.upper(),
        status=status,
        objective_value=objective_value,
        gap_penalty=gap_penalty,
        weeks=max(int(p["week"]) for p in placements) + 1,  # type: ignore[call-overload]
        solver_placements=placements,
        current_placements=[],
        etat=ETAT_BROUILLON,
    )
    oublier()
    return {
        **_resume(run, len(placements)),
        "seances_du_semestre": len(attendues),
        "non_placees": len(attendues) - len(placements),
    }


# ── Routes (administrateurs) ───────────────────────────────────────────

from fastapi import APIRouter, Depends, HTTPException, Request, Response  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from cal_iut.api import accounts  # noqa: E402

router = APIRouter(prefix="/brouillons", dependencies=[Depends(accounts.require_role("admin"))])


@router.get("")
def lister_brouillons() -> dict[str, object]:
    return lister()


class ImportRequest(BaseModel):
    semestre_group: str = Field(description="« odd » (S1, S3, S5) ou « even » (S2, S4, S6)")
    placements: list[dict[str, object]]
    status: str = "FEASIBLE"
    objective_value: int | None = None
    gap_penalty: int = 0
    origine: dict[str, object] | None = None


@router.post("/importer", status_code=201)
def importer_brouillon(demande: ImportRequest) -> dict[str, object]:
    """Dépose un emploi du temps calculé sur un poste (cf. `importer`)."""
    try:
        return importer(
            demande.semestre_group,
            demande.placements,
            status=demande.status,
            objective_value=demande.objective_value,
            gap_penalty=demande.gap_penalty,
        )
    except ImportRefuse as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/{run_id}/app-state")
def lire_brouillon(run_id: int) -> Response:
    """Le brouillon sous la forme de `/app-state` : l'interface l'affiche
    dans les vues habituelles, en lecture seule."""
    from cal_iut.api import cache_http

    try:
        contenu = payload(run_id)
    except BrouillonIntrouvable as exc:
        raise HTTPException(404, "Ce brouillon n'existe pas ou a déjà été publié.") from exc
    return Response(
        cache_http.serialiser_json(contenu),
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/{run_id}/timetable")
def lire_placements_du_brouillon(
    run_id: int,
    group_id: str | None = None,
    teacher_code: str | None = None,
    room_id: str | None = None,
    week: int | None = None,
) -> Response:
    """Même réponse que `/timetable`, sur les placements du brouillon."""
    from cal_iut.api import cache_http
    from cal_iut.api import main as api

    try:
        a_part = etat(run_id)
    except BrouillonIntrouvable as exc:
        raise HTTPException(404, "Ce brouillon n'existe pas ou a déjà été publié.") from exc
    reponse = api._calculer_timetable(group_id, teacher_code, room_id, week, state=a_part)
    return Response(
        cache_http.serialiser_json(reponse),
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/{run_id}/controles/doublons")
def doublons_du_brouillon(run_id: int, semaine: int | None = None) -> dict[str, object]:
    """Même réponse que `/controles/doublons`, sur le brouillon : salles ou
    enseignants pris deux fois dans l'emploi du temps calculé."""
    from cal_iut.api import doublons

    try:
        a_part = etat(run_id)
    except BrouillonIntrouvable as exc:
        raise HTTPException(404, "Ce brouillon n'existe pas ou a déjà été publié.") from exc
    return {"doublons": doublons.doublons(a_part, semaine)}


@router.post("/{run_id}/publier")
def publier_brouillon(run_id: int) -> dict[str, object]:
    """Met le brouillon en service (cf. `publier`)."""
    try:
        return publier(run_id)
    except BrouillonIntrouvable as exc:
        raise HTTPException(404, "Ce brouillon n'existe pas ou a déjà été publié.") from exc
    except PublicationRefusee as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{run_id}/partage", status_code=201)
def partager_brouillon(run_id: int, request: Request) -> dict[str, object]:
    """Crée le lien de relecture à donner aux enseignants (cf.
    `api/relecture.py`). Le lien déjà donné pour ce groupe de semestres est
    gardé : il montre désormais ce brouillon."""
    from cal_iut.api import relecture

    run = get_repo().get_brouillon(run_id)
    groupe = groupe_du_run(run) if run is not None else None
    if run is None or groupe is None:
        raise HTTPException(404, "Ce brouillon n'existe pas ou a déjà été publié.")
    par = getattr(getattr(request.state, "user", None), "email", None) or "administrateur"
    return relecture.partager(run_id, groupe, par)


class MailsRelectureRequest(BaseModel):
    codes: list[str]


def _partage_du_run(run_id: int) -> dict[str, object]:
    from cal_iut.api import relecture

    partage = relecture.partages().get(run_id)
    if partage is None:
        raise HTTPException(409, "Partagez d'abord ce brouillon : le mail contient le lien de relecture.")
    return partage


@router.get("/{run_id}/relecture-enseignants")
def destinataires_de_la_relecture(run_id: int) -> dict[str, object]:
    """Les enseignants de ce brouillon, avec s'ils ont une adresse et si le
    mail de relecture leur est déjà parti. Les adresses ne sortent jamais."""
    from cal_iut.api import mailer, main as api, relecture
    from cal_iut.ingestion.config_loader import load_teacher_contacts

    _partage_du_run(run_id)
    try:
        a_part = etat(run_id)
    except BrouillonIntrouvable as exc:
        raise HTTPException(404, "Ce brouillon n'existe pas ou a déjà été publié.") from exc
    contacts = load_teacher_contacts(a_part.config_dir)
    noms = api._noms_enseignants(a_part)
    deja = relecture.envois(run_id)
    nb: dict[str, int] = {}
    for p in a_part.timetable:
        for code in p.teacher_codes or []:
            nb[code] = nb.get(code, 0) + 1
    return {
        "configure": mailer.is_configured(),
        "enseignants": [
            {
                "code": code,
                "nom": noms.get(code, code),
                "a_un_mail": bool(contacts.get(code)),
                "seances": nb[code],
                "envoye_le": deja.get(code),
            }
            for code in sorted(nb)
        ],
    }


@router.post("/{run_id}/relecture-enseignants/envoyer")
def envoyer_la_relecture(run_id: int, demande: MailsRelectureRequest) -> dict[str, object]:
    """Envoie à chaque enseignant choisi son lien de relecture. Sélection
    toujours explicite ; un échec n'interrompt pas les autres envois."""
    from cal_iut.api import mailer, main as api, relecture
    from cal_iut.ingestion.config_loader import load_teacher_contacts

    partage = _partage_du_run(run_id)
    try:
        a_part = etat(run_id)
    except BrouillonIntrouvable as exc:
        raise HTTPException(404, "Ce brouillon n'existe pas ou a déjà été publié.") from exc
    run = get_repo().get_brouillon(run_id)
    libelle = libelle_du_run(run) if run is not None else f"brouillon n° {run_id}"
    contacts = load_teacher_contacts(a_part.config_dir)
    noms = api._noms_enseignants(a_part)
    jours = relecture.duree_de_vie().days
    resultats: list[dict[str, object]] = []
    for code in dict.fromkeys(demande.codes):
        email = contacts.get(code)
        if not email:
            resultats.append({"code": code, "ok": False, "erreur": "Aucune adresse connue pour ce trigramme."})
            continue
        try:
            lien = relecture.lien_personnel(mailer.public_base_url(), code, str(partage["jeton"]))
            seances = sum(1 for p in a_part.timetable if code in (p.teacher_codes or []))
            sujet, texte, html_body = relecture.texte_du_mail(noms.get(code, code), libelle, lien, seances, jours)
            mailer.send_email(email, sujet, texte, html=html_body, reply_to=mailer.reply_to_relecture())
            relecture.noter_envoi(run_id, code)
            resultats.append({"code": code, "ok": True})
        except Exception as exc:  # noqa: BLE001 — un envoi raté ne coupe pas les suivants
            resultats.append({"code": code, "ok": False, "erreur": str(exc)})
    return {"resultats": resultats}


@router.delete("/{run_id}/partage")
def arreter_le_partage(run_id: int) -> dict[str, object]:
    from cal_iut.api import relecture

    return {"arrete": relecture.arreter(run_id)}


@router.delete("/{run_id}")
def supprimer_brouillon(run_id: int) -> dict[str, object]:
    try:
        supprimer(run_id)
    except BrouillonIntrouvable as exc:
        raise HTTPException(404, "Ce brouillon n'existe pas ou a déjà été publié.") from exc
    return {"supprime": run_id}
