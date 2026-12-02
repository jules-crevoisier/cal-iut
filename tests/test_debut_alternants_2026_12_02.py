"""Le semestre des alternants commence quand celui de l'autre groupe est fini
pour eux (02/12/2026).

Demande : « on commence bien le placement des séances des FC après le 12
mars ». Le pair se glissait autour des cours de l'impair encore en service :
un cours à 8 h, l'impair de 9 h 30 à 17 h, un cours à 17 h.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from cal_iut.calendar.academic import build_default_calendar_2026_2027, semester_week_offset
from cal_iut.generation import autre_semestre
from cal_iut.ingestion import reglages
from cal_iut.ingestion.config_loader import load_groups
from cal_iut.models.entities import SessionType
from cal_iut.models.session import SessionToPlace
from cal_iut.solver.debut_alternants import semaines_de_debut, valider
from cal_iut.solver.decomposed import assign_weeks

ROOT = Path(__file__).resolve().parents[1]
GROUPES = load_groups(ROOT / "data" / "config")
CAL = build_default_calendar_2026_2027()
DECALAGE = semester_week_offset(CAL, "S2")
PARCOURS = "BUT3-DEV-FC"


def _seances(n: int) -> list[SessionToPlace]:
    return [
        SessionToPlace(
            id=f"s{i}", course_code=f"WR6{i:02d}", course_name="Test", semestre="S6",
            parcours=PARCOURS, annee="BUT3", session_type=SessionType.CM,
            sequence_order=1, group_ids=["but3-dev-fc-promo"], teacher_codes=[f"T{i:02d}"],
        )
        for i in range(n)
    ]


def _repartir(n: int, **extra):
    resultat = assign_weeks(
        _seances(n), GROUPES, 4, calendar=CAL, week_offset=DECALAGE, fi_min_week=0,
        time_limit_seconds=20, num_workers=4, debut_alternants={PARCOURS: 2}, **extra,
    )
    assert resultat.status in ("OPTIMAL", "FEASIBLE")
    return resultat


def test_aucune_seance_avant_le_debut_quand_tout_tient_apres() -> None:
    resultat = _repartir(12)
    assert resultat.debuts_tenus == {PARCOURS: 2}
    assert min(resultat.week_by_session.values()) >= 2


def test_faute_de_place_le_debut_devient_une_preference() -> None:
    # 50 séances : les deux dernières semaines n'en reçoivent pas autant.
    resultat = _repartir(50)
    assert resultat.debuts_souples == {PARCOURS: 2}
    semaines = list(resultat.week_by_session.values())
    avant = sum(w < 2 for w in semaines)
    assert 0 < avant
    # Seul ce qui ne tient pas après est placé avant.
    assert semaines.count(2) + semaines.count(3) >= 40


def test_en_preference_sur_demande() -> None:
    resultat = _repartir(12, debut_alternants_dur=False)
    assert resultat.debuts_tenus == {}
    assert min(resultat.week_by_session.values()) >= 2


def _occupations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, promotions: list[dict]) -> tuple[Path, Path]:
    etat = tmp_path / "data" / "state"
    config = tmp_path / "data" / "config"
    etat.mkdir(parents=True)
    config.mkdir(parents=True)
    (etat / autre_semestre.NOM_FICHIER).write_text(json.dumps({"even": {"promotions": promotions}}), encoding="utf-8")
    monkeypatch.setenv(autre_semestre.VARIABLE, "even")
    return config, etat


def test_le_debut_se_deduit_du_dernier_cours_de_l_autre_semestre(tmp_path, monkeypatch) -> None:
    config, etat = _occupations(tmp_path, monkeypatch, [
        {"parcours": PARCOURS, "date": "2027-02-15", "slots": [0, 1]},
        {"parcours": PARCOURS, "date": "2027-03-12", "slots": [3]},
        {"parcours": "BUT2-CREACOM-FC", "date": "2027-03-05", "slots": [3]},
        {"parcours": "BUT1", "date": "2027-03-19", "slots": [3]},
    ])
    lundis = list(CAL.teaching_mondays)
    debuts = semaines_de_debut("S2", lundis, DECALAGE, config, etat)
    # Dernier cours le vendredi 12 mars : le pair commence le lundi 15.
    assert lundis[DECALAGE + debuts[PARCOURS]] == date(2027, 3, 15)
    assert lundis[DECALAGE + debuts["BUT2-CREACOM-FC"]] == date(2027, 3, 8)
    assert "BUT1" not in debuts


def test_le_debut_se_regle_par_parcours(tmp_path, monkeypatch) -> None:
    config, etat = _occupations(tmp_path, monkeypatch, [
        {"parcours": PARCOURS, "date": "2027-03-12", "slots": [3]},
        {"parcours": "BUT2-CREACOM-FC", "date": "2027-03-05", "slots": [3]},
    ])
    lundis = list(CAL.teaching_mondays)
    reglages.definir_debuts_alternants(
        config, "even", {PARCOURS: "2027-03-23", "BUT2-CREACOM-FC": None}, "test"
    )
    debuts = semaines_de_debut("S2", lundis, DECALAGE, config, etat)
    # Une date en cours de semaine : le premier lundi qui la suit.
    assert lundis[DECALAGE + debuts[PARCOURS]] == date(2027, 3, 29)
    assert "BUT2-CREACOM-FC" not in debuts  # None : rien d'imposé
    assert semaines_de_debut("S1", lundis, 0, config, etat).get("BUT2-CREACOM-FC") is not None
    reglages.definir_debuts_alternants(config, "even", None, "test")
    assert lundis[DECALAGE + semaines_de_debut("S2", lundis, DECALAGE, config, etat)[PARCOURS]] == date(2027, 3, 15)


def test_sans_calcul_en_cours_rien_n_est_impose(tmp_path, monkeypatch) -> None:
    config, etat = _occupations(tmp_path, monkeypatch, [{"parcours": PARCOURS, "date": "2027-03-12", "slots": [3]}])
    monkeypatch.delenv(autre_semestre.VARIABLE)
    assert semaines_de_debut("S2", list(CAL.teaching_mondays), DECALAGE, config, etat) == {}


@pytest.mark.parametrize("valeurs", [{"BUT1": "2027-03-15"}, {PARCOURS: "15/03/2027"}, [PARCOURS]])
def test_une_saisie_incorrecte_est_refusee(valeurs) -> None:
    with pytest.raises(ValueError):
        valider(valeurs)
