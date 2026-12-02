"""Demande du 01/12/2026 (Jules Crevoisier) : dans un module, les TP peuvent
prendre de l'avance sur les TD, un TD attend toujours ce qui le précède, et
tous les groupes de TP en sont au même point quand un TD a lieu. Le TD avant
le TP reste une préférence forte (CM → TD → TP).

« Il ne faut pas qu'on ait un TD et que le TP-A ait fait un cours et le TP-B,
qui est dans le même TD, en ait fait deux. »
"""

from __future__ import annotations

from ortools.sat.python import cp_model

from cal_iut.calendar.academic import build_default_calendar_2026_2027
from cal_iut.models.entities import Group, SessionType
from cal_iut.models.session import SessionToPlace
from cal_iut.solver.constraints import (
    add_tp_au_meme_niveau_constraints,
    groupes_freres,
    paires_d_ordre_d_une_vue,
    paires_td_avant_tp,
    paires_td_avant_tp_par_cohorte,
    seances_jumelles,
)
from cal_iut.solver.decomposed import assign_weeks

GROUPES = [
    Group(id="promo", label="Promo", parcours="BUT1", annee="BUT1", kind="promo"),
    Group(id="td-ab", label="TD AB", parcours="BUT1", annee="BUT1", kind="td", tp_groups=["tp-a", "tp-b"]),
    Group(id="td-cd", label="TD CD", parcours="BUT1", annee="BUT1", kind="td", tp_groups=["tp-c", "tp-d"]),
    Group(id="tp-a", label="TP A", parcours="BUT1", annee="BUT1", kind="tp"),
    Group(id="tp-b", label="TP B", parcours="BUT1", annee="BUT1", kind="tp"),
    Group(id="tp-c", label="TP C", parcours="BUT1", annee="BUT1", kind="tp"),
    Group(id="tp-d", label="TP D", parcours="BUT1", annee="BUT1", kind="tp"),
]


def _seance(sid: str, genre: SessionType, groupe: str, rang: int) -> SessionToPlace:
    return SessionToPlace(
        id=sid, course_code="WR201", course_name="Test", semestre="S2", parcours="BUT1",
        annee="BUT1", group_ids=[groupe], session_type=genre, sequence_order=rang,
        teacher_codes=[f"ENS-{groupe}"],
    )


def _module() -> list[SessionToPlace]:
    """TP1, TD1, TP2 pour le TD AB et ses deux groupes de TP."""
    return [
        _seance("tp1-a", SessionType.TP, "tp-a", 1), _seance("tp1-b", SessionType.TP, "tp-b", 1),
        _seance("td1", SessionType.TD, "td-ab", 2),
        _seance("tp2-a", SessionType.TP, "tp-a", 3), _seance("tp2-b", SessionType.TP, "tp-b", 3),
    ]


def test_tous_les_groupes_de_tp_d_un_parcours_sont_freres_les_td_aussi():
    assert groupes_freres(GROUPES) == [
        ("BUT1", ("td-ab", "td-cd")),
        ("BUT1", ("tp-a", "tp-b", "tp-c", "tp-d")),
    ]


def test_la_nieme_seance_d_un_groupe_est_la_jumelle_de_celle_de_son_frere():
    jumelles = {(parcours, a.id, b.id) for parcours, a, b in seances_jumelles(_module(), GROUPES)}
    assert jumelles == {("BUT1", "tp1-a", "tp1-b"), ("BUT1", "tp2-a", "tp2-b")}


def test_le_td_avant_le_tp_est_une_preference_pas_un_interdit():
    """CM → TD → TP reste l'ordre recherché : la paire (TD, TP) est rendue
    comme préférence, et n'est plus dans l'ordre imposé."""
    seances = [s for s in _module() if s.id in ("td1", "tp2-a")]
    assert [(a.id, b.id) for a, b in paires_td_avant_tp(seances)] == [("td1", "tp2-a")]
    assert paires_d_ordre_d_une_vue(seances) == []
    assert paires_td_avant_tp_par_cohorte(_module(), GROUPES) == [("td1", "tp2-a"), ("td1", "tp2-b")]


def test_sans_contrainte_la_repartition_suit_la_progression_td_puis_tp():
    resultat = assign_weeks(
        _module(), GROUPES, 6, calendar=build_default_calendar_2026_2027(), week_offset=1,
        time_limit_seconds=20, num_workers=4,
    )
    semaine = resultat.week_by_session
    assert semaine["td1"] <= semaine["tp2-a"] and semaine["td1"] <= semaine["tp2-b"]


def test_dans_une_semaine_les_tp_jumeaux_sont_du_meme_cote_du_td():
    """Le TP2 du groupe A est forcé avant le TD : celui du groupe B suit."""
    seances = _module()
    model = cp_model.CpModel()
    debut = {s.id: model.new_int_var(0, 29, s.id) for s in seances}
    assert add_tp_au_meme_niveau_constraints(model, seances, debut, GROUPES) == 2
    model.add(debut["td1"] == 10)
    model.add(debut["tp2-a"] == 4)
    model.maximize(debut["tp2-b"])  # le solveur le mettrait après le TD s'il le pouvait
    solver = cp_model.CpSolver()
    assert solver.solve(model) == cp_model.OPTIMAL
    assert solver.value(debut["tp2-b"]) == 9


def test_la_repartition_garde_les_tp_jumeaux_du_meme_cote_du_td():
    """Un TP2 fixé avant le TD par sa fenêtre : son jumeau ne passe pas après."""
    seances = _module()
    resultat = assign_weeks(
        seances, GROUPES, 6, calendar=build_default_calendar_2026_2027(), week_offset=1,
        time_limit_seconds=20, num_workers=4,
    )
    assert resultat.status in ("OPTIMAL", "FEASIBLE")
    semaine = resultat.week_by_session

    def cote(sid: str) -> int:
        return (semaine[sid] > semaine["td1"]) - (semaine[sid] < semaine["td1"])

    assert cote("tp1-a") == cote("tp1-b")
    assert cote("tp2-a") == cote("tp2-b")
    assert semaine["tp1-a"] <= semaine["td1"]  # le TD attend le TP qui le précède
    assert semaine["tp1-b"] <= semaine["td1"]


def test_le_reequilibrage_ne_separe_pas_des_tp_jumeaux_par_un_td():
    """Run réel du 02/12/2026 : des semaines sans solution ont été rééquilibrées
    et 24 TD sur 296 se sont retrouvés entre deux TP jumeaux. Un TP ne change
    de côté d'un TD que si son jumeau y est déjà."""
    from cal_iut.solver.constraints import triplets_tp_au_meme_niveau
    from cal_iut.solver.decomposed import _rebalance_failed_weeks

    td = _seance("td1", SessionType.TD, "td-ab", 2)
    tp_a = _seance("tp1-a", SessionType.TP, "tp-a", 1)
    tp_b = _seance("tp1-b", SessionType.TP, "tp-b", 1)
    seances = [td, tp_a, tp_b]

    triplets = triplets_tp_au_meme_niveau(seances, GROUPES)
    assert ("tp1-a", "tp1-b", "td1") in triplets
    niveau: dict[str, list[tuple[str, str, str]]] = {}
    for triplet in triplets:
        for sid in triplet:
            niveau.setdefault(sid, []).append(triplet)

    # Semaine 0 : les deux TP. Semaine 1 : le TD. La semaine 0 est en échec.
    # Sortir un seul TP le mettrait dans la semaine du TD ou après, sans son
    # jumeau : mieux vaut ne rien déplacer.
    par_semaine = {0: [tp_a, tp_b], 1: [td], 2: [], 3: []}
    semaine = {"tp1-a": 0, "tp1-b": 0, "td1": 1}
    groupes = {g.id: g for g in GROUPES}
    _rebalance_failed_weeks(
        [0], par_semaine, semaine, {s.id: s for s in seances}, weeks=4, duos=None,
        cohorts={"tp-a": {"tp-a", "td-ab", "promo"}, "tp-b": {"tp-b", "td-ab", "promo"}},
        group_by_id=groupes, teacher_weekly_cap_slots=30, fi_cap_slots=30, fc_cap_slots=30,
        fi_min_week=0, niveau_tp=niveau, max_moves_per_week=1,
    )

    def cote(sid: str) -> int:
        return (semaine[sid] > semaine["td1"]) - (semaine[sid] < semaine["td1"])

    assert cote("tp1-a") == cote("tp1-b")
