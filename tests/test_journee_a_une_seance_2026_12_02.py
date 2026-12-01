"""Un enseignant ne vient pas une journée pour un seul créneau d'1 h 30.

Retour de relecture du semestre pair 2027 : un enseignant « vient plusieurs
jours pour juste 1 h 30 ». C'est une préférence, pas une règle dure.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ortools.sat.python import cp_model

from cal_iut.ingestion import reglages
from cal_iut.solver.journee_enseignant import ORIGINE, poids_du_semestre

from cal_iut.models.entities import SessionType
from cal_iut.models.session import SessionToPlace
from cal_iut.solver.objectives import add_journee_a_une_seance_penalties

CRENEAUX = 30  # une semaine


def _seance(sid: str, enseignant: str, duree: int = 1) -> SessionToPlace:
    return SessionToPlace(
        id=sid, course_code="WR201", course_name="Test", semestre="S2", parcours="BUT1",
        annee="BUT1", group_ids=[f"g-{sid}"], session_type=SessionType.TD, sequence_order=1,
        teacher_codes=[enseignant], duration_slots=duree,
    )


def _resoudre(seances, imposes: dict[str, list[int]], enseignants=None):
    """`imposes` : créneaux permis par séance. Renvoie (coût, débuts)."""
    model = cp_model.CpModel()
    debuts = {}
    for s in seances:
        permis = imposes.get(s.id, list(range(CRENEAUX)))
        debuts[s.id] = model.new_int_var_from_domain(cp_model.Domain.from_values(permis), s.id)
    model.add_all_different(list(debuts.values()))
    termes = add_journee_a_une_seance_penalties(model, seances, debuts, 1, 60, enseignants)
    model.minimize(sum(termes))
    solver = cp_model.CpSolver()
    assert solver.solve(model) == cp_model.OPTIMAL
    return int(solver.objective_value), {sid: solver.value(v) for sid, v in debuts.items()}


def test_deux_seances_d_un_enseignant_sont_mises_le_meme_jour() -> None:
    seances = [_seance("a", "JLE"), _seance("b", "JLE")]
    cout, debuts = _resoudre(seances, {"a": [0]})
    assert cout == 0
    assert debuts["b"] // 6 == 0


def test_la_journee_a_une_seance_reste_possible_mais_coute() -> None:
    seances = [_seance("a", "JLE"), _seance("b", "JLE")]
    cout, _ = _resoudre(seances, {"a": [0], "b": [6, 7]})
    assert cout == 120  # deux journées à un seul créneau


def test_une_seance_de_trois_heures_seule_dans_la_journee_ne_coute_rien() -> None:
    seances = [_seance("a", "JLE", duree=2), _seance("b", "JLE", duree=2)]
    cout, _ = _resoudre(seances, {"a": [0], "b": [6]})
    assert cout == 0


def test_un_enseignant_qui_n_a_qu_une_seance_est_laisse_de_cote() -> None:
    assert _resoudre([_seance("a", "JLE"), _seance("b", "KBR")], {})[0] == 0


def test_la_preference_peut_ne_viser_que_certains_enseignants() -> None:
    seances = [_seance("a", "JLE"), _seance("b", "JLE"), _seance("c", "KBR"), _seance("d", "KBR")]
    imposes = {"a": [0], "b": [6], "c": [12], "d": [18]}
    assert _resoudre(seances, imposes)[0] == 240
    assert _resoudre(seances, imposes, {"KBR"})[0] == 120
    assert _resoudre(seances, imposes, set())[0] == 0


def test_le_poids_se_regle_par_groupe_de_semestres(tmp_path: Path) -> None:
    config = tmp_path / "data" / "config"
    config.mkdir(parents=True)
    assert poids_du_semestre("S2", config) == ORIGINE == 60
    reglages.definir_poids_journee_a_une_seance(config, "even", 0, "test")
    assert poids_du_semestre("S2", config) == 0
    assert poids_du_semestre("S1", config) == ORIGINE
    reglages.definir_poids_journee_a_une_seance(config, "even", None, "test")
    assert poids_du_semestre("S4", config) == ORIGINE
    with pytest.raises(ValueError):
        reglages.definir_poids_journee_a_une_seance(config, "even", 301, "test")
