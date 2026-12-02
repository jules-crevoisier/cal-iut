"""La semaine visée par une séance suit la capacité du parcours (02/12/2026).

Semestre pair réel : les BUT1 avaient 16 créneaux la première semaine, 2 la
suivante, 21 en mars. Deux causes dans le lissage par module : chaque séance
visait une part égale de l'horizon, semaines de SAE ou d'entreprise comprises,
et tous les modules de même longueur visaient les mêmes semaines.
"""

from __future__ import annotations

from pathlib import Path

from cal_iut.calendar.academic import build_default_calendar_2026_2027
from cal_iut.ingestion.config_loader import load_groups
from cal_iut.models.entities import SessionType
from cal_iut.models.session import SessionToPlace
from cal_iut.solver.decomposed import assign_weeks

ROOT = Path(__file__).resolve().parents[1]
GROUPES = load_groups(ROOT / "data" / "config")
CAL = build_default_calendar_2026_2027()
SEMAINES = 8


def _module(code: str, n: int) -> list[SessionToPlace]:
    return [
        SessionToPlace(
            id=f"{code}-{i}", course_code=code, course_name="Test", semestre="S1",
            parcours="BUT1", annee="BUT1", session_type=SessionType.TD,
            sequence_order=i + 1, group_ids=["but1-td-ab"], teacher_codes=[f"T{code}"],
        )
        for i in range(n)
    ]


def _par_semaine(seances, **extra) -> list[int]:
    resultat = assign_weeks(
        seances, GROUPES, SEMAINES, calendar=CAL, week_offset=1, fi_min_week=0,
        spread_weight=8, time_limit_seconds=20, num_workers=4, **extra,
    )
    assert resultat.status in ("OPTIMAL", "FEASIBLE")
    return [list(resultat.week_by_session.values()).count(w) for w in range(SEMAINES)]


def test_les_seances_visent_les_semaines_ouvertes_au_parcours():
    # Les quatre dernières semaines sont fermées (SAE toute la semaine) : les
    # quatre séances se répartissent sur les quatre premières, une par semaine.
    fermees = {"BUT1": {(w, j) for w in range(4, 8) for j in range(5)}}
    assert _par_semaine(_module("WR901", 4), blocked_by_parcours=fermees) == [1, 1, 1, 1, 0, 0, 0, 0]


def test_une_semaine_a_moitie_fermee_recoit_moins():
    # Semaines 0 à 3 : trois jours de SAE chacune. Les quatre autres portent
    # l'essentiel des huit séances.
    partielles = {"BUT1": {(w, j) for w in range(4) for j in range(3)}}
    charges = _par_semaine(_module("WR901", 8), blocked_by_parcours=partielles)
    assert sum(charges[:4]) < sum(charges[4:])


def test_deux_modules_de_meme_longueur_ne_visent_pas_les_memes_semaines():
    charges = _par_semaine(_module("WR901", 4) + _module("WR902", 4))
    assert max(charges) == 1


def test_un_module_a_finir_avant_un_autre_vise_le_debut_du_semestre():
    from cal_iut.solver.decomposed import _fenetres_des_modules

    premier = _module("WR901", 4)
    second = _module("WR902", 4)
    for s in premier:
        s.metadata["ordonnancement"] = [{"position": "before", "target_course_code": "WR902"}]
    fenetres = _fenetres_des_modules(premier + second)
    assert fenetres[("WR901", "S1", "BUT1")] == (0.0, 0.5)
    assert fenetres[("WR902", "S1", "BUT1")] == (0.5, 1.0)

    resultat = assign_weeks(
        premier + second, GROUPES, SEMAINES, calendar=CAL, week_offset=1, fi_min_week=0,
        spread_weight=8, strict_ordonnancement_weight=0, ordonnancement_weight=0,
        time_limit_seconds=20, num_workers=4,
    )
    semaines = resultat.week_by_session
    assert max(semaines[s.id] for s in premier) < min(semaines[s.id] for s in second)


def test_des_relations_en_boucle_ne_bloquent_pas():
    from cal_iut.solver.decomposed import _fenetres_des_modules

    a, b = _module("WR901", 2), _module("WR902", 2)
    a[0].metadata["ordonnancement"] = [{"position": "before", "target_course_code": "WR902"}]
    b[0].metadata["ordonnancement"] = [{"position": "before", "target_course_code": "WR901"}]
    fenetres = _fenetres_des_modules(a + b)
    assert all(0.0 <= debut < fin <= 1.0 for debut, fin in fenetres.values())
