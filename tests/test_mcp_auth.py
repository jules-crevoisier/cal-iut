"""Auth HTTP du MCP Streamable (`POST /mcp`) — jeton dédié, pas le cookie admin.

Règle verrouillée : un Bearer (clé user ou `CAL_IUT_MCP_TOKEN` d'env) est le
SEUL moyen d'authentifier le MCP. Un cookie de session ne suffit jamais.
Sans Bearer valide → 401 (les clés user suffisent, plus de 503 « token env
absent »). Le login site et `GET /app-state` restent inchangés.

Le jeton MCP n'est PAS posé en autouse (cf. `tests/conftest.py`) : chaque
test déclare lui-même s'il en a un.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from cal_iut.api.main import app
from cal_iut.api.state import get_state
from conftest import creer_compte_actif_et_connecter

_ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
_INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"},
    },
}
_TOKEN = "test-mcp-token-not-for-prod"


def _post_mcp(client: TestClient, extra_headers: dict[str, str] | None = None):
    headers = dict(_ACCEPT)
    if extra_headers:
        headers.update(extra_headers)
    return client.post("/mcp", json=_INIT, headers=headers)


def test_should_return_401_when_mcp_token_env_is_unset(monkeypatch):
    monkeypatch.delenv("CAL_IUT_MCP_TOKEN", raising=False)
    client = TestClient(app)
    reponse = _post_mcp(client, {"Authorization": f"Bearer {_TOKEN}"})
    assert reponse.status_code == 401


def test_should_return_401_when_mcp_token_env_is_empty(monkeypatch):
    monkeypatch.setenv("CAL_IUT_MCP_TOKEN", "")
    client = TestClient(app)
    reponse = _post_mcp(client, {"Authorization": "Bearer anything"})
    assert reponse.status_code == 401


def test_should_still_accept_site_login_when_mcp_token_env_is_unset(monkeypatch, db_isole):
    # Ancien login au mot de passe partagé remplacé par un vrai compte
    # (cutover comptes utilisateurs, 31/08/2026) — `db_isole` évite
    # d'écrire ce compte de test dans la vraie `data/state/cal-iut.db`.
    monkeypatch.delenv("CAL_IUT_MCP_TOKEN", raising=False)
    client = TestClient(app)
    creer_compte_actif_et_connecter(client)


def test_should_keep_app_state_reachable_when_mcp_token_env_is_unset(monkeypatch, db_isole):
    # `state.timetable` est un singleton global partagé par TOUT le
    # processus pytest — sans le vider explicitement ici, ce test dépend de
    # ce qu'un test complètement différent, exécuté avant lui dans la suite
    # complète, a laissé dedans (potentiellement des objets qui ne
    # ressemblent pas du tout à une vraie séance, cf. `_build_app_context`
    # dans `api/main.py` qui suppose `p.session_id` sur chaque entrée). Un
    # `timetable` vide donne un 404 propre, ce que ce test accepte déjà
    # (seuls 401/503 sont exclus) — le rendre déterministe évite un
    # `AttributeError` aléatoire selon l'ordre d'exécution de la suite.
    etat = get_state()
    ancien_timetable = etat.timetable
    etat.timetable = []
    try:
        monkeypatch.delenv("CAL_IUT_MCP_TOKEN", raising=False)
        client = TestClient(app)
        creer_compte_actif_et_connecter(client)
        reponse = client.get("/app-state")
        assert reponse.status_code != 401
        assert reponse.status_code != 503
    finally:
        etat.timetable = ancien_timetable


def test_should_return_401_when_bearer_is_missing_even_if_admin_cookie_is_valid(monkeypatch, db_isole):
    monkeypatch.setenv("CAL_IUT_MCP_TOKEN", _TOKEN)
    client = TestClient(app)
    creer_compte_actif_et_connecter(client, role="admin")
    reponse = _post_mcp(client)
    assert reponse.status_code == 401


def test_should_return_401_when_bearer_is_malformed_even_if_admin_cookie_is_valid(monkeypatch, db_isole):
    monkeypatch.setenv("CAL_IUT_MCP_TOKEN", _TOKEN)
    client = TestClient(app)
    creer_compte_actif_et_connecter(client, role="admin")
    reponse = _post_mcp(client, {"Authorization": f"Token {_TOKEN}"})
    assert reponse.status_code == 401


def test_should_return_401_when_bearer_token_is_wrong_even_if_admin_cookie_is_valid(monkeypatch, db_isole):
    monkeypatch.setenv("CAL_IUT_MCP_TOKEN", _TOKEN)
    client = TestClient(app)
    creer_compte_actif_et_connecter(client, role="admin")
    reponse = _post_mcp(client, {"Authorization": "Bearer wrong-token"})
    assert reponse.status_code == 401


def test_should_accept_mcp_when_bearer_matches_configured_token(monkeypatch):
    monkeypatch.setenv("CAL_IUT_MCP_TOKEN", _TOKEN)
    client = TestClient(app)
    reponse = _post_mcp(client, {"Authorization": f"Bearer {_TOKEN}"})
    assert reponse.status_code == 200


def test_should_serve_public_install_page_without_secret_and_in_https():
    client = TestClient(app)
    reponse = client.get("/installer-mcp", headers={"host": "exemple.test"})
    assert reponse.status_code == 200
    # https même si le proxy transmet le schéma http à l'application.
    assert "https://exemple.test/mcp" in reponse.text
    assert "http://exemple.test" not in reponse.text
    assert "claude mcp add --transport http" in reponse.text
    assert "Bearer <CLÉ>" in reponse.text
    assert "JAMAIS par cette conversation" in reponse.text
    assert "Ne demande pas la clé" in reponse.text


def test_should_keep_http_only_for_local_machines(monkeypatch):
    from cal_iut.mcp.installation import adresse_publique

    monkeypatch.delenv("CAL_IUT_PUBLIC_URL", raising=False)
    assert adresse_publique("localhost:8000") == "http://localhost:8000"
    assert adresse_publique("cal-iut-mmi.srko.fr") == "https://cal-iut-mmi.srko.fr"
    monkeypatch.setenv("CAL_IUT_PUBLIC_URL", "https://public.test/")
    assert adresse_publique("interne:8000") == "https://public.test"
