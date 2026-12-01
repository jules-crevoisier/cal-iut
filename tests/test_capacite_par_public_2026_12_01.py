"""L'étape 2 croise la disponibilité d'un enseignant avec les jours fermés à
son public (01/12/2026).

Données réelles du semestre pair : une enseignante présente le seul vendredi
après-midi recevait deux TD d'un groupe la semaine où ce groupe est en SAE le
jeudi et le vendredi. L'étape 2 comptait ses 3 créneaux, l'étape 3 prouvait la
semaine impossible et toute la semaine était perdue. Même défaut pour un
événement du planning qui retire des créneaux à une promotion, et dans le
rééquilibrage, qui ne connaissait que le plafond nominal de l'enseignant.
"""

from __future__ import annotations

from pathlib import Path

from cal_iut.calendar.academic import build_default_calendar_2026_2027
from cal_iut.ingestion.config_loader import load_groups
from cal_iut.models.entities import SessionType, TeacherAvailability
from cal_iut.models.session import SessionToPlace
from cal_iut.solver.constraints import paires_d_ordre_d_une_vue
from cal_iut.solver.decomposed import (
    _CapaciteEnseignants,
    _physical_slots_by_week,
    assign_weeks,
)

ROOT = Path(__file__).resolve().parents[1]
GROUPES = load_groups(ROOT / "data" / "config")
CAL = build_default_calendar_2026_2027()
VENDREDI_APRES_MIDI = TeacherAvailability(
    teacher_code="VAC", allowed_slots=[(4, 3), (4, 4), (4, 5)]
)
# Semaine relative 2 : le parcours est en SAE le jeudi et le vendredi.
SAE_JEUDI_VENDREDI = {"BUT1": {(2, 3), (2, 4)}}


def _td(n: int, groupe: str = "but1-td-ab") -> list[SessionToPlace]:
    return [
        SessionToPlace(
            id=f"{groupe}-{i}", course_code="WR406D", course_name="Test", semestre="S1",
            parcours="BUT1", annee="BUT1", session_type=SessionType.TD,
            sequence_order=i + 1, group_ids=[groupe], teacher_codes=["VAC"],
        )
        for i in range(n)
    ]


def _repartir(seances, semaines, **extra):
    return assign_weeks(
        seances, GROUPES, semaines, calendar=CAL, week_offset=1,
        teacher_availability=[VENDREDI_APRES_MIDI],
        time_limit_seconds=20, num_workers=4, **extra,
    )


def _par_semaine(resultat, semaines):
    return [list(resultat.week_by_session.values()).count(w) for w in range(semaines)]


def test_aucune_seance_la_semaine_ou_le_seul_jour_de_l_enseignant_est_en_sae():
    """9 TD, 4 semaines utiles de 3 créneaux : sans la SAE tout irait n'importe
    où ; avec elle, la semaine 2 doit rester vide."""
    resultat = _repartir(_td(9), 5, blocked_by_parcours=SAE_JEUDI_VENDREDI)
    assert resultat.status in ("OPTIMAL", "FEASIBLE")
    assert _par_semaine(resultat, 5) == [0, 3, 0, 3, 3]


def test_la_sae_d_un_seul_groupe_ne_ferme_la_semaine_qu_a_ce_groupe():
    """Le groupe CD est en SAE le vendredi de la semaine 2 : ses TD n'y vont
    pas, ceux du groupe AB peuvent toujours y aller."""
    seances = _td(6, "but1-td-ab") + _td(6, "but1-td-cd")
    resultat = _repartir(seances, 5, blocked_by_group={"but1-td-cd": {(2, 4)}})
    assert resultat.status in ("OPTIMAL", "FEASIBLE")
    assert _par_semaine(resultat, 5) == [0, 3, 3, 3, 3]
    en_semaine_2 = {sid for sid, w in resultat.week_by_session.items() if w == 2}
    assert all(sid.startswith("but1-td-ab") for sid in en_semaine_2)


def test_un_evenement_du_planning_retire_ses_creneaux_a_l_enseignant():
    """Un événement prend deux des trois créneaux du vendredi après-midi de la
    semaine 2 : une seule séance y tient encore."""
    evenement = {"BUT1": {(2, 4, 3), (2, 4, 4)}}
    resultat = _repartir(_td(10), 5, planning_event_blocked=evenement)
    assert resultat.status in ("OPTIMAL", "FEASIBLE")
    assert _par_semaine(resultat, 5) == [0, 3, 1, 3, 3]


def test_un_evenement_retire_ses_creneaux_a_la_promotion():
    sans = _physical_slots_by_week("BUT1", 3, CAL, 1, set(), None, False)
    avec = _physical_slots_by_week(
        "BUT1", 3, CAL, 1, set(), None, False, {(1, 0, 0), (1, 0, 1), (1, 3, 4)}
    )
    # Deux créneaux du lundi en moins ; celui du jeudi après-midi était déjà
    # fermé aux FI et ne compte pas deux fois.
    assert [a - b for a, b in zip(sans, avec, strict=True)] == [0, 2, 0]


def test_le_reequilibrage_refuse_une_semaine_ou_l_enseignant_n_est_pas_la():
    capacite = _CapaciteEnseignants(
        [VENDREDI_APRES_MIDI], 5, CAL, 1, blocked_by_parcours=SAE_JEUDI_VENDREDI
    )
    seances = _td(4)
    # Semaine 1 : trois créneaux, deux déjà pris -> une séance tient, pas deux.
    assert capacite.accepte(seances[0], 1, seances[1:3])
    assert not capacite.accepte(seances[0], 1, seances[1:4])
    # Semaine 2 : son vendredi est en SAE pour ce parcours.
    assert not capacite.accepte(seances[0], 2, [])


def test_un_enseignant_sans_regle_garde_toute_la_semaine():
    capacite = _CapaciteEnseignants([], 5, CAL, 1)
    seance = _td(1)[0]
    # 30 créneaux ouverts, 27 pour une séance FI (jeudi après-midi fermé).
    assert len(capacite.ouverts("VAC", 1)) == 30
    assert capacite.reste("VAC", 1, capacite.fermeture(seance, 1)) == 27


def test_une_indisponibilite_datee_retire_ses_creneaux_a_l_enseignant():
    """Indisponible les cinq jours de la semaine 2, créneau par créneau
    (saisie à l'écran) : aucune séance cette semaine-là."""
    from datetime import timedelta

    from cal_iut.models.entities import TeacherDateSlotRule

    lundi = CAL.week_day_to_date(1 + 2, 0)
    regles = [
        TeacherDateSlotRule(date=(lundi + timedelta(days=j)).isoformat(), slots=list(range(6)))
        for j in range(5)
    ]
    absent = TeacherAvailability(teacher_code="VAC", forbidden_date_slots=regles)
    resultat = assign_weeks(
        _td(8), GROUPES, 5, calendar=CAL, week_offset=1, teacher_availability=[absent],
        time_limit_seconds=20, num_workers=4,
    )
    assert resultat.status in ("OPTIMAL", "FEASIBLE")
    assert 2 not in resultat.week_by_session.values()
    capacite = _CapaciteEnseignants([absent], 5, CAL, 1)
    assert capacite.ouverts("VAC", 2) == frozenset()
    assert not capacite.accepte(_td(1)[0], 2, [])


# ── Ordre dans un module ──────────────────────────────────────────────

PAS_LE_VENDREDI_APRES_MIDI = TeacherAvailability(
    teacher_code="TIT", forbidden_slots=[(4, 3), (4, 4), (4, 5)]
)


def _cm_puis_td() -> list[SessionToPlace]:
    """Un CM de la vacataire du vendredi après-midi, puis, dans la progression,
    un TD du même groupe par un enseignant absent le vendredi après-midi."""
    commun = {
        "course_code": "WR406D", "course_name": "Test", "semestre": "S1", "parcours": "BUT1",
        "annee": "BUT1", "group_ids": ["but1-td-ab"],
    }
    return [
        SessionToPlace(id="cm", session_type=SessionType.CM, sequence_order=1, teacher_codes=["VAC"], **commun),
        SessionToPlace(id="td", session_type=SessionType.TD, sequence_order=2, teacher_codes=["TIT"], **commun),
    ]


def test_deux_seances_a_ordonner_ne_partagent_pas_une_semaine_sans_creneau_pour_les_ordonner():
    """Le TD doit suivre le CM, or rien ne suit le vendredi après-midi pour
    son enseignant : ils ne peuvent pas partager une semaine."""
    cm, td = _cm_puis_td()
    capacite = _CapaciteEnseignants([VENDREDI_APRES_MIDI, PAS_LE_VENDREDI_APRES_MIDI], 3, CAL, 1)
    assert not capacite.ordre_possible(cm, td, 1)
    assert capacite.ordre_possible(td, cm, 1)  # dans l'autre sens, aucun souci
    resultat = assign_weeks(
        [cm, td], GROUPES, 3, calendar=CAL, week_offset=1,
        teacher_availability=[VENDREDI_APRES_MIDI, PAS_LE_VENDREDI_APRES_MIDI],
        time_limit_seconds=20, num_workers=4,
    )
    assert resultat.status in ("OPTIMAL", "FEASIBLE")
    assert resultat.week_by_session == {"cm": 1, "td": 2}


def test_l_ordre_reste_libre_quand_un_creneau_le_permet():
    cm, td = _cm_puis_td()
    capacite = _CapaciteEnseignants([VENDREDI_APRES_MIDI], 3, CAL, 1)
    # Le second enseignant est libre le vendredi en fin d'après-midi.
    assert capacite.ordre_possible(cm, td, 1)


def _module(*seances: tuple[str, SessionType, str]) -> list[SessionToPlace]:
    """Séances d'un même module et d'un même groupe, dans l'ordre donné."""
    return [
        SessionToPlace(
            id=sid, course_code="WR406D", course_name="Test", semestre="S1", parcours="BUT1",
            annee="BUT1", group_ids=["but1-td-ab"], session_type=genre, sequence_order=rang,
            teacher_codes=[enseignant],
        )
        for rang, (sid, genre, enseignant) in enumerate(seances, start=1)
    ]


def test_un_cm_du_vendredi_apres_midi_ne_laisse_que_deux_seances_apres_lui():
    """Un CM à 14h le vendredi au plus tôt, puis trois TP. Deux créneaux
    restent après le CM : au plus deux TP la même semaine."""
    seances = _module(
        ("cm", SessionType.CM, "VAC"), ("tp1", SessionType.TP, "LIB"),
        ("tp2", SessionType.TP, "LIB"), ("tp3", SessionType.TP, "LIB"),
    )
    capacite = _CapaciteEnseignants([VENDREDI_APRES_MIDI], 3, CAL, 1)
    regles = capacite.regles_d_ordre(seances, GROUPES, 3)
    assert ("cm", ("tp1", "tp2", "tp3"), 1, 2) in regles


def test_un_tp_peut_prendre_de_l_avance_sur_un_td():
    """Règle du 01/12/2026 : un TP prévu après un TD peut passer avant lui.
    Le TD du vendredi après-midi ne limite donc plus les TP de sa semaine."""
    seances = _module(
        ("td", SessionType.TD, "VAC"), ("tp1", SessionType.TP, "LIB"),
        ("tp2", SessionType.TP, "LIB"), ("tp3", SessionType.TP, "LIB"),
    )
    capacite = _CapaciteEnseignants([VENDREDI_APRES_MIDI], 3, CAL, 1)
    assert not [r for r in capacite.regles_d_ordre(seances, GROUPES, 3) if r[0] == "td"]


def test_un_td_attend_toujours_ce_qui_le_precede():
    """« Si le TD3 doit arriver après le TP4, on peut aller jusqu'au TP6 et
    ensuite mettre le TD3 » : le TD reste après le TP4, les TP5 et TP6 sont
    libres par rapport à lui, et les TP gardent leur ordre entre eux."""
    seances = _module(
        ("cm1", SessionType.CM, "X"), ("td2", SessionType.TD, "X"), ("tp4", SessionType.TP, "X"),
        ("td3", SessionType.TD, "X"), ("tp5", SessionType.TP, "X"), ("tp6", SessionType.TP, "X"),
    )
    paires = {(a.id, b.id) for a, b in paires_d_ordre_d_une_vue(seances)}
    assert paires == {
        ("cm1", "td2"), ("cm1", "tp4"),
        ("cm1", "td3"), ("td2", "td3"), ("tp4", "td3"),
        ("cm1", "tp5"), ("tp4", "tp5"),
        ("cm1", "tp6"), ("tp5", "tp6"),
    }


def test_l_ordre_vaut_aussi_entre_seances_non_voisines_de_la_progression():
    """CM n°7 puis TP n°1 à 3, alors que le CM n°8 qui les sépare dans la
    progression est une autre semaine. La répartition doit séparer le CM n°7
    d'au moins un des TP."""
    seances = _module(
        ("cm7", SessionType.CM, "VAC"), ("cm8", SessionType.CM, "VAC"),
        ("tp1", SessionType.TP, "LIB"), ("tp2", SessionType.TP, "LIB"), ("tp3", SessionType.TP, "LIB"),
    )
    resultat = assign_weeks(
        seances, GROUPES, 4, calendar=CAL, week_offset=1,
        teacher_availability=[VENDREDI_APRES_MIDI], time_limit_seconds=20, num_workers=4,
    )
    assert resultat.status in ("OPTIMAL", "FEASIBLE")
    semaine = resultat.week_by_session
    for cm, suivants in (("cm7", ("cm8", "tp1", "tp2", "tp3")), ("cm8", ("tp1", "tp2", "tp3"))):
        ensemble = [s for s in suivants if semaine[s] == semaine[cm]]
        assert len(ensemble) <= 2, (cm, semaine)


def test_la_paire_fautive_est_interdite_meme_precedee_d_une_autre_seance():
    """Défaut du premier jet (01/12/2026) : pour « TD, TD du vendredi
    après-midi, CM impossible le vendredi après-midi », seules les trois
    séances ensemble étaient interdites ; la paire fautive passait encore."""
    seances = _module(
        ("a", SessionType.TD, "VAC"), ("b", SessionType.TD, "VAC"), ("c", SessionType.CM, "TIT"),
    )
    capacite = _CapaciteEnseignants([VENDREDI_APRES_MIDI, PAS_LE_VENDREDI_APRES_MIDI], 3, CAL, 1)
    regles = capacite.regles_d_ordre(seances, GROUPES, 3)
    assert ("b", ("c",), 1, 0) in regles
    assert ("a", ("c",), 1, 0) in regles


def test_une_indisponibilite_une_semaine_sur_deux_retire_ses_creneaux():
    """Cas réel du 01/12/2026 : un enseignant absent le mercredi des semaines
    paires recevait 22 séances une semaine où il n'avait que 21 créneaux."""
    from cal_iut.models.entities import TeacherWeekParityRule

    regle = TeacherAvailability(
        teacher_code="PAR",
        week_parity_rules=[TeacherWeekParityRule(parity="paire", day=2, slots=[0, 1, 2, 3, 4, 5])],
    )
    capacite = _CapaciteEnseignants([regle], 4, CAL, 1)
    comptes = sorted(len(capacite.ouverts("PAR", w)) for w in range(4))
    assert comptes == [24, 24, 30, 30]


def _promo_et_un_enseignant(n_enseignant: int) -> list[SessionToPlace]:
    """14 CM de promo (un par module) et `n_enseignant` séances d'un même
    enseignant réparties sur les groupes de TP : aucun étudiant n'en a plus
    de 16, l'enseignant en a moins que de créneaux."""
    commun = {"course_name": "Test", "semestre": "S1", "parcours": "BUT1", "annee": "BUT1"}
    cm = [
        SessionToPlace(
            id=f"cm{i}", course_code=f"M{i}", session_type=SessionType.CM,
            group_ids=["but1-promo"], teacher_codes=[f"E{i}"], **commun,
        )
        for i in range(14)
    ]
    tp = [
        SessionToPlace(
            id=f"tp{i}", course_code="MX", session_type=SessionType.TP,
            group_ids=[f"but1-tp-{'abcdefgh'[i % 8]}"], teacher_codes=["ENS"], **commun,
        )
        for i in range(n_enseignant)
    ]
    return cm + tp


def test_un_enseignant_et_les_cm_de_promo_ne_depassent_pas_les_creneaux_du_parcours():
    """Cas réel du 01/12/2026, première semaine du semestre : 14 CM de promo
    et 14 séances d'un même enseignant s'excluent deux à deux, il en faudrait
    28 créneaux et le parcours n'en a que 27 (jeudi après-midi fermé)."""
    def repartir(n: int):
        return assign_weeks(
            _promo_et_un_enseignant(n), GROUPES, 3, calendar=CAL, week_offset=1,
            time_limit_seconds=20, num_workers=4, module_pace_cap=0,
        )

    def pire_semaine(resultat) -> int:
        return max(list(resultat.week_by_session.values()).count(w) for w in range(3))

    # 30 séances, deux semaines ouvertes (la première est la semaine d'intégration) : pas plus de 27 dans l'une.
    resultat = repartir(16)
    assert resultat.status in ("OPTIMAL", "FEASIBLE")
    assert pire_semaine(resultat) <= 27
