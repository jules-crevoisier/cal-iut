"""File de demandes de calcul : ouvriers, jetons, prise, reprise, routes."""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from cal_iut.api.main import app
from cal_iut.generation import taches, travaux


@pytest.fixture(autouse=True)
def _etat_isole(tmp_path, monkeypatch):
    monkeypatch.setattr(taches, "STATE_DIR", tmp_path)


def test_should_create_worker_with_hashed_token_and_revoke_it():
    worker, jeton = travaux.creer_worker("PC de Jules", "admin")
    assert jeton.startswith("calw_") and "hash" not in worker
    assert "calw_" not in (travaux._chemin()).read_text()  # seul le hachage est stocké
    assert travaux.worker_depuis_jeton(jeton)["id"] == worker["id"]
    assert travaux.worker_depuis_jeton("calw_faux") is None
    assert travaux.revoquer_worker(worker["id"]) is True
    assert travaux.worker_depuis_jeton(jeton) is None


def test_should_allow_one_active_request_and_hand_it_to_one_worker():
    w1, _ = travaux.creer_worker("a", "admin")
    w2, _ = travaux.creer_worker("b", "admin")
    demande = travaux.creer_demande({"semestre_group": "even", "num_workers": 64}, "admin")
    assert "num_workers" not in demande["parametres"]
    with pytest.raises(travaux.TravauxErreur):
        travaux.creer_demande({"semestre_group": "odd"}, "admin")
    pris = travaux.prendre(w1["id"])
    assert pris["id"] == demande["id"] and pris["statut"] == "prise"
    assert travaux.prendre(w2["id"]) is None
    assert travaux.prendre(w1["id"])["id"] == demande["id"]  # reprise par le même ouvrier
    assert travaux.demande_de_l_ouvrier(w2["id"], demande["id"]) is None


def test_should_requeue_request_when_worker_goes_silent(monkeypatch):
    w1, _ = travaux.creer_worker("a", "admin")
    travaux.creer_demande({"semestre_group": "even"}, "admin")
    travaux.prendre(w1["id"])
    futur = travaux._maintenant() + travaux.DELAI_BATTEMENT + timedelta(minutes=1)
    monkeypatch.setattr(travaux, "_maintenant", lambda: futur)
    assert travaux.lister_demandes()[0]["statut"] == "en_attente"


def test_should_refuse_invalid_parameters():
    with pytest.raises(travaux.TravauxErreur):
        travaux.creer_demande({"semestre_group": "even", "tentatives": 999}, "admin")


def test_should_serve_worker_routes_only_with_worker_token():
    client = TestClient(app)
    assert client.post("/travaux/worker/prendre").status_code == 401
    assert client.post("/travaux/worker/prendre", headers={"Authorization": "Bearer caliut_x"}).status_code == 401
    worker, jeton = travaux.creer_worker("a", "admin")
    entete = {"Authorization": f"Bearer {jeton}"}
    assert client.post("/travaux/worker/prendre", headers=entete).json() == {"demande": None}
    demande = travaux.creer_demande({"semestre_group": "even"}, "admin")
    # Pas de données d'enseignants avant d'avoir une demande confiée.
    assert client.get(f"/travaux/worker/{demande['id']}/dossier", headers=entete).status_code == 403
    assert client.post("/travaux/worker/prendre", headers=entete).json()["demande"]["id"] == demande["id"]
    assert client.get(f"/travaux/worker/{demande['id']}/dossier", headers=entete).status_code == 200
    assert client.post(f"/travaux/worker/{demande['id']}/echec", json={"erreur": "boum"}, headers=entete).status_code == 200
    assert travaux.lister_demandes()[0]["statut"] == "echouee"


def test_should_protect_admin_routes():
    client = TestClient(app)
    assert client.get("/travaux").status_code in (401, 403)
    assert client.post("/travaux/workers", json={"nom": "x"}).status_code in (401, 403)
