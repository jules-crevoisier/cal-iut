"""La répartition par semaine lisse la charge d'un étudiant (02/12/2026).

Semestre pair réel : les BUT1 avaient 16 créneaux la première semaine, 2 la
semaine du 8 février, puis 21 en mars. Le lissage par module vise une semaine
par séance sans regarder ce que la cohorte a déjà. Chaque semaine ouverte vise
désormais la part du semestre que sa capacité représente.
"""

from __future__ import annotations

from pathlib import Path

from cal_iut.calendar.academic import build_default_calendar_2026_2027
from cal_iut.ingestion.config_loader import load_groups
from cal_iut.models.entities import SessionType
from cal_iut.models.session import SessionToPlace
from cal_iut.solver.decomposed import assign_weeks

ROOT = Path(__file__).resolve().parents[1]
GROUPES = load_groups(ROOT / "data" / "config")
CAL = build_default_calendar_2026_2027()
SEMAINES = 6


def _modules(n: int) -> list[SessionToPlace]:
    """n modules d'une seule séance de promo : rien d'autre ne les étale."""
    return [
        SessionToPlace(
            id=f"cm-{i}", course_code=f"WR9{i:02d}", course_name="Test", semestre="S1",
            parcours="BUT1", annee="BUT1", session_type=SessionType.CM,
            sequence_order=1, group_ids=["but1-promo"], teacher_codes=[f"T{i:02d}"],
        )
        for i in range(n)
    ]


def _charges(poids: int, **extra) -> list[int]:
    seances = _modules(60)
    resultat = assign_weeks(
        seances, GROUPES, SEMAINES, calendar=CAL, week_offset=1, fi_min_week=0,
        charge_lissee_weight=poids, time_limit_seconds=20, num_workers=4,
        # Départ volontairement déséquilibré : tout au plus tôt.
        depart={s.id: i // 19 for i, s in enumerate(seances)}, poids_stabilite=1,
        **extra,
    )
    assert resultat.status in ("OPTIMAL", "FEASIBLE")
    return [list(resultat.week_by_session.values()).count(w) for w in range(SEMAINES)]


def test_sans_lissage_le_depart_desequilibre_reste():
    charges = _charges(0)
    assert min(charges) == 0


def test_chaque_semaine_ouverte_recoit_sa_part():
    charges = _charges(160)
    # 60 créneaux sur 6 semaines égales : 10 visés, 2 de tolérance.
    assert min(charges) >= 8
    assert max(charges) <= 12
    assert sum(charges) == 60


def test_une_semaine_a_moitie_prise_par_une_sae_ne_depasse_pas_ce_qu_elle_peut_recevoir():
    # Semaine 2 : trois jours de SAE, il reste 12 créneaux (10 avec la marge).
    sae = {"BUT1": {(2, 0), (2, 1), (2, 2)}}
    charges = _charges(160, blocked_by_parcours=sae)
    # Elle reste légère : charger une semaine de SAE coûte plus que le lissage.
    assert charges[2] <= 10
    assert min(c for w, c in enumerate(charges) if w != 2) >= 8
