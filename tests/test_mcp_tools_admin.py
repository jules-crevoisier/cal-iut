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
