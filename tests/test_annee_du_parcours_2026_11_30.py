"""Un module du S6 rangé chez les deuxième année dans MMI Prévi est placé
avec les troisième année (le semestre fait foi)."""

from cal_iut.ingestion.merge import merge_exports, parcours_de_l_annee, rattachements_corriges

_LEAD = {"code": "ABC", "nom": "Nom", "prenom": "Prénom"}


def _module(code: str, semestre: str, parcours: str) -> dict:
    return {"code_matiere": code, "nom_matiere": code, "semestre": semestre, "parcours": parcours, "lead": _LEAD}


def test_le_semestre_donne_l_annee():
    assert parcours_de_l_annee("S6", "BUT2-CREACOM-FC") == "BUT3-CREACOM-FC"
    assert parcours_de_l_annee("S4", "BUT3-DEV-FI") == "BUT2-DEV-FI"
    assert parcours_de_l_annee("S2", "BUT1") == "BUT1"
    assert parcours_de_l_annee("S6", "BUT3-DEV-FC") == "BUT3-DEV-FC"


def test_ce_qui_n_est_pas_une_promotion_n_est_pas_touche():
    assert parcours_de_l_annee("S1", "admin") == "admin"
    assert parcours_de_l_annee("annuel", "BUT2-DEV-FI") == "BUT2-DEV-FI"


def test_la_fusion_place_le_module_dans_la_bonne_annee():
    maquette = [_module("WRA601C", "S6", "BUT2-CREACOM-FC")]
    progression = [_module("WRA601C", "S6", "BUT2-CREACOM-FC"), _module("WR201", "S2", "BUT1")]
    cours = {c.code: c for c in merge_exports(maquette, progression)}
    assert cours["WRA601C"].parcours == "BUT3-CREACOM-FC"
    assert (cours["WRA601C"].annee, cours["WRA601C"].filiere, cours["WRA601C"].mode) == ("BUT3", "CREACOM", "FC")
    assert cours["WR201"].parcours == "BUT1"


def test_les_corrections_sont_annoncees_une_fois_par_module():
    maquette = [_module("WRA601C", "S6", "BUT2-CREACOM-FC")]
    progression = [_module("WRA601C", "S6", "BUT2-CREACOM-FC"), _module("WR201", "S2", "BUT1")]
    assert rattachements_corriges(maquette, progression) == [{
        "code": "WRA601C", "semestre": "S6",
        "parcours_maquette": "BUT2-CREACOM-FC", "parcours": "BUT3-CREACOM-FC",
    }]


def test_la_verification_le_signale_sans_bloquer(tmp_path, monkeypatch):
    from cal_iut.generation import verification
    from cal_iut.ingestion import pipeline

    exports = ([_module("WRA601C", "S6", "BUT2-CREACOM-FC")], [_module("WS301D", "S3", "BUT3-DEV-FI")])
    monkeypatch.setattr(pipeline, "_load_cached_or_fetch", lambda config_dir: exports)
    constats = verification.controle_des_rattachements(tmp_path, "even")
    assert [c["controle"] for c in constats] == ["maquette.annee_du_parcours"]
    assert constats[0]["severite"] == "alerte" and not verification.est_bloquant(constats[0])
    # Le module du S3 ne concerne pas le semestre pair.
    assert constats[0]["details"] == [
        "WRA601C (S6) : BUT2-CREACOM-FC dans la maquette, placé avec BUT3-CREACOM-FC"
    ]
