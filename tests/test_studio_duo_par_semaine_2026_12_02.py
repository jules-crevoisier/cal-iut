"""La répartition par semaine compte ce que le studio peut recevoir (02/12/2026).

Données réelles du semestre pair, WR210 : les TP en blocs de 3 h sont tenus en
duo dans le studio (H.017 + H.022). Un bloc de 3 h ne tient qu'une fois par
demi-journée et les épisodes d'une même paire de salles se suivent. Deux
enseignants présents du lundi au mercredi n'en font donc que six par semaine.
L'étape 2 ne comptait que les créneaux de chaque enseignant, en plaçait sept,
et la semaine du 22 mars était prouvée impossible à chaque relance.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from cal_iut.calendar.academic import build_default_calendar_2026_2027
from cal_iut.ingestion.config_loader import load_groups
from cal_iut.models.entities import SessionType, TeacherAvailability, TeacherDuo
from cal_iut.models.session import SessionToPlace
from cal_iut.solver.decomposed import _CapaciteEnseignants, assign_weeks

ROOT = Path(__file__).resolve().parents[1]
GROUPES = load_groups(ROOT / "data" / "config")
CAL = build_default_calendar_2026_2027()
LUNDI_A_MERCREDI = [(j, k) for j in range(3) for k in range(6)]
DISPOS = [
    TeacherAvailability(teacher_code="AAA", allowed_slots=LUNDI_A_MERCREDI),
    TeacherAvailability(teacher_code="BBB", allowed_slots=LUNDI_A_MERCREDI),
]
DUO = TeacherDuo(teacher_codes=("AAA", "BBB"), course_codes=["WR210"])


def _tp(groupe: str, rang: int, enseignant: str, duree: int = 2) -> SessionToPlace:
    return SessionToPlace(
        id=f"tp-{groupe}-{rang}", course_code="WR210", course_name="Test", semestre="S1",
        parcours="BUT1", annee="BUT1", session_type=SessionType.TP,
        sequence_order=rang, group_ids=[f"but1-tp-{groupe}"], teacher_codes=[enseignant],
        duration_slots=duree,
    )


def _episodes(rangs: int) -> list[SessionToPlace]:
    """Par rang : quatre épisodes, un groupe de AAA avec un groupe de BBB."""
    return [
        _tp(groupe, rang, enseignant)
        for rang in range(1, rangs + 1)
        for groupe, enseignant in zip("abcdefgh", ["AAA", "BBB"] * 4)
    ]


def _repartir(seances, semaines):
    return assign_weeks(
        seances, GROUPES, semaines, calendar=CAL, week_offset=1,
        teacher_availability=DISPOS, duos=[DUO], fi_min_week=0,
        time_limit_seconds=20, num_workers=4,
    )


def test_un_bloc_de_trois_heures_ne_commence_qu_en_debut_de_demi_journee():
    seances = _episodes(1)
    capacite = _CapaciteEnseignants(DISPOS, 2, CAL, 1)
    debuts = capacite.debuts(seances[:2], 0)
    # Lundi, mardi, mercredi : deux débuts possibles par demi-journée.
    assert debuts == {j * 6 + k for j in range(3) for k in (0, 1, 3, 4)}
    assert _CapaciteEnseignants.blocs(debuts, 2) == 6
    # Une séance d'1 h 30 : les 18 créneaux, donc 18 épisodes.
    courtes = [_tp("a", 1, "AAA", 1), _tp("b", 1, "BBB", 1)]
    assert _CapaciteEnseignants.blocs(capacite.debuts(courtes, 0), 1) == 18


def test_les_debuts_sont_ceux_que_les_deux_enseignants_partagent():
    dispos = [
        DISPOS[0],
        TeacherAvailability(teacher_code="BBB", allowed_slots=[(0, k) for k in range(6)]),
    ]
    capacite = _CapaciteEnseignants(dispos, 2, CAL, 1)
    debuts = capacite.debuts(_episodes(1)[:2], 0)
    assert _CapaciteEnseignants.blocs(debuts, 2) == 2


def test_une_semaine_ne_recoit_pas_plus_d_episodes_que_le_studio_n_a_de_blocs():
    # 16 épisodes, 6 blocs par semaine : il faut les trois semaines.
    seances = _episodes(4)
    resultat = _repartir(seances, 3)
    assert resultat.status in ("OPTIMAL", "FEASIBLE")
    par_semaine = Counter(
        resultat.week_by_session[s.id] for s in seances if s.teacher_codes == ["AAA"]
    )
    assert max(par_semaine.values()) <= 6
    assert sum(par_semaine.values()) == 16


def test_deux_semaines_ne_suffisent_pas_pour_seize_episodes():
    # Chaque enseignant a pourtant 18 créneaux par semaine pour 16 de cours.
    resultat = _repartir(_episodes(4), 2)
    assert resultat.status not in ("OPTIMAL", "FEASIBLE")
