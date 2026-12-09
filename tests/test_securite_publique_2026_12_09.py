"""Passe de sécurité du 09/12/2026 : en-têtes et plafond des routes publiques."""

from __future__ import annotations

from fastapi.testclient import TestClient

from cal_iut.api import main
from cal_iut.api.limiteur import limiteur


def test_en_tetes_de_securite_sur_une_reponse_publique(db_isole) -> None:
    r = TestClient(main.app).get("/health")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-frame-options"] == "SAMEORIGIN"
    assert "max-age" in r.headers["strict-transport-security"]


def test_routes_publiques_plafonnees_par_ip(db_isole, monkeypatch) -> None:
    limiteur.vider()
    monkeypatch.setattr(main, "_LIMITE_PUBLIC_IP", (3, 60.0))
    c = TestClient(main.app)
    codes = [c.get("/relecture/inconnu/app-state").status_code for _ in range(5)]
    assert codes[:3] == [404, 404, 404]
    assert codes[3:] == [429, 429]
    limiteur.vider()


def test_avertissement_legal_dans_les_reponses(db_isole) -> None:
    r = TestClient(main.app).get("/health")
    assert "323-1" in r.headers["x-notice-legale"]
    assert "mentions-legales" in r.headers["link"]


def test_lien_de_relecture_expire(db_isole, monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone

    from cal_iut.api import relecture

    monkeypatch.setenv("CAL_IUT_RELECTURE_JOURS", "30")
    frais = {"jeton": "a", "cree_le": datetime.now(timezone.utc).isoformat()}
    vieux = {"jeton": "b", "cree_le": (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()}
    assert not relecture._expire(frais)
    assert relecture._expire(vieux)


def test_noms_publics_masques_seulement_si_l_interrupteur_est_allume(monkeypatch) -> None:
    payload = {"teacherLabels": {"ABC": "Alice Martin"}, "teacherEmails": {"ABC": "a@x.fr"}}
    monkeypatch.delenv("CAL_IUT_MASQUER_NOMS_PUBLICS", raising=False)
    assert main.expurger_payload(payload)["teacherLabels"] == {"ABC": "Alice Martin"}
    monkeypatch.setenv("CAL_IUT_MASQUER_NOMS_PUBLICS", "on")
    public = main.expurger_payload(payload)
    assert public["teacherLabels"] == {"ABC": "ABC"}
    assert public["teacherEmails"] == {}


def test_cors_restreint_a_l_adresse_publique(monkeypatch) -> None:
    monkeypatch.delenv("CAL_IUT_CORS_ORIGINS", raising=False)
    monkeypatch.setenv("CAL_IUT_PUBLIC_URL", "https://exemple.test/")
    assert main._origines_cors() == ["https://exemple.test"]
    monkeypatch.delenv("CAL_IUT_PUBLIC_URL")
    assert main._origines_cors() == ["*"]
