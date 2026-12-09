"""Saisie Celcat automatique : semaines sans pastille, échecs qualifiés,
salles prises par un autre département (09/12/2026)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from test_celcat_nuit import _executer_nuit, planning  # noqa: F401 (fixture)

from celcat_sync_helpers import (
    SEMAINE,
    activer_saisie,
    jobs_en_attente,
    poser_semaines_celcat,
    vider_file,
)
from test_celcat_rpc import FaussePage

from cal_iut.celcat import automatisation, salles_prises


def test_auto_semaines_ferme_par_defaut(monkeypatch) -> None:
    monkeypatch.delenv("CAL_IUT_CELCAT_AUTO_SEMAINES", raising=False)
    monkeypatch.delenv("CAL_IUT_CELCAT_REATTRIBUTION_SALLE", raising=False)
    assert not automatisation.auto_semaines_actif()
    assert not automatisation.reattribution_salle_active()


def test_balayage_couvre_toutes_les_semaines_sans_pastille(planning, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv("CAL_IUT_CELCAT_AUTO_SEMAINES", "on")
    # Horloge indépendante de la date réelle : aucune semaine « passée ».
    monkeypatch.setattr("cal_iut.celcat.etat.semaines_celcat_passees", lambda **_k: [])
    activer_saisie(planning)  # aucune semaine cochée
    vider_file()
    poser_semaines_celcat()
    _executer_nuit(FaussePage())
    ids = {j.get("session_id") for j in jobs_en_attente()}
    assert {"s-sem-validee", "s-hors-lot"} <= ids


def test_balayage_ignore_les_semaines_non_cochees_si_interrupteur_ferme(planning, monkeypatch) -> None:  # noqa: F811
    monkeypatch.delenv("CAL_IUT_CELCAT_AUTO_SEMAINES", raising=False)
    activer_saisie(planning)
    vider_file()
    poser_semaines_celcat()
    _executer_nuit(FaussePage())
    assert jobs_en_attente() == []


def test_semaines_a_balayer_exclut_les_passees() -> None:
    etat = SimpleNamespace(timetable=[SimpleNamespace(week=1), SimpleNamespace(week=2)])
    assert automatisation.semaines_a_balayer(etat, {1}) == {2}


@pytest.mark.parametrize(
    ("motif", "transitoire"),
    [("Timeout 30s en attendant Celcat", True), ("HTTP 503 Bad Gateway", True),
     ("ids irrésolus : salle introuvable", False), ("refus de droits", False)],
)
def test_qualification_des_echecs(motif, transitoire) -> None:
    assert automatisation.echec_transitoire(motif) is transitoire
    assert automatisation.qualifier_echec(motif).startswith(
        "[transitoire" if transitoire else "[à traiter"
    )


def _etat_conflit(locked=False):
    placement = SimpleNamespace(session_id="s1", week=0, day=0, slot=0, room_id="A.018",
                                room_label="A.018", course_code="WR1")
    session = SimpleNamespace(locked=locked)
    return SimpleNamespace(timetable=[placement], sessions_by_id={"s1": session},
                           calendar=None, semestre_group="odd"), placement


def _brancher(monkeypatch, etat):
    from cal_iut.api import occupations_externes

    monkeypatch.setattr(occupations_externes, "seances_en_conflit", lambda _s: [{
        "seance_id": "s1", "course_code": "WR1", "semaine": 0, "ressource_type": "salle",
        "ressource": "A.018", "ressource_libelle": "A.018", "departement": "RHU",
        "debut": "08:00", "fin": "10:00", "date": "2027-01-27",
    }])
    monkeypatch.setattr(salles_prises, "_a_venir", lambda _s, _w: True)
    journal: list[dict] = []
    monkeypatch.setattr(salles_prises, "journaliser", lambda **kw: journal.append(kw))
    return journal


def test_salle_prise_signalee_sans_changement_quand_interrupteur_ferme(monkeypatch) -> None:
    etat, placement = _etat_conflit()
    journal = _brancher(monkeypatch, etat)
    ecrits: list = []
    bilan = salles_prises.traiter(
        etat, chercher_salle=lambda *_a: SimpleNamespace(id="A.020", label="A.020"),
        enregistrer=lambda *a: ecrits.append(a), apres_ecriture=lambda *a: ecrits.append(a),
        appliquer=False,
    )
    assert ecrits == []
    assert placement.room_id == "A.018"
    assert bilan[0]["etat"] == "proposée : A.020"
    assert "RHU" in journal[0]["motif"] and "A.020" in journal[0]["motif"]


def test_salle_prise_remplacee_et_renvoyee_quand_interrupteur_ouvert(monkeypatch) -> None:
    etat, placement = _etat_conflit()
    _brancher(monkeypatch, etat)
    renvois: list = []

    def _enr(p, rid, lab):
        p.room_id, p.room_label = rid, lab

    bilan = salles_prises.traiter(
        etat, chercher_salle=lambda *_a: SimpleNamespace(id="A.020", label="A.020"),
        enregistrer=_enr, apres_ecriture=lambda sid, act: renvois.append((sid, act)),
        appliquer=True,
    )
    assert placement.room_id == "A.020"
    assert renvois == [("s1", "update")]
    assert bilan[0]["etat"] == "remplacée par A.020"


def test_salle_prise_sans_solution_ni_changement(monkeypatch) -> None:
    etat, placement = _etat_conflit()
    journal = _brancher(monkeypatch, etat)
    bilan = salles_prises.traiter(
        etat, chercher_salle=lambda *_a: None, enregistrer=lambda *a: pytest.fail("écrit"),
        apres_ecriture=lambda *a: pytest.fail("renvoyé"), appliquer=True,
    )
    assert placement.room_id == "A.018"
    assert bilan[0]["etat"] == "sans solution"
    assert "aucune salle libre" in journal[0]["motif"]


def test_seance_verrouillee_jamais_touchee(monkeypatch) -> None:
    etat, placement = _etat_conflit(locked=True)
    _brancher(monkeypatch, etat)
    bilan = salles_prises.traiter(
        etat, chercher_salle=lambda *_a: pytest.fail("cherché"),
        enregistrer=lambda *a: pytest.fail("écrit"), apres_ecriture=lambda *a: None, appliquer=True,
    )
    assert bilan[0]["etat"] == "verrouillée"
