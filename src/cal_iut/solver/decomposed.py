"""Solveur décomposé : ordre pédagogique -> semaine -> jour/créneau.

Alternative à `TimetableSolver.solve()`/`solve_tiered()` pour les instances
larges où le modèle joint (~1400 séances × ~570 créneaux) devient peu fiable
en pratique (cf. docs/DATA.md §14 — variance de convergence observée sur le
run complet BUT1-S1, indépendante du budget de temps alloué). Casse le
problème en 3 étages de taille décroissante au lieu d'un seul CP-SAT joint :

1. Ordre pédagogique + ordonnancement : déjà porté par les données
   (`sequence_order`, `metadata["ordonnancement"]`), pas de calcul séparé.
2. Affectation SEMAINE (`assign_weeks`) : CP-SAT réduit, domaine ~n_weeks par
   séance (~19) au lieu de ~n_weeks*30 (~570) — un ordre de grandeur plus
   petit, où vivent naturellement le plafond horaire hebdomadaire et le
   lissage/front-load.
3. Placement jour/créneau PAR SEMAINE (`solve_week_detail`) : CP-SAT à pleine
   fidélité (mêmes règles que le modèle joint — NoOverlap cohortes/profs,
   PAC, calendrier, SAE, dispos enseignants, duo salle rare), mais sur un
   sous-ensemble ~15-20x plus petit (une semaine à la fois) donc largement
   dans la zone de confort de CP-SAT.

Contrepartie assumée : les arbitrages inter-semaines (ex. déplacer une séance
d'une semaine à l'autre pour mieux combler les trous) ne sont plus possibles
une fois l'étage 2 figé — gain de fiabilité et de vitesse contre un optimum
un peu moins global. cf. §14 pour le comparatif chiffré.
"""

from __future__ import annotations

import os
import re
import threading
import time
import warnings
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from ortools.sat.python import cp_model

from cal_iut.calendar.academic import AcademicCalendar
from cal_iut.ingestion.config_loader import (
    load_course_max_week_rules,
    load_course_min_week_rules,
    load_course_teacher_orders,
    load_projets_modules,
    load_session_date_windows,
    load_solver_scheduled_sae,
    load_weekly_cap_exceptions,
)
from cal_iut.ingestion.constraints_loader import (
    StudentPresence,
    allowed_week_days_for_parcours,
    augment_teacher_availability_with_sae_supervision,
)
from cal_iut.ingestion.planning_loader import (
    fc_rentree_first_week_by_parcours,
    load_mmi_planning_for_semestres,
    planning_event_blocked_slots_by_parcours,
    sae_group_labels_by_course,
    sae_supervisor_dates_by_teacher,
)
from cal_iut.models.entities import Group, SessionType, TeacherAvailability, TeacherDuo, WeeklyCapException
from cal_iut.models.session import SessionToPlace
from cal_iut.models.timetable import DAYS_PER_WEEK, SLOTS_PER_DAY, TimeSlot, WeekDay
from cal_iut.solver.constraints import (
    _valid_duration_starts,
    _week_parity,
    add_blocked_calendar_constraints,
    add_cohort_sequence_constraints,
    add_duo_synchronized_rare_room_constraints,
    add_duration_domain_constraints,
    add_pedagogical_sequence_constraints,
    add_planning_event_block_constraints,
    add_session_date_window_constraints,
    add_student_presence_constraints,
    add_teacher_availability_constraints,
    add_teacher_weekly_hour_cap_constraints,
    add_td_avant_tp_penalties,
    add_thursday_afternoon_pac_lock,
    add_tp_au_meme_niveau_constraints,
    cohort_sequence_pairs,
    duo_episode_pairs,
    duo_episode_pairs_by_room,
    paires_d_ordre_d_une_vue,
    paires_td_avant_tp_par_cohorte,
    sae_blocked_days_by_group,
    sae_blocked_days_by_parcours,
    seances_jumelles,
    td_par_parcours,
    triplets_tp_au_meme_niveau,
)
from cal_iut.solver.objectives import (
    add_avoid_zone_penalties,
    add_cm_spread_penalties,
    add_course_grouping_penalties,
    add_course_teacher_order_penalties,
    add_projet_modules_penalties,
    add_edge_slot_penalties,
    add_intra_day_gap_penalties,
    add_journee_a_une_seance_penalties,
    add_journee_etiree_penalties,
    add_jours_presence_penalties,
    add_midday_fill_penalties,
    add_sae_supervisor_soft_penalties,
    add_teacher_monthly_clustering_penalties,
)
from cal_iut.solver.resources import add_student_and_teacher_no_overlap, build_student_cohorts

if TYPE_CHECKING:
    from cal_iut.solver.journee_etudiant import Preferences

SLOTS_PER_WEEK = DAYS_PER_WEEK * SLOTS_PER_DAY

# Plafond horaire hebdomadaire réellement appliqué aux runs complets, et
# SOURCE UNIQUE pour le solveur comme pour le tableau de bord.
#
# Avoir eu deux valeurs différentes (22 dans `SolverConfig`, 23 ici) a coûté
# cher : les runs tournaient à 23 pendant que le contrôle `weekly_cap`
# vérifiait 22 et signalait des « violations » que personne ne savait
# expliquer. Une règle vérifiée à une valeur et appliquée à une autre n'est
# pas une règle.
#
# 23 créneaux = 34h30/semaine, au-dessus des 33h de la règle pédagogique.
# Justification chiffrée et arbitrage : cf. le commentaire détaillé sur
# `solve_decomposed(fi_cap_slots=...)`.
FI_WEEKLY_CAP_SLOTS = 23
FC_WEEKLY_CAP_SLOTS = 23

# Dernière semaine-index admise pour un parcours FI (non-FC) — retour
# utilisateur du 27/08/2026 : « les FI doivent finir leur semestre le 1er
# février, les FC eux ont jusqu'au 12 mars ». Semaine-index 18 = 25-29
# janvier 2027 (juste avant le 1er février), déjà la valeur par défaut de
# `cal-iut audit --fi-max-week` et de `scripts/solve_until_ok.py` — reprise
# ici comme unique source pour que `assign_weeks`, l'audit ET
# `_hard_constraint_context` (verrous manuels : glisser-déposer, suggestions,
# complétion) appliquent tous la MÊME borne, plutôt que trois « 18 » écrits
# à la main à trois endroits différents (même piège que celui documenté
# ci-dessus pour `FI_WEEKLY_CAP_SLOTS`).
FI_MAX_WEEK_DEFAULT = 18


POIDS_JOURNEE_COMPACTE = 150  # plus fort que les trous des groupes (100)
# Un TP placé dans la semaine avant le TD que la progression met devant lui :
# « en dernier recours » (règle du 01/12/2026). À 150 il valait un lundi 8 h
# ou un vendredi après-midi des préférences de la journée des étudiants, et
# cédait dès qu'un module serré mettait TD et TP la même semaine (mesuré le
# 03/12/2026 : 22 TP avant leur TD). Il doit coûter plus que tout confort
# d'horaire d'une cohorte sur la journée.
POIDS_TD_AVANT_TP = 600

@lru_cache(maxsize=4)
def _session_date_windows(config_dir: Path) -> tuple:
    """Fenêtres de dates par séance, mises en cache : `solve_week_detail` est
    appelé une fois par semaine (et en parallèle), relire le YAML à chaque fois
    ne servirait à rien."""
    return tuple(load_session_date_windows(config_dir))


@lru_cache(maxsize=1)
def _cours_avec_progression_declaree(root: Path) -> frozenset[tuple[str, str]]:
    """{(course_code, semestre)} pour les cours dont `progression.json`
    déclare `"definie": true` — jamais deviné, jamais un défaut permissif.

    Retour utilisateur (27/08/2026, Kyllian Bresson, sur un TD n°3 placé
    avant un TD n°1 du même cours) : « Mais des mélange de TD ce n'est pas
    une erreur ? [...] Pourquoi l'outil bloque ? ». Vérifié : pour WS105
    (et 6 autres cours sur les 8 concernés par les violations du run réel),
    `progression.json` porte `"definie": false, "seances": []` — le
    `sequence_order` de ses séances n'est alors qu'un numéro généré
    automatiquement à l'ingestion (`normalize.py::expand_course_to_sessions`,
    `_synthetic_sequence` quand `progression_defined` est faux), jamais un
    ordre de contenu déclaré par un enseignant. Bloquer TD n°3 avant TD n°1
    dans ce cas n'a donc aucune justification pédagogique — seul CM avant
    TD/TP (l'introduction du contenu avant sa pratique) reste une vraie
    contrainte structurelle, quel que soit `definie`."""
    import json

    # Même progression que l'ingestion : la copie livrée, corrigée par ce
    # qui a été récupéré depuis MMI Prévi (`ingestion/mmi_previ.py`).
    from cal_iut.ingestion import mmi_previ

    sources = mmi_previ.sources_en_vigueur(root)
    if sources is None:
        return frozenset()
    data = sources[1]
    return frozenset(
        (str(item.get("code_matiere")), str(item.get("semestre")))
        for item in data
        if isinstance(item, dict) and item.get("progression", {}).get("definie")
    )


# Passe large de l'étage 3 : délai sans aucune solution au bout duquel une
# semaine est rendue à la reprise à pleine puissance (cf. `ArretSansProgres`).
# Dix fois le temps mis par une semaine faisable pour sa première solution.
SANS_SOLUTION_PASSE_LARGE_S = 20.0
# Coût d'une séance changée de semaine quand l'étage 2 est relancé après des
# coupes : de l'ordre d'une semaine de retard CM/TD (60), pour qu'une relance
# ne déplace que ce que les coupes exigent.
POIDS_STABILITE_REPRISE = 40


def default_num_workers() -> int:
    """
    Parallélisme CP-SAT par défaut = nombre de processeurs logiques de la
    machine, au lieu du `8` codé en dur historiquement.

    Sur la machine de production actuelle (Ryzen 7 7800X3D, 8 cœurs / 16
    threads), ce `8` n'exploitait que la moitié du CPU disponible. CP-SAT
    n'utilise pas ses workers pour découper le problème mais pour faire tourner
    un PORTEFEUILLE de stratégies de recherche différentes en parallèle : en
    doubler le nombre double les chances qu'une stratégie chanceuse trouve
    rapidement une solution, sans changer le modèle ni le résultat attendu.

    Borné à 32 : au-delà, le portefeuille de stratégies distinctes de CP-SAT
    est épuisé et les workers supplémentaires se contentent de dupliquer.
    """
    return max(1, min(32, os.cpu_count() or 8))


def _split_cpu_budget(num_workers: int, n_weeks: int = 1_000_000) -> tuple[int, int]:
    """
    Répartit `num_workers` entre le nombre de SEMAINES résolues en parallèle et
    le nombre de workers CP-SAT accordés à chacune (cf. `solve_decomposed`).

    Chaque modèle hebdomadaire est petit (quelques centaines de séances) : le
    rendement de `num_search_workers` y sature vite, alors que les semaines
    sont, elles, parfaitement indépendantes. On privilégie donc la largeur :
    2 workers par semaine et autant de semaines simultanées que le budget le
    permet.

    Jusqu'au 01/12/2026 : 4 workers par semaine, et aucune semaine en parallèle
    sous 8 cœurs. Mesuré le 17/11/2026 puis le 01/12/2026 sur le semestre pair :
    une semaine calculée avec moins de workers rend un horaire de qualité
    équivalente, alors que le temps total, lui, se divise par le nombre de
    semaines menées de front. En dessous de 4 workers on ne parallélise pas.

    `n_weeks` (nombre RÉEL de semaines à résoudre dans cet appel précis, pas
    l'horizon total) évite un piège réel : calculer la répartition UNE FOIS sur
    l'horizon complet (ex. 24 semaines -> 4 en parallèle × 4 workers) et la
    réutiliser telle quelle pour les passes de rééquilibrage/retry — qui ne
    portent souvent que sur 1 ou 2 semaines en échec — revient à laisser 12
    threads sur 16 inactifs pendant que la semaine qui coince tourne à 4
    workers seulement. Bug réel observé le 10/08/2026 : un run complet a fini
    en `PARTIAL_WEEKS_FAILED:[12, 14]` alors qu'une résolution DE CES DEUX
    SEMAINES SEULES, à pleine puissance, aurait eu de bien meilleures chances
    (`assign_weeks`/l'étage 3 ont chacun leurs propres filets de secours, mais
    aucun n'avait jamais son plein budget CPU sur un retry ciblé). Concentrer
    tout le budget sur les quelques semaines réellement en jeu, plutôt que de
    répéter la répartition « horizon complet », corrige ce gâchis.
    """
    if num_workers < 4:
        return 1, max(1, num_workers)
    workers_per_week = 2
    parallelism = max(1, num_workers // workers_per_week)
    if n_weeks < parallelism:
        # Moins de semaines à traiter que de créneaux de parallélisme : redonne
        # tout le budget CPU disponible à ces quelques semaines plutôt que de
        # laisser des threads inactifs.
        parallelism = max(1, n_weeks)
        workers_per_week = max(1, num_workers // parallelism)
    return parallelism, workers_per_week


def _marge_enseignant(creneaux_disponibles: int, marge: int) -> int:
    """
    Marge laissée sous la disponibilité d'un enseignant pour une semaine
    (cf. `assign_weeks::physical_margin`), proportionnée à cette disponibilité.

    La marge fixe de 2 créneaux sert à laisser de la liberté d'entrelacement à
    un enseignant presque plein (20 séances pour 21 créneaux). Appliquée telle
    quelle à un vacataire qui ne vient qu'une demi-journée, elle lui retirait
    les deux tiers de son temps : JBA, disponible le vendredi après-midi
    (3 créneaux), ne pouvait recevoir qu'UNE séance par semaine, et ses 12 TD
    à finir avant une date rendaient toute la répartition impossible
    (`WEEK_ASSIGNMENT_INFEASIBLE` en 6 s, run du pair du 01/12/2026).

    Un créneau de marge par tranche de 5 créneaux disponibles, plafonné à la
    marge demandée : 0 jusqu'à 4 créneaux, 1 de 5 à 9, la marge entière à
    partir de 10 — donc rien ne change pour un enseignant présent deux jours
    ou plus.
    """
    return max(0, min(marge, creneaux_disponibles // 5))


def _teacher_available_slots_by_week(
    teacher_availability: list[TeacherAvailability] | None,
    weeks: int,
    calendar: AcademicCalendar | None,
    week_offset: int,
    no_thursday_pm: set[str] | None = None,
) -> dict[tuple[str, int], int]:
    """
    Créneaux DISPONIBLES par (enseignant, semaine) — utilisé pour plafonner
    dynamiquement l'étage 2 (`assign_weeks`) sous le vrai maximum atteignable
    pour cet enseignant CETTE semaine, pas seulement le plafond générique.

    Bug réel trouvé le 06/08/2026 : `assign_weeks` n'a jamais eu connaissance
    de `teacher_availability` (seule l'étage 3, `solve_week_detail`, la
    connaît) — après correction des indispos réelles de RHU (19-22 octobre)
    et KNG (2-6 novembre, semaine entière), l'étage 2 continuait d'assigner
    leurs séances à ces semaines-là sans le savoir, rendant l'étage 3
    structurellement incapable de les placer (`PARTIAL_WEEKS_FAILED`
    reproductible sur exactement ces semaines, 2 tentatives de suite).

    Complété le 08/08/2026 (mêmes symptômes, cause jumelle côté enseignant du
    plafond physique de cohorte, cf. `_physical_slots_by_week`) : deux sources
    d'indisponibilité manquaient encore et faisaient SUR-ESTIMER la capacité —
    (a) les jours fériés / fermetures du calendrier, (b) le jeudi après-midi
    réservé aux PAC pour un enseignant qui n'intervient QU'EN formation
    initiale, qui ne peut donc jamais y placer de séance. `no_thursday_pm`
    liste les enseignants pour lesquels ce retrait s'applique — `assign_weeks`
    appelle cette fonction DEUX fois, avec et sans, pour poser un plafond par
    cas plutôt qu'un test annuel approximatif (cf. le bug AHA du 25/08/2026).
    Exemple mesuré : JLE en semaine 8 était plafonné à 21 créneaux alors que
    son maximum réel était 18 — l'étage 2 lui en assignait 20, rendant la
    semaine PROUVÉE infaisable en 0s à l'étage 3.

    Complété le 10/08/2026, même cause jumelle, avec les LISTES BLANCHES
    (`allowed_slots` / `allowed_dates`, cf. `TeacherAvailability`) : sans elles
    l'étage 2 créditait VBU de 30 créneaux/semaine alors qu'il n'est là que
    lundi/mardi/mercredi (18), et MNI de 30 sur TOUTE l'année alors qu'il ne
    vient que 10 jours. Une liste blanche ne s'ajoute pas aux
    `forbidden_slots` : elle les remplace comme borne haute, d'où le calcul par
    intersection ci-dessous plutôt qu'un simple cumul de créneaux bloqués.

    Les règles de parité (`week_parity_rules`) sont comptées depuis le
    01/12/2026 : elles peuvent fermer une journée entière une semaine sur deux.
    """
    return {
        cle: len(ouverts)
        for cle, ouverts in _teacher_open_slots_by_week(
            teacher_availability, weeks, calendar, week_offset, no_thursday_pm
        ).items()
    }


def _teacher_open_slots_by_week(
    teacher_availability: list[TeacherAvailability] | None,
    weeks: int,
    calendar: AcademicCalendar | None,
    week_offset: int,
    no_thursday_pm: set[str] | None = None,
) -> dict[tuple[str, int], frozenset[tuple[int, int]]]:
    """Les créneaux (jour, créneau) ouverts par (enseignant, semaine) : le
    détail dont `_teacher_available_slots_by_week` ne rend que le compte.
    Nécessaire pour croiser la disponibilité d'un enseignant avec les jours
    fermés à SON PUBLIC (cf. `_CapaciteEnseignants`)."""
    result: dict[tuple[str, int], frozenset[tuple[int, int]]] = {}
    if not teacher_availability:
        return result
    no_thursday_pm = no_thursday_pm or set()
    all_slots = {(day, s) for day in range(DAYS_PER_WEEK) for s in range(SLOTS_PER_DAY)}

    for avail in teacher_availability:
        forbidden_dates = set((avail.metadata or {}).get("forbidden_dates") or [])
        allowed_slots = {tuple(pair) for pair in (avail.allowed_slots or [])}
        allowed_dates = set(avail.allowed_dates or [])
        # Indisponibilités à une date ET un horaire (`forbidden_date_slots`,
        # saisies à l'écran) : ignorées ici jusqu'au 01/12/2026. Un enseignant
        # indisponible les cinq jours d'une semaine par ce moyen gardait ses
        # 30 créneaux aux yeux de l'étage 2, qui lui donnait une séance :
        # semaine prouvée impossible à l'étage 3.
        creneaux_dates: dict[str, set[int]] = defaultdict(set)
        for regle in avail.forbidden_date_slots or []:
            creneaux_dates[regle.date].update(regle.slots)

        for w in range(weeks):
            open_slots = set(allowed_slots) if allowed_slots else set(all_slots)
            open_slots -= set(avail.forbidden_slots or [])
            if avail.teacher_code in no_thursday_pm:
                open_slots -= {(3, s) for s in (3, 4, 5)}

            # Indisponibilités une semaine sur deux : ignorées ici jusqu'au
            # 01/12/2026. Cas réel : 22 séances données à un enseignant une
            # semaine où son mercredi est fermé (21 créneaux), semaine prouvée
            # impossible à l'étage 3. Même lecture que
            # `add_teacher_availability_constraints`.
            if avail.week_parity_rules and calendar is not None:
                parite = _week_parity(calendar, week_offset, w, avail.parity_reference)
                for regle in avail.week_parity_rules:
                    if parite is not None and regle.parity == parite:
                        open_slots -= {(regle.day, s) for s in regle.slots}

            if calendar is not None:
                for day in range(DAYS_PER_WEEK):
                    d = calendar.week_day_to_date(week_offset + w, day)
                    closed = d is None or d in calendar.blocked_dates or d in calendar.holidays
                    if not closed and d is not None:
                        iso = d.isoformat()
                        closed = iso in forbidden_dates or (
                            bool(allowed_dates) and iso not in allowed_dates
                        )
                    if closed:
                        open_slots -= {(day, s) for s in range(SLOTS_PER_DAY)}
                    elif d is not None and creneaux_dates:
                        open_slots -= {(day, s) for s in creneaux_dates.get(d.isoformat(), ())}
            elif allowed_dates:
                # Sans calendrier on ne peut pas dater les semaines : une liste
                # blanche de DATES est alors inexploitable ici. On ne devine
                # pas — l'étage 3, lui, l'appliquera de toute façon.
                pass

            result[(avail.teacher_code, w)] = frozenset(open_slots)
    return result


def _physical_slots_by_week(
    parcours: str,
    weeks: int,
    calendar: AcademicCalendar | None,
    week_offset: int,
    sae_days: set[tuple[int, int]],
    presence_days: set[tuple[int, int]] | None,
    is_fc: bool,
    event_slots: set[tuple[int, int, int]] | None = None,
    plafond_jour_partage: int | None = None,
) -> list[int]:
    """
    `plafond_jour_partage` : créneaux de cours qu'un étudiant du parcours peut
    avoir un jour où la promotion est déjà prise en partie (`event_slots` :
    cours de l'autre groupe de semestres, événement). Ces jours-là ne restent
    ouverts que les créneaux qui n'y font pas dépasser ce nombre : les
    alternants suivent l'impair jusqu'à la mi-mars, et le pair remplissait
    leurs journées de 8 h à 18 h 30 autour de lui. `None` : tout créneau
    libre compte.

    Nombre de créneaux RÉELLEMENT enseignables par semaine pour ce parcours :
    jours ouvrables restants une fois retirés les jours fériés, les journées
    SAE sanctuarisées et — pour la FI seulement — le jeudi après-midi réservé
    aux PAC. Pour un parcours FC, seuls les jours de présence à l'IUT comptent.

    Sert de borne haute au plafond hebdomadaire de cohorte dans `assign_weeks`
    (cf. son usage) : sans elle, l'étage 2 pouvait remplir une semaine bien
    au-delà de ce que la semaine peut physiquement contenir, rendant l'étage 3
    prouvé infaisable sur cette semaine.
    """
    result: list[int] = []
    for w in range(weeks):
        if is_fc and presence_days is not None:
            days = {d for (wk, d) in presence_days if wk == w}
        else:
            days = set(range(DAYS_PER_WEEK))

        days -= {d for (wk, d) in sae_days if wk == w}

        if calendar is not None:
            days = {
                d
                for d in days
                if (dt := calendar.week_day_to_date(week_offset + w, d)) is not None
                and dt not in calendar.blocked_dates
                and dt not in calendar.holidays
            }

        ouverts = {(d, k) for d in days for k in range(SLOTS_PER_DAY)}
        # Jeudi après-midi (créneaux 3-4-5) réservé aux PAC pour la FI.
        if not is_fc:
            ouverts -= _JEUDI_APRES_MIDI
        # Créneaux pris par un événement du planning (rentrée, forum…) : le
        # 01/12/2026, sur les données réelles du pair, l'étage 2 remplissait
        # une cohorte à son plafond dans une semaine où un événement lui
        # retirait des créneaux, et l'étage 3 prouvait la semaine impossible.
        retires = 0
        if event_slots:
            pris = {(d, k) for (wk, d, k) in event_slots if wk == w} & ouverts
            ouverts -= pris
            if plafond_jour_partage is not None:
                for d in {d for d, _ in pris}:
                    libres = sum(1 for jour, _ in ouverts if jour == d)
                    deja = sum(1 for jour, _ in pris if jour == d)
                    retires += libres - min(libres, max(0, plafond_jour_partage - deja))
        result.append(len(ouverts) - retires)
    return result


_JEUDI_APRES_MIDI: frozenset[tuple[int, int]] = frozenset({(3, 3), (3, 4), (3, 5)})


def _evenements_du_parcours(
    planning_event_blocked: dict[str, set[tuple[int, int, int]]] | None, parcours: str
) -> set[tuple[int, int, int]]:
    """Créneaux d'événements qui touchent ce parcours : les siens et ceux de
    tout le monde (clé vide), comme `add_planning_event_block_constraints`."""
    if not planning_event_blocked:
        return set()
    return planning_event_blocked.get("", set()) | planning_event_blocked.get(parcours, set())


class _CapaciteEnseignants:
    """Ce qu'un enseignant peut réellement assurer dans une semaine POUR UN
    PUBLIC DONNÉ.

    Constat du 01/12/2026 sur les données réelles du semestre pair : une
    enseignante présente le seul vendredi après-midi (3 créneaux) recevait de
    l'étage 2 deux séances d'un groupe la semaine où ce groupe est en SAE le
    jeudi et le vendredi. L'étage 2 comptait ses 3 créneaux, l'étage 3
    prouvait la semaine impossible en 0 s et toute la semaine était perdue.
    Le plafond par enseignant ne regardait que SA disponibilité ; il faut la
    croiser avec les créneaux fermés au public de chaque séance (journées SAE
    du parcours ou du groupe, événements du planning, jeudi après-midi FI).

    Le rééquilibrage (`_rebalance_failed_weeks`) ne connaissait, lui, que le
    plafond nominal de l'enseignant : il déplaçait ses séances vers des
    semaines où il n'est pas là, d'où des cascades de semaines impossibles.
    Il interroge maintenant la même capacité, sans marge.
    """

    def __init__(
        self,
        teacher_availability: list[TeacherAvailability] | None,
        weeks: int,
        calendar: AcademicCalendar | None,
        week_offset: int,
        blocked_by_parcours: dict[str, set[tuple[int, int]]] | None = None,
        blocked_by_group: dict[str, set[tuple[int, int]]] | None = None,
        planning_event_blocked: dict[str, set[tuple[int, int, int]]] | None = None,
    ) -> None:
        self._ouverts = _teacher_open_slots_by_week(
            teacher_availability, weeks, calendar, week_offset, set()
        )
        self._calendar = calendar
        self._week_offset = week_offset
        self._defaut: dict[int, frozenset[tuple[int, int]]] = {}
        self._jours: dict[tuple[str, str, int], set[int]] = defaultdict(set)
        for parcours, days in (blocked_by_parcours or {}).items():
            for w, d in days:
                self._jours[("p", parcours, w)].add(d)
        for gid, days in (blocked_by_group or {}).items():
            for w, d in days:
                self._jours[("g", gid, w)].add(d)
        self._evenements: dict[tuple[str, int], set[tuple[int, int]]] = defaultdict(set)
        for parcours, slots in (planning_event_blocked or {}).items():
            for w, d, k in slots:
                self._evenements[(parcours, w)].add((d, k))
        self._cache: dict[tuple[str, tuple[str, ...], int], frozenset[tuple[int, int]]] = {}

    def ouverts(self, teacher_code: str, w: int) -> frozenset[tuple[int, int]]:
        """Créneaux où l'enseignant est là cette semaine (tous publics)."""
        connus = self._ouverts.get((teacher_code, w))
        if connus is not None:
            return connus
        if w not in self._defaut:
            libres = {(d, k) for d in range(DAYS_PER_WEEK) for k in range(SLOTS_PER_DAY)}
            if self._calendar is not None:
                for day in range(DAYS_PER_WEEK):
                    d = self._calendar.week_day_to_date(self._week_offset + w, day)
                    if d is None or d in self._calendar.blocked_dates or d in self._calendar.holidays:
                        libres -= {(day, k) for k in range(SLOTS_PER_DAY)}
            self._defaut[w] = frozenset(libres)
        return self._defaut[w]

    def fermeture(self, session: SessionToPlace, w: int) -> frozenset[tuple[int, int]]:
        """Créneaux de la semaine fermés à cette séance du fait de son public."""
        cle = (session.parcours, tuple(session.group_ids), w)
        connue = self._cache.get(cle)
        if connue is not None:
            return connue
        jours = set(self._jours.get(("p", session.parcours, w), ()))
        for gid in session.group_ids:
            jours |= self._jours.get(("g", gid, w), set())
        fermes = {(d, k) for d in jours for k in range(SLOTS_PER_DAY)}
        fermes |= self._evenements.get(("", w), set())
        fermes |= self._evenements.get((session.parcours, w), set())
        if "FC" not in session.parcours:
            fermes |= _JEUDI_APRES_MIDI
        resultat = frozenset(fermes)
        self._cache[cle] = resultat
        return resultat

    def reste(self, teacher_code: str, w: int, fermeture: frozenset[tuple[int, int]]) -> int:
        """Créneaux de l'enseignant encore ouverts à un public donné."""
        return len(self.ouverts(teacher_code, w) - fermeture)

    def positions(self, session: SessionToPlace, w: int) -> frozenset[int]:
        """Positions (jour × créneaux par jour + créneau) où la séance peut
        commencer cette semaine : tous ses enseignants présents, public libre."""
        libres: frozenset[tuple[int, int]] | None = None
        for code in session.teacher_codes:
            ouverts = self.ouverts(code, w)
            libres = ouverts if libres is None else libres & ouverts
        if libres is None:
            libres = self.ouverts("", w)
        libres = libres - self.fermeture(session, w)
        return frozenset(d * SLOTS_PER_DAY + k for d, k in libres)

    def debuts(self, ensemble: list[SessionToPlace], w: int) -> frozenset[int]:
        """Positions où des séances tenues AU MÊME INSTANT (un duo) peuvent
        commencer cette semaine : toutes leurs positions communes, sur toute
        leur durée, sans déborder sur la pause de midi ni sur le lendemain."""
        communes: frozenset[int] | None = None
        for s in ensemble:
            positions = self.positions(s, w)
            communes = positions if communes is None else communes & positions
        if not communes:
            return frozenset()
        duree = max(max(1, s.duration_slots) for s in ensemble)
        valides = _valid_duration_starts(duree)
        return frozenset(
            p for p in communes
            if p % SLOTS_PER_DAY in valides and all(p + i in communes for i in range(duree))
        )

    @staticmethod
    def blocs(debuts: frozenset[int] | set[int], duree: int) -> int:
        """Combien de blocs de `duree` créneaux tiennent sans se chevaucher en
        ne commençant qu'à ces positions (le plus tôt d'abord : optimal pour
        des blocs de même longueur)."""
        nombre, fin = 0, -1
        for p in sorted(debuts):
            if p > fin:
                nombre += 1
                fin = p + duree - 1
        return nombre

    def ordre_possible(self, avant: SessionToPlace, apres: SessionToPlace, w: int) -> bool:
        """`avant` peut-elle précéder `apres` si les deux tombent la semaine `w` ?

        Constat du 01/12/2026 (données réelles du pair) : un TD d'une
        enseignante présente le seul vendredi après-midi, suivi dans la
        progression d'un TP d'un enseignant absent le vendredi après-midi.
        Mis la même semaine par l'étage 2, qui ne connaît l'ordre qu'à la
        semaine près, ils sont impossibles à ordonner à l'étage 3 : six
        semaines entières perdues pour des paires de ce genre.

        Ne répond « non » que si c'est certain (aucun créneau de `apres`
        après le premier créneau de `avant`)."""
        a, b = self.positions(avant, w), self.positions(apres, w)
        if not a or not b:
            return True  # semaine fermée à l'une des deux : un autre plafond s'en charge
        return min(a) < max(b)

    def regles_d_ordre(
        self,
        sessions: list[SessionToPlace],
        groups: list[Group] | None,
        weeks: int,
    ) -> list[tuple[str, tuple[str, ...], int, int]]:
        """Ce que l'ordre des séances impose à la répartition par semaine.

        Rend des règles `(pivot, autres, semaine, k)` : « si `pivot` est dans
        cette semaine, au plus `k` des `autres` peuvent y être aussi ».

        L'étage 3 ordonne en dur les séances d'un même module qu'un même
        public suit, PARMI CELLES PRÉSENTES DANS LA SEMAINE
        (`paires_d_ordre_d_une_vue` : tout sauf TD → TP). Deux séances liées
        par la progression sont donc ordonnées dès qu'elles partagent une
        semaine, même si d'autres séances du module, placées ailleurs, les
        séparent. Cas réels du 01/12/2026 (enseignante présente le seul
        vendredi après-midi, trois créneaux) :

        - son TD puis un CM d'un collègue absent à ce moment-là : aucun
          créneau après le TD, k = 0 ;
        - en miroir, une séance qui ne peut avoir lieu que le lundi matin
          borne le nombre de séances qui la précèdent.

        Les séances suivantes occupent des créneaux distincts (un même public
        ne suit qu'une séance à la fois), tous après le premier créneau
        possible du pivot : `k` est le nombre de ces créneaux. C'est une
        condition nécessaire, jamais plus sévère que l'étage 3.
        """
        from cal_iut.solver.resources import build_student_cohorts

        cohortes = build_student_cohorts(groups) if groups else {}
        par_cours: dict[tuple[str, str], list[SessionToPlace]] = defaultdict(list)
        for s in sessions:
            if s.sequence_order is not None:
                par_cours[(s.course_code, s.semestre)].append(s)

        positions: dict[tuple[str, int], frozenset[int]] = {}

        def _positions(s: SessionToPlace, w: int) -> frozenset[int]:
            cle = (s.id, w)
            if cle not in positions:
                positions[cle] = self.positions(s, w)
            return positions[cle]

        regles: dict[tuple[str, tuple[str, ...], int], int] = {}

        def _noter(pivot: str, autres: list[str], w: int, k: int) -> None:
            cle = (pivot, tuple(sorted(autres)), w)
            regles[cle] = min(k, regles.get(cle, k))

        for cle_cours, seances in par_cours.items():
            vues = [[s for s in seances if ids.intersection(s.group_ids)] for ids in cohortes.values()]
            groupes_bruts = {gid for s in seances for gid in s.group_ids}
            vues += [[s for s in seances if gid in s.group_ids] for gid in groupes_bruts]
            deja_vues: set[tuple[str, ...]] = set()
            for visibles in vues:
                ordonnees = sorted(visibles, key=lambda s: (s.sequence_order or 0, s.id))
                signature = tuple(s.id for s in ordonnees)
                if len(ordonnees) < 2 or signature in deja_vues:
                    continue
                deja_vues.add(signature)

                # Ce que l'étage 3 impose à ce public : les paires de la
                # progression (cf. `paires_d_ordre_d_une_vue`) et tout ce
                # qui s'en déduit de proche en proche.
                suivantes_de: dict[str, set[str]] = defaultdict(set)
                for avant, apres in paires_d_ordre_d_une_vue(ordonnees):
                    suivantes_de[avant.id].add(apres.id)
                for s in reversed(ordonnees):  # l'ordre va toujours vers la fin
                    for sid in tuple(suivantes_de[s.id]):
                        suivantes_de[s.id] |= suivantes_de[sid]
                if not any(suivantes_de.values()):
                    continue
                precedentes_de: dict[str, set[str]] = defaultdict(set)
                for sid, apres_ids in suivantes_de.items():
                    for apres_id in apres_ids:
                        precedentes_de[apres_id].add(sid)

                for w in range(weeks):
                    ouvertes = {s.id: _positions(s, w) for s in ordonnees}
                    for pivot in ordonnees:
                        p_pivot = ouvertes[pivot.id]
                        if not p_pivot:
                            continue  # semaine fermée au pivot : un autre plafond s'en charge
                        # Les suivantes : toutes après le premier créneau du pivot.
                        premier = min(p_pivot)
                        suivantes = sorted(sid for sid in suivantes_de[pivot.id] if ouvertes[sid])
                        libres: set[int] = set()
                        for sid in suivantes:
                            apres_pivot = {x for x in ouvertes[sid] if x > premier}
                            if not apres_pivot:
                                _noter(pivot.id, [sid], w, 0)
                            libres |= apres_pivot
                        if len(libres) < len(suivantes):
                            _noter(pivot.id, suivantes, w, len(libres))
                        # Les précédentes : toutes avant le dernier créneau du pivot.
                        dernier = max(p_pivot)
                        precedentes = sorted(sid for sid in precedentes_de[pivot.id] if ouvertes[sid])
                        libres = set()
                        for sid in precedentes:
                            libres |= {x for x in ouvertes[sid] if x < dernier}
                        if len(libres) < len(precedentes):
                            _noter(pivot.id, precedentes, w, len(libres))
        return sorted((pivot, autres, w, k) for (pivot, autres, w), k in regles.items())

    def accepte(self, session: SessionToPlace, w: int, deja: list[SessionToPlace]) -> bool:
        """La séance tient-elle encore dans la semaine `w`, vu les séances
        `deja` présentes ? Capacité exacte, sans marge : sert au rééquilibrage."""
        if session.is_unplaced_sae:
            return True
        duree = max(1, session.duration_slots)
        fermeture = self.fermeture(session, w)
        for code in session.teacher_codes:
            total = meme_public = 0
            for autre in deja:
                if autre.id == session.id or code not in autre.teacher_codes:
                    continue
                d = max(1, autre.duration_slots)
                total += d
                if not autre.is_unplaced_sae and self.fermeture(autre, w) == fermeture:
                    meme_public += d
            if total + duree > len(self.ouverts(code, w)):
                return False
            if meme_public + duree > self.reste(code, w, fermeture):
                return False
        return True


# Séances d'un même module par semaine pour un même étudiant (cf.
# `assign_weeks::module_pace_cap`).
RYTHME_MODULE_PAR_SEMAINE = 4


@dataclass
class WeekAssignmentResult:
    status: str
    week_by_session: dict[str, int] = field(default_factory=dict)
    # Valeur de l'objectif de la répartition et part due au lissage de la
    # charge : pour comparer deux runs sans deviner.
    objectif: int = 0
    cout_lissage: int = 0
    objectif_par_famille: dict[str, int] = field(default_factory=dict)
    # Débuts des alternants tenus en dur, et ceux qui ne sont qu'une
    # préférence faute de place (cf. `assign_weeks::debut_alternants`).
    debuts_tenus: dict[str, int] = field(default_factory=dict)
    debuts_souples: dict[str, int] = field(default_factory=dict)


def weekly_cap_exceptions_by_parcours_week(
    exceptions: list[WeeklyCapException],
    calendar: AcademicCalendar,
    week_offset: int,
) -> dict[tuple[str, int], int]:
    """
    Résout les dérogations `WeeklyCapException` (semaine civile réelle,
    `week_monday`) en bornes (parcours, semaine-index SOLVEUR) -> plafond,
    consommées par `assign_weeks`/`_rebalance_failed_weeks::cap_exceptions`.
    Cf. `WeeklyCapException` pour le contexte complet et docs/DATA.md §62.
    """
    resolved: dict[tuple[str, int], int] = {}
    for exc in exceptions:
        try:
            monday = date.fromisoformat(exc.week_monday)
        except ValueError:
            continue
        # `_any` : une dérogation reste valide même si son lundi précis
        # tombe un jour férié isolé — seule la semaine compte ici, pas le
        # jour exact (contrairement au blocage SAE au grain du jour).
        mapped = calendar.date_to_week_day_any(monday)
        if mapped is None:
            continue
        abs_week, _ = mapped
        rel = abs_week - week_offset
        if rel < 0:
            continue
        resolved[(exc.parcours, rel)] = exc.cap
    return resolved


def assign_weeks(
    sessions: list[SessionToPlace],
    groups: list[Group],
    weeks: int,
    *,
    duos: list[TeacherDuo] | None = None,
    blocked_by_parcours: dict[str, set[tuple[int, int]]] | None = None,
    # SAE propre à UN groupe seulement (ex. WS502D, groupe TD AB) — cf. la
    # section "SAE (granularité GROUPE)" plus bas pour le bug que ce
    # paramètre corrige.
    blocked_by_group: dict[str, set[tuple[int, int]]] | None = None,
    # Créneaux pris par un événement du planning, par parcours (clé vide =
    # tout le monde) : retirés de la capacité des cohortes et des enseignants.
    planning_event_blocked: dict[str, set[tuple[int, int, int]]] | None = None,
    student_presences: list[StudentPresence] | None = None,
    teacher_availability: list[TeacherAvailability] | None = None,
    calendar: AcademicCalendar | None = None,
    week_offset: int = 0,
    # Relevé 22 -> 23 GLOBALEMENT le 14/08/2026 puis REVENU à 22 le même
    # jour, infirmé par les faits (run réel : 61 paires cohorte/semaine
    # poussées à la nouvelle limite au lieu de 14, fiabilité globale
    # dégradée) — remplacé par `cap_exceptions`, une dérogation CIBLÉE
    # (parcours + semaine civile précise) ci-dessous. Cf. docs/DATA.md §62.
    fi_cap_slots: int = 22,
    fc_cap_slots: int = 23,
    # Dérogation ciblée au plafond hebdomadaire (14/08/2026) — RELÈVE le
    # plafond `fi_cap_slots`/`fc_cap_slots` UNIQUEMENT pour les (parcours,
    # semaine-index) listés ici, jamais la valeur par défaut globale (cf.
    # commentaire ci-dessus). Clé = (parcours, semaine-index solveur),
    # valeur = plafond à utiliser CETTE semaine-là pour CE parcours.
    # Alimenté depuis `course_scheduling_rules.yaml::weekly_cap_exceptions`
    # (`WeeklyCapException`), résolu par `weekly_cap_exceptions_by_parcours_week`.
    cap_exceptions: dict[tuple[str, int], int] | None = None,
    # Confirmé par Kyllian Bresson (05/08/2026) : pas de plafond bas jugé
    # nécessaire pédagogiquement, mais 40h/semaine "devant étudiant" comme
    # garde-fou si un plafond doit exister quand même — 26 créneaux de 1h30
    # (39h, sous la barre des 40h) plutôt que les 20 (30h) précédents, qui
    # n'avaient jamais été confirmés. Remplace aussi la valeur incohérente
    # (14, 21h) que `solve_decomposed` imposait en pratique sur les runs
    # réels — source unique désormais.
    teacher_weekly_cap_slots: int = 26,
    spread_weight: int = 2,
    # Relevé 400 -> 2500 le 12/08/2026 puis REVENU à 400 le 13/08/2026,
    # infirmé par les faits : run réel relancé après le relevé, toujours
    # 16/89 relations d'ordonnancement non respectées — EXACTEMENT le même
    # total qu'avant, aucun effet mesurable (l'hypothèse de grandeur
    # relative face à `spread_weight` ne s'est pas vérifiée en pratique,
    # probablement parce que l'étage 2 est de toute façon limité par son
    # budget de recherche, 180s, pas par ce poids précis). En prime, ce run
    # a aussi régressé en fiabilité globale (3 semaines en échec au lieu de
    # 0) — sans certitude que ce soit CE changement plutôt que la variance
    # CP-SAT habituelle, mais sans bénéfice prouvé à contrebalancer, autant
    # revenir à la valeur d'origine. Reste une pénalité MOLLE par
    # construction, jamais une garantie (cf. docs/DATA.md §60.3,
    # `_rule_checks::ordonnancement`) — seul le mode paliers (`solve_tiered`)
    # offre un vrai minimum verrouillé, écarté pour l'instance complète
    # (fiabilité insuffisante à cette échelle, cf. §14).
    ordonnancement_weight: int = 400,
    # Ordre pédagogique inter-granularités (CM promo <-> TD/TP sous-groupe),
    # cf. `constraints.py::cohort_sequence_pairs`. Pénalité PAR SEMAINE de
    # retard, appliquée à ~800 paires sur le run complet : à 60, un CM placé
    # une semaine trop tard pèse déjà plus qu'une relation d'ordonnancement
    # inter-matières entière (400 en tout-ou-rien sur ~90 relations), ce qui
    # correspond à la priorité annoncée par l'utilisateur (25/08/2026 :
    # « l'ordonnancement n'est pas bon »). 0 = désactivé.
    cohort_order_weight: int = 60,
    # Poids, par semaine d'écart, entre deux séances jumelles de groupes
    # frères (TP d'un même TD, TD d'un même parcours). 0 = désactivé.
    sibling_sync_weight: int = 60,
    # Poids, par semaine d'avance, d'un TP placé avant le TD que la
    # progression met devant lui. 0 = désactivé.
    td_before_tp_weight: int = 120,
    # Tous les groupes de TP en sont au même point quand un TD a lieu (dur).
    tp_level_hard: bool = True,
    # Ordre vu par l'étudiant en DUR entre semaines (sinon pénalité graduée
    # `cohort_order_weight`). Possible depuis que les TP peuvent prendre de
    # l'avance sur les TD : il ne reste que « une séance attend ce qui la
    # précède ».
    cohort_order_hard: bool = True,
    # Critère STRICT de l'ordonnancement inter-matières (« A fini avant que B
    # commence », par cohorte) : pénalité PAR SEMAINE de chevauchement, en
    # complément — pas en remplacement — du critère "moyenne" à
    # `ordonnancement_weight`. Volontairement plus modeste que ce dernier :
    # ~90 couples (relation, cohorte) × un chevauchement initial de 10 à 19
    # semaines, à 400 le terme écraserait tous les autres objectifs (lissage
    # compris) et déstabiliserait l'étage 2 exactement comme le relevé de
    # poids infirmé du 12/08/2026. 0 = désactivé (critère "moyenne" seul,
    # comportement d'avant le 25/08/2026).
    strict_ordonnancement_weight: int = 50,
    # Regroupement mensuel des interventions (ARA, JHU) — même valeur que
    # `SolverConfig.teacher_clustering_weight`, l'objectif étant strictement le
    # même que celui du modèle joint. 0 = désactivé.
    teacher_clustering_weight: int = 120,
    # Inconfort d'une semaine trop pleine — ESSAYÉ ET INFIRMÉ le 26/08/2026,
    # gardé désactivé et configurable pour ne pas avoir à le réécrire si
    # l'hypothèse revient. Mesuré sur 3 graines par configuration (et non sur
    # un tirage unique, la variance entre graines étant de 3 à 6 semaines en
    # échec à configuration identique) :
    #
    #     sans inconfort : 4,7 semaines KO en moyenne  (pic 257 séances)
    #     poids 40       : 6,3                          (pic 246)
    #     poids 120      : 6,0                          (pic 238)
    #
    # Le mécanisme fait pourtant ce qu'on lui demande — le pic de charge baisse
    # nettement. Mais les semaines presque vides le sont pour de BONNES raisons
    # (SAE sanctuarisées, vacances) : y pousser de la charge crée de nouvelles
    # semaines infaisables au lieu d'en soulager. Étaler n'est pas le remède.
    comfort_margin: int = 3,
    comfort_weight: int = 0,
    # Charge d'un étudiant lissée d'une semaine à l'autre : chaque semaine
    # entièrement ouverte vise la part du semestre que sa capacité représente.
    # Un créneau sous cette cible ou au-dessus (tolérance déduite) coûte ce
    # poids, réparti entre les cohortes du parcours ; le double sous la moitié
    # de la cible. 0 = désactivé. Vient EN PLUS de la semaine visée par chaque
    # séance (`semaine_visee`), qui fait l'essentiel du lissage. Mesuré sur le
    # semestre pair réel (02/12/2026, 3 graines, 4 cœurs) : charge d'un BUT1
    # entre 13 et 20 créneaux sur les semaines ouvertes (2 à 21 avant), même
    # durée, aucune semaine sans solution. Compté par cohorte et sans la
    # semaine visée par capacité, ce terme triplait le chevauchement entre
    # modules à ordonner : ne pas le renforcer sans mesurer.
    charge_lissee_weight: int = 40,
    charge_lissee_tolerance: int = 2,
    eval_clustering_weight: int = 30,
    time_limit_seconds: float = 180,
    num_workers: int | None = None,
    random_seed: int = 2027,
    # Horizon étendu réservé aux alternants (retour utilisateur, 06/08/2026 :
    # "que les parcours alternance" — pas un allongement global) : quand
    # fourni et < max_week, les séances des parcours FC (DEV-FC/CREACOM-FC)
    # peuvent utiliser tout l'horizon `weeks`, les autres restent bornées à
    # `fi_max_week` (compris) — jamais l'inverse, un cours FI ne doit jamais
    # glisser dans la marge ouverte pour les FC. Calibré sur le calendrier
    # RÉEL de présence IUT des alternants (`contraintes/
    # 03_calendrier_alternance_officiel.json`) : BUT3-DEV-FC/CREACOM-FC S5
    # n'ont que 8 semaines de présence dans l'horizon standard (19 semaines,
    # jusqu'au 25/01/2027) contre 10 si étendu à 24 semaines (jusqu'au
    # 08/03/2027, juste avant leur SAE601 du 30/03) — 27 créneaux/semaine
    # nécessaires (90% de la capacité) contre 21,6 (72%) étendu. Cf.
    # docs/DATA.md §33.
    fi_max_week: int | None = None,
    # Première semaine de cours des étudiants en formation initiale (cf.
    # `solver/premiere_semaine.py`). 1 : la semaine 0 est une semaine d'accueil.
    fi_min_week: int = 1,
    # Semaine RELATIVE minimale par parcours FC (rentrée exacte, cf.
    # `fc_rentree_first_week_by_parcours`) — bug réel du 11/08/2026 : sans
    # cette borne, l'étage 2 peut assigner une semaine ENTIÈREMENT antérieure
    # à la rentrée d'un parcours FC (ex. BUT2-CREACOM-FC en semaine 0, alors
    # que sa rentrée n'est que le 14/09) ; l'étage 3 prouve alors
    # l'infaisabilité en 0s (les 30 créneaux de la semaine sont tous bloqués
    # par `planning_event_blocked_local` pour ce parcours). Cf. docs/DATA.md
    # §58.
    fc_min_week: dict[str, int] | None = None,
    # Marge laissée SOUS la capacité physique réelle d'une semaine (cohorte
    # ET enseignant) — cf. `_physical_slots_by_week`. Remplir une semaine
    # jusqu'au dernier créneau disponible rend l'étage 3 prouvé infaisable
    # dès qu'il doit en plus entrelacer plusieurs cohortes et enseignants
    # sur les mêmes créneaux : constaté le 07/08/2026 sur les semaines 3 et
    # 8 (aucune ressource individuellement saturée — BUT1 22/27, JLE 20/21 —
    # mais aucune combinaison valide). 2 créneaux de marge suffisent, et le
    # volume total reste largement plaçable (vérifié : la cohorte la plus
    # tendue, BUT3-CREACOM-FC, garde +10 créneaux de marge cumulée).
    physical_margin: int = 2,
    # Combinaisons (semaine, séances) PROUVÉES infaisables par l'étage 3 lors
    # d'une passe précédente — cf. `solve_decomposed` et le commentaire sur les
    # coupes plus bas.
    forbidden_combinations: list[tuple[int, list[str]]] | None = None,
    # Reprise (01/12/2026) : la répartition précédente sert de point de
    # départ, et chaque séance changée de semaine coûte `poids_stabilite`.
    # Mesuré sur les données réelles du pair : repartie de zéro, une relance
    # prenait ses 180 s entières (la solution s'améliore encore à la limite)
    # et changeait une vingtaine de semaines, toutes à recalculer à l'étage 3.
    depart: dict[str, int] | None = None,
    poids_stabilite: int = 0,
    # Rythme d'un module : viser au plus tant de séances d'un même module par
    # semaine pour un même étudiant. 0 = pas de rythme visé. Mesuré le 01/12/2026
    # sur les données réelles : sans plafond, la répartition donnait à un
    # étudiant 10 des 14 séances d'un module la même semaine (17 sur 32 pour
    # un autre), et ces semaines-là étaient impossibles ou très longues à
    # résoudre : huit séances d'un module à faire dans l'ordre, plus les CM de
    # promo des autres modules, ne s'entrelacent plus. Un module trop court
    # pour ce rythme (semestre raccourci, alternance) garde un plafond à sa
    # mesure : séances / semaines ouvertes, plus une.
    module_pace_cap: int = RYTHME_MODULE_PAR_SEMAINE,
    # Coût de chaque séance au-delà de ce rythme. Une préférence forte et non
    # un interdit : mesuré le 01/12/2026, un plafond strict à 4 rend la
    # répartition réelle impossible (modules comprimés par leurs dates).
    module_pace_weight: int = 150,
    # Semaine à partir de laquelle chaque parcours en alternance peut avoir
    # cours (cf. `solver/debut_alternants.py`) : le pair ne se glisse pas
    # autour des cours de l'impair. Dure pour un parcours dont toutes les
    # séances tiennent dans les semaines qui restent ; sinon, ou si
    # `debut_alternants_dur` est faux, chaque séance placée avant coûte
    # `debut_alternants_weight`.
    debut_alternants: dict[str, int] | None = None,
    debut_alternants_dur: bool = True,
    debut_alternants_weight: int = 400,
) -> WeekAssignmentResult:
    """Étage 2 : une semaine par séance (domaine ~n_weeks, pas ~n_weeks*30)."""
    model = cp_model.CpModel()
    max_week = max(0, weeks - 1)
    if not sessions:
        return WeekAssignmentResult(status="OPTIMAL", week_by_session={})

    session_index = {s.id: s for s in sessions}
    dom_weeks: dict[str, set[int]] = {s.id: set(range(weeks)) for s in sessions}

    # `LinearExpr` et non `IntVar` : certaines pénalités sont pondérées
    # directement (`var * poids`) au lieu de passer par une variable
    # intermédiaire — moins de variables pour le même modèle.
    objective_terms: list[cp_model.LinearExpr] = []

    if fi_max_week is not None and fi_max_week < max_week:
        for s in sessions:
            if "FC" not in s.parcours:
                dom_weeks[s.id] = {w for w in dom_weeks[s.id] if w <= fi_max_week}

    # Semaines permises à chaque séance par les règles de son module (début,
    # fin, période) : la semaine visée se calcule dans cet intervalle, cf.
    # `semaine_visee`.
    bornes: dict[str, tuple[int, int]] = {}

    def _borner(sid: str, debut: int = 0, fin: int = max_week) -> None:
        d, f = bornes.get(sid, (0, max_week))
        bornes[sid] = (max(d, debut), min(f, fin))

    # -- Première semaine de cours des étudiants en formation initiale --
    # Même règle que `constraints.py::add_s1_integration_week_lock`, au grain
    # de la semaine. La valeur vient de `solver/premiere_semaine.py`.
    fi_min_week = min(max(0, fi_min_week), max_week)
    if fi_min_week > 0:
        for s in sessions:
            if "FC" not in s.parcours:
                dom_weeks[s.id] = {w for w in dom_weeks[s.id] if w >= fi_min_week}

    # -- Rentrée exacte des parcours FC : aucune semaine ENTIÈREMENT
    # antérieure (cf. docstring de `fc_min_week` ci-dessus et
    # `fc_rentree_first_week_by_parcours`) --
    if fc_min_week:
        for s in sessions:
            min_w = fc_min_week.get(s.parcours)
            if min_w is not None and min_w > 0:
                lim = min(min_w, max_week)
                dom_weeks[s.id] = {w for w in dom_weeks[s.id] if w >= lim}

    # -- Démarrage minimum par cours (cf. course_scheduling_rules.yaml, ex.
    # WR119/PPP S1 ne démarre pas dès la rentrée, retour utilisateur) --
    config_dir = Path(__file__).resolve().parents[3] / "data" / "config"
    teacher_order_rules = load_course_teacher_orders(config_dir)
    projets_modules = load_projets_modules(config_dir)
    min_week_rules = load_course_min_week_rules(config_dir)
    if min_week_rules:
        by_key = {(r.course_code, r.semestre): r for r in min_week_rules}
        for s in sessions:
            rule = by_key.get((s.course_code, s.semestre))
            if rule is not None and 0 < rule.min_week <= max_week:
                dom_weeks[s.id] = {w for w in dom_weeks[s.id] if w >= rule.min_week}
                _borner(s.id, debut=rule.min_week)

    # -- Borne de FIN par cours (cf. `CourseMaxWeekRule`, ex. WRA507D qui doit
    # se terminer « environ en janvier ») --
    max_week_rules = load_course_max_week_rules(config_dir)
    if max_week_rules:
        by_key_max = {(r.course_code, r.semestre): r for r in max_week_rules}
        for s in sessions:
            rule = by_key_max.get((s.course_code, s.semestre))
            if rule is not None and 0 <= rule.max_week < max_week:
                dom_weeks[s.id] = {w for w in dom_weeks[s.id] if w <= rule.max_week}
                _borner(s.id, fin=rule.max_week)

    # -- Fenêtres de dates civiles par séance (cf. `SessionDateWindowRule`) --
    if calendar is not None:
        for rule in _session_date_windows(config_dir):
            start_date = date.fromisoformat(rule.start_date) if rule.start_date else None
            end_date = date.fromisoformat(rule.end_date) if rule.end_date else None
            only_dates = {date.fromisoformat(d) for d in rule.only_dates}
            allowed_weeks_rule = sorted({
                rel
                for rel in range(weeks)
                for day in range(DAYS_PER_WEEK)
                if (d := calendar.week_day_to_date(week_offset + rel, day)) is not None
                and d not in calendar.blocked_dates
                and d not in calendar.holidays
                and (not only_dates or d in only_dates)
                and (start_date is None or d >= start_date)
                and (end_date is None or d <= end_date)
            })
            targets = [
                s
                for s in sessions
                if s.course_code == rule.course_code
                and s.semestre == rule.semestre
                and (rule.session_type is None or s.session_type == rule.session_type)
                and (not rule.sequence_orders or s.sequence_order in rule.sequence_orders)
            ]
            if not targets:
                continue
            if not allowed_weeks_rule:
                warnings.warn(
                    f"{rule.course_code} : la fenêtre {rule.start_date}..{rule.end_date} "
                    "ne contient aucune semaine de l'horizon — contrainte ignorée.",
                    stacklevel=2,
                )
                continue
            allowed_rule_set = set(allowed_weeks_rule)
            for s in targets:
                dom_weeks[s.id] &= allowed_rule_set
                _borner(s.id, allowed_weeks_rule[0], allowed_weeks_rule[-1])

    # Jours SAE bloqués par parcours et présence FC précalculés pour réduire les domaines.
    blocked_by_parcours = blocked_by_parcours or {}
    blocked_days_count_by_parcours_week: dict[tuple[str, int], int] = defaultdict(int)
    for parcours, days in blocked_by_parcours.items():
        by_week: dict[int, set[int]] = defaultdict(set)
        for w, d in days:
            by_week[w].add(d)
        for w, ds in by_week.items():
            blocked_days_count_by_parcours_week[(parcours, w)] = len(ds)

    if blocked_by_parcours:
        fully_blocked_weeks: dict[str, set[int]] = defaultdict(set)
        for (parcours, w), count in blocked_days_count_by_parcours_week.items():
            if count >= DAYS_PER_WEEK:
                fully_blocked_weeks[parcours].add(w)
        for s in sessions:
            if s.is_unplaced_sae:
                continue
            blocked = fully_blocked_weeks.get(s.parcours)
            if not blocked:
                continue
            if len(blocked) < weeks:
                dom_weeks[s.id] -= blocked

    if blocked_by_group:
        parcours_days_by_week: dict[str, dict[int, set[int]]] = defaultdict(lambda: defaultdict(set))
        for parcours, days in blocked_by_parcours.items():
            for w, d in days:
                parcours_days_by_week[parcours][w].add(d)
        group_days_by_week: dict[str, dict[int, set[int]]] = defaultdict(lambda: defaultdict(set))
        for gid, days in blocked_by_group.items():
            for w, d in days:
                group_days_by_week[gid][w].add(d)
        for s in sessions:
            if s.is_unplaced_sae:
                continue
            combined_blocked_weeks: set[int] = set()
            for gid in s.group_ids:
                gdays = group_days_by_week.get(gid)
                if not gdays:
                    continue
                pdays = parcours_days_by_week.get(s.parcours, {})
                for w, ds in gdays.items():
                    if len(ds | pdays.get(w, set())) >= DAYS_PER_WEEK:
                        combined_blocked_weeks.add(w)
            if combined_blocked_weeks and len(combined_blocked_weeks) < weeks:
                dom_weeks[s.id] -= combined_blocked_weeks

    presence_days_by_parcours: dict[str, set[tuple[int, int]]] = {}
    if student_presences and calendar:
        for presence in student_presences:
            if not presence.presence_dates:
                continue
            days_set = allowed_week_days_for_parcours(presence, calendar, week_offset, weeks)
            for key in presence.parcours_keys:
                presence_days_by_parcours[key] = days_set
        presence_weeks_by_parcours = {
            key: {w for w, _ in dset}
            for key, dset in presence_days_by_parcours.items()
            if dset
        }
        for s in sessions:
            if "FC" not in s.parcours:
                continue
            allowed_fc_ws = presence_weeks_by_parcours.get(s.parcours)
            if allowed_fc_ws and len(allowed_fc_ws) < weeks:
                dom_weeks[s.id] &= allowed_fc_ws

    cohorts = build_student_cohorts(groups) if groups else {}

    # -- Début du semestre des alternants (cf. `debut_alternants`) --
    debuts_tenus: dict[str, int] = {}
    debuts_souples: dict[str, int] = {}
    if debut_alternants and cohorts:
        parcours_du_groupe = {g.id: g.parcours for g in groups}
        tient: dict[str, bool] = {}
        for cohort_ids in cohorts.values():
            parcours = next((parcours_du_groupe[g] for g in cohort_ids if g in parcours_du_groupe), "")
            debut = debut_alternants.get(parcours)
            if debut is None or "FC" not in parcours:
                continue
            a_placer = sum(
                max(1, s.duration_slots) for s in sessions if cohort_ids.intersection(s.group_ids)
            )
            if not a_placer:
                continue
            fermes = set(blocked_by_parcours.get(parcours, set()))
            for gid in cohort_ids:
                fermes |= (blocked_by_group or {}).get(gid, set())
            ouverts = _physical_slots_by_week(
                parcours, weeks, calendar, week_offset, fermes,
                presence_days_by_parcours.get(parcours), True,
                _evenements_du_parcours(planning_event_blocked, parcours),
            )
            place = sum(
                min(max(fc_cap_slots, (cap_exceptions or {}).get((parcours, w), 0)), ouverts[w] - physical_margin)
                for w in range(min(debut, weeks), weeks)
                if ouverts[w] - physical_margin >= 1
            )
            tient[parcours] = tient.get(parcours, True) and a_placer <= place
        for parcours, ok in tient.items():
            cible = debuts_tenus if ok and debut_alternants_dur else debuts_souples
            cible[parcours] = min(debut_alternants[parcours], max_week)
        for s in sessions:
            if s.parcours in debuts_tenus:
                lim = debuts_tenus[s.parcours]
                dom_weeks[s.id] = {w for w in dom_weeks[s.id] if w >= lim}
        if debuts_tenus:
            fc_min_week = {
                **(fc_min_week or {}),
                **{p: max(w, (fc_min_week or {}).get(p, 0)) for p, w in debuts_tenus.items()},
            }

    # -- Capacités enseignants & filtrage des semaines à 0 créneau --
    capacite_enseignants = _CapaciteEnseignants(
        teacher_availability, weeks, calendar, week_offset,
        blocked_by_parcours, blocked_by_group, planning_event_blocked,
    )
    by_teacher: dict[str, list[SessionToPlace]] = defaultdict(list)
    for s in sessions:
        for tc in s.teacher_codes:
            by_teacher[tc].append(s)
    availability_by_week = _teacher_available_slots_by_week(
        teacher_availability, weeks, calendar, week_offset, set()
    )
    availability_by_week_no_thursday_pm = _teacher_available_slots_by_week(
        teacher_availability, weeks, calendar, week_offset, set(by_teacher)
    )

    def _default_teacher_slots(w: int, *, thursday_pm: bool) -> int:
        slots = SLOTS_PER_WEEK
        thursday_open = True
        if calendar is not None:
            for day in range(DAYS_PER_WEEK):
                d = calendar.week_day_to_date(week_offset + w, day)
                if d is None or d in calendar.blocked_dates or d in calendar.holidays:
                    slots -= SLOTS_PER_DAY
                    if day == 3:
                        thursday_open = False
        if not thursday_pm and thursday_open:
            slots -= 3
        return max(0, slots)

    default_slots_true = [_default_teacher_slots(w, thursday_pm=True) for w in range(weeks)]
    default_slots_false = [_default_teacher_slots(w, thursday_pm=False) for w in range(weeks)]

    for s in sessions:
        if not s.teacher_codes:
            continue
        is_fi = "FC" not in s.parcours
        for w in tuple(dom_weeks[s.id]):
            impossible = False
            ferm = None if s.is_unplaced_sae else capacite_enseignants.fermeture(s, w)
            for tc in s.teacher_codes:
                phys = availability_by_week.get((tc, w), default_slots_true[w])
                if phys == 0:
                    impossible = True
                    break
                if is_fi:
                    phys_fi = availability_by_week_no_thursday_pm.get((tc, w), default_slots_false[w])
                    if phys_fi == 0:
                        impossible = True
                        break
                if ferm is not None and (ferm - _JEUDI_APRES_MIDI):
                    if capacite_enseignants.reste(tc, w, ferm) == 0:
                        impossible = True
                        break
            if impossible:
                dom_weeks[s.id].discard(w)

    if any(not d for d in dom_weeks.values()):
        return WeekAssignmentResult(status="INFEASIBLE", debuts_tenus=debuts_tenus, debuts_souples=debuts_souples)

    # -- Collecte des relations d'ordre DURES + fusion des duos par Union-Find --
    cours_avec_progression = _cours_avec_progression_declaree(Path(__file__).resolve().parents[3])
    prec_edges: list[tuple[str, str]] = []
    by_group_course: dict[tuple[str, str, str], list[SessionToPlace]] = defaultdict(list)
    for s in sessions:
        if s.sequence_order is None:
            continue
        for gid in s.group_ids:
            by_group_course[(s.course_code, s.semestre, gid)].append(s)
    for (course_code, semestre, _gid), group_sessions in by_group_course.items():
        progression_declaree = (course_code, semestre) in cours_avec_progression
        ordered = sorted(group_sessions, key=lambda s: s.sequence_order or 0)
        for prev, nxt in paires_d_ordre_d_une_vue(ordered):
            if not progression_declaree and prev.session_type == nxt.session_type:
                continue
            prec_edges.append((prev.id, nxt.id))

    cohort_seq_pairs: list[tuple[str, str]] = []
    if cohort_order_weight > 0 or cohort_order_hard:
        cohort_seq_pairs = cohort_sequence_pairs(sessions, groups)
        if cohort_order_hard:
            for before, after in cohort_seq_pairs:
                if before in session_index and after in session_index:
                    prec_edges.append((before, after))

    if cohorts:
        by_course: dict[tuple[str, str], list[SessionToPlace]] = defaultdict(list)
        for s in sessions:
            if s.sequence_order is not None:
                by_course[(s.course_code, s.semestre)].append(s)
        for course_sessions in by_course.values():
            evals = [s for s in course_sessions if s.is_eval]
            non_evals = [s for s in course_sessions if not s.is_eval]
            if not evals or not non_evals:
                continue
            for cohort_ids in cohorts.values():
                cohort_non_evals = [s for s in non_evals if cohort_ids.intersection(s.group_ids)]
                if not cohort_non_evals:
                    continue
                last = max(cohort_non_evals, key=lambda s: s.sequence_order or 0)
                for e in evals:
                    if (last.sequence_order or 0) < (e.sequence_order or 0):
                        prec_edges.append((last.id, e.id))

    parent: dict[str, str] = {s.id: s.id for s in sessions}

    def _find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    if duos:
        for sid1, sid2 in duo_episode_pairs(sessions, duos):
            r1, r2 = _find(sid1), _find(sid2)
            if r1 != r2:
                parent[r2] = r1
                dom_weeks[r1] &= dom_weeks[r2]
                if not dom_weeks[r1]:
                    return WeekAssignmentResult(status="INFEASIBLE", debuts_tenus=debuts_tenus, debuts_souples=debuts_souples)

    rep_of = {s.id: _find(s.id) for s in sessions}
    dom_list_by_rep: dict[str, list[int]] = {}
    lo_rep: dict[str, int] = {}
    hi_rep: dict[str, int] = {}
    for rep in dict.fromkeys(rep_of.values()):
        dl = sorted(dom_weeks[rep])
        if not dl:
            return WeekAssignmentResult(status="INFEASIBLE", debuts_tenus=debuts_tenus, debuts_souples=debuts_souples)
        dom_list_by_rep[rep] = dl
        lo_rep[rep] = dl[0]
        hi_rep[rep] = dl[-1]

    edges_rep = list(dict.fromkeys(
        (rep_of[a], rep_of[b])
        for a, b in prec_edges
        if rep_of[a] != rep_of[b]
    ))
    changed = True
    iters = 0
    max_iters = len(dom_list_by_rep) + 2
    while changed and iters < max_iters:
        changed = False
        iters += 1
        for ra, rb in edges_rep:
            if lo_rep[rb] < lo_rep[ra]:
                lo_rep[rb] = lo_rep[ra]
                changed = True
            if hi_rep[ra] > hi_rep[rb]:
                hi_rep[ra] = hi_rep[rb]
                changed = True

    dom_set_by_rep: dict[str, set[int]] = {}
    for rep, dl in dom_list_by_rep.items():
        lo, hi = lo_rep[rep], hi_rep[rep]
        if lo > hi:
            return WeekAssignmentResult(status="INFEASIBLE", debuts_tenus=debuts_tenus, debuts_souples=debuts_souples)
        trimmed = [w for w in dl if lo <= w <= hi]
        if not trimmed:
            return WeekAssignmentResult(status="INFEASIBLE", debuts_tenus=debuts_tenus, debuts_souples=debuts_souples)
        dom_list_by_rep[rep] = trimmed
        dom_set_by_rep[rep] = set(trimmed)
        lo_rep[rep] = trimmed[0]
        hi_rep[rep] = trimmed[-1]

    week_var_rep: dict[str, cp_model.IntVar] = {}
    for rep, dl in dom_list_by_rep.items():
        if len(dl) == 1:
            week_var_rep[rep] = model.new_constant(dl[0])
        else:
            week_var_rep[rep] = model.new_int_var_from_domain(
                cp_model.Domain.from_values(dl), f"wk_{rep}"
            )
    week_var: dict[str, cp_model.IntVar] = {s.id: week_var_rep[rep_of[s.id]] for s in sessions}

    for ra, rb in edges_rep:
        if hi_rep[ra] > lo_rep[rb]:
            model.add(week_var_rep[ra] <= week_var_rep[rb])

    # « Cette séance est dans cette semaine » : encodage one-hot canonique sur
    # le domaine réduit de chaque représentant (zéro `only_enforce_if`).
    one_hot_by_rep: dict[str, dict[int, cp_model.IntVar]] = {}

    def dans(sid: str, w: int) -> cp_model.IntVar | int | None:
        rep = rep_of[sid]
        if w not in dom_set_by_rep[rep]:
            return None
        dl = dom_list_by_rep[rep]
        if len(dl) == 1:
            return 1
        table = one_hot_by_rep.get(rep)
        if table is None:
            bools = [model.new_bool_var(f"dans_{rep}_w{wk}") for wk in dl]
            model.add_exactly_one(bools)
            model.add(week_var_rep[rep] == cp_model.LinearExpr.weighted_sum(bools, dl))
            table = dict(zip(dl, bools))
            one_hot_by_rep[rep] = table
        return table[w]

    def _dans_sum(items: list[tuple[str, int]], w: int) -> tuple[cp_model.LinearExpr | None, int, int, bool]:
        """Retourne `(expr, max_possible, const_only, has_vars)`."""
        v_list = []
        c_list = []
        const_only = 0
        max_possible = 0
        for sid, coeff in items:
            ind = dans(sid, w)
            if ind is None:
                continue
            max_possible += coeff
            if isinstance(ind, int):
                const_only += coeff
            else:
                v_list.append(ind)
                c_list.append(coeff)
        if not v_list:
            return (const_only if const_only else None), max_possible, const_only, False
        expr = cp_model.LinearExpr.weighted_sum(v_list, c_list)
        if const_only:
            expr = expr + const_only
        return expr, max_possible, const_only, True

    # -- Coupes de Benders : clause SAT directe sur les domaines actifs --
    for _numero, (semaine_ko, ids_ko) in enumerate(forbidden_combinations or []):
        presents = [sid for sid in ids_ko if sid in week_var]
        if len(presents) < 2:
            continue
        inds = [dans(sid, semaine_ko) for sid in presents]
        if any(ind is None for ind in inds):
            continue  # au moins une séance ne peut déjà plus tomber en `semaine_ko`
        bvars = [ind for ind in inds if not isinstance(ind, int)]
        if not bvars:
            return WeekAssignmentResult(status="INFEASIBLE", debuts_tenus=debuts_tenus, debuts_souples=debuts_souples)
        if len(bvars) == 1:
            model.add(bvars[0] == 0)
        else:
            model.add_bool_or([b.Not() for b in bvars])

    # Règles d'ordre intra-semaine liées à la capacité enseignant.
    for pivot, autres, w, k in capacite_enseignants.regles_d_ordre(sessions, groups, weeks):
        ind_p = dans(pivot, w)
        if ind_p is None:
            continue
        if k == 0 and len(autres) == 1:
            ind_a = dans(autres[0], w)
            if ind_a is None:
                continue
            if isinstance(ind_p, int) and isinstance(ind_a, int):
                return WeekAssignmentResult(status="INFEASIBLE", debuts_tenus=debuts_tenus, debuts_souples=debuts_souples)
            if isinstance(ind_p, int):
                model.add(ind_a == 0)
            elif isinstance(ind_a, int):
                model.add(ind_p == 0)
            else:
                model.add_bool_or([ind_p.Not(), ind_a.Not()])
        else:
            sum_a, max_a, _, has_va = _dans_sum([(sid, 1) for sid in autres], w)
            if max_a <= k or sum_a is None:
                continue
            model.add(sum_a <= k + (len(autres) - k) * (1 - ind_p))

    # -- Ordre pédagogique VU PAR L'ÉTUDIANT (souple si `cohort_order_hard=False`) --
    if cohort_order_weight > 0 and not cohort_order_hard:
        for idx, (before, after) in enumerate(cohort_seq_pairs):
            if before not in week_var or after not in week_var:
                continue
            rb, ra = rep_of[before], rep_of[after]
            if rb == ra or hi_rep[rb] <= lo_rep[ra]:
                continue
            max_late = hi_rep[rb] - lo_rep[ra]
            late = model.new_int_var(0, max_late, f"cohordwk_{idx}")
            model.add(late >= week_var[before] - week_var[after])
            objective_terms.append(late * cohort_order_weight)

    # -- TD avant TP : préférence forte --
    if td_before_tp_weight > 0:
        for idx, (td_id, tp_id) in enumerate(paires_td_avant_tp_par_cohorte(sessions, groups)):
            if td_id not in week_var or tp_id not in week_var:
                continue
            r_td, r_tp = rep_of[td_id], rep_of[tp_id]
            if r_td == r_tp or hi_rep[r_td] <= lo_rep[r_tp]:
                continue
            max_av = hi_rep[r_td] - lo_rep[r_tp]
            avance = model.new_int_var(0, max_av, f"tpavwk_{idx}")
            model.add(avance >= week_var[td_id] - week_var[tp_id])
            objective_terms.append(avance * td_before_tp_weight)

    # -- Groupes frères au même rythme --
    if sibling_sync_weight > 0:
        for idx, (_parent, a, b) in enumerate(seances_jumelles(sessions, groups)):
            if a.id not in week_var or b.id not in week_var:
                continue
            ra, rb = rep_of[a.id], rep_of[b.id]
            if ra == rb:
                continue
            max_ec = max(abs(hi_rep[ra] - lo_rep[rb]), abs(hi_rep[rb] - lo_rep[ra]))
            ecart = model.new_int_var(0, max_ec, f"jumwk_{idx}")
            model.add(ecart >= week_var[a.id] - week_var[b.id])
            model.add(ecart >= week_var[b.id] - week_var[a.id])
            objective_terms.append(ecart * sibling_sync_weight)

    # Tous les TP jumeaux du même côté de chaque TD, au grain de la semaine :
    # regroupés par classe d'équivalence (`seances_jumelles`) avec `mn_tw`/`mx_tw`
    # partagés et élagueur sur la fermeture transitive de `edges_rep`.
    if tp_level_hard:
        tds = td_par_parcours([s for s in sessions if s.id in week_var], groups)
        tw_parent: dict[str, str] = {}
        tw_parcours: dict[str, tuple[str, str, str]] = {}
        for parcours, a, b in seances_jumelles(sessions, groups):
            if a.session_type != SessionType.TP or a.id not in week_var or b.id not in week_var:
                continue
            tw_parent.setdefault(a.id, a.id)
            tw_parent.setdefault(b.id, b.id)

            def _find_tw(x: str) -> str:
                while tw_parent[x] != x:
                    tw_parent[x] = tw_parent[tw_parent[x]]
                    x = tw_parent[x]
                return x

            ra_t, rb_t = _find_tw(a.id), _find_tw(b.id)
            if ra_t != rb_t:
                tw_parent[rb_t] = ra_t
            tw_parcours[ra_t] = (a.course_code, a.semestre, parcours)

        tw_classes: dict[str, list[str]] = defaultdict(list)
        for sid in tw_parent:
            root = sid
            while tw_parent[root] != root:
                root = tw_parent[root]
            tw_classes[root].append(sid)

        adj_rep: dict[str, list[str]] = defaultdict(list)
        radj_rep: dict[str, list[str]] = defaultdict(list)
        for ra_e, rb_e in edges_rep:
            adj_rep[ra_e].append(rb_e)
            radj_rep[rb_e].append(ra_e)
        fwd_cache: dict[str, set[str]] = {}
        bwd_cache: dict[str, set[str]] = {}

        def _reach(start: str, graph: dict[str, list[str]], cache: dict[str, set[str]]) -> set[str]:
            res = cache.get(start)
            if res is None:
                vis = {start}
                stk = [start]
                while stk:
                    u = stk.pop()
                    for v in graph.get(u, ()):
                        if v not in vis:
                            vis.add(v)
                            stk.append(v)
                res = vis
                cache[start] = res
            return res

        for root, class_sids in tw_classes.items():
            if len(class_sids) < 2:
                continue
            course_key = tw_parcours[root]
            td_list = tds.get(course_key, ())
            if not td_list:
                continue
            # Dédupliquer les représentants déjà identiques (ex. même duo).
            class_reps = list(dict.fromkeys(rep_of[sid] for sid in class_sids))
            if len(class_reps) < 2:
                continue
            class_reps_set = set(class_reps)
            lo_mn = min(lo_rep[r] for r in class_reps)
            hi_mn = min(hi_rep[r] for r in class_reps)
            lo_mx = max(lo_rep[r] for r in class_reps)
            hi_mx = max(hi_rep[r] for r in class_reps)
            class_vars = [week_var_rep[r] for r in class_reps]
            mn_tw = model.new_int_var(lo_mn, hi_mn, f"nivmn_{root}")
            mx_tw = model.new_int_var(lo_mx, hi_mx, f"nivmx_{root}")
            model.add_min_equality(mn_tw, class_vars)
            model.add_max_equality(mx_tw, class_vars)
            for td in td_list:
                r_td = rep_of[td.id]
                lo_td, hi_td = lo_rep[r_td], hi_rep[r_td]
                if hi_mx < lo_td or lo_mn > hi_td:
                    continue
                if lo_mn == hi_mn == lo_mx == hi_mx == lo_td == hi_td:
                    continue
                td_var = week_var[td.id]
                if hi_mn < lo_td:
                    # Au moins un TP est forcément avant le TD -> TOUS doivent l'être.
                    model.add(mx_tw < td_var)
                    continue
                if lo_mx > hi_td:
                    # Au moins un TP est forcément après le TD -> TOUS doivent l'être.
                    model.add(mn_tw > td_var)
                    continue
                td_le_some = bool(_reach(r_td, adj_rep, fwd_cache) & class_reps_set)
                some_le_td = bool(_reach(r_td, radj_rep, bwd_cache) & class_reps_set)
                if td_le_some and some_le_td:
                    model.add(mn_tw == td_var)
                    model.add(mx_tw == td_var)
                    continue
                if td_le_some:
                    model.add(mn_tw >= td_var)
                    apres = model.new_bool_var(f"nivap_{root}_{td.id}")
                    model.add(mn_tw > td_var).only_enforce_if(apres)
                    model.add(mx_tw <= td_var).only_enforce_if(apres.Not())
                    continue
                if some_le_td:
                    model.add(mx_tw <= td_var)
                    avant = model.new_bool_var(f"nivav_{root}_{td.id}")
                    model.add(mx_tw < td_var).only_enforce_if(avant)
                    model.add(mn_tw >= td_var).only_enforce_if(avant.Not())
                    continue
                avant = model.new_bool_var(f"nivav_{root}_{td.id}")
                apres = model.new_bool_var(f"nivap_{root}_{td.id}")
                model.add(mx_tw < td_var).only_enforce_if(avant)
                model.add(mn_tw >= td_var).only_enforce_if(avant.Not())
                model.add(mn_tw > td_var).only_enforce_if(apres)
                model.add(mx_tw <= td_var).only_enforce_if(apres.Not())
                model.add_bool_or([avant.Not(), apres.Not()])

    # -- Duos en salles dédiées : ce que la semaine peut contenir --
    if duos:
        for salles, paires in duo_episode_pairs_by_room(sessions, duos).items():
            if len(salles) != 2:
                continue
            episodes = [
                (sid1, [session_index[sid1], session_index[sid2]])
                for sid1, sid2 in paires
                if sid1 in week_var and sid2 in week_var
            ]
            for w in range(weeks):
                classes: dict[tuple[frozenset[int], int], list[str]] = defaultdict(list)
                for sid, ensemble in episodes:
                    if w not in dom_set_by_rep[rep_of[sid]]:
                        continue
                    duree = max(max(1, s.duration_slots) for s in ensemble)
                    classes[(capacite_enseignants.debuts(ensemble, w), duree)].append(sid)

                for (debuts_pos, duree), ids in classes.items():
                    plafond = capacite_enseignants.blocs(debuts_pos, duree)
                    if plafond < len(ids):
                        expr, max_c, _, _ = _dans_sum([(sid, 1) for sid in ids], w)
                        if expr is not None and max_c > plafond:
                            model.add(expr <= plafond)
                if len(classes) > 1:
                    tous = [sid for ids in classes.values() for sid in ids]
                    plafond = capacite_enseignants.blocs(
                        set().union(*(debuts_pos for debuts_pos, _ in classes)),
                        min(duree for _, duree in classes),
                    )
                    if plafond < len(tous):
                        expr, max_c, _, _ = _dans_sum([(sid, 1) for sid in tous], w)
                        if expr is not None and max_c > plafond:
                            model.add(expr <= plafond)

    # -- Ordonnancement inter-matières --
    cohorts_for_order = cohorts
    by_course_key: dict[str, list[str]] = defaultdict(list)
    for s in sessions:
        by_course_key[f"{s.course_code}:{s.semestre}:{s.parcours}"].append(s.id)
    seen_pairs: set[tuple[str, str, str]] = set()
    ord_idx = 0
    for s in sessions:
        for raw in s.metadata.get("ordonnancement") or []:
            position = str(raw.get("position", ""))
            target_code = str(raw.get("target_course_code", ""))
            semestre = str(raw.get("semestre", s.semestre))
            if not target_code or position == "same":
                continue
            source_key = f"{s.course_code}:{semestre}:{s.parcours}"
            target_key = f"{target_code}:{semestre}:{s.parcours}"
            pair_key = (position, source_key, target_key)
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)
            source_ids = by_course_key.get(source_key, [])
            target_ids = by_course_key.get(target_key, [])
            if not source_ids or not target_ids:
                continue
            src_by_group: dict[str, list[str]] = defaultdict(list)
            tgt_by_group: dict[str, list[str]] = defaultdict(list)
            for sid in source_ids:
                for gid in session_index[sid].group_ids:
                    src_by_group[gid].append(sid)
            for sid in target_ids:
                for gid in session_index[sid].group_ids:
                    tgt_by_group[gid].append(sid)
            for gid in sorted(set(src_by_group) & set(tgt_by_group)):
                s_ids, t_ids = src_by_group[gid], tgt_by_group[gid]
                if position == "before":
                    max_lhs = sum(hi_rep[rep_of[i]] for i in s_ids) * len(t_ids)
                    min_rhs = sum(lo_rep[rep_of[i]] for i in t_ids) * len(s_ids)
                    if max_lhs <= min_rhs:
                        ord_idx += 1
                        continue
                else:
                    min_lhs = sum(lo_rep[rep_of[i]] for i in s_ids) * len(t_ids)
                    max_rhs = sum(hi_rep[rep_of[i]] for i in t_ids) * len(s_ids)
                    if min_lhs >= max_rhs:
                        ord_idx += 1
                        continue
                sum_s = cp_model.LinearExpr.sum([week_var[i] for i in s_ids])
                sum_t = cp_model.LinearExpr.sum([week_var[i] for i in t_ids])
                lhs = sum_s * len(t_ids)
                rhs = sum_t * len(s_ids)
                ord_idx += 1
                vio = model.new_bool_var(f"ordwk_vio_{ord_idx}")
                if position == "before":
                    model.add(lhs <= rhs).only_enforce_if(vio.Not())
                else:
                    model.add(lhs >= rhs).only_enforce_if(vio.Not())
                objective_terms.append(vio * ordonnancement_weight)

            if strict_ordonnancement_weight > 0 and cohorts_for_order:
                for cohort_ids in cohorts_for_order.values():
                    s_ids = [i for i in source_ids if cohort_ids.intersection(session_index[i].group_ids)]
                    t_ids = [i for i in target_ids if cohort_ids.intersection(session_index[i].group_ids)]
                    if not s_ids or not t_ids:
                        continue
                    first_ids, last_ids = (t_ids, s_ids) if position == "before" else (s_ids, t_ids)
                    hi_late = max(hi_rep[rep_of[i]] for i in last_ids)
                    lo_late = max(lo_rep[rep_of[i]] for i in last_ids)
                    lo_early = min(lo_rep[rep_of[i]] for i in first_ids)
                    hi_early = min(hi_rep[rep_of[i]] for i in first_ids)
                    ord_idx += 1
                    if hi_late < lo_early:
                        continue
                    safe = f"{ord_idx}"
                    late = model.new_int_var(lo_late, hi_late, f"ordstrict_max_{safe}")
                    early = model.new_int_var(lo_early, hi_early, f"ordstrict_min_{safe}")
                    for i in last_ids:
                        model.add(late >= week_var[i])
                    for i in first_ids:
                        model.add(early <= week_var[i])
                    max_ov = max(0, hi_late - lo_early + 1)
                    if max_ov > 0:
                        overlap = model.new_int_var(0, max_ov, f"ordstrict_ov_{safe}")
                        model.add(overlap >= late - early + 1)
                        objective_terms.append(overlap * strict_ordonnancement_weight)

    # -- Débuts des alternants en préférence molle si non tenus en dur --
    if debuts_souples and debut_alternants_weight > 0:
        for s in sessions:
            seuil = debuts_souples.get(s.parcours)
            if seuil is None:
                continue
            dl = dom_list_by_rep[rep_of[s.id]]
            early_ws = [w for w in dl if w < seuil]
            if not early_ws:
                continue
            if len(early_ws) == len(dl):
                objective_terms.append(model.new_constant(debut_alternants_weight))
                continue
            avant = model.new_bool_var(f"debutalt_{s.id}")
            model.add(avant == cp_model.LinearExpr.sum([dans(s.id, w) for w in early_ws]))
            objective_terms.append(avant * debut_alternants_weight)

    numero_exces = 0
    termes_lissage: list[cp_model.LinearExpr] = []
    termes_wspr: list = []
    termes_saeavoid: list = []
    rythme_counts: dict[tuple[frozenset[str], int], int] = defaultdict(int)
    rythme_lists: dict[frozenset[str], tuple[str, ...]] = {}
    from cal_iut.solver.journee_etudiant import preferences_du_semestre

    journee = preferences_du_semestre(next((s.semestre for s in sessions), None))
    # -- Plafond horaire hebdomadaire (dur, direct sur domaine/one-hot) --
    if cohorts:
        group_by_id = {g.id: g for g in groups}
        cohortes_du_parcours: Counter[str] = Counter(
            next((group_by_id[gid].parcours for gid in ids if gid in group_by_id), "")
            for ids in cohorts.values()
        )
        for resource_key, cohort_ids in cohorts.items():
            cohort_sessions = [s for s in sessions if cohort_ids.intersection(s.group_ids)]
            if not cohort_sessions:
                continue
            parcours_sample = next(
                (group_by_id[gid].parcours for gid in cohort_ids if gid in group_by_id), ""
            )
            is_fc = "FC" in parcours_sample
            cap = fc_cap_slots if is_fc else fi_cap_slots
            safe_key = resource_key.replace(":", "_").replace("-", "_")
            combined_blocked_days = set(blocked_by_parcours.get(parcours_sample, set()))
            if blocked_by_group:
                for gid in cohort_ids:
                    combined_blocked_days |= blocked_by_group.get(gid, set())
            physical = _physical_slots_by_week(
                parcours_sample, weeks, calendar, week_offset,
                combined_blocked_days,
                presence_days_by_parcours.get(parcours_sample),
                is_fc,
                _evenements_du_parcours(planning_event_blocked, parcours_sample),
            )
            sans_depasser = (
                _physical_slots_by_week(
                    parcours_sample, weeks, calendar, week_offset,
                    combined_blocked_days,
                    presence_days_by_parcours.get(parcours_sample),
                    is_fc,
                    _evenements_du_parcours(planning_event_blocked, parcours_sample),
                    plafond_jour_partage=journee.plafond(parcours_sample),
                )
                if journee.depassement else physical
            )
            par_module: dict[tuple[str, str], list[str]] = defaultdict(list)
            for s in cohort_sessions:
                if module_pace_cap > 0 and not s.is_unplaced_sae:
                    par_module[(s.course_code, s.semestre)].append(s.id)

            cohort_items = [(s.id, max(1, s.duration_slots)) for s in cohort_sessions]
            charge_de_la_semaine: dict[int, tuple[int, cp_model.LinearExpr | int, int, int]] = {}
            for w in range(weeks):
                effective_cap = cap
                if cap_exceptions is not None:
                    override = cap_exceptions.get((parcours_sample, w))
                    if override is not None:
                        effective_cap = max(cap, override)
                cap_w = min(effective_cap, max(1, physical[w] - physical_margin))
                expr, max_slots_w, const_slots_w, has_vars = _dans_sum(cohort_items, w)
                if max_slots_w > cap_w:
                    if not has_vars:
                        return WeekAssignmentResult(status="INFEASIBLE", debuts_tenus=debuts_tenus, debuts_souples=debuts_souples)
                    model.add(expr <= cap_w)
                charge_expr = expr if expr is not None else 0
                charge_de_la_semaine[w] = (cap_w, charge_expr, max_slots_w, const_slots_w)
                if sans_depasser[w] < min(cap_w, physical[w]) and max_slots_w > sans_depasser[w]:
                    de_trop = model.new_int_var(
                        0, min(cap_w, max_slots_w) - sans_depasser[w], f"jourplein_{safe_key}_w{w}"
                    )
                    model.add(de_trop >= charge_expr - sans_depasser[w])
                    objective_terms.append(de_trop * journee.depassement)
                if comfort_weight > 0 and cap_w > comfort_margin:
                    confort = cap_w - comfort_margin
                    if max_slots_w > confort:
                        trop = model.new_int_var(0, max_slots_w - confort, f"confort_{safe_key}_w{w}")
                        model.add(trop >= charge_expr - confort)
                        objective_terms.append(trop * comfort_weight)

            ouvertes = [
                w for w in range(weeks)
                if physical[w] - physical_margin >= 1
                and (is_fc or fi_max_week is None or w <= fi_max_week)
                and (is_fc or w >= fi_min_week)
                and (not is_fc or not fc_min_week or w >= fc_min_week.get(parcours_sample, 0))
            ]

            if charge_lissee_weight > 0:
                capacite = sum(charge_de_la_semaine[w][0] for w in ouvertes if w in charge_de_la_semaine)
                a_placer = sum(max(1, s.duration_slots) for s in cohort_sessions)
                poids = max(1, charge_lissee_weight // cohortes_du_parcours[parcours_sample])
                for w in ouvertes:
                    if w not in charge_de_la_semaine or not capacite:
                        continue
                    if blocked_days_count_by_parcours_week.get((parcours_sample, w), 0):
                        continue
                    cap_w, charge, max_slots_w, _const_w = charge_de_la_semaine[w]
                    cible = a_placer * cap_w // capacite
                    manques = [cible - charge_lissee_tolerance, cible // 2]
                    for seuil in manques:
                        if seuil <= 0:
                            continue
                        manque = model.new_int_var(0, seuil, f"lisse_{safe_key}_w{w}_{seuil}")
                        model.add(manque >= seuil - charge)
                        termes_lissage.append(manque * poids)
                    haut = cible + charge_lissee_tolerance
                    if haut < cap_w and max_slots_w > haut:
                        trop = model.new_int_var(0, min(cap_w, max_slots_w) - haut, f"lisse_{safe_key}_w{w}_trop")
                        model.add(trop >= charge - haut)
                        termes_lissage.append(trop * poids)

            if module_pace_cap > 0:
                for mod_sids in par_module.values():
                    total_mod = len(mod_sids)
                    au_plus_juste = -(-total_mod // max(1, len(ouvertes))) + 1
                    plafond = max(module_pace_cap, au_plus_juste)
                    if total_mod <= plafond:
                        continue
                    mod_fset = frozenset(mod_sids)
                    rythme_lists.setdefault(mod_fset, tuple(mod_sids))
                    rythme_counts[(mod_fset, plafond)] += 1

        if module_pace_cap > 0 and rythme_counts:
            for (mod_fset, plafond), mult in rythme_counts.items():
                mod_items = [(sid, 1) for sid in rythme_lists[mod_fset]]
                poids_mod = module_pace_weight * mult
                for w in range(weeks):
                    expr_m, max_m, _, _ = _dans_sum(mod_items, w)
                    if max_m <= plafond or expr_m is None:
                        continue
                    numero_exces += 1
                    exces = model.new_int_var(0, max_m - plafond, f"rythme_{numero_exces}")
                    model.add(exces >= expr_m - plafond)
                    objective_terms.append(exces * poids_mod)

    # -- Un enseignant et les séances de promo de son parcours (dur) --
    if cohorts:
        promo_par_parcours = {g.parcours: g.id for g in groups if g.kind == "promo"}
        for parcours, promo_id in sorted(promo_par_parcours.items()):
            de_promo = [s for s in sessions if promo_id in s.group_ids and not s.is_unplaced_sae]
            if not de_promo:
                continue
            ids_promo = {s.id for s in de_promo}
            ouverts_parcours = _physical_slots_by_week(
                parcours, weeks, calendar, week_offset,
                set(blocked_by_parcours.get(parcours, set())),
                presence_days_by_parcours.get(parcours),
                "FC" in parcours,
                _evenements_du_parcours(planning_event_blocked, parcours),
            )
            par_enseignant: dict[str, list[SessionToPlace]] = defaultdict(list)
            for s in sessions:
                if s.parcours == parcours and s.id not in ids_promo and not s.is_unplaced_sae:
                    for code in s.teacher_codes:
                        par_enseignant[code].append(s)
            for code, les_siennes in sorted(par_enseignant.items()):
                ensemble = les_siennes + [s for s in de_promo if code not in s.teacher_codes]
                poids_total = sum(max(1, s.duration_slots) for s in ensemble)
                ens_items = [(s.id, max(1, s.duration_slots)) for s in ensemble]
                for w in range(weeks):
                    if poids_total <= ouverts_parcours[w]:
                        continue
                    expr, max_e, _, has_v = _dans_sum(ens_items, w)
                    if max_e <= ouverts_parcours[w] or expr is None:
                        continue
                    if not has_v:
                        return WeekAssignmentResult(status="INFEASIBLE", debuts_tenus=debuts_tenus, debuts_souples=debuts_souples)
                    model.add(expr <= ouverts_parcours[w])

    # -- Plafond horaire hebdomadaire PAR ENSEIGNANT (dur) --
    for teacher_code, teacher_sessions in by_teacher.items():
        all_items = [(s.id, max(1, s.duration_slots)) for s in teacher_sessions]
        fi_items = [(s.id, max(1, s.duration_slots)) for s in teacher_sessions if "FC" not in s.parcours]
        total_all = sum(d for _, d in all_items)
        total_fi = sum(d for _, d in fi_items)
        for w in range(weeks):
            phys = availability_by_week.get((teacher_code, w), default_slots_true[w])
            plafond_general = (
                0
                if phys == 0
                else min(
                    teacher_weekly_cap_slots,
                    max(1, phys - _marge_enseignant(phys, physical_margin)),
                )
            )
            if total_all > plafond_general:
                expr, max_t, _, has_v = _dans_sum(all_items, w)
                if max_t > plafond_general:
                    if not has_v:
                        return WeekAssignmentResult(status="INFEASIBLE", debuts_tenus=debuts_tenus, debuts_souples=debuts_souples)
                    model.add(expr <= plafond_general)

            par_public: dict[frozenset[tuple[int, int]], list[tuple[str, int]]] = defaultdict(list)
            for s in teacher_sessions:
                if s.is_unplaced_sae or w not in dom_set_by_rep[rep_of[s.id]]:
                    continue
                fermeture = capacite_enseignants.fermeture(s, w)
                if fermeture - _JEUDI_APRES_MIDI:
                    par_public[fermeture].append((s.id, max(1, s.duration_slots)))
            for fermeture, pub_items in par_public.items():
                if sum(d for _, d in pub_items) <= 0:
                    continue
                reste = capacite_enseignants.reste(teacher_code, w, fermeture)
                plafond_public = (
                    0 if reste == 0 else max(1, reste - _marge_enseignant(reste, physical_margin))
                )
                if plafond_public < plafond_general and sum(d for _, d in pub_items) > plafond_public:
                    expr_p, max_p, _, has_vp = _dans_sum(pub_items, w)
                    if max_p > plafond_public:
                        if not has_vp:
                            return WeekAssignmentResult(status="INFEASIBLE", debuts_tenus=debuts_tenus, debuts_souples=debuts_souples)
                        model.add(expr_p <= plafond_public)

            if fi_items:
                phys_fi = availability_by_week_no_thursday_pm.get((teacher_code, w), default_slots_false[w])
                if phys_fi < phys:
                    plafond_fi = (
                        0
                        if phys_fi == 0
                        else min(
                            teacher_weekly_cap_slots,
                            max(1, phys_fi - _marge_enseignant(phys_fi, physical_margin)),
                        )
                    )
                    if total_fi > plafond_fi:
                        expr_f, max_f, _, has_vf = _dans_sum(fi_items, w)
                        if max_f > plafond_fi:
                            if not has_vf:
                                return WeekAssignmentResult(status="INFEASIBLE", debuts_tenus=debuts_tenus, debuts_souples=debuts_souples)
                            model.add(expr_f <= plafond_fi)

    # -- SAE partiellement bloquées : pénalité par séance regroupée sur son domaine --
    partial_blocked_by_parcours: dict[str, dict[int, int]] = defaultdict(dict)
    for (parcours, w), count in blocked_days_count_by_parcours_week.items():
        if 0 < count < DAYS_PER_WEEK:
            partial_blocked_by_parcours[parcours][w] = count
    if partial_blocked_by_parcours:
        sae_avoid_weight = 80
        for s in sessions:
            if s.is_unplaced_sae:
                continue
            p_counts = partial_blocked_by_parcours.get(s.parcours)
            if not p_counts:
                continue
            rep = rep_of[s.id]
            active_w = [(w, sae_avoid_weight * p_counts[w]) for w in dom_list_by_rep[rep] if w in p_counts]
            if not active_w:
                continue
            max_wt = max(wt for _, wt in active_w)
            vars_s = []
            coeffs_s = []
            const_s = 0
            for w, wt in active_w:
                ind = dans(s.id, w)
                if isinstance(ind, int):
                    const_s += wt
                elif ind is not None:
                    vars_s.append(ind)
                    coeffs_s.append(wt)
            if not vars_s:
                if const_s:
                    termes_saeavoid.append(const_s)
            else:
                expr_s = cp_model.LinearExpr.weighted_sum(vars_s, coeffs_s)
                if const_s:
                    expr_s = expr_s + const_s
                termes_saeavoid.append(expr_s)

    # -- Objectif : lissage proportionnel par cours --
    if spread_weight > 0:
        course_ranks: dict[tuple[str, str], dict[int, int]] = {}
        for s in sessions:
            if s.sequence_order is None:
                continue
            course_ranks.setdefault((s.course_code, s.semestre), {})[s.sequence_order] = 0
        for orders in course_ranks.values():
            for rank, order in enumerate(sorted(orders)):
                orders[order] = rank

        amorces: set[str] = set()
        cumul_par_parcours: dict[str, list[int]] = {}
        decalage: dict[tuple[str, str], float] = {
            cle: (0.5 + rang * 0.6180339887) % 1.0
            for rang, cle in enumerate(sorted({(s.course_code, s.semestre) for s in sessions}))
        }
        fenetres = _fenetres_des_modules(sessions)
        periode_du_module: dict[tuple[str, str, str], tuple[int, int]] = {}
        for s in sessions:
            d, f = bornes.get(s.id, (0, max_week))
            cle = (s.course_code, s.semestre, s.parcours)
            connu = periode_du_module.get(cle)
            periode_du_module[cle] = (d, f) if connu is None else (min(connu[0], d), max(connu[1], f))

        def semaine_visee(
            parcours: str, position: int, total: int, phase: float = 0.5,
            fenetre: tuple[float, float] = (0.0, 1.0),
            periode: tuple[int, int] | None = None,
        ) -> int:
            if not total or not max_week:
                return 0
            cumul = cumul_par_parcours.get(parcours)
            if cumul is None:
                fc = "FC" in parcours
                ouverts = _physical_slots_by_week(
                    parcours, weeks, calendar, week_offset,
                    set(blocked_by_parcours.get(parcours, set())),
                    presence_days_by_parcours.get(parcours),
                    fc,
                    _evenements_du_parcours(planning_event_blocked, parcours),
                ) if calendar is not None else [1] * weeks
                cumul, somme = [], 0
                for w in range(weeks):
                    ferme = (
                        (not fc and (w < fi_min_week or (fi_max_week is not None and w > fi_max_week)))
                        or (fc and bool(fc_min_week) and w < fc_min_week.get(parcours, 0))
                    )
                    somme += 0 if ferme else max(0, ouverts[w])
                    cumul.append(somme)
                cumul_par_parcours[parcours] = cumul
            debut, fin = periode or (0, max_week)
            debut, fin = min(debut, max_week), max(min(fin, max_week), min(debut, max_week))
            avant = cumul[debut - 1] if debut > 0 else 0
            ouvert = cumul[fin] - avant
            part = fenetre[0] + (position + phase) / total * (fenetre[1] - fenetre[0])
            if not ouvert:
                return min(debut + int(part * (fin - debut + 1)), fin)
            seuil = avant + part * ouvert
            return next((w for w in range(debut, fin + 1) if cumul[w] > seuil), fin)

        buckets: dict[tuple[str, str, str], list[SessionToPlace]] = defaultdict(list)
        for s in sessions:
            for gid in s.group_ids:
                buckets[(s.course_code, s.session_type.value, gid)].append(s)
        for group in buckets.values():
            if len(group) < 2:
                continue
            ordered = sorted(group, key=lambda s: (s.sequence_order or 0, s.id))
            n = len(ordered)
            for index, s in enumerate(ordered):
                ranks = course_ranks.get((s.course_code, s.semestre))
                if ranks and s.sequence_order is not None:
                    position, total = ranks[s.sequence_order], len(ranks)
                else:
                    position, total = index, n
                target = semaine_visee(
                    s.parcours, position, total, decalage[(s.course_code, s.semestre)],
                    fenetres.get((s.course_code, s.semestre, s.parcours), (0.0, 1.0)),
                    periode_du_module[(s.course_code, s.semestre, s.parcours)],
                )
                d_s, f_s = bornes.get(s.id, (0, max_week))
                target = min(max(target, d_s), max(f_s, d_s))
                rep = rep_of[s.id]
                dl = dom_list_by_rep[rep]
                if not depart and rep not in amorces and len(dl) > 1:
                    amorces.add(rep)
                    hint_w = min(dl, key=lambda wk: abs(wk - target))
                    model.add_hint(week_var[s.id], hint_w)
                if len(dl) == 1:
                    const_pen = abs(dl[0] - target) * spread_weight
                    if const_pen:
                        termes_wspr.append(const_pen)
                    continue
                w_vars = []
                w_coeffs = []
                for w_dom in dl:
                    dist = abs(w_dom - target)
                    if dist:
                        ind_w = dans(s.id, w_dom)
                        if ind_w is not None and not isinstance(ind_w, int):
                            w_vars.append(ind_w)
                            w_coeffs.append(dist * spread_weight)
                if w_vars:
                    termes_wspr.append(cp_model.LinearExpr.weighted_sum(w_vars, w_coeffs))

    if teacher_clustering_weight > 0 and teacher_availability and calendar is not None:
        objective_terms.extend(
            add_teacher_monthly_clustering_penalties(
                model, sessions, None, teacher_availability, calendar,
                week_offset, weeks, teacher_clustering_weight,
                week_vars=week_var, week_indicator_fn=dans,
            )
        )

    if teacher_order_rules:
        objective_terms.extend(
            add_course_teacher_order_penalties(model, sessions, week_var, teacher_order_rules)
        )

    if projets_modules:
        objective_terms.extend(
            add_projet_modules_penalties(
                model, sessions, week_var, projets_modules,
                week_vars=week_var, weeks=max_week + 1, week_indicator_fn=dans,
            )
        )

    if eval_clustering_weight > 0:
        eval_buckets: dict[tuple[str, str], list[str]] = defaultdict(list)
        for s in sessions:
            if s.is_eval:
                eval_buckets[(s.semestre, s.parcours)].append(s.id)
        for ids in eval_buckets.values():
            if len(ids) < 2:
                continue
            wvars = [week_var[i] for i in ids]
            lo_e = min(lo_rep[rep_of[i]] for i in ids)
            hi_e = max(hi_rep[rep_of[i]] for i in ids)
            mn = model.new_int_var(lo_e, hi_e, f"evwk_min_{ids[0]}")
            mx = model.new_int_var(lo_e, hi_e, f"evwk_max_{ids[0]}")
            for wv in wvars:
                model.add(mn <= wv)
                model.add(mx >= wv)
            span = model.new_int_var(0, max(0, hi_e - lo_e), f"evwk_span_{ids[0]}")
            model.add(span == mx - mn)
            objective_terms.append(span * eval_clustering_weight)

    if depart:
        hinted_reps: set[str] = set()
        for s in sessions:
            semaine = depart.get(s.id)
            if semaine is None or not (0 <= semaine < weeks):
                continue
            rep = rep_of[s.id]
            if semaine in dom_set_by_rep[rep] and len(dom_list_by_rep[rep]) > 1 and rep not in hinted_reps:
                hinted_reps.add(rep)
                model.add_hint(week_var_rep[rep], semaine)
            if poids_stabilite > 0:
                ind_s = dans(s.id, semaine)
                if ind_s is None:
                    objective_terms.append(model.new_int_var(poids_stabilite, poids_stabilite, f"change_{s.id}"))
                elif not isinstance(ind_s, int):
                    change = model.new_bool_var(f"change_{s.id}")
                    model.add(change + ind_s == 1)
                    objective_terms.append(change * poids_stabilite)

    all_objective_terms = [*objective_terms, *termes_lissage, *termes_wspr, *termes_saeavoid]
    if all_objective_terms:
        model.minimize(cp_model.LinearExpr.sum(all_objective_terms))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit_seconds
    solver.parameters.num_search_workers = num_workers or default_num_workers()
    solver.parameters.random_seed = random_seed
    large_instance = len(sessions) >= 100
    if large_instance and all_objective_terms:
        solver.parameters.relative_gap_limit = 0.015
    if depart:
        status = _resoudre_avec_arret(
            solver, model, ArretSansProgres(minimum_s=3.5, proportion=0.25, amelioration_min_pct=0.008)
        )
    elif large_instance and all_objective_terms:
        status = _resoudre_avec_arret(
            solver, model, ArretSansProgres(minimum_s=4.5, proportion=0.25, amelioration_min_pct=0.008)
        )
    else:
        status = solver.solve(model)
    status_name = solver.status_name(status)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return WeekAssignmentResult(status=status_name)

    return WeekAssignmentResult(
        status=status_name,
        week_by_session={s.id: solver.value(week_var[s.id]) for s in sessions},
        objectif=int(solver.objective_value) if all_objective_terms else 0,
        cout_lissage=int(solver.value(cp_model.LinearExpr.sum(termes_lissage))) if termes_lissage else 0,
        objectif_par_famille=_objectif_par_famille(
            solver,
            objective_terms + termes_lissage,
            groupes_nommes={"wspr": termes_wspr, "saeavoidpen": termes_saeavoid},
        ),
        debuts_tenus=debuts_tenus,
        debuts_souples=debuts_souples,
    )


def _objectif_par_famille(
    solver: cp_model.CpSolver,
    termes: list,
    groupes_nommes: dict[str, list] | None = None,
) -> dict[str, int]:
    """Ce que chaque famille de pénalités coûte dans la solution retenue. La
    famille est le préfixe du nom de la variable du terme (`lisse_`, `wspr_`…)."""
    familles: Counter[str] = Counter()
    for terme in termes:
        valeur = terme if isinstance(terme, int) else int(solver.value(terme))
        if valeur:
            nom = re.search(r"[A-Za-zé]+", str(terme))
            familles[nom.group(0) if nom else "?"] += valeur
    if groupes_nommes:
        for famille, groupe in groupes_nommes.items():
            total = sum(t if isinstance(t, int) else int(solver.value(t)) for t in groupe)
            if total:
                familles[famille] += total
    return dict(familles.most_common())


def _fenetres_des_modules(
    sessions: list[SessionToPlace],
) -> dict[tuple[str, str, str], tuple[float, float]]:
    """La part du semestre que vise chaque module `(code, semestre, parcours)`
    tenu par une relation « avant » ou « après » un autre.

    Un module qui doit être fini avant qu'un autre commence vise le début du
    semestre, l'autre la fin, chacun en proportion de ses séances et de celles
    de la plus longue chaîne qui le précède ou le suit. Sans cela les deux
    visaient tout le semestre : le lissage par module demandait exactement
    l'entrelacement que la relation d'ordre pénalise.
    """
    poids: Counter[tuple[str, str, str]] = Counter()
    for s in sessions:
        poids[(s.course_code, s.semestre, s.parcours)] += 1
    suivants: dict[tuple, set[tuple]] = defaultdict(set)
    precedents: dict[tuple, set[tuple]] = defaultdict(set)
    for s in sessions:
        for raw in s.metadata.get("ordonnancement") or []:
            position = str(raw.get("position", ""))
            cible = (str(raw.get("target_course_code", "")), str(raw.get("semestre", s.semestre)), s.parcours)
            source = (s.course_code, cible[1], s.parcours)
            if position not in ("before", "after") or cible not in poids or source not in poids or cible == source:
                continue
            premier, second = (source, cible) if position == "before" else (cible, source)
            suivants[premier].add(second)
            precedents[second].add(premier)

    def chaine(module: tuple, voisins: dict[tuple, set[tuple]], vus: dict[tuple, int], pile: set[tuple]) -> int:
        """Séances de la plus longue chaîne de ce côté du module."""
        if module in vus:
            return vus[module]
        if module in pile:  # relations en boucle : on ne tourne pas en rond
            return 0
        pile.add(module)
        longueur = max(
            (poids[v] + chaine(v, voisins, vus, pile) for v in voisins.get(module, ())), default=0
        )
        pile.discard(module)
        vus[module] = longueur
        return longueur

    avant: dict[tuple, int] = {}
    apres: dict[tuple, int] = {}
    fenetres: dict[tuple[str, str, str], tuple[float, float]] = {}
    for module in set(suivants) | set(precedents):
        a = chaine(module, precedents, avant, set())
        b = chaine(module, suivants, apres, set())
        total = a + poids[module] + b
        fenetres[module] = (a / total, (a + poids[module]) / total)
    return fenetres


@dataclass(frozen=True)
class ArretSansProgres:
    """
    Arrêt anticipé d'une recherche qui n'avance plus.

    Mesuré le 17/11/2026 sur le semestre pair : chaque semaine a une solution
    en moins de deux secondes, puis CP-SAT attend la limite de temps sans
    pouvoir PROUVER qu'il n'y a pas mieux — 35 minutes d'attente sur un run de
    54. La limite de temps reste le plafond ; on s'arrête avant si la meilleure
    solution n'a pas bougé depuis `max(minimum_s, proportion × temps mis à la
    trouver)`. La proportion laisse d'autant plus de temps qu'une semaine a mis
    longtemps à s'améliorer : une semaine difficile n'est pas coupée court.

    Ne touche à aucune règle : seules les préférences (trous, créneaux de bord,
    salles uniques) peuvent y perdre, et seulement si une amélioration serait
    arrivée après un long silence.
    """

    minimum_s: float = 6.0
    proportion: float = 1.0
    # Abandon d'une recherche qui n'a TOUJOURS aucune solution après ce délai
    # (None = jamais). Réservé à la passe large, où chaque semaine n'a que
    # deux workers : mesuré le 01/12/2026, une semaine faisable y a sa
    # première solution en moins de deux secondes, alors qu'une semaine
    # impossible n'y est jamais prouvée (72 s sans réponse à 2 workers, preuve
    # en 4 s à 4 workers). Autant la rendre tout de suite à la reprise à pleine
    # puissance, cf. `solve_decomposed::_solve_weeks`.
    sans_solution_s: float | None = None
    # Amélioration relative minimale pour réinitialiser le chronomètre de stagnation
    # (0.0 = toute baisse réinitialise ; ex. 0.005 = ignore le bruit < 0,5 %).
    amelioration_min_pct: float = 0.0

    def delai(self, age_derniere_solution: float) -> float:
        return max(self.minimum_s, self.proportion * age_derniere_solution)

    def doit_arreter(self, ecoule: float, derniere_solution: float | None) -> bool:
        """`ecoule` : secondes depuis le début ; `derniere_solution` : instant
        (même repère) de la dernière amélioration, None s'il n'y en a aucune."""
        if derniere_solution is None:
            return self.sans_solution_s is not None and ecoule >= self.sans_solution_s
        return ecoule - derniere_solution >= self.delai(derniere_solution)


class _SuiviDesSolutions(cp_model.CpSolverSolutionCallback):
    def __init__(self, amelioration_min_pct: float = 0.0) -> None:
        super().__init__()
        self.debut = time.monotonic()
        self.derniere: float | None = None
        self.amelioration_min_pct = amelioration_min_pct
        self._meilleur_ref: float | None = None

    def on_solution_callback(self) -> None:
        if self.amelioration_min_pct <= 0.0:
            self.derniere = time.monotonic()
            return
        obj = self.ObjectiveValue()
        if self._meilleur_ref is None:
            self._meilleur_ref = obj
            self.derniere = time.monotonic()
            return
        gain = self._meilleur_ref - obj
        seuil = abs(self._meilleur_ref) * self.amelioration_min_pct
        if gain > seuil and gain > 0:
            self._meilleur_ref = obj
            self.derniere = time.monotonic()


def _resoudre_avec_arret(
    solver: cp_model.CpSolver, model: cp_model.CpModel, regle: ArretSansProgres
) -> object:
    """`solver.solve(model)`, interrompu dès que la règle d'arrêt est remplie.

    Une sentinelle surveille l'heure de la dernière amélioration : le rappel de
    CP-SAT seul ne suffirait pas, il n'est appelé que quand une solution
    arrive — or c'est justement leur absence qu'on guette.
    """
    suivi = _SuiviDesSolutions(regle.amelioration_min_pct)
    fini = threading.Event()

    def _surveiller() -> None:
        while not fini.wait(0.2):
            derniere = suivi.derniere
            if regle.doit_arreter(
                time.monotonic() - suivi.debut,
                None if derniere is None else derniere - suivi.debut,
            ):
                solver.stop_search()
                return

    sentinelle = threading.Thread(target=_surveiller, daemon=True)
    sentinelle.start()
    try:
        return solver.solve(model, suivi)
    finally:
        fini.set()
        sentinelle.join()


def _slice_calendar(calendar: AcademicCalendar, absolute_week: int, num_weeks: int = 1) -> AcademicCalendar:
    """
    Calendrier réduit à `num_weeks` semaine(s) CONSÉCUTIVE(S) à partir de
    l'index absolu `absolute_week` (0-based depuis `calendar.teaching_mondays[0]`)
    — permet de réutiliser telles quelles les fonctions de contrainte
    existantes qui attendent `calendar.teaching_mondays` (jours fériés, dispos
    enseignants par date, présence FC) sans dupliquer leur logique pour un
    sous-problème d'une ou deux semaines. `teaching_mondays` est déjà
    contigu par construction, donc une simple tranche suffit.
    """
    mondays = calendar.teaching_mondays[absolute_week : absolute_week + num_weeks]
    return replace(calendar, teaching_mondays=mondays)


def _apply_sae_sanctuarization_for_week(
    model: cp_model.CpModel,
    week_sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    blocked_days_by_parcours_week: dict[str, set[tuple[int, int]]],
    blocked_days_by_group_week: dict[str, set[tuple[int, int]]] | None = None,
    *,
    domains: dict[str, set[int]] | None = None,
) -> None:
    """
    Version « étage 3 » de `add_sae_sanctuarization_constraints`, prenant en
    entrée des jours DÉJÀ résolus par parcours (calculés une fois pour tout
    le semestre dans `solve_decomposed`, cf. commentaire là-bas) plutôt que de
    re-dériver le blocage à partir des séances SAE présentes CETTE semaine —
    la présence effective d'une séance WSxxx dans le lot hebdomadaire n'a
    aucune raison de coïncider avec ses vraies dates calendaires (l'étage 2 ne
    contraint pas sa semaine, volontairement, cf. §14 pour l'historique).

    `blocked_days_by_parcours_week` : (semaine LOCALE 0..num_weeks-1, jour) —
    pas juste `jour` (bug corrigé : un lot à plusieurs semaines jointes
    bloquait auparavant implicitement le même jour dans TOUTES ses semaines
    locales, faute de distinguer laquelle).

    `blocked_days_by_group_week` : même chose au grain du `group_id`, pour les
    SAE que le fichier officiel ne date que pour une partie de la promotion
    (ex. WS502D, groupe TD AB) — bloquer tout le parcours priverait les autres
    groupes d'une journée sans raison.
    """
    by_group = blocked_days_by_group_week or {}
    for s in week_sessions:
        if s.is_unplaced_sae:
            continue
        blocked = set(blocked_days_by_parcours_week.get(s.parcours) or ())
        for gid in s.group_ids:
            blocked |= by_group.get(gid) or set()
        if not blocked:
            continue
        if domains is not None:
            dom = domains[s.id]
            for local_week, day in blocked:
                base = local_week * SLOTS_PER_WEEK + day * SLOTS_PER_DAY
                dom.difference_update(range(base, base + SLOTS_PER_DAY))
            continue
        start = session_starts[s.id]
        for local_week, day in blocked:
            base = local_week * SLOTS_PER_WEEK + day * SLOTS_PER_DAY
            for slot in range(SLOTS_PER_DAY):
                model.add(start != base + slot)


def solve_week_detail(
    week_sessions: list[SessionToPlace],
    absolute_week: int,
    *,
    teacher_availability: list[TeacherAvailability] | None,
    calendar: AcademicCalendar,
    student_presences: list[StudentPresence] | None,
    groups: list[Group],
    blocked_days_by_parcours_week: dict[str, set[tuple[int, int]]] | None,
    duos: list[TeacherDuo] | None,
    blocked_days_by_group_week: dict[str, set[tuple[int, int]]] | None = None,
    enforce_student_cohort: bool = True,
    time_limit_seconds: float = 90,
    num_workers: int | None = None,
    random_seed: int = 2027,
    hints: dict[str, int] | None = None,
    planning_event_blocked_local: dict[str, set[tuple[int, int, int]]] | None = None,
    num_weeks: int = 1,
    fixed: dict[str, int] | None = None,
    allowed_weeks: dict[str, set[int]] | None = None,
    teacher_weekly_cap_slots: int | None = None,
    sae_supervisor_dates: dict[str, set] | None = None,
    sae_supervisor_weight: int = 300,
    # Répartition des CM sur la semaine plutôt que concentrés sur un seul jour
    # (retour utilisateur 27/08/2026, en regardant le run réel : « pour les
    # S1 c'est juste impossible ils ont des journées entières de CM » — une
    # journée BUT1 vue en production : 6 CM d'affilée, 5 matières
    # différentes). 0 = désactivé (comportement d'avant ce correctif), pour
    # ne rien changer au run principal tant que ce n'est pas explicitement
    # demandé — cf. `scripts/polish_run.py`, qui l'active pour sa passe de
    # rééquilibrage ciblée.
    cm_spread_weight: int = 0,
    cm_spread_threshold: int = 2,
    # Regroupement de deux cours sur les mêmes journées (l'inverse du terme
    # ci-dessus) — ex. BUT3-DEV-FC, WRA507D + WSA501D : présence limitée à
    # l'IUT, autant remplir la journée plutôt que fragmenter. Vide/poids nul
    # = désactivé.
    course_grouping_pairs: list[tuple[str, str]] | None = None,
    course_grouping_weight: int = 0,
    # Dernier recours (12/08/2026, cf. `_solve_week_with_retry::long_budget`)
    # : arrête CP-SAT dès la PREMIÈRE solution FAISABLE trouvée, sans
    # chercher à l'améliorer sur les objectifs mous (trous, créneaux bord,
    # remplissage midi...). Quand on lutte pour éviter un `PARTIAL_WEEKS_
    # FAILED`, une semaine placée mais un peu moins "jolie" vaut infiniment
    # mieux qu'une semaine non placée du tout — et laisser CP-SAT chercher
    # l'optimum consomme tout le budget à optimiser une semaine qu'il a
    # peut-être déjà résolue dans les toutes premières secondes. Jamais
    # utilisé en routine (fixed=False par défaut, résolution normale = la
    # meilleure semaine possible).
    stop_at_first_solution: bool = False,
    # Salles uniques (Studio, A.018, amphi…) : `(exigences, salles libres par
    # créneau)` pour CETTE semaine, cf. `solver/salles_rares.py`. Une seule
    # semaine à la fois (ignoré pour une régénération jointe).
    salles_rares_locales: tuple[dict[str, str], dict[str, list[int]]] | None = None,
    # Arrêt anticipé (cf. `ArretSansProgres`) : None = chercher jusqu'à la
    # limite de temps, comme avant le 01/12/2026.
    arret_sans_progres: ArretSansProgres | None = None,
    # Préférences de la journée des étudiants ; None = celles du groupe de
    # semestres (réglage de l'écran, sinon celles d'origine).
    journee_etudiant: "Preferences | None" = None,
) -> tuple[str, dict[str, int]]:
    """
    Étage 3 : placement jour/créneau à pleine fidélité, pour les séances d'UNE
    semaine (déjà figée par `assign_weeks`), ou de `num_weeks` semaines
    CONSÉCUTIVES jointes (régénération manuelle "cette semaine + la
    suivante", cf. plan "gestion manuelle du planning" — une séance peut
    alors changer de semaine locale, contrairement au cas normal). Mêmes
    règles que le modèle joint (`TimetableSolver._build_hard_model`),
    réutilisées telles quelles — seule la taille du sous-problème change.

    `fixed` : session_id -> créneau LOCAL (0..SLOTS_PER_WEEK*num_weeks-1) à
    figer (séances verrouillées dans la portée régénérée — incluses dans le
    modèle pour compter dans les NoOverlap, mais jamais déplacées).
    `allowed_weeks` : session_id -> semaines LOCALES (0..num_weeks-1)
    admissibles (borne l'ordre pédagogique face à des voisins hors fenêtre,
    cf. `_movable_bounds`) ; ignoré pour les séances déjà dans `fixed`.

    `sae_supervisor_dates` : repli MOU de l'indisponibilité référent SAE
    (cf. docs/DATA.md §48.2 puis §49) — pénalité, pas interdiction ; utilisé
    UNIQUEMENT quand `enforce_sae_supervisor_availability=False` côté
    `solve_decomposed` (sinon ces dates sont déjà dures via
    `teacher_availability`, ce paramètre reste alors vide).

    Retourne `(status, {session_id: index_local_0..SLOTS_PER_WEEK*num_weeks-1})`.
    """
    if not week_sessions:
        return "NO_SESSIONS", {}

    horizon = SLOTS_PER_WEEK * num_weeks
    if horizon <= 60:
        return _solve_week_detail_time_indexed(
            week_sessions,
            absolute_week,
            teacher_availability=teacher_availability,
            calendar=calendar,
            student_presences=student_presences,
            groups=groups,
            blocked_days_by_parcours_week=blocked_days_by_parcours_week,
            duos=duos,
            blocked_days_by_group_week=blocked_days_by_group_week,
            enforce_student_cohort=enforce_student_cohort,
            time_limit_seconds=time_limit_seconds,
            num_workers=num_workers,
            random_seed=random_seed,
            hints=hints,
            planning_event_blocked_local=planning_event_blocked_local,
            num_weeks=num_weeks,
            fixed=fixed,
            allowed_weeks=allowed_weeks,
            teacher_weekly_cap_slots=teacher_weekly_cap_slots,
            sae_supervisor_dates=sae_supervisor_dates,
            sae_supervisor_weight=sae_supervisor_weight,
            cm_spread_weight=cm_spread_weight,
            cm_spread_threshold=cm_spread_threshold,
            course_grouping_pairs=course_grouping_pairs,
            course_grouping_weight=course_grouping_weight,
            stop_at_first_solution=stop_at_first_solution,
            salles_rares_locales=salles_rares_locales,
            arret_sans_progres=arret_sans_progres,
            journee_etudiant=journee_etudiant,
        )

    model = cp_model.CpModel()
    session_starts = {
        s.id: model.new_int_var(0, horizon - 1, f"t_{s.id}") for s in week_sessions
    }

    fixed = fixed or {}
    for session_id, t in fixed.items():
        if session_id in session_starts and 0 <= t < horizon:
            model.add(session_starts[session_id] == t)

    if allowed_weeks:
        for session_id, weeks_ok in allowed_weeks.items():
            if session_id not in session_starts or session_id in fixed or not weeks_ok:
                continue
            allowed_times = [t for t in range(horizon) if t // SLOTS_PER_WEEK in weeks_ok]
            if allowed_times:
                model.add_allowed_assignments([session_starts[session_id]], [[t] for t in allowed_times])

    if hints:
        for s in week_sessions:
            h = hints.get(s.id)
            if h is not None and 0 <= h < horizon:
                model.add_hint(session_starts[s.id], h)

    add_duration_domain_constraints(model, week_sessions, session_starts, num_weeks)
    add_student_and_teacher_no_overlap(
        model, week_sessions, session_starts, groups, enforce_student_cohort=enforce_student_cohort
    )
    add_pedagogical_sequence_constraints(model, week_sessions, session_starts, groups)
    # Ordre pédagogique VU PAR L'ÉTUDIANT (CM promo vs TD/TP sous-groupe) : la
    # ligne au-dessus n'ordonne que les séances du même `group_id` brut, donc
    # jamais un CM face aux TD/TP qui l'entourent. Ici, dur — les deux séances
    # sont dans la même semaine, les ordonner ne coûte quasiment rien ; la
    # relation INTER-semaines est portée en pénalité graduée par l'étage 2
    # (`assign_weeks`). Cf. `cohort_sequence_pairs`.
    add_cohort_sequence_constraints(model, week_sessions, session_starts, groups)
    # Les TP d'un même TD en sont au même point quand le TD a lieu.
    add_tp_au_meme_niveau_constraints(model, week_sessions, session_starts, groups)
    add_thursday_afternoon_pac_lock(model, week_sessions, session_starts, num_weeks)

    sliced_calendar = _slice_calendar(calendar, absolute_week, num_weeks)
    add_blocked_calendar_constraints(model, session_starts, sliced_calendar, num_weeks)

    if planning_event_blocked_local:
        # (semaine locale, jour, slot) attendu directement par
        # `add_planning_event_block_constraints` (grain du créneau, cf.
        # docstring — retour utilisateur : créneaux affichés mais pas bloqués).
        add_planning_event_block_constraints(
            model, week_sessions, session_starts, planning_event_blocked_local, num_weeks
        )

    # Fenêtres de dates par séance, au grain du JOUR (l'étage 2 n'a borné que
    # la semaine) — cf. le commentaire dans `assign_weeks`.
    add_session_date_window_constraints(
        model,
        week_sessions,
        session_starts,
        list(_session_date_windows(Path(__file__).resolve().parents[3] / "data" / "config")),
        sliced_calendar,
        0,
        num_weeks,
    )

    if teacher_availability:
        add_teacher_availability_constraints(
            model, week_sessions, session_starts, teacher_availability, num_weeks,
            calendar=sliced_calendar, week_offset=0,
        )

    if student_presences:
        add_student_presence_constraints(
            model, week_sessions, session_starts, student_presences, sliced_calendar, 0, num_weeks
        )

    if blocked_days_by_parcours_week or blocked_days_by_group_week:
        _apply_sae_sanctuarization_for_week(
            model,
            week_sessions,
            session_starts,
            blocked_days_by_parcours_week or {},
            blocked_days_by_group_week,
        )

    if duos:
        add_duo_synchronized_rare_room_constraints(model, week_sessions, session_starts, duos)

    if num_weeks > 1 and teacher_weekly_cap_slots:
        # Le plafond hebdo enseignant n'est garanti par l'étage 2
        # (`assign_weeks`) que tant qu'une séance ne change pas de semaine —
        # une régénération jointe sur plusieurs semaines doit le refaire
        # respecter localement (cf. `add_teacher_weekly_hour_cap_constraints`).
        add_teacher_weekly_hour_cap_constraints(
            model, week_sessions, session_starts, num_weeks, cap_slots=teacher_weekly_cap_slots
        )

    objective_terms: list[cp_model.IntVar] = []
    objective_terms += add_avoid_zone_penalties(model, week_sessions, session_starts, 15)
    objective_terms += add_midday_fill_penalties(model, week_sessions, session_starts, 8)
    # TD avant TP : préférence forte (cf. `paires_td_avant_tp`).
    objective_terms += add_td_avant_tp_penalties(
        model, week_sessions, session_starts, groups, POIDS_TD_AVANT_TP
    )
    # Retour utilisateur (07/08/2026) : lisser au maximum les emplois du
    # temps de 3e année — éviter les créneaux 8h/17h n'importe quel jour
    # (préférence forte), et si possible finir à 15h30 (préférence plus
    # faible, cf. `add_edge_slot_penalties`). Scopé à `annee == "BUT3"`
    # uniquement, ne change rien pour BUT1/BUT2.
    but3_sessions = [s for s in week_sessions if s.annee == "BUT3"]
    objective_terms += add_edge_slot_penalties(model, but3_sessions, session_starts, 25, 10)
    if sae_supervisor_dates:
        objective_terms += add_sae_supervisor_soft_penalties(
            model, week_sessions, session_starts, sae_supervisor_dates,
            sliced_calendar, 0, num_weeks, sae_supervisor_weight,
        )
    # La journée des étudiants, par cohorte et sur toutes les semaines (cf.
    # `solver/journee_etudiant.py`) : trous, jours de présence, séance seule,
    # lundi 8 h, vendredi après-midi, journées trop longues. Remplace la
    # pénalité de trous par groupe, coupée au-delà de 150 séances.
    from cal_iut.solver.journee_etudiant import (
        add_journee_etudiant_penalties,
        preferences_du_semestre,
    )

    objective_terms += add_journee_etudiant_penalties(
        model, week_sessions, session_starts, groups, num_weeks,
        journee_etudiant
        or preferences_du_semestre(next((s.semestre for s in week_sessions), None)),
        planning_event_blocked_local,
    )

    # Enseignants dont on veut une journée compacte (réglage « compacter la
    # journée », ex. Olivier Lasnier) : pénalité de trous par enseignant, sans
    # le plafond de 150 séances, car ne portant que sur ses propres séances. Le
    # créneau 11h-12h30 et celui de 14h sont voisins dans l'index : la pause
    # méridienne ne compte donc pas comme un trou.
    compacts = {a.teacher_code for a in teacher_availability or [] if a.compacter_journee}
    if compacts:
        enseignant_sessions: dict[str, list[str]] = defaultdict(list)
        for s in week_sessions:
            for code in s.teacher_codes:
                if code in compacts:
                    enseignant_sessions[f"ENS:{code}"].append(s.id)
        objective_terms += add_intra_day_gap_penalties(
            model, session_starts, enseignant_sessions, num_weeks, POIDS_JOURNEE_COMPACTE
        )
        from cal_iut.solver.journee_enseignant import poids_jours_presence_du_semestre

        objective_terms += add_jours_presence_penalties(
            model, week_sessions, session_starts, num_weeks,
            poids_jours_presence_du_semestre(next((s.semestre for s in week_sessions), None)),
            compacts,
        )

    # Pas de journée où un enseignant ne vient que pour un créneau d'1 h 30 :
    # préférence pour tous, au poids du groupe de semestres.
    from cal_iut.solver.journee_enseignant import poids_du_semestre

    objective_terms += add_journee_a_une_seance_penalties(
        model, week_sessions, session_starts, num_weeks,
        poids_du_semestre(next((s.semestre for s in week_sessions), None)),
    )

    # Pas de journée étirée (8 h, 9 h 30 puis 17 h) : chaque créneau vide au-delà
    # du premier coûte, pour tous sauf ceux qui ont déjà la journée compacte.
    from cal_iut.solver.journee_enseignant import poids_etiree_du_semestre

    objective_terms += add_journee_etiree_penalties(
        model, week_sessions, session_starts, num_weeks,
        poids_etiree_du_semestre(next((s.semestre for s in week_sessions), None)),
        exclus=compacts,
    )

    if salles_rares_locales and num_weeks == 1:
        from cal_iut.solver.salles_rares import add_rare_room_penalties

        objective_terms += add_rare_room_penalties(
            model, week_sessions, session_starts, salles_rares_locales[0], salles_rares_locales[1]
        )

    if cm_spread_weight > 0:
        objective_terms += add_cm_spread_penalties(
            model, week_sessions, session_starts, groups, num_weeks, cm_spread_weight, cm_spread_threshold
        )
    if course_grouping_weight > 0 and course_grouping_pairs and num_weeks == 1:
        # `add_course_grouping_penalties` suppose un horizon LOCAL à une seule
        # semaine (cf. sa docstring) — jamais utilisé sur une régénération
        # jointe de plusieurs semaines.
        objective_terms += add_course_grouping_penalties(
            model, week_sessions, session_starts, course_grouping_pairs, course_grouping_weight
        )

    if objective_terms:
        model.minimize(sum(objective_terms))
    else:
        model.minimize(0)

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit_seconds
    solver.parameters.num_search_workers = num_workers or default_num_workers()
    solver.parameters.random_seed = random_seed
    if stop_at_first_solution:
        solver.parameters.stop_after_first_solution = True
    if arret_sans_progres is not None and not stop_at_first_solution:
        status = _resoudre_avec_arret(solver, model, arret_sans_progres)
    else:
        status = solver.solve(model)
    status_name = solver.status_name(status)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return status_name, {}

    return status_name, {s.id: solver.value(session_starts[s.id]) for s in week_sessions}


def _solve_week_detail_time_indexed(
    week_sessions: list[SessionToPlace],
    absolute_week: int,
    *,
    teacher_availability: list[TeacherAvailability] | None,
    calendar: AcademicCalendar,
    student_presences: list[StudentPresence] | None,
    groups: list[Group],
    blocked_days_by_parcours_week: dict[str, set[tuple[int, int]]] | None,
    duos: list[TeacherDuo] | None,
    blocked_days_by_group_week: dict[str, set[tuple[int, int]]] | None = None,
    enforce_student_cohort: bool = True,
    time_limit_seconds: float = 90,
    num_workers: int | None = None,
    random_seed: int = 2027,
    hints: dict[str, int] | None = None,
    planning_event_blocked_local: dict[str, set[tuple[int, int, int]]] | None = None,
    num_weeks: int = 1,
    fixed: dict[str, int] | None = None,
    allowed_weeks: dict[str, set[int]] | None = None,
    teacher_weekly_cap_slots: int | None = None,
    sae_supervisor_dates: dict[str, set] | None = None,
    sae_supervisor_weight: int = 300,
    cm_spread_weight: int = 0,
    cm_spread_threshold: int = 2,
    course_grouping_pairs: list[tuple[str, str]] | None = None,
    course_grouping_weight: int = 0,
    stop_at_first_solution: bool = False,
    salles_rares_locales: tuple[dict[str, str], dict[str, list[int]]] | None = None,
    arret_sans_progres: ArretSansProgres | None = None,
    journee_etudiant: "Preferences | None" = None,
) -> tuple[str, dict[str, int]]:
    """Voie rapide unifiée de l'étage 3 (horizon <= 60) : un seul jeu de
    booléens `slot_bools` sur domaines élagués partagé par les cliques
    NoOverlap et toutes les pénalités."""
    horizon = SLOTS_PER_WEEK * num_weeks
    model = cp_model.CpModel()
    domains: dict[str, set[int]] = {s.id: set(range(horizon)) for s in week_sessions}
    durations: dict[str, int] = {s.id: max(1, s.duration_slots) for s in week_sessions}

    fixed = fixed or {}
    for session_id, t in fixed.items():
        if session_id in domains and 0 <= t < horizon:
            domains[session_id] = {t}

    if allowed_weeks:
        for session_id, weeks_ok in allowed_weeks.items():
            if session_id not in domains or session_id in fixed or not weeks_ok:
                continue
            allowed_times = {t for t in range(horizon) if t // SLOTS_PER_WEEK in weeks_ok}
            if allowed_times:
                domains[session_id] &= allowed_times

    sliced_calendar = _slice_calendar(calendar, absolute_week, num_weeks)
    prec_edges: list[tuple[str, str]] = []
    duo_pairs_by_room: dict[tuple[str, str], list[tuple[str, str]]] = {}

    add_duration_domain_constraints(model, week_sessions, {}, num_weeks, domains=domains)
    add_pedagogical_sequence_constraints(model, week_sessions, {}, groups, edges_out=prec_edges)
    add_cohort_sequence_constraints(
        model, week_sessions, {}, groups, edges_out=prec_edges, active_ids=set(domains)
    )
    add_thursday_afternoon_pac_lock(model, week_sessions, {}, num_weeks, domains=domains)
    add_blocked_calendar_constraints(model, {}, sliced_calendar, num_weeks, domains=domains)
    if planning_event_blocked_local:
        add_planning_event_block_constraints(
            model, week_sessions, {}, planning_event_blocked_local, num_weeks, domains=domains
        )
    add_session_date_window_constraints(
        model, week_sessions, {},
        list(_session_date_windows(Path(__file__).resolve().parents[3] / "data" / "config")),
        sliced_calendar, 0, num_weeks, domains=domains,
    )
    if teacher_availability:
        add_teacher_availability_constraints(
            model, week_sessions, {}, teacher_availability, num_weeks,
            calendar=sliced_calendar, week_offset=0, domains=domains,
        )
    if student_presences:
        add_student_presence_constraints(
            model, week_sessions, {}, student_presences, sliced_calendar, 0, num_weeks, domains=domains
        )
    if blocked_days_by_parcours_week or blocked_days_by_group_week:
        _apply_sae_sanctuarization_for_week(
            model, week_sessions, {},
            blocked_days_by_parcours_week or {}, blocked_days_by_group_week, domains=domains,
        )
    if duos:
        add_duo_synchronized_rare_room_constraints(
            model, week_sessions, {}, duos, pairs_by_room_out=duo_pairs_by_room
        )

    if any(not d for d in domains.values()):
        return "INFEASIBLE", {}

    # Fusion Union-Find des duos synchronisés
    parent: dict[str, str] = {s.id: s.id for s in week_sessions}

    def _find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for pairs in duo_pairs_by_room.values():
        for sid1, sid2 in pairs:
            r1, r2 = _find(sid1), _find(sid2)
            if r1 != r2:
                parent[r2] = r1
                domains[r1] &= domains[r2]
                if not domains[r1]:
                    return "INFEASIBLE", {}

    rep_of = {s.id: _find(s.id) for s in week_sessions}
    dom_list_by_rep: dict[str, list[int]] = {}
    lo_rep: dict[str, int] = {}
    hi_rep: dict[str, int] = {}
    for rep in dict.fromkeys(rep_of.values()):
        dl = sorted(domains[rep])
        if not dl:
            return "INFEASIBLE", {}
        dom_list_by_rep[rep] = dl
        lo_rep[rep] = dl[0]
        hi_rep[rep] = dl[-1]

    # Propagation en point fixe des bornes sur les arêtes d'ordre strict (<)
    edges_rep: list[tuple[str, str]] = []
    for a, b in prec_edges:
        ra, rb = rep_of[a], rep_of[b]
        if ra == rb:
            return "INFEASIBLE", {}
        edges_rep.append((ra, rb))
    edges_rep = list(dict.fromkeys(edges_rep))

    changed = True
    iters = 0
    max_iters = len(dom_list_by_rep) + 2
    while changed and iters < max_iters:
        changed = False
        iters += 1
        for ra, rb in edges_rep:
            if lo_rep[rb] <= lo_rep[ra]:
                lo_rep[rb] = lo_rep[ra] + 1
                changed = True
            if hi_rep[ra] >= hi_rep[rb]:
                hi_rep[ra] = hi_rep[rb] - 1
                changed = True
    if changed:
        return "INFEASIBLE", {}

    dom_set_by_rep: dict[str, set[int]] = {}
    for rep, dl in dom_list_by_rep.items():
        lo, hi = lo_rep[rep], hi_rep[rep]
        if lo > hi:
            return "INFEASIBLE", {}
        trimmed = [t for t in dl if lo <= t <= hi]
        if not trimmed:
            return "INFEASIBLE", {}
        dom_list_by_rep[rep] = trimmed
        dom_set_by_rep[rep] = set(trimmed)
        lo_rep[rep] = trimmed[0]
        hi_rep[rep] = trimmed[-1]

    # Contrôle capacité par principe des tiroirs avant création de variables.
    by_teacher_sessions: dict[str, list[SessionToPlace]] = defaultdict(list)
    for s in week_sessions:
        for tid in s.teacher_codes:
            by_teacher_sessions[tid].append(s)

    resource_groups: list[list[SessionToPlace]] = list(by_teacher_sessions.values())
    if enforce_student_cohort and groups:
        cohorts = build_student_cohorts(groups)
        cohorts_by_gid: dict[str, list[str]] = defaultdict(list)
        for rk, gids in cohorts.items():
            for gid in gids:
                cohorts_by_gid[gid].append(rk)
        by_cohort: dict[str, list[SessionToPlace]] = {rk: [] for rk in cohorts}
        for s in week_sessions:
            matched: set[str] = set()
            for gid in s.group_ids:
                for rk in cohorts_by_gid.get(gid, ()):
                    matched.add(rk)
            for rk in matched:
                by_cohort[rk].append(s)
        resource_groups.extend(by_cohort.values())
    else:
        by_group: dict[str, list[SessionToPlace]] = defaultdict(list)
        for s in week_sessions:
            for gid in s.group_ids:
                by_group[gid].append(s)
        resource_groups.extend(by_group.values())

    for res_sessions in resource_groups:
        if len(res_sessions) < 2:
            continue
        needed_slots = sum(durations[s.id] for s in res_sessions)
        coverable: set[int] = set()
        for s in res_sessions:
            dur = durations[s.id]
            for t0 in dom_list_by_rep[rep_of[s.id]]:
                coverable.update(range(t0, t0 + dur))
        if needed_slots > len(coverable):
            return "INFEASIBLE", {}

    # Création de l'unique jeu de booléens time-indexed x[(rep, t)]
    x_rep: dict[tuple[str, int], cp_model.IntVar | int] = {}
    session_starts_rep: dict[str, cp_model.IntVar] = {}
    for rep, dl in dom_list_by_rep.items():
        if len(dl) == 1:
            t0 = dl[0]
            x_rep[(rep, t0)] = 1
            session_starts_rep[rep] = model.new_constant(t0)
        else:
            bvars = [model.new_bool_var(f"x_{rep}_{t}") for t in dl]
            model.add_exactly_one(bvars)
            for t, bv in zip(dl, bvars):
                x_rep[(rep, t)] = bv
            sv = model.new_int_var_from_domain(cp_model.Domain.from_values(dl), f"t_{rep}")
            model.add(sv == cp_model.LinearExpr.weighted_sum(bvars, dl))
            session_starts_rep[rep] = sv

    session_starts: dict[str, cp_model.IntVar] = {s.id: session_starts_rep[rep_of[s.id]] for s in week_sessions}
    slot_bools: dict[tuple[str, int], cp_model.IntVar | int] = {}
    for s in week_sessions:
        rep = rep_of[s.id]
        for t in dom_list_by_rep[rep]:
            slot_bools[(s.id, t)] = x_rep[(rep, t)]

    # Hints (au plus un par représentant variable)
    if hints:
        hinted_reps: set[str] = set()
        for s in week_sessions:
            h = hints.get(s.id)
            if h is None or not (0 <= h < horizon):
                continue
            rep = rep_of[s.id]
            if rep in hinted_reps or len(dom_list_by_rep[rep]) <= 1:
                continue
            if h in dom_set_by_rep[rep]:
                hinted_reps.add(rep)
                model.add_hint(session_starts_rep[rep], h)

    # Arêtes d'ordre strict (<) uniquement si domaines non déjà disjoints
    for ra, rb in edges_rep:
        if hi_rep[ra] >= lo_rep[rb]:
            model.add(session_starts_rep[ra] < session_starts_rep[rb])

    # Cliques exactes NoOverlap par créneau t (enseignants, cohortes/groupes, duos rares)
    def _post_slot_cliques(clique_lists: list[list[SessionToPlace]]) -> bool:
        for res_sessions in clique_lists:
            if len(res_sessions) < 2:
                continue
            by_slot: list[list[cp_model.IntVar | int]] = [[] for _ in range(horizon)]
            for s in res_sessions:
                rep = rep_of[s.id]
                dur = durations[s.id]
                for t0 in dom_list_by_rep[rep]:
                    var = x_rep[(rep, t0)]
                    for k in range(dur):
                        tk = t0 + k
                        if tk < horizon:
                            by_slot[tk].append(var)
            for vars_at_t in by_slot:
                if len(vars_at_t) < 2:
                    continue
                const_hits = sum(1 for v in vars_at_t if isinstance(v, int))
                if const_hits > 1:
                    return False
                bvars = [v for v in vars_at_t if not isinstance(v, int)]
                if const_hits == 1:
                    for bv in bvars:
                        model.add(bv == 0)
                elif len(bvars) >= 2:
                    if len({id(v) for v in bvars}) == len(bvars):
                        model.add_at_most_one(bvars)
                    else:
                        model.add(cp_model.LinearExpr.sum(bvars) <= 1)
        return True

    if not _post_slot_cliques(resource_groups):
        return "INFEASIBLE", {}

    for room_pair, pairs in duo_pairs_by_room.items():
        if len(room_pair) != 2 or len(pairs) < 2:
            continue
        duo_reps = [s_id for s_id, _ in pairs]
        # `add_duo_synchronized_rare_room_constraints` prend le 1er membre du duo.
        by_id = {s.id: s for s in week_sessions}
        duo_sessions = [by_id[sid] for sid in dict.fromkeys(duo_reps) if sid in by_id]
        if not _post_slot_cliques([duo_sessions]):
            return "INFEASIBLE", {}

    dom_set_by_sid = {s.id: dom_set_by_rep[rep_of[s.id]] for s in week_sessions}
    add_tp_au_meme_niveau_constraints(
        model, week_sessions, session_starts, groups, domains=dom_set_by_sid
    )

    if num_weeks > 1 and teacher_weekly_cap_slots:
        add_teacher_weekly_hour_cap_constraints(
            model, week_sessions, session_starts, num_weeks, cap_slots=teacher_weekly_cap_slots
        )

    objective_terms: list[cp_model.LinearExpr] = []
    if not stop_at_first_solution:
        # Regroupement des coûts unaires (avoid_zone 15, midday_fill 8, edge_slot BUT3 25/10, sae_supervisor_soft)
        unary_cost: dict[tuple[str, int], int] = defaultdict(int)
        monday_first = WeekDay.MONDAY.value * SLOTS_PER_DAY + TimeSlot.SLOT_08_0930.value
        friday_last = WeekDay.FRIDAY.value * SLOTS_PER_DAY + TimeSlot.SLOT_17_1830.value
        midday_dist = (2, 1, 0, 0, 1, 2)

        blocked_times_by_teacher: dict[str, set[int]] = {}
        if sae_supervisor_dates and sae_supervisor_weight > 0:
            for teacher, dates in sae_supervisor_dates.items():
                times: set[int] = set()
                for d in dates:
                    mapped = sliced_calendar.date_to_week_day(d)
                    if mapped is None:
                        continue
                    abs_week, day = mapped
                    if 0 <= abs_week < num_weeks:
                        base = abs_week * SLOTS_PER_WEEK + day * SLOTS_PER_DAY
                        times.update(range(base, base + SLOTS_PER_DAY))
                if times:
                    blocked_times_by_teacher[teacher] = times

        for s in week_sessions:
            rep = rep_of[s.id]
            dl = dom_list_by_rep[rep]
            is_but3 = s.annee == "BUT3"
            dur = durations[s.id]
            teacher_blocks = (
                [blocked_times_by_teacher[tc] for tc in s.teacher_codes if tc in blocked_times_by_teacher]
                if blocked_times_by_teacher and not s.is_unplaced_sae
                else []
            )
            for t in dl:
                siw = t % SLOTS_PER_WEEK
                sid_slot = t % SLOTS_PER_DAY
                cost = 8 * midday_dist[sid_slot]
                if siw == monday_first or siw == friday_last:
                    cost += 15
                if is_but3:
                    if sid_slot == TimeSlot.SLOT_08_0930.value or sid_slot == TimeSlot.SLOT_17_1830.value:
                        cost += 25
                    elif sid_slot == TimeSlot.SLOT_1530_17.value:
                        cost += 10
                for bt in teacher_blocks:
                    if any((t + k) in bt for k in range(dur)):
                        cost += sae_supervisor_weight
                if cost:
                    unary_cost[(rep, t)] += cost

        if unary_cost:
            u_vars = []
            u_coeffs = []
            u_const = 0
            for (rep, t), c in unary_cost.items():
                var = x_rep[(rep, t)]
                if isinstance(var, int):
                    u_const += c * var
                else:
                    u_vars.append(var)
                    u_coeffs.append(c)
            if u_vars:
                objective_terms.append(cp_model.LinearExpr.weighted_sum(u_vars, u_coeffs) + u_const)
            elif u_const:
                objective_terms.append(u_const)

        objective_terms += add_td_avant_tp_penalties(
            model, week_sessions, session_starts, groups, POIDS_TD_AVANT_TP, domains=dom_set_by_sid
        )

        from cal_iut.solver.journee_etudiant import (
            add_journee_etudiant_penalties,
            preferences_du_semestre,
        )

        objective_terms += add_journee_etudiant_penalties(
            model, week_sessions, session_starts, groups, num_weeks,
            journee_etudiant
            or preferences_du_semestre(next((s.semestre for s in week_sessions), None)),
            planning_event_blocked_local,
            slot_bools=slot_bools,
            assume_cohort_no_overlap=enforce_student_cohort and bool(groups),
        )

        compacts = {a.teacher_code for a in teacher_availability or [] if a.compacter_journee}
        if compacts:
            enseignant_sessions: dict[str, list[str]] = defaultdict(list)
            for s in week_sessions:
                for code in s.teacher_codes:
                    if code in compacts:
                        enseignant_sessions[f"ENS:{code}"].append(s.id)
            objective_terms += add_intra_day_gap_penalties(
                model, session_starts, enseignant_sessions, num_weeks, POIDS_JOURNEE_COMPACTE,
                slot_bools=slot_bools, durations=durations,
            )
            from cal_iut.solver.journee_enseignant import poids_jours_presence_du_semestre

            objective_terms += add_jours_presence_penalties(
                model, week_sessions, session_starts, num_weeks,
                poids_jours_presence_du_semestre(next((s.semestre for s in week_sessions), None)),
                compacts, slot_bools=slot_bools,
            )

        from cal_iut.solver.journee_enseignant import poids_du_semestre, poids_etiree_du_semestre

        semestre_ref = next((s.semestre for s in week_sessions), None)
        objective_terms += add_journee_a_une_seance_penalties(
            model, week_sessions, session_starts, num_weeks,
            poids_du_semestre(semestre_ref),
            slot_bools=slot_bools,
        )
        objective_terms += add_journee_etiree_penalties(
            model, week_sessions, session_starts, num_weeks,
            poids_etiree_du_semestre(semestre_ref),
            exclus=compacts,
            slot_bools=slot_bools,
        )

        if salles_rares_locales and num_weeks == 1:
            from cal_iut.solver.salles_rares import add_rare_room_penalties

            objective_terms += add_rare_room_penalties(
                model, week_sessions, session_starts,
                salles_rares_locales[0], salles_rares_locales[1],
                slot_bools=slot_bools,
            )

        if cm_spread_weight > 0:
            objective_terms += add_cm_spread_penalties(
                model, week_sessions, session_starts, groups, num_weeks, cm_spread_weight, cm_spread_threshold
            )
        if course_grouping_weight > 0 and course_grouping_pairs and num_weeks == 1:
            objective_terms += add_course_grouping_penalties(
                model, week_sessions, session_starts, course_grouping_pairs, course_grouping_weight
            )

        if objective_terms:
            model.minimize(cp_model.LinearExpr.sum(objective_terms))
        else:
            model.minimize(0)
    else:
        model.minimize(0)

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit_seconds
    solver.parameters.num_search_workers = num_workers or default_num_workers()
    solver.parameters.random_seed = random_seed
    if stop_at_first_solution:
        solver.parameters.stop_after_first_solution = True
    elif arret_sans_progres is not None and objective_terms:
        solver.parameters.relative_gap_limit = 0.01
    if arret_sans_progres is not None and not stop_at_first_solution:
        status = _resoudre_avec_arret(solver, model, arret_sans_progres)
    else:
        status = solver.solve(model)
    status_name = solver.status_name(status)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return status_name, {}

    return status_name, {s.id: solver.value(session_starts[s.id]) for s in week_sessions}


def _build_sequence_neighbors(
    sessions: list[SessionToPlace],
    groups: list[Group] | None = None,
    *,
    # Désactivable (27/08/2026) pour `scripts/polish_run.py` : la 3e source
    # (ordonnancement ENTRE cours, cf. plus bas) est une contrainte SOUPLE
    # côté solveur (poids 400, léger dépassement toléré) — l'imposer comme
    # borne DURE lors d'une réparation ciblée peut combiner deux léger
    # chevauchements par ailleurs acceptables en une fenêtre [lo,hi]
    # IMPOSSIBLE (lo > hi), alors qu'aucune des deux relations, prise seule,
    # n'est en violation dure. Vrai dans tous les autres appelants (la
    # complétion automatique, qui POSE des séances neuves, n'a pas ce
    # problème : rien n'y a encore de chevauchement à combiner).
    include_ordonnancement: bool = True,
) -> dict[str, tuple[list[str], list[str]]]:
    """
    session_id -> (ids devant le précéder, ids devant le suivre), utilisé par
    `_movable_bounds` pour le rééquilibrage post-échec sans dupliquer
    l'ordonnancement de l'étage 2.

    Deux sources, exactement celles que l'étage 2 fait respecter :
    - le même (cours, semestre, groupe brut) — ordre pédagogique littéral ;
    - les paires inter-granularités vues par une même cohorte étudiante
      (`cohort_sequence_pairs`, ex. CM promo ↔ TD d'un sous-groupe) quand
      `groups` est fourni. Sans elles, le rééquilibrage pouvait déplacer un CM
      APRÈS les TD qu'il doit précéder, cassant après coup une garantie que
      l'étage 2 venait d'obtenir — exactement le patron du bug corrigé le
      12/08/2026 sur les évaluations (cf. `_eval_after_content_bounds`).
    """
    # Séances du MÊME type (TD-TD, TP-TP) exemptées quand aucune progression
    # de contenu n'est déclarée pour ce cours — même correctif et même
    # justification que `assign_weeks` ci-dessus (retour utilisateur
    # 27/08/2026, Kyllian Bresson), pour que les bornes de rééquilibrage/
    # placement manuel restent cohérentes avec ce que le solveur impose
    # réellement.
    cours_avec_progression = _cours_avec_progression_declaree(Path(__file__).resolve().parents[3])
    by_group_course: dict[tuple[str, str, str], list[SessionToPlace]] = defaultdict(list)
    for s in sessions:
        if s.sequence_order is None:
            continue
        for gid in s.group_ids:
            by_group_course[(s.course_code, s.semestre, gid)].append(s)

    neighbors: dict[str, tuple[list[str], list[str]]] = {s.id: ([], []) for s in sessions}
    for (course_code, semestre, _gid), group_sessions in by_group_course.items():
        progression_declaree = (course_code, semestre) in cours_avec_progression
        ordered = sorted(group_sessions, key=lambda s: s.sequence_order or 0)
        for prev, nxt in paires_d_ordre_d_une_vue(ordered):
            if not progression_declaree and prev.session_type == nxt.session_type:
                continue
            neighbors[nxt.id][0].append(prev.id)
            neighbors[prev.id][1].append(nxt.id)

    if groups:
        for before, after in cohort_sequence_pairs(sessions, groups):
            if before in neighbors and after in neighbors:
                neighbors[after][0].append(before)
                neighbors[before][1].append(after)

    # Troisième source, ajoutée le 27/08/2026 : l'ordonnancement ENTRE cours
    # différents (`metadata["ordonnancement"]`, ex. « WR101 doit être
    # entièrement fini avant que WR103 commence »). C'est la contrainte
    # DURE que le solveur applique dans `add_ordonnancement_constraints`, à
    # la granularité du groupe brut partagé — jusqu'ici ABSENTE de cette
    # fonction, alors que `_movable_bounds` et `_rebalance_failed_weeks` en
    # dépendent tous les deux, et que l'API (`_hard_constraint_context`,
    # placement manuel, complétion automatique) s'appuie sur `_movable_bounds`
    # pour borner les semaines admissibles.
    #
    # Conséquence mesurée sur le run réel du 26/08/2026 : le module de
    # complétion automatique a placé des séances de cours liés par cette
    # relation SANS EN AVOIR CONNAISSANCE — le chevauchement inter-matières
    # (`score_run::overlap`) est passé de 495 à 993 semaines cumulées après
    # complétion. Exactement le défaut initial signalé en tête de ce chantier
    # (« des exemples de matière qui devait être finie pour commencer »).
    #
    # Même sémantique que le solveur, par arêtes complètes entre les deux
    # côtés du groupe partagé (pas seulement les voisins immédiats) : la borne
    # calculée par `_movable_bounds` (min/max sur les voisins déjà placés)
    # donne alors exactement max(source) < min(target) — ou l'inverse pour
    # "after" — dès qu'AU MOINS UN élément de l'autre côté est déjà placé.
    #
    # `include_ordonnancement=False` (cf. paramètre) saute tout ce bloc :
    # trouvé le 27/08/2026 en réparant des violations sur un run réel où
    # `add_ordonnancement_constraints` n'est que SOUPLE côté solveur (léger
    # chevauchement toléré) — combiner ce chevauchement DÉJÀ TOLÉRÉ à une
    # borne SAME-COURSE (source 1) peut produire un [lo,hi] avec lo > hi,
    # une fenêtre RÉELLEMENT impossible, alors qu'aucune des deux relations
    # prise seule n'est en violation dure.
    if include_ordonnancement:
        by_course_key: dict[str, list[SessionToPlace]] = defaultdict(list)
        for s in sessions:
            by_course_key[f"{s.course_code}:{s.semestre}:{s.parcours}"].append(s)

        seen_ord_pairs: set[tuple[str, str, str]] = set()
        for s in sessions:
            for raw in s.metadata.get("ordonnancement") or []:
                position = str(raw.get("position", ""))
                target_code = str(raw.get("target_course_code", ""))
                if position not in ("before", "after") or not target_code:
                    continue
                semestre = str(raw.get("semestre", s.semestre))
                source_key = f"{s.course_code}:{semestre}:{s.parcours}"
                target_key = f"{target_code}:{semestre}:{s.parcours}"
                pair_key = (position, source_key, target_key)
                if pair_key in seen_ord_pairs:
                    continue
                seen_ord_pairs.add(pair_key)

                source_sessions = by_course_key.get(source_key, [])
                target_sessions = by_course_key.get(target_key, [])
                if not source_sessions or not target_sessions:
                    continue

                # Comparaison PAR GROUPE BRUT PARTAGÉ, comme le solveur : sans
                # groupe commun, la relation ne borne rien ici (repli global du
                # solveur non répliqué — l'API n'a pas besoin d'aller jusque-là).
                src_by_group: dict[str, list[str]] = defaultdict(list)
                for ss in source_sessions:
                    for gid in ss.group_ids:
                        src_by_group[gid].append(ss.id)
                tgt_by_group: dict[str, list[str]] = defaultdict(list)
                for ts in target_sessions:
                    for gid in ts.group_ids:
                        tgt_by_group[gid].append(ts.id)

                for gid in set(src_by_group) & set(tgt_by_group):
                    src_ids = src_by_group[gid]
                    tgt_ids = tgt_by_group[gid]
                    if position == "before":
                        for sid in src_ids:
                            neighbors[sid][1].extend(tgt_ids)
                        for tid in tgt_ids:
                            neighbors[tid][0].extend(src_ids)
                    else:  # "after" : toute séance source après toute séance cible
                        for sid in src_ids:
                            neighbors[sid][0].extend(tgt_ids)
                        for tid in tgt_ids:
                            neighbors[tid][1].extend(src_ids)

    return neighbors


def _eval_after_content_bounds(
    sessions: list[SessionToPlace],
    groups: list[Group],
    week_by_session: dict[str, int],
) -> tuple[dict[str, int], dict[str, int]]:
    """
    Bornes hebdo (`eval_min_week`, `content_max_week`) protégeant, PENDANT le
    rééquilibrage, la même garantie que l'étage 2 assure déjà à la sortie
    d'`assign_weeks` : une éval (`is_eval`) ne précède jamais le dernier
    contenu de CHAQUE cohorte réelle (`build_student_cohorts`) — même règle
    que `_add_eval_after_cohort_content_constraints` (constraints.py),
    reprise ici en bornes simples (pas un modèle CP-SAT) pour `fits()`.

    Bug réel du 12/08/2026, trouvé en diagnostiquant un run réel FEASIBLE
    mais avec 10 évaluations placées avant la fin du contenu (retour
    utilisateur : « ça c'est critique ») : l'étage 2 respecte bien cette
    règle (contrainte dure `week_var[last] <= week_var[e]`), et l'étage 3 la
    respecte aussi mais SEULEMENT quand éval et dernier contenu tombent dans
    LA MÊME semaine (`_add_eval_after_cohort_content_constraints`, appelée
    par semaine dans `solve_week_detail` — ne voit jamais deux semaines à la
    fois). `_rebalance_failed_weeks` (rééquilibrage post-échec), lui, déplace
    des séances d'une semaine à l'autre SANS connaître cette relation
    cohorte↔éval du tout (seul `_movable_bounds`/`neighbors`, réservé au
    MÊME group_id brut, la contredit involontairement dès qu'une éval
    "promo" et le dernier contenu d'un TP précis — deux group_id différents
    — se retrouvent déplacés indépendamment). Les 10 violations réelles
    étaient TOUTES entre semaines différentes (éval déplacée avant le
    dernier contenu de son cohorte), jamais au sein d'une même semaine — la
    garantie étage 2 avait donc bien été respectée initialement, puis cassée
    PAR le rééquilibrage lui-même. Cf. docs/DATA.md §60.

    Calculées UNE FOIS depuis `week_by_session` juste après l'étage 2 (état
    connu correct, cf. ci-dessus) — pas recalculées à chaque round, pour
    rester bon marché ; suffisant pour empêcher le rééquilibrage de
    RÉINTRODUIRE une violation qui n'existait pas à la sortie de l'étage 2.
    """
    from cal_iut.solver.resources import build_student_cohorts

    cohorts = build_student_cohorts(groups) if groups else {}
    if not cohorts:
        return {}, {}

    by_course: dict[tuple[str, str], list[SessionToPlace]] = defaultdict(list)
    for s in sessions:
        if s.sequence_order is not None:
            by_course[(s.course_code, s.semestre)].append(s)

    eval_min_week: dict[str, int] = {}
    content_max_week: dict[str, int] = {}
    for course_sessions in by_course.values():
        evals = [s for s in course_sessions if s.is_eval]
        non_evals = [s for s in course_sessions if not s.is_eval]
        if not evals or not non_evals:
            continue
        for cohort_ids in cohorts.values():
            cohort_non_evals = [s for s in non_evals if cohort_ids.intersection(s.group_ids)]
            if not cohort_non_evals:
                continue
            last = max(cohort_non_evals, key=lambda s: s.sequence_order or 0)
            last_week = week_by_session.get(last.id)
            if last_week is None:
                continue
            for e in evals:
                if (last.sequence_order or 0) >= (e.sequence_order or 0):
                    continue
                eval_min_week[e.id] = max(eval_min_week.get(e.id, 0), last_week)
                eval_week = week_by_session.get(e.id)
                if eval_week is not None:
                    content_max_week[last.id] = min(content_max_week.get(last.id, eval_week), eval_week)
    return eval_min_week, content_max_week


def _date_window_weeks_by_session(
    sessions: list[SessionToPlace],
    calendar: AcademicCalendar | None,
    week_offset: int,
    weeks: int,
    config_dir: Path,
) -> dict[str, set[int]]:
    """
    session_id -> semaines admissibles au titre de sa fenêtre de dates civiles
    (`SessionDateWindowRule`), pour que le RÉÉQUILIBRAGE ne déplace jamais une
    séance hors de sa fenêtre.

    L'étage 2 pose bien la contrainte sur `week_var`, mais
    `_rebalance_failed_weeks` déplace ensuite des séances d'une semaine à
    l'autre en dehors de tout modèle CP-SAT : sans cette borne il défaisait
    silencieusement la garantie, et l'étage 3 ne pouvait plus rien rattraper
    (la fenêtre ne couvre aucun jour de la nouvelle semaine, la contrainte est
    alors ignorée avec un avertissement). Même patron que
    `_eval_after_content_bounds`, corrigé pour la même raison.
    """
    if calendar is None:
        return {}
    result: dict[str, set[int]] = {}
    for rule in _session_date_windows(config_dir):
        start = date.fromisoformat(rule.start_date) if rule.start_date else None
        end = date.fromisoformat(rule.end_date) if rule.end_date else None
        only = {date.fromisoformat(d) for d in rule.only_dates}
        allowed = {
            rel
            for rel in range(weeks)
            for day in range(DAYS_PER_WEEK)
            if (d := calendar.week_day_to_date(week_offset + rel, day)) is not None
            and d not in calendar.blocked_dates
            and d not in calendar.holidays
            and (not only or d in only)
            and (start is None or d >= start)
            and (end is None or d <= end)
        }
        if not allowed:
            continue
        for session in sessions:
            if session.course_code != rule.course_code or session.semestre != rule.semestre:
                continue
            if rule.session_type is not None and session.session_type != rule.session_type:
                continue
            if rule.sequence_orders and session.sequence_order not in rule.sequence_orders:
                continue
            previous = result.get(session.id)
            result[session.id] = allowed if previous is None else (previous & allowed)
    return result


def _movable_bounds(
    session_id: str,
    neighbors: dict[str, tuple[list[str], list[str]]],
    week_by_session: dict[str, int],
    weeks: int,
) -> tuple[int, int]:
    """[min_week, max_week] admissible pour déplacer `session_id`, compte tenu
    de l'ordre pédagogique déjà résolu par l'étage 2 (ses voisins immédiats
    restent où ils sont — seule `session_id` bouge)."""
    lo, hi = 0, weeks - 1
    preds, succs = neighbors.get(session_id, ([], []))
    for p in preds:
        lo = max(lo, week_by_session.get(p, 0))
    for n in succs:
        hi = min(hi, week_by_session.get(n, weeks - 1))
    return lo, hi


def _teacher_week_counts(sessions_by_week: dict[int, list[SessionToPlace]]) -> dict[tuple[str, int], int]:
    counts: dict[tuple[str, int], int] = defaultdict(int)
    for w, sess_list in sessions_by_week.items():
        for s in sess_list:
            for tc in s.teacher_codes:
                counts[(tc, w)] += max(1, s.duration_slots)
    return counts


def _cohort_week_counts(
    sessions_by_week: dict[int, list[SessionToPlace]],
    cohorts: dict[str, set[str]],
) -> dict[tuple[str, int], int]:
    counts: dict[tuple[str, int], int] = defaultdict(int)
    for w, sess_list in sessions_by_week.items():
        for s in sess_list:
            for key, cohort_ids in cohorts.items():
                if cohort_ids.intersection(s.group_ids):
                    counts[(key, w)] += max(1, s.duration_slots)
    return counts


def _rebalance_failed_weeks(
    failed_weeks: list[int],
    sessions_by_week: dict[int, list[SessionToPlace]],
    week_by_session: dict[str, int],
    session_by_id: dict[str, SessionToPlace],
    weeks: int,
    *,
    duos: list[TeacherDuo] | None,
    cohorts: dict[str, set[str]],
    group_by_id: dict[str, Group],
    teacher_weekly_cap_slots: int,
    fi_cap_slots: int,
    fc_cap_slots: int,
    blocked_by_parcours: dict[str, set[tuple[int, int]]] | None = None,
    max_moves_per_week: int = 60,
    allowed_weeks_by_parcours: dict[str, set[int]] | None = None,
    physical_by_parcours: dict[str, list[int]] | None = None,
    fc_min_week: dict[str, int] | None = None,
    # Symétrique de `fc_min_week` ci-dessus, jamais lu ici avant le 27/08/2026 :
    # trouvé en auditant une recherche `solve_until_ok.py --fi-max-week 18`
    # (retour utilisateur : « les FI doivent finir le 1er février ») —
    # `assign_weeks` respecte bien la borne pour son affectation initiale,
    # mais une séance FI strandée dans une semaine PROUVÉE infaisable par
    # l'étage 3 pouvait ensuite être rééquilibrée ICI vers n'importe quelle
    # semaine libre, y compris au-delà de `fi_max_week` (133 séances FI en
    # semaine 19 constatées sur un run réel, alors que `assign_weeks` seul
    # n'en avait laissé passer aucune). Même mécanisme de fuite que
    # `allowed_weeks_by_parcours` (FC) ci-dessus, côté FI cette fois.
    fi_max_week: int | None = None,
    fi_min_week: int = 1,
    # Règle « groupes de TP au même niveau » (cf.
    # `constraints.triplets_tp_au_meme_niveau`), par séance concernée. La
    # répartition par semaine la garantit ; sans elle ici, un déplacement
    # pouvait envoyer un TP de l'autre côté d'un TD que son jumeau n'a pas
    # franchi (run réel du 02/12/2026 : 24 TD sur 296 touchés).
    niveau_tp: dict[str, list[tuple[str, str, str]]] | None = None,
    eval_min_week: dict[str, int] | None = None,
    content_max_week: dict[str, int] | None = None,
    # cf. `_date_window_weeks_by_session` : sans cette borne, le rééquilibrage
    # peut sortir une séance de sa fenêtre de dates, et plus rien ne l'y
    # ramène.
    date_window_weeks: dict[str, set[int]] | None = None,
    # Même dérogation ciblée que `assign_weeks::cap_exceptions` (14/08/2026,
    # docs/DATA.md §62) — le rééquilibrage doit voir la MÊME capacité que
    # l'étage 2, sous peine de refuser un déplacement pourtant valide vers
    # une semaine dérogatoire, ou d'en autoriser un au-delà du plafond réel.
    cap_exceptions: dict[tuple[str, int], int] | None = None,
    # Disponibilité réelle des enseignants (cf. `_CapaciteEnseignants`) : sans
    # elle, seul le plafond nominal retenait un déplacement, et une séance
    # partait volontiers vers une semaine où son enseignant n'est pas là.
    capacite_enseignants: _CapaciteEnseignants | None = None,
) -> set[int]:
    """
    Déplace quelques séances des semaines en échec vers une semaine voisine
    avec de la marge (plafond enseignant/cohorte respecté, bornes d'ordre
    pédagogique respectées) — mute `sessions_by_week`/`week_by_session` en
    place. Les paires de duo bougent ensemble (même semaine obligatoire).
    Retourne l'ensemble des semaines à re-résoudre à l'étage 3 (semaines en
    échec + semaines destination, dont l'effectif a changé).

    `allowed_weeks_by_parcours` : bug réel corrigé (07/08/2026, retour
    utilisateur : "pourquoi pour les S5 FC créa et com la semaine 16 est une
    semaine de cours ?") — cette fonction ne vérifiait AUCUNE contrainte de
    présence FC avant de déplacer une séance : la contrainte dure côté étage
    2 (`assign_weeks`, section "Présence FC") exclut correctement les
    semaines où les alternants ne sont pas physiquement à l'IUT, mais le
    rééquilibrage pouvait ensuite y déplacer une séance quand même, une
    semaine "hors présence" étant justement TOUJOURS vide donc maximalement
    attractive pour `fits()` (plafonds enseignant/cohorte au plus bas).
    Confirmé sur le run réel : les 3 parcours FC (BUT2-CREACOM-FC,
    BUT3-CREACOM-FC, BUT3-DEV-FC) avaient tous des séances déplacées vers
    LA MÊME semaine 13 (7-11 déc. 2026, absente des 3 calendriers de
    présence). Cf. docs/DATA.md §35.
    """
    all_sessions = [s for sess in sessions_by_week.values() for s in sess]
    neighbors = _build_sequence_neighbors(all_sessions, list(group_by_id.values()))

    partner_of: dict[str, str] = {}
    if duos:
        for a, b in duo_episode_pairs(all_sessions, duos):
            partner_of[a] = b
            partner_of[b] = a

    teacher_counts = _teacher_week_counts(sessions_by_week)
    cohort_counts = _cohort_week_counts(sessions_by_week, cohorts)

    fully_blocked_weeks_by_parcours: dict[str, set[int]] = defaultdict(set)
    if blocked_by_parcours:
        for parcours, days in blocked_by_parcours.items():
            by_week: dict[int, set[int]] = defaultdict(set)
            for wk, d in days:
                by_week[wk].add(d)
            for wk, ds in by_week.items():
                if len(ds) >= DAYS_PER_WEEK:
                    fully_blocked_weeks_by_parcours[parcours].add(wk)

    def cohort_cap_for(session: SessionToPlace, target_w: int) -> int:
        parcours_values = {group_by_id[gid].parcours for gid in session.group_ids if gid in group_by_id}
        cap = fc_cap_slots if any("FC" in p for p in parcours_values) else fi_cap_slots
        if cap_exceptions is not None:
            for p in parcours_values:
                override = cap_exceptions.get((p, target_w))
                if override is not None:
                    cap = max(cap, override)
        # Borne par la capacité PHYSIQUE de la semaine cible (fériés, jours
        # SAE, jeudi PAC) — sans ça le rééquilibrage déplaçait volontiers
        # l'excédent d'une semaine en échec vers une semaine tout aussi
        # saturée, voire pire : une semaine à 2 jours ouvrables paraissait
        # attractive puisque son compteur d'occupation était bas.
        if physical_by_parcours:
            for p in parcours_values:
                phys = physical_by_parcours.get(p)
                if phys is not None and target_w < len(phys):
                    cap = min(cap, phys[target_w])
        return cap

    def fits(session: SessionToPlace, target_w: int) -> bool:
        if target_w < min(fi_min_week, weeks - 1) and "FC" not in session.parcours:
            return False  # avant la première semaine de cours (cf. solver/premiere_semaine.py)
        for tp_a, tp_b, td in (niveau_tp or {}).get(session.id, ()):
            semaine = {
                sid: target_w if sid == session.id else week_by_session.get(sid)
                for sid in (tp_a, tp_b, td)
            }
            if None in semaine.values():
                continue
            cote_a = (semaine[tp_a] > semaine[td]) - (semaine[tp_a] < semaine[td])
            cote_b = (semaine[tp_b] > semaine[td]) - (semaine[tp_b] < semaine[td])
            if cote_a != cote_b:
                return False  # un TP passerait d'un côté du TD sans son jumeau
        if fc_min_week is not None and "FC" in session.parcours:
            min_w = fc_min_week.get(session.parcours)
            if min_w is not None and target_w < min_w:
                return False  # avant la rentrée exacte de ce parcours FC (cf. assign_weeks::fc_min_week)
        if fi_max_week is not None and "FC" not in session.parcours and target_w > fi_max_week:
            return False  # après la fin de semestre FI (cf. assign_weeks::fi_max_week)
        if target_w in fully_blocked_weeks_by_parcours.get(session.parcours, ()):
            return False  # semaine entièrement sanctuarisée SAE pour ce parcours
        if allowed_weeks_by_parcours is not None and "FC" in session.parcours:
            allowed = allowed_weeks_by_parcours.get(session.parcours)
            if allowed is not None and target_w not in allowed:
                return False  # alternant absent de l'IUT cette semaine-là
        if eval_min_week is not None:
            min_w = eval_min_week.get(session.id)
            if min_w is not None and target_w < min_w:
                return False  # éval déplacée avant le dernier contenu d'une de ses cohortes (cf. _eval_after_content_bounds)
        if content_max_week is not None:
            max_w = content_max_week.get(session.id)
            if max_w is not None and target_w > max_w:
                return False  # dernier contenu déplacé après l'éval qui doit le suivre (cf. _eval_after_content_bounds)
        allowed_window = (date_window_weeks or {}).get(session.id)
        if allowed_window is not None and target_w not in allowed_window:
            return False  # hors de la fenêtre de dates civiles de la séance (cf. _date_window_weeks_by_session)
        duration = max(1, session.duration_slots)
        for tc in session.teacher_codes:
            if teacher_counts.get((tc, target_w), 0) + duration > teacher_weekly_cap_slots:
                return False
        if capacite_enseignants is not None and not capacite_enseignants.accepte(
            session, target_w, sessions_by_week.get(target_w, [])
        ):
            return False
        if capacite_enseignants is not None:
            avant_ids, apres_ids = neighbors.get(session.id, ([], []))
            for autre_id in avant_ids:
                if week_by_session.get(autre_id) == target_w and not capacite_enseignants.ordre_possible(
                    session_by_id[autre_id], session, target_w
                ):
                    return False  # impossible à ordonner après son prédécesseur cette semaine-là
            for autre_id in apres_ids:
                if week_by_session.get(autre_id) == target_w and not capacite_enseignants.ordre_possible(
                    session, session_by_id[autre_id], target_w
                ):
                    return False
        for key, cohort_ids in cohorts.items():
            if cohort_ids.intersection(session.group_ids):
                if cohort_counts.get((key, target_w), 0) + duration > cohort_cap_for(session, target_w):
                    return False
        return True

    def apply_move(session: SessionToPlace, from_w: int, to_w: int) -> None:
        sessions_by_week[from_w].remove(session)
        sessions_by_week[to_w].append(session)
        week_by_session[session.id] = to_w
        duration = max(1, session.duration_slots)
        for tc in session.teacher_codes:
            teacher_counts[(tc, from_w)] -= duration
            teacher_counts[(tc, to_w)] += duration
        for key, cohort_ids in cohorts.items():
            if cohort_ids.intersection(session.group_ids):
                cohort_counts[(key, from_w)] -= duration
                cohort_counts[(key, to_w)] += duration

    touched: set[int] = set(failed_weeks)

    for w in failed_weeks:
        candidates = sorted(
            # Les séances SAE non planifiées par le solveur ont une semaine
            # imposée par le calendrier réel — jamais rééquilibrées, sous peine
            # de casser la sanctuarisation. Une SAE que le solveur place bien
            # (`solver_scheduled_sae`, ex. WSA501D) est déplaçable comme les
            # autres séances.
            [s for s in sessions_by_week[w] if not s.is_unplaced_sae],
            key=lambda s: -max((teacher_counts.get((tc, w), 0) for tc in s.teacher_codes), default=0),
        )
        moved = 0
        for s in candidates:
            if moved >= max_moves_per_week or s.id not in week_by_session or week_by_session[s.id] != w:
                continue
            partner_id = partner_of.get(s.id)
            group = [s] if partner_id is None else [s, session_by_id[partner_id]]

            lo, hi = _movable_bounds(s.id, neighbors, week_by_session, weeks)
            if partner_id is not None:
                plo, phi = _movable_bounds(partner_id, neighbors, week_by_session, weeks)
                lo, hi = max(lo, plo), min(hi, phi)
            if lo > hi or (lo == w and hi == w):
                continue

            target_weeks = sorted((cw for cw in range(lo, hi + 1) if cw != w), key=lambda cw: abs(cw - w))
            for target_w in target_weeks:
                if all(fits(gs, target_w) for gs in group):
                    for gs in group:
                        apply_move(gs, w, target_w)
                    touched.add(target_w)
                    moved += len(group)
                    break

    return touched


def _solve_week_with_retry(
    week_sessions: list[SessionToPlace],
    w: int,
    week_offset: int,
    *,
    teacher_availability: list[TeacherAvailability] | None,
    calendar: AcademicCalendar,
    student_presences: list[StudentPresence] | None,
    groups: list[Group],
    blocked_by_parcours: dict[str, set[tuple[int, int]]] | None,
    blocked_by_group: dict[str, set[tuple[int, int]]] | None,
    duos: list[TeacherDuo] | None,
    week_detail_time_limit: float,
    num_workers: int,
    random_seed: int,
    hints: dict[str, int] | None,
    planning_event_blocked: dict[str, set[tuple[int, int, int]]] | None = None,
    sae_supervisor_dates: dict[str, set] | None = None,
    sae_supervisor_weight: int = 300,
    # Dernier recours (12/08/2026, cf. `solve_decomposed`) : REMPLACE les 3
    # tentatives normales par 2 tentatives CONTINUES à ce budget (2 seeds
    # différentes, pas 3 fractionnées) — vérifié empiriquement qu'une
    # recherche continue plus longue réussit là où 3 tentatives fractionnées
    # à budget standard échouent encore (semaine 12 réelle, 256 séances : 90s
    # x3 fractionné -> UNKNOWN, 400s continus -> FEASIBLE immédiat), ET
    # qu'une seule seed à ce budget élevé ne suffit pas toujours (constaté
    # sur un run ultérieur : semaine 14 persistante avec 1 seule seed
    # longue, résolue avec une 2e) — la variance de seed domine encore à ce
    # budget, comme au budget standard. Utilisé uniquement pour les quelques
    # semaines encore en échec après tout le reste (rééquilibrage + 3
    # tentatives standard), jamais en routine.
    long_budget: float | None = None,
    long_budget_seeds: int = 8,
    salles_rares: object | None = None,
    arret_sans_progres: ArretSansProgres | None = None,
    # Passe large (cf. `solve_decomposed::_solve_weeks`) : une seule
    # tentative, les suivantes sont laissées à la reprise à pleine puissance.
    une_seule_tentative: bool = False,
) -> tuple[str, dict[str, int]]:
    # Semaine locale 0 (une seule semaine par appel ici, cf. `solve_week_detail`
    # docstring — le cas multi-semaines jointes est réservé à la régénération
    # manuelle, pas à ce chemin de résolution complète du semestre).
    blocked_days_by_parcours_week: dict[str, set[tuple[int, int]]] | None = None
    if blocked_by_parcours:
        blocked_days_by_parcours_week = {}
        for parcours, days in blocked_by_parcours.items():
            local = {(0, d) for (wk, d) in days if wk == w}
            if local:
                blocked_days_by_parcours_week[parcours] = local

    blocked_days_by_group_week: dict[str, set[tuple[int, int]]] | None = None
    if blocked_by_group:
        blocked_days_by_group_week = {}
        for gid, days in blocked_by_group.items():
            local = {(0, d) for (wk, d) in days if wk == w}
            if local:
                blocked_days_by_group_week[gid] = local

    planning_event_blocked_local: dict[str, set[tuple[int, int, int]]] | None = None
    if planning_event_blocked:
        local_evt = {
            parcours: {(0, d, s) for (wk, d, s) in slots if wk == w}
            for parcours, slots in planning_event_blocked.items()
        }
        local_evt = {parcours: slots for parcours, slots in local_evt.items() if slots}
        if local_evt:
            planning_event_blocked_local = local_evt

    week_hints: dict[str, int] | None = None
    if hints:
        week_hints = {}
        for s in week_sessions:
            abs_t = hints.get(s.id)
            if abs_t is not None and abs_t // SLOTS_PER_WEEK == w:
                week_hints[s.id] = abs_t % SLOTS_PER_WEEK

    # Nouvelles tentatives en cas d'échec : la variance CP-SAT observée sur le
    # modèle joint (cf. docs/DATA.md §14) existe aussi, en plus petit, sur
    # chaque sous-problème hebdomadaire — mais c'est bien la SEED qui domine,
    # pas le budget : un budget 3x plus large sur la MÊME seed relance la même
    # recherche coincée dans la même zone de l'espace, alors qu'une seed
    # différente au budget NORMAL explore une zone différente et réussit
    # souvent directement (observé empiriquement à plusieurs reprises pendant
    # ce chantier : mêmes données, seed différente => FEASIBLE immédiat).
    # Deux tentatives à seed différente et budget normal (peu coûteuses)
    # AVANT d'escalader au budget 3x — inverse l'ordre précédent qui brûlait
    # systématiquement le budget large sur une seed qui ne bougeait pas.
    attempts = (
        (week_detail_time_limit, random_seed),
        (week_detail_time_limit, random_seed + 5000),
        (week_detail_time_limit * 3, random_seed + 9000),
    )
    if long_budget is not None:
        # 8 seeds (12/08/2026, 2e itération — 4 s'est révélé encore
        # insuffisant sur un run réel malgré un diagnostic isolé
        # concluant : semaines 5/10/14 résolues à 100% EN ISOLATION en
        # 60s, aucun manque de prof/salle/temps, cf. docs/DATA.md §58).
        # Rendu abordable par `stop_at_first_solution` (ci-dessous) : une
        # tentative qui réussit s'arrête presque tout de suite, le coût
        # total de 8 tentatives reste donc proche de celui de 2-3 avant —
        # seule une tentative qui échoue consomme tout son budget (réduit
        # en contrepartie côté appelant, cf. `solve_decomposed`).
        attempts = tuple(
            (long_budget, random_seed + 5000 * i) for i in range(max(1, long_budget_seeds))
        )
    if une_seule_tentative:
        attempts = attempts[:1]
    status_name, local_times = "", {}
    for attempt_budget, attempt_seed in attempts:
        status_name, local_times = solve_week_detail(
            week_sessions,
            week_offset + w,
            teacher_availability=teacher_availability,
            calendar=calendar,
            student_presences=student_presences,
            groups=groups,
            blocked_days_by_parcours_week=blocked_days_by_parcours_week,
            blocked_days_by_group_week=blocked_days_by_group_week,
            duos=duos,
            time_limit_seconds=attempt_budget,
            num_workers=num_workers,
            random_seed=attempt_seed,
            hints=week_hints,
            planning_event_blocked_local=planning_event_blocked_local,
            sae_supervisor_dates=sae_supervisor_dates,
            sae_supervisor_weight=sae_supervisor_weight,
            # Dernier recours seulement : la PREMIÈRE solution faisable
            # suffit, pas la peine de brûler le budget à l'améliorer sur les
            # objectifs mous — cf. docstring de `stop_at_first_solution` sur
            # `solve_week_detail`.
            stop_at_first_solution=long_budget is not None,
            salles_rares_locales=salles_rares.pour_la_semaine(w) if salles_rares else None,
            arret_sans_progres=arret_sans_progres,
        )
        # `INFEASIBLE` est une PREUVE : aucune graine ni aucun budget n'y
        # changera rien. Seul `UNKNOWN` (temps écoulé sans solution) mérite une
        # autre tentative. Avant le 01/12/2026, une semaine prouvée impossible
        # était rejouée deux fois, dont une au budget triple.
        if status_name in ("OPTIMAL", "FEASIBLE", "INFEASIBLE"):
            break
    return status_name, local_times


def _cuts_from_failed_weeks(
    failed_weeks: list[int],
    sessions_by_week: dict[int, list[SessionToPlace]],
    week_offset: int,
    *,
    calendar: AcademicCalendar,
    teacher_availability: list[TeacherAvailability] | None,
    groups: list[Group],
    student_presences: list[StudentPresence] | None,
    duos: list[TeacherDuo] | None,
    blocked_by_parcours: dict[str, set[tuple[int, int]]] | None,
    blocked_by_group: dict[str, set[tuple[int, int]]] | None,
    planning_event_blocked: dict[str, set[tuple[int, int, int]]] | None,
    deja_prouvees: set[tuple[int, frozenset[str]]] | None = None,
) -> list[tuple[int, list[str]]]:
    """Transforme des semaines en échec en coupes exploitables par l'étage 2.

    Deux précautions qui font toute la valeur des coupes :

    1. **Ne couper que le PROUVÉ.** On rejoue la semaine avec un budget court
       et on ne retient que `INFEASIBLE`. Une semaine `UNKNOWN` n'a rien
       démontré : l'interdire écarterait peut-être la bonne solution.
    2. **Couper le plus PETIT sous-ensemble possible.** Interdire les 250
       séances d'une semaine n'apprend presque rien — l'étage 2 déplace une
       séance et recommence. On cherche donc la cohorte responsable et on ne
       coupe qu'elle : la coupe est alors beaucoup plus contraignante, donc
       beaucoup plus informative.
    """
    from cal_iut.solver.resources import build_student_cohorts

    cohorts = build_student_cohorts(groups) if groups else {}
    cuts: list[tuple[int, list[str]]] = []

    for w in sorted(failed_weeks):
        sess = sessions_by_week.get(w) or []
        if len(sess) < 2:
            continue

        def _local2(source):
            out = {k: {(0, d) for (wk, d) in v if wk == w} for k, v in (source or {}).items()}
            return {k: v for k, v in out.items() if v} or None

        def _local3(source):
            out = {k: {(0, d, sl) for (wk, d, sl) in v if wk == w} for k, v in (source or {}).items()}
            return {k: v for k, v in out.items() if v} or None

        def _essai(sous_ensemble: list[SessionToPlace], budget: float = 12.0) -> str:
            statut, _ = solve_week_detail(
                sous_ensemble, week_offset + w,
                teacher_availability=teacher_availability, calendar=calendar,
                student_presences=student_presences, groups=groups,
                blocked_days_by_parcours_week=_local2(blocked_by_parcours),
                blocked_days_by_group_week=_local2(blocked_by_group),
                duos=duos, time_limit_seconds=budget, num_workers=4, random_seed=2027,
                planning_event_blocked_local=_local3(planning_event_blocked),
                stop_at_first_solution=True,
            )
            return statut

        # Preuve déjà obtenue pendant la résolution : inutile de la refaire.
        prouvee = (w, frozenset(s.id for s in sess)) in (deja_prouvees or ())
        if not prouvee and _essai(sess) != "INFEASIBLE":
            continue  # pas prouvé : rien à couper

        # Réduction : une seule cohorte suffit-elle à rendre la semaine
        # impossible ? Si oui, la coupe ne porte que sur ses séances.
        fautives = list(sess)
        for ids in cohorts.values():
            mine = [s for s in sess if ids.intersection(s.group_ids)]
            if len(mine) < 2 or len(mine) >= len(sess):
                continue
            if _essai(mine, budget=5.0) == "INFEASIBLE":
                fautives = mine
                break

        # Les séances qui se gênent VRAIMENT (01/12/2026). Sur les données
        # réelles du pair, une semaine de 180 séances était impossible à cause
        # de 2 à 4 d'entre elles (deux séances à ordonner sans créneau pour le
        # faire, par exemple). Couper la cohorte entière (23 séances) laissait
        # l'étage 2 en déplacer une au hasard et retomber sur le même conflit.
        # On réduit donc à un noyau minimal, puis on cherche les autres noyaux
        # de la même semaine, pour qu'une seule relance les règle tous.
        echeance = time.monotonic() + BUDGET_NOYAUX_PAR_SEMAINE_S
        reste = list(sess)
        noyau = _noyau_minimal(fautives, _essai, echeance)
        trouves = 0
        while noyau:
            cuts.append((w, [s.id for s in noyau]))
            trouves += 1
            if len(noyau) > NOYAU_MAX_POUR_CHERCHER_LES_SUIVANTS or time.monotonic() >= echeance:
                break
            pris = {s.id for s in noyau}
            reste = [s for s in reste if s.id not in pris]
            if len(reste) < 2 or _essai(reste, budget=5.0) != "INFEASIBLE":
                break
            noyau = _noyau_minimal(reste, _essai, echeance)
        if not trouves:
            cuts.append((w, [s.id for s in fautives]))
    return cuts


# Temps passé, par semaine impossible, à isoler les séances qui se gênent.
BUDGET_NOYAUX_PAR_SEMAINE_S = 45.0
# Au-delà, le noyau est un problème de capacité (trop de séances d'une même
# ressource) : retirer ses séances pour chercher un autre noyau n'apprend rien.
NOYAU_MAX_POUR_CHERCHER_LES_SUIVANTS = 8


def _noyau_minimal(
    seances: list[SessionToPlace],
    essai,
    echeance: float,
) -> list[SessionToPlace]:
    """Réduit un ensemble de séances PROUVÉ impossible à un sous-ensemble
    encore prouvé impossible, aussi petit que le temps le permet.

    Retrait par moitiés, puis quarts… puis une à une. Un retrait n'est gardé
    que si le reste est encore PROUVÉ impossible (`INFEASIBLE`, jamais
    `UNKNOWN`) : le résultat est donc toujours une coupe valide, même si
    l'échéance arrête la réduction en route.
    """
    noyau = list(seances)
    pas = max(1, len(noyau) // 2)
    while pas >= 1:
        i = 0
        while i < len(noyau):
            if time.monotonic() >= echeance:
                return noyau
            candidat = noyau[:i] + noyau[i + pas :]
            if len(candidat) >= 2 and essai(candidat, budget=3.0) == "INFEASIBLE":
                noyau = candidat
            else:
                i += pas
        pas //= 2
    return noyau


def _tag_scheduled_sae(
    session: SessionToPlace,
    scheduled: set[tuple[str, str]],
) -> SessionToPlace:
    """
    Marque une SAE que le solveur doit placer lui-même, pour que
    `SessionToPlace.is_unplaced_sae` la traite ensuite comme une séance
    ordinaire (soumise à la sanctuarisation des AUTRES SAE de son parcours,
    rééquilibrable, comptée dans les plafonds).

    Copie plutôt que mutation : `sessions` est la liste d'entrée de l'appelant,
    qui peut la réutiliser après la résolution (l'API la garde en mémoire entre
    deux runs).
    """
    if not session.course_code.upper().startswith("WS"):
        return session
    if (session.course_code.upper(), session.semestre) not in scheduled:
        return session
    return replace_metadata(session, solver_scheduled_sae=True)


def _journal(depart: float, message: str) -> None:
    """Une ligne de suivi du calcul sur la sortie d'erreur : étapes, semaines
    sans solution, déplacements. Sans elle, un run lent ou dégradé ne dit pas
    pourquoi (run réel du 02/12/2026 : 1 140 s au lieu de 340, aucune trace).
    Aucune donnée d'enseignant : des numéros de semaine et des comptes."""
    import sys

    print(f"[calcul {time.monotonic() - depart:5.0f} s] {message}", file=sys.stderr, flush=True)


def replace_metadata(session: SessionToPlace, **extra: object) -> SessionToPlace:
    return session.model_copy(update={"metadata": {**session.metadata, **extra}})


def solve_decomposed(
    sessions: list[SessionToPlace],
    teacher_availability: list[TeacherAvailability] | None = None,
    calendar: AcademicCalendar | None = None,
    student_presences: list[StudentPresence] | None = None,
    semestre: str | None = None,
    groups: list[Group] | None = None,
    sae_days_by_course: dict[str, set[tuple[int, int]]] | None = None,
    duos: list[TeacherDuo] | None = None,
    weeks: int | None = None,
    # cf. commentaire sur `assign_weeks` : 26 créneaux (39h), confirmé par
    # Kyllian Bresson (05/08/2026) — remplace l'ancien 14 (21h), jamais
    # confirmé et incohérent avec le 20 par défaut d'`assign_weeks`.
    teacher_weekly_cap_slots: int = 26,
    week_assignment_time_limit: float = 180,
    week_detail_time_limit: float = 90,
    num_workers: int | None = None,
    random_seed: int = 2027,
    hints: dict[str, int] | None = None,
    # HISTORIQUE, à lire avant de retoucher cette valeur.
    #
    # 14/08/2026 : relevé 22 -> 23, puis annulé le jour même (§62, mesuré sur 5
    # runs : le relevé GLOBAL dégradait la fiabilité). `assign_weeks` et
    # `SolverConfig` sont revenus à 22 — mais PAS cette valeur-ci, qui écrase
    # la leur et est la seule qui compte pour un run complet. Tous les runs
    # depuis tournaient donc à 23 sans que personne ne le sache, y compris le
    # run de référence `odd26`, qui était complet.
    #
    # 25/08/2026 : aligné à 22 par cohérence avec la décision documentée.
    # 26/08/2026 : ANNULÉ après mesure. Onze runs consécutifs à 22 n'ont produit
    # AUCUN emploi du temps complet (85 séances manquantes au mieux), et une
    # comparaison à réglages égaux donne :
    #
    #     plafond 22 : 4 semaines infaisables   |   plafond 23 : 3
    #     marge physique 3 : 5                  |   marge physique 4 : 6
    #     sans les objectifs ajoutés le 25/08 : 4 (identique à 22 — ils sont
    #                                              hors de cause)
    #
    # Le seul levier qui améliore la faisabilité est la capacité. Revenir à 22
    # revient à préférer un planning INEXISTANT à un planning où certaines
    # semaines comptent 1h30 de plus — arbitrage que Kyllian Bresson a déjà
    # tranché explicitement (§61.1 : « les étudiants peuvent faire 1h30 de plus
    # par semaine de manière exceptionnelle »).
    #
    # 23 est donc rétabli, mais ce N'EST PAS un choix neutre : il autorise
    # 34h30 hebdomadaires au lieu des 33h de la règle. Repasser à 22 est une
    # décision d'une ligne, à prendre en connaissance de son coût.
    fi_cap_slots: int = FI_WEEKLY_CAP_SLOTS,
    fc_cap_slots: int = FC_WEEKLY_CAP_SLOTS,
    # Marge laissée à l'horaire de chaque semaine sous le plafond des
    # étudiants (cf. docstring). Coupée le 04/08/2026 faute de mesure propre,
    # remise le 02/12/2026 sur mesures réelles du semestre pair : une semaine
    # où les douze cohortes sont pile au plafond (5 avril 2027, 197 séances)
    # reste sans horaire après 270 s, la même graine passe du premier coup
    # avec deux créneaux de marge. Si la répartition par semaine n'existe pas
    # avec la marge, elle est refaite sans (cf. plus bas) : la marge n'ôte
    # jamais une solution.
    stage2_cap_margin: int = 2,
    # cf. `assign_weeks` : horizon étendu réservé aux alternants uniquement.
    fi_max_week: int | None = None,
    # cf. `assign_weeks::physical_margin`.
    physical_margin: int = 2,
    enforce_sae_supervisor_availability: bool = True,
    sae_supervisor_weight: int = 300,
    spread_weight: int = 2,
    # Budget du DERNIER RECOURS (cf. plus bas) : chaque semaine encore en échec
    # après tout le reste est retentée seule, à pleine puissance CP-SAT, sur
    # `last_resort_seeds` graines de `last_resort_seconds` chacune. Une
    # tentative qui RÉUSSIT s'arrête presque tout de suite
    # (`stop_at_first_solution`) ; seules celles qui échouent consomment leur
    # budget entier — d'où un coût pire cas de
    # `semaines_en_échec × graines × secondes`, soit jusqu'à 40 minutes par
    # semaine aux valeurs par défaut.
    #
    # Paramétrables depuis le 25/08/2026 pour `scripts/solve_until_ok.py` :
    # quand on relance en boucle sur des graines différentes, mieux vaut dix
    # runs courts qu'un run qui s'acharne — la variance de graine domine
    # largement le budget (même constat qu'en §58 à l'échelle de la semaine).
    # Les défauts restent les valeurs éprouvées, un run manuel ne change donc
    # pas de comportement.
    last_resort_seconds: float | None = None,
    last_resort_seeds: int = 8,
    # Nombre de tours de la boucle de retour étage 3 -> étage 2 (coupes de
    # Benders logiques, cf. `_cuts_from_failed_weeks`). 0 = comportement
    # d'avant le 26/08/2026 : l'étage 2 décide une fois, sans jamais apprendre
    # de ses échecs.
    benders_rounds: int = 6,
    # Salles uniques à ne pas surcharger (`solver/salles_rares.py`). None =
    # le calcul ignore les salles, comme avant le 30/11/2026.
    salles_rares: object | None = None,
    # Arrêt d'une semaine dont la solution ne s'améliore plus (cf.
    # `ArretSansProgres`). None = attendre la limite de temps à chaque semaine.
    arret_sans_progres: ArretSansProgres | None = ArretSansProgres(
        minimum_s=3.0, proportion=0.25, amelioration_min_pct=0.012
    ),
):
    """
    Orchestrateur : étage 2 (`assign_weeks`) puis étage 3 (`solve_week_detail`
    par semaine). Retourne un `SolverResult` (même contrat que
    `TimetableSolver.solve`/`solve_tiered`).

    `stage2_cap_margin` (défaut 2) : diagnostic empirique sur BUT1-S1 réel —
    une semaine où CHAQUE cohorte est assignée EXACTEMENT au plafond dur
    (22/22 FI) laisse zéro marge à l'étage 3 pour composer avec le verrou
    jeudi PAC (3 créneaux FI en moins) et le NoOverlap enseignant/cohorte ;
    ce n'est pas juste "malchance de seed" mais un vrai goulot structurel —
    observé sur une semaine à 8/8 cohortes pile à 22/22, contre 19/22 une
    semaine avec de la marge qui se résout sans difficulté. L'étage 2
    applique donc un plafond légèrement plus strict que le vrai plafond dur
    (qui reste, lui, inchangé — c'est bien lui qui est vérifié au final) :
    ne change jamais la correction, laisse juste de l'air à l'étage 3.
    """
    from cal_iut.calendar.academic import (
        build_default_calendar_2026_2027,
        default_horizon_weeks,
        semester_week_offset,
    )
    from cal_iut.solver.cpsat import PlacedSession, SolverResult

    unlocked = [s for s in sessions if not s.locked]
    if not unlocked:
        return SolverResult(status="NO_SESSIONS")

    num_workers = num_workers or default_num_workers()
    calendar = calendar or build_default_calendar_2026_2027()
    semestre = semestre or unlocked[0].semestre
    if weeks is None:
        weeks = default_horizon_weeks(calendar, semestre)
    week_offset = semester_week_offset(calendar, semestre)
    groups = groups or []

    # Jours SAE bloqués par parcours (mêmes règles que le modèle joint,
    # `sae_blocked_days_by_parcours`) : calculé UNE FOIS ici sur la liste
    # encore WS-incluse, indépendamment de la semaine où une séance SAE
    # finirait par être placée. Les séances WS/WSA elles-mêmes sont ensuite
    # retirées de la planification — retour utilisateur : une SAE est
    # définie par les enseignants eux-mêmes, seules ses dates calendaires
    # réelles servent ici à sanctuariser les jours pour les cours classiques
    # (cf. `add_sae_sanctuarization_constraints` pour le même choix côté
    # modèle joint).
    sae_group_labels = sae_group_labels_by_course(
        load_mmi_planning_for_semestres(
            Path(__file__).resolve().parents[3], sorted({s.semestre for s in unlocked})
        )
    )
    blocked_by_parcours = (
        sae_blocked_days_by_parcours(unlocked, sae_days_by_course, sae_group_labels)
        if sae_days_by_course
        else {}
    )
    # SAE ne concernant qu'une partie de la promotion (ex. WS502D, groupe TD
    # AB) : rattachées à leurs groupes, pas au parcours entier. L'étage 2
    # (`assign_weeks`) raisonne par parcours ; on ne descend donc ce volet
    # qu'à l'étage 3, au grain du jour, via `blocked_days_by_group_week`.
    blocked_by_group = (
        sae_blocked_days_by_group(unlocked, sae_days_by_course, sae_group_labels, groups)
        if sae_days_by_course and sae_group_labels
        else {}
    )
    # Les SAE sont normalement définies par leurs enseignants : on ne garde que
    # leurs dates pour sanctuariser les cours classiques. Exception explicite,
    # déclarée dans `course_scheduling_rules.yaml::solver_scheduled_sae` (ex.
    # WSA501D, sans aucune date officielle) — cf. `load_solver_scheduled_sae`.
    solver_scheduled_sae = load_solver_scheduled_sae(
        Path(__file__).resolve().parents[3] / "data" / "config"
    )
    unlocked = [
        _tag_scheduled_sae(s, solver_scheduled_sae)
        for s in unlocked
        if not s.course_code.upper().startswith("WS")
        or (s.course_code.upper(), s.semestre) in solver_scheduled_sae
    ]
    if not unlocked:
        return SolverResult(status="NO_SESSIONS")

    # Créneaux du planning officiel avec horaire explicite à bloquer pour les
    # cours classiques (ex. "9h30 Echange IA" — retour utilisateur, cf.
    # `add_planning_event_block_constraints`). Auto-chargé comme les fenêtres
    # SAE côté modèle joint (`TimetableSolver._build_hard_model`).
    # cf. `load_mmi_planning_for_semestres` : un run multi-parcours (ex.
    # Groupe A, S1+S3+S5) contient plusieurs semestres réels partageant le
    # même offset calendaire — charger uniquement `semestre` (l'ancre du
    # groupe) privait BUT2/BUT3 de leurs propres événements (rentrées, etc.,
    # bug réel corrigé 07/08/2026, cf. docs/DATA.md §37).
    real_semestres = sorted({s.semestre for s in unlocked}) or [semestre]
    planning = load_mmi_planning_for_semestres(Path(__file__).resolve().parents[3], real_semestres)
    planning_event_blocked = planning_event_blocked_slots_by_parcours(
        planning, calendar.date_to_week_day_any, week_offset, weeks
    )
    # Borne étage 2 (cf. docstring de `fc_min_week` sur `assign_weeks`) : sans
    # elle, l'étage 2 ignore la règle "avant rentrée exacte" ci-dessus et peut
    # assigner une semaine entièrement fermée à un parcours FC -> INFEASIBLE
    # prouvé à l'étage 3. Bug réel du 11/08/2026, cf. docs/DATA.md §58.
    fc_min_week = fc_rentree_first_week_by_parcours(
        planning, calendar.date_to_week_day_any, week_offset
    )
    from cal_iut.solver.premiere_semaine import premiere_semaine_fi

    fi_min_week = premiere_semaine_fi(semestre)
    # Le semestre des alternants commence quand celui de l'autre groupe est
    # fini pour eux (cf. `solver/debut_alternants.py`).
    from cal_iut.solver.debut_alternants import semaines_de_debut

    debut_alternants = (
        semaines_de_debut(semestre, list(calendar.teaching_mondays), week_offset)
        if calendar is not None else {}
    )

    # Dérogation ciblée au plafond hebdomadaire (14/08/2026, cf.
    # `WeeklyCapException`, `assign_weeks::cap_exceptions`, docs/DATA.md §62).
    cap_exceptions = weekly_cap_exceptions_by_parcours_week(
        load_weekly_cap_exceptions(Path(__file__).resolve().parents[3] / "data" / "config"),
        calendar,
        week_offset,
    )

    # Référent SAE = très peu disponible ces jours-là pour un cours classique,
    # sur N'IMPORTE QUEL AUTRE parcours (retour utilisateur 11/08/2026).
    # Version DURE (`enforce_sae_supervisor_availability=True`) : augmentée
    # ICI, avant d'être threadée dans `assign_weeks` (étage 2, capacité
    # hebdomadaire via `_teacher_available_slots_by_week`) ET
    # `solve_week_detail` (étage 3, `add_teacher_availability_constraints`) —
    # les deux lisent déjà `metadata["forbidden_dates"]`, donc les deux en
    # bénéficient automatiquement sans code supplémentaire.
    #
    # Repli MOU (`enforce_sae_supervisor_availability=False`, cf. docs/DATA.md
    # §49) : la version dure s'est avérée catastrophique sur un run complet
    # réel (BUT1+BUT2+BUT3-FI, S1+S3+S5, `--weeks 24 --fi-max-week 18`) — des
    # enseignants comme ALO (40 jours bloqués sur 10 semaines quasi
    # consécutives, plusieurs SAE différentes accumulées) ou FME (26 jours)
    # font s'effondrer l'étage 2 : la capacité hebdomadaire chute à zéro sur
    # de nombreuses semaines pour des enseignants à fort volume, et l'étage 2
    # est alors contraint de les concentrer ailleurs au point de rendre CES
    # semaines-là infaisables à leur tour — passage de 2 semaines en échec
    # (baseline sans ce mécanisme) à 13, et de ~95% à 52% de séances placées.
    # En mou : la capacité étage 2 n'est PAS réduite (les dates ne sont pas
    # injectées dans `teacher_availability`, seulement conservées à part) ;
    # l'étage 3 les traite comme une pénalité (`add_sae_supervisor_soft_penalties`),
    # donc évitées quand c'est possible, acceptées sinon plutôt que de faire
    # échouer toute la semaine.
    supervisor_dates = sae_supervisor_dates_by_teacher(planning)
    soft_supervisor_dates: dict[str, set] = {}
    if supervisor_dates:
        if enforce_sae_supervisor_availability:
            teacher_availability = augment_teacher_availability_with_sae_supervision(
                list(teacher_availability or []), supervisor_dates
            )
        else:
            soft_supervisor_dates = supervisor_dates

    depart = time.monotonic()
    marges = [stage2_cap_margin] if stage2_cap_margin <= 0 else [stage2_cap_margin, 0]
    # D'abord le début des alternants en dur ; si la répartition est alors
    # impossible (les enseignants ne sont pas comptés dans le test de place),
    # une seconde fois en préférence.
    essais = [(marge, dur) for dur in ((True, False) if debut_alternants else (True,)) for marge in marges]
    for marge, debut_dur in essais:
        stage2_fi_cap = max(1, fi_cap_slots - marge)
        stage2_fc_cap = max(1, fc_cap_slots - marge)
        week_result = assign_weeks(
            unlocked,
            groups,
            weeks,
            duos=duos,
            blocked_by_parcours=blocked_by_parcours,
            blocked_by_group=blocked_by_group,
            planning_event_blocked=planning_event_blocked,
            student_presences=student_presences,
            teacher_availability=teacher_availability,
            calendar=calendar,
            week_offset=week_offset,
            teacher_weekly_cap_slots=teacher_weekly_cap_slots,
            fi_cap_slots=stage2_fi_cap,
            fc_cap_slots=stage2_fc_cap,
            time_limit_seconds=week_assignment_time_limit,
            num_workers=num_workers,
            random_seed=random_seed,
            fi_max_week=fi_max_week, fi_min_week=fi_min_week,
            fc_min_week=fc_min_week,
            cap_exceptions=cap_exceptions,
            physical_margin=physical_margin,
            spread_weight=spread_weight,
            debut_alternants=debut_alternants, debut_alternants_dur=debut_dur,
        )
        if week_result.status in ("OPTIMAL", "FEASIBLE"):
            break
        _journal(
            depart,
            f"répartition par semaine avec {marge} créneau(x) de marge"
            + (", début des alternants imposé" if debut_alternants and debut_dur else "")
            + f" : {week_result.status}",
        )
    if debut_alternants:
        _journal(
            depart,
            "début des alternants : "
            + ", ".join(
                [f"{p} semaine {w}" for p, w in sorted(week_result.debuts_tenus.items())]
                + [f"{p} semaine {w} (préférence)" for p, w in sorted(week_result.debuts_souples.items())]
            ),
        )
        # La suite (coupes, déplacements de secours) respecte les débuts tenus.
        fc_min_week = {
            **fc_min_week,
            **{p: max(w, fc_min_week.get(p, 0)) for p, w in week_result.debuts_tenus.items()},
        }
    _journal(
        depart,
        f"répartition par semaine : {week_result.status}, {len(unlocked)} séances, "
        f"objectif {week_result.objectif} dont lissage de la charge {week_result.cout_lissage}",
    )
    if week_result.status not in ("OPTIMAL", "FEASIBLE"):
        return SolverResult(status=f"WEEK_ASSIGNMENT_{week_result.status}")

    sessions_by_week: dict[int, list[SessionToPlace]] = defaultdict(list)
    week_by_session: dict[str, int] = dict(week_result.week_by_session)
    session_by_id = {s.id: s for s in unlocked}
    for s in unlocked:
        sessions_by_week[week_by_session[s.id]].append(s)

    local_times_by_week: dict[int, dict[str, int]] = {}
    failed_weeks: list[int] = []

    # Mémoire du run : ce qu'on sait déjà d'une semaine pour un contenu donné.
    # Une semaine est entièrement décrite par son numéro et l'ensemble de ses
    # séances (toutes les autres données sont figées pour la durée du run),
    # donc un même couple redonne le même problème.
    #  - `impossibles` : PROUVÉ sans solution. Les passes suivantes (coupes,
    #    nouvelles graines, dernier recours) ne le recalculent plus.
    #  - `resolues` : horaire déjà trouvé. Sert quand une nouvelle répartition
    #    des semaines, ou le retour au meilleur état, retombe sur un contenu
    #    déjà traité.
    impossibles: set[tuple[int, frozenset[str]]] = set()
    resolues: dict[tuple[int, frozenset[str]], dict[str, int]] = {}

    def _cle(w: int) -> tuple[int, frozenset[str]]:
        return w, frozenset(s.id for s in sessions_by_week.get(w, ()))

    # Étage 3 : les semaines sont RÉSOLUES EN PARALLÈLE. Chaque appel à
    # `_solve_week_with_retry` ne lit que `sessions_by_week[w]` et des données
    # partagées en lecture seule, et son résultat ne dépend que de (w, seed) —
    # les semaines sont donc indépendantes par construction une fois l'étage 2
    # figé. CP-SAT libère le GIL pendant `solve()`, un pool de threads suffit.
    #
    # Le budget CPU est réparti entre les deux niveaux de parallélisme
    # (`_split_cpu_budget`) : lancer N semaines à W workers chacune vaut mieux
    # que 1 semaine à N*W sur ces modèles-là — le rendement de
    # `num_search_workers` sature vite sur un modèle d'une seule semaine
    # (quelques centaines de séances), alors que les semaines, elles, sont
    # parfaitement parallèles.
    #
    # Déterminisme préservé : les résultats sont collectés puis appliqués dans
    # l'ordre CROISSANT des semaines, jamais dans l'ordre d'arrivée du pool.

    def _solve_weeks(
        week_indices: list[int],
        seed_bump: int = 0,
        long_budget: float | None = None,
        sequential: bool = False,
    ) -> None:
        ordered = sorted(week_indices)
        # Recalculée à CHAQUE appel sur le nombre réel de semaines à traiter
        # ICI (pas l'horizon complet) : un retry ciblé sur 1-2 semaines en
        # échec doit leur donner tout le budget CPU, pas se limiter aux 4
        # workers qu'aurait reçus chacune dans le lot initial de 24 semaines
        # (cf. docstring de `_split_cpu_budget`).
        #
        # `sequential=True` (dernier recours, cf. appel plus bas) : force
        # CHAQUE semaine à tourner seule avec la totalité de `num_workers`,
        # au lieu de partager entre plusieurs semaines en parallèle — vérifié
        # empiriquement qu'une recherche à pleine puissance CP-SAT converge
        # là où la même recherche divisée entre plusieurs semaines échoue
        # (cf. docstring de `long_budget` sur `_solve_week_with_retry`).
        if sequential:
            week_parallelism, workers_per_week = 1, num_workers
        else:
            week_parallelism, workers_per_week = _split_cpu_budget(num_workers, len(ordered))

        # Passe LARGE puis reprise CONCENTRÉE. Quand les semaines se partagent
        # les cœurs, chacune n'a que peu de workers : assez pour trouver et
        # améliorer un horaire, pas pour prouver qu'il n'y en a aucun. Une
        # semaine restée sans solution est donc rendue rapidement
        # (`sans_solution_s`, une seule tentative) et reprise ensuite seule,
        # avec tous les cœurs et les tentatives habituelles.
        large = week_parallelism > 1 and workers_per_week < num_workers and long_budget is None
        arret_large = (
            replace(arret_sans_progres, sans_solution_s=SANS_SOLUTION_PASSE_LARGE_S)
            if large and arret_sans_progres is not None
            else arret_sans_progres
        )

        def _run(w: int, concentre: bool = False) -> tuple[int, str, dict[str, int]]:
            cle = _cle(w)
            if cle in impossibles:
                return w, "INFEASIBLE", {}
            if cle in resolues:
                return w, "FEASIBLE", dict(resolues[cle])
            status_name, local_times = _solve_week_with_retry(
                sessions_by_week[w],
                w,
                week_offset,
                teacher_availability=teacher_availability,
                calendar=calendar,
                student_presences=student_presences,
                groups=groups,
                blocked_by_parcours=blocked_by_parcours,
                blocked_by_group=blocked_by_group,
                duos=duos,
                week_detail_time_limit=week_detail_time_limit,
                num_workers=num_workers if concentre else workers_per_week,
                random_seed=random_seed + seed_bump,
                hints=hints,
                planning_event_blocked=planning_event_blocked,
                sae_supervisor_dates=soft_supervisor_dates,
                sae_supervisor_weight=sae_supervisor_weight,
                long_budget=long_budget,
                long_budget_seeds=last_resort_seeds,
                salles_rares=salles_rares,
                arret_sans_progres=arret_sans_progres if concentre else arret_large,
                une_seule_tentative=large and not concentre,
            )
            # Écritures depuis plusieurs fils : chacun n'écrit que la clé de
            # SA semaine, et un ajout dans un set/dict est atomique en CPython.
            if status_name == "INFEASIBLE":
                impossibles.add(cle)
            elif status_name in ("OPTIMAL", "FEASIBLE"):
                resolues[cle] = dict(local_times)
            return w, status_name, local_times

        dispatched = sorted(ordered, key=lambda w: (-len(sessions_by_week[w]), w))
        if week_parallelism > 1 and len(dispatched) > 1:
            with ThreadPoolExecutor(max_workers=week_parallelism) as pool:
                results = list(pool.map(_run, dispatched))
            results.sort(key=lambda r: r[0])
        else:
            results = [_run(w) for w in ordered]

        if large:
            results = [
                r if r[1] in ("OPTIMAL", "FEASIBLE", "INFEASIBLE", "NO_SESSIONS") else _run(r[0], concentre=True)
                for r in results
            ]

        for w, status_name, local_times in results:
            if status_name == "NO_SESSIONS":
                # Le rééquilibrage a pu vider entièrement cette semaine (tout
                # déplacé ailleurs) — rien à placer n'est un succès trivial,
                # pas un échec.
                local_times_by_week.pop(w, None)
                failed_weeks[:] = [fw for fw in failed_weeks if fw != w]
            elif status_name in ("OPTIMAL", "FEASIBLE"):
                local_times_by_week[w] = local_times
                failed_weeks[:] = [fw for fw in failed_weeks if fw != w]
            elif w not in failed_weeks:
                failed_weeks.append(w)

        def _par_parcours(w: int) -> str:
            comptes: dict[str, int] = defaultdict(int)
            for s in sessions_by_week.get(w, ()):
                comptes[s.parcours] += 1
            return ", ".join(f"{parcours} {n}" for parcours, n in sorted(comptes.items()))

        sans_solution = [
            f"{w} ({statut}, {len(sessions_by_week.get(w, ()))} séances : {_par_parcours(w)})"
            for w, statut, _ in results
            if statut not in ("OPTIMAL", "FEASIBLE", "NO_SESSIONS")
        ]
        _journal(
            depart,
            f"horaires de {len(ordered)} semaine(s), {len(ordered) - len(sans_solution)} avec solution"
            + (f" ; sans solution : semaine {', semaine '.join(sans_solution)}" if sans_solution else ""),
        )

    _solve_weeks(sorted(sessions_by_week))

    # ------------------------------------------------------------------
    # Boucle de retour étage 3 -> étage 2 (coupes de Benders logiques)
    # ------------------------------------------------------------------
    # Chaque semaine que l'étage 3 déclare INFEASIBLE est une information dure
    # que l'étage 2 n'avait pas. On la lui rend sous forme de coupe et on lui
    # redemande une répartition — plutôt que de laisser le rééquilibrage
    # déplacer des séances au jugé, sans jamais comprendre pourquoi.
    #
    # Seules les semaines PROUVÉES infaisables produisent une coupe : une
    # semaine simplement trop lente (`UNKNOWN`) n'a rien démontré, l'interdire
    # écarterait peut-être une solution valable.
    #
    # On garde le MEILLEUR état rencontré, jamais le dernier. Une coupe est
    # valide — elle n'écarte aucune solution réalisable — mais rien ne garantit
    # que la répartition SUIVANTE soit plus facile à réaliser : l'étage 2
    # optimise un proxy, pas la faisabilité réelle. Sans ce garde-fou, un bon
    # résultat pourrait être écrasé par un moins bon, exactement le piège
    # corrigé le 12/08/2026 sur la boucle de tentatives (cf. docs/DATA.md).
    coupes: list[tuple[int, list[str]]] = []
    meilleur: tuple[int, dict[str, int], dict[int, dict[str, int]], list[int]] | None = None

    def _seances_manquantes() -> int:
        # Compte de SÉANCES non placées — pas de semaines en échec. Mesuré le
        # 26/08/2026 : une coupe peut faire passer 10 semaines en échec à 7
        # tout en concentrant tellement de séances dans ces 7 semaines que le
        # nombre RÉEL de séances non placées augmente (2100 -> 1712 sur un run
        # réel). Compter les semaines aurait gardé ce résultat comme
        # "meilleur" alors qu'il est nettement pire — exactement le piège déjà
        # documenté pour `RunScore` (cf. scripts/solve_until_ok.py, correctif
        # du 12/08/2026) : ce qui compte n'est jamais "combien de conteneurs
        # ont un problème", mais "combien d'heures d'enseignement manquent".
        return sum(len(sessions_by_week.get(w, ())) for w in failed_weeks)

    def _memoriser_si_meilleur() -> None:
        nonlocal meilleur
        manquantes = _seances_manquantes()
        if meilleur is None or manquantes < meilleur[0]:
            meilleur = (
                manquantes,
                dict(week_by_session),
                {w: dict(t) for w, t in local_times_by_week.items()},
                list(failed_weeks),
            )

    if benders_rounds > 0:
        _memoriser_si_meilleur()

    tours_sans_gain = 0
    for tour in range(max(0, benders_rounds)):
        if not failed_weeks:
            break
        nouvelles = _cuts_from_failed_weeks(
            failed_weeks, sessions_by_week, week_offset, calendar=calendar,
            teacher_availability=teacher_availability, groups=groups,
            student_presences=student_presences, duos=duos,
            blocked_by_parcours=blocked_by_parcours, blocked_by_group=blocked_by_group,
            planning_event_blocked=planning_event_blocked,
            deja_prouvees=impossibles,
        )
        if not nouvelles:
            break  # aucune semaine prouvée : les coupes n'ont rien à apprendre
        coupes.extend(nouvelles)
        _journal(depart, f"tour {tour + 1} : {len(nouvelles)} coupe(s), nouvelle répartition par semaine")
        for semaine_coupee, noyau in nouvelles:
            # Les séances qui ne tiennent pas ensemble dans la semaine : sans
            # elles, on sait qu'une semaine est impossible, jamais pourquoi.
            _journal(
                depart,
                f"  semaine {semaine_coupee}, {len(noyau)} séance(s) incompatibles : "
                + ", ".join(sorted(noyau)[:40]) + (" …" if len(noyau) > 40 else ""),
            )

        relance = assign_weeks(
            unlocked, groups, weeks,
            duos=duos, blocked_by_parcours=blocked_by_parcours,
            blocked_by_group=blocked_by_group, student_presences=student_presences,
            teacher_availability=teacher_availability, calendar=calendar,
            week_offset=week_offset, teacher_weekly_cap_slots=teacher_weekly_cap_slots,
            fi_cap_slots=stage2_fi_cap, fc_cap_slots=stage2_fc_cap,
            time_limit_seconds=week_assignment_time_limit,
            num_workers=num_workers, random_seed=random_seed + 1000 * (tour + 1),
            fi_max_week=fi_max_week, fi_min_week=fi_min_week, fc_min_week=fc_min_week,
            cap_exceptions=cap_exceptions, physical_margin=physical_margin,
            spread_weight=spread_weight, forbidden_combinations=coupes,
            planning_event_blocked=planning_event_blocked,
            depart=dict(week_by_session), poids_stabilite=POIDS_STABILITE_REPRISE,
            debut_alternants=week_result.debuts_souples, debut_alternants_dur=False,
        )
        if relance.status not in ("OPTIMAL", "FEASIBLE"):
            break  # les coupes rendent l'étage 2 infaisable : on garde l'existant

        # Nouvelle répartition. Ne re-résoudre QUE les semaines dont le contenu
        # a réellement changé : une coupe ne déplace en général qu'une poignée
        # de séances, et un étage 3 complet sur 24 semaines est ce qui coûte
        # l'essentiel du temps d'un run. Une semaine au contenu identique garde
        # son horaire déjà calculé — il reste valide, rien de ce qui la
        # concerne n'a bougé.
        avant = {w: {x.id for x in ss} for w, ss in sessions_by_week.items()}

        sessions_by_week.clear()
        week_by_session.clear()
        week_by_session.update(relance.week_by_session)
        for s in unlocked:
            sessions_by_week[week_by_session[s.id]].append(s)

        apres = {w: {x.id for x in ss} for w, ss in sessions_by_week.items()}
        changees = sorted(
            w for w in set(avant) | set(apres)
            if avant.get(w, set()) != apres.get(w, set())
        )
        for w in changees:
            local_times_by_week.pop(w, None)
            if w in failed_weeks:
                failed_weeks.remove(w)
        # Une semaine devenue vide n'est plus un échec : il n'y a rien à y placer.
        for w in list(failed_weeks):
            if not apres.get(w):
                failed_weeks.remove(w)

        if not changees:
            break  # l'étage 2 rend la même chose : les coupes n'apportent plus rien
        reste_avant = meilleur[0] if meilleur is not None else _seances_manquantes()
        _solve_weeks(changees, seed_bump=7_000 * (tour + 1))
        _memoriser_si_meilleur()
        # Un tour qui n'a rien gagné n'en annonce pas un meilleur : mesuré le
        # 17/11 puis le 01/12/2026 sur le semestre pair, la semaine impossible
        # revient à chaque tour (son noyau, 43 séances d'un même module, reste
        # groupé quoi qu'interdise la coupe) et les tours 2 et 3 recalculaient
        # une vingtaine de semaines pour rien — plus de la moitié du temps du
        # run. Le rééquilibrage ci-dessous, lui, déplace ces séances.
        # Depuis les coupes sur noyaux minimaux, un tour peut aussi révéler un
        # autre conflit avant de gagner (mesuré le 01/12/2026 sur les données
        # réelles) : on ne s'arrête qu'après DEUX tours de suite sans gain.
        if _seances_manquantes() >= reste_avant:
            tours_sans_gain += 1
            if tours_sans_gain >= 2:
                break
        else:
            tours_sans_gain = 0

    # Restauration du meilleur état : la dernière répartition essayée n'est pas
    # forcément la meilleure (cf. commentaire ci-dessus). Comparaison sur le
    # même critère que `_memoriser_si_meilleur` : des SÉANCES manquantes, pas
    # des semaines en échec.
    if meilleur is not None and _seances_manquantes() > meilleur[0]:
        _, best_weeks, best_times, best_failed = meilleur
        week_by_session.clear()
        week_by_session.update(best_weeks)
        sessions_by_week.clear()
        for s in unlocked:
            sessions_by_week[week_by_session[s.id]].append(s)
        local_times_by_week.clear()
        local_times_by_week.update(best_times)
        failed_weeks[:] = best_failed

    # Rééquilibrage : une semaine en échec après re-essai (budget x3) est
    # souvent due à une concentration locale (ex. un même enseignant surchargé
    # cette semaine-là, cf. docs/DATA.md §14) plutôt qu'à une vraie
    # impossibilité — déplacer quelques séances vers une semaine voisine avec
    # de la marge, puis ne re-résoudre QUE les semaines touchées (rapide,
    # quelques secondes chacune), au lieu de tout recalculer.
    if failed_weeks and groups:
        cohorts = build_student_cohorts(groups)
        group_by_id = {g.id: g for g in groups}
        niveau_tp: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        for triplet in triplets_tp_au_meme_niveau(unlocked, groups):
            for sid in triplet:
                niveau_tp[sid].append(triplet)

        # cf. docstring de `_rebalance_failed_weeks` : mêmes calendriers de
        # présence FC que la contrainte dure de l'étage 2 ci-dessus, pour
        # que le rééquilibrage ne les viole jamais après coup.
        allowed_weeks_by_parcours: dict[str, set[int]] = {}
        if student_presences and calendar:
            presence_by_parcours_rb: dict[str, StudentPresence] = {}
            for p in student_presences:
                for key in p.parcours_keys:
                    presence_by_parcours_rb[key] = p
            for parcours_key, presence in presence_by_parcours_rb.items():
                if not presence.presence_dates:
                    continue
                days = allowed_week_days_for_parcours(presence, calendar, week_offset, weeks)
                allowed_weeks_by_parcours[parcours_key] = {w for w, _ in days}

        # Capacité physique par semaine et par parcours — même calcul que
        # l'étage 2 (cf. `_physical_slots_by_week`), pour que le
        # rééquilibrage ne déplace jamais vers une semaine qui ne peut pas
        # physiquement absorber la séance.
        presence_days_rb: dict[str, set[tuple[int, int]]] = {}
        for p in student_presences or []:
            if p.presence_dates and calendar:
                d = allowed_week_days_for_parcours(p, calendar, week_offset, weeks)
                for k in p.parcours_keys:
                    presence_days_rb[k] = d
        physical_by_parcours: dict[str, list[int]] = {}
        for parcours_key in {s.parcours for s in unlocked}:
            physical_by_parcours[parcours_key] = _physical_slots_by_week(
                parcours_key, weeks, calendar, week_offset,
                blocked_by_parcours.get(parcours_key, set()),
                presence_days_rb.get(parcours_key),
                "FC" in parcours_key,
                _evenements_du_parcours(planning_event_blocked, parcours_key),
            )
        capacite_enseignants = _CapaciteEnseignants(
            teacher_availability, weeks, calendar, week_offset,
            blocked_by_parcours, blocked_by_group, planning_event_blocked,
        )
        # Calculées ICI, sur l'état ENCORE INTACT de l'étage 2 (avant tout
        # déplacement) — cf. docstring de `_eval_after_content_bounds` : bug
        # réel du 12/08/2026, le rééquilibrage cassait silencieusement la
        # garantie "éval après le dernier contenu de chaque cohorte" que
        # l'étage 2 vient de satisfaire, faute de la connaître.
        eval_min_week, content_max_week = _eval_after_content_bounds(unlocked, groups, week_by_session)
        # Fenêtres de dates civiles : mêmes bornes pour le rééquilibrage que
        # pour l'étage 2, sinon il les casse (cf. `_date_window_weeks_by_session`).
        date_window_weeks = _date_window_weeks_by_session(
            unlocked, calendar, week_offset, weeks,
            Path(__file__).resolve().parents[3] / "data" / "config",
        )
        for round_idx in range(6):
            if not failed_weeks:
                break
            touched = _rebalance_failed_weeks(
                list(failed_weeks),
                sessions_by_week,
                week_by_session,
                session_by_id,
                weeks,
                duos=duos,
                cohorts=cohorts,
                group_by_id=group_by_id,
                teacher_weekly_cap_slots=teacher_weekly_cap_slots,
                # Le vrai plafond : la marge de la répartition par semaine est
                # justement ce dont un déplacement de secours peut se servir.
                fi_cap_slots=fi_cap_slots,
                fc_cap_slots=fc_cap_slots,
                blocked_by_parcours=blocked_by_parcours,
                allowed_weeks_by_parcours=allowed_weeks_by_parcours,
                physical_by_parcours=physical_by_parcours,
                fc_min_week=fc_min_week,
                fi_max_week=fi_max_week, fi_min_week=fi_min_week,
                niveau_tp=niveau_tp,
                eval_min_week=eval_min_week,
                content_max_week=content_max_week,
                date_window_weeks=date_window_weeks,
                cap_exceptions=cap_exceptions,
                capacite_enseignants=capacite_enseignants,
            )
            _journal(
                depart,
                f"rééquilibrage {round_idx + 1} : semaines en échec {sorted(failed_weeks)}, "
                f"semaines touchées {sorted(touched)}",
            )
            if not touched:
                break
            _solve_weeks(sorted(touched), seed_bump=(round_idx + 1) * 20_000)

    # Dernier filet, peu coûteux : le rééquilibrage épuisé (6 rounds) laisse
    # parfois 1-2 semaines en échec alors qu'une seed encore différente, sans
    # rien déplacer, suffit (même logique que `_solve_week_with_retry`, à
    # l'échelle de l'orchestrateur) — bien moins cher qu'un restart complet du
    # pipeline (étage 2 + toutes les semaines) côté appelant, cf.
    # `TimetableSolver.solve_decomposed` qui ne garde plus qu'UN filet de
    # sécurité au lieu de ré-essayer systématiquement le pipeline entier.
    for extra_round in range(3):
        if not failed_weeks:
            break
        _solve_weeks(sorted(failed_weeks), seed_bump=500_000 + extra_round * 20_000)

    # Dernier recours (12/08/2026) : au-delà des rounds ci-dessus (semaines
    # encore réparties en parallèle, donc PAS pleine puissance CP-SAT
    # chacune), certaines semaines restent en échec non pas parce qu'elles
    # sont infaisables, mais parce qu'il leur faut une recherche CONTINUE
    # plus longue sur UNE SEULE seed, à pleine puissance — vérifié
    # empiriquement : semaine 12 réelle (256 séances), fractionnée en 3
    # tentatives à budget standard (dont seeds différentes) -> UNKNOWN,
    # 400s continus sur LA MÊME seed, pleine puissance -> FEASIBLE immédiat
    # (cf. docs/DATA.md §58). Résolues ICI une par une, JAMAIS en parallèle
    # (il ne reste que quelques semaines à ce stade — autant leur donner
    # tout le budget CPU plutôt que de le refractionner) avec un budget
    # nettement plus long ; s'arrête dès qu'une semaine réussit, sans
    # attendre le budget complet.
    if failed_weeks:
        # 300s par tentative (12/08/2026, 3e itération — 150s s'est révélé
        # trop juste sur un run réel malgré `stop_at_first_solution` : les
        # semaines qui arrivent jusqu'ici ont déjà traversé 9 rounds de
        # rééquilibrage/retry, leur composition résiduelle n'est plus celle,
        # plus simple, d'un étage 2 fraîchement calculé — cf. docs/DATA.md
        # §58). `stop_at_first_solution` reste actif : une tentative qui
        # RÉUSSIT s'arrête toujours presque immédiatement quel que soit ce
        # plafond, qui ne coûte donc cher que sur les tentatives qui échouent
        # réellement.
        last_resort_budget = (
            last_resort_seconds
            if last_resort_seconds is not None
            else max(week_detail_time_limit * 3, 300.0)
        )
        _journal(depart, f"dernier recours : semaines {sorted(failed_weeks)}, {last_resort_budget:.0f} s chacune")
        for w in sorted(failed_weeks):
            _solve_weeks([w], seed_bump=900_000, long_budget=last_resort_budget, sequential=True)

    # Dernier filet ULTIME (13/08/2026, retour utilisateur — compromis
    # explicite demandé entre "garantie stricte éval-après-contenu" et
    # "atteindre 100% des séances placées", cf. docs/DATA.md §60.2/§61) :
    # si des semaines résistent encore à TOUT ce qui précède (rééquilibrage
    # borné + retries + dernier recours ci-dessus, bornes `eval_min_week`/
    # `content_max_week` actives partout jusqu'ici), retente le
    # rééquilibrage UNE fois de plus SANS ces bornes. Elles restent le
    # comportement par défaut PARTOUT ailleurs (la vaste majorité des
    # rééquilibrages s'en satisfont sans y toucher) — seulement levées ici,
    # en dernier recours, sur les quelques semaines qui n'ont littéralement
    # aucune autre issue : une séance non placée DU TOUT est un dommage plus
    # grave qu'un ordre éval/contenu ponctuellement rompu pour la sauver.
    # Jamais déclenché si les bornes n'ont empêché aucun mouvement utile.
    if failed_weeks and groups:
        touched = _rebalance_failed_weeks(
            list(failed_weeks),
            sessions_by_week,
            week_by_session,
            session_by_id,
            weeks,
            duos=duos,
            cohorts=cohorts,
            group_by_id=group_by_id,
            teacher_weekly_cap_slots=teacher_weekly_cap_slots,
            fi_cap_slots=fi_cap_slots,
            fc_cap_slots=fc_cap_slots,
            blocked_by_parcours=blocked_by_parcours,
            allowed_weeks_by_parcours=allowed_weeks_by_parcours,
            physical_by_parcours=physical_by_parcours,
            fc_min_week=fc_min_week,
            fi_max_week=fi_max_week, fi_min_week=fi_min_week,
            niveau_tp=niveau_tp,
            cap_exceptions=cap_exceptions,
            capacite_enseignants=capacite_enseignants,
            # Les fenêtres de dates restent, elles, TOUJOURS respectées : ce
            # dernier recours ne lève que les bornes éval/contenu (compromis
            # explicite §61), pas une contrainte dure de calendrier.
            date_window_weeks=date_window_weeks,
            # Volontairement PAS de eval_min_week/content_max_week ici, cf.
            # commentaire ci-dessus.
        )
        if touched:
            _solve_weeks(sorted(touched), seed_bump=950_000)
            if failed_weeks:
                for w in sorted(failed_weeks):
                    _solve_weeks([w], seed_bump=980_000, long_budget=last_resort_budget, sequential=True)

    placements: list[PlacedSession] = []
    for w, local_times in local_times_by_week.items():
        for s in sessions_by_week[w]:
            t_local = local_times.get(s.id)
            if t_local is None:
                continue
            day = t_local // SLOTS_PER_DAY
            slot = t_local % SLOTS_PER_DAY
            placements.append(
                PlacedSession(
                    session_id=s.id,
                    week=w,
                    day=day,
                    slot=slot,
                    course_code=s.course_code,
                    group_ids=s.group_ids,
                    teacher_codes=s.teacher_codes,
                )
            )

    if failed_weeks:
        return SolverResult(
            status=f"PARTIAL_WEEKS_FAILED:{sorted(failed_weeks)}",
            placements=placements,
        )

    return SolverResult(status="FEASIBLE", placements=placements)
