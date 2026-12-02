"""Affectation des salles post-placement temporel."""

import fnmatch
from collections import defaultdict
from dataclasses import dataclass, field

from cal_iut.models.entities import Group, Room, RoomType, TeacherDuo
from cal_iut.solver.cpsat import PlacedSession


@dataclass
class RoomAssignmentRule:
    session_types: list[str]
    course_code_patterns: list[str]
    preferred_room_types: list[RoomType]
    fallback_room_types: list[RoomType]
    same_room_for_course: bool = False
    is_eval: bool | None = None  # None = indifférent ; True/False = filtre strict
    # Salles NOMMÉES explicitement par cette règle (par `id`, pas par type) —
    # retour utilisateur 22/09/2026 : une règle qui cite une salle exclue du
    # placement automatique (`Room.placement_auto=False`, ex. BU) doit quand
    # même pouvoir la lui affecter pour SON module (« explicite bat le
    # drapeau »). Vide = aucune exception, comportement inchangé. Cf.
    # `_auto_eligible`.
    #
    # Depuis le 02/12/2026 ce sont aussi les salles VOULUES par la règle, dans
    # l'ordre : elles passent avant `preferred_room_types` à l'attribution
    # (`_room_priority`), et ce sont elles que le calcul des horaires compte
    # comme salles de la séance (`solver/salles_rares.py`). Une règle peut
    # ainsi dire « H.103, sinon H.005 » sans ouvrir toutes les salles du type
    # de H.005 (TP de WR207 : 24 TP des BUT1 dans la seule H.103 la même
    # semaine laissaient des trous aux étudiants).
    preferred_room_ids: list[str] = field(default_factory=list)


@dataclass
class PlacedSessionWithRoom(PlacedSession):
    room_id: str | None = None
    room_label: str | None = None


def parse_room_rules(raw_rules: list[dict[str, object]]) -> list[RoomAssignmentRule]:
    rules: list[RoomAssignmentRule] = []
    for raw in raw_rules:
        raw_is_eval = raw.get("is_eval")
        rules.append(
            RoomAssignmentRule(
                session_types=[str(t) for t in raw.get("session_types", [])],
                course_code_patterns=[str(p) for p in raw.get("course_code_patterns", [])],
                preferred_room_types=[RoomType(t) for t in raw.get("preferred_room_types", [])],
                fallback_room_types=[RoomType(t) for t in raw.get("fallback_room_types", [])],
                same_room_for_course=bool(raw.get("same_room_for_course", False)),
                is_eval=None if raw_is_eval is None else bool(raw_is_eval),
                preferred_room_ids=[str(r) for r in raw.get("preferred_room_ids", [])],
            )
        )
    return rules


def _auto_eligible(rooms: list[Room], rule: RoomAssignmentRule | None) -> list[Room]:
    """Salles retenues pour un choix AUTOMATIQUE de salle : exclut celles
    dont `placement_auto` est `False`, SAUF si la règle qui matche cette
    séance la NOMME explicitement par `id` (`preferred_room_ids`) — retour
    utilisateur 22/09/2026 : « supprimer la BU du placement automatique des
    salles car elle est utilisée pour un seul module » tout en gardant la
    règle propre à ce module capable de continuer à la choisir.

    Un choix MANUEL (`changer_salle`, `room_id` explicite dans la requête)
    ne passe jamais par ici — cf. `api/main.py::changer_salle`, qui résout la
    salle directement depuis `state.rooms` sans repasser par l'affectation
    automatique.
    """
    explicites = set(rule.preferred_room_ids) if rule and rule.preferred_room_ids else set()
    return [r for r in rooms if r.placement_auto or r.id in explicites]


def salles_voulues(rooms: list[Room], rule: RoomAssignmentRule | None) -> list[str]:
    """Les salles que la règle veut pour sa séance, avant tout repli : celles
    qu'elle nomme (`preferred_room_ids`, dans l'ordre), sinon toutes celles de
    ses types préférés. SOURCE UNIQUE pour l'attribution et pour le calcul des
    horaires (`solver/salles_rares.py`) : ce que l'un compte comme « sa
    salle », l'autre la lui donne."""
    if rule is None:
        return []
    if rule.preferred_room_ids:
        connues = {r.id for r in rooms}
        return [i for i in rule.preferred_room_ids if i in connues]
    return sorted(
        r.id for r in _auto_eligible(rooms, rule) if r.room_type in rule.preferred_room_types
    )


def _time_index(placement: PlacedSession) -> int:
    from cal_iut.models.timetable import DAYS_PER_WEEK, SLOTS_PER_DAY

    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    return placement.week * slots_per_week + placement.day * SLOTS_PER_DAY + placement.slot


def _occupied_indices(placement: PlacedSession, duration: int) -> list[int]:
    """
    Créneaux temporels occupés par un placement — plusieurs pour une séance
    "double" (`duration_slots>1`, ex. TP collé en bloc de 3h) : le solveur
    garantit déjà (`add_duration_domain_constraints`) que ce bloc tient sur
    UNE seule journée, donc ce range consécutif ne déborde jamais dessus.
    """
    base = _time_index(placement)
    return list(range(base, base + max(1, duration)))


def _sort_key(placement: PlacedSession) -> tuple[int, str]:
    # `session_id` en clé secondaire : sans ça, deux séances au même horaire
    # sont ordonnées arbitrairement par le solveur CP-SAT (ordre non garanti
    # d'un run à l'autre), ce qui peut faire varier l'affectation de salle à
    # qualité de solution identique — nuit à la prévisibilité recherchée.
    return (_time_index(placement), placement.session_id)


def _match_rule(
    rule: RoomAssignmentRule,
    course_code: str,
    session_type: str,
    is_eval: bool,
) -> bool:
    type_ok = not rule.session_types or session_type in rule.session_types
    pattern_ok = not rule.course_code_patterns or any(
        fnmatch.fnmatch(course_code, pattern) for pattern in rule.course_code_patterns
    )
    eval_ok = rule.is_eval is None or rule.is_eval == is_eval
    return type_ok and pattern_ok and eval_ok


def _find_matching_rule(
    rules: list[RoomAssignmentRule],
    course_code: str,
    session_type: str,
    is_eval: bool = False,
) -> RoomAssignmentRule | None:
    matched = [r for r in rules if _match_rule(r, course_code, session_type, is_eval)]
    if not matched:
        return None
    return matched[-1]


def _room_priority(
    room: Room,
    preferred: list[RoomType],
    fallback: list[RoomType],
    nommees: list[str] | None = None,
) -> int:
    # Les salles nommées par la règle d'abord, dans l'ordre où elle les cite.
    if nommees and room.id in nommees:
        return nommees.index(room.id) - len(nommees)
    if room.room_type in preferred:
        return preferred.index(room.room_type)
    if room.room_type in fallback:
        return len(preferred) + fallback.index(room.room_type)
    return 100


def _consecutive_runs(
    sorted_placements: list[PlacedSession],
    sessions_by_id: dict[str, object],
) -> list[list[PlacedSession]]:
    """
    Regroupe les séances qui s'ENCHAÎNENT sans interruption le même jour pour
    un même (cours, type, groupe, enseignant) — cf. `assign_rooms`, qui leur
    réserve une salle unique. Une éval n'est jamais regroupée (salle dédiée
    A.018 via sa propre règle).
    """
    def key(p: PlacedSession) -> tuple:
        session = sessions_by_id.get(p.session_id)
        st = getattr(session, "session_type", None)
        return (
            p.course_code,
            st.value if st else "",
            tuple(sorted(p.group_ids)),
            tuple(sorted(p.teacher_codes)),
            p.week,
            p.day,
        )

    by_key: dict[tuple, list[PlacedSession]] = defaultdict(list)
    for p in sorted_placements:
        if bool(getattr(sessions_by_id.get(p.session_id), "is_eval", False)):
            by_key[("__eval__", p.session_id)].append(p)
        else:
            by_key[key(p)].append(p)

    runs: list[list[PlacedSession]] = []
    for group in by_key.values():
        group.sort(key=lambda p: p.slot)
        current = [group[0]]
        for prev, nxt in zip(group, group[1:]):
            duration = max(1, getattr(sessions_by_id.get(prev.session_id), "duration_slots", 1))
            if nxt.slot == prev.slot + duration:
                current.append(nxt)
            else:
                runs.append(current)
                current = [nxt]
        runs.append(current)

    runs.sort(key=lambda g: _sort_key(g[0]))
    return runs


def _headcount_for_groups(group_ids: list[str], groups: list[Group]) -> int:
    """
    30 = repli neutre historique (aucun `group_id` fourni). Étendu le
    11/08/2026 : un `group_id` NON reconnu (aucun des `group_ids` fournis
    n'existe dans `groups`) tombait sur `max()` d'un générateur vide ->
    `ValueError`, qui faisait 500er `/app-state` EN ENTIER (donc les 4 vues
    lecture seule + `/legacy`) pour une seule séance mal résolue — trouvé en
    conditions réelles : `_try_restore_latest` (API) ré-ingère en LIVE
    (`run_ingestion` sans cache, contrairement au CLI `--from-cache`) au
    redémarrage du serveur, donc peut légitimement dater d'un instant où le
    fetch amont différait de celui utilisé pour calculer le planning stocké
    en base — un vrai risque de désync, pas une faute de frappe locale.
    """
    group_map = {g.id: g for g in groups}
    if not group_ids:
        return 30
    known = [group_map[gid].headcount for gid in group_ids if gid in group_map]
    return max(known) if known else 30


def _duo_room_overrides(
    placements: list[PlacedSession],
    sessions_by_id: dict[str, object],
    duos: list[TeacherDuo],
    rooms: list[Room],
) -> dict[str, Room]:
    """
    session_id -> salle forcée pour les séances de duo synchronisé (cf.
    `add_duo_synchronized_rare_room_constraints`, qui garantit déjà qu'elles
    démarrent au même instant) : le 1er enseignant du duo va systématiquement
    dans `rare_rooms[0]` (ex. H.017), le 2e dans `rare_rooms[1]` (H.022) —
    affectation déterministe, pas soumise à la logique générique par priorité.
    """
    if not duos:
        return {}
    room_by_id = {r.id: r for r in rooms}
    overrides: dict[str, Room] = {}

    for duo in duos:
        t1, t2 = duo.teacher_codes
        if len(duo.rare_rooms) < 2:
            continue
        room1 = room_by_id.get(duo.rare_rooms[0])
        room2 = room_by_id.get(duo.rare_rooms[1])
        if room1 is None or room2 is None:
            continue
        for course_code in duo.course_codes:
            by_time: dict[int, dict[str, str]] = defaultdict(dict)
            for p in placements:
                session = sessions_by_id.get(p.session_id)
                if session is None or getattr(session, "course_code", None) != course_code:
                    continue
                session_type = getattr(session, "session_type", None)
                st_value = session_type.value if session_type else None
                if st_value not in duo.session_types:
                    continue
                teacher_codes = getattr(session, "teacher_codes", [])
                if t1 in teacher_codes:
                    by_time[_time_index(p)]["t1"] = p.session_id
                elif t2 in teacher_codes:
                    by_time[_time_index(p)]["t2"] = p.session_id
            for slots in by_time.values():
                if "t1" in slots:
                    overrides[slots["t1"]] = room1
                if "t2" in slots:
                    overrides[slots["t2"]] = room2
    return overrides


def _build_conflict_map(rooms: list[Room]) -> dict[str, set[str]]:
    """
    Salles combinées (retour utilisateur 28/08/2026 : « H.007+H.008 [...] sont
    collées et peuvent s'ouvrir pour faire qu'une salle » — même scénario pour
    H.201/H.203) : `Room.combines` déclare, sur la salle FUSIONNÉE (ex.
    "h007_h008"), les salles individuelles qu'elle recouvre physiquement.
    Occuper l'une bloque forcément l'autre — mais deux salles individuelles
    d'une même paire (H.007 et H.008) restent, elles, réservables en même
    temps INDÉPENDAMMENT (cloison fermée) : c'est même tout l'intérêt du
    "hack Celcat" déjà en place pour les duos synchronisés (2 enseignants =
    2 salles Celcat distinctes). Le conflit ne remonte donc QUE entre la
    salle fusionnée et chacune de ses composantes, jamais entre les deux
    composantes elles-mêmes.
    """
    conflicts: dict[str, set[str]] = {r.id: set() for r in rooms}
    for r in rooms:
        for other_id in r.combines:
            conflicts.setdefault(r.id, set()).add(other_id)
            conflicts.setdefault(other_id, set()).add(r.id)
    return conflicts


def build_manual_conflict_map(rooms: list[Room]) -> dict[str, set[str]]:
    """
    Carte de conflits pour les CONTRÔLES MANUELS a posteriori (déplacement,
    placement, échange, changement de salle, compte rendu de doublons) —
    retour Kyllian Bresson 25/09/2026 : « pour H.201 et H.203, c'est en soi
    la même salle, donc il ne faut pas deux modules différents en même temps
    dans ces deux salles, pareil pour H.007 et H.008 ».

    DISTINCTE de `_build_conflict_map` ci-dessus, qui reste INCHANGÉE et sert
    toujours l'affectation AUTOMATIQUE du solveur (`assign_rooms`,
    `find_room_for_slot`) : celle-ci a explicitement besoin que H.007 et
    H.008 restent réservables INDÉPENDAMMENT l'une de l'autre (cloison
    fermée) — c'est même le "hack Celcat" déjà en place pour les duos
    synchronisés (`_duo_room_overrides` : 2 enseignants, 2 salles distinctes,
    l'une H.007, l'autre H.008, EN MÊME TEMPS, volontairement). Réutiliser
    `_build_conflict_map` tel quel ici casserait ce mécanisme en silence.

    Part de `_build_conflict_map` (combinée <-> chaque partie) et y ajoute
    partie <-> partie : les deux moitiés d'une même salle fusionnée
    deviennent mutuellement en conflit, en plus de l'être chacune avec la
    version fusionnée. Pour une paire (cas réel actuel), les trois identifiants
    finissent avec le MÊME ensemble `{soi-même} | conflits` — une classe
    d'équivalence utilisable telle quelle comme clé de regroupement (cf.
    `api/doublons.py`).
    """
    conflicts = _build_conflict_map(rooms)
    for r in rooms:
        parts = list(r.combines)
        for i, a in enumerate(parts):
            for b in parts[i + 1 :]:
                conflicts.setdefault(a, set()).add(b)
                conflicts.setdefault(b, set()).add(a)
    return conflicts


def _is_free(
    room_schedule: dict[str, set[int]],
    conflicts: dict[str, set[str]],
    room_id: str,
    window: list[int] | set[int],
) -> bool:
    window_set = window if isinstance(window, set) else set(window)
    if not room_schedule[room_id].isdisjoint(window_set):
        return False
    return all(
        room_schedule[other_id].isdisjoint(window_set)
        for other_id in conflicts.get(room_id, ())
        if other_id in room_schedule
    )


def assign_rooms(
    placements: list[PlacedSession],
    sessions_by_id: dict[str, object],
    rooms: list[Room],
    groups: list[Group],
    rules: list[RoomAssignmentRule],
    duos: list[TeacherDuo] | None = None,
    course_cm_room_seed: dict[str, str] | None = None,
    # Salles réservées par des tiers (`data/config/salles_reservees.yaml`) :
    # {room_id: {index de créneau}}. Le solveur ne modélise pas les salles
    # (cf. docs/DATA.md §65.5), ce point est donc le SEUL endroit où une
    # réservation extérieure peut être honorée.
    reserved: dict[str, set[int]] | None = None,
) -> list[PlacedSessionWithRoom]:
    """
    Affecte les salles par placement glouton avec règles configurables.

    `course_cm_room_seed` : pré-remplit `course_cm_room` (règle
    `same_room_for_course`) avec la salle déjà utilisée par un cours HORS de
    `placements` — nécessaire pour une régénération partielle (1-2 semaines) :
    sans ça, un cours qui garde toujours la même salle de CM sur tout le
    semestre pourrait en changer juste pour la fenêtre régénérée.
    """
    duo_overrides = _duo_room_overrides(placements, sessions_by_id, duos or [], rooms)
    sorted_placements = sorted(placements, key=_sort_key)
    # Pré-rempli avec les réservations extérieures : une salle occupée par la
    # Direction devient, pour tout le reste de l'algorithme, une salle déjà
    # prise — aucun cas particulier à gérer ailleurs.
    room_schedule: dict[str, set[int]] = {
        r.id: set(reserved.get(r.id, ())) if reserved else set() for r in rooms
    }
    conflicts = _build_conflict_map(rooms)
    course_cm_room: dict[str, str] = dict(course_cm_room_seed or {})
    results: list[PlacedSessionWithRoom] = []

    # Les deux moitiés d'une salle à cloison (H.007 / H.008, H.201 / H.203)
    # restent réservables séparément, mais pas pour deux MODULES différents
    # au même créneau (Kyllian Bresson, 25/09/2026 : « c'est en soi la même
    # salle, donc il ne faut pas deux modules différents en même temps dans
    # ces deux salles » ; tâche 29 : le même code y est permis). Les
    # contrôles manuels le savaient déjà (`build_manual_conflict_map`,
    # `api/doublons.py`) ; l'affectation automatique l'ignorait, et un
    # emploi du temps tout juste généré sortait avec des dizaines de
    # « doublons de salle » entre ces moitiés (65 sur le brouillon du
    # semestre pair du 16/11/2026).
    autre_moitie: dict[str, set[str]] = {}
    for r in rooms:
        for partie in r.combines:
            autre_moitie.setdefault(partie, set()).update(x for x in r.combines if x != partie)
    code_en_salle: dict[tuple[str, int], str] = {}

    def _occuper(room_id: str, creneaux: list[int] | set[int], code: str) -> None:
        room_schedule[room_id].update(creneaux)
        for c in creneaux:
            code_en_salle[(room_id, c)] = code

    def _libre(room_id: str, creneaux: list[int] | set[int], code: str) -> bool:
        if not _is_free(room_schedule, conflicts, room_id, creneaux):
            return False
        return all(
            code_en_salle.get((moitie, c), code) == code
            for moitie in autre_moitie.get(room_id, ())
            for c in creneaux
        )

    # Continuité de salle sur des créneaux CONSÉCUTIFS d'un même cours, pour
    # le même groupe et le même enseignant (retour utilisateur 08/08/2026 :
    # "c'est la même matière et le même prof à chaque heure consécutive, il
    # faudrait donc que ce soit dans la même salle et qu'il n'y ait pas de
    # changement" — constaté sur WRA507D/BTO réparti sur H.007, H.201 puis
    # H.008 d'affilée). Distinct de `same_room_for_course`, qui fige UNE salle
    # pour tout le semestre (réservé aux CM) : ici la salle n'est conservée
    # que tant que les séances s'enchaînent sans interruption dans la journée.
    #
    # La salle est RÉSERVÉE d'emblée pour toute la série dès sa 1re séance :
    # une simple reconduction séance par séance échouait dès qu'une autre
    # séance, traitée avant au même créneau, raflait la salle entre-temps
    # (40 ruptures sur 158 séries mesurées avec cette 1re approche).
    runs = _consecutive_runs(sorted_placements, sessions_by_id)
    run_of: dict[str, int] = {}
    run_slots: dict[int, list[int]] = {}
    run_head: dict[int, str] = {}
    for run_id, group in enumerate(runs):
        run_head[run_id] = group[0].session_id
        slots: list[int] = []
        for p in group:
            run_of[p.session_id] = run_id
            slots.extend(_occupied_indices(p, max(1, getattr(sessions_by_id.get(p.session_id), "duration_slots", 1))))
        run_slots[run_id] = slots
    run_room: dict[int, Room] = {}

    # Une séance dont la règle nomme PLUSIEURS salles (« H.103, sinon H.005 »)
    # choisit avant les autres, en laissant la première à qui n'a qu'elle :
    # `sans_autre_choix[salle]` = créneaux où une séance ne veut que cette
    # salle. Sans cela, traitée dans l'ordre des horaires, elle prenait H.103
    # à la séance d'anglais du même créneau, qui partait en salle ordinaire ;
    # traitée après tout le monde, elle trouvait sa seconde salle déjà prise
    # par une séance qui pouvait aller ailleurs. Le calcul des horaires
    # compte de la même façon (`salles_rares.add_rare_room_penalties`).
    regle_de: dict[str, RoomAssignmentRule | None] = {}
    sans_autre_choix: dict[str, set[int]] = defaultdict(set)
    for p in sorted_placements:
        s = sessions_by_id.get(p.session_id)
        type_s = getattr(s, "session_type", None)
        regle = _find_matching_rule(
            rules, p.course_code, type_s.value if type_s else "TP", bool(getattr(s, "is_eval", False))
        )
        regle_de[p.session_id] = regle
        voulues = salles_voulues(rooms, regle)
        if len(voulues) == 1:
            sans_autre_choix[voulues[0]].update(
                _occupied_indices(p, max(1, getattr(s, "duration_slots", 1)))
            )

    def _a_plusieurs_salles_nommees(p: PlacedSession) -> bool:
        regle = regle_de.get(p.session_id)
        return regle is not None and len(regle.preferred_room_ids) > 1

    ordre = [p for p in sorted_placements if _a_plusieurs_salles_nommees(p)] + [
        p for p in sorted_placements if not _a_plusieurs_salles_nommees(p)
    ]

    for placement in ordre:
        session = sessions_by_id.get(placement.session_id)
        session_type = getattr(session, "session_type", None)
        st_value = session_type.value if session_type else "TP"
        is_eval = bool(getattr(session, "is_eval", False))
        course_code = placement.course_code

        duration = max(1, getattr(session, "duration_slots", 1))

        duo_room = duo_overrides.get(placement.session_id)
        if duo_room is not None:
            duo_slots = _occupied_indices(placement, duration)
            # La salle de duo n'est prise QUE si elle est réellement libre.
            #
            # BUG RÉEL trouvé le 26/08/2026 en vérifiant le run `odd26` : cette
            # branche prenait la salle sans jamais consulter `room_schedule`.
            # Une séance ordinaire traitée plus tôt pouvait déjà l'occuper, et
            # les deux se retrouvaient dans la MÊME pièce au MÊME créneau —
            # 4 cas dans le planning de production (H.007, H.008, H.201,
            # H.203), invisibles au tableau de bord qui ne contrôlait que la
            # capacité, jamais l'occupation.
            #
            # C'est exactement le défaut déjà corrigé le 06/08/2026 sur la
            # branche `same_room` ci-dessous ; il subsistait ici. Même remède :
            # à défaut de salle libre, on retombe sur la sélection normale
            # plutôt que de garantir la salle de duo au prix d'un conflit
            # physique. Le duo perd alors sa salle dédiée — un désagrément —
            # là où le double-booking envoie deux groupes au même endroit.
            if _libre(duo_room.id, duo_slots, course_code):
                _occuper(duo_room.id, duo_slots, course_code)
                results.append(_with_room(placement, duo_room))
                continue

        rule = _find_matching_rule(rules, course_code, st_value, is_eval)
        preferred = rule.preferred_room_types if rule else [RoomType.STANDARD]
        fallback = rule.fallback_room_types if rule else [RoomType.STANDARD, RoomType.AMPHI]
        same_room = rule.same_room_for_course if rule else False
        # Salles éligibles à CE choix automatique (exclut `placement_auto=
        # False`, sauf nommage explicite par la règle) — cf. `_auto_eligible`.
        auto_rooms = _auto_eligible(rooms, rule)
        nommees = rule.preferred_room_ids if rule else []

        occupied = _occupied_indices(placement, duration)

        # Une éval ne réutilise jamais la salle de CM en cache : elle doit
        # passer par la règle dédiée (A.018), même si le CM normal du même
        # cours a déjà été placé ailleurs (ex. WR107 CM2 = évaluation).
        #
        # Bug réel corrigé (06/08/2026, trouvé en vérifiant le run Groupe A
        # après les correctifs du jour) : cette branche affectait la salle
        # en cache SANS jamais vérifier `room_schedule` ni le mettre à jour
        # — un 2e cours (parcours différent) pouvait légitimement récupérer
        # la MÊME salle au MÊME créneau via le chemin normal ci-dessous,
        # créant un vrai double-booking physique (ex. amphi H.018 partagé
        # par un CM BUT1 et un CM BUT2-DEV-FI simultanés). Retombe
        # maintenant sur la sélection normale (avec mise à jour de
        # `room_schedule`) si la salle habituelle du cours est déjà prise
        # à CE créneau précis, plutôt que de garantir "même salle" au prix
        # d'une double réservation.
        if same_room and st_value == "CM" and not is_eval and course_code in course_cm_room:
            room_id = course_cm_room[course_code]
            room = next((r for r in rooms if r.id == room_id), None)
            if room is not None and _libre(room.id, occupied, course_code):
                _occuper(room.id, occupied, course_code)
                results.append(_with_room(placement, room))
                continue

        needed = _headcount_for_groups(placement.group_ids, groups)

        # Séance faisant suite à une série déjà pourvue : la salle lui est
        # déjà réservée (cf. `run_room`), aucun changement possible.
        run_id = run_of.get(placement.session_id)
        if run_id is not None and run_id in run_room:
            results.append(_with_room(placement, run_room[run_id]))
            continue

        # H.018 (amphi) réservé idéalement aux CM : exclu du 1er passage pour
        # tout autre type de séance, quitte à retomber sur lui en tout
        # dernier recours (2e passage ci-dessous) plutôt que de laisser une
        # séance sans salle du tout.
        reserve_amphi = st_value != "CM"

        # Tri : type de salle préféré d'abord, PUIS la plus petite salle qui
        # convient encore ("best fit"). Retour utilisateur (07/08/2026) :
        # "pour les 3e année dev FC il faut les mettre dans la H.005 le plus
        # souvent possible ou les petites salles car c'est uniquement un
        # groupe de 8" — avant, à priorité de type égale l'ordre de
        # `rooms.yaml` décidait, ce qui pouvait placer un groupe de 8 dans une
        # salle de 30 alors qu'une salle de 15 était libre, et réciproquement
        # occuper inutilement les petites salles avec de gros groupes.
        # Tête d'une série de créneaux enchaînés : on cherche d'abord une salle
        # libre sur TOUTE la série, pour la lui réserver d'un bloc. À défaut,
        # on retombe sur le créneau seul (la série se scinde alors, faute de
        # salle disponible de bout en bout — jamais au prix d'un conflit).
        is_run_head = run_id is not None and run_head.get(run_id) == placement.session_id
        span = run_slots[run_id] if (is_run_head and len(run_slots[run_id]) > len(occupied)) else occupied

        def _pick(window: list[int]) -> list[Room]:
            fitting = sorted(
                [
                    r
                    for r in auto_rooms
                    if r.capacity >= needed
                    and _libre(r.id, window, course_code)
                    and not (reserve_amphi and r.room_type == RoomType.AMPHI)
                ],
                key=lambda r: (
                    # Une salle nommée qu'une autre séance est seule à vouloir
                    # sur ce créneau passe après les autres salles nommées, et
                    # avant tout repli.
                    -0.5
                    if len(nommees) > 1 and r.id in nommees and not sans_autre_choix[r.id].isdisjoint(window)
                    else _room_priority(r, preferred, fallback, nommees),
                    r.capacity,
                ),
            )
            if fitting:
                return fitting
            # DERNIER RECOURS, assumé et volontairement visible : aucune salle
            # assez grande n'est libre sur ce créneau. On rend alors la PLUS
            # GRANDE salle libre, même insuffisante, plutôt que de laisser la
            # séance sans salle du tout — un planning avec une salle à corriger
            # se répare, un planning sans salle bloque tout le monde.
            #
            # Ce choix est silencieux par construction : le contrôle
            # `room_capacity` du tableau de bord (et `cal-iut audit`) est le
            # SEUL endroit qui le signale. Ne jamais retirer ce contrôle sans
            # retirer ce repli — sinon des étudiants se retrouvent dans une
            # salle trop petite sans que rien ne l'indique.
            # Trouvé par test de propriété le 26/08/2026 : la branche existait
            # sans explication, et rien ne disait qu'elle pouvait sous-doter
            # une séance.
            #
            # EXCEPTION pour les CM (retour utilisateur 29/08/2026) : « les CM
            # ne doivent pas se retrouver dans des salles comme ça, elles sont
            # trop petites ; s'il n'y a pas la salle de CM disponible, il faut
            # laisser la salle vide, elle sera rentrée par la suite ». Un CM
            # réunit une promotion entière : le repli « la plus grande salle
            # libre » lui donnait des salles de TD fusionnées (H.201-203), ce
            # qui n'est pas rattrapable sur place le jour même — alors qu'une
            # salle VIDE est un manque visible, que l'équipe complète à la
            # main. C'est l'inverse de l'arbitrage retenu pour les TD/TP
            # ci-dessus, et c'est voulu : le coût d'une salle trop petite
            # n'est pas le même pour 15 étudiants que pour une promotion.
            if st_value == "CM":
                return []
            return sorted(
                [r for r in auto_rooms if _libre(r.id, window, course_code)],
                key=lambda r: (-r.capacity, _room_priority(r, preferred, fallback, nommees)),
            )

        candidates = _pick(span)
        if not candidates and span is not occupied:
            span = occupied
            candidates = _pick(span)

        if not candidates:
            results.append(PlacedSessionWithRoom(**placement.__dict__, room_id=None, room_label=None))
            continue

        chosen = candidates[0]
        _occuper(chosen.id, span, course_code)
        if run_id is not None and span is not occupied:
            run_room[run_id] = chosen

        if same_room and st_value == "CM" and not is_eval:
            course_cm_room[course_code] = chosen.id

        results.append(_with_room(placement, chosen))

    return results


def occupation_salles(
    timetable: list[PlacedSession],
    sessions_by_id: dict[str, object],
    rooms: list[Room],
    reserved: dict[str, set[int]] | None = None,
    exclure: str | None = None,
) -> dict[str, set[int]]:
    """{salle: créneaux absolus occupés} — réservations de tiers comprises,
    durée des séances comprise, séance `exclure` ignorée."""
    from cal_iut.models.timetable import DAYS_PER_WEEK, SLOTS_PER_DAY

    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    room_schedule: dict[str, set[int]] = {
        r.id: set(reserved.get(r.id, ())) if reserved else set() for r in rooms
    }
    for p in timetable:
        if p.session_id == exclure:
            continue
        room_id = getattr(p, "room_id", None)
        if not room_id or room_id not in room_schedule:
            continue
        other = sessions_by_id.get(p.session_id)
        other_duration = max(1, getattr(other, "duration_slots", 1)) if other else 1
        p_base = p.week * slots_per_week + p.day * SLOTS_PER_DAY + p.slot
        room_schedule[room_id].update(range(p_base, p_base + other_duration))
    return room_schedule


def find_room_for_slot(
    session: object,
    week: int,
    day: int,
    slot: int,
    timetable: list[PlacedSession],
    sessions_by_id: dict[str, object],
    rooms: list[Room],
    groups: list[Group],
    rules: list[RoomAssignmentRule],
    prefer_room_id: str | None = None,
    # Salles réservées par des tiers (`data/config/salles_reservees.yaml`).
    # Doit être honoré ICI comme dans `assign_rooms` : sans ça, un déplacement
    # manuel remettrait un cours dans une salle que la Direction occupe, alors
    # que la génération complète l'évitait.
    reserved: dict[str, set[int]] | None = None,
    # Carte de conflits entre salles. Par défaut celle de l'affectation
    # automatique (H.007 et H.008 indépendantes) ; un déplacement MANUEL doit
    # passer `build_manual_conflict_map`, la carte de sa propre validation —
    # sans quoi la salle choisie ici pouvait être refusée juste après par
    # `validate_move` (« conflit salle ») alors qu'une autre était libre.
    conflicts: dict[str, set[str]] | None = None,
    # Occupation des salles déjà calculée (`occupation_salles`) : évite de
    # reparcourir tout le planning à chaque appel quand on évalue des
    # centaines de créneaux contre le même planning figé (lissage). Doit
    # avoir été construite SANS la séance elle-même.
    occupation: dict[str, set[int]] | None = None,
    # Salles des séances voisines du parcours (juste avant / juste après,
    # mêmes groupes ou même enseignant), de la plus pertinente à la moins
    # pertinente. Une voisine libre et assez grande est retenue en premier :
    # continuité de salle (tâche 33). Sans effet si vide.
    voisines: list[str] | None = None,
    # `True` = jamais de salle plus petite que l'effectif : pas de repli
    # « n'importe quelle salle libre ». Pour « Automatique », qui préfère
    # dire « Sans salle » plutôt que de caser un groupe dans une salle trop
    # petite.
    capacite_stricte: bool = False,
) -> Room | None:
    """
    Trouve une salle libre et adaptée pour CETTE séance à UN (semaine, jour,
    créneau) donné — même logique de priorité que `assign_rooms` (type de
    salle préféré/fallback, capacité vs effectif), mais pour une requête
    ponctuelle (déplacement manuel) plutôt qu'un placement par lot.

    Retour utilisateur : "si on modifie [un créneau] il faut recalculer
    [la salle]" — un déplacement ne doit pas être bloqué juste parce que la
    salle D'ORIGINE n'est plus libre au nouveau créneau, si une autre salle
    adaptée l'est. `prefer_room_id`, si libre à ce créneau, est retenue
    directement (évite un changement de salle inutile quand l'ancienne
    convient encore) ; sinon, retombe sur la recherche par priorité.
    """
    from cal_iut.models.timetable import DAYS_PER_WEEK, SLOTS_PER_DAY

    slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
    duration = max(1, getattr(session, "duration_slots", 1))
    base = week * slots_per_week + day * SLOTS_PER_DAY + slot
    occupied_target = set(range(base, base + duration))

    conflicts = conflicts if conflicts is not None else _build_conflict_map(rooms)
    room_schedule = (
        occupation
        if occupation is not None
        else occupation_salles(timetable, sessions_by_id, rooms, reserved, exclure=session.id)
    )

    if prefer_room_id and prefer_room_id in room_schedule and _is_free(room_schedule, conflicts, prefer_room_id, occupied_target):
        preferred_room = next((r for r in rooms if r.id == prefer_room_id), None)
        if preferred_room is not None:
            return preferred_room

    course_code = session.course_code
    session_type = getattr(session, "session_type", None)
    st_value = session_type.value if session_type else "TP"
    is_eval = bool(getattr(session, "is_eval", False))
    needed = _headcount_for_groups(getattr(session, "group_ids", []), groups)

    rule = _find_matching_rule(rules, course_code, st_value, is_eval)
    preferred = rule.preferred_room_types if rule else [RoomType.STANDARD]
    fallback = rule.fallback_room_types if rule else [RoomType.STANDARD, RoomType.AMPHI]
    reserve_amphi = st_value != "CM"
    # `prefer_room_id`, ci-dessus, a déjà court-circuité cette recherche s'il
    # convenait encore (choix conservé, pas un nouveau choix automatique). À
    # partir d'ici, c'est un VRAI choix automatique : exclut `placement_auto
    # =False`, sauf nommage explicite par la règle — cf. `_auto_eligible`.
    auto_rooms = _auto_eligible(rooms, rule)
    nommees = rule.preferred_room_ids if rule else []

    for voisine_id in voisines or []:
        voisine = next((r for r in rooms if r.id == voisine_id), None)
        if (
            voisine is not None
            and voisine.id in room_schedule
            and voisine.capacity >= needed
            and not (reserve_amphi and voisine.room_type == RoomType.AMPHI)
            and _is_free(room_schedule, conflicts, voisine.id, occupied_target)
        ):
            return voisine

    candidates = sorted(
        [
            r for r in auto_rooms
            if r.capacity >= needed
            and _is_free(room_schedule, conflicts, r.id, occupied_target)
            and not (reserve_amphi and r.room_type == RoomType.AMPHI)
        ],
        key=lambda r: _room_priority(r, preferred, fallback, nommees),
    )
    if not candidates and not capacite_stricte:
        candidates = sorted(
            [r for r in auto_rooms if _is_free(room_schedule, conflicts, r.id, occupied_target)],
            key=lambda r: (-r.capacity, _room_priority(r, preferred, fallback, nommees)),
        )
    return candidates[0] if candidates else None


def _with_room(placement: PlacedSession, room: Room) -> PlacedSessionWithRoom:
    return PlacedSessionWithRoom(
        session_id=placement.session_id,
        week=placement.week,
        day=placement.day,
        slot=placement.slot,
        course_code=placement.course_code,
        group_ids=placement.group_ids,
        teacher_codes=placement.teacher_codes,
        room_id=room.id,
        room_label=room.label,
    )
