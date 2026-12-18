"""18/12/2026 : MMI Prévi envoyait « Alexia PETIT » avec le trigramme APE, que
porte Anne-Laure Perrone ici (Alexia est APH). Le lien de relecture d'APE
ouvrait donc le planning d'Alexia."""

from __future__ import annotations

import copy

import pytest

from cal_iut.ingestion import enseignants, mmi_previ

NOMS = {"APE": "Anne-Laure  Perrone", "APH": "Alexia Petit-Halajko", "KBR": "Kyllian Bresson", "ABC": "ABC"}


@pytest.fixture(autouse=True)
def _noms(monkeypatch):
    monkeypatch.setattr(enseignants, "enseignants_declares", lambda _dossier: dict(NOMS))


def _ens(code, prenom, nom):
    return {"code": code, "prenom": prenom, "nom": nom}


def _module(lead, profs=()):
    return {"code_matiere": "WRA406M", "semestre": "S4", "lead": lead, "profs": list(profs)}


def test_un_trigramme_pris_par_une_autre_personne_reprend_le_bon_code(tmp_path):
    maq = [_module(_ens("APE", "Alexia", "PETIT"), [_ens("APE", "Alexia", "PETIT"), _ens("KBR", "Kyllian", "BRESSON")])]
    prog = [_module(_ens("APE", "Alexia", "PETIT"))]
    avant = copy.deepcopy((maq, prog))
    m, p = mmi_previ.corriger_codes_enseignants(tmp_path, maq, prog)
    assert m[0]["lead"]["code"] == "APH" and p[0]["lead"]["code"] == "APH"
    assert [e["code"] for e in m[0]["profs"]] == ["APH", "KBR"]
    assert (maq, prog) == avant  # les listes reçues ne sont pas modifiées


def test_la_vraie_titulaire_du_code_et_les_noms_inconnus_ne_bougent_pas(tmp_path):
    maq = [
        _module(_ens("APE", "Anne-Laure", "PERRONE")),
        _module(_ens("APE", "Quelqu'un", "D'AUTRE")),  # aucun candidat : on ne devine pas
        _module(None),
        _module(_ens("ZZZ", "Alexia", "PETIT")),  # code inconnu de l'appli : rien à comparer
    ]
    m, _ = mmi_previ.corriger_codes_enseignants(tmp_path, maq, [])
    assert [(x["lead"] or {}).get("code") for x in m] == ["APE", "APE", None, "ZZZ"]


def test_deux_candidats_possibles_on_ne_touche_a_rien(tmp_path, monkeypatch):
    monkeypatch.setattr(enseignants, "enseignants_declares", lambda _d: {**NOMS, "APJ": "Alexia Petit-Jean"})
    m, _ = mmi_previ.corriger_codes_enseignants(tmp_path, [_module(_ens("APE", "Alexia", "PETIT"))], [])
    assert m[0]["lead"]["code"] == "APE"
