"""Contraintes dures : ordonnancement, progression, dispos, calendrier."""

from __future__ import annotations

import warnings
from collections import defaultdict
from datetime import date

from ortools.sat.python import cp_model

from cal_iut.calendar.academic import AcademicCalendar, department_week_number
from cal_iut.ingestion.constraints_loader import StudentPresence, allowed_week_days_for_parcours
from cal_iut.models.entities import (
    CourseMinWeekRule,
    Group,
    OrdonnancementPosition,
    SessionDateWindowRule,
    SessionType,
    TeacherAvailability,
    TeacherDuo,
)
from cal_iut.models.session import SessionToPlace
from cal_iut.models.timetable import DAYS_PER_WEEK, SLOTS_PER_DAY, TimeSlot, WeekDay


def _sessions_by_course(sessions: list[SessionToPlace]) -> dict[str, list[str]]:
    index: dict[str, list[str]] = {}
    for session in sessions:
        key = f"{session.course_code}:{session.semestre}:{session.parcours}"
        index.setdefault(key, []).append(session.id)
    return index


def _group_session_ids(
    session_ids: list[str],
    session_index: dict[str, SessionToPlace],
) -> dict[str, list[str]]:
    by_group: dict[str, list[str]] = defaultdict(list)
    for sid in session_ids:
        for gid in session_index[sid].group_ids:
            by_group[gid].append(sid)
    return by_group


def add_ordonnancement_constraints(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    horizon: int,
    *,
    soft: bool = False,
    weight: int = 80,
    strict_mean: bool = True,
) -> list[cp_model.IntVar]:
    """
    Before / after / same entre matières, évalué **par groupe étudiant réel**
    (le même groupe brut, ex. but1-tp-a, doit voir la source avant/après la cible),
    et non sur l'ensemble de la matière tous groupes confondus.

    La version "toute la matière" (max(source) < min(target) sur TOUTES les
    séances, tous groupes) est presque toujours violée dès que le cours est
    étalé sur le semestre (objectif spread) : il suffit qu'un seul groupe finisse
    tard pour bloquer tous les autres. Par groupe, la contrainte reste fidèle à
    l'intention pédagogique ("ce groupe doit finir A avant de commencer B") tout
    en restant satisfiable.

    En soft=True (cohortes étudiantes) : comparaison de la position MOYENNE
    (produit croisé, pas de division) plutôt que max/min stricts. Deux modes :
    - `strict_mean=True` (par défaut) : contrainte DURE — l'ordonnancement est
      jugé pédagogiquement essentiel (retour utilisateur explicite), on
      accepte un temps de calcul plus long plutôt qu'une violation silencieuse.
    - `strict_mean=False` : pénalité molle (poids `weight`), utile en secours
      si la version dure s'avère infaisable sur un jeu de données donné.
    """
    by_course = _sessions_by_course(sessions)
    session_index = {s.id: s for s in sessions}
    seen_pairs: set[tuple[str, str, str]] = set()
    penalties: list[cp_model.IntVar] = []

    for session in sessions:
        ordonnancement = session.metadata.get("ordonnancement") or []
        for raw in ordonnancement:
            position = str(raw.get("position", ""))
            target_code = str(raw.get("target_course_code", ""))
            semestre = str(raw.get("semestre", session.semestre))
            if not target_code:
                continue

            source_key = f"{session.course_code}:{semestre}:{session.parcours}"
            target_key = f"{target_code}:{semestre}:{session.parcours}"
            pair_key = (position, source_key, target_key)
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)

            source_ids = by_course.get(source_key, [])
            target_ids = by_course.get(target_key, [])
            if not source_ids or not target_ids:
                continue

            if position == OrdonnancementPosition.SAME.value:
                if soft:
                    penalties.extend(
                        _soft_link_same_course_sessions(
                            model, source_ids, target_ids, session_starts, session_index, weight
                        )
                    )
                else:
                    _link_same_course_sessions(
                        model, source_ids, target_ids, session_starts, session_index
                    )
                continue

            source_by_group = _group_session_ids(source_ids, session_index)
            target_by_group = _group_session_ids(target_ids, session_index)
            common_groups = sorted(set(source_by_group) & set(target_by_group))
            if not common_groups:
                # Pas de groupe brut partagé (rare) : repli sur la comparaison globale.
                common_groups = ["__all__"]
                source_by_group = {"__all__": source_ids}
                target_by_group = {"__all__": target_ids}

            for gid in common_groups:
                s_ids = source_by_group[gid]
                t_ids = target_by_group[gid]
                s_starts = [session_starts[sid] for sid in s_ids]
                t_starts = [session_starts[sid] for sid in t_ids]
                safe = f"{position}_{source_key}_{target_key}_{gid}".replace(":", "_").replace("-", "_")

                if not soft:
                    # Mode dur (petits tests / pas de cohortes) : séparation stricte
                    # max(A) < min(B) reste adapté quand le semestre n'est pas saturé.
                    if position == OrdonnancementPosition.BEFORE.value:
                        max_source = model.new_int_var(0, horizon - 1, f"max_src_{safe}")
                        min_target = model.new_int_var(0, horizon - 1, f"min_tgt_{safe}")
                        model.add_max_equality(max_source, s_starts)
                        model.add_min_equality(min_target, t_starts)
                        model.add(max_source < min_target)
                    elif position == OrdonnancementPosition.AFTER.value:
                        min_source = model.new_int_var(0, horizon - 1, f"min_src_{safe}")
                        max_target = model.new_int_var(0, horizon - 1, f"max_tgt_{safe}")
                        model.add_min_equality(min_source, s_starts)
                        model.add_max_equality(max_target, t_starts)
                        model.add(min_source > max_target)
                    continue

                # Cohortes réelles, semestre chargé : comparer la position
                # MOYENNE des séances plutôt que max<min. Un cours étalé sur
                # tout le semestre (objectif "spread") rend max<min quasi
                # impossible à satisfaire même par groupe ; la moyenne capture
                # "A se déroule globalement avant B" sans exiger une
                # séparation totale, ce qui reste satisfiable en pratique.
                # Comparaison par produit croisé pour éviter la division :
                # sum(A)/len(A) < sum(B)/len(B)  <=>  sum(A)*len(B) < sum(B)*len(A)
                sum_source = cp_model.LinearExpr.sum(s_starts)
                sum_target = cp_model.LinearExpr.sum(t_starts)
                lhs = sum_source * len(t_ids)
                rhs = sum_target * len(s_ids)

                if strict_mean:
                    if position == OrdonnancementPosition.BEFORE.value:
                        model.add(lhs < rhs)
                    else:
                        model.add(lhs > rhs)
                    continue

                ok = model.new_bool_var(f"ord_ok_{safe}")
                if position == OrdonnancementPosition.BEFORE.value:
                    model.add(lhs < rhs).only_enforce_if(ok)
                else:  # AFTER
                    model.add(lhs > rhs).only_enforce_if(ok)
                pen = model.new_int_var(0, weight, f"ord_pen_{safe}")
                model.add(pen == 0).only_enforce_if(ok)
                model.add(pen == weight).only_enforce_if(ok.Not())
                penalties.append(pen)

    return penalties


def _link_same_course_sessions(
    model: cp_model.CpModel,
    source_ids: list[str],
    target_ids: list[str],
    session_starts: dict[str, cp_model.IntVar],
    session_index: dict[str, SessionToPlace],
) -> None:
    source_by_order = _index_by_sequence(source_ids, session_index)
    target_by_order = _index_by_sequence(target_ids, session_index)
    for order, source_sid in source_by_order.items():
        target_sid = target_by_order.get(order)
        if target_sid:
            model.add(session_starts[source_sid] == session_starts[target_sid])


def _soft_link_same_course_sessions(
    model: cp_model.CpModel,
    source_ids: list[str],
    target_ids: list[str],
    session_starts: dict[str, cp_model.IntVar],
    session_index: dict[str, SessionToPlace],
    weight: int,
) -> list[cp_model.IntVar]:
    penalties: list[cp_model.IntVar] = []
    source_by_order = _index_by_sequence(source_ids, session_index)
    target_by_order = _index_by_sequence(target_ids, session_index)
    for order, source_sid in source_by_order.items():
        target_sid = target_by_order.get(order)
        if not target_sid:
            continue
        ok = model.new_bool_var(f"same_ok_{source_sid}_{target_sid}")
        model.add(session_starts[source_sid] == session_starts[target_sid]).only_enforce_if(ok)
        pen = model.new_int_var(0, weight, f"same_pen_{source_sid}_{target_sid}")
        model.add(pen == 0).only_enforce_if(ok)
        model.add(pen == weight).only_enforce_if(ok.Not())
        penalties.append(pen)
    return penalties


def _index_by_sequence(
    session_ids: list[str],
    session_index: dict[str, SessionToPlace],
) -> dict[int, str]:
    result: dict[int, str] = {}
    for sid in session_ids:
        session = session_index[sid]
        if session.sequence_order is not None and sid not in result.values():
            # une séance représentative par ordre (CM promo) — pour TD/TP plusieurs groupes
            key = session.sequence_order
            if key not in result:
                result[key] = sid
    return result


def tp_en_avance_sur_td(avant: SessionToPlace, apres: SessionToPlace) -> bool:
    """Vrai pour la seule relation que la progression n'impose PAS : un TP
    prévu après un TD peut passer avant lui (décision du 01/12/2026)."""
    return avant.session_type == SessionType.TD and apres.session_type == SessionType.TP


def paires_d_ordre_d_une_vue(visibles: list[SessionToPlace]) -> list[tuple[SessionToPlace, SessionToPlace]]:
    """Paires `(avant, après)` que la progression d'un module impose parmi les
    séances que suit un même public (un groupe brut, ou une cohorte).

    Règle du 01/12/2026 (Jules Crevoisier) : « si on dit que le TD3 doit
    arriver après le TP4, on peut aller jusqu'au TP6 et ensuite mettre le
    TD3 ». Une séance ne passe jamais avant celles qui la précèdent dans la
    progression, à une exception près : un TP peut prendre de l'avance sur
    les TD. Le TD, lui, attend toujours ce qui le précède.

    Chaque séance est donc reliée à la DERNIÈRE séance de chaque type placée
    avant elle dans la progression, sauf TD → TP. Relier seulement les
    voisines immédiates ne suffit plus : dans CM, TD, TP, le TP resterait
    sans lien avec le CM une fois le lien TD → TP retiré. Deux séances de
    même rang ne sont pas ordonnées entre elles.
    """
    ordonnees = sorted(visibles, key=lambda s: (s.sequence_order or 0, s.id))
    paires: list[tuple[SessionToPlace, SessionToPlace]] = []
    derniere_par_type: dict[SessionType, SessionToPlace] = {}
    debut = 0
    for seance in ordonnees:
        # Les séances de rang strictement inférieur deviennent des précédentes.
        while (ordonnees[debut].sequence_order or 0) < (seance.sequence_order or 0):
            derniere_par_type[ordonnees[debut].session_type] = ordonnees[debut]
            debut += 1
        for precedente in derniere_par_type.values():
            if not tp_en_avance_sur_td(precedente, seance):
                paires.append((precedente, seance))
    return paires


def groupes_freres(groups: list[Group] | None) -> list[tuple[str, tuple[str, ...]]]:
    """Familles de groupes qui avancent ensemble dans un module :
    `(parcours, groupes frères)`. Tous les groupes de TP d'un parcours sont
    frères, tous ses groupes de TD aussi (précision du 01/12/2026 : « il faut
    absolument que TOUS les groupes aient fait leur 2e TP avant d'enchaîner
    sur le TD », pas seulement les deux TP d'un même TD)."""
    if not groups:
        return []
    familles: dict[tuple[str, str], list[str]] = defaultdict(list)
    for g in groups:
        if g.kind in ("tp", "td"):
            familles[(g.parcours, g.kind)].append(g.id)
    return [
        (parcours, tuple(sorted(ids)))
        for (parcours, _kind), ids in sorted(familles.items())
        if len(ids) > 1
    ]


def seances_jumelles(
    sessions: list[SessionToPlace],
    groups: list[Group] | None,
) -> list[tuple[str, SessionToPlace, SessionToPlace]]:
    """Séances de même rang chez deux groupes frères : `(parcours, a, b)`.

    Demande du 01/12/2026 (Jules Crevoisier) : « sur certains modules
    certains TP ou TD ont déjà fini alors que d'autres il leur reste encore
    des séances ». La n-ième séance d'un type donné du groupe A est la
    jumelle de la n-ième du groupe B, son frère (cf. `groupes_freres`). Les
    frères sont reliés de proche en proche (A-B, B-C), ce qui suffit à les
    tenir ensemble sans multiplier les paires.
    """
    par_groupe: dict[tuple[str, str, str, SessionType], list[SessionToPlace]] = defaultdict(list)
    for s in sessions:
        if s.sequence_order is None or s.is_eval or len(s.group_ids) != 1:
            continue
        par_groupe[(s.course_code, s.semestre, s.group_ids[0], s.session_type)].append(s)
    for liste in par_groupe.values():
        liste.sort(key=lambda s: (s.sequence_order or 0, s.id))

    modules = sorted({(code, semestre, genre) for code, semestre, _gid, genre in par_groupe})
    jumelles: list[tuple[str, SessionToPlace, SessionToPlace]] = []
    for parcours, freres in groupes_freres(groups):
        for code, semestre, genre in modules:
            presents = [gid for gid in freres if (code, semestre, gid, genre) in par_groupe]
            for gauche, droite in zip(presents, presents[1:]):
                for a, b in zip(par_groupe[(code, semestre, gauche, genre)], par_groupe[(code, semestre, droite, genre)]):
                    jumelles.append((parcours, a, b))
    return jumelles


def td_par_parcours(
    sessions: list[SessionToPlace],
    groups: list[Group] | None,
) -> dict[tuple[str, str, str], list[SessionToPlace]]:
    """(module, semestre, parcours) -> ses TD, tous groupes confondus."""
    parcours_du_groupe = {g.id: g.parcours for g in groups or []}
    resultat: dict[tuple[str, str, str], list[SessionToPlace]] = defaultdict(list)
    for s in sessions:
        if s.session_type != SessionType.TD or s.sequence_order is None:
            continue
        for parcours in sorted({parcours_du_groupe.get(gid, s.parcours) for gid in s.group_ids}):
            resultat[(s.course_code, s.semestre, parcours)].append(s)
    return resultat


def triplets_tp_au_meme_niveau(
    sessions: list[SessionToPlace],
    groups: list[Group] | None,
) -> list[tuple[str, str, str]]:
    """`(tp_a, tp_b, td)` : deux TP jumeaux et un TD du même module et du même
    parcours. La règle « groupes de TP au même niveau » demande que les deux
    TP soient du même côté du TD (cf. `add_tp_au_meme_niveau_constraints`).
    Sert à ceux qui déplacent une séance sans passer par un modèle."""
    tds = td_par_parcours(sessions, groups)
    triplets: list[tuple[str, str, str]] = []
    for parcours, a, b in seances_jumelles(sessions, groups):
        if a.session_type != SessionType.TP:
            continue
        for td in tds.get((a.course_code, a.semestre, parcours), ()):
            triplets.append((a.id, b.id, td.id))
    return triplets


def add_tp_au_meme_niveau_constraints(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    groups: list[Group] | None,
    *,
    domains: dict[str, set[int]] | None = None,
) -> int:
    """Quand un TD a lieu, tous les groupes de TP en sont au même point.

    Demande du 01/12/2026 : « si le TP-B en est à sa 2e séance et que
    l'enseignant a mis un TD derrière, il faut absolument que TOUS les
    groupes aient fait leur 2e TP avant d'enchaîner sur le TD ». Pour chaque
    TD du module et chaque paire de TP jumeaux (cf. `seances_jumelles`)
    présents dans le modèle : les deux TP sont du même côté du TD. Rend le
    nombre de contraintes posées.
    """
    tds = td_par_parcours([s for s in sessions if s.id in session_starts], groups)
    cotes: dict[tuple[str, str], cp_model.IntVar | int] = {}

    def _avant(sid: str, td_id: str) -> cp_model.IntVar | int:
        cle = (sid, td_id)
        if cle in cotes:
            return cotes[cle]
        if domains is not None:
            ds = domains.get(sid)
            dt = domains.get(td_id)
            if ds and dt:
                if max(ds) < min(dt):
                    cotes[cle] = 1
                    return 1
                if min(ds) >= max(dt):
                    cotes[cle] = 0
                    return 0
        avant = model.new_bool_var(f"niv_{sid}_{td_id}")
        model.add(session_starts[sid] < session_starts[td_id]).only_enforce_if(avant)
        model.add(session_starts[sid] >= session_starts[td_id]).only_enforce_if(avant.Not())
        cotes[cle] = avant
        return avant

    count = 0
    for parcours, a, b in seances_jumelles(sessions, groups):
        if a.session_type != SessionType.TP or a.id not in session_starts or b.id not in session_starts:
            continue
        for td in tds.get((a.course_code, a.semestre, parcours), ()):
            va = _avant(a.id, td.id)
            vb = _avant(b.id, td.id)
            if va is vb:
                continue
            if isinstance(va, int) and isinstance(vb, int):
                if va != vb:
                    model.add_bool_or([])
                    count += 1
                continue
            model.add(va == vb)
            count += 1
    return count


def paires_td_avant_tp(visibles: list[SessionToPlace]) -> list[tuple[SessionToPlace, SessionToPlace]]:
    """Paires `(TD, TP)` de la progression qu'on PRÉFÈRE respecter sans les
    imposer : le dernier TD prévu avant chaque TP. Précision du 01/12/2026 :
    « l'ordre de base d'un module, c'est CM → TD → TP […] ne s'écarter de la
    progression désignée par l'enseignant que si on n'a pas le choix »."""
    ordonnees = sorted(visibles, key=lambda s: (s.sequence_order or 0, s.id))
    paires: list[tuple[SessionToPlace, SessionToPlace]] = []
    dernier_td: SessionToPlace | None = None
    debut = 0
    for seance in ordonnees:
        while (ordonnees[debut].sequence_order or 0) < (seance.sequence_order or 0):
            if ordonnees[debut].session_type == SessionType.TD:
                dernier_td = ordonnees[debut]
            debut += 1
        if dernier_td is not None and seance.session_type == SessionType.TP:
            paires.append((dernier_td, seance))
    return paires


def paires_td_avant_tp_par_cohorte(
    sessions: list[SessionToPlace],
    groups: list[Group] | None,
) -> list[tuple[str, str]]:
    """`paires_td_avant_tp` pour chaque cohorte réelle, sans doublon."""
    from cal_iut.solver.resources import build_student_cohorts

    cohortes = build_student_cohorts(groups) if groups else {}
    par_cours: dict[tuple[str, str], list[SessionToPlace]] = defaultdict(list)
    for s in sessions:
        if s.sequence_order is not None:
            par_cours[(s.course_code, s.semestre)].append(s)
    paires: set[tuple[str, str]] = set()
    for seances in par_cours.values():
        for ids in cohortes.values():
            visibles = [s for s in seances if ids.intersection(s.group_ids)]
            paires.update((a.id, b.id) for a, b in paires_td_avant_tp(visibles))
    return sorted(paires)


def add_td_avant_tp_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    groups: list[Group] | None,
    weight: int,
    *,
    domains: dict[str, set[int]] | None = None,
) -> list[cp_model.LinearExprT]:
    """Pénalité pour chaque TP placé avant le TD que la progression met
    devant lui (cf. `paires_td_avant_tp`). Dernier recours, pas un interdit."""
    if weight <= 0:
        return []
    penalites: list[cp_model.LinearExprT] = []
    for index, (td_id, tp_id) in enumerate(paires_td_avant_tp_par_cohorte(sessions, groups)):
        if td_id not in session_starts or tp_id not in session_starts:
            continue
        if domains is not None:
            dt = domains.get(td_id)
            dp = domains.get(tp_id)
            if dt and dp:
                if min(dp) > max(dt):
                    continue
                if max(dp) < min(dt):
                    penalites.append(model.new_int_var(weight, weight, f"tpavpen_{index}"))
                    continue
        en_avance = model.new_bool_var(f"tpav_{index}")
        model.add(session_starts[tp_id] < session_starts[td_id]).only_enforce_if(en_avance)
        model.add(session_starts[tp_id] > session_starts[td_id]).only_enforce_if(en_avance.Not())
        penalites.append(en_avance * weight)
    return penalites


def add_pedagogical_sequence_constraints(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    groups: list[Group] | None = None,
    *,
    edges_out: list[tuple[str, str]] | None = None,
) -> None:
    """
    Ordre pédagogique : séance ordre N avant séance ordre N+1 au sein d'un même
    `group_id` brut (TD/TP propres à un sous-groupe, ou séances "promo" entre
    elles) — cette partie reste per-groupe littéral, volontairement souple :
    forcer une synchronisation stricte de TOUS les sous-groupes à CHAQUE étape
    intermédiaire (ex. un CM en milieu de module) rend le problème combinatoire
    bien plus dur pour un gain pédagogique marginal (un léger différentiel de
    rythme entre 2 TP n'a rien de grave).

    Bug corrigé séparément (barrière ciblée, cf. `_eval_after_cohort_content_constraints`) :
    une évaluation partagée (tag "promo") n'était comparée qu'aux autres
    séances déjà taguées "promo", jamais au TD/TP d'un sous-groupe précis —
    elle pouvait donc être programmée AVANT que la plupart des groupes n'aient
    reçu le contenu qui la précède (ex. WR106 : éval en semaine 3 alors que le
    dernier TP la précédant n'a lieu qu'en semaine 18 pour 7 groupes sur 8).
    Contrairement au reste de la séquence, une évaluation est un vrai
    impératif académique (impossible d'évaluer un contenu non enseigné) : elle
    seule justifie une contrainte dure par cohorte.

    Tentative testée et abandonnée (05/08/2026, retour Kyllian Bresson :
    "les CM doivent être faits quand tous les groupes ont eu le même nombre
    de TD et TP") : étendre cette barrière à CHAQUE CM (pas seulement les
    évals), dans les deux sens (avant ET après). Implémenté et vérifié
    correct sur un cas synthétique, mais testé sur BUT1-S1 réel (1380
    séances) : `PARTIAL_WEEKS_FAILED` sur 5 semaines après ~50 min (contre
    un run fiable jusque-là) — dégradation de fiabilité confirmée, pas un bug.
    Décision utilisateur explicite : revenir à la version molle ci-dessus
    plutôt qu'investir sur la fiabilité ou passer en version pondérée — le
    différentiel de rythme reste jugé acceptable en pratique.
    """
    by_group_course: dict[tuple[str, str, str], list[SessionToPlace]] = defaultdict(list)
    for session in sessions:
        if session.sequence_order is None:
            continue
        for gid in session.group_ids:
            by_group_course[(session.course_code, session.semestre, gid)].append(session)

    for key, group_sessions in by_group_course.items():
        for prev, nxt in paires_d_ordre_d_une_vue(group_sessions):
            if edges_out is not None:
                edges_out.append((prev.id, nxt.id))
            else:
                model.add(session_starts[prev.id] < session_starts[nxt.id])

    if groups:
        _add_eval_after_cohort_content_constraints(
            model, sessions, session_starts, groups, edges_out=edges_out
        )


def cohort_sequence_pairs(
    sessions: list[SessionToPlace],
    groups: list[Group],
    *,
    cross_granularity_only: bool = True,
) -> list[tuple[str, str]]:
    """
    Paires `(id_avant, id_apres)` de l'ordre pédagogique **tel qu'un étudiant
    le vit**, tous types de séance confondus.

    `add_pedagogical_sequence_constraints` n'ordonne que les séances partageant
    le MÊME `group_id` brut. Or un CM porte le groupe `promo` et un TD/TP porte
    un sous-groupe : deux granularités différentes, donc **aucune relation
    d'ordre entre un CM et les TD/TP qui l'entourent dans `progression.json`**.
    Bug réel mesuré sur le run `odd26` (2389 placements) : 790 paires
    CM↔TD/TP hors ordre, dont `WR103` CM-1 (ordre 1) en semaine 3 alors que le
    TD-1 (ordre 2) était en semaine 1 — exactement le défaut remonté par
    l'utilisateur le 25/08/2026 (« des CM dans les séances qui n'étaient pas
    présents avant les premiers TD »).

    On raisonne ici par COHORTE réelle (`build_student_cohorts` : promo + TD
    parent + son TP), c'est-à-dire par ensemble de séances qu'un même étudiant
    suit effectivement. Deux sous-groupes TP peuvent donc toujours avancer à
    des rythmes légèrement différents — ce qui reste explicitement accepté
    (cf. `add_pedagogical_sequence_constraints`) — mais l'ordre vu par CHAQUE
    étudiant, lui, devient vérifiable.

    `cross_granularity_only=True` (défaut) ne rend que les paires dont les
    `group_ids` diffèrent : les autres sont déjà couvertes par la contrainte
    dure existante, les ré-imposer ne ferait que grossir le modèle.
    """
    from cal_iut.solver.resources import build_student_cohorts

    cohorts = build_student_cohorts(groups) if groups else {}
    if not cohorts:
        return []

    by_course: dict[tuple[str, str], list[SessionToPlace]] = defaultdict(list)
    for session in sessions:
        if session.sequence_order is not None:
            by_course[(session.course_code, session.semestre)].append(session)

    pairs: set[tuple[str, str]] = set()
    for course_sessions in by_course.values():
        for cohort_ids in cohorts.values():
            visible = [s for s in course_sessions if cohort_ids.intersection(s.group_ids)]
            if len(visible) < 2:
                continue
            for prev, nxt in paires_d_ordre_d_une_vue(visible):
                if cross_granularity_only and set(prev.group_ids) == set(nxt.group_ids):
                    continue
                pairs.add((prev.id, nxt.id))
    return sorted(pairs)


def add_cohort_sequence_constraints(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    groups: list[Group] | None,
    *,
    soft_weight: int = 0,
    penalties: list | None = None,
    edges_out: list[tuple[str, str]] | None = None,
    active_ids: set[str] | None = None,
) -> int:
    """
    Version DURE de `cohort_sequence_pairs`, applicable dès lors que les deux
    séances d'une paire sont dans le même modèle (étage 3 : une semaine à la
    fois, ou modèle joint). Les paires dont un seul membre est présent sont
    ignorées : c'est l'étage 2 (`assign_weeks`) qui porte la relation
    inter-semaines, en pénalité graduée.

    Dure par défaut parce que le sous-problème est petit : ordonner deux séances
    déjà en NoOverlap dans la même semaine ne coûte presque rien, alors que la
    tentative abandonnée le 05/08/2026 (cf.
    `add_pedagogical_sequence_constraints`) posait la contrainte à l'échelle du
    SEMESTRE, où elle rendait 5 semaines infaisables.

    `soft_weight > 0` bascule en pénalité (les violations sont alors comptées
    dans `penalties`, à fournir par l'appelant) : filet de sécurité si une
    semaine particulièrement chargée s'avère infaisable UNIQUEMENT à cause de
    cette règle. Une séance mal ordonnée reste très préférable à une semaine
    entière non placée.
    """
    if not groups:
        return 0
    valid_ids = active_ids if active_ids is not None else session_starts
    count = 0
    for index, (before, after) in enumerate(cohort_sequence_pairs(sessions, groups)):
        if before not in valid_ids or after not in valid_ids:
            continue
        count += 1
        if edges_out is not None and soft_weight <= 0:
            edges_out.append((before, after))
            continue
        if soft_weight <= 0:
            model.add(session_starts[before] < session_starts[after])
            continue
        ok = model.new_bool_var(f"cohordok_{index}")
        model.add(session_starts[before] < session_starts[after]).only_enforce_if(ok)
        model.add(session_starts[before] >= session_starts[after]).only_enforce_if(ok.Not())
        if penalties is not None:
            pen = model.new_int_var(0, soft_weight, f"cohordpen_{index}")
            model.add(pen == 0).only_enforce_if(ok)
            model.add(pen == soft_weight).only_enforce_if(ok.Not())
            penalties.append(pen)
    return count


def _add_eval_after_cohort_content_constraints(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    groups: list[Group],
    *,
    edges_out: list[tuple[str, str]] | None = None,
) -> None:
    """Une éval (is_eval) doit suivre le DERNIER contenu de CHAQUE cohorte réelle."""
    from cal_iut.solver.resources import build_student_cohorts

    cohorts = build_student_cohorts(groups)

    by_course: dict[tuple[str, str], list[SessionToPlace]] = defaultdict(list)
    for s in sessions:
        if s.sequence_order is not None:
            by_course[(s.course_code, s.semestre)].append(s)

    for course_sessions in by_course.values():
        evals = [s for s in course_sessions if s.is_eval]
        if not evals:
            continue
        non_evals = [s for s in course_sessions if not s.is_eval]
        if not non_evals:
            continue

        for cohort_ids in cohorts.values():
            cohort_non_evals = [s for s in non_evals if cohort_ids.intersection(s.group_ids)]
            if not cohort_non_evals:
                continue
            last = max(cohort_non_evals, key=lambda s: s.sequence_order or 0)
            for e in evals:
                if (last.sequence_order or 0) < (e.sequence_order or 0):
                    if edges_out is not None:
                        edges_out.append((last.id, e.id))
                    else:
                        model.add(session_starts[last.id] < session_starts[e.id])


def add_group_sync_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    weeks: int,
    weight: int = 50,
) -> list[cp_model.IntVar]:
    """
    Encourage la synchronisation des groupes (même semaine pour un même ordre).
    Soft : évite l'infaisabilité quand un prof a peu de créneaux libres.
    """
    if weight <= 0:
        return []

    buckets: dict[tuple[str, str, int, str], list[str]] = defaultdict(list)
    for session in sessions:
        if session.sequence_order is None:
            continue
        if session.session_type.value == "CM":
            continue
        key = (
            session.course_code,
            session.semestre,
            session.sequence_order,
            session.session_type.value,
        )
        buckets[key].append(session.id)

    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    max_week = max(0, weeks - 1)
    penalties: list[cp_model.IntVar] = []

    for bucket_idx, session_ids in enumerate(buckets.values()):
        if len(session_ids) < 2:
            continue
        week_vars: list[cp_model.IntVar] = []
        for sid in session_ids:
            week_var = model.new_int_var(0, max_week, f"sync_w_{bucket_idx}_{sid}")
            model.add_division_equality(week_var, session_starts[sid], slots_per_week)
            week_vars.append(week_var)

        min_w = model.new_int_var(0, max_week, f"sync_min_{bucket_idx}")
        max_w = model.new_int_var(0, max_week, f"sync_max_{bucket_idx}")
        model.add_min_equality(min_w, week_vars)
        model.add_max_equality(max_w, week_vars)
        span = model.new_int_var(0, max_week, f"sync_span_{bucket_idx}")
        model.add(span == max_w - min_w)
        weighted = model.new_int_var(0, max_week * weight, f"sync_pen_{bucket_idx}")
        model.add(weighted == span * weight)
        penalties.append(weighted)

    return penalties


def add_eval_clustering_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    weeks: int,
    weight: int = 30,
) -> list[cp_model.IntVar]:
    """
    Regroupe les évaluations (is_eval) d'un même parcours/semestre sur une même
    semaine ("semaine de partiels"), sans les pousser plus tôt : seul l'écart
    (span) entre la 1ère et la dernière éval est pénalisé, peu importe où il se
    situe dans le semestre. Si un module finit tard, son éval peut légitimement
    tomber tard — seul le fait d'être ISOLÉE des autres évals est pénalisé.
    """
    if weight <= 0:
        return []

    buckets: dict[tuple[str, str], list[str]] = defaultdict(list)
    for session in sessions:
        if not session.is_eval:
            continue
        buckets[(session.semestre, session.parcours)].append(session.id)

    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    max_week = max(0, weeks - 1)
    penalties: list[cp_model.IntVar] = []

    for bucket_idx, session_ids in enumerate(buckets.values()):
        if len(session_ids) < 2:
            continue
        week_vars: list[cp_model.IntVar] = []
        for sid in session_ids:
            week_var = model.new_int_var(0, max_week, f"eval_w_{bucket_idx}_{sid}")
            model.add_division_equality(week_var, session_starts[sid], slots_per_week)
            week_vars.append(week_var)

        min_w = model.new_int_var(0, max_week, f"eval_min_{bucket_idx}")
        max_w = model.new_int_var(0, max_week, f"eval_max_{bucket_idx}")
        model.add_min_equality(min_w, week_vars)
        model.add_max_equality(max_w, week_vars)
        span = model.new_int_var(0, max_week, f"eval_span_{bucket_idx}")
        model.add(span == max_w - min_w)
        weighted = model.new_int_var(0, max_week * weight, f"eval_pen_{bucket_idx}")
        model.add(weighted == span * weight)
        penalties.append(weighted)

    return penalties


def add_s1_integration_week_lock(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    premiere_semaine: int = 1,
) -> None:
    """
    Aucun cours des étudiants en formation initiale avant `premiere_semaine`
    (numéro du calcul, 0 = première semaine du semestre).

    En septembre, la semaine 0 est la semaine d'accueil (31 août-4 sept.
    2026) : uniquement de l'accueil administratif, les cours commencent le
    lundi suivant. Règle étendue le 11/08/2026 à TOUS les parcours en
    formation initiale, pas seulement au S1 (retour utilisateur : « les cours
    commencent à la Semaine 3 »).

    En février il n'y a pas d'accueil : la valeur vient de
    `solver/premiere_semaine.py`, par groupe de semestres, et vaut 0 pour le
    semestre pair sans réglage. Jusqu'au 01/12/2026 la semaine 0 était fermée
    pour les deux semestres, ce qui privait le pair de sa première semaine.

    Les alternants ne sont pas concernés : leurs rentrées sont trop étalées
    pour une règle uniforme (cf. `planning_event_blocked_slots_by_parcours`).
    """
    fermes = max(0, premiere_semaine) * DAYS_PER_WEEK * SLOTS_PER_DAY
    if not fermes:
        return
    for session in sessions:
        if "FC" in session.parcours:
            continue
        model.add(session_starts[session.id] >= fermes)


def add_course_min_week_constraints(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    rules: list[CourseMinWeekRule],
    weeks: int,
) -> None:
    """
    Interdit à un cours de démarrer avant `rule.min_week` (cf.
    `CourseMinWeekRule`) — ex. WR119/PPP S1 ne doit pas commencer dès la
    rentrée (retour utilisateur, cf. course_scheduling_rules.yaml).
    """
    if not rules:
        return
    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    by_key = {(r.course_code, r.semestre): r for r in rules}
    for session in sessions:
        rule = by_key.get((session.course_code, session.semestre))
        if rule is None or rule.min_week <= 0:
            continue
        min_week = min(rule.min_week, weeks)
        start = session_starts[session.id]
        model.add(start >= min_week * slots_per_week)


def _window_label(rule: SessionDateWindowRule) -> str:
    """Libellé lisible d'une fenêtre, pour les avertissements — une règle
    à `only_dates` n'a ni début ni fin et affichait sinon "None..None"."""
    if rule.only_dates:
        return "dates " + ", ".join(rule.only_dates)
    return f"{rule.start_date}..{rule.end_date}"


def add_session_date_window_constraints(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    rules: list[SessionDateWindowRule],
    calendar: AcademicCalendar,
    week_offset: int,
    weeks: int,
    *,
    domains: dict[str, set[int]] | None = None,
) -> None:
    """
    Borne certaines séances à une FENÊTRE DE DATES CIVILES, ciblées par leur
    numéro d'ordre pédagogique (cf. `SessionDateWindowRule`).

    Cas réel : WR100BU, dont le TD n°1 est une visite à la BU à faire entre le
    1er et le 15 septembre 2026, et les TD n°2/3 en salle informatique entre la
    3e semaine de septembre et le 15 octobre. Jusqu'ici aucun mécanisme ne
    permettait de borner une séance PRÉCISE dans le calendrier : seul
    `CourseMinWeekRule` existait, au grain du cours entier et sans borne haute.

    Posé en `add_allowed_assignments` sur les départs valides pour la durée de
    la séance — un bloc de 3h ne peut pas démarrer dans la fenêtre et en sortir.
    """
    if not rules:
        return

    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY

    def _matches(rule: SessionDateWindowRule, session: SessionToPlace) -> bool:
        if session.course_code != rule.course_code or session.semestre != rule.semestre:
            return False
        if rule.session_type is not None and session.session_type != rule.session_type:
            return False
        return not (rule.sequence_orders and session.sequence_order not in rule.sequence_orders)

    for rule in rules:
        start_date = date.fromisoformat(rule.start_date) if rule.start_date else None
        end_date = date.fromisoformat(rule.end_date) if rule.end_date else None
        only_dates = {date.fromisoformat(d) for d in rule.only_dates}
        allowed: set[int] = set()
        for rel in range(weeks):
            for day in range(DAYS_PER_WEEK):
                d = calendar.week_day_to_date(week_offset + rel, day)
                if d is None or d in calendar.blocked_dates or d in calendar.holidays:
                    continue
                if only_dates and d not in only_dates:
                    continue
                if start_date and d < start_date:
                    continue
                if end_date and d > end_date:
                    continue
                base = rel * slots_per_week + day * SLOTS_PER_DAY
                allowed.update(range(base, base + SLOTS_PER_DAY))

        targets = [s for s in sessions if _matches(rule, s)]
        if not targets:
            continue
        if not allowed:
            warnings.warn(
                f"{rule.course_code} : la fenêtre {_window_label(rule)} ne contient "
                "aucun jour enseignable de l'horizon — contrainte ignorée.",
                stacklevel=2,
            )
            continue

        for session in targets:
            duration = max(1, session.duration_slots)
            if domains is not None:
                valid_set = {
                    t for t in allowed
                    if all((t + k) in allowed for k in range(duration))
                }
                if not valid_set:
                    warnings.warn(
                        f"{rule.course_code} : aucune place de {duration} créneau(x) dans la "
                        f"fenêtre {_window_label(rule)} — contrainte ignorée "
                        f"pour la séance {session.id}.",
                        stacklevel=2,
                    )
                    continue
                domains[session.id] &= valid_set
                continue
            valid = [
                [t] for t in sorted(allowed)
                if all((t + k) in allowed for k in range(duration))
            ]
            if not valid:
                warnings.warn(
                    f"{rule.course_code} : aucune place de {duration} créneau(x) dans la "
                    f"fenêtre {_window_label(rule)} — contrainte ignorée "
                    f"pour la séance {session.id}.",
                    stacklevel=2,
                )
                continue
            model.add_allowed_assignments([session_starts[session.id]], valid)


def add_planning_event_block_constraints(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    blocked_by_parcours: dict[str, set[tuple[int, int, int]]],
    weeks: int,
    *,
    domains: dict[str, set[int]] | None = None,
) -> None:
    """
    Interdit tout cours classique sur un créneau précis occupé par un
    événement fixe du calendrier officiel (rentrées, "Echange IA",
    "Présentation des services…"), AU PARCOURS PRÈS.

    `blocked_by_parcours` = sortie de `planning_loader.py::
    planning_event_blocked_slots_by_parcours` : parcours -> {(semaine
    relative, jour, slot)}, la clé `ALL_PARCOURS` ("") s'appliquant à tout le
    monde. Le fichier officiel « Dates MMI » nomme le parcours concerné par
    chaque événement, ce que l'ancienne source ne permettait pas : la rentrée
    BUT1 du 2 septembre 9h-11h ne bloque donc plus BUT2/BUT3, qui ont leur
    propre rentrée le même jour à 14h et 15h30.

    Grain du créneau (pas du jour entier comme la sanctuarisation SAE ou les
    jours fériés) — `_forbid_slot_for_duration` empêche aussi une séance
    "double" de chevaucher le créneau.
    """
    if not blocked_by_parcours:
        return
    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    horizon = weeks * slots_per_week

    def _absolute(slots: set[tuple[int, int, int]]) -> set[int]:
        out: set[int] = set()
        for week, day, slot in slots:
            if not (0 <= week < weeks):
                continue
            t = week * slots_per_week + day * SLOTS_PER_DAY + slot
            if 0 <= t < horizon:
                out.add(t)
        return out

    absolute_by_parcours = {key: _absolute(slots) for key, slots in blocked_by_parcours.items()}
    global_blocked = absolute_by_parcours.get("", set())

    for session in sessions:
        blocked = global_blocked | absolute_by_parcours.get(session.parcours, set())
        if not blocked:
            continue
        duration = max(1, session.duration_slots)
        if domains is not None:
            dom = domains[session.id]
            for t in blocked:
                for k in range(duration):
                    dom.discard(t - k)
            continue
        start = session_starts[session.id]
        for t in blocked:
            _forbid_slot_for_duration(model, start, t, duration)


# Créneaux réellement collés dans le temps : matin (8h-12h30, slots 0-2) et
# après-midi (14h-18h30, slots 3-5) — SÉPARÉS par la pause méridienne
# (12h30-14h00, entre les slots 2 et 3). Une séance "double" ne doit jamais
# chevaucher cette pause : ce ne serait plus une séance collée mais deux
# séances distinctes avec une pause au milieu.
_CONTIGUOUS_SLOT_RUNS: tuple[tuple[int, ...], ...] = ((0, 1, 2), (3, 4, 5))


def _valid_duration_starts(duration: int) -> set[int]:
    """Slots de départ (0..SLOTS_PER_DAY-1) où un bloc de `duration` créneaux
    tient entièrement dans UN SEUL des runs collés (`_CONTIGUOUS_SLOT_RUNS`),
    sans déborder ni sur la pause méridienne ni sur le jour suivant."""
    return {s for run in _CONTIGUOUS_SLOT_RUNS for s in run if s + duration - 1 <= run[-1]}


def add_duration_domain_constraints(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    weeks: int,
    *,
    domains: dict[str, set[int]] | None = None,
) -> None:
    """
    Séance "double" (`duration_slots>1`, ex. TP collé en bloc de 3h = 2×1h30,
    cf. `data/config/double_sessions.yaml`) : interdit tout `start` qui la
    ferait déborder sur le jour suivant OU chevaucher la pause méridienne — un
    bloc de N créneaux ne peut démarrer que dans un run collé qui le contient
    entièrement (cf. `_valid_duration_starts`).

    Condition préalable à la correction de toutes les fonctions qui
    raisonnent "créneau bloqué en milieu de journée -> ce `start` précis est
    interdit" (jeudi PAC, dispos ponctuelles enseignant) : une fois qu'un bloc
    ne peut plus jamais chevaucher deux journées ni la pause méridienne, il
    suffit d'étendre ces fonctions à interdire aussi les `start` immédiatement
    AVANT le créneau bloqué (cf. `_forbid_slot_for_duration`) sans risquer de
    forbid un `start` en réalité situé dans un autre run.
    """
    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    horizon = weeks * slots_per_week
    starts_cache: dict[int, set[int]] = {}
    for session in sessions:
        duration = max(1, session.duration_slots)
        if duration <= 1:
            continue
        valid_starts = starts_cache.setdefault(duration, _valid_duration_starts(duration))
        if domains is not None:
            domains[session.id] = {t for t in domains[session.id] if t % SLOTS_PER_DAY in valid_starts}
            continue
        start = session_starts[session.id]
        for t in range(horizon):
            if t % SLOTS_PER_DAY not in valid_starts:
                model.add(start != t)


def _forbid_slot_for_duration(
    model: cp_model.CpModel,
    start: cp_model.IntVar,
    t: int,
    duration: int,
) -> None:
    """
    Interdit à une séance de durée `duration` d'occuper le créneau absolu
    `t` : interdit tout `start` dont l'occupation [start, start+duration)
    couvre `t`, càd `start` in [t-duration+1, t]. Ne franchit jamais une
    frontière de jour par construction : un `start` la veille de `t` violerait
    déjà `add_duration_domain_constraints` (donc `model.add(start != ...)`
    reste correct même sans filtrer explicitement le jour ici).
    """
    for k in range(duration):
        candidate = t - k
        if candidate >= 0:
            model.add(start != candidate)


def add_blocked_calendar_constraints(
    model: cp_model.CpModel,
    session_starts: dict[str, cp_model.IntVar],
    calendar: AcademicCalendar,
    weeks: int,
    *,
    domains: dict[str, set[int]] | None = None,
) -> None:
    """Interdit les créneaux sur jours fériés / pauses pédagogiques."""
    blocked = calendar.blocked_time_indices(weeks)
    if not blocked:
        return
    horizon = weeks * DAYS_PER_WEEK * SLOTS_PER_DAY
    if domains is not None:
        blocked_h = {t for t in blocked if 0 <= t < horizon}
        if blocked_h:
            for dom in domains.values():
                dom -= blocked_h
        return
    for start in session_starts.values():
        for t in blocked:
            if 0 <= t < horizon:
                model.add(start != t)


def add_sae_window_constraints(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    sae_days_by_course: dict[str, set[tuple[int, int]]],
    weeks: int,
) -> list[cp_model.IntVar]:
    """
    SAE = projets / évals multi-jours (planning officiel Excel).

    Soft : pousse les séances des cours WSAxxx / WSxxx vers leurs fenêtres SAE.
    """
    if not sae_days_by_course:
        return []

    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    penalties: list[cp_model.IntVar] = []

    for session in sessions:
        preferred = sae_days_by_course.get(session.course_code)
        if not preferred:
            continue

        preferred_times: list[int] = []
        for week, day in preferred:
            if 0 <= week < weeks:
                base = week * slots_per_week + day * SLOTS_PER_DAY
                preferred_times.extend(range(base, base + SLOTS_PER_DAY))

        if not preferred_times:
            continue

        start = session_starts[session.id]
        in_window = model.new_bool_var(f"sae_in_{session.id}")
        model.add_allowed_assignments([start], [[t] for t in preferred_times]).only_enforce_if(in_window)
        pen = model.new_int_var(0, 40, f"sae_pen_{session.id}")
        model.add(pen == 40).only_enforce_if(in_window.Not())
        model.add(pen == 0).only_enforce_if(in_window)
        penalties.append(pen)

    return penalties


def sae_blocked_days_by_parcours(
    sessions: list[SessionToPlace],
    sae_days_by_course: dict[str, set[tuple[int, int]]],
    group_labels_by_course: dict[str, list[str]] | None = None,
) -> dict[str, set[tuple[int, int]]]:
    """Union des jours SAE (week, day) par parcours, déduits des séances SAE réelles.

    `group_labels_by_course` (cf. `planning_loader.py::sae_group_labels_by_course`)
    liste les SAE dont le fichier officiel ne date qu'une PARTIE de la
    promotion : celles-là sont EXCLUES d'ici et traitées par
    `sae_blocked_days_by_group`, sinon on bloquerait tout le parcours pour une
    SAE qui ne concerne qu'un groupe TD.
    """
    partial = set(group_labels_by_course or {})
    blocked: dict[str, set[tuple[int, int]]] = defaultdict(set)
    for session in sessions:
        if session.course_code in partial:
            continue
        days = sae_days_by_course.get(session.course_code)
        if not days:
            continue
        blocked[session.parcours] |= days
    return dict(blocked)


def sae_blocked_days_by_group(
    sessions: list[SessionToPlace],
    sae_days_by_course: dict[str, set[tuple[int, int]]],
    group_labels_by_course: dict[str, list[str]],
    groups: list[Group],
) -> dict[str, set[tuple[int, int]]]:
    """
    Jours SAE (week, day) par `group_id` brut, pour les SAE que le fichier
    officiel ne date que pour certains groupes TD.

    Cas réel : WS502D « Jeu d'entreprise » (S5 BUT3-DEV-FI), daté « 12/1/2027
    (AB) » — seuls le TD AB et ses sous-groupes TP sont sanctuarisés, pas la
    promotion entière. Le groupe promo (CM) n'est inclus que si le TD visé est
    l'unique TD du parcours : dans ce cas la cohorte "promo" et la cohorte "TD
    AB" désignent les mêmes étudiants, un CM ce jour-là les concernerait donc
    tous.
    """
    if not group_labels_by_course:
        return {}

    td_by_parcours: dict[str, list[Group]] = defaultdict(list)
    for group in groups:
        if group.kind == "td":
            td_by_parcours[group.parcours].append(group)
    by_id = {g.id: g for g in groups}

    def _resolve(parcours: str, labels: list[str]) -> set[str]:
        wanted = {label.strip().upper() for label in labels}
        resolved: set[str] = set()
        td_groups = td_by_parcours.get(parcours, [])
        for td in td_groups:
            short = td.label.replace("TD", "").strip().upper()
            if short not in wanted:
                continue
            resolved.add(td.id)
            for letter in td.tp_groups:
                resolved.update(
                    g.id for g in groups
                    if g.kind == "tp" and g.parcours == parcours
                    and g.label.replace("TP", "").strip().upper() == letter.strip().upper()
                )
            if len(td_groups) == 1:
                resolved.update(g.id for g in groups if g.kind == "promo" and g.parcours == parcours)
        return resolved

    blocked: dict[str, set[tuple[int, int]]] = defaultdict(set)
    for session in sessions:
        labels = group_labels_by_course.get(session.course_code)
        if not labels:
            continue
        days = sae_days_by_course.get(session.course_code)
        if not days:
            continue
        for gid in _resolve(session.parcours, labels):
            if gid in by_id:
                blocked[gid] |= days
    return dict(blocked)


def add_sae_sanctuarization_constraints(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    blocked_by_parcours: dict[str, set[tuple[int, int]]],
    weeks: int,
    blocked_by_group: dict[str, set[tuple[int, int]]] | None = None,
) -> None:
    """
    Sanctuarisation SAE (cahier des charges §8, contrainte dure) : si un jour est
    alloué à une SAE pour un parcours, aucune ressource classique (WR/WRA) ne peut
    être placée ce jour-là pour ce même parcours -> la journée est 100% dédiée au
    projet. Les séances SAE elles-mêmes (codes WS/WSA) ne sont pas concernées —
    et ne sont d'ailleurs plus planifiées du tout par l'algorithme (retour
    utilisateur : une SAE est définie par les enseignants eux-mêmes, seules ses
    dates calendaires réelles servent ici à bloquer les cours classiques).

    `blocked_by_parcours` / `blocked_by_group` : précalculés par l'appelant via
    `sae_blocked_days_by_parcours` / `sae_blocked_days_by_group` sur la liste
    COMPLÈTE des séances (WSxxx incluses, avant qu'elles ne soient retirées de
    la planification) — cette fonction ne dérive plus rien elle-même à partir
    de `sessions`, pour ne pas dépendre de la présence d'une séance SAE dans le
    lot passé ici.

    `blocked_by_group` couvre les SAE que le fichier officiel ne date que pour
    une partie de la promotion (ex. WS502D, groupe TD AB) : la journée n'est
    alors sanctuarisée que pour les séances de ces groupes-là.
    """
    if not blocked_by_parcours and not blocked_by_group:
        return

    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    horizon = weeks * slots_per_week
    blocked_by_group = blocked_by_group or {}

    for session in sessions:
        if session.is_unplaced_sae:
            continue
        blocked_days = set(blocked_by_parcours.get(session.parcours) or ())
        for gid in session.group_ids:
            blocked_days |= blocked_by_group.get(gid) or set()
        if not blocked_days:
            continue

        start = session_starts[session.id]
        for week, day in blocked_days:
            if not (0 <= week < weeks):
                continue
            base = week * slots_per_week + day * SLOTS_PER_DAY
            for slot in range(SLOTS_PER_DAY):
                t = base + slot
                if 0 <= t < horizon:
                    model.add(start != t)


def add_student_presence_constraints(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    presences: list[StudentPresence],
    calendar: AcademicCalendar,
    week_offset: int,
    weeks: int,
    *,
    domains: dict[str, set[int]] | None = None,
) -> None:
    """Pour les parcours FC : n'autoriser que les jours de présence alternance."""
    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    presence_by_parcours: dict[str, StudentPresence] = {}
    for presence in presences:
        for key in presence.parcours_keys:
            presence_by_parcours[key] = presence

    allowed_times_cache: dict[str, list[int]] = {}
    for session in sessions:
        presence = presence_by_parcours.get(session.parcours)
        if not presence or not presence.presence_dates:
            continue
        # Ne s'applique qu'aux parcours FC
        if "FC" not in session.parcours:
            continue

        allowed_times = allowed_times_cache.get(session.parcours)
        if allowed_times is None:
            allowed = allowed_week_days_for_parcours(presence, calendar, week_offset, weeks)
            allowed_times = []
            for week, day in allowed:
                base = week * slots_per_week + day * SLOTS_PER_DAY
                allowed_times.extend(range(base, base + SLOTS_PER_DAY))
            allowed_times_cache[session.parcours] = allowed_times

        if not allowed_times:
            continue

        if domains is not None:
            domains[session.id] &= set(allowed_times)
        else:
            model.add_allowed_assignments([session_starts[session.id]], [[t] for t in allowed_times])


def _week_parity(
    calendar: AcademicCalendar | None,
    week_offset: int,
    rel_week: int,
    reference: str,
) -> str | None:
    """"paire" / "impaire" pour la semaine-solveur `rel_week`.

    `reference="departement"` (défaut, choix utilisateur du 10/08/2026) compte
    sur la numérotation MMI (semaine 1 = ISO 35 2026) ; `"iso"` bascule sur le
    numéro de semaine ISO civil. Aucun des deux n'est devinable depuis l'index
    solveur seul, d'où le passage du calendrier.
    """
    if calendar is None:
        return None
    absolute = week_offset + rel_week
    if not (0 <= absolute < len(calendar.teaching_mondays)):
        return None
    monday = calendar.teaching_mondays[absolute]
    number = monday.isocalendar().week if reference == "iso" else department_week_number(monday)
    return "paire" if number % 2 == 0 else "impaire"


def add_teacher_availability_constraints(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    availability: list[TeacherAvailability],
    weeks: int,
    calendar: AcademicCalendar | None = None,
    week_offset: int = 0,
    *,
    domains: dict[str, set[int]] | None = None,
) -> None:
    """
    Contraintes dures de disponibilité enseignant, quatre mécanismes :

    1. `forbidden_slots` — créneaux hebdomadaires interdits ;
    2. `metadata["forbidden_dates"]` — dates absolues d'absence ;
    3. `allowed_slots` / `allowed_dates` — LISTE BLANCHE : hors de ces
       créneaux/dates, l'enseignant n'est pas plaçable du tout (arbitrage
       utilisateur du 10/08/2026 sur les colonnes DISPONIBILITÉS ; sans elle,
       un enseignant comme VBU, qui ne déclare aucune indisponibilité mais
       n'est là que lundi/mardi/mercredi, restait plaçable les 5 jours) ;
    4. `week_parity_rules` — indisponibilité une semaine sur deux (TCA).

    La liste blanche est posée en `add_allowed_assignments` sur les départs
    VALIDES pour la durée de la séance (un bloc de 3h ne peut pas commencer sur
    un créneau autorisé et déborder sur un créneau qui ne l'est pas) : une
    seule contrainte par séance au lieu d'énumérer des centaines de créneaux
    interdits. Deux enseignants sur la même séance -> deux appels, dont
    l'intersection s'applique, ce qui est bien la sémantique voulue.
    """
    avail_by_code = {a.teacher_code: a for a in availability}
    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    horizon = weeks * slots_per_week

    def _allowed_times(teacher_avail: TeacherAvailability) -> set[int] | None:
        if not teacher_avail.allowed_slots and not teacher_avail.allowed_dates:
            return None
        slot_whitelist = {tuple(pair) for pair in teacher_avail.allowed_slots}
        date_whitelist = {date.fromisoformat(d) for d in teacher_avail.allowed_dates}
        times: set[int] = set()
        for rel in range(weeks):
            for day in range(DAYS_PER_WEEK):
                if date_whitelist:
                    if calendar is None:
                        continue
                    d = calendar.week_day_to_date(week_offset + rel, day)
                    if d is None or d not in date_whitelist:
                        continue
                for slot in range(SLOTS_PER_DAY):
                    if slot_whitelist and (day, slot) not in slot_whitelist:
                        continue
                    times.add(rel * slots_per_week + day * SLOTS_PER_DAY + slot)
        return times

    allowed_cache: dict[str, set[int] | None] = {}
    parity_cache: dict[tuple[str, int], str | None] = {}

    for session in sessions:
        duration = max(1, session.duration_slots)
        dom = domains[session.id] if domains is not None else None
        for teacher_code in session.teacher_codes:
            teacher_avail = avail_by_code.get(teacher_code)
            if not teacher_avail:
                continue

            for week in range(weeks):
                for day, slot in teacher_avail.forbidden_slots:
                    forbidden_time = week * slots_per_week + day * SLOTS_PER_DAY + slot
                    if 0 <= forbidden_time < horizon:
                        if dom is not None:
                            for k in range(duration):
                                dom.discard(forbidden_time - k)
                        else:
                            _forbid_slot_for_duration(model, session_starts[session.id], forbidden_time, duration)

            # Dates absolues (JSON contraintes enseignants)
            forbidden_dates_raw = teacher_avail.metadata.get("forbidden_dates") or []
            if calendar and forbidden_dates_raw:
                for raw in forbidden_dates_raw:
                    d = date.fromisoformat(str(raw))
                    mapped = calendar.date_to_week_day(d)
                    if mapped is None:
                        continue
                    abs_week, day = mapped
                    rel = abs_week - week_offset
                    if 0 <= rel < weeks:
                        base = rel * slots_per_week + day * SLOTS_PER_DAY
                        if dom is not None:
                            for slot in range(SLOTS_PER_DAY):
                                dom.discard(base + slot)
                        else:
                            for slot in range(SLOTS_PER_DAY):
                                model.add(session_starts[session.id] != base + slot)

            # Indisponibilités à une DATE et un HORAIRE précis
            for regle in teacher_avail.forbidden_date_slots:
                if not calendar:
                    break
                mapped = calendar.date_to_week_day(date.fromisoformat(regle.date))
                if mapped is None:
                    continue
                abs_week, day = mapped
                rel = abs_week - week_offset
                if not (0 <= rel < weeks):
                    continue
                base = rel * slots_per_week + day * SLOTS_PER_DAY
                for slot in regle.slots:
                    if 0 <= slot < SLOTS_PER_DAY:
                        if dom is not None:
                            for k in range(duration):
                                dom.discard(base + slot - k)
                        else:
                            _forbid_slot_for_duration(
                                model, session_starts[session.id], base + slot, duration
                            )

            # Indisponibilités à parité de semaine (ex. TCA)
            if teacher_avail.week_parity_rules:
                for rel in range(weeks):
                    cache_key = (teacher_avail.parity_reference, rel)
                    if cache_key not in parity_cache:
                        parity_cache[cache_key] = _week_parity(
                            calendar, week_offset, rel, teacher_avail.parity_reference
                        )
                    parity = parity_cache[cache_key]
                    if parity is None:
                        continue
                    for rule in teacher_avail.week_parity_rules:
                        if rule.parity != parity:
                            continue
                        base = rel * slots_per_week + rule.day * SLOTS_PER_DAY
                        for slot in rule.slots:
                            if dom is not None:
                                for k in range(duration):
                                    dom.discard(base + slot - k)
                            else:
                                _forbid_slot_for_duration(
                                    model, session_starts[session.id], base + slot, duration
                                )

            # Liste blanche (créneaux et/ou dates)
            if teacher_code not in allowed_cache:
                allowed_cache[teacher_code] = _allowed_times(teacher_avail)
            allowed = allowed_cache[teacher_code]
            if allowed is None:
                continue
            if dom is not None:
                valid_set = {
                    t for t in allowed
                    if all((t + k) in allowed for k in range(duration))
                }
                if not valid_set:
                    warnings.warn(
                        f"{teacher_code} : aucun créneau de sa liste blanche ne peut "
                        f"accueillir une séance de {duration} créneau(x) "
                        f"({session.course_code}) — liste blanche ignorée pour cette séance.",
                        stacklevel=2,
                    )
                    continue
                dom &= valid_set
                continue
            valid_starts = [
                [t] for t in sorted(allowed)
                if all((t + k) in allowed for k in range(duration))
            ]
            if not valid_starts:
                warnings.warn(
                    f"{teacher_code} : aucun créneau de sa liste blanche ne peut "
                    f"accueillir une séance de {duration} créneau(x) "
                    f"({session.course_code}) — liste blanche ignorée pour cette séance.",
                    stacklevel=2,
                )
                continue
            model.add_allowed_assignments([session_starts[session.id]], valid_starts)


def _is_fc_parcours(parcours: str) -> bool:
    return "FC" in parcours


def add_thursday_afternoon_pac_lock(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    weeks: int,
    *,
    domains: dict[str, set[int]] | None = None,
) -> None:
    """
    Jeudi après-midi (14h00-18h30) verrouillé pour la Formation Initiale (S1/S2 et
    parcours *-FI de S3 à S6) : réservé aux PAC (Pratique Artistique et Culturelle),
    placées manuellement, jamais par le solveur.

    Les parcours FC (alternance) ne sont pas concernés : ce créneau reste
    disponible pour eux (stratégique car salles/équipements moins sollicités).
    """
    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    afternoon_slots = (
        TimeSlot.SLOT_14_1530.value,
        TimeSlot.SLOT_1530_17.value,
        TimeSlot.SLOT_17_1830.value,
    )
    forbidden: set[int] = set()
    for week in range(weeks):
        base = week * slots_per_week + WeekDay.THURSDAY.value * SLOTS_PER_DAY
        forbidden.update(base + slot for slot in afternoon_slots)

    for session in sessions:
        if _is_fc_parcours(session.parcours):
            continue
        duration = max(1, session.duration_slots)
        if domains is not None:
            dom = domains[session.id]
            for t in forbidden:
                for k in range(duration):
                    dom.discard(t - k)
            continue
        start = session_starts[session.id]
        for t in forbidden:
            _forbid_slot_for_duration(model, start, t, duration)


def add_weekly_hour_cap_constraints(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    groups: list[Group],
    weeks: int,
    *,
    # Revenu à 22 le 14/08/2026 après un aller-retour à 23 (relevé global
    # infirmé par les faits, cf. `SolverConfig.fi_weekly_cap_slots`,
    # docs/DATA.md §62) — la dérogation ciblée (WR106) vit désormais dans
    # `weekly_cap_exceptions`, pas dans cette valeur par défaut.
    fi_cap_slots: int = 22,
    fc_cap_slots: int = 23,
) -> None:
    """
    Contrainte dure de volume horaire hebdomadaire par étudiant (cahier des charges §3).

    - FI (formation initiale) : max 33h/semaine = 22 créneaux de 1h30 (strict).
    - FC (alternants)         : objectif ~35h/semaine = 23 créneaux de 1h30 max
      (les séances PTUT servent de variable d'ajustement en amont, côté ingestion).

    S'applique par cohorte étudiante réelle (CM promo + TD + TP), pas par group_id
    brut, pour ne pas sous-compter la charge d'un étudiant qui suit les trois.
    """
    if not groups:
        return

    from cal_iut.solver.resources import build_student_cohorts

    cohorts = build_student_cohorts(groups)
    if not cohorts:
        return

    group_by_id = {g.id: g for g in groups}
    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    max_week = max(0, weeks - 1)

    session_week_var: dict[str, cp_model.IntVar] = {}
    week_indicator_cache: dict[tuple[str, int], cp_model.IntVar] = {}

    def week_indicator(session_id: str, week: int) -> cp_model.IntVar:
        cache_key = (session_id, week)
        cached = week_indicator_cache.get(cache_key)
        if cached is not None:
            return cached

        week_var = session_week_var.get(session_id)
        if week_var is None:
            week_var = model.new_int_var(0, max_week, f"capwk_{session_id}")
            model.add_division_equality(week_var, session_starts[session_id], slots_per_week)
            session_week_var[session_id] = week_var

        indicator = model.new_bool_var(f"capin_{session_id}_w{week}")
        model.add(week_var == week).only_enforce_if(indicator)
        model.add(week_var != week).only_enforce_if(indicator.Not())
        week_indicator_cache[cache_key] = indicator
        return indicator

    for resource_key, cohort_ids in cohorts.items():
        cohort_sessions = [s for s in sessions if cohort_ids.intersection(s.group_ids)]
        if not cohort_sessions:
            continue

        parcours_sample = next(
            (group_by_id[gid].parcours for gid in cohort_ids if gid in group_by_id),
            "",
        )
        cap = fc_cap_slots if _is_fc_parcours(parcours_sample) else fi_cap_slots

        for week in range(weeks):
            terms = []
            for session in cohort_sessions:
                indicator = week_indicator(session.id, week)
                duration = max(1, session.duration_slots)
                terms.append(indicator * duration if duration != 1 else indicator)
            if terms:
                safe_key = resource_key.replace(":", "_")
                model.add(sum(terms) <= cap).with_name(f"weekcap_{safe_key}_w{week}")


def add_teacher_weekly_hour_cap_constraints(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    weeks: int,
    *,
    cap_slots: int = 20,
) -> None:
    """
    Plafond hebdomadaire ENSEIGNANT, jumeau de `add_weekly_hour_cap_constraints`
    (qui plafonne par cohorte étudiante) mais indexé par `teacher_code`.

    Nécessaire uniquement pour une régénération jointe sur plusieurs semaines
    (`solve_week_detail(num_weeks>1)`, cf. plan "gestion manuelle du
    planning") : une fois qu'une séance peut changer de semaine, le plafond
    hebdo enseignant garanti par l'étage 2 (`assign_weeks`, cap 20 par
    défaut, decomposed.py) n'est plus automatiquement respecté — cette
    fonction le fait respecter localement, sur la portée régénérée.
    """
    teacher_codes = sorted({tc for s in sessions for tc in s.teacher_codes})
    if not teacher_codes:
        return

    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    max_week = max(0, weeks - 1)

    session_week_var: dict[str, cp_model.IntVar] = {}
    week_indicator_cache: dict[tuple[str, int], cp_model.IntVar] = {}

    def week_indicator(session_id: str, week: int) -> cp_model.IntVar:
        cache_key = (session_id, week)
        cached = week_indicator_cache.get(cache_key)
        if cached is not None:
            return cached
        week_var = session_week_var.get(session_id)
        if week_var is None:
            week_var = model.new_int_var(0, max_week, f"tcapwk_{session_id}")
            model.add_division_equality(week_var, session_starts[session_id], slots_per_week)
            session_week_var[session_id] = week_var
        indicator = model.new_bool_var(f"tcapin_{session_id}_w{week}")
        model.add(week_var == week).only_enforce_if(indicator)
        model.add(week_var != week).only_enforce_if(indicator.Not())
        week_indicator_cache[cache_key] = indicator
        return indicator

    for teacher_code in teacher_codes:
        teacher_sessions = [s for s in sessions if teacher_code in s.teacher_codes]
        for week in range(weeks):
            terms = []
            for session in teacher_sessions:
                indicator = week_indicator(session.id, week)
                duration = max(1, session.duration_slots)
                terms.append(indicator * duration if duration != 1 else indicator)
            if terms:
                safe_key = teacher_code.replace(":", "_")
                model.add(sum(terms) <= cap_slots).with_name(f"teachercap_{safe_key}_w{week}")


def duo_episode_pairs(
    sessions: list[SessionToPlace],
    duos: list[TeacherDuo],
) -> list[tuple[str, str]]:
    """
    Paires de séances synchronisées (une par épisode de co-animation), pour
    un duo d'enseignants sur une salle rare dédoublée : pour un même cours et
    un même `sequence_order`, chaque séance d'un enseignant du duo est
    appariée par POSITION avec une séance de l'autre (1er groupe de l'un avec
    le 1er groupe de l'autre, etc.) — jamais toutes fusionnées en un seul
    instant, un même enseignant pouvant avoir plusieurs groupes au même
    `sequence_order` (ex. `nbGpTp=2`), qui doivent rester à des instants
    différents (déjà garanti par le NoOverlap enseignant — les y forcer égaux
    serait contradictoire).

    Factorisé car utilisé à la fois par la contrainte dure temps-plein
    (`add_duo_synchronized_rare_room_constraints`) et par l'étage 2 du
    solveur décomposé (`solver/decomposed.py`, appariement au niveau semaine).
    """
    pairs: list[tuple[str, str]] = []
    for duo in duos:
        t1, t2 = duo.teacher_codes
        for course_code in duo.course_codes:
            by_order_t1: dict[int, list[str]] = defaultdict(list)
            by_order_t2: dict[int, list[str]] = defaultdict(list)
            for s in sessions:
                if s.course_code != course_code or s.sequence_order is None:
                    continue
                if s.session_type.value not in duo.session_types:
                    continue
                rang = (s.metadata or {}).get("rang_seance")
                if rang is not None and (
                    (duo.rang_de is not None and rang < duo.rang_de)
                    or (duo.rang_a is not None and rang > duo.rang_a)
                ):
                    continue
                if t1 in s.teacher_codes:
                    by_order_t1[s.sequence_order].append(s.id)
                if t2 in s.teacher_codes:
                    by_order_t2[s.sequence_order].append(s.id)

            for order in sorted(set(by_order_t1) & set(by_order_t2)):
                # Tri par id (déterministe) : apparie le 1er groupe de t1 au
                # 1er groupe de t2, etc.
                ids1 = sorted(by_order_t1[order])
                ids2 = sorted(by_order_t2[order])
                pairs.extend(zip(ids1, ids2))
    return pairs


def duo_episode_pairs_by_room(
    sessions: list[SessionToPlace],
    duos: list[TeacherDuo],
) -> dict[tuple[str, str], list[tuple[str, str]]]:
    """
    Comme `duo_episode_pairs`, mais groupé par PAIRE DE SALLES physique
    (`duo.rare_rooms`) plutôt qu'aplati — un duo à la fois par appel de
    `duo_episode_pairs`, pour ne jamais mélanger dans un même groupe deux
    duos qui ne partagent pas la même ressource rare (cf.
    `add_duo_synchronized_rare_room_constraints`, seule consommatrice : la
    synchronisation "même instant" et le "même semaine", eux, ne dépendent
    pas de la salle et continuent d'utiliser `duo_episode_pairs` telle quelle).
    """
    grouped: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    for duo in duos:
        grouped[duo.rare_rooms] += duo_episode_pairs(sessions, [duo])
    return dict(grouped)


def add_duo_synchronized_rare_room_constraints(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    duos: list[TeacherDuo],
    *,
    pairs_by_room_out: dict[tuple[str, str], list[tuple[str, str]]] | None = None,
) -> None:
    """
    Duo d'enseignants co-animant en simultané sur une salle rare dédoublée
    (Studio H.017+H.022, mais aussi H.201+H.203 et H.007+H.008 — trois paires
    "hack Celcat" distinctes, cf. `01_regles_generales.json ›
    rooms_hack_celcat_general` / `data/config/teacher_duos.yaml`) :

    (a) chaque paire de `duo_episode_pairs` démarre au MÊME instant
        (co-animation réelle) ;
    (b) deux épisodes synchronisés qui partagent la MÊME paire de salles ne
        se chevauchent jamais.

    Le NoOverlap est posé SÉPARÉMENT par paire de salles (`rare_rooms`), pas
    globalement sur tous les duos confondus — bug réel corrigé le 11/08/2026
    (retour utilisateur : « WR112 et WR113 fonctionnent avec des duos mais ne
    sont pas à placer en priorité dans le studio, il y a d'autres salles [...]
    le studio est prioritaire pour les cours audiovisuels »). Avant ce
    correctif, les 96 épisodes de WR110 (Studio) + WR112 + WR113 (dev, censés
    utiliser H.201+H.203 et H.007+H.008) étaient TOUS sérialisés dans un seul
    groupe NoOverlap nommé "duo_rare_room" comme s'ils se disputaient une seule
    ressource physique — alors que `rare_rooms` était déjà correctement
    déclaré par duo, mais seulement CONSOMMÉ après coup par
    `solver/rooms.py::_duo_room_overrides` pour l'étiquette de salle, jamais
    par cette contrainte de planification elle-même. Confirmé sur un run réel
    (BUT1+BUT2-DEV-FI, S1+S3+S5, `--weeks 24 --fi-max-week 18`) :
    `PARTIAL_WEEKS_FAILED` récurrent sur 2 semaines, 76 séances non placées,
    dont 22 directement sur WR110/112/113 — cf. docs/DATA.md §48.

    L'affectation salle proprement dite (qui va dans laquelle des deux salles
    de la paire) est faite par `solver/rooms.py::assign_rooms` (couche
    gloutonne post-placement) une fois cette synchronisation temporelle
    garantie ici.
    """
    if not duos:
        return

    from cal_iut.solver.resources import add_aliased_no_overlap

    by_room = duo_episode_pairs_by_room(sessions, duos)
    if pairs_by_room_out is not None:
        pairs_by_room_out.update(by_room)
        return

    durations = {s.id: max(1, s.duration_slots) for s in sessions}
    for room_pair, pairs in by_room.items():
        representative_ids: list[str] = []
        for sid1, sid2 in pairs:
            model.add(session_starts[sid1] == session_starts[sid2])
            representative_ids.append(sid1)

        # Sans salles dédiées (duo de TD en salles ordinaires), le même instant
        # suffit : les deux enseignants ont chacun leur salle habituelle.
        if len(representative_ids) >= 2 and len(room_pair) == 2:
            resource_key = f"duo_rare_room_{'_'.join(room_pair)}"
            add_aliased_no_overlap(model, session_starts, representative_ids, resource_key, durations)
