"""Première semaine de cours des étudiants en formation initiale.

En septembre la première semaine du semestre est une semaine d'accueil. Le
calcul fermait aussi la première semaine de février, ce qui privait le
semestre pair d'une semaine de cours. La valeur dépend maintenant du groupe de
semestres et se règle.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ortools.sat.python import cp_model

from cal_iut.ingestion import reglages
from cal_iut.calendar.academic import build_default_calendar_2026_2027
from cal_iut.models.entities import Group, SessionType
from cal_iut.models.session import SessionToPlace
from cal_iut.solver.constraints import add_s1_integration_week_lock
from cal_iut.solver.decomposed import assign_weeks
from cal_iut.solver.premiere_semaine import (
    premiere_semaine_fi,
    premiere_semaine_fi_du_groupe,
    valider,
)


def _config(tmp_path: Path) -> Path:
    config = tmp_path / "data" / "config"
    config.mkdir(parents=True)
    return config


def test_sans_reglage_accueil_en_septembre_et_pas_en_fevrier(tmp_path: Path) -> None:
    config = _config(tmp_path)
    for semestre in ("S1", "S3", "S5"):
        assert premiere_semaine_fi(semestre, config) == 1
    for semestre in ("S2", "S4", "S6"):
        assert premiere_semaine_fi(semestre, config) == 0
    assert premiere_semaine_fi(None, config) == 1


def test_le_reglage_remplace_la_valeur_d_origine_par_groupe(tmp_path: Path) -> None:
    config = _config(tmp_path)
    reglages.definir_premiere_semaine_fi(config, "even", 1, "test")
    assert premiere_semaine_fi("S2", config) == 1
    assert premiere_semaine_fi("S1", config) == 1
    reglages.definir_premiere_semaine_fi(config, "odd", 0, "test")
    assert premiere_semaine_fi_du_groupe("odd", config) == 0
    reglages.definir_premiere_semaine_fi(config, "even", None, "test")
    assert premiere_semaine_fi("S2", config) == 0


def test_une_valeur_hors_bornes_est_refusee(tmp_path: Path) -> None:
    config = _config(tmp_path)
    for mauvaise in (-1, 9, True, "1"):
        with pytest.raises(ValueError):
            valider(mauvaise)
    with pytest.raises(ValueError):
        reglages.definir_premiere_semaine_fi(config, "even", 12, "test")


def _seance(identifiant: str, parcours: str) -> SessionToPlace:
    return SessionToPlace(
        id=identifiant, course_code="WR201", course_name="Test", semestre="S2", parcours=parcours,
        annee=parcours[:4], group_ids=[f"td-{parcours}"], session_type=SessionType.TD,
        sequence_order=1, teacher_codes=[f"ENS-{identifiant}"],
    )


@pytest.mark.parametrize("premiere, attendu", [(0, 0), (1, 30), (2, 60)])
def test_le_verrou_suit_la_premiere_semaine_et_epargne_les_alternants(premiere: int, attendu: int) -> None:
    seances = [_seance("fi", "BUT1"), _seance("fc", "BUT2-CREACOM-FC")]
    model = cp_model.CpModel()
    debuts = {s.id: model.new_int_var(0, 89, s.id) for s in seances}
    add_s1_integration_week_lock(model, seances, debuts, premiere)
    model.minimize(debuts["fi"] + debuts["fc"])
    solver = cp_model.CpSolver()
    assert solver.solve(model) == cp_model.OPTIMAL
    assert solver.value(debuts["fi"]) == attendu
    assert solver.value(debuts["fc"]) == 0


@pytest.mark.parametrize("premiere", [0, 1, 2])
def test_la_repartition_par_semaine_suit_la_premiere_semaine(premiere: int) -> None:
    """Douze séances d'un groupe : la répartition les étale, et n'en met
    aucune avant la première semaine de cours."""
    groupes = [Group(id="td-BUT1", label="TD", parcours="BUT1", annee="BUT1", kind="td")]
    seances = [
        SessionToPlace(
            id=f"s{i}", course_code=f"WR2{i:02d}", course_name="Test", semestre="S2", parcours="BUT1",
            annee="BUT1", group_ids=["td-BUT1"], session_type=SessionType.TD, sequence_order=1,
            teacher_codes=[f"ENS{i}"],
        )
        for i in range(12)
    ]
    resultat = assign_weeks(
        seances, groupes, 6, calendar=build_default_calendar_2026_2027(), week_offset=22,
        time_limit_seconds=20, num_workers=4, fi_min_week=premiere, fi_cap_slots=4,
    )
    assert resultat.status in ("OPTIMAL", "FEASIBLE")
    semaines = set(resultat.week_by_session.values())
    assert min(semaines) == premiere
