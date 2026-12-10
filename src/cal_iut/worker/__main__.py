"""`python -m cal_iut.worker` : boucle de l'ouvrier de calcul.

Variables : `CAL_IUT_URL` (adresse du serveur) et `CAL_IUT_WORKER_TOKEN`
(jeton `calw_…` donné par un administrateur). Le calcul se fait ICI, avec
tous les cœurs de la machine ; seul le résultat repart au serveur, comme
BROUILLON (rien n'entre en service, rien ne part vers Celcat).
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time

import httpx

from cal_iut.generation import poste, taches

journal = logging.getLogger("cal_iut.worker")
INTERVALLE_S = 30
BATTEMENT_S = 60
# `--une-fois` : prendre au plus une demande puis s'arrêter (GitHub Actions).


class Serveur:
    def __init__(self, url: str, jeton: str) -> None:
        self.client = httpx.Client(
            base_url=url.rstrip("/") + "/travaux/worker",
            headers={"Authorization": f"Bearer {jeton}"},
            timeout=httpx.Timeout(120.0, connect=15.0),
        )

    def prendre(self) -> dict | None:
        r = self.client.post("/prendre")
        r.raise_for_status()
        return r.json().get("demande")

    def dossier(self, demande_id: str) -> bytes:
        r = self.client.get(f"/{demande_id}/dossier")
        r.raise_for_status()
        return r.content

    def battement(self, demande_id: str) -> str:
        r = self.client.post(f"/{demande_id}/battement")
        r.raise_for_status()
        return r.json()["statut"]

    def resultat(self, demande_id: str, corps: dict) -> dict:
        r = self.client.post(f"/{demande_id}/resultat", json=corps)
        r.raise_for_status()
        return r.json()

    def echec(self, demande_id: str, erreur: str) -> None:
        self.client.post(f"/{demande_id}/echec", json={"erreur": erreur[:500]})


def _battre(serveur: Serveur, demande_id: str, arret: threading.Event) -> None:
    """Signe de vie toutes les minutes ; une annulation arrête le calcul."""
    while not arret.wait(BATTEMENT_S):
        try:
            if serveur.battement(demande_id) != "prise":
                journal.warning("Demande %s annulée ou reprise : arrêt du calcul.", demande_id)
                actives = [e for e in taches.lister() if e["statut"] in taches.STATUTS_ACTIFS]
                for etat in actives:
                    taches.demander_annulation(etat["id"])
                return
        except httpx.HTTPError as exc:
            journal.warning("Battement sans réponse : %s", exc)


def traiter(serveur: Serveur, demande: dict) -> None:
    demande_id = demande["id"]
    journal.info("Demande %s : %s", demande_id, demande["parametres"])
    arret = threading.Event()
    fil = threading.Thread(target=_battre, args=(serveur, demande_id, arret), daemon=True)
    fil.start()
    try:
        poste.installer(serveur.dossier(demande_id))
        parametres = {**demande["parametres"], "num_workers": taches.coeurs_disponibles()}
        etat = poste.generer(parametres, par="ouvrier")
        if etat["statut"] != "terminee":
            serveur.echec(demande_id, etat.get("erreur") or f"Calcul {etat['statut']}")
            return
        corps = poste.planning_a_envoyer(etat)
        resultat = etat.get("resultat") or {}
        corps["resume"] = {
            cle: (len(v) if isinstance(v, list) else v)
            for cle, v in resultat.items() if cle != "seances"
        }
        corps.pop("origine", None)
        recu = serveur.resultat(demande_id, corps)
        journal.info("Brouillon %s déposé.", recu.get("run_id"))
    except Exception as exc:  # noqa: BLE001 — toute panne est rendue au serveur
        journal.exception("Échec de la demande %s", demande_id)
        try:
            serveur.echec(demande_id, f"{type(exc).__name__}: {exc}")
        except httpx.HTTPError:
            pass
    finally:
        arret.set()


def main() -> int:
    une_fois = "--une-fois" in sys.argv[1:]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    url = os.environ.get("CAL_IUT_URL", "").strip()
    jeton = os.environ.get("CAL_IUT_WORKER_TOKEN", "").strip()
    if not url or not jeton:
        print("Définir CAL_IUT_URL et CAL_IUT_WORKER_TOKEN.", file=sys.stderr)
        return 2
    serveur = Serveur(url, jeton)
    journal.info("Ouvrier prêt (%s cœurs), serveur %s", taches.coeurs_disponibles(), url)
    while True:
        try:
            demande = serveur.prendre()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 401:
                print("Jeton refusé ou révoqué : arrêt.", file=sys.stderr)
                return 1
            journal.warning("Serveur : HTTP %s", exc.response.status_code)
            demande = None
        except httpx.HTTPError as exc:
            journal.warning("Serveur injoignable : %s", exc)
            demande = None
        if demande:
            traiter(serveur, demande)
            if une_fois:
                return 0
            continue
        if une_fois:
            return 0
        time.sleep(INTERVALLE_S)


if __name__ == "__main__":
    raise SystemExit(main())
