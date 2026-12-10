"""Hook post-écriture planning → file d'attente Celcat.

Ne doit jamais faire échouer une réponse HTTP de placement : toute
exception est rattrapée par `apres_ecriture_planning` — mais jamais en
silence (audit du 29/09/2026, P1-6) : journalisée, et inscrite au journal
Celcat (`kind="blocked"`) pour que l'écran Celcat la montre.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import yaml

from cal_iut.api.state import get_state
from cal_iut.celcat.etat import charger, live_actuel
from cal_iut.celcat.file_attente import (
    autoriser_suppression,
    enfiler,
    evenement_connu,
    retenir_evenement,
)
from cal_iut.celcat.lecture import EvenementCelcat, meme_creneau
from cal_iut.celcat.logs import append as append_log
from cal_iut.celcat.mapping import (
    SEPARATEUR_GROUPE,
    SLOT_TIMES,
    libelle_groupe_celcat,
    load_celcat_config,
    noms_groupes_celcat,
)

logger = logging.getLogger(__name__)

_placement_retire: Any = None

_CHEMIN_GROUPES_CELCAT = (
    Path(__file__).resolve().parents[3] / "data" / "config" / "celcat_groupes.yaml"
)
_GROUPES_CELCAT: dict[str, int] | None = None


def _groupes_celcat() -> dict[str, int]:
    """IDs Celcat des groupes (`data/config/celcat_groupes.yaml`) — la même
    source que `ecriture.py::_groupes_connus`, lue ici en pure local (aucun
    appel RPC) pour porter un `group_id` sur chaque job de suppression, y
    compris quand l'événement Live n'a pas encore été vu par ce process."""
    global _GROUPES_CELCAT
    if _GROUPES_CELCAT is None:
        lus: dict[str, int] = {}
        if _CHEMIN_GROUPES_CELCAT.exists():
            data = yaml.safe_load(_CHEMIN_GROUPES_CELCAT.read_text(encoding="utf-8")) or {}
            if isinstance(data, dict):
                for cle, val in data.items():
                    try:
                        lus[str(cle)] = int(val)
                    except (TypeError, ValueError):
                        continue
        _GROUPES_CELCAT = lus
    return _GROUPES_CELCAT


def _group_id_celcat(session: Any) -> int | None:
    if session is None:
        return None
    semestre = str(getattr(session, "semestre", "") or "").strip()
    groupe_label = _libelle_groupe(session).strip()
    if not semestre or not groupe_label:
        return None
    nom = f"BUT MMI {semestre} {libelle_groupe_celcat(groupe_label)}"
    return _groupes_celcat().get(nom)


def noter_placement_retire(placement: Any) -> None:
    global _placement_retire
    _placement_retire = placement


def apres_ecriture_planning(session_id: str, action: str) -> None:
    try:
        _executer(session_id, action)
    except Exception as exc:  # noqa: BLE001 — ne jamais faire échouer le placement déjà réussi
        # Avant : `return` muet — la modification n'atteignait jamais Celcat
        # et rien ne le disait.
        logger.exception("File Celcat : échec de mise en file (%s %s)", action, session_id)
        try:
            append_log(
                kind="blocked",
                motif=f"mise en file Celcat impossible ({action}) : {exc}",
                session_id=session_id,
                regrouper=True,
            )
        except Exception:  # noqa: BLE001
            logger.exception("Journal Celcat : écriture impossible")


def _event_id_journal(row: dict[str, Any]) -> int | None:
    brut = row.get("event_id")
    if brut in (None, "", 0, "0"):
        return None
    try:
        return int(brut)
    except (TypeError, ValueError):
        return None


def _placement_pour(session_id: str) -> Any:
    state = get_state()
    trouve = next((p for p in state.timetable if p.session_id == session_id), None)
    if trouve is not None:
        return trouve
    if getattr(_placement_retire, "session_id", None) == session_id:
        return _placement_retire
    return None


def _enseignants_de(session: Any) -> list[str]:
    """Les enseignants de la séance, dans l'ordre — le premier est celui que
    Celcat recevra. Le placement d'abord (il porte une réaffectation), la
    séance à défaut."""
    placement = _placement_pour(str(getattr(session, "id", "") or getattr(session, "session_id", "") or ""))
    codes = list(getattr(placement, "teacher_codes", None) or []) if placement is not None else []
    return codes or list(getattr(session, "teacher_codes", None) or [])


def _regle(session: Any, cfg: Any) -> tuple[Any, str]:
    """La règle d'envoi de la séance (`mapping.regle_pour`), même décision
    que le plan et le worker."""
    from cal_iut.celcat.mapping import regle_pour

    type_seance = str(getattr(getattr(session, "session_type", None), "value", "") or "")
    return regle_pour(cfg, str(getattr(session, "course_code", "") or ""), type_seance, _enseignants_de(session))


def _sans_code_celcat(session: Any) -> str | None:
    if session is None:
        return None
    state = get_state()
    cfg = load_celcat_config(state.config_dir)
    code = str(getattr(session, "course_code", "") or "").upper()
    if not code:
        return None
    if any(_regle(session, cfg)):
        # Règle d'envoi : la matière n'est pas exigée (WR100BU, PTUT d'un
        # cours sans code). Un refus d'enseignant est dit par
        # `_non_envoye_voulu`.
        return None
    if not cfg.modules.get(code):
        return f"{getattr(session, 'course_code', code)} sans code Celcat"
    return None


def _non_envoye_voulu(session: Any) -> str | None:
    """Motif « sans code (voulu) » du cours de la séance (30/09/2026) :
    rien ne part vers Celcat, et ce n'est ni un blocage ni un échec à
    signaler — la décision est prise (`celcat.yaml::sans_code_voulu`)."""
    if session is None:
        return None
    code = str(getattr(session, "course_code", "") or "").upper()
    cfg = load_celcat_config(get_state().config_dir)
    regle, refus = _regle(session, cfg)
    if refus:
        # Règle d'envoi : seules les interventions des enseignants de la
        # règle partent ; les autres ne partent pas, par décision.
        return refus
    if regle is not None:
        # Une règle passe devant « sans code (voulu) » (PTUT).
        return None
    if not code or cfg.modules.get(code):
        return None
    voulu = (cfg.sans_code.get("cours") or {}).get(code)
    if not voulu:
        return None
    return f"module {code} sans code Celcat, voulu : {voulu.get('motif') or 'sans motif'}"


def _libelle_groupe(session: Any) -> str:
    state = get_state()
    labels = {g.id: g.label for g in state.groups}
    ids = list(getattr(session, "group_ids", None) or [])
    if not ids:
        return ""
    return str(labels.get(ids[0], ids[0]))


def _creneau(placement: Any) -> tuple[int, str]:
    slot = int(getattr(placement, "slot", 0) or 0)
    jour = int(getattr(placement, "day", 0) or 0) + 1
    heure = SLOT_TIMES[slot][0] if 0 <= slot < len(SLOT_TIMES) else ""
    return jour, heure


def correspond_live(session: Any, placement: Any, ev: EvenementCelcat) -> bool:
    code = str(getattr(session, "course_code", "") or "").strip().upper()
    if not code:
        return False
    nom = (ev.module_nom or "").upper()
    if not nom.startswith(code):
        return False
    libelles = {g.id: g.label for g in get_state().groups}
    ids = list(getattr(session, "group_ids", None) or [])
    groupes = [str(libelles.get(g, g)).strip().upper() for g in ids] if len(ids) > 1 else [
        _libelle_groupe(session).strip().upper()
    ]
    vu = ev.groupe_nom.strip().upper()
    if any(groupes) and not any(g and g in vu for g in groupes):
        return False
    jour, heure = _creneau(placement)
    if ev.jour and ev.jour != jour:
        return False
    # `meme_creneau` et non `!=` : Celcat exprime nos horaires avec le fuseau
    # historique de Paris (9'21" d'écart), donc « 15:20 » chez lui vaut notre
    # « 15:30 ». La comparaison stricte échouait pour TOUTES les séances, et
    # un évènement pourtant bien placé finissait signalé comme « extra ».
    if ev.heure_debut and heure and not meme_creneau(ev.heure_debut, heure):
        return False
    return True


def _trouver_evenement(event_id: int) -> EvenementCelcat | None:
    for ev in live_actuel():
        if ev.event_id == event_id:
            retenir_evenement(ev)
            return ev
    return evenement_connu(event_id)


def _libelle_horaire_pause(horaire: dict[str, Any] | None) -> str:
    """Même format que `export/html_view.py::_libelle_horaire` (dupliqué à
    dessein, comme `SLOT_TIMES` juste au-dessus — même raison : `export/`
    n'a rien à importer de `celcat/`, ni l'inverse)."""
    if not horaire:
        return "?"

    def _un(hhmm: str) -> str:
        h, m = hhmm.split(":")
        return f"{int(h)}h" if m == "00" else f"{int(h)}h{m}"

    return f"{_un(horaire.get('debut', ''))}–{_un(horaire.get('fin', ''))}"


def _executer(session_id: str, action: str) -> None:
    doc = charger()
    if not doc.get("saisie_active"):
        return

    state = get_state()
    session = state.sessions_by_id.get(session_id)

    # Évènement à horaire libre tombé dans la pause méridienne
    # (`metadata["pause_midi"]`, retour Jules 23/09/2026 : présentation PAC
    # 13h15-14h). Le writer Celcat ne connaît que les six créneaux fixes
    # (`SLOT_TIMES` ci-dessus) : l'évènement n'est STOCKÉ sur le créneau 3
    # (14h-15h30) que pour l'affichage cal-iut (Vue Promo, ligne "pause"),
    # jamais un horaire à pousser tel quel — le pousser enverrait 14h-15h30
    # à Celcat pour un évènement qui a lieu 13h15-14h. Bloqué et journalisé
    # AVANT même de regarder si un code Celcat existe : aucun horaire ne le
    # sauverait ici, c'est le CRÉNEAU lui-même qui est faux.
    if session is not None and (getattr(session, "metadata", None) or {}).get("pause_midi"):
        motif = (
            f"évènement hors créneau ({_libelle_horaire_pause(session.metadata.get('horaire'))}) : "
            "à saisir à la main dans Celcat"
        )
        append_log(
            kind="blocked",
            motif=motif,
            session_id=session_id,
            course_code=getattr(session, "course_code", None),
        )
        return

    voulu = _non_envoye_voulu(session)
    if voulu:
        append_log(
            kind="non_envoye",
            motif=voulu,
            session_id=session_id,
            course_code=getattr(session, "course_code", None),
            regrouper=True,
        )
        return

    motif = _sans_code_celcat(session)
    if motif:
        append_log(
            kind="blocked",
            motif=motif,
            session_id=session_id,
            course_code=getattr(session, "course_code", None),
        )
        try:
            from cal_iut.api import notifications

            notifications.signaler(
                "celcat_echec",
                f"{session_id} : {motif}",
            )
            notifications.envoyer_si_temps_ecoule()
        except Exception:  # noqa: BLE001
            pass
        return

    journal = doc.get("journal")
    journal = journal if isinstance(journal, dict) else {}
    placement = _placement_pour(session_id)
    semaine = getattr(placement, "week", None)
    cibles = _cibles(session_id, session, placement)

    if action in ("create", "update"):
        for cible, group_id in cibles:
            row = _ligne_journal(journal, session_id, cible, group_id)
            event_id = _event_id_journal(row) if row else None
            if event_id is None:
                job: dict[str, Any] = {"action": "create", "session_id": cible}
            elif action == "update":
                job = {"action": "update", "session_id": cible, "event_id": event_id}
            else:
                continue
            if semaine is not None:
                job["semaine"] = semaine
            enfiler(job)
        return

    if action != "delete":
        return

    # Tout ce que le journal a écrit pour cette séance, sous son identifiant
    # nu ou sous celui d'un de ses groupes, y compris un groupe retiré depuis.
    saisies = {
        cle: row
        for cle, row in journal.items()
        if (cle == session_id or cle.startswith(session_id + SEPARATEUR_GROUPE))
        and isinstance(row, dict)
        and _event_id_journal(row) is not None
    }
    groupes = dict(cibles)
    for cle, row in saisies.items():
        _enfiler_suppression(cle, _event_id_journal(row), groupes.get(cle), row, semaine)
    if saisies or len(cibles) > 1:
        # Séance à plusieurs groupes sans trace au journal : rien à deviner,
        # la comparaison de nuit signalera les évènements en trop.
        return

    if session is None or placement is None:
        return
    hits = [ev for ev in live_actuel() if correspond_live(session, placement, ev)]
    if len(hits) != 1:
        return
    unique = hits[0]
    if not autoriser_suppression(unique):
        return
    job = {"action": "delete", "session_id": session_id, "event_id": unique.event_id}
    group_id = _group_id_celcat(session)
    gid = group_id if group_id is not None else unique.group_id
    if gid is not None:
        job["group_id"] = gid
    if semaine is not None:
        job["semaine"] = semaine
    enfiler(job)


def _cibles(session_id: str, session: Any, placement: Any) -> list[tuple[str, int | None]]:
    """Les évènements Celcat d'une séance : `(identifiant, group_id)`. Un seul
    en général, un par groupe pour une séance commune (`<id>@TP A`…)."""
    ids = list(
        getattr(placement, "group_ids", None) or getattr(session, "group_ids", None) or []
    )
    libelles = {g.id: g.label for g in get_state().groups}
    noms = noms_groupes_celcat([str(libelles.get(g, g)) for g in ids])
    if len(noms) <= 1:
        return [(session_id, _group_id_celcat(session))]
    semestre = str(getattr(session, "semestre", "") or "").strip()
    return [
        (
            f"{session_id}{SEPARATEUR_GROUPE}{nom}",
            _groupes_celcat().get(f"BUT MMI {semestre} {nom}"),
        )
        for nom in noms
    ]


def _ligne_journal(
    journal: dict[str, Any], session_id: str, cible: str, group_id: int | None
) -> dict[str, Any] | None:
    """La ligne du journal d'un évènement. À défaut, celle de la même séance
    sous un autre identifiant (nu ↔ `@groupe`) écrite sur le MÊME groupe
    Celcat : la recréer poserait un doublon."""
    row = journal.get(cible)
    if isinstance(row, dict):
        return row
    if group_id is None:
        return None
    for cle, autre in journal.items():
        if (
            (cle == session_id or cle.startswith(session_id + SEPARATEUR_GROUPE))
            and isinstance(autre, dict)
            and str(autre.get("group_id") or "") == str(group_id)
        ):
            return autre
    return None


def _enfiler_suppression(
    cible: str,
    event_id: int,
    group_id: int | None,
    row: dict[str, Any],
    semaine: int | None,
) -> None:
    ev = _trouver_evenement(event_id)
    if ev is not None and not autoriser_suppression(ev):
        return
    # Le groupe sur lequel nous avons ÉCRIT d'abord : la séance a pu changer
    # de groupe, ou disparaître (séance personnalisée effacée).
    if str(row.get("group_id") or "").isdigit():
        group_id = int(row["group_id"])
    if group_id is None and ev is not None:
        group_id = ev.group_id
    job: dict[str, Any] = {"action": "delete", "session_id": cible, "event_id": event_id}
    if group_id is not None:
        job["group_id"] = group_id
    if semaine is not None:
        job["semaine"] = semaine
    enfiler(job)
