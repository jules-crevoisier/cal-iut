"""Une règle de salle peut nommer ses salles voulues, dans l'ordre (02/12/2026).

Semaine du 8 février du semestre pair : 24 TP des BUT1 (16 d'anglais, 8 de
WR207) exigeaient H.103, seule de son type. Un TP de WR207 restait à 17 h
après deux créneaux vides plutôt qu'à 8 h, où H.103 était prise. Accord de
Jules Crevoisier : H.005 en plus de H.103 pour les TP de WR207.
"""

from __future__ import annotations

from types import SimpleNamespace

from ortools.sat.python import cp_model

from cal_iut.models.entities import Group, Room, RoomType
from cal_iut.models.session import SessionToPlace, SessionType
from cal_iut.solver import salles_rares as rares
from cal_iut.solver.cpsat import PlacedSession
from cal_iut.solver.rooms import assign_rooms, parse_room_rules

SALLES = [
    Room(id="h005", label="H.005", capacity=15, room_type=RoomType.TP_STANDARD),
    Room(id="h006", label="H.006", capacity=15, room_type=RoomType.TP_STANDARD),
    Room(id="h103", label="H.103 (Anglais)", capacity=36, room_type=RoomType.TP_ANGLAIS),
    Room(id="h101", label="H.101", capacity=35, room_type=RoomType.STANDARD),
]
REGLES = parse_room_rules([
    {"session_types": ["TP"], "preferred_room_types": ["tp_standard"], "fallback_room_types": ["standard"]},
    {"course_code_patterns": ["WR201"], "session_types": ["TP"], "preferred_room_types": ["tp_anglais"],
     "fallback_room_types": ["standard"]},
    {"course_code_patterns": ["WR207"], "session_types": ["TP"], "preferred_room_types": ["tp_anglais"],
     "fallback_room_types": ["tp_standard"], "preferred_room_ids": ["h103", "h005"]},
])
GROUPES = [Group(id=f"tp-{x}", label=x, parcours="BUT1", annee="BUT1", kind="tp", headcount=12) for x in "abc"]


def _seance(identifiant: str, code: str, groupe: str) -> SessionToPlace:
    return SessionToPlace(
        id=identifiant, course_code=code, course_name=code, session_type=SessionType.TP, order_index=0,
        teacher_codes=[f"E{identifiant}"], group_ids=[groupe], annee="BUT1", semestre="S2", parcours="BUT1",
    )


# L'identifiant du TP de WR207 passe AVANT celui de l'anglais dans l'ordre de
# traitement : c'est le cas où il lui prenait H.103.
ANGLAIS = _seance("z-anglais", "WR201", "tp-a")
ECRITURE = [_seance("a-ecriture-1", "WR207", "tp-b"), _seance("a-ecriture-2", "WR207", "tp-c")]


def test_le_calcul_compte_les_salles_nommees() -> None:
    trouve = rares.construire([ANGLAIS, *ECRITURE], SALLES, REGLES)
    assert trouve.exigences == {
        "z-anglais": "h103", "a-ecriture-1": "h005+h103", "a-ecriture-2": "h005+h103",
    }
    assert trouve.salles["h005+h103"] == ("h005", "h103")


def _cout(seances: list[SessionToPlace]) -> int:
    """Coût des salles quand toutes ces séances sont sur le même créneau."""
    trouve = rares.construire(seances, SALLES, REGLES)
    model = cp_model.CpModel()
    debuts = {s.id: model.new_int_var(7, 7, s.id) for s in seances}
    exigences, libres = trouve.pour_la_semaine(0)
    termes = rares.add_rare_room_penalties(model, seances, debuts, exigences, libres)
    model.minimize(sum(termes))
    solver = cp_model.CpSolver()
    assert solver.solve(model) == cp_model.OPTIMAL
    return int(solver.objective_value)


def test_deux_seances_par_creneau_pas_trois() -> None:
    assert _cout([ANGLAIS, ECRITURE[0]]) == 0
    assert _cout(ECRITURE) == 0
    # L'anglais prend H.103 : il ne reste que H.005 pour les deux autres.
    assert _cout([ANGLAIS, *ECRITURE]) == rares.POIDS
    assert _cout([ANGLAIS, _seance("z-anglais-2", "WR201", "tp-b")]) >= rares.POIDS


def _salles(seances: list[SessionToPlace], creneaux: dict[str, int]) -> dict[str, str | None]:
    places = [
        PlacedSession(session_id=s.id, week=0, day=0, slot=creneaux[s.id], course_code=s.course_code,
                      group_ids=s.group_ids, teacher_codes=s.teacher_codes)
        for s in seances
    ]
    attribuees = assign_rooms(places, {s.id: s for s in seances}, SALLES, GROUPES, REGLES)
    return {p.session_id: p.room_id for p in attribuees}


def test_seule_la_seance_prend_sa_premiere_salle() -> None:
    assert _salles([ECRITURE[0]], {"a-ecriture-1": 0}) == {"a-ecriture-1": "h103"}


def test_elle_laisse_h103_a_la_seance_qui_n_a_que_cette_salle() -> None:
    salles = _salles([ANGLAIS, ECRITURE[0]], {"z-anglais": 0, "a-ecriture-1": 0})
    assert salles == {"z-anglais": "h103", "a-ecriture-1": "h005"}
    # Sur un autre créneau, elle retrouve H.103.
    salles = _salles([ANGLAIS, ECRITURE[0]], {"z-anglais": 0, "a-ecriture-1": 1})
    assert salles == {"z-anglais": "h103", "a-ecriture-1": "h103"}


def test_sa_seconde_salle_ne_lui_est_pas_prise_par_une_seance_ordinaire() -> None:
    # Un TP ordinaire (H.005 ou H.006 lui conviennent) au même créneau.
    ordinaire = _seance("0-ordinaire", "WR299", "tp-c")
    salles = _salles(
        [ordinaire, ANGLAIS, ECRITURE[0]], {"0-ordinaire": 0, "z-anglais": 0, "a-ecriture-1": 0}
    )
    assert salles == {"0-ordinaire": "h006", "z-anglais": "h103", "a-ecriture-1": "h005"}


def test_le_controle_apres_calcul_compte_de_la_meme_facon() -> None:
    seances = [ANGLAIS, *ECRITURE]
    trouve = rares.construire(seances, SALLES, REGLES)
    ensemble = [SimpleNamespace(session_id=s.id, week=0, day=0, slot=0) for s in seances]
    constat = rares.depassements(ensemble, trouve)
    assert [c["salles"] for c in constat] == [["h005", "h103"]]
    assert rares.depassements(ensemble[:2], trouve) == []
