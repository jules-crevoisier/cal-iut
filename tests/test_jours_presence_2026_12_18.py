"""Regrouper les séances d'un enseignant « journée compacte » sur peu de jours.

Retour de relecture du 18/12/2026 (Marine Riguet) : cinq séances par semaine
sur trois jours alors qu'elles tiendraient sur un seul.
"""

from __future__ import annotations

from ortools.sat.python import cp_model

from cal_iut.models.entities import SessionType
from cal_iut.models.session import SessionToPlace
from cal_iut.solver.journee_enseignant import ORIGINE_JOURS_PRESENCE, poids_jours_presence_du_semestre
from cal_iut.solver.objectives import add_jours_presence_penalties

CRENEAUX = 30  # une semaine de cinq jours à six créneaux


def _seance(sid: str, enseignant: str) -> SessionToPlace:
    return SessionToPlace(
        id=sid, course_code="WR204", course_name="Test", semestre="S2", parcours="BUT1",
        annee="BUT1", group_ids=[f"g-{sid}"], session_type=SessionType.TD, sequence_order=1,
        teacher_codes=[enseignant],
    )


def _resoudre(seances, permis: dict[str, list[int]], concernes: set[str]):
    model = cp_model.CpModel()
    debuts = {
        s.id: model.new_int_var_from_domain(cp_model.Domain.from_values(permis[s.id]), s.id)
        for s in seances
    }
    termes = add_jours_presence_penalties(model, seances, debuts, 1, 100, concernes)
    model.minimize(sum(termes))
    solver = cp_model.CpSolver()
    assert solver.solve(model) == cp_model.OPTIMAL
    return int(solver.objective_value), {sid: solver.value(v) for sid, v in debuts.items()}


def test_les_seances_se_regroupent_sur_un_seul_jour_quand_c_est_possible() -> None:
    seances = [_seance(f"s{i}", "MRI") for i in range(5)]
    libres = list(range(CRENEAUX))
    cout, debuts = _resoudre(seances, {s.id: libres for s in seances}, {"MRI"})
    assert cout == 100
    assert len({d // 6 for d in debuts.values()}) == 1


def test_chaque_jour_de_presence_coute() -> None:
    seances = [_seance("a", "MRI"), _seance("b", "MRI"), _seance("c", "MRI")]
    cout, _ = _resoudre(seances, {"a": [0], "b": [7], "c": [14]}, {"MRI"})
    assert cout == 300


def test_un_autre_enseignant_est_laisse_de_cote() -> None:
    seances = [_seance("a", "XYZ"), _seance("b", "XYZ")]
    cout, _ = _resoudre(seances, {"a": [0], "b": [7]}, {"MRI"})
    assert cout == 0


def test_poids_d_origine() -> None:
    assert poids_jours_presence_du_semestre("S2") == ORIGINE_JOURS_PRESENCE
