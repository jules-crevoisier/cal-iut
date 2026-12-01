"""Le calcul d'un groupe de semestres tient compte de ce que l'AUTRE groupe,
en service, occupe encore.

Run réel du 01/12/2026 : le semestre impair des alternants court jusqu'au 12
mars 2027, le pair commence le 1er février. Le brouillon du pair croisait
l'impair en service sur 38 créneaux d'étudiants, 49 d'enseignants et 74 de
salles."""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import pytest

from cal_iut.generation import autre_semestre


class _Calendrier:
    """Semaine 0 = lundi 31/08/2026 ; l'impair démarre à la semaine 0."""

    def __init__(self):
        self.teaching_mondays = [date.fromordinal(date(2026, 8, 31).toordinal() + 7 * i) for i in range(30)]

    def week_day_to_date(self, week, day):
        if not (0 <= week < len(self.teaching_mondays)):
            return None
        return date.fromordinal(self.teaching_mondays[week].toordinal() + day)


def _etat_impair():
    def seance(parcours, code, duree=1):
        return SimpleNamespace(parcours=parcours, course_code=code, duration_slots=duree)

    def place(identifiant, semaine, jour, creneau, code, enseignants, salle):
        return SimpleNamespace(session_id=identifiant, week=semaine, day=jour, slot=creneau,
                               course_code=code, teacher_codes=enseignants, room_id=salle)

    return SimpleNamespace(
        calendar=_Calendrier(),
        sessions_by_id={
            "avant": seance("BUT1", "WR101"),
            "fc": seance("BUT3-DEV-FC", "WR501D", duree=2),
            "sae": seance("BUT2-CREACOM-FC", "WSA302M"),
        },
        timetable=[
            place("avant", 10, 0, 0, "WR101", ["AAA"], "h101"),       # novembre : hors du pair
            place("fc", 23, 2, 1, "WR501D", ["BBB", "CCC"], "h009"),  # mercredi 10/02/2027
            place("sae", 22, 0, 3, "WSA302M", ["DDD"], None),         # lundi 01/02/2027
        ],
    )


@pytest.fixture
def decalage_nul(monkeypatch):
    from cal_iut.calendar import academic

    monkeypatch.setattr(academic, "semester_week_offset", lambda calendrier, semestre: 0)


def test_seules_les_seances_de_la_periode_calculee_sont_relevees(decalage_nul):
    fenetre = SimpleNamespace(parcours=None, course_codes=["WSA302M"], dates=[date(2027, 2, 2), date(2026, 12, 1)])
    bloc = autre_semestre.construire("even", _etat_impair(), date(2027, 2, 1), date(2027, 6, 30), [fenetre])

    assert bloc["source"] == "odd"
    assert bloc["seances"] == 2
    enseignants = sorted((e["code"], e["date"], e["debut"], e["fin"]) for e in bloc["evenements"] if e["type"] == "enseignant")
    assert enseignants == [
        ("BBB", "2027-02-10", "09:30", "12:30"),  # deux créneaux d'affilée
        ("CCC", "2027-02-10", "09:30", "12:30"),
        ("DDD", "2027-02-01", "14:00", "15:30"),
    ]
    assert [(e["code"], e["date"]) for e in bloc["evenements"] if e["type"] == "salle"] == [("h009", "2027-02-10")]
    promotions = {(p["parcours"], p["date"]): p["slots"] for p in bloc["promotions"]}
    assert promotions == {
        ("BUT3-DEV-FC", "2027-02-10"): [1, 2],
        ("BUT2-CREACOM-FC", "2027-02-01"): [3],
        # Journée de SAE de l'impair : fermée entière à la promotion.
        ("BUT2-CREACOM-FC", "2027-02-02"): [0, 1, 2, 3, 4, 5],
    }


def _deposer(tmp_path, bloc, groupe="even"):
    (tmp_path / "data" / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "state" / autre_semestre.NOM_FICHIER).write_text(
        json.dumps({groupe: bloc}), encoding="utf-8"
    )
    return tmp_path / "data" / "state"


def test_rien_ne_s_applique_hors_d_un_calcul(tmp_path, monkeypatch):
    """L'affichage et les déplacements à la main ne doivent pas voir l'impair
    en service en conflit avec lui-même."""
    etat = _deposer(tmp_path, {"evenements": [{"type": "salle", "code": "h009"}], "promotions": []})
    monkeypatch.delenv(autre_semestre.VARIABLE, raising=False)
    assert autre_semestre.pour_le_calcul(etat) is None
    monkeypatch.setenv(autre_semestre.VARIABLE, "odd")  # un calcul de l'AUTRE groupe
    assert autre_semestre.pour_le_calcul(etat) is None
    monkeypatch.setenv(autre_semestre.VARIABLE, "even")
    assert autre_semestre.pour_le_calcul(etat)["evenements"][0]["code"] == "h009"


def test_pendant_le_calcul_enseignants_et_salles_de_l_autre_semestre_sont_pris(tmp_path, monkeypatch):
    from cal_iut.api import occupations_externes as externes
    from cal_iut.celcat import occupations as occ

    etat = _deposer(tmp_path, {
        "evenements": [
            {"type": "enseignant", "code": "bbb", "date": "2027-02-10", "debut": "09:30", "fin": "12:30",
             "departement": "MMI semestre impair"},
            {"type": "salle", "code": "H009", "date": "2027-02-10", "debut": "09:30", "fin": "12:30",
             "departement": "MMI semestre impair"},
        ],
        "promotions": [],
    })
    monkeypatch.setattr(autre_semestre.taches, "STATE_DIR", etat)
    monkeypatch.setattr(occ, "chemin_fichier", lambda: tmp_path / "absent.json")

    monkeypatch.delenv(autre_semestre.VARIABLE, raising=False)
    externes.invalider()
    assert externes.index().par_ressource == {}

    monkeypatch.setenv(autre_semestre.VARIABLE, "even")
    index = externes.index()
    assert set(index.par_ressource[("enseignant", "BBB")]) == {("2027-02-10", 1), ("2027-02-10", 2)}
    assert set(index.par_ressource[("salle", "h009")]) == {("2027-02-10", 1), ("2027-02-10", 2)}
    dispos = externes.disponibilites_avec_externes(None, [])
    assert [(r.date, r.slots) for a in dispos if a.teacher_code == "BBB" for r in a.forbidden_date_slots] == [
        ("2027-02-10", [1, 2])
    ]
    externes.invalider()


def test_pendant_le_calcul_la_promotion_n_a_pas_cours_sur_les_creneaux_de_l_autre_semestre(tmp_path, monkeypatch):
    from cal_iut.ingestion import planning_loader

    _deposer(tmp_path, {
        "evenements": [],
        "promotions": [{"parcours": "BUT3-DEV-FC", "date": "2027-02-10", "slots": [1, 2],
                        "motif": "Cours du semestre impair (WR501D)"}],
    })
    monkeypatch.delenv(autre_semestre.VARIABLE, raising=False)
    assert planning_loader._cours_de_l_autre_semestre(tmp_path) == []
    monkeypatch.setenv(autre_semestre.VARIABLE, "even")
    (evenement,) = planning_loader._cours_de_l_autre_semestre(tmp_path)
    assert (evenement.day, evenement.slots, evenement.parcours_keys) == (date(2027, 2, 10), [1, 2], ["BUT3-DEV-FC"])


def test_l_ouvrier_ne_laisse_pas_la_variable_derriere_lui(monkeypatch, tmp_path):
    import os

    from cal_iut.generation import ouvrier as module_ouvrier

    vus: list[str | None] = []
    monkeypatch.delenv(autre_semestre.VARIABLE, raising=False)
    monkeypatch.setattr(
        module_ouvrier.Ouvrier, "_executer", lambda self: vus.append(os.environ.get(autre_semestre.VARIABLE)) or 0
    )
    faux = module_ouvrier.Ouvrier.__new__(module_ouvrier.Ouvrier)
    faux.groupe = "even"
    assert faux.executer() == 0
    assert vus == ["even"]
    assert autre_semestre.VARIABLE not in os.environ
