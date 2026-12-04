"""Lien de relecture d'un brouillon pour les enseignants (04/12/2026).

Kyllian Bresson veut « un lien à leur passer pour qu'ils voient l'ensemble
du planning + le leur » avant de publier le semestre pair. Le lien ouvre le
brouillon sans compte, en lecture seule et sans donnée privée.
"""

from __future__ import annotations

import pytest
from conftest import creer_compte_actif_et_connecter
from fastapi.testclient import TestClient
from test_brouillons_2026_11_16 import admin, planning  # noqa: F401 — fixtures

from cal_iut.api import relecture
from cal_iut.api.main import _CLES_PRIVEES_PAYLOAD, app

pytestmark = pytest.mark.usefixtures("date_du_jour_figee")


@pytest.fixture(autouse=True)
def partages_isoles(tmp_path, monkeypatch):
    monkeypatch.setattr(relecture, "_chemin", lambda: tmp_path / "relectures.json")


def test_le_lien_montre_le_brouillon_sans_compte_ni_donnee_privee(admin, planning):  # noqa: F811
    _, brouillon = planning
    partage = admin.post(f"/brouillons/{brouillon}/partage")
    assert partage.status_code == 201, partage.text
    jeton = partage.json()["jeton"]
    assert len(jeton) >= 20
    assert admin.get("/brouillons").json()["brouillons"][0]["partage"] == jeton

    visiteur = TestClient(app)
    reponse = visiteur.get(f"/relecture/{jeton}/app-state")

    assert reponse.status_code == 200, reponse.text
    relu = reponse.json()
    assert relu["brouillon"]["run_id"] == brouillon
    assert len(relu["rows"]) == 30
    # Version publique : mêmes clés vidées que pour un lien `?t=`.
    for cle in _CLES_PRIVEES_PAYLOAD:
        assert not relu.get(cle), cle
    complet = admin.get(f"/brouillons/{brouillon}/app-state").json()
    assert complet["teachers"], "le compte admin, lui, garde la version complète"

    placements = visiteur.get(f"/relecture/{jeton}/timetable").json()
    assert len(placements["placements"]) == 30


def test_un_jeton_faux_ou_un_lien_public_ne_donnent_pas_le_brouillon(admin, planning):  # noqa: F811
    _, brouillon = planning
    jeton = admin.post(f"/brouillons/{brouillon}/partage").json()["jeton"]
    visiteur = TestClient(app)

    assert visiteur.get(f"/relecture/{jeton[:-1]}x/app-state").status_code == 404
    assert visiteur.get("/relecture/nimporte/timetable").status_code == 404
    # Le `?t=` des liens publics n'ouvre toujours pas les routes des brouillons.
    assert visiteur.get(f"/brouillons/{brouillon}/app-state?t=x").status_code == 401
    # Et le lien de relecture ne permet aucune écriture.
    assert visiteur.post(f"/relecture/{jeton}/app-state").status_code == 405


def test_seul_un_admin_cree_ou_coupe_le_lien(planning):  # noqa: F811
    _, brouillon = planning
    assert TestClient(app).post(f"/brouillons/{brouillon}/partage").status_code == 401
    editeur = TestClient(app)
    creer_compte_actif_et_connecter(editeur, role="edit")
    assert editeur.post(f"/brouillons/{brouillon}/partage").status_code == 403
    assert editeur.delete(f"/brouillons/{brouillon}/partage").status_code == 403
    assert relecture.partages() == {}


def test_arreter_le_partage_ou_supprimer_le_brouillon_coupe_le_lien(admin, planning):  # noqa: F811
    _, brouillon = planning
    visiteur = TestClient(app)
    jeton = admin.post(f"/brouillons/{brouillon}/partage").json()["jeton"]
    assert visiteur.get(f"/relecture/{jeton}/app-state").status_code == 200

    assert admin.delete(f"/brouillons/{brouillon}/partage").json() == {"arrete": True}
    assert visiteur.get(f"/relecture/{jeton}/app-state").status_code == 404
    assert admin.get("/brouillons").json()["brouillons"][0]["partage"] is None

    # Un nouveau partage tire un autre jeton : l'ancien lien reste coupé.
    nouveau = admin.post(f"/brouillons/{brouillon}/partage").json()["jeton"]
    assert nouveau != jeton
    assert admin.delete(f"/brouillons/{brouillon}").status_code == 200
    assert visiteur.get(f"/relecture/{nouveau}/app-state").status_code == 404
    assert relecture.partages() == {}


def test_partager_un_brouillon_plus_recent_garde_le_meme_lien(admin, planning):  # noqa: F811
    _, brouillon = planning
    jeton = admin.post(f"/brouillons/{brouillon}/partage").json()["jeton"]

    # Le lien d'un groupe de semestres suit le brouillon qu'on partage.
    suivant = relecture.partager(brouillon + 1000, "even", "test")

    assert suivant["jeton"] == jeton
    assert list(relecture.partages()) == [brouillon + 1000]
    assert admin.post("/brouillons/999999/partage").status_code == 404
