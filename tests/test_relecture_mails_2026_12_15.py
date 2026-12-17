"""Mails de relecture, un par enseignant (15/12/2026) : lien personnel vers
le brouillon partagé. Aucun mail réel : l'envoi Resend est remplacé."""

from __future__ import annotations

import pytest
from test_brouillons_2026_11_16 import admin, planning  # noqa: F401 — fixtures

from cal_iut.api import mailer, relecture

pytestmark = pytest.mark.usefixtures("date_du_jour_figee")


@pytest.fixture(autouse=True)
def isole(tmp_path, monkeypatch):
    monkeypatch.setattr(relecture, "_chemin", lambda: tmp_path / "relectures.json")
    monkeypatch.setattr(relecture, "_chemin_envois", lambda: tmp_path / "envois.json")
    monkeypatch.setenv("CAL_IUT_PUBLIC_URL", "https://exemple.test")
    monkeypatch.setenv("RESEND_API_KEY", "cle-de-test")


def test_il_faut_partager_avant_d_envoyer(admin, planning):  # noqa: F811
    _, brouillon = planning
    assert admin.get(f"/brouillons/{brouillon}/relecture-enseignants").status_code == 409
    assert admin.post(f"/brouillons/{brouillon}/relecture-enseignants/envoyer", json={"codes": ["X"]}).status_code == 409


def test_la_liste_ne_montre_jamais_les_adresses(admin, planning):  # noqa: F811
    _, brouillon = planning
    admin.post(f"/brouillons/{brouillon}/partage")
    reponse = admin.get(f"/brouillons/{brouillon}/relecture-enseignants")
    assert reponse.status_code == 200, reponse.text
    corps = reponse.json()
    assert corps["configure"] is True
    assert corps["enseignants"]
    assert "@" not in reponse.text
    assert {"code", "nom", "a_un_mail", "seances", "envoye_le"} <= set(corps["enseignants"][0])


def test_l_envoi_utilise_le_lien_personnel_et_garde_trace(admin, planning, monkeypatch):  # noqa: F811
    _, brouillon = planning
    jeton = admin.post(f"/brouillons/{brouillon}/partage").json()["jeton"]
    code = admin.get(f"/brouillons/{brouillon}/relecture-enseignants").json()["enseignants"][0]["code"]
    envoyes: list[tuple[str, str]] = []
    monkeypatch.setattr(mailer, "send_email", lambda to, sujet, texte, html=None, reply_to=None: envoyes.append((to, texte)) or "id")
    monkeypatch.setattr("cal_iut.ingestion.config_loader.load_teacher_contacts", lambda *_a, **_k: {code: "prof@exemple.test"})

    reponse = admin.post(f"/brouillons/{brouillon}/relecture-enseignants/envoyer", json={"codes": [code, code, "INCONNU"]})

    assert reponse.status_code == 200, reponse.text
    ok = {r["code"]: r["ok"] for r in reponse.json()["resultats"]}
    assert ok == {code: True, "INCONNU": False}
    assert len(envoyes) == 1
    assert f"https://exemple.test/#vue=prof&prof={code}&mode=prof&t=relecture&relecture={jeton}" in envoyes[0][1]
    assert code in relecture.envois(brouillon)
