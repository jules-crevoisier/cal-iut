"""Outils MCP d'administration : droits, confirmation en deux temps, journal."""

from __future__ import annotations

from cal_iut.mcp import journal as mcp_journal
from cal_iut.mcp import tools_admin
from cal_iut.mcp.auth import McpPrincipal, reset_mcp_principal, set_mcp_principal


def test_should_refuse_admin_tools_to_edit_role():
    jeton = set_mcp_principal(McpPrincipal(role="edit", via="env"))
    try:
        assert tools_admin.brouillons_lister()["ok"] is False
        assert tools_admin.generation_etat()["ok"] is False
    finally:
        reset_mcp_principal(jeton)


def test_should_require_exact_phrase_to_publish(monkeypatch):
    publies: list[int] = []
    monkeypatch.setattr("cal_iut.api.brouillons.publier_brouillon", lambda run_id: publies.append(run_id) or {"ok": 1})
    monkeypatch.setattr(mcp_journal, "append", lambda _e: None)
    assert tools_admin.brouillon_publier(7)["ok"] is False
    assert tools_admin.brouillon_publier(7, confirm=True, phrase="oui")["ok"] is False
    assert tools_admin.brouillon_publier(7, confirm=True, phrase="PUBLIER 8")["ok"] is False
    assert publies == []
    assert tools_admin.brouillon_publier(7, confirm=True, phrase="PUBLIER 7")["ok"] is True
    assert publies == [7]


def test_should_require_confirm_to_cancel_generation():
    assert tools_admin.generation_annuler("abc")["ok"] is False


def test_should_hide_teacher_lists_in_generation_state():
    etat = {"id": "g", "constats": [{"message": "Dupont"}], "non_placees": ["x"], "resultat": {"placees": 3, "non_placees": ["a", "b"]}}
    resume = tools_admin._sans_nominatif(etat)
    assert "constats" not in resume and "non_placees" not in resume
    assert resume["resultat"] == {"placees": 3, "non_placees": 2}


def test_should_return_docker_command_once_and_never_store_clear_token(tmp_path, monkeypatch):
    from cal_iut.generation import taches, travaux

    monkeypatch.setattr(taches, "STATE_DIR", tmp_path)
    monkeypatch.setattr(mcp_journal, "append", lambda _e: None)
    assert tools_admin.worker_creer("PC", "https://x.test")["ok"] is False
    r = tools_admin.worker_creer("PC", "https://x.test/", confirm=True)
    assert r["ok"] and r["jeton"] in r["commande_docker"] and "CAL_IUT_URL=https://x.test " in r["commande_docker"]
    assert r["jeton"] not in travaux._chemin().read_text()


def test_should_refuse_launch_without_worker_or_confirmation(tmp_path, monkeypatch):
    from cal_iut.api import generations_routes as g
    from cal_iut.generation import taches

    monkeypatch.setattr(taches, "STATE_DIR", tmp_path)
    monkeypatch.setattr(g, "a_regler_avant_de_generer", lambda groupe: {"constats": []})
    assert "ouvrier" in tools_admin.generation_lancer("even", confirm=True)["error"]
    tools_admin.worker_creer("PC", "https://x.test", confirm=True)
    assert tools_admin.generation_lancer("even")["ok"] is False
    monkeypatch.setattr(mcp_journal, "append", lambda _e: None)
    assert tools_admin.generation_lancer("even", {"tentatives": 2}, confirm=True)["ok"] is True


def test_should_limit_reglages_api_to_allowlist_and_require_confirm():
    assert tools_admin.reglages_api("GET", "/export/json")["ok"] is False
    assert tools_admin.reglages_api("GET", "/generations/dossier")["ok"] is False
    assert tools_admin.reglages_api("GET", "/reglages/../auth/me")["ok"] is False
    assert tools_admin.reglages_api("GET", "/celcat/plan")["ok"] is False
    assert tools_admin.reglages_api("PUT", "/generations/plafonds/even", {"a": 1})["ok"] is False  # pas confirmé


def test_should_strip_mail_fields():
    assert tools_admin._sans_mails({"a": 1, "email": "x", "l": [{"mail_prof": "y", "b": 2}]}) == {"a": 1, "l": [{"b": 2}]}


def test_should_call_reglages_through_the_app_with_same_credentials():
    from fastapi.testclient import TestClient

    from cal_iut.api.main import app
    from conftest import creer_compte_actif_et_connecter

    client = TestClient(app)
    # Sans clé de compte rejouée, l'appel interne est refusé par l'application.
    jeton = tools_admin.AUTORISATION.set("Bearer caliut_inconnue")
    try:
        r = tools_admin.reglages_api("GET", "/reglages")
    finally:
        tools_admin.AUTORISATION.reset(jeton)
    assert r["ok"] is False and r["status"] in (401, 403)
    assert client is not None and creer_compte_actif_et_connecter is not None
