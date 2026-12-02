"""Génération plus rapide, mêmes règles (01/12/2026).

Mesuré le 17/11/2026 : sur 54 minutes de calcul, 35 étaient de l'attente
(chaque semaine avait sa solution en deux secondes puis attendait la limite de
temps), et le reste rejouait des semaines déjà PROUVÉES impossibles. Trois
changements, aucun ne touche aux règles :

- une semaine dont la solution ne s'améliore plus est arrêtée avant la limite ;
- les semaines sont calculées en parallèle dès 4 cœurs ;
- une semaine prouvée impossible n'est jamais recalculée à l'identique.
"""

from __future__ import annotations

import time

from ortools.sat.python import cp_model

from cal_iut.solver import decomposed
from cal_iut.solver.decomposed import (
    ArretSansProgres,
    _resoudre_avec_arret,
    _solve_week_with_retry,
    _split_cpu_budget,
)

# ── Arrêt anticipé ────────────────────────────────────────────────────


def test_le_delai_d_arret_grandit_avec_le_temps_mis_a_trouver_la_solution():
    regle = ArretSansProgres(minimum_s=6, proportion=1.0)
    assert regle.delai(0.5) == 6  # solution immédiate : le minimum
    assert regle.delai(20) == 20  # semaine lente à s'améliorer : on attend autant


def test_sans_solution_on_attend_la_limite_sauf_en_passe_large():
    # Réglage normal : tant qu'aucune solution n'existe, on ne coupe jamais.
    assert not ArretSansProgres().doit_arreter(500, None)
    # Passe large : une semaine sans solution est rendue à la reprise.
    large = ArretSansProgres(sans_solution_s=20)
    assert not large.doit_arreter(19, None)
    assert large.doit_arreter(20, None)
    # Une solution trouvée : seule compte l'absence de progrès.
    assert not large.doit_arreter(25, 22)
    assert large.doit_arreter(44, 22)


def _modele_sans_preuve_d_optimalite() -> tuple[cp_model.CpModel, list]:
    """Un modèle qui trouve vite une solution mais ne peut pas prouver qu'elle
    est optimale dans le temps du test (pigeons mous, bornes faibles)."""
    modele = cp_model.CpModel()
    n = 60
    x = [modele.new_int_var(0, n - 1, f"x{i}") for i in range(n)]
    modele.add_all_different(x)
    ecarts = []
    for i in range(n - 1):
        e = modele.new_int_var(0, n, f"e{i}")
        modele.add_abs_equality(e, x[i] - x[i + 1])
        ecarts.append(e)
    # Maximiser les écarts entre voisins : facile à améliorer, long à prouver.
    modele.minimize(-sum(ecarts))
    return modele, x


def test_une_recherche_qui_n_avance_plus_est_arretee_avant_la_limite():
    modele, _ = _modele_sans_preuve_d_optimalite()
    solveur = cp_model.CpSolver()
    solveur.parameters.max_time_in_seconds = 60
    solveur.parameters.num_search_workers = 1
    debut = time.monotonic()
    statut = _resoudre_avec_arret(solveur, modele, ArretSansProgres(minimum_s=0.5, proportion=0.5))
    duree = time.monotonic() - debut
    # Une solution est rendue, et bien avant la minute accordée.
    assert statut in (cp_model.FEASIBLE, cp_model.OPTIMAL)
    assert duree < 30


def test_un_modele_impossible_reste_prouve_impossible():
    """L'arrêt anticipé n'attend qu'APRÈS une première solution : il ne
    transforme jamais une preuve d'impossibilité en simple abandon."""
    modele = cp_model.CpModel()
    a = modele.new_int_var(0, 3, "a")
    modele.add(a > 5)
    solveur = cp_model.CpSolver()
    statut = _resoudre_avec_arret(solveur, modele, ArretSansProgres(minimum_s=0.1))
    assert statut == cp_model.INFEASIBLE


# ── Semaines en parallèle ─────────────────────────────────────────────


def test_les_semaines_sont_calculees_en_parallele_des_4_coeurs():
    assert _split_cpu_budget(4, 22) == (2, 2)
    assert _split_cpu_budget(7, 22) == (3, 2)
    # Le poste de calcul : 16 fils, un laissé libre.
    assert _split_cpu_budget(15, 22) == (7, 2)


def test_en_dessous_de_4_coeurs_une_semaine_a_la_fois():
    assert _split_cpu_budget(3, 22) == (1, 3)
    assert _split_cpu_budget(1, 22) == (1, 1)


def test_peu_de_semaines_recoivent_tout_le_budget():
    # Reprise ciblée sur deux semaines : elles se partagent tous les cœurs.
    assert _split_cpu_budget(16, 2) == (2, 8)
    assert _split_cpu_budget(4, 1) == (1, 4)


# ── Une preuve d'impossibilité n'est pas rejouée ──────────────────────


def _retry(monkeypatch, statuts: list[str], **extra) -> list[tuple[float, int]]:
    appels: list[tuple[float, int]] = []

    def faux(week_sessions, absolute_week, **kwargs):
        appels.append((kwargs["time_limit_seconds"], kwargs["random_seed"]))
        return statuts[min(len(appels), len(statuts)) - 1], {}

    monkeypatch.setattr(decomposed, "solve_week_detail", faux)
    _solve_week_with_retry(
        [], 0, 0, teacher_availability=None, calendar=None, student_presences=None,
        groups=[], blocked_by_parcours=None, blocked_by_group=None, duos=None,
        week_detail_time_limit=30, num_workers=2, random_seed=2027, hints=None, **extra,
    )
    return appels


def test_une_semaine_prouvee_impossible_n_est_pas_retentee(monkeypatch):
    assert _retry(monkeypatch, ["INFEASIBLE"]) == [(30, 2027)]


def test_une_semaine_sans_reponse_est_toujours_retentee(monkeypatch):
    """`UNKNOWN` ne prouve rien : les autres graines gardent leur chance."""
    appels = _retry(monkeypatch, ["UNKNOWN", "UNKNOWN", "UNKNOWN"])
    assert appels == [(30, 2027), (30, 7027), (90, 11027)]


def test_dernier_recours_arrete_des_la_preuve(monkeypatch):
    appels = _retry(monkeypatch, ["UNKNOWN", "INFEASIBLE"], long_budget=90.0, long_budget_seeds=5)
    assert len(appels) == 2


def test_passe_large_une_seule_tentative(monkeypatch):
    """En passe large, la semaine sans réponse n'est pas rejouée sur place :
    elle repart à pleine puissance (cf. `solve_decomposed::_solve_weeks`)."""
    appels = _retry(monkeypatch, ["UNKNOWN"], une_seule_tentative=True)
    assert appels == [(30, 2027)]


# ── Mémoire du run ────────────────────────────────────────────────────


def _seances(n: int):
    from cal_iut.models.entities import SessionType
    from cal_iut.models.session import SessionToPlace

    return [
        SessionToPlace(
            id=f"s{i}", course_code="WR101", course_name="Test", semestre="S1",
            parcours="BUT1", annee="BUT1", session_type=SessionType.TD,
            sequence_order=i + 1, group_ids=["but1-td-ab"], teacher_codes=["MRI"],
        )
        for i in range(n)
    ]


def _run_decompose(monkeypatch, statut_par_semaine: dict[int, str], relances: list[dict[str, int]]):
    """`solve_decomposed` avec un étage 2 et un étage 3 simulés. Renvoie le
    résultat, les semaines réellement calculées et le nombre de relances."""
    seances = _seances(4)
    repartitions = [{"s0": 0, "s1": 0, "s2": 1, "s3": 1}, *relances]
    tours = {"etage2": 0}
    calculees: list[int] = []

    def faux_etage2(*args, **kwargs):
        tours["etage2"] += 1
        choix = repartitions[min(tours["etage2"], len(repartitions)) - 1]
        return decomposed.WeekAssignmentResult(status="OPTIMAL", week_by_session=dict(choix))

    def faux_etage3(week_sessions, w, week_offset, **kwargs):
        calculees.append(w)
        statut = statut_par_semaine.get(w, "FEASIBLE")
        return statut, ({s.id: i for i, s in enumerate(week_sessions)} if statut == "FEASIBLE" else {})

    monkeypatch.setattr(decomposed, "assign_weeks", faux_etage2)
    monkeypatch.setattr(decomposed, "_solve_week_with_retry", faux_etage3)
    monkeypatch.setattr(
        decomposed, "_cuts_from_failed_weeks",
        lambda failed, par_semaine, *a, **k: [(w, [s.id for s in par_semaine[w]]) for w in failed],
    )
    resultat = decomposed.solve_decomposed(seances, groups=[], weeks=3, num_workers=1)
    return resultat, calculees, tours["etage2"] - 1


def test_une_semaine_prouvee_impossible_n_est_calculee_qu_une_fois(monkeypatch):
    """Coupes, nouvelles graines, dernier recours : huit passes rejouaient la
    même semaine à l'identique. La preuve est gardée, la semaine n'est plus
    recalculée tant que son contenu ne change pas."""
    resultat, calculees, _ = _run_decompose(
        monkeypatch, {1: "INFEASIBLE"}, relances=[{"s0": 0, "s1": 0, "s2": 1, "s3": 1}]
    )
    assert resultat.status == "PARTIAL_WEEKS_FAILED:[1]"
    assert calculees.count(1) == 1
    assert {p.session_id for p in resultat.placements} == {"s0", "s1"}


def test_une_semaine_sans_reponse_reste_retentee_par_les_passes_suivantes(monkeypatch):
    """`UNKNOWN` n'est pas une preuve : rien n'est mémorisé."""
    _, calculees, _ = _run_decompose(
        monkeypatch, {1: "UNKNOWN"}, relances=[{"s0": 0, "s1": 0, "s2": 1, "s3": 1}]
    )
    assert calculees.count(1) > 1


def test_les_tours_de_corrections_s_arretent_quand_ils_ne_gagnent_rien(monkeypatch):
    """Les relances déplacent une séance mais la semaine 1 reste impossible :
    après deux tours de suite sans gain, pas de troisième."""
    _, _, relances = _run_decompose(
        monkeypatch,
        {1: "INFEASIBLE"},
        relances=[
            {"s0": 0, "s1": 1, "s2": 1, "s3": 1},
            {"s0": 1, "s1": 0, "s2": 1, "s3": 1},
            {"s0": 1, "s1": 1, "s2": 1, "s3": 0},
        ],
    )
    assert relances == 2


def test_un_tour_qui_gagne_laisse_sa_chance_au_suivant(monkeypatch):
    """Tour 1 : la semaine 1 passe de 2 séances impossibles à 1 (gain) ;
    le tour 2 a donc lieu."""
    _, _, relances = _run_decompose(
        monkeypatch,
        {1: "INFEASIBLE"},
        relances=[
            {"s0": 0, "s1": 0, "s2": 0, "s3": 1},
            {"s0": 0, "s1": 0, "s2": 0, "s3": 1},
        ],
    )
    assert relances == 2


# ── Les séances qui se gênent vraiment ────────────────────────────────


def test_le_noyau_minimal_isole_les_seances_qui_se_genent():
    """Une semaine de 40 séances impossible à cause de deux d'entre elles :
    la coupe rendue à l'étape 2 ne contient que ces deux-là."""
    from cal_iut.solver.decomposed import _noyau_minimal

    seances = _seances(40)
    fautives = {"s7", "s31"}

    def essai(sous_ensemble, budget=0.0):
        return "INFEASIBLE" if fautives <= {s.id for s in sous_ensemble} else "FEASIBLE"

    noyau = _noyau_minimal(seances, essai, echeance=time.monotonic() + 60)
    assert {s.id for s in noyau} == fautives


def test_le_noyau_reste_une_coupe_valide_quand_le_temps_manque():
    """Échéance dépassée : la réduction s'arrête, mais ce qui est rendu est
    toujours un ensemble prouvé impossible (ici, l'ensemble de départ)."""
    from cal_iut.solver.decomposed import _noyau_minimal

    seances = _seances(10)
    noyau = _noyau_minimal(seances, lambda s, budget=0.0: "INFEASIBLE", echeance=time.monotonic() - 1)
    assert noyau == seances


def test_une_semaine_sans_reponse_ne_reduit_pas_le_noyau():
    """`UNKNOWN` ne prouve rien : un retrait qui mène à `UNKNOWN` est refusé."""
    from cal_iut.solver.decomposed import _noyau_minimal

    seances = _seances(8)

    def essai(sous_ensemble, budget=0.0):
        return "INFEASIBLE" if len(sous_ensemble) == 8 else "UNKNOWN"

    assert _noyau_minimal(seances, essai, echeance=time.monotonic() + 60) == seances


# ── Marge de la répartition par semaine ───────────────────────────────


def test_la_repartition_par_semaine_garde_une_marge_et_s_en_passe_s_il_le_faut(monkeypatch):
    """Run réel du 02/12/2026 : une semaine où toutes les cohortes sont pile
    au plafond reste sans horaire. La répartition par semaine vise donc deux
    créneaux sous le plafond, et n'y renonce que si elle n'existe pas ainsi :
    la marge n'ôte jamais une solution."""
    plafonds_essayes: list[int] = []

    def faux_etage2(*args, **kwargs):
        plafonds_essayes.append(kwargs["fi_cap_slots"])
        if kwargs["fi_cap_slots"] < decomposed.FI_WEEKLY_CAP_SLOTS:
            return decomposed.WeekAssignmentResult(status="INFEASIBLE", week_by_session={})
        return decomposed.WeekAssignmentResult(status="OPTIMAL", week_by_session={"s0": 0, "s1": 1})

    monkeypatch.setattr(decomposed, "assign_weeks", faux_etage2)
    monkeypatch.setattr(
        decomposed, "_solve_week_with_retry",
        lambda week_sessions, w, week_offset, **k: ("FEASIBLE", {s.id: i for i, s in enumerate(week_sessions)}),
    )
    resultat = decomposed.solve_decomposed(_seances(2), groups=[], weeks=2, num_workers=1)
    assert plafonds_essayes == [decomposed.FI_WEEKLY_CAP_SLOTS - 2, decomposed.FI_WEEKLY_CAP_SLOTS]
    assert len(resultat.placements) == 2
