"""Outils MCP d'administration : générations et brouillons.

Réservés au rôle `admin` (le jeton machine, rôle `edit`, n'y a pas accès).
Ils appellent les MÊMES fonctions que l'interface, donc les mêmes contrôles.

Garde-fous propres au MCP :
- aucun outil ne renvoie de nom ni d'e-mail d'enseignant en clair ;
- une action qui change quelque chose (annuler, publier) demande
  `confirm=true`, et la publication exige en plus la phrase exacte
  `PUBLIER <id>` : l'assistant doit la demander à la personne ;
- rien ici n'écrit dans Celcat.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from cal_iut.mcp import journal as mcp_journal
from cal_iut.mcp.auth import get_mcp_principal

_REFUS_ADMIN = "Permissions insuffisantes : ces outils demandent un compte administrateur."
# Champs de l'état d'une génération qui peuvent contenir des noms d'enseignants.
_CHAMPS_NOMINATIFS = ("non_placees", "constats")


def _refus_si_pas_admin() -> dict[str, Any] | None:
    """Hors HTTP (tests) il n'y a pas de principal : ne pas refuser."""
    principal = get_mcp_principal()
    if principal is None:
        return None
    from cal_iut.api.accounts import ROLE_ORDER

    if ROLE_ORDER.get(principal.role, -1) < ROLE_ORDER["admin"]:
        return {"ok": False, "error": _REFUS_ADMIN}
    return None


def _erreur(exc: HTTPException) -> dict[str, Any]:
    return {"ok": False, "error": str(exc.detail)}


def _journaliser(action: str, detail: dict[str, Any]) -> None:
    from datetime import UTC, datetime

    entree: dict[str, Any] = {"ts": datetime.now(UTC).isoformat(), "admin": action, **detail}
    principal = get_mcp_principal()
    if principal is not None and principal.via == "user_key" and principal.email:
        entree["email"] = principal.email
    mcp_journal.append(entree)


def _sans_nominatif(etat: dict[str, Any]) -> dict[str, Any]:
    """Résumé d'une génération : les comptes, pas les listes qui citent des
    enseignants ou des matières précises."""
    resume = {cle: valeur for cle, valeur in etat.items() if cle not in _CHAMPS_NOMINATIFS}
    resultat = etat.get("resultat")
    if isinstance(resultat, dict):
        resume["resultat"] = {
            cle: (len(valeur) if isinstance(valeur, list) else valeur)
            for cle, valeur in resultat.items()
            if cle not in ("seances",)
        }
    return resume


def generation_etat(generation_id: str | None = None) -> dict[str, Any]:
    """Sans id : la liste des générations et celle en cours. Avec id : son état."""
    refus = _refus_si_pas_admin()
    if refus:
        return refus
    from cal_iut.api import generations_routes as g

    try:
        if generation_id:
            return {"ok": True, "generation": _sans_nominatif(g.lire_generation(generation_id))}
        liste = g.lister_generations()
    except HTTPException as exc:
        return _erreur(exc)
    return {
        "ok": True,
        "coeurs_serveur": liste["coeurs"],
        "active": _sans_nominatif(liste["active"]) if liste["active"] else None,
        "generations": liste["generations"],
    }


def generation_verifier(groupe: str) -> dict[str, Any]:
    """Ce qu'il reste à régler avant de générer (« odd » ou « even »)."""
    refus = _refus_si_pas_admin()
    if refus:
        return refus
    from cal_iut.api import generations_routes as g

    try:
        verif = g.a_regler_avant_de_generer(groupe)
    except HTTPException as exc:
        return _erreur(exc)
    return {"ok": True, "verification": verif}


def generation_annuler(generation_id: str, confirm: bool = False) -> dict[str, Any]:
    refus = _refus_si_pas_admin()
    if refus:
        return refus
    if not confirm:
        return {"ok": False, "error": "Annulation non confirmée : demander l'accord de la personne, puis confirm=true."}
    from cal_iut.api import generations_routes as g

    try:
        etat = g.annuler_generation(generation_id)
    except HTTPException as exc:
        return _erreur(exc)
    _journaliser("generation_annuler", {"generation_id": generation_id})
    return {"ok": True, "generation": _sans_nominatif(etat)}


def brouillons_lister() -> dict[str, Any]:
    """Brouillons à relire et semestres en service (sans jeton de partage)."""
    refus = _refus_si_pas_admin()
    if refus:
        return refus
    from cal_iut.api.brouillons import lister

    donnees = lister()
    brouillons = [
        {cle: valeur for cle, valeur in b.items() if cle != "partage"} | {"partage": bool(b.get("partage"))}
        for b in donnees["brouillons"]
    ]
    return {"ok": True, "brouillons": brouillons, "en_service": donnees["en_service"]}


def brouillon_publier(run_id: int, confirm: bool = False, phrase: str | None = None) -> dict[str, Any]:
    """Met un brouillon en service. Deux temps : sans confirmation, explique ce
    qu'il faut demander à la personne ; avec confirm=true ET la phrase exacte
    `PUBLIER <run_id>`, publie. Ne touche pas à Celcat."""
    refus = _refus_si_pas_admin()
    if refus:
        return refus
    attendue = f"PUBLIER {int(run_id)}"
    if not confirm or (phrase or "").strip() != attendue:
        return {
            "ok": False,
            "error": (
                "Publication non confirmée. Montrer le brouillon à la personne, puis lui demander de "
                f"répondre exactement « {attendue} ». Rappel : la publication ne part pas vers Celcat."
            ),
        }
    from cal_iut.api.brouillons import publier_brouillon

    try:
        resultat = publier_brouillon(int(run_id))
    except HTTPException as exc:
        return _erreur(exc)
    _journaliser("brouillon_publier", {"run_id": int(run_id)})
    return {"ok": True, "resultat": resultat}


# ── File de calcul et ouvriers ─────────────────────────────────────────

_PARAMETRES_DEMANDE = (
    "tentatives", "heures", "weeks", "fi_max_week", "spread_weight", "arret_si_complet", "referent_sae_strict",
)


def _qui() -> str:
    principal = get_mcp_principal()
    return (principal.email if principal is not None and principal.email else None) or "mcp"


def generation_lancer(groupe: str, parametres: dict[str, Any] | None = None, confirm: bool = False) -> dict[str, Any]:
    """Pose une demande de calcul dans la file : un ouvrier (un poste avec
    l'image Docker) la prend, calcule, et dépose un BROUILLON. Le serveur ne
    calcule rien. Vérifie d'abord ce qu'il reste à régler."""
    refus = _refus_si_pas_admin()
    if refus:
        return refus
    from cal_iut.api import generations_routes as g
    from cal_iut.generation import travaux

    try:
        verif = g.a_regler_avant_de_generer(groupe)
    except HTTPException as exc:
        return _erreur(exc)
    bloquants = [c["message"] for c in verif.get("constats", []) if c.get("bloquant")]
    if bloquants:
        return {"ok": False, "error": f"{len(bloquants)} point(s) à régler avant de générer.", "a_regler": bloquants[:10]}
    if not any(not w.get("revoque") for w in travaux.lister_workers()):
        return {"ok": False, "error": "Aucun ouvrier de calcul : en créer un (outil worker_creer) et le lancer d'abord."}
    brut = {"semestre_group": groupe, **{k: v for k, v in (parametres or {}).items() if k in _PARAMETRES_DEMANDE}}
    if not confirm:
        return {"ok": False, "error": "Lancement non confirmé : montrer ces réglages à la personne, puis confirm=true.", "demande": brut}
    try:
        demande = travaux.creer_demande(brut, _qui())
    except travaux.TravauxErreur as exc:
        return {"ok": False, "error": str(exc)}
    _journaliser("generation_lancer", {"demande": demande["id"], "parametres": demande["parametres"]})
    return {"ok": True, "demande": demande}


def travaux_etat() -> dict[str, Any]:
    """Demandes de calcul récentes et ouvriers actifs (sans jeton)."""
    refus = _refus_si_pas_admin()
    if refus:
        return refus
    from cal_iut.generation import travaux

    return {"ok": True, "demandes": travaux.lister_demandes()[:10], "workers": travaux.lister_workers()}


def travaux_annuler(demande_id: str, confirm: bool = False) -> dict[str, Any]:
    refus = _refus_si_pas_admin()
    if refus:
        return refus
    if not confirm:
        return {"ok": False, "error": "Annulation non confirmée : demander l'accord de la personne, puis confirm=true."}
    from cal_iut.generation import travaux

    try:
        demande = travaux.annuler_demande(demande_id)
    except travaux.TravauxErreur as exc:
        return {"ok": False, "error": str(exc)}
    _journaliser("travaux_annuler", {"demande": demande_id})
    return {"ok": True, "demande": demande}


def worker_creer(nom: str, url_site: str, confirm: bool = False) -> dict[str, Any]:
    """Crée un ouvrier de calcul et rend la commande Docker à lancer sur le
    poste. Le jeton n'est montré qu'ici, une seule fois : le donner à la
    personne, ne le garder nulle part."""
    refus = _refus_si_pas_admin()
    if refus:
        return refus
    if not confirm:
        return {"ok": False, "error": "Création non confirmée : demander à la personne, puis confirm=true."}
    from cal_iut.generation import travaux

    try:
        worker, jeton = travaux.creer_worker(nom, _qui())
    except travaux.TravauxErreur as exc:
        return {"ok": False, "error": str(exc)}
    _journaliser("worker_creer", {"worker": worker["id"], "nom": worker["nom"]})
    base = url_site.rstrip("/")
    commande = (
        "docker build -t cal-iut-worker -f deploy/worker/Dockerfile "
        "https://github.com/jules-crevoisier/cal-iut.git#main && "
        f"docker run -d --name cal-iut-worker --restart unless-stopped -e CAL_IUT_URL={base} "
        f"-e CAL_IUT_WORKER_TOKEN={jeton} cal-iut-worker"
    )
    return {"ok": True, "worker": worker, "jeton": jeton, "commande_docker": commande}


def worker_revoquer(worker_id: str, confirm: bool = False) -> dict[str, Any]:
    refus = _refus_si_pas_admin()
    if refus:
        return refus
    if not confirm:
        return {"ok": False, "error": "Révocation non confirmée : demander l'accord de la personne, puis confirm=true."}
    from cal_iut.generation import travaux

    if not travaux.revoquer_worker(worker_id):
        return {"ok": False, "error": "Ouvrier introuvable."}
    _journaliser("worker_revoquer", {"worker": worker_id})
    return {"ok": True}


# ── Réglages : l'API d'administration de l'interface, en liste blanche ─

import re  # noqa: E402
from contextvars import ContextVar  # noqa: E402

# L'en-tête Authorization de la requête MCP en cours : l'appel interne le
# rejoue tel quel, donc avec les droits exacts du compte (rôle admin exigé par
# les routes elles-mêmes), jamais avec ceux du serveur.
AUTORISATION: ContextVar[str | None] = ContextVar("mcp_autorisation", default=None)

_CHEMINS_AUTORISES = re.compile(
    r"^/(reglages(/[A-Za-z0-9_.\-]+)*"
    r"|generations/(sae|annulations|regles|periode|plafonds|preferences|journee-etudiants|cours-hors-maquette|verification)(/[A-Za-z0-9_.\-]+)*"
    r")$"
)
_TAILLE_MAX = 60_000


def _sans_mails(valeur: Any) -> Any:
    if isinstance(valeur, dict):
        return {k: _sans_mails(v) for k, v in valeur.items() if "mail" not in str(k).lower()}
    if isinstance(valeur, list):
        return [_sans_mails(v) for v in valeur]
    return valeur


def reglages_api(methode: str, chemin: str, corps: dict[str, Any] | None = None, confirm: bool = False) -> dict[str, Any]:
    """Lit ou modifie les réglages de l'application, comme l'écran « Nouveau
    semestre » et Référence → Réglages (mêmes routes, mêmes contrôles, mêmes
    droits). Liste blanche de chemins : réglages, SAE, annulations, règles,
    période, plafonds, préférences, journée des étudiants, cours hors maquette.
    GET libre ; PUT/POST/DELETE demandent confirm=true. Jamais d'e-mail renvoyé."""
    refus = _refus_si_pas_admin()
    if refus:
        return refus
    methode = (methode or "").upper()
    if methode not in ("GET", "PUT", "POST", "DELETE"):
        return {"ok": False, "error": "Méthode refusée (GET, PUT, POST, DELETE)."}
    if not _CHEMINS_AUTORISES.match(chemin or "") or ".." in chemin:
        return {"ok": False, "error": "Chemin hors de la liste des réglages accessibles par le MCP."}
    if methode != "GET" and not confirm:
        return {
            "ok": False,
            "error": "Modification non confirmée : montrer à la personne ce qui va changer, puis confirm=true.",
            "demande": {"methode": methode, "chemin": chemin, "corps": corps},
        }
    entete = AUTORISATION.get()
    if not entete:
        return {"ok": False, "error": "Appel interne impossible sans en-tête d'authentification."}
    from fastapi.testclient import TestClient

    from cal_iut.api.main import app

    # Sans `with` : pas de lifespan (le gestionnaire de sessions MCP ne se lance qu'une fois).
    client = TestClient(app)
    reponse = client.request(methode, chemin, json=corps if methode != "GET" else None, headers={"Authorization": entete})
    try:
        donnees: Any = _sans_mails(reponse.json())
    except ValueError:
        donnees = reponse.text[:500]
    if methode != "GET" and reponse.status_code < 400:
        _journaliser("reglages_api", {"methode": methode, "chemin": chemin})
    texte_taille = len(str(donnees))
    if texte_taille > _TAILLE_MAX:
        return {"ok": reponse.status_code < 400, "status": reponse.status_code, "tronque": True,
                "apercu": str(donnees)[:_TAILLE_MAX]}
    return {"ok": reponse.status_code < 400, "status": reponse.status_code, "reponse": donnees}
