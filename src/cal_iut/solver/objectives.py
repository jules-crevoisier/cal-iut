"""Fonctions objectif : trous intra-journée + front-loading sur le semestre."""

from __future__ import annotations

from collections import defaultdict

from ortools.sat.python import cp_model

from cal_iut.calendar.academic import AcademicCalendar
from cal_iut.models.entities import CourseTeacherOrderRule, ProjetModules, TeacherAvailability
from cal_iut.models.session import SessionToPlace
from cal_iut.models.timetable import DAYS_PER_WEEK, SLOTS_PER_DAY, TimeSlot, WeekDay

# Fraction de l'horizon utilisée comme fenêtre de compaction (cf. §12
# docs/DATA.md, 3e itération) : réutilise EXACTEMENT la structure de la
# version "étalement uniforme" (proportionnelle par cours, ce qui échelonne
# naturellement la contention entre matières différentes plutôt que de les
# faire toutes concourir sur les mêmes premières semaines).
#
# Mise à jour (retour utilisateur, chantier S1) : 0.6 compressait les séances
# dans les ~60% premiers de l'horizon (semaines 2-11 pleines, 12-19 vides sur
# BUT1-S1 réel) — trop agressif, un vrai "lissage" est demandé sur tout
# l'horizon S1 plutôt qu'une compaction artificielle. Défaut relevé à 1.0
# (= la 1ère itération historique, étalement proportionnel sur 100% de
# l'horizon, déjà validée tractable ~15min FEASIBLE) ; reste réglable via
# `SolverConfig.spread_frontload_fraction` si un compromis intermédiaire est
# souhaité plus tard.
DEFAULT_FRONTLOAD_FRACTION = 1.0


def add_semester_spread_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    horizon: int,
    weight: int,
    frontload_fraction: float = DEFAULT_FRONTLOAD_FRACTION,
) -> list[cp_model.LinearExprT]:
    """
    Étalement/densification (cahier des charges §5, "objective_function"
    priorité 1) : place les séances proportionnellement (par cours) sur
    `frontload_fraction` de l'horizon S1 — répartit la charge sur tout
    l'horizon disponible par défaut (1.0) plutôt que de la compresser
    artificiellement sur son début, tout en gardant chaque cours étalé de
    façon échelonnée (pas de compétition frontale entre matières).

    Historique de cette fonction (cf. docs/DATA.md §11.2/§12 pour le détail) :
    1. `target = (i+0.5)/n * horizon` (étalement uniforme, fraction=1.0) —
       fiable pour le solveur (FEASIBLE en ~15 min).
    2. `minimize(Σ start_i)` (pure, sans cible) — sémantiquement correct mais
       intraitable empiriquement (`UNKNOWN` à 20 et 40 min).
    3. Cible précoce à espacement FIXE (`target = (i+0.5) * 6 créneaux`) —
       toujours `UNKNOWN` à 15 min : en poussant CHAQUE cours vers les mêmes
       toutes premières semaines, ça crée une compétition frontale entre
       matières différentes pour les mêmes créneaux, plus dur à satisfaire que
       l'étalement (qui échelonnait naturellement cette compétition dans le
       temps).
    4. Compression à `frontload_fraction=0.6` — plus dense/précoce que (1),
       mais jugée trop agressive à l'usage (cf. note ci-dessus) ; le paramètre
       reste disponible si un compromis entre (1) et (4) est voulu.
    """
    if weight <= 0 or horizon <= 1:
        return []

    buckets: dict[tuple[str, str, str], list[SessionToPlace]] = defaultdict(list)
    for session in sessions:
        for gid in session.group_ids:
            key = (session.course_code, session.session_type.value, gid)
            buckets[key].append(session)

    effective_horizon = max(1, int(horizon * frontload_fraction))
    penalties: list[cp_model.IntVar] = []
    for (course, stype, gid), group in buckets.items():
        if len(group) < 2:
            continue
        ordered = sorted(group, key=lambda s: (s.sequence_order, s.id))
        n = len(ordered)
        for index, session in enumerate(ordered):
            target = min(int((index + 0.5) * (effective_horizon - 1) / n), horizon - 1)
            start = session_starts[session.id]
            diff = model.new_int_var(-horizon, horizon, f"spr_d_{course}_{stype}_{gid}_{index}")
            model.add(diff == start - target)
            abs_diff = model.new_int_var(0, horizon, f"spr_a_{course}_{stype}_{gid}_{index}")
            model.add_abs_equality(abs_diff, diff)
            weighted = model.new_int_var(0, horizon * weight, f"spr_w_{course}_{stype}_{gid}_{index}")
            model.add(weighted == abs_diff * weight)
            penalties.append(weighted)

    return penalties


def _day_slot_occupancy(
    model: cp_model.CpModel,
    sids_with_dur: list[tuple[str, int]],
    day_base: int,
    slot_bools: dict[tuple[str, int], cp_model.IntVar | int],
    prefix: str,
    *,
    min_holes_needed: int = 1,
) -> tuple[list[cp_model.IntVar | int | None], cp_model.IntVar] | None:
    """Retourne `(occ[0..SLOTS_PER_DAY-1], present_const)` depuis `slot_bools`,
    ou `None` si aucun trou >= `min_holes_needed` n'est atteignable ce jour."""
    occupants: list[list[cp_model.IntVar | int]] = [[] for _ in range(SLOTS_PER_DAY)]
    day_end = day_base + SLOTS_PER_DAY
    has_any = False
    for sid, dur in sids_with_dur:
        t0_min = max(0, day_base - dur + 1)
        for t0 in range(t0_min, day_end):
            ind = slot_bools.get((sid, t0))
            if ind is None:
                continue
            lo = max(day_base, t0) - day_base
            hi = min(day_end, t0 + dur) - day_base
            for k in range(lo, hi):
                occupants[k].append(ind)
                has_any = True
    if not has_any:
        return None
    non_empty = [k for k, q in enumerate(occupants) if q]
    if len(non_empty) < 2 + min_holes_needed:
        return None
    k_lo, k_hi = non_empty[0], non_empty[-1]
    potential_holes = sum(
        1 for k in range(k_lo + 1, k_hi)
        if not any(isinstance(x, int) and x == 1 for x in occupants[k])
    )
    if potential_holes < min_holes_needed:
        return None
    present_const = model.new_constant(1)
    occ: list[cp_model.IntVar | int | None] = []
    for k, qui in enumerate(occupants):
        if not qui:
            occ.append(None)
        elif any(isinstance(x, int) and x == 1 for x in qui):
            occ.append(present_const)
        elif len(qui) == 1:
            occ.append(qui[0])
        else:
            o = model.new_bool_var(f"{prefix}_{k}")
            model.add(o == cp_model.LinearExpr.sum(qui))
            occ.append(o)
    return occ, present_const


def _gap_terms_from_occ(
    model: cp_model.CpModel,
    occ: list[cp_model.IntVar | int | None],
    present_const: cp_model.IntVar,
    prefix: str,
) -> list[cp_model.IntVar]:
    """Variables `trou` (0/1) pour chaque créneau potentiellement creux du jour."""
    avant: list[cp_model.IntVar | None] = [None] * SLOTS_PER_DAY
    apres: list[cp_model.IntVar | None] = [None] * SLOTS_PER_DAY

    def _or(a: cp_model.IntVar | None, b: cp_model.IntVar | None, nom: str) -> cp_model.IntVar | None:
        if a is None:
            return b
        if b is None:
            return a
        if a is present_const:
            return a
        if b is present_const:
            return b
        c = model.new_bool_var(nom)
        model.add_max_equality(c, [a, b])
        return c

    cumul: cp_model.IntVar | None = None
    for k in range(SLOTS_PER_DAY):
        avant[k] = cumul
        cumul = _or(cumul, occ[k], f"{prefix}_av_{k}")
    cumul = None
    for k in reversed(range(SLOTS_PER_DAY)):
        apres[k] = cumul
        cumul = _or(cumul, occ[k], f"{prefix}_ap_{k}")
    trous: list[cp_model.IntVar] = []
    for k in range(1, SLOTS_PER_DAY - 1):
        if avant[k] is None or apres[k] is None or occ[k] is present_const:
            continue
        trou = model.new_bool_var(f"{prefix}_trou_{k}")
        occupe = occ[k] if occ[k] is not None else 0
        model.add(trou >= avant[k] + apres[k] - 1 - occupe)
        trous.append(trou)
    return trous


def add_intra_day_gap_penalties(
    model: cp_model.CpModel,
    session_starts: dict[str, cp_model.IntVar],
    group_sessions: dict[str, list[str]],
    weeks: int,
    gap_weight: int,
    *,
    slot_bools: dict[tuple[str, int], cp_model.IntVar | int] | None = None,
    durations: dict[str, int] | None = None,
) -> list[cp_model.LinearExprT]:
    """
    Pénalise les trous dans une journée : span - count pour chaque groupe/semaine/jour.
    Retourne les variables de pénalité pondérées.
    """
    if gap_weight <= 0:
        return []

    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    if slot_bools is not None:
        weighted_penalties: list[cp_model.LinearExprT] = []
        jours = weeks * DAYS_PER_WEEK
        for group_id, session_ids in group_sessions.items():
            if len(session_ids) < 2:
                continue
            sids_dur = [(sid, max(1, (durations or {}).get(sid, 1))) for sid in session_ids]
            safe_gid = group_id.replace(":", "_").replace("-", "_")
            for j in range(jours):
                day_base = j * SLOTS_PER_DAY
                res_occ = _day_slot_occupancy(
                    model, sids_dur, day_base, slot_bools, f"gocc_{safe_gid}_{j}",
                    min_holes_needed=1,
                )
                if res_occ is None:
                    continue
                occ, pconst = res_occ
                for trou in _gap_terms_from_occ(model, occ, pconst, f"gap_{safe_gid}_{j}"):
                    weighted_penalties.append(trou * gap_weight)
        return weighted_penalties

    weighted_penalties = []

    for group_id, session_ids in group_sessions.items():
        if len(session_ids) < 2:
            continue

        for week in range(weeks):
            for day in range(DAYS_PER_WEEK):
                day_base = week * slots_per_week + day * SLOTS_PER_DAY

                on_day: dict[str, cp_model.IntVar] = {}
                slot_vars: dict[str, cp_model.IntVar] = {}

                for sid in session_ids:
                    on_day[sid] = model.new_bool_var(f"on_{group_id}_{sid}_w{week}_d{day}")
                    slot_vars[sid] = model.new_int_var(0, SLOTS_PER_DAY - 1, f"slot_{sid}_w{week}_d{day}")

                    start = session_starts[sid]
                    _link_on_day(model, start, day_base, on_day[sid], slot_vars[sid])

                count_on_day = model.new_int_var(0, len(session_ids), f"cnt_{group_id}_w{week}_d{day}")
                model.add(count_on_day == sum(on_day[sid] for sid in session_ids))

                has_multiple = model.new_bool_var(f"multi_{group_id}_w{week}_d{day}")
                model.add(count_on_day >= 2).only_enforce_if(has_multiple)
                model.add(count_on_day <= 1).only_enforce_if(has_multiple.Not())

                min_slot = model.new_int_var(0, SLOTS_PER_DAY - 1, f"min_{group_id}_w{week}_d{day}")
                max_slot = model.new_int_var(0, SLOTS_PER_DAY - 1, f"max_{group_id}_w{week}_d{day}")

                for sid in session_ids:
                    model.add(min_slot <= slot_vars[sid]).only_enforce_if(on_day[sid])
                    model.add(max_slot >= slot_vars[sid]).only_enforce_if(on_day[sid])

                span = model.new_int_var(0, SLOTS_PER_DAY, f"span_{group_id}_w{week}_d{day}")
                model.add(span == max_slot - min_slot + 1).only_enforce_if(has_multiple)
                model.add(span == 0).only_enforce_if(has_multiple.Not())

                gap = model.new_int_var(0, SLOTS_PER_DAY, f"gap_{group_id}_w{week}_d{day}")
                model.add(gap == span - count_on_day).only_enforce_if(has_multiple)
                model.add(gap == 0).only_enforce_if(has_multiple.Not())

                weighted = model.new_int_var(0, SLOTS_PER_DAY * gap_weight, f"wgap_{group_id}_w{week}_d{day}")
                model.add(weighted == gap * gap_weight)
                weighted_penalties.append(weighted)

    return weighted_penalties


def add_jours_presence_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    weeks: int,
    weight: int,
    enseignants: set[str],
    *,
    slot_bools: dict[tuple[str, int], cp_model.IntVar | int] | None = None,
) -> list[cp_model.LinearExprT]:
    """
    Pénalise chaque jour où un des `enseignants` vient, pour regrouper ses
    séances de la semaine sur le moins de jours possible.

    Retour de Marine Riguet (18/12/2026) : cinq séances par semaine réparties
    sur trois jours alors qu'elles tiendraient sur une. La règle « journée
    compacte » ne comptait que les trous dans une journée, pas les jours de
    présence. Le coût est de `weight` par jour de présence ; le minimum
    incompressible est une constante qui ne change pas le choix du solveur.
    """
    if weight <= 0 or not enseignants:
        return []
    par_enseignant: dict[str, list[SessionToPlace]] = {}
    for s in sessions:
        if s.id not in session_starts:
            continue
        for code in s.teacher_codes:
            if code in enseignants:
                par_enseignant.setdefault(code, []).append(s)
    jours = weeks * DAYS_PER_WEEK
    penalites: list[cp_model.LinearExprT] = []

    if slot_bools is not None:
        for code in sorted(par_enseignant):
            liste = par_enseignant[code]
            for j in range(jours):
                base = j * SLOTS_PER_DAY
                present = model.new_bool_var(f"presence_{code}_{j}")
                utile = False
                for s in liste:
                    for t0 in range(base, base + SLOTS_PER_DAY):
                        ind = slot_bools.get((s.id, t0))
                        if ind is None:
                            continue
                        if isinstance(ind, int):
                            if ind:
                                model.add(present == 1)
                                utile = True
                        else:
                            model.add(present >= ind)
                            utile = True
                if utile:
                    penalites.append(present * weight)
        return penalites

    ce_jour: dict[str, list[cp_model.IntVar]] = {}
    for liste in par_enseignant.values():
        for s in liste:
            if s.id in ce_jour:
                continue
            drapeaux = [model.new_bool_var(f"presjour_{s.id}_{j}") for j in range(jours)]
            model.add_exactly_one(drapeaux)
            debut = session_starts[s.id]
            for j, drapeau in enumerate(drapeaux):
                model.add(debut >= j * SLOTS_PER_DAY).only_enforce_if(drapeau)
                model.add(debut < (j + 1) * SLOTS_PER_DAY).only_enforce_if(drapeau)
            ce_jour[s.id] = drapeaux
    for code in sorted(par_enseignant):
        for j in range(jours):
            present = model.new_bool_var(f"presence_{code}_{j}")
            for s in par_enseignant[code]:
                model.add(present >= ce_jour[s.id][j])
            penalites.append(present * weight)
    return penalites


def add_avoid_zone_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    weight: int,
) -> list[cp_model.IntVar]:
    """
    Pénalise les "zones à éviter, dernier recours" (cahier des charges §2) :
    lundi 8h00-9h30 (laisser le temps aux étudiants non-locaux d'arriver) et
    vendredi 17h00-18h30 (partir tôt en fin de semaine). Pas interdit dans
    l'absolu, juste déconseillé -> pénalité molle plutôt que contrainte dure.
    """
    if weight <= 0:
        return []

    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    monday_first_slot = WeekDay.MONDAY.value * SLOTS_PER_DAY + TimeSlot.SLOT_08_0930.value
    friday_last_slot = WeekDay.FRIDAY.value * SLOTS_PER_DAY + TimeSlot.SLOT_17_1830.value

    penalties: list[cp_model.IntVar] = []
    for session in sessions:
        start = session_starts[session.id]
        slot_in_week = model.new_int_var(0, slots_per_week - 1, f"avoid_siw_{session.id}")
        model.add_modulo_equality(slot_in_week, start, slots_per_week)

        is_monday_early = model.new_bool_var(f"avoid_mon_{session.id}")
        model.add(slot_in_week == monday_first_slot).only_enforce_if(is_monday_early)
        model.add(slot_in_week != monday_first_slot).only_enforce_if(is_monday_early.Not())

        is_friday_late = model.new_bool_var(f"avoid_fri_{session.id}")
        model.add(slot_in_week == friday_last_slot).only_enforce_if(is_friday_late)
        model.add(slot_in_week != friday_last_slot).only_enforce_if(is_friday_late.Not())

        in_avoid_zone = model.new_bool_var(f"avoid_{session.id}")
        model.add_max_equality(in_avoid_zone, [is_monday_early, is_friday_late])

        pen = model.new_int_var(0, weight, f"avoid_pen_{session.id}")
        model.add(pen == weight).only_enforce_if(in_avoid_zone)
        model.add(pen == 0).only_enforce_if(in_avoid_zone.Not())
        penalties.append(pen)

    return penalties


def add_edge_slot_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    early_late_weight: int,
    late_afternoon_weight: int,
) -> list[cp_model.IntVar]:
    """
    Pénalité molle N'IMPORTE QUEL JOUR (contrairement à `add_avoid_zone_penalties`,
    limitée à lundi 8h/vendredi 17h) — retour utilisateur (07/08/2026, pour
    la 3e année) : "évitant au max les cours de 8h et de 17h [...] si on
    peut les faire finir à 15h30 c'est bien". Deux paliers :
    `early_late_weight` (8h-9h30 et 17h-18h30, préférence forte) et
    `late_afternoon_weight` (15h30-17h, préférence plus faible — objectif
    secondaire "si on peut"). L'appelant filtre déjà `sessions` à la
    population concernée (ex. `session.annee == "BUT3"`) : ne change rien
    pour les autres années.
    """
    if early_late_weight <= 0 and late_afternoon_weight <= 0:
        return []

    penalties: list[cp_model.IntVar] = []
    for session in sessions:
        start = session_starts[session.id]
        slot_in_day = model.new_int_var(0, SLOTS_PER_DAY - 1, f"edge_sid_{session.id}")
        model.add_modulo_equality(slot_in_day, start, SLOTS_PER_DAY)

        if early_late_weight > 0:
            is_early = model.new_bool_var(f"edge_early_{session.id}")
            model.add(slot_in_day == TimeSlot.SLOT_08_0930.value).only_enforce_if(is_early)
            model.add(slot_in_day != TimeSlot.SLOT_08_0930.value).only_enforce_if(is_early.Not())

            is_late = model.new_bool_var(f"edge_late_{session.id}")
            model.add(slot_in_day == TimeSlot.SLOT_17_1830.value).only_enforce_if(is_late)
            model.add(slot_in_day != TimeSlot.SLOT_17_1830.value).only_enforce_if(is_late.Not())

            in_edge = model.new_bool_var(f"edge_{session.id}")
            model.add_max_equality(in_edge, [is_early, is_late])

            pen = model.new_int_var(0, early_late_weight, f"edge_pen_{session.id}")
            model.add(pen == early_late_weight).only_enforce_if(in_edge)
            model.add(pen == 0).only_enforce_if(in_edge.Not())
            penalties.append(pen)

        if late_afternoon_weight > 0:
            is_late_afternoon = model.new_bool_var(f"edge_1530_{session.id}")
            model.add(slot_in_day == TimeSlot.SLOT_1530_17.value).only_enforce_if(is_late_afternoon)
            model.add(slot_in_day != TimeSlot.SLOT_1530_17.value).only_enforce_if(is_late_afternoon.Not())

            pen2 = model.new_int_var(0, late_afternoon_weight, f"edge_pen2_{session.id}")
            model.add(pen2 == late_afternoon_weight).only_enforce_if(is_late_afternoon)
            model.add(pen2 == 0).only_enforce_if(is_late_afternoon.Not())
            penalties.append(pen2)

    return penalties


def add_midday_fill_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    weight: int,
) -> list[cp_model.IntVar]:
    """
    Priorité de remplissage : les créneaux proches de la pause méridienne
    (11h-12h30 et 14h-15h30, juste avant/après la pause) sont préférés aux
    créneaux d'extrémité de journée (8h et 17h). Objectif molle demandée pour
    éviter d'étaler les cours vers les extrémités quand le centre est libre.

    Distance au centre par créneau : 08h=2, 09h30=1, 11h=0, 14h=0, 15h30=1, 17h=2.
    """
    if weight <= 0:
        return []

    # index slot -> distance (0 = adjacent à la pause, 2 = extrémité de journée)
    distance_table = [2, 1, 0, 0, 1, 2]
    max_distance = max(distance_table)

    penalties: list[cp_model.IntVar] = []
    for session in sessions:
        start = session_starts[session.id]
        slot_var = model.new_int_var(0, SLOTS_PER_DAY - 1, f"midday_slot_{session.id}")
        model.add_modulo_equality(slot_var, start, SLOTS_PER_DAY)

        distance = model.new_int_var(0, max_distance, f"midday_dist_{session.id}")
        model.add_element(slot_var, distance_table, distance)

        pen = model.new_int_var(0, max_distance * weight, f"midday_pen_{session.id}")
        model.add(pen == distance * weight)
        penalties.append(pen)

    return penalties


def _link_on_day(
    model: cp_model.CpModel,
    start: cp_model.IntVar,
    day_base: int,
    on_day: cp_model.IntVar,
    slot_var: cp_model.IntVar,
) -> None:
    """on_day <=> start in [day_base, day_base + SLOTS_PER_DAY - 1]."""
    day_end = day_base + SLOTS_PER_DAY - 1

    model.add(start >= day_base).only_enforce_if(on_day)
    model.add(start <= day_end).only_enforce_if(on_day)

    before = model.new_bool_var(f"before_{on_day.name}")
    after = model.new_bool_var(f"after_{on_day.name}")
    model.add(start <= day_base - 1).only_enforce_if(before)
    model.add(start >= day_end + 1).only_enforce_if(after)
    model.add_bool_or([before, after]).only_enforce_if(on_day.Not())

    model.add(slot_var == start - day_base).only_enforce_if(on_day)
    model.add(slot_var == 0).only_enforce_if(on_day.Not())


def add_teacher_monthly_clustering_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar] | None,
    availability: list[TeacherAvailability],
    calendar: AcademicCalendar,
    week_offset: int,
    weeks: int,
    weight: int,
    *,
    week_vars: dict[str, cp_model.IntVar] | None = None,
    week_indicator_fn=None,
) -> list[cp_model.LinearExprT]:
    """
    Regroupe les interventions d'un enseignant sur peu de semaines par mois
    civil — ex. ARA (ARA) : « regrouper ses cours sur une ou deux
    semaines successives par mois » (contrainte géographique), Justine Hussenet
    (JHU) : « condenser les interventions » (elle n'est plus basée à Troyes).

    Objectif MOU (arbitrage utilisateur du 10/08/2026, plutôt qu'une contrainte
    dure « max 2 semaines/mois » qui risquerait l'infaisabilité : ARA porte à
    lui seul les 34 TD de WRA507C). Deux termes pénalisés :

    1. le nombre de semaines du mois où l'enseignant intervient, au-delà de
       `monthly_cluster_max_weeks` — le cœur de la demande ;
    2. l'écart entre la première et la dernière de ces semaines, au-delà de
       `max_weeks - 1` — traduit le « successives » : deux semaines voisines
       coûtent moins que deux semaines écartées d'un mois.

    Le mois est celui du LUNDI de la semaine solveur, pour qu'une semaine à
    cheval sur deux mois compte dans un seul et même mois.

    `week_vars` : variables de SEMAINE déjà existantes (étage 2 du solveur
    décomposé, `assign_weeks`). Fournies, elles remplacent la division
    `créneau // 30` qu'il faudrait sinon reconstruire — et surtout elles
    permettent à cet objectif d'exister en mode `--decomposed`, où il était
    purement absent : mesuré sur le run `odd26`, ARA intervenait 15 semaines
    distinctes et JHU 14, alors que tous deux demandent 1 à 2 semaines par
    mois (soit ~10 au plus sur la période). Cf. docs/DATA.md §63.
    """
    if weight <= 0:
        return []

    wanted = {
        a.teacher_code: a.monthly_cluster_max_weeks
        for a in availability
        if a.monthly_cluster_max_weeks
    }
    if not wanted:
        return []

    weeks_by_month: dict[tuple[int, int], list[int]] = defaultdict(list)
    for rel in range(weeks):
        absolute = week_offset + rel
        if not (0 <= absolute < len(calendar.teaching_mondays)):
            continue
        monday = calendar.teaching_mondays[absolute]
        weeks_by_month[(monday.year, monday.month)].append(rel)

    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    max_week = max(0, weeks - 1)
    penalties: list[cp_model.LinearExprT] = []
    week_var_cache: dict[str, cp_model.IntVar] = {}

    def week_var(session_id: str) -> cp_model.IntVar:
        if week_vars is not None:
            return week_vars[session_id]
        cached = week_var_cache.get(session_id)
        if cached is None:
            cached = model.new_int_var(0, max_week, f"clwk_{session_id}")
            model.add_division_equality(cached, session_starts[session_id], slots_per_week)
            week_var_cache[session_id] = cached
        return cached

    for teacher_code, max_weeks in sorted(wanted.items()):
        teacher_sessions = [s for s in sessions if teacher_code in s.teacher_codes]
        if len(teacher_sessions) <= max_weeks:
            continue

        for (year, month), month_weeks in sorted(weeks_by_month.items()):
            if len(month_weeks) <= max_weeks:
                continue
            tag = f"{teacher_code}_{year}{month:02d}"
            used_items: list[tuple[int, cp_model.IntVar]] = []
            for rel in month_weeks:
                # `used` est seulement borné PAR LE BAS (used >= chaque
                # indicateur) : l'objectif le minimise, il vaut donc 0 dès
                # qu'aucune séance n'est dans la semaine. Pas besoin de la
                # réification complète, deux fois plus coûteuse.
                active_inds = []
                forced = False
                for session in teacher_sessions:
                    if week_indicator_fn is not None:
                        in_week = week_indicator_fn(session.id, rel)
                        if in_week is None:
                            continue
                        if isinstance(in_week, int):
                            if in_week:
                                forced = True
                            continue
                        active_inds.append(in_week)
                    else:
                        in_week = model.new_bool_var(f"clin_{tag}_{session.id}_w{rel}")
                        model.add(week_var(session.id) == rel).only_enforce_if(in_week)
                        model.add(week_var(session.id) != rel).only_enforce_if(in_week.Not())
                        active_inds.append(in_week)
                if not active_inds and not forced:
                    continue
                if forced:
                    used = model.new_constant(1)
                elif len(active_inds) == 1:
                    used = active_inds[0]
                else:
                    used = model.new_bool_var(f"clused_{tag}_w{rel}")
                    for ind in active_inds:
                        model.add(used >= ind)
                used_items.append((rel, used))

            if not used_items:
                continue
            used_vars = [u for _, u in used_items]
            if len(used_vars) > max_weeks:
                count = model.new_int_var(0, len(used_vars), f"clcount_{tag}")
                model.add(count == cp_model.LinearExpr.sum(used_vars))
                excess = model.new_int_var(0, len(used_vars) - max_weeks, f"clexcess_{tag}")
                model.add(excess >= count - max_weeks)
                penalties.append(excess * weight)

            # Terme "semaines successives" : écart entre la 1ère et la dernière
            # semaine utilisée du mois, au-delà de max_weeks-1. Pondéré plus
            # légèrement — c'est la nuance, pas la demande principale.
            rels = [r for r, _ in used_items]
            if len(rels) > 1 and (max(rels) - min(rels)) > max_weeks - 1:
                first = model.new_int_var(min(rels), max(rels), f"clfirst_{tag}")
                last = model.new_int_var(min(rels), max(rels), f"cllast_{tag}")
                for rel, used in used_items:
                    model.add(first <= rel).only_enforce_if(used)
                    model.add(last >= rel).only_enforce_if(used)
                span_excess = model.new_int_var(0, max(rels) - min(rels), f"clspan_{tag}")
                model.add(span_excess >= last - first - (max_weeks - 1))
                penalties.append(span_excess * max(1, weight // 4))

    return penalties


def add_course_teacher_order_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    rules: list[CourseTeacherOrderRule],
) -> list[cp_model.LinearExprT]:
    """
    Ordre SOUPLE entre les enseignants d'un même module — ex. WRA505C : « la
    progression impose de commencer essentiellement avec les créneaux d'Ariane
    Loizon au début de la ressource, pour basculer sur ceux d'AFR sur
    la fin » (34 TD partagés 17/17).

    Comparaison de la position MOYENNE des séances de chaque enseignant, par
    produit croisé pour éviter la division — même technique que
    `add_ordonnancement_constraints` en mode mou : `moyenne(A) < moyenne(B)`
    <=> `somme(A) * len(B) < somme(B) * len(A)`.

    Volontairement mou (arbitrage utilisateur du 10/08/2026) : une séparation
    stricte « tous les TD d'ALO avant le premier d'AFR » entrerait en conflit
    avec les indisponibilités propres d'AFR (mardi après-midi, jeudis après 17h)
    sur un module qui occupe la quasi-totalité du semestre.
    """
    penalties: list[cp_model.LinearExprT] = []

    for rule in rules:
        by_teacher: dict[str, list[str]] = defaultdict(list)
        for session in sessions:
            if session.course_code != rule.course_code or session.semestre != rule.semestre:
                continue
            for code in session.teacher_codes:
                if code in rule.teacher_order:
                    by_teacher[code].append(session.id)

        for earlier, later in zip(rule.teacher_order, rule.teacher_order[1:]):
            ids_a, ids_b = by_teacher.get(earlier, []), by_teacher.get(later, [])
            if not ids_a or not ids_b:
                continue
            lhs = cp_model.LinearExpr.sum([session_starts[i] for i in ids_a]) * len(ids_b)
            rhs = cp_model.LinearExpr.sum([session_starts[i] for i in ids_b]) * len(ids_a)
            safe = f"{rule.course_code}_{earlier}_{later}".replace("-", "_")
            vio = model.new_bool_var(f"tord_vio_{safe}")
            model.add(lhs < rhs).only_enforce_if(vio.Not())
            penalties.append(vio * rule.weight)

    return penalties


def _sessions_de_l_etape(sessions: list[SessionToPlace], semestre: str, etape) -> list[SessionToPlace]:
    """Les séances d'une étape de projet : le module, restreint à un type de
    séance et à des rangs (comptés par groupe, à partir de 1)."""
    choisies = [
        s for s in sessions
        if s.course_code == etape.course_code
        and (not semestre or s.semestre == semestre)
        and (not etape.session_type or s.session_type.value == etape.session_type)
    ]
    if etape.de is None and etape.a is None:
        return choisies
    par_groupe: dict[tuple[str, str], list[SessionToPlace]] = defaultdict(list)
    for s in choisies:
        par_groupe[(s.session_type.value, s.group_ids[0] if s.group_ids else "")].append(s)
    retenues: list[SessionToPlace] = []
    for lot in par_groupe.values():
        # Le rang se compte en séances de 1 h 30 : un bloc de 3 h (deux séances
        # fusionnées) occupe deux rangs et est retenu par son premier.
        rang = 1
        for s in sorted(lot, key=lambda x: (x.sequence_order, x.id)):
            if (etape.de is None or rang >= etape.de) and (etape.a is None or rang <= etape.a):
                retenues.append(s)
            rang += max(1, s.duration_slots)
    return retenues


def add_projet_modules_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    position_vars: dict[str, cp_model.IntVar],
    projets: list[ProjetModules],
    *,
    week_vars: dict[str, cp_model.IntVar] | None = None,
    weeks: int = 0,
    week_indicator_fn=None,
) -> list[cp_model.LinearExprT]:
    """
    Projets de modules (cf. `ProjetModules`), deux effets SOUPLES.

    1. Ordre : la position MOYENNE (créneau ou semaine selon `position_vars`)
       des séances d'une étape précède celle de l'étape suivante, par produit
       croisé comme `add_course_teacher_order_penalties`.
    2. Volume : si `jours_par_semaine` est posé et que `week_vars` est fourni
       (semaine de chaque séance), chaque cohorte ne dépasse pas
       `jours_par_semaine` journées pleines de créneaux sur les séances du
       projet pour une même semaine. Le CM compte pour tous les groupes de la
       cohorte. Les créneaux au-delà du plafond sont pénalisés.
    """
    penalties: list[cp_model.LinearExprT] = []
    for projet in projets:
        lots = [_sessions_de_l_etape(sessions, projet.semestre, e) for e in projet.etapes]
        lots = [[s for s in lot if s.id in position_vars] for lot in lots]
        for rang, (avant, apres) in enumerate(zip(lots, lots[1:])):
            if not avant or not apres:
                continue
            lhs = cp_model.LinearExpr.sum([position_vars[s.id] for s in avant]) * len(apres)
            rhs = cp_model.LinearExpr.sum([position_vars[s.id] for s in apres]) * len(avant)
            etiquette = f"{projet.id or projet.nom}_{rang}".replace("-", "_").replace(" ", "_")
            vio = model.new_bool_var(f"proj_ord_vio_{etiquette}")
            model.add(lhs < rhs).only_enforce_if(vio.Not())
            penalties.append(vio * projet.ordre_weight)

        if not projet.jours_par_semaine or not week_vars or weeks <= 0:
            continue
        du_projet = {s.id: s for lot in lots for s in lot if s.id in week_vars}
        par_cohorte: dict[tuple[str, str], list[SessionToPlace]] = defaultdict(list)
        for s in du_projet.values():
            par_cohorte[(s.semestre, s.parcours)].append(s)
        plafond = projet.jours_par_semaine * SLOTS_PER_DAY
        for (semestre, parcours), membres in par_cohorte.items():
            groupes = sorted({s.group_ids[0] for s in membres if s.session_type.value != "CM" and s.group_ids})
            communs = [s for s in membres if s.session_type.value == "CM" or not s.group_ids]
            for groupe in groupes or [""]:
                siens = communs + [s for s in membres if s.session_type.value != "CM" and s.group_ids and s.group_ids[0] == groupe]
                if sum(s.duration_slots for s in siens) <= plafond:
                    continue
                for semaine in range(weeks):
                    ind_vars = []
                    ind_coeffs = []
                    const_slots = 0
                    max_slots = 0
                    for s in siens:
                        dur = max(1, s.duration_slots)
                        if week_indicator_fn is not None:
                            dans = week_indicator_fn(s.id, semaine)
                            if dans is None:
                                continue
                            if isinstance(dans, int):
                                if dans:
                                    const_slots += dur
                                    max_slots += dur
                                continue
                            ind_vars.append(dans)
                            ind_coeffs.append(dur)
                            max_slots += dur
                        else:
                            dans = model.new_bool_var(f"proj_in_{projet.id}_{s.id}_{semaine}".replace("-", "_"))
                            model.add(week_vars[s.id] == semaine).only_enforce_if(dans)
                            model.add(week_vars[s.id] != semaine).only_enforce_if(dans.Not())
                            ind_vars.append(dans)
                            ind_coeffs.append(dur)
                            max_slots += dur
                    if max_slots <= plafond:
                        continue
                    total_expr = cp_model.LinearExpr.weighted_sum(ind_vars, ind_coeffs) + const_slots
                    exces = model.new_int_var(0, max_slots - plafond, f"proj_exc_{projet.id}_{parcours}_{groupe}_{semaine}".replace("-", "_"))
                    model.add(exces >= total_expr - plafond)
                    penalties.append(exces * projet.volume_weight)
    return penalties


def add_sae_supervisor_soft_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    supervisor_dates: dict[str, set],
    calendar: AcademicCalendar,
    week_offset: int,
    weeks: int,
    weight: int,
) -> list[cp_model.LinearExprT]:
    """
    Repli MOU de `enforce_sae_supervisor_availability=False` : pénalise (sans
    interdire) un cours classique placé pour un enseignant un jour où il
    encadre une SAE — retour utilisateur du 11/08/2026, à activer seulement
    si la version dure (`ingestion.constraints_loader.
    augment_teacher_availability_with_sae_supervision`) s'avère infaisable sur
    un cas réel, même patron de repli que `ordonnancement_hard=False`.

    Grain du jour (comme la version dure), pas du créneau : un enseignant qui
    encadre une SAE le matin reste considéré indisponible l'après-midi aussi
    (cohérent avec la sanctuarisation SAE par parcours, "pas de saupoudrage
    d'heures").
    """
    if weight <= 0 or not supervisor_dates:
        return []

    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    horizon = weeks * slots_per_week

    blocked_times_by_teacher: dict[str, set[int]] = {}
    for teacher, dates in supervisor_dates.items():
        times: set[int] = set()
        for d in dates:
            mapped = calendar.date_to_week_day(d)
            if mapped is None:
                continue
            abs_week, day = mapped
            rel = abs_week - week_offset
            if 0 <= rel < weeks:
                base = rel * slots_per_week + day * SLOTS_PER_DAY
                times.update(range(base, base + SLOTS_PER_DAY))
        if times:
            blocked_times_by_teacher[teacher] = times

    penalties: list[cp_model.LinearExprT] = []
    for session in sessions:
        if session.is_unplaced_sae:
            continue
        for teacher_code in session.teacher_codes:
            blocked_times = blocked_times_by_teacher.get(teacher_code)
            if not blocked_times:
                continue
            duration = max(1, session.duration_slots)
            start = session_starts[session.id]
            hits = sorted(t for t in blocked_times if 0 <= t < horizon)
            if not hits:
                continue
            # `hit` réifie "start tombe sur un créneau bloqué (compte tenu de
            # la durée)" — reforbid direct par créneau plutôt qu'une liste
            # d'autorisations sur tout l'horizon (bien moins coûteux à
            # construire, même sémantique : hit=False force start hors de
            # CHAQUE créneau bloqué, hit=True ne contraint rien mais coûte
            # `weight`, donc jamais choisi par le minimiseur sauf nécessité).
            hit = model.new_bool_var(f"saesup_hit_{session.id}_{teacher_code}")
            for t in hits:
                for k in range(duration):
                    candidate = t - k
                    if 0 <= candidate < horizon:
                        model.add(start != candidate).only_enforce_if(hit.Not())
            pen = model.new_int_var(0, weight, f"saesup_pen_{session.id}_{teacher_code}")
            model.add(pen == weight).only_enforce_if(hit)
            model.add(pen == 0).only_enforce_if(hit.Not())
            penalties.append(pen)

    return penalties


def add_cm_spread_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    groups: list,
    weeks: int,
    weight: int,
    threshold: int = 2,
) -> list[cp_model.IntVar]:
    """
    Pénalise, PAR PROMOTION et par jour, les créneaux de CM au-delà de
    `threshold` sur une même journée — retour utilisateur (27/08/2026, en
    regardant le run réel) : « pour les S1 c'est juste impossible ils ont des
    journées entières de CM, c'est trop chiant ». Une journée BUT1 vue en
    production : 6 CM d'affilée, 5 matières différentes, aucun TD/TP entre
    les deux.

    Molle, pas une interdiction : un cours peut légitimement avoir deux CM la
    même semaine sans qu'ils tombent forcément sur des jours différents (pas
    assez de jours disponibles certaines semaines très chargées) — le but
    est de DÉCOURAGER la concentration, pas de la rendre impossible et
    risquer de faire échouer une semaine par ailleurs correcte.

    Regroupé par PROMOTION (`group.kind == "promo"`), pas par groupe brut :
    c'est la promo entière qui vit un CM, la cohorte concernée est donc la
    promotion, jamais un TD/TP.
    """
    if weight <= 0:
        return []

    promo_ids = {g.id for g in groups if getattr(g, "kind", None) == "promo"}
    by_promo: dict[str, list[SessionToPlace]] = defaultdict(list)
    for s in sessions:
        if str(getattr(s.session_type, "value", s.session_type)) != "CM":
            continue
        for gid in s.group_ids:
            if gid in promo_ids:
                by_promo[gid].append(s)

    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    penalties: list[cp_model.IntVar] = []
    for promo_id, cm_sessions in by_promo.items():
        if len(cm_sessions) <= threshold:
            continue
        for week in range(weeks):
            for day in range(DAYS_PER_WEEK):
                day_base = week * slots_per_week + day * SLOTS_PER_DAY
                day_end = day_base + SLOTS_PER_DAY - 1
                on_day: list[cp_model.IntVar] = []
                for s in cm_sessions:
                    ind = model.new_bool_var(f"cmspread_{promo_id}_{s.id}_w{week}_d{day}")
                    start = session_starts[s.id]
                    model.add(start >= day_base).only_enforce_if(ind)
                    model.add(start <= day_end).only_enforce_if(ind)
                    before = model.new_bool_var(f"cmspread_bef_{promo_id}_{s.id}_w{week}_d{day}")
                    after = model.new_bool_var(f"cmspread_aft_{promo_id}_{s.id}_w{week}_d{day}")
                    model.add(start <= day_base - 1).only_enforce_if(before)
                    model.add(start >= day_end + 1).only_enforce_if(after)
                    model.add_bool_or([before, after]).only_enforce_if(ind.Not())
                    on_day.append(ind)

                count = model.new_int_var(0, len(on_day), f"cmspread_cnt_{promo_id}_w{week}_d{day}")
                model.add(count == sum(on_day))
                excess = model.new_int_var(0, len(on_day), f"cmspread_exc_{promo_id}_w{week}_d{day}")
                model.add_max_equality(excess, [0, count - threshold])
                pen = model.new_int_var(0, weight * len(on_day), f"cmspread_pen_{promo_id}_w{week}_d{day}")
                model.add(pen == excess * weight)
                penalties.append(pen)

    return penalties


def add_course_grouping_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    course_pairs: list[tuple[str, str]],
    weight: int,
) -> list[cp_model.IntVar]:
    """
    Pénalise, pour une paire de cours donnée et un groupe partagé, deux
    séances tombant sur des jours DIFFÉRENTS la même semaine — l'inverse
    de `add_cm_spread_penalties` : ici on encourage le REGROUPEMENT.

    Retour utilisateur (27/08/2026) : pour les alternants BUT3-DEV-FC, WRA507D
    et WSA501D devraient si possible former des journées complètes plutôt que
    d'étaler leurs séances — la présence à l'IUT de ces étudiants est limitée
    à quelques jours par mois, autant les remplir plutôt que les fragmenter.

    Suppose `session_starts` local à UNE semaine (`num_weeks == 1`, le cas
    d'une régénération ciblée) : le jour se lit directement par division
    entière du créneau, sans repasser par le numéro de semaine.

    `course_pairs` : liste de `(code_a, code_b)`. Seules les paires de
    séances qui partagent au moins un groupe brut sont comparées — sans quoi
    la pénalité comparerait des séances vécues par des étudiants différents.
    """
    if weight <= 0 or not course_pairs:
        return []

    penalties: list[cp_model.IntVar] = []
    for code_a, code_b in course_pairs:
        a_sessions = [s for s in sessions if s.course_code == code_a]
        b_sessions = [s for s in sessions if s.course_code == code_b]
        if not a_sessions or not b_sessions:
            continue
        for sa in a_sessions:
            for sb in b_sessions:
                if not (set(sa.group_ids) & set(sb.group_ids)):
                    continue
                day_a = model.new_int_var(0, DAYS_PER_WEEK - 1, f"grp_daya_{sa.id}_{sb.id}")
                day_b = model.new_int_var(0, DAYS_PER_WEEK - 1, f"grp_dayb_{sa.id}_{sb.id}")
                model.add_division_equality(day_a, session_starts[sa.id], SLOTS_PER_DAY)
                model.add_division_equality(day_b, session_starts[sb.id], SLOTS_PER_DAY)

                diff = model.new_bool_var(f"grp_diff_{sa.id}_{sb.id}")
                model.add(day_a != day_b).only_enforce_if(diff)
                model.add(day_a == day_b).only_enforce_if(diff.Not())

                pen = model.new_int_var(0, weight, f"grp_pen_{sa.id}_{sb.id}")
                model.add(pen == weight).only_enforce_if(diff)
                model.add(pen == 0).only_enforce_if(diff.Not())
                penalties.append(pen)

    return penalties


def add_journee_a_une_seance_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    weeks: int,
    weight: int,
    enseignants: set[str] | None = None,
    *,
    slot_bools: dict[tuple[str, int], cp_model.IntVar | int] | None = None,
) -> list[cp_model.LinearExpr]:
    """
    Pénalise chaque journée où un enseignant ne vient que pour un seul
    créneau d'1 h 30.

    Retour de relecture du semestre pair 2027 (01/12/2026) : un enseignant
    « vient plusieurs jours pour juste 1 h 30 », il faudrait « au minimum 3 h
    de séance sur une journée ». Une journée compte par ses créneaux, pas par
    ses séances : une séance double de 3 h n'est pas pénalisée.

    `enseignants` : les seuls concernés ; `None` : tous. Un enseignant dont
    toutes les séances du modèle tiennent en un créneau n'a pas d'autre
    choix : il est laissé de côté, c'est à la répartition par semaine de
    l'éviter.
    """
    if weight <= 0:
        return []
    par_enseignant: dict[str, list[SessionToPlace]] = {}
    for s in sessions:
        if s.id not in session_starts:
            continue
        for code in s.teacher_codes:
            if enseignants is None or code in enseignants:
                par_enseignant.setdefault(code, []).append(s)
    concernes = {
        code: liste for code, liste in par_enseignant.items()
        if sum(max(1, s.duration_slots) for s in liste) >= 2
    }
    if not concernes:
        return []

    jours = weeks * DAYS_PER_WEEK
    if slot_bools is not None:
        penalites: list[cp_model.LinearExpr] = []
        for code in sorted(concernes):
            liste = concernes[code]
            for j in range(jours):
                base = j * SLOTS_PER_DAY
                end = base + SLOTS_PER_DAY
                v_list = []
                c_list = []
                const_slots = 0
                has_dur1 = False
                max_slots = 0
                for s in liste:
                    dur = max(1, s.duration_slots)
                    s_vars = []
                    s_const = False
                    for t0 in range(base, end):
                        ind = slot_bools.get((s.id, t0))
                        if ind is None:
                            continue
                        if isinstance(ind, int):
                            if ind:
                                s_const = True
                        else:
                            s_vars.append(ind)
                    if s_const:
                        const_slots += dur
                        max_slots += dur
                    elif s_vars:
                        if dur == 1:
                            has_dur1 = True
                        max_slots += dur
                        for bv in s_vars:
                            v_list.append(bv)
                            c_list.append(dur)
                if const_slots >= 2 or max_slots == 0:
                    continue
                if const_slots == 0 and not has_dur1:
                    continue  # impossible d'obtenir exactement 1 créneau ce jour-là
                if not v_list:
                    if const_slots == 1:
                        penalites.append(model.new_int_var(weight, weight, f"seule_{code}_{j}"))
                    continue
                cren_lin = cp_model.LinearExpr.weighted_sum(v_list, c_list)
                if const_slots == 1:
                    # 1 créneau déjà posé : pas "seule" si au moins 1 autre arrive.
                    # Linéaire sans `only_enforce_if` : cren_lin >= 1 - absent et cren_lin <= max_lin * (1 - absent)
                    seule = model.new_bool_var(f"seule_{code}_{j}")
                    max_lin = max_slots - 1
                    model.add(cren_lin + seule >= 1)
                    model.add(cren_lin <= max_lin * (1 - seule))
                    penalites.append(seule * weight)
                    continue
                absent = model.new_bool_var(f"absent_{code}_{j}")
                plusieurs = model.new_bool_var(f"plusieurs_{code}_{j}")
                seule = model.new_bool_var(f"seule_{code}_{j}")
                model.add_exactly_one([absent, plusieurs, seule])
                m_up = min(SLOTS_PER_DAY, max_slots)
                model.add(cren_lin >= 2 * plusieurs + seule)
                model.add(cren_lin <= m_up * (1 - absent))
                model.add(cren_lin <= 1 + (m_up - 1) * plusieurs)
                penalites.append(seule * weight)
        return penalites

    # Le jour de chaque séance, une fois pour tous ses enseignants.
    ce_jour: dict[str, list[cp_model.IntVar]] = {}
    for liste in concernes.values():
        for s in liste:
            if s.id in ce_jour:
                continue
            drapeaux = [model.new_bool_var(f"jour_{s.id}_{j}") for j in range(jours)]
            model.add_exactly_one(drapeaux)
            debut = session_starts[s.id]
            for j, drapeau in enumerate(drapeaux):
                model.add(debut >= j * SLOTS_PER_DAY).only_enforce_if(drapeau)
                model.add(debut < (j + 1) * SLOTS_PER_DAY).only_enforce_if(drapeau)
            ce_jour[s.id] = drapeaux

    penalites = []
    for code in sorted(concernes):
        liste = concernes[code]
        for j in range(jours):
            creneaux = sum(max(1, s.duration_slots) * ce_jour[s.id][j] for s in liste)
            absent = model.new_bool_var(f"absent_{code}_{j}")
            plusieurs = model.new_bool_var(f"plusieurs_{code}_{j}")
            seule = model.new_bool_var(f"seule_{code}_{j}")
            model.add_exactly_one([absent, plusieurs, seule])
            model.add(creneaux == 0).only_enforce_if(absent)
            model.add(creneaux >= 2).only_enforce_if(plusieurs)
            penalites.append(seule * weight)
    return penalites


def add_journee_etiree_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    weeks: int,
    weight: int,
    enseignants: set[str] | None = None,
    exclus: set[str] | None = None,
    *,
    slot_bools: dict[tuple[str, int], cp_model.IntVar | int] | None = None,
) -> list[cp_model.LinearExpr]:
    """
    Pénalise les grands trous dans la journée d'un enseignant : chaque
    créneau vide au-delà du premier, entre son premier et son dernier cours.

    Retour de relecture du semestre pair 2027 (04/12/2026) : des journées
    « 8 h, 9 h 30 puis 17 h ». Un seul créneau vide ne coûte rien — c'est le
    prix normal d'un emploi du temps partagé, et le pénaliser pour tous fait
    passer les enseignants devant les trous des étudiants. Deux créneaux
    vides coûtent `weight`, trois le double, quatre le triple. La pause de
    midi ne compte pas : 11 h et 14 h sont voisins dans l'index.

    `enseignants` : les seuls concernés ; `None` : tous. `exclus` : ceux qui
    ont déjà une règle plus forte (« journée compacte »).
    """
    if weight <= 0:
        return []
    par_enseignant: dict[str, list[SessionToPlace]] = {}
    for s in sessions:
        if s.id not in session_starts:
            continue
        for code in s.teacher_codes:
            if (enseignants is None or code in enseignants) and code not in (exclus or ()):
                par_enseignant.setdefault(code, []).append(s)
    # Il faut deux séances pour qu'il y ait un trou entre elles.
    concernes = {code: liste for code, liste in par_enseignant.items() if len(liste) >= 2}
    if not concernes:
        return []

    jours = weeks * DAYS_PER_WEEK
    maxi = SLOTS_PER_DAY - 3  # le plus grand surplus : deux cours aux deux bouts
    if maxi <= 0:
        return []

    if slot_bools is not None:
        penalites: list[cp_model.LinearExpr] = []
        for code in sorted(concernes):
            liste = concernes[code]
            sids_dur = [(s.id, max(1, s.duration_slots)) for s in liste]
            for j in range(jours):
                day_base = j * SLOTS_PER_DAY
                res_occ = _day_slot_occupancy(
                    model, sids_dur, day_base, slot_bools, f"etocc_{code}_{j}",
                    min_holes_needed=2,
                )
                if res_occ is None:
                    continue
                occ, pconst = res_occ
                trous = _gap_terms_from_occ(model, occ, pconst, f"et_{code}_{j}")
                if len(trous) <= 1:
                    continue
                surplus = model.new_int_var(0, min(maxi, len(trous) - 1), f"etsurplus_{code}_{j}")
                model.add(surplus >= cp_model.LinearExpr.sum(trous) - 1)
                penalites.append(surplus * weight)
        return penalites

    # Le jour de chaque séance, une fois pour tous ses enseignants.
    ce_jour: dict[str, list[cp_model.IntVar]] = {}
    for liste in concernes.values():
        for s in liste:
            if s.id in ce_jour:
                continue
            drapeaux = [model.new_bool_var(f"etjour_{s.id}_{j}") for j in range(jours)]
            model.add_exactly_one(drapeaux)
            debut = session_starts[s.id]
            for j, drapeau in enumerate(drapeaux):
                model.add(debut >= j * SLOTS_PER_DAY).only_enforce_if(drapeau)
                model.add(debut < (j + 1) * SLOTS_PER_DAY).only_enforce_if(drapeau)
            ce_jour[s.id] = drapeaux

    penalites = []
    for code in sorted(concernes):
        liste = concernes[code]
        for j in range(jours):
            base = j * SLOTS_PER_DAY
            premier = model.new_int_var(0, SLOTS_PER_DAY - 1, f"etpremier_{code}_{j}")
            dernier = model.new_int_var(0, SLOTS_PER_DAY - 1, f"etdernier_{code}_{j}")
            for s in liste:
                debut = session_starts[s.id]
                ici = ce_jour[s.id][j]
                model.add(premier <= debut - base).only_enforce_if(ici)
                model.add(dernier >= debut - base + max(1, s.duration_slots) - 1).only_enforce_if(ici)
            occupes = sum(max(1, s.duration_slots) * ce_jour[s.id][j] for s in liste)
            # Créneaux vides = étendue - créneaux occupés ; le premier est gratuit.
            surplus = model.new_int_var(0, maxi, f"etsurplus_{code}_{j}")
            model.add(surplus >= dernier - premier + 1 - occupes - 1)
            penalites.append(surplus * weight)
    return penalites
