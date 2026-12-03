"""La journée d'un étudiant : cours regroupés, sans trous (02/12/2026).

Demande : condenser les cours des étudiants, pas de 8 h plus 18 h 30, éviter
le lundi 8 h et le vendredi après-midi, des journées de 5 créneaux au plus
pour les alternants et les troisièmes années. Tout se compte par cohorte.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from ortools.sat.python import cp_model

from cal_iut.ingestion import reglages
from cal_iut.ingestion.config_loader import load_groups
from cal_iut.models.entities import SessionType
from cal_iut.models.session import SessionToPlace
from cal_iut.solver.journee_etudiant import (
    ORIGINE,
    Preferences,
    add_journee_etudiant_penalties,
    mesurer,
    preferences_du_semestre,
    valider,
)

ROOT = Path(__file__).resolve().parents[1]
GROUPES = load_groups(ROOT / "data" / "config")
RIEN = Preferences(
    trou=0, jour_de_presence=0, seance_seule=0, lundi_8h=0, vendredi_apres_midi=0, depassement=0,
    journee_8h_18h30=0, huit_heures=0,
)


def _seance(sid: str, groupe: str = "but1-tp-a", duree: int = 1, parcours: str = "BUT1") -> SessionToPlace:
    return SessionToPlace(
        id=sid, course_code="WR201", course_name="Test", semestre="S2", parcours=parcours,
        annee=parcours[:4], group_ids=[groupe], session_type=SessionType.TP, sequence_order=1,
        teacher_codes=[f"T{sid}"], duration_slots=duree,
    )


def _resoudre(seances, permis: dict[str, list[int]], preferences: Preferences, deja_pris=None):
    """`permis` : débuts permis par séance (30 positions). Renvoie (coût, débuts)."""
    model = cp_model.CpModel()
    debuts, intervalles = {}, []
    for s in seances:
        domaine = cp_model.Domain.from_values(permis.get(s.id, list(range(30))))
        debuts[s.id] = model.new_int_var_from_domain(domaine, s.id)
        intervalles.append(model.new_fixed_size_interval_var(debuts[s.id], s.duration_slots, f"i{s.id}"))
    model.add_no_overlap(intervalles)
    termes = add_journee_etudiant_penalties(model, seances, debuts, GROUPES, 1, preferences, deja_pris)
    model.minimize(sum(termes))
    solver = cp_model.CpSolver()
    assert solver.solve(model) == cp_model.OPTIMAL
    return int(solver.objective_value), {sid: solver.value(v) for sid, v in debuts.items()}


def test_un_trou_entre_un_td_et_un_tp_compte_pour_l_etudiant() -> None:
    # Le TD est à 8 h, le TP ne peut être qu'à 9 h 30 ou 15 h 30 : aucun des
    # deux groupes n'a de trou, l'étudiant du TP en aurait trois.
    seances = [_seance("td", "but1-td-ab"), _seance("tp", "but1-tp-a")]
    preferences = replace(RIEN, trou=100)
    cout, debuts = _resoudre(seances, {"td": [0], "tp": [1, 4]}, preferences)
    assert (cout, debuts["tp"]) == (0, 1)
    cout, _ = _resoudre(seances, {"td": [0], "tp": [4]}, preferences)
    # Trois créneaux libres entre les deux pour le groupe de TP A ; le
    # groupe B n'a que le TD.
    assert cout == 3 * 100


def test_la_pause_de_midi_n_est_pas_un_trou() -> None:
    seances = [_seance("a"), _seance("b")]
    cout, _ = _resoudre(seances, {"a": [2], "b": [3]}, replace(RIEN, trou=100))
    assert cout == 0


def test_les_cours_se_regroupent_sur_moins_de_jours() -> None:
    seances = [_seance(x) for x in "abcd"]
    cout, debuts = _resoudre(seances, {}, replace(RIEN, jour_de_presence=40))
    assert cout == 40
    assert len({d // 6 for d in debuts.values()}) == 1


def test_une_journee_pour_un_seul_creneau_coute_mais_pas_un_bloc_de_trois_heures() -> None:
    preferences = replace(RIEN, seance_seule=80)
    cout, _ = _resoudre([_seance("a")], {}, preferences)
    assert cout == 80
    cout, _ = _resoudre([_seance("a", duree=2)], {}, preferences)
    assert cout == 0


def test_lundi_8h_et_vendredi_apres_midi_sont_evites() -> None:
    preferences = replace(RIEN, lundi_8h=20, vendredi_apres_midi=15)
    cout, debuts = _resoudre([_seance("a")], {"a": [0, 27, 13]}, preferences)
    assert (cout, debuts["a"]) == (0, 13)
    cout, _ = _resoudre([_seance("a")], {"a": [0]}, preferences)
    assert cout == 20
    cout, _ = _resoudre([_seance("a", duree=2)], {"a": [27]}, preferences)
    assert cout == 30


def test_le_8h_est_evite_pour_les_parcours_designes() -> None:
    preferences = replace(RIEN, huit_heures=80, parcours_sans_8h=("BUT3-DEV-FC",))
    fc = [_seance("a", "but3-dev-fc-tp-e", parcours="BUT3-DEV-FC")]
    # Mardi 8 h ou mardi 9 h 30 : 9 h 30.
    cout, debuts = _resoudre(fc, {"a": [6, 7]}, preferences)
    assert (cout, debuts["a"]) == (0, 7)
    cout, _ = _resoudre(fc, {"a": [6]}, preferences)
    assert cout == 80
    # Les autres parcours ne sont pas concernés.
    cout, _ = _resoudre([_seance("a")], {"a": [6]}, preferences)
    assert cout == 0
    assert valider({"parcours_sans_8h": ["BUT3-DEV-FC", "BUT2-CREACOM-FC"]}) == {
        "parcours_sans_8h": ("BUT2-CREACOM-FC", "BUT3-DEV-FC")
    }
    with pytest.raises(ValueError):
        valider({"parcours_sans_8h": "BUT3-DEV-FC"})


def test_la_sixieme_seance_de_la_journee_coute_aux_alternants_et_aux_but3() -> None:
    preferences = replace(RIEN, depassement=200)
    lundi = {str(i): [i] for i in range(6)}
    but3 = [_seance(str(i), "but3-dev-fi-tp-a", parcours="BUT3-DEV-FI") for i in range(6)]
    cout, _ = _resoudre(but3, lundi, preferences)
    assert cout == 200
    but1 = [_seance(str(i)) for i in range(6)]
    cout, _ = _resoudre(but1, lundi, preferences)
    assert cout == 0


def test_une_journee_de_8h_a_18h30_est_evitee() -> None:
    preferences = replace(RIEN, journee_8h_18h30=60)
    seances = [_seance("a"), _seance("b")]
    cout, debuts = _resoudre(seances, {"a": [6], "b": [11, 10]}, preferences)
    assert (cout, debuts["b"]) == (0, 10)
    cout, _ = _resoudre(seances, {"a": [6], "b": [11]}, preferences)
    assert cout == 60


def test_un_cours_de_l_autre_semestre_compte_comme_un_creneau_occupe() -> None:
    # Les alternants ont encore un cours du semestre impair le lundi de
    # 9 h 30 à 12 h 30 : la séance vient s'y coller, sans trou ni journée à
    # une séance.
    preferences = replace(RIEN, trou=100, seance_seule=80, jour_de_presence=40)
    pris = {"BUT3-DEV-FC": {(0, 0, 1), (0, 0, 2)}}
    seance = [_seance("a", "but3-dev-fc-td-ef", parcours="BUT3-DEV-FC")]
    cout, debuts = _resoudre(seance, {"a": [3, 5, 7]}, preferences, pris)
    assert debuts["a"] == 3
    # Le jour de présence reste compté, la séance n'est plus « seule ».
    assert cout == 40
    cout, _ = _resoudre(seance, {"a": [5]}, preferences, pris)
    assert cout == 40 + 2 * 100  # deux créneaux libres avant 17 h


def test_la_mesure_compte_comme_les_penalites() -> None:
    seances = [_seance("td", "but1-td-ab"), _seance("tp", "but1-tp-a")]
    bilan = mesurer({"td": 0, "tp": 4}, seances, GROUPES)
    # TP A : 8 h et 15 h 30, trois créneaux libres. TP B : le TD seul.
    assert bilan["trous"] == 3
    assert bilan["jours_de_presence"] == 2
    assert bilan["seances_seules"] == 1
    assert bilan["lundis_8h"] == 2


def test_le_reglage_se_saisit_par_groupe_de_semestres(tmp_path: Path) -> None:
    config = tmp_path / "data" / "config"
    config.mkdir(parents=True)
    assert preferences_du_semestre("S2", config) == ORIGINE
    reglages.definir_journee_etudiant(config, "even", {"trou": 250, "plafond_alternants_but3": 4}, "test")
    saisies = preferences_du_semestre("S2", config)
    assert (saisies.trou, saisies.plafond_alternants_but3) == (250, 4)
    assert saisies.jour_de_presence == ORIGINE.jour_de_presence
    assert preferences_du_semestre("S1", config) == ORIGINE
    reglages.definir_journee_etudiant(config, "even", None, "test")
    assert preferences_du_semestre("S2", config) == ORIGINE


@pytest.mark.parametrize("valeurs", [{"trou": 501}, {"inconnue": 1}, {"plafond_autres": 2}, {"trou": True}])
def test_une_valeur_hors_bornes_est_refusee(valeurs: dict) -> None:
    with pytest.raises(ValueError):
        valider(valeurs)


def test_les_trous_du_bilan_sont_ceux_des_etudiants() -> None:
    from cal_iut.solver.cpsat import PlacedSession
    from cal_iut.solver.quality import compute_quality

    def place(sid: str, groupe: str, creneau: int) -> PlacedSession:
        return PlacedSession(
            session_id=sid, week=0, day=0, slot=creneau, course_code="WR201",
            group_ids=[groupe], teacher_codes=["T"],
        )

    # Deux CM de promo séparés par un TD de chaque groupe : la promo seule a
    # un trou, aucun étudiant n'en a.
    placements = [
        place("cm1", "but1-promo", 0), place("cm2", "but1-promo", 2),
        *[place(f"td{g}", f"but1-td-{g}", 1) for g in ("ab", "cd", "ef", "gh")],
    ]
    seances = {p.session_id: _seance(p.session_id, p.group_ids[0]) for p in placements}
    assert compute_quality(placements, seances).total_gaps == 1
    assert compute_quality(placements, seances, GROUPES).total_gaps == 0


def test_un_jour_partage_avec_l_autre_semestre_ne_s_ouvre_que_jusqu_au_plafond() -> None:
    from cal_iut.calendar.academic import build_default_calendar_2026_2027
    from cal_iut.solver.decomposed import _physical_slots_by_week

    cal = build_default_calendar_2026_2027()
    # Lundi : quatre créneaux de l'impair (9 h 30 à 17 h). Il en reste deux
    # de libres, un seul sans dépasser cinq cours dans la journée.
    impair = {(0, 0, k) for k in (1, 2, 3, 4)}
    presence = {(0, d) for d in range(5)}
    libre = _physical_slots_by_week("BUT3-DEV-FC", 1, cal, 1, set(), presence, True, impair)
    plafonne = _physical_slots_by_week(
        "BUT3-DEV-FC", 1, cal, 1, set(), presence, True, impair, plafond_jour_partage=5
    )
    assert (libre[0], plafonne[0]) == (26, 25)


def test_td_avant_tp_pese_plus_que_le_confort_d_une_journee() -> None:
    # 03/12/2026 : à 150, « TD avant TP » valait un lundi 8 h et cédait dès
    # qu'un TD et son TP tombaient la même semaine (22 TP avant leur TD). Un
    # TP avant son TD est un dernier recours : il doit coûter plus que tout ce
    # qu'une cohorte peut gagner sur une journée en l'acceptant.
    from cal_iut.solver.decomposed import POIDS_TD_AVANT_TP

    confort = (
        ORIGINE.lundi_8h + ORIGINE.vendredi_apres_midi + ORIGINE.trou
        + ORIGINE.jour_de_presence + ORIGINE.seance_seule
    )
    assert POIDS_TD_AVANT_TP > confort
