"""Job de nuit : pousser les semaines validées + scanner les extras Live."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any

from cal_iut.api.state import get_state
from cal_iut.celcat.ecriture import creer_manquants, resoudre_groupe, resoudre_ids
from cal_iut.celcat.etat import charger, live_actuel
from cal_iut.celcat.extras import enregistrer
from cal_iut.celcat.extras import lister as lister_extras
from cal_iut.celcat.file_attente import (
    cle_job,
    enfiler,
    est_bloque,
    lister,
    marquer_bloque,
    marquer_disparu_detecte,
    marquer_echec,
    repousser_en_fin,
    retirer_traites,
)
from cal_iut.celcat.file_attente import obtenir as obtenir_job
from cal_iut.celcat.formulaire import charger_carte
from cal_iut.celcat.instantane import demander as demander_releve
from cal_iut.celcat.instantane import lire as lire_instantane
from cal_iut.celcat.lecture import (
    EvenementCelcat,
    est_cours,
    est_fantome,
    est_ferie,
    evenement_depuis_rpc,
    indice_depuis_lundi,
)
from cal_iut.celcat.logs import append as journaliser
from cal_iut.celcat.mapping import SEPARATEUR_GROUPE, entrees_pour_state
from cal_iut.celcat.modification import ElementModification, modifier_manquants
from cal_iut.celcat.navigateur import BASE_ENTRAINEMENT
from cal_iut.celcat.ops import correspond_live
from cal_iut.celcat.planification import contexte as contexte_comparaison
from cal_iut.celcat.planification import (
    indice_celcat_de_semaine,
    jobs_depuis_lignes,
    journal_event_ids,
)
from cal_iut.celcat.planification import lignes as lignes_comparaison
from cal_iut.celcat.rpc import masquer_semaine
from cal_iut.celcat.rpc_config import charger_methodes
from cal_iut.celcat.suppression import ElementSuppression, supprimer_manquants
from cal_iut.celcat.sync import marquer_saisi, marquer_supprime

# Même valeur que `scripts/pousser_manquants_celcat.py::PREMIERE_SEMAINE_CELCAT`
# — indice `weeks` 0 = cette semaine ISO. Dupliqué plutôt qu'importé d'un
# script : les scripts ne sont pas un module importable en amont de `src/`.
PREMIERE_SEMAINE_CELCAT = 34

# Le motif d'un job dont la séance n'a AUCUN placement au planning courant.
# Nommé « sans placement », et non « inconnue de la maquette » : les entrées
# se construisent sur `state.timetable`, donc sur les placements. Une séance
# retirée du planning, ou dont l'identifiant a changé à la régénération,
# existe très bien dans la maquette — et l'ancien libellé envoyait la
# chercher là où elle n'a jamais manqué.
SANS_PLACEMENT = "séance sans placement au planning (retirée, ou planning régénéré depuis)"

# Au-delà, une séance dont l'event_id Celcat reste introuvable cycle après
# cycle n'a plus de raison d'aboutir au tour suivant : on arrête de la
# retenter et on le dit (signalement du 28/09/2026 : event_id=1953851,
# 3 015 tentatives ; event_id=1945020, 7 700+ depuis le 11/09).
EVENEMENT_PERDU_TENTATIVES_MAX = 3

# Au-delà, un refus RPC identique sur la même séance n'est plus une panne
# passagère mais un manque de droits sur une ressource d'un autre département
# — rien que nous puissions réparer en retentant (signalement du 28/09/2026,
# WR319D).
REFUS_DROITS_SEUIL = 5

MOTIF_REFUS_DROITS = (
    "Celcat refuse : droits insuffisants sur une ressource d'un autre "
    "département — à saisir à la main"
)


def _event_id(row: dict[str, Any]) -> int | None:
    brut = row.get("event_id")
    if brut in (None, "", 0, "0"):
        return None
    try:
        return int(brut)
    except (TypeError, ValueError):
        return None


def _group_ids_depuis_nom(nom: str) -> list[str]:
    if not nom.strip():
        return []
    state = get_state()
    cible = nom.strip().upper()
    for groupe in state.groups:
        label = str(getattr(groupe, "label", "") or "").strip()
        semestre = str(getattr(groupe, "semestre", "") or "").strip()
        compose = f"BUT MMI {semestre} {label}".strip().upper()
        if cible == compose or (label and label.upper() in cible):
            return [str(groupe.id)]
    return []


def _teacher_codes_depuis_nom(nom: str) -> list[str]:
    if not nom.strip():
        return []
    state = get_state()
    morceaux = nom.strip().upper()
    codes: list[str] = []
    for cours in state.courses:
        for bloc in getattr(cours, "profs", []) or []:
            prof = getattr(bloc, "teacher", None)
            if prof is None:
                continue
            nom_prof = f"{getattr(prof, 'nom', '')} {getattr(prof, 'prenom', '')}".upper()
            code = str(getattr(prof, "code", "") or "")
            if code and (getattr(prof, "nom", "").upper() in morceaux or morceaux in nom_prof):
                if code not in codes:
                    codes.append(code)
    return codes


def _code_depuis_ev(ev: EvenementCelcat) -> str:
    nom = (ev.module_nom or "").strip()
    if nom:
        return nom.split()[0]
    return (ev.module_code or "").strip()


def _evenements_depuis_page(page: Any) -> list[EvenementCelcat]:
    reponses = getattr(page, "reponses", None)
    if not isinstance(reponses, dict):
        return []
    bruts = reponses.get("udlTimetables.load")
    if not isinstance(bruts, list):
        return []
    evenements: list[EvenementCelcat] = []
    for brut in bruts:
        if not isinstance(brut, dict):
            continue
        groupes = brut.get("groups") if isinstance(brut.get("groups"), list) else []
        tete = groupes[0] if groupes and isinstance(groupes[0], dict) else {}
        gid = int(tete["id"]) if tete.get("id") is not None else 0
        gnom = str(tete.get("name") or "")
        evenements.append(evenement_depuis_rpc(brut, group_id=gid, groupe_nom=gnom))
    return evenements


def _a_un_match_caliut(ev: EvenementCelcat) -> bool:
    state = get_state()
    for placement in state.timetable:
        session = state.sessions_by_id.get(placement.session_id)
        if session is None:
            continue
        if correspond_live(session, placement, ev):
            return True
    return False


def _scanner_extras(page: Any, doc: dict[str, Any]) -> None:
    evenements = list(live_actuel())
    vus = {ev.event_id for ev in evenements}
    if page is not None:
        for ev in _evenements_depuis_page(page):
            if ev.event_id not in vus:
                evenements.append(ev)
                vus.add(ev.event_id)

    ignores = doc.get("ignores") if isinstance(doc.get("ignores"), dict) else {}
    existants = {str(x.get("id")): x for x in lister_extras()}

    for ev in evenements:
        if not est_cours(ev) or est_ferie(ev) or est_fantome(ev):
            continue
        extra_id = f"extra-{ev.event_id}"
        if extra_id in ignores or str(ev.event_id) in ignores:
            continue
        deja = existants.get(extra_id)
        if deja and deja.get("statut") in ("ignore", "ajoute"):
            continue
        if _a_un_match_caliut(ev):
            continue
        code = _code_depuis_ev(ev)
        group_ids = _group_ids_depuis_nom(ev.groupe_nom)
        teacher_codes = _teacher_codes_depuis_nom(ev.enseignant)
        semaine = ev.indice_semaine
        enregistrer(
            {
                "id": extra_id,
                "statut": "ouvert",
                "course_code": code,
                "module_nom": ev.module_nom,
                "libelle": ev.module_nom,
                "event_id": ev.event_id,
                "groupe": ev.groupe_nom,
                "group_ids": group_ids,
                "teacher_codes": teacher_codes,
                "jour": ev.jour,
                "heure_debut": ev.heure_debut,
                "heure_fin": ev.heure_fin,
                "salle": ev.salle,
                "enseignant": ev.enseignant,
                "semaine": semaine,
            }
        )


def _masque_pour(entree: Any) -> str:
    """Masque `weeks` (54 caractères, 1×Y) pour une entrée — calcul PUR
    (aucun RPC) : `lundi` -> indice `weeks`. Ne lève jamais : un lundi
    absent ou hors calendrier retombe sur un masque vide, que
    `verifier_avant_envoi` refusera proprement en aval (SemainesNonRestreintes)."""
    try:
        if not str(getattr(entree, "lundi", "") or "").strip():
            return "N" * 54
        from datetime import date

        indice = indice_depuis_lundi(
            date.fromisoformat(entree.lundi), premiere_semaine_celcat=PREMIERE_SEMAINE_CELCAT
        )
        return masquer_semaine(longueur=54, indice=indice)
    except Exception:  # noqa: BLE001
        return "N" * 54


def _evenement_a_disparu(motif: str) -> bool:
    """Ce motif prouve-t-il que l'évènement n'existe PLUS dans Celcat ?

    Deux formulations, toutes deux vues en production le 08/09/2026 :
    la nôtre, quand `localiser_evenement` ne retrouve rien
    (« event_id=1953820 absent des group_ids=[1661972] interrogés »), et
    celle de Celcat lui-même (« L'enregistrement n'existe pas. Il a peut être
    été supprimé par un autre utilisateur. »).

    STRICTEMENT CES DEUX-LÀ. Le journal est la seule protection contre les
    doublons : oublier un `event_id` sur une panne réseau, un délai dépassé
    ou un refus temporaire ferait créer un SECOND évènement à côté de celui
    qui existe toujours. En particulier « une des ressources affectées a été
    supprimée » parle d'une SALLE ou d'un ENSEIGNANT disparu, pas de
    l'évènement — celui-ci est bien là.
    """
    texte = str(motif or "")
    return "absent des group_ids" in texte or "L'enregistrement n'existe pas" in texte


def _est_refus_droits(motif: str) -> bool:
    """Celcat refuse par manque de DROITS sur une ressource d'un autre
    département — ex. « RPC Celcat : 'You need modify access to ALL
    resource timetables…' » (WR319D, 28/09/2026). Rien que nous puissions
    réparer côté cal-iut : c'est une habilitation à demander à la main, pas
    une panne à retenter."""
    return "need modify access to all resource timetables" in str(motif or "").lower()


def _verifier_refus_droits(job: dict[str, Any] | None, session_id: str, motif: str) -> None:
    """Compte les refus « droits insuffisants » sur CE job, et le met en
    quarantaine après `REFUS_DROITS_SEUIL` répétitions IDENTIQUES.

    `marquer_echec` repart déjà à un si le motif change (panne réseau, puis
    refus — deux histoires différentes) : c'est exactement ce qu'il faut
    ici, un même job qui échoue tour à tour pour des raisons différentes ne
    doit pas être bloqué sur un motif qu'il a cessé de rencontrer.
    """
    if job is None or not _est_refus_droits(motif):
        return
    compte = marquer_echec(job, motif)
    if compte < REFUS_DROITS_SEUIL:
        return
    marquer_bloque(job, MOTIF_REFUS_DROITS)
    _bloquer(session_id, MOTIF_REFUS_DROITS)


def _purger_si_session_disparue(
    job: dict[str, Any],
    session_id: str,
    state: Any,
    a_retirer: list[dict[str, Any]],
    bilan: BilanDrainage,
    entrees: dict[str, Any] | None = None,
) -> bool:
    """Purge un job dont la SÉANCE n'existe plus DU TOUT dans la maquette
    (`state.sessions_by_id`) — jamais un job simplement sans PLACEMENT
    courant, qui peut très bien revenir (cf. `SANS_PLACEMENT`, qui couvre les
    deux et ne doit continuer de le faire que pour le premier cas).

    LE GARDE-FOU QUI COMPTE PLUS QUE LA PURGE ELLE-MÊME. Le 07/09/2026, le
    worker a tourné avec un état applicatif VIDE (aucune séance chargée) et a
    écarté 463 jobs comme « séance inconnue de la maquette » — un état vide
    fait paraître TOUTE séance disparue. `state.sessions_by_id` VIDE ne purge
    donc jamais rien, quoi qu'il arrive : c'est la même règle que celle déjà
    écrite pour le relevé Celcat (`executer_job_nuit`, « relevé absent ou
    vide »), appliquée cette fois à la maquette.

    UN SECOND GARDE-FOU, décidé le 28/09/2026 après relecture : un état non
    vide peut quand même être HORS PÉRIMÈTRE pour CE job précis. Le worker
    peut tourner avec un état chargé sur un seul groupe de semestres
    (`semestre_group=odd|even`, cf. `ingestion/pipeline.py`) — bascule prévue
    sur le S2 dans quelques mois. Un état qui ne contient QUE des séances de
    S1/S3/S5 ne prouve RIEN sur une séance de S2 : ce serait la même famille
    de panne que le 07/09/2026, à l'échelle d'un semestre plutôt que de tout
    l'état. On exige donc qu'AU MOINS UNE séance de l'état partage le
    semestre du job — lu dans son `session_id` (deuxième segment,
    ex. « WR501D-S5-TP-8-… » -> « S5 »). Illisible -> on ne purge pas : on ne
    devine jamais un semestre.

    JOURNALISE D'ABORD, retire ENSUITE — décision du lead du 28/09/2026. La
    purge reste ce que l'équipe lisait déjà dans le panneau des blocages
    (`kind="blocked"`, motif `SANS_PLACEMENT`, la même ligne qu'un job
    simplement sans placement) : la faire disparaître en silence de la file
    supprimerait l'information que l'équipe vient justement lire là.

    Rend `True` si le job a été purgé (l'appelant ne doit alors plus le
    traiter comme un ignoré ordinaire).
    """
    if not state.sessions_by_id:
        return False
    # Job d'avant la PR 299 : la séance multi-groupes est désormais portée par
    # une entrée par TP (`<id>@TP A`…). L'identifiant nu ne correspondra plus
    # jamais ; ses évènements par TP ont leurs propres jobs. Le groupe commun
    # n'a jamais existé côté Celcat : rien n'y a été saisi pour ce job.
    if (
        entrees
        and session_id not in entrees
        and any(k.startswith(session_id + SEPARATEUR_GROUPE) for k in entrees)
    ):
        _bloquer(session_id, SANS_PLACEMENT)
        a_retirer.append(job)
        bilan.purges.append((session_id, SANS_PLACEMENT))
        return True
    # Une séance multi-groupes porte son groupe en suffixe (`<id>@TP A`).
    if session_id.split(SEPARATEUR_GROUPE, 1)[0] in state.sessions_by_id:
        return False
    semestre = _semestre_depuis_session_id(session_id)
    if semestre is None:
        return False
    meme_semestre = any(
        str(getattr(s, "semestre", "") or "").strip().upper() == semestre
        for s in state.sessions_by_id.values()
    )
    if not meme_semestre:
        return False
    _bloquer(session_id, SANS_PLACEMENT)
    a_retirer.append(job)
    bilan.purges.append((session_id, SANS_PLACEMENT))
    return True


def _semestre_depuis_session_id(session_id: str) -> str | None:
    """Le semestre porté par un identifiant de séance — ex.
    « WR501D-S5-TP-8-but3-dev-fc-tp-a » -> « S5 » (deuxième segment, tiret
    comme séparateur). Rend `None` si illisible : on ne devine jamais un
    semestre, cf. `_purger_si_session_disparue`."""
    morceaux = str(session_id or "").split("-")
    if len(morceaux) < 2:
        return None
    segment = morceaux[1].strip().upper()
    return segment if re.fullmatch(r"S\d+", segment) else None


def _groupe_couvert_par_releve(nom_groupe: str, groupes_releve: list[str]) -> bool:
    """Le relevé interroge un sous-ensemble de groupes à chaque passage
    (`instantane.enregistrer(..., groupes=[...])`) : l'absence d'un
    évènement n'y prouve rien tant que son GROUPE n'a pas été interrogé."""
    if not nom_groupe:
        return False
    cible = nom_groupe.strip().upper()
    return any(str(g or "").strip().upper() == cible for g in groupes_releve)


def _resoudre_evenement_disparu(
    job: dict[str, Any],
    entree: Any,
    motif: str,
    *,
    state: Any,
    ctx: Any,
    a_retirer: list[dict[str, Any]],
) -> None:
    """Décide du sort d'une modification qui échoue parce que son `event_id`
    ne désigne plus rien dans Celcat — signalement du 28/09/2026
    (event_id=1953851, 3 015 tentatives ; event_id=1945020, 7 700+ depuis
    le 11/09). LE DANGER : créer un doublon à côté d'un évènement qui existe
    toujours ailleurs — c'est l'incident du 08/09/2026.

    Ne décide JAMAIS sur un relevé qui ne prouve rien : il faut un relevé
    PLUS RÉCENT que la disparition constatée, ET qui interroge le groupe de
    cette séance. Sans l'un des deux, le job reste EXACTEMENT tel quel (même
    `event_id`, même statut) — un relevé frais est simplement redemandé, et
    le tour suivant retentera la même modification, ce qui est correct
    puisque rien n'a changé.

    Une fois ces deux conditions réunies : on cherche un évènement
    correspondant avec la MÊME logique d'appariement que la vue de
    comparaison (`celcat/comparaison.py` via `celcat/planification.py`,
    JAMAIS un second matcher réécrit ici). Trouvé -> le journal est réécrit
    sur ce nouvel `event_id`, et une modification normale repart dessus au
    tour suivant. Pas trouvé -> le journal est oublié et une création est
    enfilée, qui passera par TOUS ses propres garde-fous (semaines posées,
    catégorie, masque de semaines).

    Plafonné à `EVENEMENT_PERDU_TENTATIVES_MAX` tentatives : au-delà, la
    séance est bloquée plutôt que retentée indéfiniment — c'est précisément
    la boucle stable du signalement.
    """
    from cal_iut.celcat.planification import comparaison_prise_en_charge

    if not comparaison_prise_en_charge(state):
        # Garde-fou semestre pair : sans comparaison, « pas trouvé » voudrait
        # dire « supprimer le journal et recréer ». Le job reste tel quel.
        return
    session_id = str(job.get("session_id") or "")
    event_id_perdu = job.get("event_id")
    maintenant = datetime.now(UTC).isoformat()

    actuel = obtenir_job(job) or job
    if est_bloque(actuel):
        # Déjà en quarantaine : rien à refaire tant qu'un humain ne l'a pas
        # relancée (le motif n'a par construction pas pu changer, personne
        # ne retente ce job).
        return

    detecte_le = actuel.get("disparu_detecte_le")
    if not detecte_le:
        # Première fois qu'on voit CE job perdre son évènement : on note
        # l'instant et on redemande un relevé, sans rien décider — agir sur
        # un relevé antérieur à la disparition n'apprend rien de nouveau.
        marquer_disparu_detecte(job, detecte_le=maintenant)
        demander_releve()
        return

    releve = lire_instantane()
    if releve.releve_le is None:
        demander_releve()
        return
    try:
        releve_dt = datetime.fromisoformat(releve.releve_le)
        detecte_dt = datetime.fromisoformat(detecte_le)
    except ValueError:
        demander_releve()
        return
    if releve_dt <= detecte_dt:
        # Le relevé n'a pas encore été rafraîchi DEPUIS la disparition
        # constatée : il ne prouve rien de plus que la dernière fois.
        demander_releve()
        return

    nom_groupe = str(ctx.groupes_celcat.get(session_id, "") or "")
    if not _groupe_couvert_par_releve(nom_groupe, releve.groupes):
        demander_releve()
        return

    tentatives = int(actuel.get("tentatives_event_perdu") or 0)
    if tentatives >= EVENEMENT_PERDU_TENTATIVES_MAX:
        motif_bloque = (
            f"évènement Celcat introuvable (event_id={event_id_perdu}) après "
            f"{tentatives} tentative(s) de résolution : à vérifier à la main"
        )
        marquer_bloque(job, motif_bloque)
        _bloquer(session_id, motif_bloque, getattr(entree, "course_code", None))
        return

    # LA MÊME LOGIQUE D'APPARIEMENT QUE LA COMPARAISON, jamais un second
    # matcher. `journal={}` : le journal désigne justement l'event_id PERDU,
    # le repasser referait échouer l'appariement « journal d'abord » pour la
    # même raison — c'est la comparaison à la ressemblance seule qui peut
    # trouver un event_id différent.
    indice_celcat = _indice_pour(entree)
    if indice_celcat is None:
        demander_releve()
        return
    verdicts = lignes_comparaison(
        state,
        semaine=entree.semaine,
        semaine_celcat=indice_celcat,
        evenements=releve.evenements,
        ctx=ctx,
        journal={},
    )
    ligne = next((v for v in verdicts if v.get("session_id") == session_id), None)
    nouvel_event: int | None = None
    if ligne is not None and ligne.get("statut") in ("identique", "ecart"):
        candidat = (ligne.get("celcat") or {}).get("event_id")
        if candidat:
            nouvel_event = int(candidat)

    # RETIRER TOUT DE SUITE, ET NE PAS AJOUTER `job` À `a_retirer`. Un job
    # « create » sans `event_id` a la MÊME clé de fichier (`action`,
    # `session_id`, "") que le job requalifié qu'on résout, s'il était
    # lui-même une création : les deux se nomment identiquement sur disque.
    #
    # Deux pièges, découverts l'un après l'autre en écrivant les tests de ce
    # correctif (28/09/2026) :
    #  1. Retirer seulement via `a_retirer` (traité à la fin de
    #     `_consommer_file`) laisse le fichier existant en place le temps de
    #     l'appel — `enfiler` refuse alors d'écraser un job déjà là et NE
    #     FAIT RIEN. Remède : retirer ICI, avant d'enfiler.
    #  2. Mais AJOUTER quand même `job` à `a_retirer` fait retirer une
    #     SECONDE fois à la fin du cycle — au MÊME chemin de fichier, qui
    #     porte désormais le remplacement fraîchement enfilé. Le
    #     remplacement disparaît alors tout aussi silencieusement.
    # `a_retirer` reste donc étranger à cette fonction : `jobs` (côté
    # appelant) contient encore l'ancien job en mémoire, et sera repoussé en
    # fin de file au pire — jamais perdu, cf. `repousser_en_fin` qui ignore
    # un chemin devenu illisible ou déjà repris par un autre job.
    retirer_traites([job])

    if nouvel_event is not None:
        marquer_saisi(entree, event_id=nouvel_event, group_id=job.get("group_id"))
        enfiler(
            {
                "action": "update",
                "session_id": session_id,
                "event_id": nouvel_event,
                "semaine": job.get("semaine"),
                "tentatives_event_perdu": tentatives + 1,
            }
        )
    else:
        marquer_supprime(session_id)
        enfiler(
            {
                "action": "create",
                "session_id": session_id,
                "semaine": job.get("semaine"),
                "tentatives_event_perdu": tentatives + 1,
            }
        )


def _group_id_celcat_depuis_nom(nom: str) -> int | None:
    """ID Celcat d'un groupe depuis son nom (« BUT MMI S1 CM »).

    Lu dans `data/config/celcat_groupes.yaml`, la même source que l'écriture :
    deviner un identifiant produirait une suppression sur le mauvais groupe,
    ou aucune. Rend None si le nom est inconnu — le job n'est alors pas
    enfilé, plutôt qu'enfilé sans groupe et bloqué à jamais en file.
    """
    from cal_iut.celcat.ecriture import _groupes_connus

    if not nom.strip():
        return None
    connus = _groupes_connus()
    direct = connus.get(nom.strip())
    if direct is not None:
        return int(direct)
    cible = nom.strip().upper()
    for cle, valeur in connus.items():
        if cle.strip().upper() == cible:
            return int(valeur)
    return None


def _indice_pour(entree: Any) -> int | None:
    """Indice `weeks` d'une entrée, ou None si on ne peut pas le calculer.

    Même calcul que `_masque_pour`, rendu séparément : le masque sert à
    ÉCRIRE, l'indice sert à DÉCIDER si l'on écrit. `_masque_pour` retombe
    volontairement sur un masque vide en cas de lundi illisible ; ici il faut
    pouvoir distinguer « semaine 7 » de « je ne sais pas », les deux
    n'appelant pas la même conduite.
    """
    try:
        if not str(getattr(entree, "lundi", "") or "").strip():
            return None
        from datetime import date

        return indice_depuis_lundi(
            date.fromisoformat(entree.lundi), premiere_semaine_celcat=PREMIERE_SEMAINE_CELCAT
        )
    except Exception:  # noqa: BLE001
        return None


def _ecarter_semaines_non_posees(
    jobs: list[dict[str, Any]], entrees: dict[str, Any], bilan: BilanDrainage
) -> list[dict[str, Any]]:
    """Retire les CRÉATIONS visant une semaine que Celcat n'a pas encore
    posée (consigne du 08/09/2026 : « les semaines pas posées dans Celcat il
    faut attendre »).

    Seules les créations sont concernées : un `update` ou un `delete` porte
    un `event_id`, donc l'évènement EXISTE déjà là-bas et la semaine y est
    posée par construction. Différer une correction laisserait une heure
    fausse en ligne — le signalement de RHU cette semaine.

    APPELÉ AVANT LE DÉCOUPAGE PAR `limite`, et c'est essentiel : le cycle
    prend les PREMIERS jobs de la file. Trier après aurait rendu des cycles
    entiers vides dès que des différés occupent la tête de file, chaque
    passage reprenant les mêmes — une file qui cesse de se vider tout en
    ayant l'air de tourner, c'est-à-dire la panne du 07/09/2026 reproduite
    par le remède.
    """
    from cal_iut.celcat import automatisation

    if automatisation.auto_semaines_actif():
        # Aucune semaine n'est « en attente » : la saisie couvre tout.
        return list(jobs)

    from cal_iut.celcat.instantane import lire
    from cal_iut.celcat.semaines_posees import cours_par_semaine, motif_attente, semaines_posees

    attendus: dict[int, int] = {}
    for entree in entrees.values():
        indice = _indice_pour(entree)
        if indice is not None:
            attendus[indice] = attendus.get(indice, 0) + 1

    releve = lire()
    # Les semaines qu'un humain a explicitement autorisées s'ajoutent à celles
    # que le relevé juge posées (28/09/2026) : sans ça, une semaine que
    # l'équipe attend de cal-iut reste bloquée à jamais, puisque c'est
    # justement Celcat qui est vide (cf. `etat._vide`).
    from cal_iut.celcat.etat import charger as _charger_etat

    doc_etat = _charger_etat()
    autorisees = {int(s) for s in (doc_etat.get("semaines_creation_autorisee") or [])}
    posees = semaines_posees(releve.evenements, attendus=attendus) | autorisees
    presents = cours_par_semaine(releve.evenements)
    # Une semaine cochée dans « Envoi par semaine » VAUT autorisation de
    # création (signalement du 07/10/2026) : cocher puis enregistrer, c'est
    # déjà dire « cette semaine-là, vas-y ». Sans ça, les 227 créations de la
    # semaine du 12/10 attendaient un second geste — « Autoriser la création »
    # dans la comparaison — que personne ne connaissait. Les pastilles (n)
    # désignent l'indice solveur n-1, porté par `entree.semaine`.
    cochees = {int(s) - 1 for s in (doc_etat.get("semaines_validees") or [])}

    retenus: list[dict[str, Any]] = []
    for job in jobs:
        if job.get("action") != "create":
            retenus.append(job)
            continue
        entree = entrees.get(str(job.get("session_id") or ""))
        indice = _indice_pour(entree) if entree is not None else None
        # Une entrée inconnue ou sans lundi lisible passe ici sans être
        # différée : son sort est déjà décidé plus bas (« séance inconnue de
        # la maquette »), et l'écarter ici la ferait disparaître des
        # compteurs sans explication.
        if indice is None or indice in posees or getattr(entree, "semaine", None) in cochees:
            retenus.append(job)
            continue
        bilan.semaines_differees.add(int(indice))
        bilan.differes.append(
            (
                str(job.get("session_id") or ""),
                motif_attente(
                    indice, celcat=presents.get(indice, 0), attendu=attendus.get(indice, 0)
                ),
            )
        )
    return retenus


def _cle_ressources(entree: Any) -> tuple:
    """Ce qui détermine les identifiants Celcat d'une séance.

    Même clé que `scripts/pousser_manquants_celcat.py` : deux séances de la
    même matière, dans la même salle, avec le même enseignant et le même
    type se résolvent à l'identique. Le TYPE en fait partie — c'est lui qui
    choisit la catégorie d'évènement, et l'omettre ferait écrire un TD avec
    la catégorie d'un CM.
    """
    return (
        getattr(entree, "code_module", None),
        getattr(entree, "salle", None),
        getattr(entree, "code_enseignant", None),
        getattr(entree, "type_seance_nom", None),
        # Règle d'envoi : la catégorie et le département viennent de la
        # règle, pas du type — deux TD l'un ordinaire, l'autre sous règle, ne
        # se résolvent pas pareil.
        getattr(entree, "regle", ""),
        getattr(entree, "categorie_celcat", ""),
        getattr(entree, "departement", ""),
    )


def _ids_pour(page: Any, entree: Any) -> tuple[dict, str | None]:
    """Résout module/salle/personnel/catégorie/département Celcat via le
    catalogue RPC (`page`). Sur un échec de résolution (catalogue
    indisponible, ressource inconnue), retombe sur `{}` : l'écriture réelle
    (creer_manquants/modifier_manquants) refusera alors proprement via ses
    propres garde-fous plutôt que de faire échouer tout le job de nuit.

    Rend AUSSI la cause de l'échec. Sans elle, l'écriture échouait plus loin
    sur « TD exige event_cat_id pour [TD] — reçu vide » : le symptôme du
    garde-fou, jamais la ressource réellement introuvable — salle ? module ?
    enseignant ? La réponse était dans l'exception, et on la jetait
    (constaté sur 415 échecs le 07/09/2026)."""
    try:
        state = get_state()
        carte = charger_carte(state.config_dir)
        # Règle d'envoi : la catégorie est celle de la règle (« TD0 »,
        # « Projet »), jamais celle du type (« [TD] »).
        categorie = getattr(entree, "categorie_celcat", "") or carte.categorie(entree.type_seance_nom)
        return resoudre_ids(page, entree, categorie=categorie), None
    except Exception as exc:  # noqa: BLE001
        return {}, f"{type(exc).__name__} : {exc}"


def _retirer_si_non_envoyee(
    job: dict[str, Any], session_id: str, entree: Any, a_retirer: list[dict[str, Any]], bilan: Any
) -> bool:
    """« Sans code (voulu) » (30/09/2026) : la séance n'ira JAMAIS dans
    Celcat, par décision. Le job est retiré de la file — le garder le
    ferait réécarter à chaque passage, comme un blocage à corriger — et la
    raison est journalisée à part (`non_envoye`), pas en `blocked`."""
    motif = str(getattr(entree, "non_envoyee", "") or "")
    if not motif:
        return False
    bilan.ignores.append((session_id, motif))
    a_retirer.append(job)
    journaliser(
        kind="non_envoye", session_id=session_id, motif=motif,
        course_code=getattr(entree, "course_code", None), regrouper=True,
    )
    return True


def motif_non_saisissable(entree: Any) -> str:
    """Ce qui empêche d'écrire, dit AVANT d'essayer — et dit en français.

    `resoudre_ids` traduit un champ vide en une recherche vide, et rend
    « RessourceIntrouvable : personnel None » : le nom du champ, jamais la
    raison. Or `mapping.py` la connaît déjà et la range dans
    `entree.bloquants` — « aucun enseignant », « enseignant PTU sans code
    Celcat », « module WR303D sans code Celcat ». Personne ne la lisait côté
    drainage.

    Le 09/09/2026, 14 jobs tournaient donc toutes les 90 secondes, avec pour
    seule explication « personnel None » et sans aucune chance d'aboutir :
    aucun passage ne pouvait inventer l'enseignant qui manque au planning.
    Les nommer les rend réparables ; les retenter les rendait éternels.

    ON NE BLOQUE QUE SUR LES TROIS CHAMPS QUE `resoudre_ids` EXIGE, lus sur
    l'entrée elle-même plutôt que devinés depuis le texte des bloquants.
    Bloquer sur tout `bloquants` non vide aurait aussi arrêté les séances à
    deux intervenants — « Celcat n'en accepte qu'un, à trancher à la main » —
    qui s'écrivent très bien aujourd'hui avec le premier déclaré. Signaler
    n'est pas empêcher.
    """
    # Règle d'envoi : une séance sans matière l'est par décision (WR100BU,
    # PTUT d'un cours sans code) — ce n'est pas un manque.
    sans_module = bool(getattr(entree, "regle", ""))
    manquants = [
        nom
        for nom, valeur in (
            (
                "enseignant",
                "(règle sans enseignant)" if getattr(entree, "sans_enseignant", False)
                else getattr(entree, "code_enseignant", None),
            ),
            ("matière", "(règle sans module)" if sans_module else getattr(entree, "code_module", None)),
            ("salle", getattr(entree, "salle", None)),
        )
        if not valeur
    ]
    if not manquants:
        return ""
    detail = "; ".join(str(b) for b in (getattr(entree, "bloquants", None) or []))
    debut = f"séance non saisissable, {' et '.join(manquants)} manquant(s)"
    return f"{debut} : {detail}" if detail else debut


def motif_groupe_absent(entree: Any) -> str:
    """Le refus à opposer quand aucun `group_id` Celcat ne répond au nom du
    groupe — au lieu d'écrire avec le `0` que rend `_group_id_pour`.

    Le catalogue des groupes ne s'énumère pas (`ETooManyRecords`, comme les
    matières) : il est figé dans `data/config/celcat_groupes.yaml`, relevé
    par balayage de plages d'identifiants. Un groupe qui manque à cette
    table n'a donc AUCUN moyen d'être résolu à la volée.

    Laisser passer le `0` a coûté deux pannes distinctes, toutes deux
    constatées en production le 09/09/2026 :

    - en création, Celcat répondait « Impossible d'enregistrer l'événement,
      une des ressources affectées a été supprimée » — 17 jobs, tous sur
      `BUT MMI S5 TD EF` et `BUT MMI S5 TD GH`, les groupes des BUT3 en
      alternance. Un message qui parle de suppression alors que rien n'a été
      supprimé, et qui a coûté une enquête entière avant de désigner le vrai
      coupable, deux lignes absentes d'un fichier de configuration ;

    - en modification, c'était pire que confus. `localiser_evenement(...,
      group_ids=[0])` ne trouve évidemment rien et lève « absent des
      group_ids » — précisément le motif que `_evenement_a_disparu` lit
      comme « l'évènement n'existe plus là-bas ». Le journal oubliait donc
      l'`event_id` d'un évènement bien vivant, et le passage suivant en
      créait un SECOND à côté. Une table de groupes incomplète fabriquait
      des doublons.

    Nommer la cause coûte un job en échec, visible et réparable en ajoutant
    une ligne. La taire coûtait des doublons.
    """
    nom = str(getattr(entree, "nom_groupe_celcat", "") or "?")
    return (
        f"groupe Celcat introuvable : {nom} — à relever dans "
        "data/config/celcat_groupes.yaml"
    )


def _group_id_pour(page: Any, entree: Any, group_id_connu: object) -> int:
    """Préfère le `group_id` déjà porté par le job (posé par `ops.py` ou par
    le job lui-même) ; sinon résout via le catalogue RPC, sinon 0 (échec
    encaissé en aval, jamais une exception qui arrête le job de nuit)."""
    if group_id_connu not in (None, ""):
        try:
            return int(group_id_connu)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            pass
    try:
        return resoudre_groupe(page, entree.nom_groupe_celcat)
    except Exception:  # noqa: BLE001
        return 0


@dataclass
class BilanDrainage:
    """Ce qu'un passage de drainage a VRAIMENT fait.

    Existe parce que son absence a coûté cher (07/09/2026) : `_consommer_
    file` ne lisait que les succès, et le worker a répété « file d'attente
    drainée » toutes les minutes pendant des jours sans jamais réussir une
    seule écriture. Une panne totale et une file vide produisaient la même
    ligne de journal — la panne n'a été découverte que par trois
    signalements humains (un cours déplacé resté à son ancienne heure, une
    séance annulée toujours affichée, une catégorie fausse).

    `__bool__` rend « il y avait quelque chose à faire », ce que renvoyait
    l'ancien booléen : un appelant qui ne s'intéresse qu'à ça n'a rien à
    changer.
    """

    en_attente: int = 0
    reussis: int = 0
    echecs: list[tuple[str, str]] = field(default_factory=list)
    ignores: list[tuple[str, str]] = field(default_factory=list)
    # Jobs volontairement NON tentés : leur semaine n'est pas encore posée
    # dans Celcat (consigne du 08/09/2026). Ni un échec ni un abandon — ils
    # restent en file. Comptés à part parce que les confondre avec les
    # ignorés ferait lire « 409 jobs perdus » là où il faut lire « 409 jobs
    # qui attendent que l'équipe ouvre les semaines ».
    differes: list[tuple[str, str]] = field(default_factory=list)
    # Les indices `weeks` Celcat concernés par ces différés. Gardés à part
    # pour que le résumé puisse les rendre en une ligne courte au lieu d'une
    # répartition par motif : ces jobs n'appellent aucune action de notre
    # côté, et leur détail noyait tout le reste à chaque cycle.
    semaines_differees: set[int] = field(default_factory=set)
    # Jobs RETIRÉS de la file parce que leur séance n'existe plus DU TOUT
    # dans la maquette (`state.sessions_by_id`), jamais un simple job sans
    # placement courant (28/09/2026 — cf. `_purger_si_session_disparue`).
    # Distincts des ignorés : un ignoré reste en file dans l'attente d'un
    # placement qui revient, un purgé ne reviendra pas — le confondre avec
    # « 40 jobs perdus » masquerait que la file, elle, a bien avancé.
    purges: list[tuple[str, str]] = field(default_factory=list)
    # Rempli quand le BUDGET DE TEMPS du cycle a arrêté le drainage avant la
    # fin de la file. Ni un échec ni un différé : le travail reste à faire et
    # repart au cycle suivant. Nommé plutôt que silencieux — un cycle qui
    # s'arrête sans le dire ressemble exactement à un cycle qui a tout fait.
    interrompu: str = ""

    def __bool__(self) -> bool:
        return self.en_attente > 0

    @staticmethod
    def _par_motif(entrees: list[tuple[str, str]], combien: int = 4) -> str:
        """Répartition par motif, du plus fréquent au plus rare.

        Trois exemples pris dans l'ordre d'arrivée ne disent pas si l'on a
        UN problème massif ou quinze cas isolés — c'est pourtant ce qui
        décide par quoi commencer. Chaque motif garde le nom d'UNE séance
        concernée : un compte sans exemple ne permet pas d'aller regarder
        dans Celcat.
        """
        from collections import Counter

        comptes = Counter(motif for _sid, motif in entrees)
        exemple = {}
        for sid, motif in entrees:
            exemple.setdefault(motif, sid)
        morceaux = [
            f"{n}× {motif} (ex. {exemple[motif]})" for motif, n in comptes.most_common(combien)
        ]
        reste = len(comptes) - len(morceaux)
        if reste > 0:
            morceaux.append(f"et {reste} autre(s) motif(s)")
        return " | ".join(morceaux)

    def resume(self) -> str:
        if not self.en_attente:
            return "file d'attente vide"
        parts = [f"{self.en_attente} job(s)", f"{self.reussis} réussi(s)"]
        if self.echecs:
            parts.append(f"{len(self.echecs)} en échec — {self._par_motif(self.echecs)}")
        if self.ignores:
            parts.append(f"{len(self.ignores)} ignoré(s) — {self._par_motif(self.ignores)}")
        if self.purges:
            parts.append(f"{len(self.purges)} purgé(s) (séance retirée de la maquette)")
        if self.differes:
            # COURT, ET C'EST LE POINT. La répartition par motif occupait la
            # moitié de chaque ligne de journal — quatre-vingts jobs qui
            # attendent que l'équipe pédagogique pose des semaines, répétés
            # toutes les 90 secondes, pour une information qui ne change pas
            # et n'appelle aucune action de notre côté. Elle masquait les
            # échecs, qui sont la seule chose à lire (demande de Jules
            # Crevoisier, 09/09/2026 : « enlever les runs qui sont pour les
            # semaines pas posées, étant donné que l'on s'en fiche »).
            #
            # Les NUMÉROS de semaine restent : eux se lisent d'un coup d'œil
            # et disent exactement ce qu'il reste à ouvrir dans Celcat.
            detail = (
                f" (semaines {', '.join(str(s) for s in sorted(self.semaines_differees))})"
                if self.semaines_differees
                else ""
            )
            parts.append(f"{len(self.differes)} en attente d'une semaine non posée{detail}")
        if self.interrompu:
            parts.append(self.interrompu)
        return " — ".join(parts)


def _qualifier_echec(motif: str) -> str:
    from cal_iut.celcat.automatisation import qualifier_echec

    return qualifier_echec(motif)


def _avec_cause(
    echecs: list[tuple[str, str]], cause: str | None
) -> list[tuple[str, str]]:
    """Rattache la cause d'une résolution d'ids ratée au motif d'échec.

    Sans elle, l'écriture rend « TD exige event_cat_id pour [TD] — reçu
    vide » : le symptôme du garde-fou, jamais la ressource réellement
    introuvable — salle ? module ? enseignant ?"""
    if not cause:
        return list(echecs)
    return [(sid, f"{motif} [ids irrésolus : {cause}]") for sid, motif in echecs]


def _bloquer(session_id: str, motif: str, course_code: str | None = None) -> None:
    """Journalise un job ÉCARTÉ, pour que l'écran puisse le montrer.

    Ces cinq cas — séance disparue de la maquette, enseignant sans code
    Celcat, salle sans équivalent, job sans event_id, suppression refusée —
    n'existaient que dans `docker compose logs`, c'est-à-dire nulle part pour
    qui utilise l'application. Le worker les réécartait toutes les quatre-
    vingt-dix secondes sans que rien ne remonte, et la file paraissait
    simplement ne pas descendre.

    Demande de l'utilisateur, 20/09/2026 : « il faut faire en sorte d'avoir
    des logs sur ce qu'il se passe, exemple : prof non attribué dans Celcat,
    salle non mappée ».

    `regrouper=True` est indispensable : un blocage revient à chaque passage,
    et une ligne par tentative écrirait des milliers d'entrées identiques par
    jour. Une seule ligne, dont le compteur de tentatives dit depuis combien
    de temps ça dure.
    """
    journaliser(
        kind="blocked", session_id=session_id, motif=motif,
        course_code=course_code, regrouper=True,
    )


def _consommer_file(
    page: Any,
    doc: dict[str, Any],
    *,
    base: str,
    production_autorisee: bool,
    limite: int = 0,
    duree_max_s: float = 0.0,
) -> BilanDrainage:
    """Draine `file_attente.lister()` et appelle la primitive RPC adaptée à
    chaque job (create/update/delete). Un job traité (succès OU refus de
    garde-fou) est retiré de la file ; un job en échec RPC/réseau y reste
    pour la prochaine nuit — mais REPOUSSÉ EN FIN DE FILE, jamais laissé en
    tête : le cycle est borné et prend les premiers jobs, si bien qu'un
    échec systématique confisquerait la file (cf. `repousser_en_fin`).

    Rend un `BilanDrainage` : ce qui a échoué compte autant que ce qui a
    réussi, et rester muet sur les échecs revient à les cacher."""
    jobs = lister()
    bilan = BilanDrainage(en_attente=len(jobs))
    if not jobs:
        return bilan
    # Les jobs BLOQUÉS (`marquer_bloque`, cf. `_verifier_refus_droits` et
    # `_resoudre_evenement_disparu`) restent en file — jamais retirés en
    # silence — mais cessent d'être RETENTÉS : ils coûtent sinon une session
    # du compte Celcat partagé à chaque tour pour un motif qui ne changera
    # pas tout seul. Comptés dans `en_attente` (ci-dessus, sur la liste
    # complète) : ils n'ont pas disparu, ils attendent une main humaine.
    jobs = [j for j in jobs if not est_bloque(j)]
    if not jobs:
        return bilan
    state = get_state()
    entrees = entrees_pour_state(state)
    methodes = charger_methodes(Path(state.config_dir))
    ctx = contexte_comparaison(state)
    a_retirer: list[dict[str, Any]] = []

    # D'ABORD écarter ce qui vise une semaine que Celcat n'a pas ouverte,
    # ENSUITE borner le cycle : l'ordre inverse ferait des passages entiers
    # vides dès que des différés occupent la tête de file (cf.
    # `_ecarter_semaines_non_posees`).
    jobs = _ecarter_semaines_non_posees(jobs, entrees, bilan)
    if limite > 0:
        jobs = jobs[:limite]

    # UN CYCLE BORNÉ PAR LE TEMPS, PAS PAR UN COMPTE.
    #
    # Ce qu'il fallait borner a toujours été la DURÉE : le premier drainage
    # réel a tenu 2h11 sur 489 jobs, session du compte Celcat partagé prise
    # du début à la fin. Le plafond de 25 jobs par cycle en était le proxy,
    # calibré sur ces ~16 secondes par job.
    #
    # Ce coût-là n'existe plus. Il venait de trois choses, toutes corrigées
    # depuis : six résolutions RPC par job (mises en cache par cycle le
    # 08/09/2026), le scan des matières (88 chargements d'EDT plus une
    # centaine de balayages de plages à CHAQUE module introuvable) et celui
    # des groupes, tous deux remplacés par des tables relevées le
    # 09/09/2026. Un compte calibré sur l'ancien coût borne aujourd'hui la
    # mauvaise grandeur : il découpe en cinq passages ce qui tient en un,
    # et fait payer cinq fois le VPN, la connexion et la déconnexion.
    #
    # Retour utilisateur, 09/09/2026 : « j'en ai marre du 20 par 20, pourquoi
    # on passe pas tous d'un coup ? ». Réponse : on passe tout, tant que le
    # cycle tient dans son budget. Ce qui dépasse reste en file et repart au
    # cycle suivant — la file est persistante, rien ne se perd.
    debut = monotonic()

    def _budget_epuise() -> bool:
        return duree_max_s > 0 and (monotonic() - debut) >= duree_max_s

    # Résolutions mises en cache LE TEMPS DE CE CYCLE. Chaque job coûtait
    # sinon six appels RPC (groupe, module, salle, personnel, catégorie,
    # département) : sur 504 jobs, trois mille allers-retours pour une
    # poignée de combinaisons distinctes — d'où des cycles interminables
    # (retour utilisateur 08/09/2026 : « cela prend 2321 ans »).
    # `pousser_manquants_celcat.py` le fait depuis toujours ; le worker,
    # jamais.
    #
    # Pas au-delà du cycle : le catalogue Celcat peut changer entre deux
    # passages (salle ajoutée, module renommé), et écrire avec des
    # identifiants périmés serait bien pire que lent.
    cache_ids: dict[tuple, tuple[dict, str | None]] = {}
    cache_groupes: dict[str, int] = {}

    def _ids_cache(entree: Any) -> tuple[dict, str | None]:
        cle = _cle_ressources(entree)
        if cle not in cache_ids:
            cache_ids[cle] = _ids_pour(page, entree)
        return cache_ids[cle]

    def _groupe_cache(entree: Any, group_id_connu: object) -> int:
        if group_id_connu not in (None, ""):
            return _group_id_pour(page, entree, group_id_connu)
        nom = str(getattr(entree, "nom_groupe_celcat", "") or "")
        if nom not in cache_groupes:
            cache_groupes[nom] = _group_id_pour(page, entree, None)
        return cache_groupes[nom]

    # Créations dont le journal connaît déjà l'event_id : ce sont en réalité
    # des modifications, versées plus bas dans le lot d'updates.
    elements_requalifies: list[ElementModification] = []
    jobs_requalifies: dict[str, dict[str, Any]] = {}
    causes_requalifiees: dict[str, str] = {}

    # --- create : un appel par job, comme les scripts existants (ids/masque
    # ne sont pas garantis homogènes entre deux jobs différents). ---------
    for job in jobs:
        if job.get("action") != "create":
            continue
        if _budget_epuise():
            break
        sid_job = str(job.get("session_id") or "")
        entree = entrees.get(sid_job)
        if entree is None:
            # D'ABORD la purge : une séance dont l'identifiant a changé à la
            # régénération, ou qui a été retirée de la maquette, ne reviendra
            # jamais toute seule — la retenter à chaque passage n'apprend
            # rien (signalement du 28/09/2026, 40 jobs de ce genre). Le
            # garde-fou de l'état vide (07/09/2026) vit DANS cette fonction.
            if _purger_si_session_disparue(
                job, sid_job, state, a_retirer, bilan, entrees
            ):
                continue
            # Le job restera en file sans jamais pouvoir être traité : le
            # nommer est le minimum, sans quoi il tourne indéfiniment en
            # silence (c'était le cas avant le 07/09/2026).
            #
            # « SANS PLACEMENT », et non « inconnue de la maquette » :
            # `entrees_pour_state` se construit sur `state.timetable`,
            # c'est-à-dire sur les PLACEMENTS. Une séance retirée du planning
            # — ou dont l'identifiant a changé à la régénération — existe très
            # bien dans la maquette. L'ancien libellé envoyait chercher une
            # séance disparue là où il fallait regarder « À placer »
            # (signalé le 20/09/2026 sur sept séances de WR303D, toutes
            # présentes au planning).
            bilan.ignores.append((sid_job, SANS_PLACEMENT))
            _bloquer(sid_job, SANS_PLACEMENT)
            continue
        if _retirer_si_non_envoyee(job, sid_job, entree, a_retirer, bilan):
            continue
        motif_b = motif_non_saisissable(entree)
        if motif_b:
            # Reste en file : le jour où l'enseignant est affecté au
            # planning, le job repart tout seul. Mais on n'essaie plus.
            bilan.ignores.append((sid_job, motif_b))
            _bloquer(sid_job, motif_b, getattr(entree, "course_code", None))
            continue
        # Le journal est relu ICI, au moment d'écrire — et non pas seulement
        # au moment d'enfiler, comme le fait `ops.py::_executer`. Entre les
        # deux instants, la séance a pu recevoir un event_id (saisie
        # manuelle, réconciliation du journal) : partir quand même sur une
        # création poserait un SECOND événement à côté du premier. L'écart
        # était théorique tant que la file se vidait en quelques secondes ;
        # il ne l'est plus depuis qu'elle a stagné plusieurs jours.
        journal_actuel = doc.get("journal") if isinstance(doc.get("journal"), dict) else {}
        row_connu = journal_actuel.get(sid_job)
        eid_connu = _event_id(row_connu) if isinstance(row_connu, dict) else None

        group_id = _groupe_cache(entree, job.get("group_id"))
        if group_id <= 0:
            # AVANT toute écriture, et avant la requalification en
            # modification : les deux chemins passent par `group_id`.
            motif_g = motif_groupe_absent(entree)
            bilan.echecs.append((sid_job, motif_g))
            journaliser(
                kind="echec", session_id=sid_job, motif=motif_g,
                course_code=getattr(entree, "course_code", None), regrouper=True,
            )
            continue
        ids, cause_ids = _ids_cache(entree)
        masque = _masque_pour(entree)

        if eid_connu:
            # L'évènement EXISTE déjà là-bas : c'est une modification, et elle
            # doit emprunter le chemin des modifications.
            #
            # `creer_manquants(..., event_id=N)` semblait faire l'affaire —
            # `charge_utile` pose bien la clé `event_id`. Mais il RECONSTRUIT
            # l'évènement à partir de rien : `"rooms": [{"room_id": 42}]`,
            # sans `dept_id`, `unique_name`, `name` ni `weeks`. Or
            # `modification.py` documente exactement cette forme comme la
            # cause de « Cannot locate a record using only a partial key » —
            # devenu le motif d'échec DOMINANT en production le 08/09/2026,
            # jusqu'à 25 échecs sur 25 dans un cycle.
            #
            # `modifier_manquants` recharge l'évènement COMPLET depuis Celcat
            # puis n'écrase que les champs qui changent : c'est le remède déjà
            # écrit, il suffisait d'y router ces jobs.
            elements_requalifies.append(
                ElementModification(
                    entree=entree,
                    event_id=int(eid_connu),
                    group_id=group_id,
                    ids=ids,
                    masque=masque,
                )
            )
            jobs_requalifies[sid_job] = job
            if cause_ids is not None:
                causes_requalifiees[sid_job] = cause_ids
            continue

        resultat = creer_manquants(
            page,
            [entree],
            group_id=group_id,
            ids=ids,
            masque=masque,
            methode=methodes.methode_ecriture,
            base=base,
            production_autorisee=production_autorisee,
            event_id=0,
        )
        for sid, eid in resultat.crees:
            marquer_saisi(entree, event_id=eid, group_id=group_id)
            a_retirer.append(job)
            bilan.reussis += 1
            # Journalise l'ECRITURE, pas seulement les refus : sans ça, les
            # compteurs et la vue d'activite restent a zero meme quand tout
            # marche (constate le 07/09/2026).
            journaliser(
                kind="created", session_id=sid, event_id=eid,
                course_code=getattr(entree, "course_code", None),
            )
        # L'écriture est tentée même avec des ids incomplets — c'est le
        # comportement voulu, ses propres garde-fous la refuseront. Mais si
        # elle échoue ALORS QUE la résolution avait déjà échoué, le motif
        # rendu (« event_cat_id reçu vide ») est un symptôme : on lui
        # rattache la cause, sans quoi elle est perdue.
        for sid_e, motif_e in _avec_cause(resultat.echecs, cause_ids):
            bilan.echecs.append((sid_e, motif_e))
            journaliser(
                kind="echec", session_id=sid_e,
                motif=_qualifier_echec(motif_e),
                course_code=getattr(entree, "course_code", None), regrouper=True,
            )
            _verifier_refus_droits(job, sid_e, motif_e)

    # --- update : un seul lot, ElementModification porte déjà ses propres
    # ids/masque/group_id (contrairement à creer_manquants). ---------------
    # Les créations requalifiées rejoignent ce lot : elles portent un
    # event_id, donc elles modifient un évènement existant, et le chemin
    # `localiser_evenement` + `fusionner_deltas` est le seul qui envoie un
    # enregistrement COMPLET — le seul que Celcat accepte.
    elements_m: list[ElementModification] = list(elements_requalifies)
    jobs_m: dict[str, dict[str, Any]] = dict(jobs_requalifies)
    # Cause d'une resolution d'ids ratee, par seance : rattachee au motif
    # d'echec plus bas (le lot d'updates est ecrit en une fois).
    causes_m: dict[str, str] = dict(causes_requalifiees)
    for job in jobs:
        if job.get("action") != "update":
            continue
        sid = str(job.get("session_id") or "")
        entree = entrees.get(sid)
        eid = job.get("event_id")
        if entree is None or eid in (None, ""):
            if entree is None and _purger_si_session_disparue(
                job, sid, state, a_retirer, bilan, entrees
            ):
                continue
            motif_i = (
                SANS_PLACEMENT if entree is None else "aucun event_id dans le job"
            )
            bilan.ignores.append((sid, motif_i))
            _bloquer(sid, motif_i)
            continue
        if _retirer_si_non_envoyee(job, sid, entree, a_retirer, bilan):
            continue
        motif_b = motif_non_saisissable(entree)
        if motif_b:
            bilan.ignores.append((sid, motif_b))
            _bloquer(sid, motif_b, getattr(entree, "course_code", None))
            continue
        ids_m, cause_ids_m = _ids_cache(entree)
        if cause_ids_m is not None:
            causes_m[sid] = cause_ids_m
        group_id = _groupe_cache(entree, job.get("group_id"))
        if group_id <= 0:
            # Sans ce refus, `localiser_evenement(..., group_ids=[0])` lève
            # « absent des group_ids », que `_evenement_a_disparu` prend pour
            # une suppression : l'event_id serait oublié et la séance
            # recréée en double.
            motif_g = motif_groupe_absent(entree)
            bilan.echecs.append((sid, motif_g))
            journaliser(
                kind="echec", session_id=sid, motif=motif_g,
                course_code=getattr(entree, "course_code", None), regrouper=True,
            )
            continue
        elements_m.append(
            ElementModification(
                entree=entree,
                event_id=int(eid),
                group_id=group_id,
                ids=ids_m,
                masque=_masque_pour(entree),
            )
        )
        jobs_m[sid] = job
    if elements_m and not _budget_epuise():
        resultat_m = modifier_manquants(
            page,
            elements_m,
            methode=methodes.methode_ecriture,
            base=base,
            production_autorisee=production_autorisee,
        )
        gid_par_session = {el.entree.session_id: el.group_id for el in elements_m}
        for sid, eid in resultat_m.modifiees:
            job = jobs_m.get(sid)
            if job is None:
                continue
            a_retirer.append(job)
            bilan.reussis += 1
            entree = entrees.get(sid)
            if entree is not None:
                marquer_saisi(entree, event_id=eid, group_id=gid_par_session.get(sid))
            journaliser(
                kind="modified", session_id=sid, event_id=eid,
                course_code=getattr(entree, "course_code", None),
            )
        for sid_e, motif_e in resultat_m.echecs:
            cause = causes_m.get(sid_e)
            motif_complet = f"{motif_e} [ids irrésolus : {cause}]" if cause else motif_e
            bilan.echecs.append((sid_e, motif_complet))
            journaliser(
                kind="echec", session_id=sid_e,
                motif=_qualifier_echec(motif_complet),
                course_code=getattr(entrees.get(sid_e), "course_code", None), regrouper=True,
            )
            job_e = jobs_m.get(sid_e)
            if _evenement_a_disparu(motif_e):
                # L'`event_id` du journal ne désigne plus rien. Le garder tel
                # quel ferait requalifier la création en modification à
                # CHAQUE passage — une boucle parfaitement stable, avec
                # toutes les apparences du travail (huit séances y ont tourné
                # le 08/09/2026 au soir). Mais l'oublier EN AVEUGLE, sans
                # preuve fraîche que l'évènement a vraiment disparu, risque
                # de recréer un doublon à côté d'un évènement toujours vivant
                # (incident du 08/09/2026) : `_resoudre_evenement_disparu`
                # n'agit donc que sur un relevé plus récent que la
                # disparition constatée, et couvrant le groupe de la séance.
                entree_e = entrees.get(sid_e)
                if job_e is not None and entree_e is not None:
                    _resoudre_evenement_disparu(
                        job_e, entree_e, motif_complet, state=state, ctx=ctx, a_retirer=a_retirer
                    )
                else:
                    marquer_supprime(sid_e)
            else:
                _verifier_refus_droits(job_e, sid_e, motif_e)

    # --- delete : group_id vient du job (row.get("group_id")), jamais résolu
    # ici — c'est `ops.py` qui le pose à l'enfilage. ------------------------
    elements_s: list[ElementSuppression] = []
    jobs_s: dict[str, dict[str, Any]] = {}
    for job in jobs:
        if job.get("action") != "delete":
            continue
        sid = str(job.get("session_id") or "")
        eid = job.get("event_id")
        gid = job.get("group_id")
        if eid in (None, "") or gid in (None, ""):
            # Impossible à localiser, donc à supprimer. Le job reste en file,
            # mais il le dit : sauté en silence, il y restait pour toujours
            # sans que personne ne sache pourquoi (10/12/2026, 19 jobs).
            manque = "group_id" if gid in (None, "") else "event_id"
            motif_s = (
                f"suppression impossible, {manque} manquant (event_id={eid}) : "
                "à vérifier dans Celcat"
            )
            bilan.ignores.append((sid, motif_s))
            _bloquer(sid, motif_s)
            continue
        elements_s.append(ElementSuppression(session_id=sid, event_id=int(eid), group_id=int(gid)))
        jobs_s[sid] = job
    if elements_s and not _budget_epuise():
        resultat_s = supprimer_manquants(
            page,
            elements_s,
            methode=methodes.methode_suppression,
            base=base,
            production_autorisee=production_autorisee,
        )
        for sid in resultat_s.supprimees:
            job = jobs_s.get(sid)
            if job is not None:
                a_retirer.append(job)
                bilan.reussis += 1
                journaliser(
                    kind="deleted", session_id=sid,
                    event_id=int(job.get("event_id") or 0) or None,
                )
        for sid, motif in resultat_s.refusees:
            job = jobs_s.get(sid)
            if job is not None:
                a_retirer.append(job)
            # Refus d'un garde-fou : le job SORT de la file (le retenter
            # donnerait le même refus), mais il n'a rien changé dans Celcat
            # — le compter comme réussi masquerait une suppression qui
            # n'aura jamais lieu.
            bilan.ignores.append((sid, f"suppression refusée : {motif}"))
            _bloquer(sid, f"suppression refusée : {motif}")
        # Échec RPC d'une suppression : personne ne le lisait jusqu'ici, si
        # bien qu'une suppression impossible restait en file SANS jamais
        # apparaître au bilan — invisible et immobile, la pire combinaison
        # (trouvé le 08/09/2026 en câblant la rotation).
        for sid, motif in resultat_s.echecs:
            bilan.echecs.append((sid, f"suppression : {motif}"))
            journaliser(kind="echec", session_id=sid, motif=motif, regrouper=True)
            _verifier_refus_droits(jobs_s.get(sid), sid, motif)

    if _budget_epuise():
        restants = len(jobs) - len(a_retirer)
        bilan.interrompu = (
            f"budget de {int(duree_max_s)}s atteint, {max(restants, 0)} job(s) "
            "repoussés au cycle suivant"
        )

    if a_retirer:
        retirer_traites(a_retirer)
    # TOUT ce qui a été examiné sans être retiré repart en fin de file —
    # défini par soustraction plutôt que cas par cas, parce que l'énumération
    # oubliait déjà un cas : « séance sans placement » est classée
    # « ignoré » mais RESTE en file, et squattait donc la tête aussi
    # sûrement qu'un échec (vu dans les journaux du 08/09/2026, avec
    # WR303D-S3-TD-2). Par soustraction, tout nouveau cas de ce genre est
    # couvert d'avance.
    #
    # Les jobs différés n'y sont pas : ils ont été écartés AVANT le
    # découpage, donc ils ne consomment pas le budget du cycle et n'ont pas
    # besoin de bouger.
    retires = {cle_job(j) for j in a_retirer}
    a_repousser = [j for j in jobs if cle_job(j) not in retires]
    if a_repousser:
        repousser_en_fin(a_repousser)

    # Demande de Jules Crevoisier, 25/09/2026 : « une fois que le worker
    # passe pour corriger, on veut qu'en même temps il vérifie tous ces cas à
    # nouveau, comme ça il met à jour en même temps les écarts. » Le relevé
    # Celcat n'est sinon repris que toutes les deux heures, ou sur un clic
    # (`instantane.py`) : sans cette demande, les écarts affichés restent
    # ceux d'AVANT cette passe jusqu'à l'une ou l'autre. Seulement si quelque
    # chose a RÉELLEMENT été écrit — une passe qui n'a rien réussi ne change
    # rien dans Celcat, un relevé n'y apprendrait donc rien de neuf.
    if bilan.reussis > 0:
        _demander_releve_apres_drainage()

    return bilan


def _demander_releve_apres_drainage() -> None:
    """Pose le drapeau lu par `celcat_instantane.py` au tour suivant du
    sidecar (`nuit-quotidienne.sh` l'appelle juste après le drainage, dans la
    MÊME itération de boucle) — jamais un ordre immédiat, cf. la docstring de
    `instantane.demander`.

    Ne lève jamais : ne pas réussir à poser le drapeau ne doit pas faire
    échouer un drainage qui, lui, a réussi. Un relevé simplement manqué se
    rattrapera à la cadence normale (deux heures, ou un clic)."""
    try:
        from cal_iut.celcat.instantane import demander

        demander()
    except OSError:
        pass


def drainer_file_immediate(
    page: Any,
    *,
    base: str = BASE_ENTRAINEMENT,
    production_autorisee: bool = False,
    limite: int = 0,
    duree_max_s: float = 0.0,
) -> BilanDrainage:
    """Consomme la file d'attente (create/update/delete) TOUT DE SUITE —
    jamais le balayage par semaine ni le marquage `semaines_lancees`,
    réservés au vrai job de nuit (`executer_job_nuit`). Retour utilisateur
    07/09/2026 : « sur les update on veut tenter en temps réel, pas la
    nuit » — un déplacement de séance déjà placée (`ops.py::_executer`,
    action « update ») s'enfile immédiatement dans la file ; c'est CETTE
    fonction, appelée par le worker à un rythme rapide (cf.
    `deploy/celcat-sidecar/nuit-quotidienne.sh`), qui la vide en quelques
    secondes plutôt qu'à la prochaine bascule de jour.

    Rend un `BilanDrainage`, vrai au sens booléen s'il y avait des jobs en
    attente (donc si la connexion Live valait le coût) — l'appelant qui ne
    veut que cette information n'a rien à changer, celui qui journalise
    dispose enfin du détail des échecs."""
    doc = charger()
    if not doc.get("saisie_active"):
        return BilanDrainage()
    if not lister():
        return BilanDrainage()
    return _consommer_file(
        page,
        doc,
        base=base,
        production_autorisee=production_autorisee,
        limite=limite,
        duree_max_s=duree_max_s,
    )


def executer_job_nuit(
    page: Any = None, *, base: str = BASE_ENTRAINEMENT, production_autorisee: bool = False
) -> None:
    from cal_iut.celcat.etat import sauver, semaines_celcat_passees

    doc = charger()
    if not doc.get("saisie_active"):
        return

    # PASTILLES -> INDICES, une seule fois, ici.
    #
    # Tout l'état persisté et tout l'écran parlent en PASTILLES 1..30 : la
    # liste de `AdminCelcatView` est `Array.from({length: 30}, (_, i) => i+1)`,
    # `_semaines_celcat_completes` rend `[n for n in 1..30 if (n-1) not in
    # indices]`, et `semaines_celcat_passees` est documentée « Chips 1..30 ».
    # La pastille n désigne l'INDICE n-1 du planning.
    #
    # Ici, en revanche, la valeur sert d'indice : `lundis[semaine]` et
    # `lignes_comparaison(semaine=...)`, comparé à `placement.week` qui est
    # un indice 0-basé. Consommer la pastille telle quelle balayait donc la
    # semaine SUIVANT celle qu'on avait validée — et rendait l'indice 0
    # (semaine du 31/08/2026) inatteignable, la plus petite pastille valant
    # 1. C'est ce qui laissait WRA507D-S5-TD-2 « absente de Celcat » sans
    # qu'aucun passage ne puisse la créer (signalé le 09/09/2026 :
    # « pourquoi on peut pas la régler, cela ? »).
    #
    # Le fichier d'état garde ses pastilles : les réécrire en indices
    # réinterpréterait en silence ce qui est déjà enregistré en production.
    validees = {int(s) - 1 for s in (doc.get("semaines_validees") or [])}
    deja_lancees = {int(s) - 1 for s in (doc.get("semaines_lancees") or [])}
    passees = {int(n) - 1 for n in semaines_celcat_passees()}
    semaines = validees - deja_lancees - passees
    state = get_state()
    from cal_iut.celcat import automatisation

    if automatisation.auto_semaines_actif():
        # Saisie automatique (09/12/2026) : toutes les semaines du planning
        # non passées, chaque nuit, sans pastille ni verrou « lancée ».
        semaines = automatisation.semaines_a_balayer(state, passees)
    from cal_iut.celcat.planification import comparaison_prise_en_charge

    if not comparaison_prise_en_charge(state):
        # Semestre pair : ni balayage ni semaine marquée « lancée » tant que
        # la comparaison ne sait pas le lire (16/11/2026).
        journaliser(
            kind="echec",
            session_id="(balayage)",
            motif="semestre pair : la comparaison avec Celcat n'est pas encore prise en charge, rien n'est enfilé",
            regrouper=True,
        )
        semaines = set()
    journal = doc.get("journal") if isinstance(doc.get("journal"), dict) else {}

    # LE BALAYAGE PASSE PAR LA COMPARAISON, jamais par le seul journal.
    #
    # Il enfilait une CRÉATION pour chaque séance dont le journal ignorait
    # l'event_id, sans regarder ce que Celcat contient : 409 créations pour
    # les semaines 1 à 3, quand 60 séances seulement y manquaient (mesuré le
    # 08/09/2026). Les ~350 autres visaient des cours déjà présents — au
    # mieux elles échouent, au pire elles posent un doublon.
    #
    # Demande de l'utilisateur, le même jour : « on veut uniquement modifier
    # ce qui ne va pas », puis « il faut bien fix cela pour les prochaines
    # saisies ». C'est ici que ça se joue : sans ce changement, valider la
    # semaine 4 relancerait les 350 créations aveugles.
    semaines_faites: set[int] = set()
    if semaines:
        releve = lire_instantane()
        if releve.releve_le is None or not releve.evenements:
            # Sans relevé — ou avec un relevé VIDE, qui dit la même chose en
            # ayant l'air de dire autre chose — TOUTES les séances paraissent
            # absentes de Celcat : le balayage créerait un doublon de tout le
            # planning. On n'enfile rien.
            #
            # Et surtout ON NE MARQUE PAS la semaine « lancée » : elle
            # sortirait du balayage pour toujours sans jamais être partie.
            # C'est exactement ce qui est arrivé aux semaines 1, 2 et 3,
            # marquées lancées alors que l'état applicatif du sidecar était
            # vide et qu'aucun job n'avait pu être enfilé.
            journaliser(
                kind="echec",
                session_id="(balayage)",
                motif=(
                    "relevé Celcat absent ou vide : balayage reporté, rien n'est enfilé"
                ),
                regrouper=True,
            )
        else:
            ctx = contexte_comparaison(state)
            for semaine in sorted(semaines):
                # Semaine du PLANNING -> indice Celcat (décalage du semestre).
                indice = indice_celcat_de_semaine(state, semaine)
                if indice < 0:
                    continue
                for job in jobs_depuis_lignes(
                    lignes_comparaison(
                        state,
                        semaine=semaine,
                        semaine_celcat=indice,
                        evenements=releve.evenements,
                        ctx=ctx,
                        journal=journal_event_ids(doc),
                    ),
                    semaine=semaine,
                    group_id_pour_nom=_group_id_celcat_depuis_nom,
                ):
                    enfiler(job)
                semaines_faites.add(semaine)

    _scanner_extras(page, doc)

    if page is not None:
        _consommer_file(page, doc, base=base, production_autorisee=production_autorisee)

    from cal_iut.celcat.etat import verrou

    # Relu et réécrit sous le verrou inter-processus (P1-14) : le backend
    # peut modifier ce même fichier au même instant.
    with verrou():
        doc = charger()
        lancees = {int(s) - 1 for s in (doc.get("semaines_lancees") or [])}
        # Seules les semaines RÉELLEMENT balayées sont marquées. Marquer une
        # semaine qu'on n'a pas pu traiter (relevé absent, semaine hors
        # calendrier) la retirerait du balayage définitivement : elle ne
        # partirait jamais, en silence. C'est la panne des semaines 1, 2 et 3,
        # marquées « lancées » sans qu'un seul job ne parte (07/09/2026).
        # Retour en pastilles pour l'écran, qui lit ce champ tel quel.
        doc["semaines_lancees"] = sorted({s + 1 for s in (lancees | semaines_faites)})
        doc["dernier_job"] = {"lance_le": datetime.now(UTC).isoformat()}
        sauver(doc)
