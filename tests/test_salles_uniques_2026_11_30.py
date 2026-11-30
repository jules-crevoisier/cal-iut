"""Salles uniques dans le calcul (30/11/2026, `solver/salles_rares.py`).

Demande de Jules Crevoisier : « il faut absolument que l'outil place des
séances sur des créneaux où les salles spécifiques sont disponibles ». Le
calcul ignorait les salles : deux séances du Studio sur le même créneau, ou
un CM pendant que l'amphi est réservé, n'étaient vus qu'à l'attribution.
"""

from __future__ import annotations

from types import SimpleNamespace

from cal_iut.models.entities import Room, RoomType
from cal_iut.models.session import SessionToPlace, SessionType
from cal_iut.solver import salles_rares as rares
from cal_iut.solver.decomposed import solve_week_detail
from cal_iut.solver.rooms import parse_room_rules

SALLES = [
    Room(id="h017", label="H.017 (Studio)", capacity=20, room_type=RoomType.STUDIO_AV),
    Room(id="h022", label="H.022 (fantôme Studio)", capacity=16, room_type=RoomType.STUDIO_AV),
    Room(id="h018", label="H.018 (Amphi MMI)", capacity=150, room_type=RoomType.AMPHI),
    Room(id="h101", label="H.101", capacity=35, room_type=RoomType.STANDARD),
    Room(id="h104", label="H.104", capacity=35, room_type=RoomType.STANDARD),
    Room(id="h105", label="H.105", capacity=35, room_type=RoomType.STANDARD),
]
REGLES = parse_room_rules([
    {"session_types": ["CM"], "preferred_room_types": ["amphi"], "fallback_room_types": ["standard"]},
    {"session_types": ["TD"], "preferred_room_types": ["standard"]},
    {"course_code_patterns": ["WR210"], "session_types": ["TP"], "preferred_room_types": ["studio_av"],
     "fallback_room_types": ["standard"]},
])


def _seance(identifiant: str, code: str, type_: SessionType, groupe: str, enseignant: str) -> SessionToPlace:
    return SessionToPlace(
        id=identifiant, course_code=code, course_name=code, session_type=type_, order_index=0,
        teacher_codes=[enseignant], group_ids=[groupe], annee="BUT1", semestre="S2", parcours="BUT1",
    )


def test_seules_les_seances_a_salle_unique_sont_retenues():
    seances = [
        _seance("tp1", "WR210", SessionType.TP, "TP-A", "KBR"),
        _seance("td1", "WR210", SessionType.TD, "TD-AB", "KBR"),
        _seance("cm1", "WR204", SessionType.CM, "PROMO", "MRI"),
    ]
    trouve = rares.construire(seances, SALLES, REGLES, {"h017": {3}, "h101": {3}})
    # Le Studio sans sa salle fantôme, l'amphi ; pas les salles ordinaires.
    assert trouve.exigences == {"tp1": "h017", "cm1": "h018"}
    assert trouve.prises == {"h017": frozenset({3})}
    _, libres = trouve.pour_la_semaine(0)
    assert libres["h017"][3] == 0 and libres["h017"][4] == 1
    assert trouve.pour_la_semaine(1)[1]["h017"][3] == 1


def _resoudre(seances, trouve):
    from cal_iut.calendar.academic import build_default_calendar_2026_2027

    return solve_week_detail(
        seances, 2,
        teacher_availability=None, calendar=build_default_calendar_2026_2027(), student_presences=None,
        groups=[], blocked_days_by_parcours_week=None, duos=None, enforce_student_cohort=False,
        time_limit_seconds=20, num_workers=2,
        salles_rares_locales=trouve.pour_la_semaine(0) if trouve else None,
    )


def test_deux_seances_du_studio_ne_tombent_pas_sur_le_meme_creneau():
    # Huit TP du Studio, enseignants et groupes tous différents : rien d'autre
    # que la salle ne les empêche d'être ensemble.
    seances = [_seance(f"tp{i}", "WR210", SessionType.TP, f"TP-{i}", f"E{i}") for i in range(8)]
    trouve = rares.construire(seances, SALLES, REGLES)
    statut, creneaux = _resoudre(seances, trouve)
    assert statut in ("OPTIMAL", "FEASIBLE")
    assert len(set(creneaux.values())) == 8


def test_un_cm_evite_le_creneau_ou_l_amphi_est_reserve():
    seances = [_seance("cm1", "WR204", SessionType.CM, "PROMO", "MRI")]
    # Amphi pris toute la semaine sauf le mercredi à 9 h 30 (jour 2, créneau 1).
    pris = set(range(30)) - {2 * 6 + 1}
    trouve = rares.construire(seances, SALLES, REGLES, {"h018": pris})
    statut, creneaux = _resoudre(seances, trouve)
    assert statut in ("OPTIMAL", "FEASIBLE")
    assert creneaux["cm1"] == 2 * 6 + 1


def test_une_semaine_trop_chargee_reste_calculable():
    # Amphi réservé toute la semaine : le CM est placé quand même (salle de
    # repli à l'attribution), et le dépassement est signalé.
    seances = [_seance("cm1", "WR204", SessionType.CM, "PROMO", "MRI")]
    trouve = rares.construire(seances, SALLES, REGLES, {"h018": set(range(30))})
    statut, creneaux = _resoudre(seances, trouve)
    assert statut in ("OPTIMAL", "FEASIBLE")
    t = creneaux["cm1"]
    place = SimpleNamespace(session_id="cm1", week=0, day=t // 6, slot=t % 6)
    constat = rares.depassements([place], trouve)
    assert len(constat) == 1 and constat[0]["libres"] == 0 and constat[0]["seances"] == ["cm1"]


def test_aucun_depassement_quand_chaque_seance_a_sa_salle():
    seances = [_seance(f"tp{i}", "WR210", SessionType.TP, f"TP-{i}", f"E{i}") for i in range(2)]
    trouve = rares.construire(seances, SALLES, REGLES)
    places = [SimpleNamespace(session_id=f"tp{i}", week=0, day=0, slot=i) for i in range(2)]
    assert rares.depassements(places, trouve) == []
    ensemble = [SimpleNamespace(session_id=f"tp{i}", week=0, day=0, slot=0) for i in range(2)]
    assert len(rares.depassements(ensemble, trouve)) == 1
