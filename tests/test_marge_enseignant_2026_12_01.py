"""Marge de l'étape 2 proportionnée à la disponibilité de l'enseignant.

Run du semestre pair du 01/12/2026 : `WEEK_ASSIGNMENT_INFEASIBLE` en 6 s, à
chaque graine. JBA n'est disponible que le vendredi après-midi (3 créneaux) ;
la marge fixe de 2 créneaux ne lui laissait qu'une séance par semaine, et ses
12 TD à finir avant une date ne tenaient plus.
"""

from __future__ import annotations

from pathlib import Path

from cal_iut.calendar.academic import build_default_calendar_2026_2027
from cal_iut.ingestion.config_loader import load_groups
from cal_iut.models.entities import SessionType, TeacherAvailability
from cal_iut.models.session import SessionToPlace
from cal_iut.solver.decomposed import _marge_enseignant, assign_weeks

ROOT = Path(__file__).resolve().parents[1]
GROUPES = load_groups(ROOT / "data" / "config")
CAL = build_default_calendar_2026_2027()
VENDREDI_APRES_MIDI = TeacherAvailability(
    teacher_code="VAC", allowed_slots=[(4, 3), (4, 4), (4, 5)]
)


def _td(n: int) -> list[SessionToPlace]:
    return [
        SessionToPlace(
            id=f"s{i}", course_code="WR406D", course_name="Test", semestre="S1",
            parcours="BUT1", annee="BUT1", session_type=SessionType.TD,
            sequence_order=i + 1, group_ids=["but1-td-ab"], teacher_codes=["VAC"],
        )
        for i in range(n)
    ]


def _repartir(seances, semaines, **extra):
    # Semaines 1 à N de l'année : pas de férié, le vendredi est ouvert.
    return assign_weeks(
        seances, GROUPES, semaines, calendar=CAL, week_offset=1,
        teacher_availability=[VENDREDI_APRES_MIDI],
        time_limit_seconds=20, num_workers=4, **extra,
    )


def test_la_marge_suit_la_disponibilite():
    assert _marge_enseignant(3, 2) == 0   # une demi-journée : aucune marge
    assert _marge_enseignant(6, 2) == 1   # une journée
    assert _marge_enseignant(10, 2) == 2  # deux jours et plus : comme avant
    assert _marge_enseignant(21, 2) == 2
    assert _marge_enseignant(21, 0) == 0  # marge désactivée : reste désactivée


def test_un_vacataire_d_une_demi_journee_peut_remplir_ses_trois_creneaux():
    """12 TD sur 4 semaines utiles (la première, semaine d'intégration, est
    fermée aux FI), 3 créneaux par semaine : exactement faisable. Avec la
    marge fixe (1 séance par semaine), c'était impossible."""
    resultat = _repartir(_td(12), semaines=5)
    assert resultat.status in ("OPTIMAL", "FEASIBLE")
    par_semaine = [list(resultat.week_by_session.values()).count(w) for w in range(5)]
    assert par_semaine == [0, 3, 3, 3, 3]


def test_sa_disponibilite_reste_une_limite_dure():
    """13 TD pour 12 créneaux : toujours impossible, la marge ne crée pas de temps."""
    assert _repartir(_td(13), semaines=5).status == "INFEASIBLE"
