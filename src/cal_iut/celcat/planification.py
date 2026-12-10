"""Ce qu'il y a À FAIRE dans Celcat pour une semaine — la comparaison, rien d'autre.

Demande utilisateur 08/09/2026 : « c'est possible de virer tout ce qui n'est
pas nécessaire et repartir uniquement de la comparaison », « on veut
uniquement modifier ce qui ne va pas », puis « il faut bien fix cela et tout
ce que l'on a fait pour les prochaines saisies ».

CE QUI N'ALLAIT PAS. `executer_job_nuit` enfilait une CRÉATION pour chaque
séance dont le journal ignorait l'`event_id`, sans jamais regarder ce que
Celcat contient. Le journal étant quasi vide, cela a produit 409 créations
pour les semaines 1 à 3 — quand la comparaison des mêmes semaines dit :

    identique      : 250   -> RIEN à faire
    ecart          :  21   -> modifier (l'évènement existe, on a son event_id)
    absente_celcat :  60   -> créer
    en_trop_celcat :  24   -> supprimer

Soit 105 jobs utiles au lieu de 491. Les ~350 créations superflues visaient
des cours que Celcat possède déjà : au mieux elles échouent (« Cannot locate
a record using only a partial key »), au pire elles posent un doublon.

POURQUOI CE MODULE EXISTE. La construction du contexte de comparaison — nom
Celcat de chaque groupe, table des salles, codes matière connus, type de
séance — vivait uniquement dans `api/main.py`. Le worker, lui, n'a pas accès
à l'API. La dupliquer aurait garanti qu'elle diverge : c'est déjà arrivé le
08/09/2026 avec le nom de groupe reconstruit depuis le `Group` au lieu de la
séance, qui produisait « BUT MMI  CM » et rendait ZÉRO séance identique sur
une semaine entière. Une seule construction, donc, partagée par l'écran et
par le worker — les deux voient exactement le même monde.

CE MODULE NE FAIT AUCUN RÉSEAU. Il lit l'état applicatif et l'instantané
déposé par le sidecar. C'est ce qui le rend testable sans VPN.
"""

from __future__ import annotations

import re
from typing import Any

from cal_iut.celcat.comparaison import comparer
from cal_iut.celcat.mapping import libelle_groupe_celcat, load_celcat_config, regle_pour

_SEMESTRE_DU_GROUPE = re.compile(r"\bS([1-6])\b")


def semestres_du_planning(state: Any) -> set[str]:
    """Les semestres que porte ce planning : ceux de son groupe (S1/S3/S5 ou
    S2/S4/S6), sinon son semestre unique. Vide si rien ne le dit."""
    from cal_iut.ingestion.pipeline import SEMESTRE_GROUPS

    groupe = getattr(state, "semestre_group", None)
    if groupe in SEMESTRE_GROUPS:
        return set(SEMESTRE_GROUPS[groupe])
    seul = getattr(state, "filter_semestre", None)
    return {str(seul)} if seul else set()


def evenements_du_planning(state: Any, evenements: list[dict]) -> list[dict]:
    """Les évènements Celcat que ce planning a vocation à porter.

    Le relevé contient TOUTE l'année, les six semestres. Un évènement dont
    le groupe Celcat (« BUT MMI S2 TD AB ») est d'un semestre que ce
    planning ne porte pas n'a rien à faire dans la comparaison : il y
    ressortirait « en trop dans Celcat », c'est-à-dire à SUPPRIMER, alors
    qu'il appartient à l'autre semestre (16/11/2026, deux semestres en
    service). Un évènement sans semestre lisible reste, comme avant."""
    portes = semestres_du_planning(state)
    if not portes:
        return list(evenements)
    gardes: list[dict] = []
    for ev in evenements:
        vu = _SEMESTRE_DU_GROUPE.search(str(ev.get("groupe") or "").upper())
        if vu is None or f"S{vu.group(1)}" in portes:
            gardes.append(ev)
    return gardes


def _est_pair(state: Any) -> bool:
    return any(s in {"S2", "S4", "S6"} for s in semestres_du_planning(state))


def decalage_semaines(state: Any) -> int:
    """Indice, dans le calendrier annuel, de la première semaine du planning.

    Les `week` des placements sont RELATIVES au début de leur semestre : 0 pour
    S1/S3/S5 (31/08/2026), 19 pour S2/S4/S6 (1er février 2027). C'est le seul
    endroit où la couche Celcat passe d'une semaine du planning à un indice du
    calendrier (`lundis[semaine + décalage]`)."""
    from cal_iut.calendar.academic import semester_week_offset

    calendrier = getattr(state, "calendar", None)
    portes = semestres_du_planning(state)
    if calendrier is None or not portes:
        return 0
    return max(semester_week_offset(calendrier, s) for s in portes)


def lundi_de_semaine(state: Any, semaine: int):
    """Le lundi de la semaine `semaine` DU PLANNING, ou None hors calendrier."""
    lundis = getattr(getattr(state, "calendar", None), "teaching_mondays", None) or []
    indice = int(semaine) + decalage_semaines(state)
    return lundis[indice] if 0 <= int(semaine) and 0 <= indice < len(lundis) else None


def indice_celcat_de_semaine(state: Any, semaine: int) -> int:
    """Indice `weeks` de Celcat pour une semaine du planning, -1 si inconnue."""
    from cal_iut.celcat.lecture import indice_depuis_lundi
    from cal_iut.celcat.nuit import PREMIERE_SEMAINE_CELCAT

    lundi = lundi_de_semaine(state, semaine)
    if lundi is None:
        return -1
    return indice_depuis_lundi(lundi, premiere_semaine_celcat=PREMIERE_SEMAINE_CELCAT)


def semestre_pair_autorise() -> bool:
    """Interrupteur explicite pour comparer / envoyer S2/S4/S6 à Celcat.

    GARDE-FOU : absent par défaut. Ne le poser qu'avec l'accord écrit de Jules
    (`CAL_IUT_CELCAT_SEMESTRE_PAIR=on`), une fois la comparaison relue à
    blanc : le lever rouvre les écritures (créations, modifications,
    SUPPRESSIONS) dans le vrai Celcat pour le semestre pair."""
    import os

    return os.environ.get("CAL_IUT_CELCAT_SEMESTRE_PAIR", "").strip().lower() in {"on", "1", "true", "oui"}


def comparaison_prise_en_charge(state: Any) -> bool:
    """La comparaison avec Celcat peut-elle lire et envoyer ce planning ?

    S1/S3/S5 : oui (semaine 0 = première de l'année). S2/S4/S6 : les semaines
    sont maintenant converties en indices du calendrier (`decalage_semaines`),
    mais le GARDE-FOU reste : rien n'est comparé ni envoyé tant que
    `semestre_pair_autorise()` n'est pas vrai ET que le calendrier couvre bien
    le début du semestre (un décalage nul pour un semestre pair signale un
    calendrier trop court : `semester_week_offset` retombe alors sur 0 sans
    rien dire, ce qui ouvrait l'ancien garde-fou par erreur)."""
    portes = semestres_du_planning(state)
    if getattr(state, "calendar", None) is None or not portes:
        return True
    decalage = decalage_semaines(state)
    if _est_pair(state):
        return semestre_pair_autorise() and decalage > 0
    return decalage == 0


class ContexteComparaison:
    """Les tables de correspondance nécessaires pour comparer une semaine.

    Assemblées une fois, réutilisables pour toutes les semaines : leur
    construction lit tout le planning, et la refaire par semaine coûterait
    autant de balayages que de semaines.
    """

    __slots__ = (
        "categories_regle", "codes_celcat", "enseignants_celcat", "groupes_celcat", "non_envoyees", "salles_celcat", "types_seance",
    )

    def __init__(
        self,
        *,
        groupes_celcat: dict[str, str],
        salles_celcat: dict[str, str],
        codes_celcat: set[str],
        types_seance: dict[str, str],
        categories_regle: dict[str, str] | None = None,
        non_envoyees: set[str] | None = None,
        enseignants_celcat: dict[str, str] | None = None,
    ) -> None:
        self.groupes_celcat = groupes_celcat
        self.salles_celcat = salles_celcat
        self.codes_celcat = codes_celcat
        self.types_seance = types_seance
        # `session_id -> catégorie Celcat` des séances qui partent sous une
        # règle d'envoi (celcat.yaml::regles_envoi) : dans le périmètre même
        # sans code module, catégorie imposée.
        self.categories_regle = categories_regle or {}
        # Séances visées par une règle mais NON envoyées (interrupteur
        # `CAL_IUT_REGLES_ENVOI` coupé, autre enseignant) : hors périmètre,
        # jamais « absentes de Celcat » à créer.
        self.non_envoyees = non_envoyees or set()
        # `session_id -> code Celcat` de l'enseignant voulu (tâche 19,
        # 09/10/2026) : ce que `staff` doit porter, et rien d'autre.
        self.enseignants_celcat = enseignants_celcat or {}


def placements_eclates(state: Any) -> list[Any]:
    """Les placements du planning, un par groupe pour une séance commune à
    plusieurs groupes (PTUT « TP A, TP B, TP C »).

    MÊME ÉCLATEMENT que `mapping.eclater_par_groupe` (PR 299) : identifiant
    `<id>@<groupe>`, un seul groupe par placement. Sans lui, la comparaison
    et le balayage de nuit raisonnaient sur l'identifiant nu, alors que les
    entrées Celcat portaient `<id>@TP A` : aucun job par TP n'était mis en
    file, et les évènements créés par TP auraient été vus « en trop »."""
    from dataclasses import replace

    from cal_iut.celcat.mapping import SEPARATEUR_GROUPE

    libelle = {g.id: g.label for g in state.groups}
    sortie: list[Any] = []
    for p in state.timetable:
        ids = list(getattr(p, "group_ids", None) or [])
        groupes = [(g, str(libelle.get(g, g)).strip()) for g in ids]
        groupes = [(g, nom) for g, nom in groupes if nom]
        if len(groupes) <= 1:
            sortie.append(p)
            continue
        for g, nom in groupes:
            sortie.append(replace(p, session_id=f"{p.session_id}{SEPARATEUR_GROUPE}{nom}", group_ids=[g]))
    return sortie


def contexte(state: Any) -> ContexteComparaison:
    """Les correspondances cal-iut -> Celcat, depuis l'état applicatif.

    Le nom Celcat d'un groupe s'écrit « BUT MMI S1 CM » : le semestre vient
    de la SÉANCE, pas du `Group` — qui n'a tout simplement pas cet attribut.
    Le construire depuis le groupe donnait « BUT MMI  CM », un nom qui ne
    correspond à rien : la comparaison rendait alors ZÉRO « identique » sur
    une semaine entière, chaque séance ressortant à la fois « absente » et
    « en trop » (constaté en production le 08/09/2026).

    Le TYPE de séance sert à comparer la catégorie d'évènement Celcat —
    signalement de DAN : « les TD sont aléatoirement indiqués en
    TD ou en CM ». Il vient de la séance lui aussi ; le déduire du
    `session_id` marcherait aujourd'hui et casserait au premier identifiant
    nommé autrement.
    """
    cfg = load_celcat_config(state.config_dir)
    libelles = {g.id: g.label for g in state.groups}
    groupes_celcat: dict[str, str] = {}
    types_seance: dict[str, str] = {}
    categories_regle: dict[str, str] = {}
    non_envoyees: set[str] = set()
    enseignants_celcat: dict[str, str] = {}

    from cal_iut.celcat.mapping import SEPARATEUR_GROUPE

    for placement in placements_eclates(state):
        session = state.sessions_by_id.get(placement.session_id.split(SEPARATEUR_GROUPE, 1)[0])
        regle, refus = regle_pour(
            cfg, str(placement.course_code or ""),
            str(getattr(getattr(session, "session_type", None), "value", "") or ""),
            list(placement.teacher_codes or []),
        )
        if regle is not None:
            categories_regle[placement.session_id] = regle.categorie
        elif refus:
            non_envoyees.add(placement.session_id)
        # Le même enseignant que celui que l'écriture enverrait
        # (`mapping.entree_pour_placement`) : le premier, s'il est seul et a
        # un code. Un duo ou un code « 0 » ne part pas — rien à comparer.
        enseignants = [str(t).strip().upper() for t in (placement.teacher_codes or []) if str(t).strip()]
        if len(enseignants) == 1:
            code_ens = str(cfg.enseignants.get(enseignants[0]) or "").strip()
            if code_ens and code_ens != "0":
                enseignants_celcat[placement.session_id] = code_ens
        type_seance = str(
            getattr(getattr(session, "session_type", None), "value", "") or ""
        ).strip()
        if type_seance:
            types_seance[placement.session_id] = type_seance.upper()
        semestre = str(getattr(session, "semestre", "") or "").strip()
        ids = list(getattr(placement, "group_ids", None) or [])
        if not semestre or not ids:
            continue
        label = str(libelles.get(ids[0], ids[0]))
        groupes_celcat[placement.session_id] = f"BUT MMI {semestre} {libelle_groupe_celcat(label)}"

    return ContexteComparaison(
        groupes_celcat=groupes_celcat,
        salles_celcat=cfg.salles,
        codes_celcat=set(cfg.modules),
        types_seance=types_seance,
        categories_regle=categories_regle,
        non_envoyees=non_envoyees,
        enseignants_celcat=enseignants_celcat,
    )


def journal_event_ids(doc: Any) -> dict[str, int]:
    """La table `session_id -> event_id` tenue par `celcat/sync.py`.

    Lue ici plutot que dans `comparaison.py`, qui doit rester une fonction
    des seules donnees qu'on lui passe. Les valeurs y sont des CHAINES
    (`marquer_saisi` les ecrit ainsi) : les convertir au bord evite que
    chaque appelant refasse la meme conversion, et qu'un seul l'oublie.
    """
    brut = doc.get("journal") if isinstance(doc, dict) else None
    if not isinstance(brut, dict):
        return {}
    table: dict[str, int] = {}
    for session_id, ligne in brut.items():
        if not isinstance(ligne, dict):
            continue
        try:
            table[str(session_id)] = int(ligne["event_id"])
        except (KeyError, TypeError, ValueError):
            continue
    return table


def lignes(
    state: Any, *, semaine: int, semaine_celcat: int, evenements: list[dict],
    ctx: ContexteComparaison | None = None,
    journal: dict[str, int] | None = None,
) -> list[dict]:
    """Le verdict séance par séance pour une semaine.

    `journal` fixe l'identite des seances que nous avons deja ecrites, et
    rend l'appariement stable d'un releve a l'autre. Facultatif : sans lui,
    la comparaison retombe sur la ressemblance seule — c'est ce que faisait
    tout le monde avant le 16/09/2026.
    """
    if not comparaison_prise_en_charge(state):
        return []
    c = ctx or contexte(state)
    return comparer(
        placements=placements_eclates(state),
        evenements=evenements_du_planning(state, evenements),
        semaine=semaine,
        semaine_celcat=semaine_celcat,
        groupes_celcat=c.groupes_celcat,
        salles_celcat=c.salles_celcat,
        codes_celcat=c.codes_celcat,
        types_seance=c.types_seance,
        journal=journal,
        categories_regle=c.categories_regle,
        non_envoyees=c.non_envoyees,
        enseignants_celcat=c.enseignants_celcat,
    )


def jobs_depuis_lignes(
    lignes_comparaison: list[dict],
    *,
    semaine: int,
    group_id_pour_nom: Any,
    avec_suppressions: bool = True,
    abandonnes: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Traduit des verdicts en jobs de file — et RIEN pour ce qui concorde.

    C'est ici que « on veut uniquement modifier ce qui ne va pas » devient du
    code : `identique` et `hors_celcat` ne produisent aucun job.

    Un écart devient une MODIFICATION portant l'`event_id` relevé, jamais une
    création : créer poserait un doublon à côté de l'évènement existant, et
    `creer_manquants` n'a aucun garde-fou pour l'empêcher.

    `group_id_pour_nom` est passé par l'appelant plutôt que lu ici : la table
    des identifiants de groupe vit dans `data/config/celcat_groupes.yaml`, et
    la résolution diffère selon qu'on est côté API ou côté worker.

    `avec_suppressions=False` traduit les modifications et les créations sans
    toucher aux « en trop ». Un écart et une absence sont auto-limitants : si
    quelqu'un a déjà corrigé dans Celcat, la comparaison rend « identique » et
    rien ne part. Une suppression, non — un évènement peut ressortir « en
    trop » parce qu'il fait double emploi, ou parce que notre rapprochement
    l'a raté, et les deux sont indiscernables.

    `abandonnes` recueille ce qu'on n'a PAS su traduire, avec sa raison. Ces
    cas tombaient dans un `continue` muet : l'écran annonçait neuf écarts et
    cinq corrections, sans que rien n'explique les quatre autres. Les nommer
    est le minimum — ils ne partiront jamais tant que personne ne les voit.
    """
    jobs: list[dict[str, Any]] = []
    perdus = abandonnes if abandonnes is not None else []

    def _abandonner(ligne: dict, raison: str, explication: str) -> None:
        celcat = ligne.get("celcat") or {}
        perdus.append(
            {
                "statut": str(ligne.get("statut") or ""),
                "session_id": str(ligne.get("session_id") or ""),
                "course_code": str(ligne.get("course_code") or ""),
                "event_id": celcat.get("event_id"),
                "groupe": celcat.get("groupe"),
                "raison": raison,
                "explication": explication,
            }
        )

    for ligne in lignes_comparaison:
        statut = ligne.get("statut")
        if statut in ("identique", "hors_celcat"):
            continue
        session_id = str(ligne.get("session_id") or "")
        celcat = ligne.get("celcat") or {}

        if statut == "ecart":
            if not celcat.get("event_id"):
                # Un écart suppose un évènement en face ; sans identifiant on
                # ne peut ni le modifier, ni le recréer sans risquer un double.
                _abandonner(
                    ligne,
                    "event_id_absent",
                    "l'évènement Celcat n'a pas d'identifiant : rien à modifier, "
                    "et le créer poserait un doublon",
                )
                continue
            jobs.append({
                "action": "update", "session_id": session_id,
                "event_id": int(celcat["event_id"]), "semaine": semaine,
            })
        elif statut == "absente_celcat":
            jobs.append({"action": "create", "session_id": session_id, "semaine": semaine})
        elif statut == "en_trop_celcat":
            if not celcat.get("event_id"):
                _abandonner(
                    ligne,
                    "event_id_absent",
                    "l'évènement Celcat n'a pas d'identifiant : impossible à supprimer",
                )
                continue
            if not avec_suppressions:
                _abandonner(
                    ligne,
                    "suppression_epargnee",
                    "suppression laissée de côté : une suppression ne se rattrape pas",
                )
                continue
            # `group_id` est indispensable : la suppression localise
            # l'évènement par son groupe, un job sans lui resterait en file
            # sans jamais pouvoir être traité.
            gid = group_id_pour_nom(str(celcat.get("groupe") or ""))
            if gid is None:
                nom = str(celcat.get("groupe") or "?")
                _abandonner(
                    ligne,
                    "groupe_inconnu",
                    f"le groupe « {nom} » manque à data/config/celcat_groupes.yaml : "
                    "la suppression ne pourrait pas être localisée",
                )
                continue
            jobs.append({
                "action": "delete",
                "session_id": session_id or f"celcat-{celcat['event_id']}",
                "event_id": int(celcat["event_id"]), "group_id": gid, "semaine": semaine,
            })
    return jobs
