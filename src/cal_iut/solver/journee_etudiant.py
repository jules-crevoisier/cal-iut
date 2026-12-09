"""La journée d'un étudiant : des cours regroupés, sans trous.

Demande du 02/12/2026 : « condenser les cours sur les jours de la semaine
pour qu'il y ait le moins de trous possible, privilégier les élèves, pas les
enseignants », « pas un 8 h et un 18 h 30 », éviter le lundi 8 h et le
vendredi après-midi, des journées de 5 créneaux au plus pour les alternants
et les troisièmes années, 6 permis aux autres quand il le faut, et une
journée de 8 h à 18 h 30 seulement si nécessaire.

Tout se compte par COHORTE d'étudiants (ce qu'un élève d'un groupe de TP
suit : la promo, son TD, son TP), jamais par groupe : un trou entre un TD et
un TP est un trou pour l'étudiant, il n'en est un pour aucun des deux groupes.
Et sur toutes les semaines : la pénalité de trous par groupe était coupée
au-delà de 150 séances, donc sur les semaines les plus chargées.

Ce sont des préférences, réglables par groupe de semestres (cf.
`ingestion/reglages.py`). 0 en coupe une.
"""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
from pathlib import Path

from ortools.sat.python import cp_model

from cal_iut.models.entities import Group
from cal_iut.models.session import SessionToPlace
from cal_iut.models.timetable import DAYS_PER_WEEK, SLOTS_PER_DAY

_CONFIG = Path(__file__).resolve().parents[3] / "data" / "config"

POIDS_MAXI = 500
PLAFOND_MINI = 3
PLAFOND_MAXI = SLOTS_PER_DAY
PREMIER_CRENEAU_APRES_MIDI = 3


@dataclass(frozen=True)
class Preferences:
    """Les poids valent par cohorte : une séance de promo des BUT1 compte
    pour ses huit groupes de TP."""

    # Un créneau libre entre deux cours de la même journée. La pause de midi
    # n'en est pas un ; un créneau libre avant ou après elle, si.
    trou: int = 100
    # Une journée où l'étudiant vient. Regroupe les cours sur moins de jours.
    jour_de_presence: int = 40
    # Une journée où il ne vient que pour un créneau d'1 h 30.
    seance_seule: int = 80
    # Un cours le lundi à 8 h. « Il faut vraiment insister » (02/12/2026) :
    # 20 puis 15 laissaient 2,8 lundis à 8 h par groupe de BUT1.
    lundi_8h: int = 150
    # Un créneau de cours le vendredi après-midi.
    vendredi_apres_midi: int = 120
    # Un cours à 8 h, quel que soit le jour, pour les parcours de
    # `parcours_sans_8h` (« on évite un max le 8 h pour les DEV FC de
    # troisième année »). S'ajoute à `lundi_8h` le lundi. Plus faible que le
    # vendredi après-midi : leurs semaines sont comptées, c'est le 8 h qui
    # cède en premier.
    huit_heures: int = 80
    parcours_sans_8h: tuple[str, ...] = ("BUT3-DEV-FC",)
    # Une journée qui commence à 8 h ET finit à 18 h 30.
    journee_8h_18h30: int = 60
    # Créneaux de cours par jour au-delà desquels chaque créneau coûte
    # `depassement` : alternants et troisièmes années, puis les autres.
    plafond_alternants_but3: int = 5
    plafond_autres: int = 6
    depassement: int = 200

    def plafond(self, parcours: str) -> int:
        resserre = "FC" in parcours or parcours.startswith("BUT3")
        return self.plafond_alternants_but3 if resserre else self.plafond_autres

    @property
    def actives(self) -> bool:
        return any((
            self.trou, self.jour_de_presence, self.seance_seule, self.lundi_8h,
            self.vendredi_apres_midi, self.depassement, self.journee_8h_18h30,
            self.huit_heures and self.parcours_sans_8h,
        ))


ORIGINE = Preferences()
CLES = tuple(f.name for f in fields(Preferences))
_PLAFONDS = ("plafond_alternants_but3", "plafond_autres")
_LISTES = ("parcours_sans_8h",)
MAXI_PARCOURS = 40


def valider(valeurs: object) -> dict[str, int | tuple[str, ...]]:
    """Les valeurs saisies, limitées aux clés connues. `ValueError` avec un
    message à afficher."""
    if not isinstance(valeurs, dict):
        raise ValueError("Les préférences doivent être un objet {clé: nombre}.")  # noqa: TRY004
    sortie: dict[str, int | tuple[str, ...]] = {}
    for cle, valeur in valeurs.items():
        if cle not in CLES:
            raise ValueError(f"Préférence inconnue : {cle}.")
        if cle in _LISTES:
            if (
                not isinstance(valeur, (list, tuple))
                or len(valeur) > MAXI_PARCOURS
                or not all(isinstance(v, str) and v.strip() for v in valeur)
            ):
                raise ValueError(f"{cle} doit être une liste de parcours.")
            sortie[cle] = tuple(sorted({v.strip() for v in valeur}))
            continue
        if isinstance(valeur, bool) or not isinstance(valeur, int):
            raise ValueError(f"{cle} doit être un nombre entier.")  # noqa: TRY004
        if cle in _PLAFONDS:
            if not PLAFOND_MINI <= valeur <= PLAFOND_MAXI:
                raise ValueError(f"{cle} doit être entre {PLAFOND_MINI} et {PLAFOND_MAXI} créneaux.")
        elif not 0 <= valeur <= POIDS_MAXI:
            raise ValueError(f"{cle} doit être entre 0 et {POIDS_MAXI}.")
        sortie[cle] = valeur
    return sortie


def preferences_du_groupe(groupe: str | None, config_dir: Path | None = None) -> Preferences:
    """Les préférences en vigueur pour ce groupe (« odd », « even »)."""
    if not groupe:
        return ORIGINE
    try:
        from cal_iut.ingestion import reglages

        saisi = reglages.journee_etudiant(config_dir or _CONFIG).get(str(groupe).lower())
        return replace(ORIGINE, **valider(saisi)) if saisi else ORIGINE
    except Exception:  # noqa: BLE001 — un réglage illisible ne doit pas empêcher de calculer
        return ORIGINE


def preferences_du_semestre(semestre: str | None, config_dir: Path | None = None) -> Preferences:
    """Idem, à partir d'un semestre (« S2 »)."""
    if not semestre:
        return ORIGINE
    from cal_iut.calendar.academic import groupe_du_semestre

    return preferences_du_groupe(groupe_du_semestre(semestre), config_dir)


def cohortes_de_la_semaine(
    sessions: list[SessionToPlace], groups: list[Group]
) -> list[tuple[str, str, list[SessionToPlace]]]:
    """`(clé, parcours, séances)` de chaque cohorte d'étudiants qui a cours.

    Deux cohortes qui suivent exactement les mêmes séances restent deux
    lignes : ce sont deux groupes d'étudiants, leur journée compte deux fois.
    """
    from cal_iut.solver.resources import build_student_cohorts

    parcours_du_groupe = {g.id: g.parcours for g in groups}
    sortie = []
    for cle, ids in sorted(build_student_cohorts(groups).items()):
        siennes = [s for s in sessions if ids.intersection(s.group_ids)]
        if siennes:
            parcours = next((parcours_du_groupe[g] for g in sorted(ids) if g in parcours_du_groupe), "")
            sortie.append((cle, parcours, siennes))
    return sortie


def add_journee_etudiant_penalties(
    model: cp_model.CpModel,
    sessions: list[SessionToPlace],
    session_starts: dict[str, cp_model.IntVar],
    groups: list[Group],
    weeks: int,
    preferences: Preferences = ORIGINE,
    deja_pris: dict[str, set[tuple[int, int, int]]] | None = None,
    *,
    slot_bools: dict[tuple[str, int], cp_model.IntVar | int] | None = None,
    assume_cohort_no_overlap: bool = True,
) -> list[cp_model.LinearExpr]:
    """Pénalités de la journée de chaque cohorte (cf. en-tête du module).

    `deja_pris` : par parcours (`""` : tous), les `(semaine, jour, créneau)`
    où la promotion est déjà prise sans que ce soit une séance du modèle : un
    cours de l'autre groupe de semestres encore en service (les alternants
    suivent le semestre impair jusqu'à la mi-mars), un événement du planning.
    Pour l'étudiant ce sont des créneaux occupés : une séance placée juste
    avant n'est ni seule dans la journée ni suivie d'un trou.
    """
    if not preferences.actives:
        return []
    from cal_iut.solver.constraints import _valid_duration_starts

    places = [s for s in sessions if s.id in session_starts]
    cohortes = cohortes_de_la_semaine(places, groups)
    if not cohortes:
        return []
    jours = weeks * DAYS_PER_WEEK

    debuts: dict[str, dict[int, cp_model.IntVar | int]] = {}

    def debuts_de(s: SessionToPlace) -> dict[int, cp_model.IntVar | int]:
        connus = debuts.get(s.id)
        if connus is None:
            if slot_bools is not None:
                horizon = jours * SLOTS_PER_DAY
                connus = {
                    t: slot_bools[(s.id, t)]
                    for t in range(horizon)
                    if (s.id, t) in slot_bools
                }
            else:
                duree = max(1, s.duration_slots)
                valides = _valid_duration_starts(duree)
                connus = {
                    j * SLOTS_PER_DAY + k: model.new_bool_var(f"deb_{s.id}_{j}_{k}")
                    for j in range(jours) for k in sorted(valides)
                }
                model.add_exactly_one(connus.values())
                model.add(session_starts[s.id] == sum(p * b for p, b in connus.items()))
            debuts[s.id] = connus
        return connus

    deja_pris = deja_pris or {}
    fixe = model.new_constant(1)
    present_const = model.new_constant(1)
    penalites: list[cp_model.LinearExpr] = []
    for cle, parcours, siennes in cohortes:
        fixes = {
            (w * DAYS_PER_WEEK + d) * SLOTS_PER_DAY + k
            for w, d, k in deja_pris.get("", set()) | deja_pris.get(parcours, set())
        }
        nom = cle.replace(":", "_").replace("-", "_")
        # Ce qui occupe chaque créneau de chaque jour.
        occupants: dict[int, list[cp_model.IntVar | int]] = {q: [] for q in range(jours * SLOTS_PER_DAY)}
        for s in siennes:
            duree = max(1, s.duration_slots)
            for p, b in debuts_de(s).items():
                for q in range(p, p + duree):
                    occupants[q].append(b)
        plafond = preferences.plafond(parcours)
        sans_8h = bool(preferences.huit_heures) and parcours in preferences.parcours_sans_8h
        for j in range(jours):
            jour_de_semaine = j % DAYS_PER_WEEK
            day_base = j * SLOTS_PER_DAY
            if not any(occupants[day_base + k] for k in range(SLOTS_PER_DAY)):
                continue  # aucune séance du modèle ne peut tomber ce jour-là
            pris: list[cp_model.IntVar | None] = []
            for k in range(SLOTS_PER_DAY):
                q_slot = day_base + k
                qui = occupants[q_slot]
                if q_slot in fixes:
                    pris.append(fixe)
                    continue
                if not qui:
                    pris.append(None)
                    continue
                if any(isinstance(x, int) and x == 1 for x in qui):
                    pris.append(present_const)
                    continue
                if len(qui) == 1 and assume_cohort_no_overlap:
                    pris.append(qui[0])
                    continue
                o = model.new_bool_var(f"pris_{nom}_{j}_{k}")
                if assume_cohort_no_overlap:
                    model.add(o == cp_model.LinearExpr.sum(qui))
                else:
                    qui_expr = cp_model.LinearExpr.sum(qui)
                    model.add(qui_expr >= 1).only_enforce_if(o)
                    model.add(qui_expr == 0).only_enforce_if(o.Not())
                pris.append(o)
            presents = [o for o in pris if o is not None]
            if not presents:
                continue
            creneaux = cp_model.LinearExpr.sum(presents)

            if preferences.lundi_8h and jour_de_semaine == 0 and pris[0] is not None and pris[0] is not fixe:
                penalites.append(pris[0] * preferences.lundi_8h)
            if sans_8h and pris[0] is not None and pris[0] is not fixe:
                penalites.append(pris[0] * preferences.huit_heures)
            if preferences.vendredi_apres_midi and jour_de_semaine == DAYS_PER_WEEK - 1:
                for o in pris[PREMIER_CRENEAU_APRES_MIDI:]:
                    if o is not None and o is not fixe:
                        penalites.append(o * preferences.vendredi_apres_midi)

            if preferences.journee_8h_18h30 and pris[0] is not None and pris[-1] is not None:
                longue = model.new_bool_var(f"longue_{nom}_{j}")
                model.add(longue >= pris[0] + pris[-1] - 1)
                penalites.append(longue * preferences.journee_8h_18h30)

            if preferences.depassement and len(presents) > plafond:
                trop = model.new_int_var(0, len(presents) - plafond, f"trop_{nom}_{j}")
                model.add(trop >= creneaux - plafond)
                penalites.append(trop * preferences.depassement)

            if len(presents) == 1:
                cout = preferences.jour_de_presence + preferences.seance_seule
                if cout:
                    penalites.append(presents[0] * cout)
                continue

            if preferences.jour_de_presence or preferences.seance_seule:
                if present_const in presents or fixe in presents:
                    vient = model.new_constant(1)
                else:
                    vient = model.new_bool_var(f"vient_{nom}_{j}")
                    model.add_max_equality(vient, presents)
                if preferences.jour_de_presence:
                    penalites.append(vient * preferences.jour_de_presence)
                if preferences.seance_seule:
                    seule = model.new_bool_var(f"seul_{nom}_{j}")
                    model.add(seule >= 2 * vient - creneaux)
                    penalites.append(seule * preferences.seance_seule)

            if preferences.trou:
                avant: list[cp_model.IntVar | None] = [None] * SLOTS_PER_DAY
                apres: list[cp_model.IntVar | None] = [None] * SLOTS_PER_DAY
                cumul: cp_model.IntVar | None = None
                for k in range(SLOTS_PER_DAY):
                    avant[k] = cumul
                    cumul = _ou(model, cumul, pris[k], f"av_{nom}_{j}_{k}", present_const, fixe)
                cumul = None
                for k in reversed(range(SLOTS_PER_DAY)):
                    apres[k] = cumul
                    cumul = _ou(model, cumul, pris[k], f"ap_{nom}_{j}_{k}", present_const, fixe)
                for k in range(1, SLOTS_PER_DAY - 1):
                    if avant[k] is None or apres[k] is None:
                        continue
                    if pris[k] is present_const or pris[k] is fixe:
                        continue
                    trou = model.new_bool_var(f"trou_{nom}_{j}_{k}")
                    occupe = pris[k] if pris[k] is not None else 0
                    model.add(trou >= avant[k] + apres[k] - 1 - occupe)
                    penalites.append(trou * preferences.trou)
    return penalites


def _ou(
    model: cp_model.CpModel,
    a: cp_model.IntVar | None,
    b: cp_model.IntVar | None,
    nom: str,
    present_const: cp_model.IntVar | None = None,
    fixe: cp_model.IntVar | None = None,
) -> cp_model.IntVar | None:
    """`a ou b`, l'un des deux pouvant manquer."""
    if a is None:
        return b
    if b is None:
        return a
    if a is present_const or a is fixe:
        return a
    if b is present_const or b is fixe:
        return b
    c = model.new_bool_var(nom)
    model.add_max_equality(c, [a, b])
    return c


def mesurer(
    placements: dict[str, int],
    sessions: list[SessionToPlace],
    groups: list[Group],
) -> dict[str, int]:
    """Ce que les étudiants vivent dans un résultat (`{id: position}`, 30
    positions par semaine) : mêmes définitions que les pénalités, sommées sur
    les cohortes."""
    par_semaine = DAYS_PER_WEEK * SLOTS_PER_DAY
    bilan = {"trous": 0, "jours_de_presence": 0, "seances_seules": 0, "lundis_8h": 0,
             "creneaux_vendredi_apres_midi": 0, "journees_8h_18h30": 0, "creneaux": 0}
    for _, _, siennes in cohortes_de_la_semaine([s for s in sessions if s.id in placements], groups):
        occupes: dict[int, set[int]] = {}
        for s in siennes:
            p = placements[s.id]
            for q in range(p, p + max(1, s.duration_slots)):
                occupes.setdefault(q // SLOTS_PER_DAY, set()).add(q % SLOTS_PER_DAY)
        for jour, creneaux in occupes.items():
            jour_de_semaine = (jour * SLOTS_PER_DAY % par_semaine) // SLOTS_PER_DAY
            bilan["jours_de_presence"] += 1
            bilan["creneaux"] += len(creneaux)
            bilan["seances_seules"] += len(creneaux) == 1
            bilan["trous"] += max(creneaux) - min(creneaux) + 1 - len(creneaux)
            bilan["lundis_8h"] += jour_de_semaine == 0 and 0 in creneaux
            bilan["journees_8h_18h30"] += 0 in creneaux and SLOTS_PER_DAY - 1 in creneaux
            if jour_de_semaine == DAYS_PER_WEEK - 1:
                bilan["creneaux_vendredi_apres_midi"] += sum(k >= PREMIER_CRENEAU_APRES_MIDI for k in creneaux)
    return bilan
