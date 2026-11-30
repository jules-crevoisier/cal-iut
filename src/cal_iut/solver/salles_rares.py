"""Salles uniques dans le calcul : ne pas placer plus de séances sur un
créneau qu'il n'y a de salles libres du type qu'elles exigent.

Le calcul choisit les créneaux sans connaître les salles ; elles sont
attribuées après coup (`solver/rooms.py::assign_rooms`). Pour les salles
ordinaires c'est sans effet, il y en a toujours une. Pour le Studio, l'A.018
des évaluations, l'amphi H.018, la salle VR, H.009 ou H.103, deux séances
tombées sur le même créneau ne peuvent pas avoir toutes les deux leur salle :
l'une part en salle de repli, ou sans salle (retour de Jules Crevoisier,
30/11/2026 : « il faut absolument que l'outil place des séances sur des
créneaux où les salles spécifiques sont disponibles »).

Ici, on dit au calcul, séance par séance, de quel petit ensemble de salles
elle a besoin (la règle de `rooms.yaml` qui lui attribuera sa salle), et
créneau par créneau combien de ces salles sont encore libres une fois
retirées les salles réservées et celles que Celcat montre occupées.

La limite est une pénalité très lourde, pas une interdiction : une semaine
où elle ne peut pas être tenue reste calculable (la séance de trop recevra
une salle de repli, comme avant) au lieu de faire échouer toute la semaine.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from cal_iut.models.timetable import DAYS_PER_WEEK, SLOTS_PER_DAY

SLOTS_PER_WEEK = DAYS_PER_WEEK * SLOTS_PER_DAY
# Au-delà de ce nombre de salles possibles, la salle n'est pas « rare » :
# l'attribution trouve toujours une place.
SALLES_MAX = 2
# Très au-dessus des autres préférences (trous : 100, référent SAE : 300).
POIDS = 3000


@dataclass(frozen=True)
class SallesRares:
    # séance -> clé de l'ensemble de salles qu'elle exige (« h017+h022 »)
    exigences: dict[str, str] = field(default_factory=dict)
    # clé -> salles de l'ensemble
    salles: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # salle -> créneaux déjà pris (repère de `solver/rooms.py::_time_index`,
    # semaines comptées depuis le début du semestre calculé)
    prises: dict[str, frozenset[int]] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.exigences)

    def pour_la_semaine(self, semaine: int) -> tuple[dict[str, str], dict[str, list[int]]]:
        """Pour une semaine du calcul : les exigences, et par clé le nombre
        de salles libres sur chacun des créneaux de la semaine."""
        base = semaine * SLOTS_PER_WEEK
        libres = {
            cle: [
                sum(1 for salle in salles if base + t not in self.prises.get(salle, ()))
                for t in range(SLOTS_PER_WEEK)
            ]
            for cle, salles in self.salles.items()
        }
        return self.exigences, libres


def _fantome(salle) -> bool:
    """H.022 « fantôme Studio » n'est pas une seconde salle : c'est une ligne
    créée pour saisir dans Celcat le second enseignant d'un duo au Studio.
    Limite connue : deux séances d'un duo synchronisé au Studio comptent pour
    deux et seront donc découragées (aucun duo de ce genre au semestre pair)."""
    return "fantôme" in (salle.label or "").lower() or "fantome" in (salle.label or "").lower()


def construire(sessions, rooms, rules, reserved: dict[str, set[int]] | None = None) -> SallesRares:
    """Ce que chaque séance exige, d'après les règles d'attribution.

    Une séance « exige » un ensemble de salles quand sa règle ne lui préfère
    qu'une ou deux salles (toutes salles de ses types préférés confondues).
    Les salles de repli de la règle ne comptent pas : elles ne sont justement
    pas la salle voulue.
    """
    from cal_iut.solver.rooms import _auto_eligible, _find_matching_rule

    exigences: dict[str, str] = {}
    ensembles: dict[str, tuple[str, ...]] = {}
    memo: dict[tuple[str, str, bool], str | None] = {}
    for seance in sessions:
        type_seance = getattr(seance.session_type, "value", str(seance.session_type))
        cle_memo = (seance.course_code, type_seance, bool(seance.is_eval))
        if cle_memo not in memo:
            regle = _find_matching_rule(rules, seance.course_code, type_seance, bool(seance.is_eval))
            cle = None
            if regle is not None and regle.preferred_room_types:
                voulues = sorted(
                    salle.id
                    for salle in _auto_eligible(rooms, regle)
                    if salle.room_type in regle.preferred_room_types and not _fantome(salle)
                )
                if 1 <= len(voulues) <= SALLES_MAX:
                    cle = "+".join(voulues)
                    ensembles[cle] = tuple(voulues)
            memo[cle_memo] = cle
        if memo[cle_memo] is not None:
            exigences[seance.id] = memo[cle_memo]
    concernees = {salle for salles in ensembles.values() for salle in salles}
    prises = {
        salle: frozenset(creneaux)
        for salle, creneaux in (reserved or {}).items()
        if salle in concernees and creneaux
    }
    return SallesRares(exigences=exigences, salles=ensembles, prises=prises)


def add_rare_room_penalties(
    model,
    sessions,
    session_starts,
    exigences: dict[str, str],
    libres: dict[str, list[int]],
    weight: int = POIDS,
) -> list:
    """Sur chaque créneau de la semaine, pas plus de séances exigeant un
    ensemble de salles qu'il n'y reste de salles libres ; chaque séance en
    trop coûte `weight`. Horizon d'une seule semaine (étape 3 du calcul)."""
    if weight <= 0 or not exigences:
        return []
    par_cle: dict[str, list] = {}
    for seance in sessions:
        cle = exigences.get(seance.id)
        if cle is not None and cle in libres and seance.id in session_starts:
            par_cle.setdefault(cle, []).append(seance)

    penalites: list = []
    for cle, seances in sorted(par_cle.items()):
        libre = libres[cle]
        # Rien à surveiller si même toutes les séances ensemble tiennent.
        if len(seances) <= min(libre):
            continue
        occupation: dict[int, list] = {}
        for seance in seances:
            duree = max(1, int(getattr(seance, "duration_slots", 1) or 1))
            debut = session_starts[seance.id]
            for t0 in range(SLOTS_PER_WEEK):
                ici = model.new_bool_var(f"rare_{cle}_{seance.id}_{t0}")
                model.add(debut == t0).only_enforce_if(ici)
                model.add(debut != t0).only_enforce_if(ici.Not())
                for t in range(t0, min(SLOTS_PER_WEEK, t0 + duree)):
                    occupation.setdefault(t, []).append(ici)
        for t, presentes in sorted(occupation.items()):
            if len(presentes) <= libre[t]:
                continue
            en_trop = model.new_int_var(0, len(presentes), f"rare_trop_{cle}_{t}")
            model.add(sum(presentes) <= libre[t] + en_trop)
            penalites.append(weight * en_trop)
    return penalites


def depassements(placements, sallesrares: SallesRares, durees: dict[str, int] | None = None) -> list[dict]:
    """Après calcul : les créneaux où plus de séances exigent un ensemble de
    salles qu'il n'y en a de libres. Vide = toutes auront leur salle."""
    durees = durees or {}
    charge: dict[tuple[str, int], list[str]] = {}
    for p in placements:
        cle = sallesrares.exigences.get(p.session_id)
        if cle is None:
            continue
        base = p.week * SLOTS_PER_WEEK + p.day * SLOTS_PER_DAY + p.slot
        for t in range(base, base + max(1, durees.get(p.session_id, 1))):
            charge.setdefault((cle, t), []).append(p.session_id)
    sortie = []
    for (cle, t), seances in sorted(charge.items()):
        libres = sum(1 for salle in sallesrares.salles[cle] if t not in sallesrares.prises.get(salle, ()))
        if len(seances) > libres:
            sortie.append({
                "salles": list(sallesrares.salles[cle]),
                "week": t // SLOTS_PER_WEEK,
                "day": (t % SLOTS_PER_WEEK) // SLOTS_PER_DAY,
                "slot": t % SLOTS_PER_DAY,
                "libres": libres,
                "seances": sorted(seances),
            })
    return sortie
