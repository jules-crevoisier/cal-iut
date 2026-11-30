"""Calculer sur un poste avec les données de la production, puis déposer le
résultat comme brouillon (30/11/2026, `generation/poste.py`).

Le serveur n'a que deux cœurs : les générations se font sur un poste. Ce
qui doit tenir : l'archive ne sort que ce dont le calcul a besoin (jamais la
base ni la clé de session), l'installation refuse tout chemin inattendu, et
un brouillon calculé sur d'autres données est refusé en entier.
"""

from __future__ import annotations

import io
import json
import zipfile

import pytest
from conftest import creer_compte_actif_et_connecter
from fastapi.testclient import TestClient
from test_brouillons_2026_11_16 import _en_service_en_base, _placements, planning  # noqa: F401

from cal_iut.api import brouillons
from cal_iut.api.main import app
from cal_iut.api.state import get_repo, get_state
from cal_iut.generation import poste
from cal_iut.ingestion.pipeline import run_ingestion

pytestmark = pytest.mark.usefixtures("date_du_jour_figee")


def _etat_de_prod(dossier):
    (dossier / "prive" / "data" / "config").mkdir(parents=True)
    (dossier / "prive" / "data" / "config" / "teacher_contacts.yaml").write_text("vrai: oui\n", encoding="utf-8")
    (dossier / "prive" / ".copie_ok").touch()
    (dossier / "sources" / "mmi-previ" / "even").mkdir(parents=True)
    (dossier / "sources" / "mmi-previ" / "even" / "maquette.json").write_text("[]", encoding="utf-8")
    (dossier / "reglages.json").write_text('{"ajouts": {}}', encoding="utf-8")
    (dossier / "celcat_occupations_externes.json").write_text("{}", encoding="utf-8")
    (dossier / "cal-iut.db").write_bytes(b"base")
    (dossier / ".secret_key").write_bytes(b"secret")
    (dossier / "mail_log.json").write_text("{}", encoding="utf-8")


def test_l_archive_ne_contient_que_ce_que_le_calcul_lit(tmp_path):
    _etat_de_prod(tmp_path)
    with zipfile.ZipFile(io.BytesIO(poste.exporter(tmp_path))) as archive:
        noms = set(archive.namelist())
    assert noms == {
        "manifeste.json",
        "reglages.json",
        "celcat_occupations_externes.json",
        "prive/data/config/teacher_contacts.yaml",
        "sources/mmi-previ/even/maquette.json",
    }


def test_installer_depose_l_etat_et_applique_les_fichiers_prives(tmp_path):
    prod = tmp_path / "prod"
    prod.mkdir()
    _etat_de_prod(prod)
    racine = tmp_path / "poste"
    (racine / "data" / "config").mkdir(parents=True)
    (racine / "data" / "config" / "teacher_contacts.yaml").write_text("anonymise: oui\n", encoding="utf-8")
    # Restes d'une récupération précédente, disparus de la production depuis.
    (racine / "data" / "state" / "sources" / "mmi-previ" / "odd").mkdir(parents=True)
    (racine / "data" / "state" / "sources" / "mmi-previ" / "odd" / "maquette.json").write_text("[]", encoding="utf-8")
    (racine / "data" / "state" / "custom_rooms.json").write_text("{}", encoding="utf-8")
    (racine / "data" / "state" / "cal-iut.db").write_bytes(b"base du poste")

    fait = poste.installer(poste.exporter(prod), racine)

    etat = racine / "data" / "state"
    assert json.loads((etat / "reglages.json").read_text(encoding="utf-8")) == {"ajouts": {}}
    assert (etat / "sources" / "mmi-previ" / "even" / "maquette.json").exists()
    assert not (etat / "sources" / "mmi-previ" / "odd").exists()
    assert not (etat / "custom_rooms.json").exists()
    # La base du poste n'est jamais touchée.
    assert (etat / "cal-iut.db").read_bytes() == b"base du poste"
    assert (racine / "data" / "config" / "teacher_contacts.yaml").read_text(encoding="utf-8") == "vrai: oui\n"
    assert fait["prives_appliques"] == ["data/config/teacher_contacts.yaml"]
    assert fait["fichiers"] == 4


@pytest.mark.parametrize("nom", ["../ailleurs.json", "cal-iut.db", ".secret_key", "prive/../../x", "/etc/passwd", "autre/x.json"])
def test_installer_refuse_un_chemin_inattendu(tmp_path, nom):
    tampon = io.BytesIO()
    with zipfile.ZipFile(tampon, "w") as archive:
        archive.writestr("manifeste.json", "{}")
        archive.writestr(nom, "x")
    with pytest.raises(poste.ArchiveInvalide):
        poste.installer(tampon.getvalue(), tmp_path)
    assert not (tmp_path / "ailleurs.json").exists()


def test_installer_refuse_une_archive_sans_manifeste(tmp_path):
    tampon = io.BytesIO()
    with zipfile.ZipFile(tampon, "w") as archive:
        archive.writestr("reglages.json", "{}")
    with pytest.raises(poste.ArchiveInvalide):
        poste.installer(tampon.getvalue(), tmp_path)


@pytest.fixture
def admin(planning) -> TestClient:  # noqa: F811
    client = TestClient(app)
    creer_compte_actif_et_connecter(client, role="admin")
    return client


def _printemps(nombre: int = 25) -> list[dict[str, object]]:
    return _placements(run_ingestion(get_state().config_dir, semestre_group="even").sessions[:nombre], 3)


def test_le_dossier_ne_sort_que_pour_un_administrateur(planning, monkeypatch, tmp_path):  # noqa: F811
    _etat_de_prod(tmp_path)
    monkeypatch.setattr(poste.taches, "STATE_DIR", tmp_path)
    lecteur = TestClient(app)
    creer_compte_actif_et_connecter(lecteur, role="edit")
    assert lecteur.get("/generations/dossier").status_code == 403
    assert TestClient(app).get("/generations/dossier").status_code == 401

    admin = TestClient(app)
    creer_compte_actif_et_connecter(admin, role="admin")
    reponse = admin.get("/generations/dossier")
    assert reponse.status_code == 200
    assert reponse.headers["cache-control"] == "no-store"
    with zipfile.ZipFile(io.BytesIO(reponse.content)) as archive:
        assert "reglages.json" in archive.namelist()
        assert "cal-iut.db" not in archive.namelist()


def test_importer_cree_un_brouillon_sans_toucher_au_planning_en_service(admin, planning):  # noqa: F811
    avant = _en_service_en_base()
    envoi = _printemps()
    reponse = admin.post("/brouillons/importer", json={"semestre_group": "even", "placements": envoi})
    assert reponse.status_code == 201, reponse.text
    recu = reponse.json()
    assert recu["groupe"] == "even"
    assert recu["placements"] == 25
    assert recu["non_placees"] == recu["seances_du_semestre"] - 25
    assert _en_service_en_base() == avant
    assert recu["run_id"] in [b["run_id"] for b in admin.get("/brouillons").json()["brouillons"]]
    # Il se relit comme un brouillon calculé sur le serveur.
    assert len(brouillons.etat(recu["run_id"]).timetable) == 25


def test_importer_refuse_un_calcul_parti_d_autres_donnees(admin, planning):  # noqa: F811
    envoi = _printemps()
    envoi[0] = {**envoi[0], "session_id": "seance-inconnue"}
    nombre = len(get_repo().brouillons())
    reponse = admin.post("/brouillons/importer", json={"semestre_group": "even", "placements": envoi})
    assert reponse.status_code == 409
    assert "mêmes données" in reponse.json()["detail"]
    assert len(get_repo().brouillons()) == nombre


@pytest.mark.parametrize(
    "defaut",
    [{"day": 7}, {"slot": 9}, {"week": -1}, {"room_id": "salle-inconnue"}, {"course_code": ""}],
)
def test_importer_refuse_un_placement_hors_de_la_grille(admin, planning, defaut):  # noqa: F811
    envoi = _printemps(5)
    envoi[2] = {**envoi[2], **defaut}
    reponse = admin.post("/brouillons/importer", json={"semestre_group": "even", "placements": envoi})
    assert reponse.status_code == 409


def test_importer_refuse_un_doublon_un_envoi_vide_et_un_groupe_inconnu(admin, planning):  # noqa: F811
    envoi = _printemps(5)
    assert admin.post("/brouillons/importer", json={"semestre_group": "even", "placements": envoi + envoi[:1]}).status_code == 409
    assert admin.post("/brouillons/importer", json={"semestre_group": "even", "placements": []}).status_code == 409
    assert admin.post("/brouillons/importer", json={"semestre_group": "hiver", "placements": envoi}).status_code == 409


def test_importer_est_reserve_aux_administrateurs(planning):  # noqa: F811
    client = TestClient(app)
    creer_compte_actif_et_connecter(client, role="edit")
    reponse = client.post("/brouillons/importer", json={"semestre_group": "even", "placements": _printemps(3)})
    assert reponse.status_code == 403


def test_planning_a_envoyer_reprend_le_resultat_de_la_generation(tmp_path, monkeypatch):
    monkeypatch.setattr(poste.taches, "GENERATIONS_DIR", tmp_path)
    dossier = tmp_path / "20261130-220000-abcd"
    dossier.mkdir()
    etat = {"id": dossier.name, "statut": "terminee", "parametres": {"semestre_group": "even"}, "seances_total": 2}
    (dossier / "etat.json").write_text(json.dumps(etat), encoding="utf-8")
    assert poste.derniere_terminee("even") is None  # pas encore de planning
    (dossier / "planning.json").write_text(
        json.dumps({"status": "OPTIMAL", "objective_value": 12, "placements": [{"session_id": "a", "week": 0}]}),
        encoding="utf-8",
    )
    assert poste.derniere_terminee("odd") is None
    corps = poste.planning_a_envoyer(poste.derniere_terminee("even"))
    assert corps["semestre_group"] == "even"
    assert corps["status"] == "OPTIMAL"
    assert corps["placements"] == [{"session_id": "a", "week": 0}]
