"""Pas de journée d'enseignant étirée (8 h, 9 h 30 puis 17 h).

Retour de relecture du semestre pair 2027 (04/12/2026). Seuls les grands
trous comptent : un créneau vide est gratuit, chaque créneau vide de plus
coûte. C'est une préférence, plus faible qu'un trou d'étudiants.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ortools.sat.python import cp_model

from cal_iut.ingestion import reglages
from cal_iut.models.entities import SessionType
from cal_iut.models.session import SessionToPlace
from cal_iut.solver.journee_enseignant import ORIGINE, ORIGINE_ETIREE, poids_etiree_du_semestre
from cal_iut.solver.objectives import add_journee_etiree_penalties

CRENEAUX = 30  # une semaine


def _seance(sid: str, enseignant: str, duree: int = 1) -> SessionToPlace:
    return SessionToPlace(
        id=sid, course_code="WR201", course_name="Test", semestre="S2", parcours="BUT1",
        annee="BUT1", group_ids=[f"g-{sid}"], session_type=SessionType.TD, sequence_order=1,
        teacher_codes=[enseignant], duration_slots=duree,
    )


def _resoudre(seances, imposes: dict[str, list[int]], **options):
    """`imposes` : créneaux permis par séance. Renvoie (coût, débuts)."""
    model = cp_model.CpModel()
    debuts = {}
    for s in seances:
        permis = imposes.get(s.id, list(range(CRENEAUX)))
        debuts[s.id] = model.new_int_var_from_domain(cp_model.Domain.from_values(permis), s.id)
    termes = add_journee_etiree_penalties(model, seances, debuts, 1, 40, **options)
    model.minimize(sum(termes))
    solver = cp_model.CpSolver()
    assert solver.solve(model) == cp_model.OPTIMAL
    return int(solver.objective_value), {sid: solver.value(v) for sid, v in debuts.items()}


@pytest.mark.parametrize(
    ("creneaux", "cout"),
    [
        ([0, 1, 2], 0),  # 8 h, 9 h 30, 11 h : aucun vide
        ([0, 1, 3], 0),  # un seul créneau vide : gratuit
        ([2, 3], 0),  # 11 h puis 14 h : la pause de midi ne compte pas
        ([0, 3], 40),  # deux créneaux vides
        ([0, 1, 5], 80),  # 8 h, 9 h 30 puis 17 h : trois créneaux vides
        ([0, 5], 120),  # 8 h puis 17 h : quatre créneaux vides
    ],
)
def test_seuls_les_creneaux_vides_au_dela_du_premier_coutent(creneaux, cout) -> None:
    seances = [_seance(f"s{i}", "RDE") for i in range(len(creneaux))]
    obtenu, _ = _resoudre(seances, {s.id: [c] for s, c in zip(seances, creneaux)})
    assert obtenu == cout


def test_la_seance_de_17_h_se_rapproche_quand_elle_le_peut() -> None:
    seances = [_seance("a", "RDE"), _seance("b", "RDE"), _seance("c", "RDE")]
    cout, debuts = _resoudre(seances, {"a": [0], "b": [1], "c": [3, 5]})
    assert cout == 0 and debuts["c"] == 3


def test_une_seance_de_trois_heures_compte_pour_ses_deux_creneaux() -> None:
    seances = [_seance("a", "RDE", duree=2), _seance("b", "RDE")]
    cout, _ = _resoudre(seances, {"a": [0], "b": [4]})  # 8 h-11 h puis 15 h 30 : deux vides
    assert cout == 40


def test_des_journees_differentes_ne_font_pas_un_trou() -> None:
    seances = [_seance("a", "RDE"), _seance("b", "RDE")]
    cout, _ = _resoudre(seances, {"a": [0], "b": [11]})
    assert cout == 0


def test_un_enseignant_a_la_journee_compacte_est_laisse_a_sa_regle() -> None:
    seances = [_seance("a", "OLA"), _seance("b", "OLA")]
    cout, _ = _resoudre(seances, {"a": [0], "b": [5]}, exclus={"OLA"})
    assert cout == 0


def test_le_poids_se_regle_par_groupe_de_semestres(tmp_path: Path) -> None:
    config = tmp_path / "data" / "config"
    config.mkdir(parents=True)
    assert poids_etiree_du_semestre("S2", config) == ORIGINE_ETIREE
    reglages.definir_poids_journee_etiree(config, "even", 0, "test")
    assert poids_etiree_du_semestre("S2", config) == 0
    assert poids_etiree_du_semestre("S1", config) == ORIGINE_ETIREE
    reglages.definir_poids_journee_etiree(config, "even", None, "test")
    assert poids_etiree_du_semestre("S2", config) == ORIGINE_ETIREE
    with pytest.raises(ValueError):
        reglages.definir_poids_journee_etiree(config, "even", 301, "test")


def test_deux_creneaux_vides_coutent_moins_qu_une_venue_pour_une_seance() -> None:
    # Sinon l'outil casserait une journée étirée en deux venues.
    assert ORIGINE_ETIREE < ORIGINE < 100
