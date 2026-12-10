"""File de demandes de calcul et ouvriers (« workers »).

Le serveur de production n'a que deux cœurs : il ne calcule pas les
semestres. Une demande de génération est posée dans une file
(`data/state/travaux.json`) ; un ouvrier, lancé sur n'importe quel poste
(`cal_iut.worker`, image Docker), la prend, télécharge les données, calcule
avec tous les cœurs de son poste et dépose le résultat comme BROUILLON
(`/brouillons/importer`) : rien n'entre en service, rien ne part vers Celcat.

Un ouvrier a son propre jeton `calw_…` (haché, révocable, créé par un
administrateur). Ce jeton ne sert qu'aux routes `/travaux/worker/*`, et le
dossier de données (qui contient des données d'enseignants) ne se télécharge
que pendant qu'une demande lui est confiée.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from cal_iut.celcat.fichiers import ecrire_json
from cal_iut.generation import taches

PREFIXE_JETON = "calw_"
STATUTS_ACTIFS = ("en_attente", "prise")
# Un ouvrier qui ne donne plus signe pendant ce délai perd sa demande, qui
# retourne dans la file (poste éteint, réseau coupé).
DELAI_BATTEMENT = timedelta(minutes=10)
_HISTORIQUE_MAX = 50
_VERROU = threading.RLock()


class TravauxErreur(ValueError):
    pass


def _chemin():
    return taches.STATE_DIR / "travaux.json"


def _maintenant() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _lire() -> dict[str, Any]:
    import json

    try:
        brut = json.loads(_chemin().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        brut = {}
    if not isinstance(brut, dict):
        brut = {}
    brut.setdefault("workers", [])
    brut.setdefault("demandes", [])
    return brut


def _ecrire(donnees: dict[str, Any]) -> None:
    donnees["demandes"] = donnees["demandes"][-_HISTORIQUE_MAX:]
    _chemin().parent.mkdir(parents=True, exist_ok=True)
    ecrire_json(_chemin(), donnees)


def hacher(jeton: str) -> str:
    return hashlib.sha256(jeton.encode("utf-8")).hexdigest()


# ── Ouvriers ───────────────────────────────────────────────────────────


def _public(worker: dict[str, Any]) -> dict[str, Any]:
    return {cle: valeur for cle, valeur in worker.items() if cle != "hash"}


def creer_worker(nom: str, par: str) -> tuple[dict[str, Any], str]:
    """Un ouvrier et son jeton, qui ne sera plus jamais affiché."""
    nom = (nom or "").strip()
    if not 1 <= len(nom) <= 60:
        raise TravauxErreur("Le nom de l'ouvrier doit faire de 1 à 60 caractères.")
    jeton = PREFIXE_JETON + secrets.token_urlsafe(32)
    with _VERROU:
        donnees = _lire()
        if sum(1 for w in donnees["workers"] if not w.get("revoque")) >= 10:
            raise TravauxErreur("10 ouvriers actifs au plus : en révoquer un d'abord.")
        worker = {
            "id": uuid.uuid4().hex[:8], "nom": nom, "hash": hacher(jeton), "cree_par": par,
            "cree_le": _iso(_maintenant()), "dernier_contact": None, "revoque": False,
        }
        donnees["workers"].append(worker)
        _ecrire(donnees)
    return _public(worker), jeton


def lister_workers() -> list[dict[str, Any]]:
    with _VERROU:
        return [_public(w) for w in _lire()["workers"] if not w.get("revoque")]


def revoquer_worker(worker_id: str) -> bool:
    with _VERROU:
        donnees = _lire()
        for w in donnees["workers"]:
            if w["id"] == worker_id and not w.get("revoque"):
                w["revoque"] = True
                for d in donnees["demandes"]:
                    if d.get("worker_id") == worker_id and d["statut"] == "prise":
                        _remettre_en_file(d)
                _ecrire(donnees)
                return True
    return False


def worker_depuis_jeton(jeton: str) -> dict[str, Any] | None:
    if not jeton.startswith(PREFIXE_JETON):
        return None
    empreinte = hacher(jeton)
    with _VERROU:
        donnees = _lire()
        for w in donnees["workers"]:
            if not w.get("revoque") and secrets.compare_digest(w["hash"], empreinte):
                w["dernier_contact"] = _iso(_maintenant())
                _ecrire(donnees)
                return _public(w)
    return None


# ── Demandes ───────────────────────────────────────────────────────────


def _remettre_en_file(demande: dict[str, Any]) -> None:
    demande.update(statut="en_attente", worker_id=None, prise_le=None, battement=None)


def _liberer_les_perdues(donnees: dict[str, Any]) -> bool:
    limite = _maintenant() - DELAI_BATTEMENT
    change = False
    for d in donnees["demandes"]:
        if d["statut"] == "prise" and datetime.fromisoformat(d.get("battement") or d["prise_le"]) < limite:
            _remettre_en_file(d)
            change = True
    return change


def creer_demande(brut: dict[str, Any], par: str) -> dict[str, Any]:
    """Pose une demande. Les réglages sont validés comme pour l'écran ; le
    nombre de cœurs est celui de l'ouvrier, pas celui du serveur."""
    parametres = {cle: valeur for cle, valeur in brut.items() if cle != "num_workers" and valeur is not None}
    try:
        taches.valider_parametres(parametres)
    except ValueError as exc:
        raise TravauxErreur(str(exc)) from exc
    with _VERROU:
        donnees = _lire()
        _liberer_les_perdues(donnees)
        if any(d["statut"] in STATUTS_ACTIFS for d in donnees["demandes"]):
            raise TravauxErreur("Une demande de calcul est déjà en attente ou en cours.")
        demande = {
            "id": uuid.uuid4().hex[:10], "parametres": parametres, "statut": "en_attente",
            "cree_par": par, "cree_le": _iso(_maintenant()), "worker_id": None, "prise_le": None,
            "battement": None, "fin_le": None, "erreur": None, "run_id": None, "resume": None,
        }
        donnees["demandes"].append(demande)
        _ecrire(donnees)
    return demande


def lister_demandes() -> list[dict[str, Any]]:
    with _VERROU:
        donnees = _lire()
        if _liberer_les_perdues(donnees):
            _ecrire(donnees)
        return list(reversed(donnees["demandes"]))


def annuler_demande(demande_id: str) -> dict[str, Any]:
    with _VERROU:
        donnees = _lire()
        for d in donnees["demandes"]:
            if d["id"] == demande_id:
                if d["statut"] not in STATUTS_ACTIFS:
                    raise TravauxErreur("Cette demande est déjà terminée.")
                d.update(statut="annulee", fin_le=_iso(_maintenant()))
                _ecrire(donnees)
                return d
    raise TravauxErreur("Demande introuvable.")


def prendre(worker_id: str) -> dict[str, Any] | None:
    """La demande confiée à cet ouvrier : celle qu'il avait déjà, sinon la
    plus ancienne en attente. None : rien à faire."""
    with _VERROU:
        donnees = _lire()
        _liberer_les_perdues(donnees)
        choisie = next(
            (d for d in donnees["demandes"] if d["statut"] == "prise" and d["worker_id"] == worker_id), None,
        ) or next((d for d in donnees["demandes"] if d["statut"] == "en_attente"), None)
        if choisie is None:
            _ecrire(donnees)
            return None
        maintenant = _iso(_maintenant())
        if choisie["statut"] == "en_attente":
            choisie.update(statut="prise", worker_id=worker_id, prise_le=maintenant)
        choisie["battement"] = maintenant
        _ecrire(donnees)
        return dict(choisie)


def demande_de_l_ouvrier(worker_id: str, demande_id: str) -> dict[str, Any] | None:
    with _VERROU:
        for d in _lire()["demandes"]:
            if d["id"] == demande_id and d["statut"] == "prise" and d["worker_id"] == worker_id:
                return d
    return None


def battement(worker_id: str, demande_id: str) -> str:
    """Rend le statut de la demande : « prise » (continuer) ou « annulee » (s'arrêter)."""
    with _VERROU:
        donnees = _lire()
        for d in donnees["demandes"]:
            if d["id"] == demande_id and d["worker_id"] in (worker_id, None):
                if d["statut"] == "prise":
                    d["battement"] = _iso(_maintenant())
                    _ecrire(donnees)
                return d["statut"]
    return "inconnue"


def conclure(worker_id: str, demande_id: str, *, run_id: int | None, resume: dict | None, erreur: str | None) -> None:
    with _VERROU:
        donnees = _lire()
        for d in donnees["demandes"]:
            if d["id"] == demande_id and d["statut"] == "prise" and d["worker_id"] == worker_id:
                d.update(
                    statut="echouee" if erreur else "terminee", fin_le=_iso(_maintenant()),
                    erreur=(erreur or None) and erreur[:500], run_id=run_id, resume=resume,
                )
                _ecrire(donnees)
                return
    raise TravauxErreur("Cette demande n'est pas (ou plus) confiée à cet ouvrier.")
