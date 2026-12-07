"""Nouveau semestre depuis l'interface — lot 6 (16/11/2026) : réglages du
quotidien saisis à l'écran.

Salles réservées et indisponibilités datées des enseignants : ce qui est
saisi complète les fichiers du dépôt (ajouts et retraits dans le volume
persistant), et tous les chargeurs le voient — serveur, audit, génération.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import creer_compte_actif_et_connecter
from fastapi.testclient import TestClient

from cal_iut.api import main as api
from cal_iut.api.main import app
from cal_iut.api.state import get_state
from cal_iut.ingestion import reglages
from cal_iut.ingestion.config_loader import (
    load_room_reservation_entries,
    load_room_reservations,
    load_teacher_availability,
)

pytestmark = pytest.mark.usefixtures("date_du_jour_figee")

CONFIG = Path(__file__).resolve().parents[1] / "data" / "config"


@pytest.fixture
def admin(db_isole) -> TestClient:
    api.charger_etat_applicatif()
    client = TestClient(app)
    creer_compte_actif_et_connecter(client, role="admin")
    return client


def _regles(code: str) -> list[tuple[str, list[int]]]:
    for enseignant in load_teacher_availability(CONFIG):
        if enseignant.teacher_code == code:
            return [(r.date, list(r.slots)) for r in enseignant.forbidden_date_slots]
    return []


# --------------------------------------------------------------------------
# 1. Le magasin et les chargeurs
# --------------------------------------------------------------------------


def test_sans_reglage_saisi_les_chargeurs_lisent_le_depot_tel_quel():
    assert {(e["salle"], e["date"]) for e in load_room_reservation_entries(CONFIG)} >= {("h018", "2026-09-11")}
    assert ("2026-09-03", [1, 2]) in _regles("FLI")


def test_une_reservation_saisie_complete_celles_du_depot():
    avant = load_room_reservation_entries(CONFIG)
    ajout = reglages.ajouter(
        CONFIG, "salles_reservees",
        {"salle": "h018", "date": "2027-02-03", "slots": [4, 3, 3], "motif": "Jury"}, "admin@exemple.fr",
    )
    assert ajout["slots"] == [3, 4] and ajout["demande_par"] == "admin@exemple.fr"
    apres = load_room_reservation_entries(CONFIG)
    assert len(apres) == len(avant) + 1
    assert {"salle": "h018", "date": "2027-02-03", "slots": [3, 4], "motif": "Jury"} in apres
    # Et l'affectation des salles (index de créneaux) la voit aussi.
    calendrier = get_state().calendar or __import__(
        "cal_iut.ingestion.constraints_loader", fromlist=["x"]
    ).load_all_constraints(CONFIG.parents[1]).calendar
    semaine, jour = calendrier.date_to_week_day_any(__import__("datetime").date(2027, 2, 3))
    assert {semaine * 30 + jour * 6 + 3, semaine * 30 + jour * 6 + 4} <= load_room_reservations(CONFIG, calendrier)["h018"]

    assert reglages.retirer(CONFIG, "salles_reservees", ajout["id"], livree=False) is True
    assert load_room_reservation_entries(CONFIG) == avant
    assert reglages.retirer(CONFIG, "salles_reservees", ajout["id"], livree=False) is False


def test_retirer_une_reservation_du_depot_ne_touche_pas_au_fichier():
    contenu = (CONFIG / "salles_reservees.yaml").read_text(encoding="utf-8")
    livree = next(e for e in reglages.reservations(CONFIG, [{"salle": "h018", "date": "2026-09-11", "slots": [1, 2]}]))
    assert livree["origine"] == "livree"
    avant = load_room_reservation_entries(CONFIG)
    assert reglages.retirer(CONFIG, "salles_reservees", livree["cle"], livree=True) is True
    apres = load_room_reservation_entries(CONFIG)
    assert len(apres) == len(avant) - 1
    assert not any(e["salle"] == "h018" and e["date"] == "2026-09-11" and e["slots"] == [1, 2] for e in apres)
    assert (CONFIG / "salles_reservees.yaml").read_text(encoding="utf-8") == contenu


def test_une_indisponibilite_saisie_s_ajoute_a_celles_de_l_enseignant():
    avant = _regles("AFR")
    ajout = reglages.ajouter(
        CONFIG, "indisponibilites",
        {"teacher_code": "AFR", "date": "2027-03-04", "slots": [0, 1, 2], "motif": "Colloque"}, "admin",
    )
    assert _regles("AFR") == [*avant, ("2027-03-04", [0, 1, 2])]
    # Un enseignant absent du fichier du dépôt y gagne une entrée.
    reglages.ajouter(
        CONFIG, "indisponibilites",
        {"teacher_code": "ZZZ", "date": "2027-03-05", "slots": [5], "motif": "Soutenance"}, "admin",
    )
    assert _regles("ZZZ") == [("2027-03-05", [5])]
    # Retirer une règle livrée avec l'application.
    assert reglages.retirer(CONFIG, "indisponibilites", "AFR|2026-09-03|12", livree=True)
    assert _regles("AFR") == [("2027-03-04", [0, 1, 2])]
    assert reglages.retirer(CONFIG, "indisponibilites", ajout["id"], livree=False)
    assert _regles("AFR") == []


@pytest.mark.parametrize(
    "entree, message",
    [
        ({"salle": "h018", "date": "2027-02-30", "slots": [1], "motif": "x"}, "date"),
        ({"salle": "h018", "date": "2027-02-03", "slots": [], "motif": "x"}, "créneau"),
        ({"salle": "h018", "date": "2027-02-03", "slots": [9], "motif": "x"}, "créneau"),
        ({"salle": "h018", "date": "2027-02-03", "slots": [1], "motif": "  "}, "motif"),
    ],
)
def test_une_saisie_incomplete_est_refusee(entree, message):
    with pytest.raises(reglages.ReglageInvalide, match=message):
        reglages.ajouter(CONFIG, "salles_reservees", entree, "admin")
    assert reglages.reservations(CONFIG, []) == []


# --------------------------------------------------------------------------
# 2. Les routes
# --------------------------------------------------------------------------


def test_les_reglages_sont_reserves_aux_administrateurs(db_isole):
    assert TestClient(app).get("/reglages").status_code == 401
    editeur = TestClient(app)
    creer_compte_actif_et_connecter(editeur, role="edit")
    assert editeur.get("/reglages").status_code == 403
    corps = {"salle": "h018", "date": "2027-02-03", "slots": [1], "motif": "x"}
    assert editeur.post("/reglages/salles-reservees", json=corps).status_code == 403
    assert reglages.reservations(CONFIG, []) == []


def test_reserver_puis_liberer_une_salle_depuis_l_interface(admin):
    depart = admin.get("/reglages").json()
    assert depart["creneaux"][0] == "8h-9h30" and len(depart["creneaux"]) == 6
    assert all(r["origine"] == "livree" for r in depart["salles_reservees"])

    corps = {"salle": "h018", "date": "2027-02-03", "slots": [3, 4], "motif": "Jury de la Direction"}
    reponse = admin.post("/reglages/salles-reservees", json=corps)
    assert reponse.status_code == 201, reponse.text
    ajoutee = next(r for r in reponse.json()["salles_reservees"] if r["origine"] == "ajoutee")
    assert (ajoutee["salle"], ajoutee["date"], ajoutee["slots"]) == ("h018", "2027-02-03", [3, 4])
    assert ajoutee["demande_par"].endswith("@example.test") and ajoutee["salle_libelle"]
    # Appliqué tout de suite au planning en service : affichage et affectation.
    etat = get_state()
    semaine, jour = etat.calendar.date_to_week_day_any(__import__("datetime").date(2027, 2, 3))
    assert semaine * 30 + jour * 6 + 3 in etat.room_reservations["h018"]
    assert corps["motif"] in {r["motif"] for r in load_room_reservation_entries(etat.config_dir)}

    assert admin.delete("/reglages/salles-reservees", params={"cle": ajoutee["cle"]}).status_code == 200
    assert semaine * 30 + jour * 6 + 3 not in get_state().room_reservations.get("h018", set())
    assert admin.delete("/reglages/salles-reservees", params={"cle": ajoutee["cle"]}).status_code == 404

    # Une réservation livrée avec l'application se retire aussi.
    livree = depart["salles_reservees"][0]
    retrait = admin.delete("/reglages/salles-reservees", params={"cle": livree["cle"], "origine": "livree"})
    assert retrait.status_code == 200
    assert livree["cle"] not in {r["cle"] for r in retrait.json()["salles_reservees"]}
    assert admin.delete(
        "/reglages/salles-reservees", params={"cle": livree["cle"], "origine": "livree"}
    ).status_code == 404


def test_une_salle_inconnue_ou_une_saisie_vide_est_refusee(admin):
    base = {"date": "2027-02-03", "slots": [1], "motif": "x"}
    assert admin.post("/reglages/salles-reservees", json={**base, "salle": "nulle-part"}).status_code == 422
    assert admin.post("/reglages/salles-reservees", json={**base, "salle": "h018", "motif": ""}).status_code == 422
    assert admin.post("/reglages/indisponibilites", json={**base, "teacher_code": "../x"}).status_code == 422
    assert reglages.reservations(CONFIG, []) == [] and reglages.indisponibilites_ajoutees(CONFIG) == []


def test_noter_une_indisponibilite_l_applique_au_planning_en_service(admin):
    def _dates(code: str) -> set[str]:
        return {
            r.date for t in get_state().teacher_availability if t.teacher_code == code
            for r in t.forbidden_date_slots
        }

    assert "2027-03-04" not in _dates("FLI")
    reponse = admin.post(
        "/reglages/indisponibilites",
        json={"teacher_code": "FLI", "date": "2027-03-04", "slots": [0, 1, 2], "motif": "Colloque"},
    )
    assert reponse.status_code == 201, reponse.text
    ajoutee = next(r for r in reponse.json()["indisponibilites"] if r["origine"] == "ajoutee")
    assert (ajoutee["teacher_code"], ajoutee["slots"], ajoutee["motif"]) == ("FLI", [0, 1, 2], "Colloque")
    assert "2027-03-04" in _dates("FLI")
    # Les indisponibilités du dépôt sont listées elles aussi.
    assert any(r["origine"] == "livree" and r["teacher_code"] == "FLI" for r in reponse.json()["indisponibilites"])

    assert admin.delete("/reglages/indisponibilites", params={"cle": ajoutee["cle"]}).status_code == 200
    assert "2027-03-04" not in _dates("FLI")


# --------------------------------------------------------------------------
# 3. Dates des SAE du prochain semestre
# --------------------------------------------------------------------------


@pytest.fixture
def generations_isolees(tmp_path, monkeypatch):
    from cal_iut.generation import taches

    monkeypatch.setattr(taches, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(taches, "GENERATIONS_DIR", tmp_path / "state" / "generations")
    monkeypatch.setattr(taches, "lancer", lambda generation_id: 4242)


def _fenetres(semestres: list[str]) -> dict[str, list[str]]:
    from cal_iut.ingestion.planning_loader import load_mmi_planning_for_semestres

    bundle = load_mmi_planning_for_semestres(CONFIG.parents[1], semestres)
    return {f.course_codes[0]: [d.isoformat() for d in f.dates] for f in bundle.sae_windows}


def test_des_dates_saisies_valent_des_dates_officielles():
    from cal_iut.ingestion.planning_loader import load_sae_windows

    assert "WS201" not in _fenetres(["S2", "S4", "S6"])
    reglages.definir_dates_sae(CONFIG, "ws201", ["2027-03-09", "2027-03-08", "2027-03-09"], "admin")
    assert _fenetres(["S2", "S4", "S6"])["WS201"] == ["2027-03-08", "2027-03-09"]
    # Avec le parcours et les référents de la SAE, comme une date du fichier.
    fenetre = next(f for f in load_sae_windows(CONFIG.parents[1], ["S2"]) if f.course_codes == ["WS201"])
    assert fenetre.parcours == "BUT1" and fenetre.teachers
    # Le semestre impair ne les voit pas.
    assert "WS201" not in _fenetres(["S1", "S3", "S5"])
    # Une liste vide retire tout.
    assert reglages.definir_dates_sae(CONFIG, "WS201", [], "admin") == []
    assert "WS201" not in _fenetres(["S2", "S4", "S6"])


def test_des_dates_saisies_s_ajoutent_a_celles_du_fichier():
    avant = _fenetres(["S1"])["WS101"]
    reglages.definir_dates_sae(CONFIG, "WS101", ["2026-12-01"], "admin")
    assert _fenetres(["S1"])["WS101"] == sorted([*avant, "2026-12-01"])


def test_l_audit_ne_reclame_plus_les_dates_d_une_sae_saisie_ou_corrigee(admin, generations_isolees):
    def _sans_dates() -> list[str]:
        constats = admin.get("/generations/verification/even").json()["constats"]
        return next((c["details"] for c in constats if c["controle"] == "donnees.sae_sans_dates"), [])

    avant = _sans_dates()
    assert any(d.startswith("WS201 ") for d in avant)
    reglages.definir_dates_sae(CONFIG, "WS201", ["2027-03-08"], "admin")
    apres = _sans_dates()
    assert len(apres) == len(avant) - 1 and not any(d.startswith("WS201 ") for d in apres)
    # Côté impair, WS110 est datée par `sae_corrections.yaml` : plus d'alerte.
    impair = admin.get("/generations/verification/odd").json()["constats"]
    details = next((c["details"] for c in impair if c["controle"] == "donnees.sae_sans_dates"), [])
    assert not any(d.startswith("WS110 ") for d in details)


def test_saisir_les_dates_d_une_sae_depuis_l_ecran_nouveau_semestre(admin, generations_isolees):
    depart = admin.get("/generations/sae/even").json()
    assert depart["verrouille"] is None
    ws201 = next(s for s in depart["sae"] if s["code"] == "WS201")
    assert (ws201["semestre"], ws201["dates_officielles"], ws201["dates_saisies"]) == ("S2", [], [])
    assert ws201["seances"] > 0 and ws201["nom"]
    assert {s["semestre"] for s in depart["sae"]} <= {"S2", "S4", "S6"}

    reponse = admin.put("/generations/sae/even/WS201", json={"dates": ["2027-03-09", "2027-03-08"]})
    assert reponse.status_code == 200, reponse.text
    ws201 = next(s for s in reponse.json()["sae"] if s["code"] == "WS201")
    assert ws201["dates_saisies"] == ["2027-03-08", "2027-03-09"]

    # Les enseignants de la SAE sont aussitôt tenus pour pris ces journées,
    # sans redémarrage (sinon la relecture signale de fausses alertes).
    from cal_iut.api import state as etats

    encadrants = {e["code"] for e in ws201["enseignants"]}

    def journees_prises() -> set[str]:
        return {
            str(d)
            for t in etats.etat_principal().teacher_availability
            if t.teacher_code in encadrants
            for d in (t.metadata or {}).get("forbidden_dates", [])
        }

    assert {"2027-03-08", "2027-03-09"} <= journees_prises()

    # Un samedi, une date illisible, une SAE d'un autre semestre : refusés, rien n'est écrit.
    assert admin.put("/generations/sae/even/WS201", json={"dates": ["2027-03-13"]}).status_code == 422
    assert admin.put("/generations/sae/even/WS201", json={"dates": ["bientôt"]}).status_code == 422
    assert admin.put("/generations/sae/even/WS101", json={"dates": ["2027-03-08"]}).status_code == 404
    assert admin.put("/generations/sae/tout/WS201", json={"dates": []}).status_code == 422
    assert reglages.dates_sae(CONFIG) == {"WS201": ["2027-03-08", "2027-03-09"]}

    assert admin.put("/generations/sae/even/WS201", json={"dates": []}).status_code == 200
    assert reglages.dates_sae(CONFIG) == {}
    assert not {"2027-03-08", "2027-03-09"} & journees_prises()


def test_les_dates_sae_d_un_semestre_en_service_ne_se_modifient_pas(admin, generations_isolees, monkeypatch):
    from types import SimpleNamespace

    from cal_iut.api import state

    class _Depot:
        def runs_en_service(self):
            return [(SimpleNamespace(id=1, semestre="ODD", parcours="MMI"), 3000)]

    monkeypatch.setattr(state, "get_repo", lambda: _Depot())
    assert "déjà en service" in admin.get("/generations/sae/odd").json()["verrouille"]
    assert admin.put("/generations/sae/odd/WS101", json={"dates": ["2026-12-01"]}).status_code == 409
    assert reglages.dates_sae(CONFIG) == {}
    assert admin.get("/generations/sae/even").json()["verrouille"] is None


# ── Séances annulées ──────────────────────────────────────────────────


def _ids(groupe: str, **kw) -> set[str]:
    import warnings

    from cal_iut.ingestion.pipeline import run_ingestion

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return {s.id for s in run_ingestion(CONFIG, semestre_group=groupe, **kw).sessions}


def test_une_seance_annulee_a_l_ecran_disparait_de_l_ingestion():
    from cal_iut.ingestion.config_loader import load_seances_annulees, load_seances_annulees_entries

    cible = "WR203-S2-TD-1-but1-td-ab"
    assert cible in _ids("even")
    reglages.annuler_seance(CONFIG, cible, "Pont de l'Ascension", "admin")
    assert cible in load_seances_annulees(CONFIG)
    assert cible not in _ids("even")
    assert cible in _ids("even", avec_annulees=True)
    entree = next(e for e in load_seances_annulees_entries(CONFIG) if e["session_id"] == cible)
    assert (entree["origine"], entree["motif"], entree["demande_par"]) == ("ajoutee", "Pont de l'Ascension", "admin")

    reglages.retablir_seance(CONFIG, cible, livree=False)
    assert cible in _ids("even")
    with pytest.raises(reglages.ReglageInvalide):
        reglages.annuler_seance(CONFIG, cible, "  ", "admin")


def test_une_annulation_livree_se_retablit_puis_se_remet():
    from cal_iut.ingestion.config_loader import load_seances_annulees

    livree = "WR104-S1-CM-5"
    assert livree in load_seances_annulees(CONFIG)
    reglages.retablir_seance(CONFIG, livree, livree=True)
    assert livree not in load_seances_annulees(CONFIG)
    assert livree in _ids("odd")
    reglages.annuler_seance(CONFIG, livree, "", "admin", livree=True)
    assert livree in load_seances_annulees(CONFIG)


def test_annuler_et_retablir_une_seance_depuis_l_ecran_nouveau_semestre(admin, generations_isolees):
    depart = admin.get("/generations/annulations/even").json()
    assert depart["verrouille"] is None
    assert depart["annulees"] == []
    module = next(m for m in depart["modules"] if m["code"] == "WR203")
    assert module["semestre"] == "S2" and module["seances"] > 0

    seances = admin.get("/generations/annulations/even/seances", params={"code": "WR203"}).json()["seances"]
    assert len(seances) == module["seances"]
    cible = next(s for s in seances if s["id"] == "WR203-S2-TD-1-but1-td-ab")
    assert cible == {"id": "WR203-S2-TD-1-but1-td-ab", "libelle": "TD 1 · TD AB", "annulee": False}

    corps = {"session_id": cible["id"], "motif": "Intervenant indisponible"}
    reponse = admin.post("/generations/annulations/even", json=corps)
    assert reponse.status_code == 201, reponse.text
    (annulee,) = reponse.json()["annulees"]
    assert annulee["libelle"] == "TD 1 · TD AB" and annulee["code"] == "WR203"
    assert annulee["origine"] == "ajoutee" and annulee["existe"] is True
    assert admin.post("/generations/annulations/even", json=corps).status_code == 409
    assert admin.post("/generations/annulations/even", json={"session_id": cible["id"] + "x", "motif": "m"}).status_code == 404
    assert admin.post("/generations/annulations/even", json={"session_id": "WR104-S1-CM-1", "motif": "m"}).status_code == 404
    assert admin.post("/generations/annulations/tout", json=corps).status_code == 422
    autre = next(s["id"] for s in seances if s["id"] != cible["id"])
    assert admin.post("/generations/annulations/even", json={"session_id": autre, "motif": " "}).status_code == 422
    seances = admin.get("/generations/annulations/even/seances", params={"code": "wr203"}).json()["seances"]
    assert next(s for s in seances if s["id"] == cible["id"])["annulee"] is True

    assert admin.delete("/generations/annulations/even", params={"session_id": autre}).status_code == 404
    reponse = admin.delete("/generations/annulations/even", params={"session_id": cible["id"]})
    assert reponse.status_code == 200 and reponse.json()["annulees"] == []
    assert cible["id"] in _ids("even")


def test_les_annulations_d_un_semestre_en_service_ne_se_modifient_pas(admin, generations_isolees, monkeypatch):
    from types import SimpleNamespace

    from cal_iut.api import state
    from cal_iut.ingestion.config_loader import load_seances_annulees

    class _Depot:
        def runs_en_service(self):
            return [(SimpleNamespace(id=1, semestre="ODD", parcours="MMI"), 3000)]

    monkeypatch.setattr(state, "get_repo", lambda: _Depot())

    impair = admin.get("/generations/annulations/odd").json()
    assert "déjà en service" in impair["verrouille"]
    # Les annulations livrées du semestre impair sont listées, avec leur motif.
    assert {a["session_id"] for a in impair["annulees"]} >= {"WR104-S1-CM-5", "WR303D-S3-CM-1"}
    assert all(a["origine"] == "livree" and a["motif"] for a in impair["annulees"])
    avant = load_seances_annulees(CONFIG)
    assert admin.post("/generations/annulations/odd", json={"session_id": "WR104-S1-CM-1", "motif": "m"}).status_code == 409
    assert admin.delete("/generations/annulations/odd", params={"session_id": "WR104-S1-CM-5"}).status_code == 409
    assert load_seances_annulees(CONFIG) == avant


# ── Règles de modules : séances longues et périodes ───────────────────


def _seances(groupe: str, code: str) -> list:
    import warnings

    from cal_iut.ingestion.pipeline import run_ingestion

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return [s for s in run_ingestion(CONFIG, semestre_group=groupe).sessions if s.course_code == code]


def test_des_seances_longues_saisies_a_l_ecran_fusionnent_les_seances():
    from cal_iut.ingestion.config_loader import load_double_sessions

    avant = [s for s in _seances("even", "WR203") if s.session_type.value == "TD"]
    assert avant and all(s.duration_slots == 1 for s in avant)
    livrees = len(load_double_sessions(CONFIG))

    regle = reglages.ajouter_regle_de_module(
        CONFIG, "doubles_seances",
        {"course_code": "WR203", "session_type": "td", "slots_per_session": 2, "motif": "TD de 3 h demandés"}, "admin",
    )
    assert len(load_double_sessions(CONFIG)) == livrees + 1
    apres = [s for s in _seances("even", "WR203") if s.session_type.value == "TD"]
    assert len(apres) == len(avant) // 2 and all(s.duration_slots == 2 for s in apres)

    assert reglages.retirer_regle_de_module(CONFIG, "doubles_seances", regle["id"]) is True
    assert len(load_double_sessions(CONFIG)) == livrees
    for mauvaise in (
        {"course_code": "WR203", "session_type": "TD", "slots_per_session": 5, "motif": "m"},
        {"course_code": "WR203", "session_type": "XX", "slots_per_session": 2, "motif": "m"},
        {"course_code": "WR203", "session_type": "TD", "slots_per_session": 2, "motif": " "},
        {"course_code": "", "session_type": "TD", "slots_per_session": 2, "motif": "m"},
    ):
        with pytest.raises(reglages.ReglageInvalide):
            reglages.ajouter_regle_de_module(CONFIG, "doubles_seances", mauvaise, "admin")


def test_une_periode_saisie_a_l_ecran_devient_une_fenetre_de_dates():
    from cal_iut.ingestion.config_loader import load_session_date_windows

    livrees = load_session_date_windows(CONFIG)
    reglages.ajouter_regle_de_module(
        CONFIG, "periodes_modules",
        {"course_code": "WR203", "semestre": "S2", "session_type": None, "debut": "2027-03-01", "fin": None, "motif": "Après les vacances"},
        "admin",
    )
    toutes = load_session_date_windows(CONFIG)
    assert len(toutes) == len(livrees) + 1
    assert load_session_date_windows(CONFIG, avec_saisies=False) == livrees
    regle = toutes[-1]
    assert (regle.course_code, regle.semestre, regle.session_type) == ("WR203", "S2", None)
    assert (regle.start_date, regle.end_date, regle.note) == ("2027-03-01", None, "Après les vacances")
    for mauvaise in (
        {"course_code": "WR203", "semestre": "S2", "motif": "m"},
        {"course_code": "WR203", "semestre": "S2", "debut": "2027-04-01", "fin": "2027-03-01", "motif": "m"},
        {"course_code": "WR203", "semestre": "S2", "debut": "bientôt", "motif": "m"},
    ):
        with pytest.raises(reglages.ReglageInvalide):
            reglages.ajouter_regle_de_module(CONFIG, "periodes_modules", mauvaise, "admin")


def test_regler_les_modules_depuis_l_ecran_nouveau_semestre(admin, generations_isolees):
    depart = admin.get("/generations/regles/even").json()
    assert depart["verrouille"] is None
    assert depart["seances_longues"] == [] and depart["periodes"] == []
    module = next(m for m in depart["modules"] if m["code"] == "WR203")
    assert module["semestre"] == "S2" and module["types"]["TD"] >= 2

    corps = {"code": "WR203", "type": "TD", "creneaux": 2, "motif": "TD de 3 h demandés"}
    reponse = admin.post("/generations/regles/even/seances-longues", json=corps)
    assert reponse.status_code == 201, reponse.text
    (longue,) = reponse.json()["seances_longues"]
    assert (longue["code"], longue["type"], longue["duree"], longue["origine"]) == ("WR203", "TD", "3 h", "ajoutee")
    assert admin.post("/generations/regles/even/seances-longues", json=corps).status_code == 409
    assert admin.post("/generations/regles/even/seances-longues", json={**corps, "code": "WR104"}).status_code == 404
    assert admin.post("/generations/regles/even/seances-longues", json={**corps, "type": "TP"}).status_code == 422
    assert admin.post("/generations/regles/even/seances-longues", json={**corps, "type": "CM", "motif": ""}).status_code == 422

    periode = {"code": "WR203", "type": None, "debut": "2027-03-01", "fin": "2027-04-02", "motif": "Après les vacances"}
    reponse = admin.post("/generations/regles/even/periodes", json=periode)
    assert reponse.status_code == 201, reponse.text
    (saisie,) = reponse.json()["periodes"]
    assert (saisie["debut"], saisie["fin"], saisie["type"], saisie["origine"]) == ("2027-03-01", "2027-04-02", None, "ajoutee")
    assert admin.post("/generations/regles/even/periodes", json={**periode, "debut": None, "fin": None}).status_code == 422
    assert admin.post("/generations/regles/even/periodes", json={**periode, "type": "TP"}).status_code == 422
    assert admin.post("/generations/regles/even/periodes", json={**periode, "code": "WR104"}).status_code == 404

    assert admin.delete(f"/generations/regles/even/periodes/{longue['id']}").status_code == 404
    assert admin.delete(f"/generations/regles/even/autre/{longue['id']}").status_code == 404
    assert admin.delete(f"/generations/regles/even/periodes/{saisie['id']}").status_code == 200
    reponse = admin.delete(f"/generations/regles/even/seances-longues/{longue['id']}")
    assert reponse.status_code == 200
    assert reponse.json()["seances_longues"] == [] and reponse.json()["periodes"] == []


def test_les_regles_d_un_semestre_en_service_ne_se_modifient_pas(admin, generations_isolees, monkeypatch):
    from types import SimpleNamespace

    from cal_iut.api import state

    class _Depot:
        def runs_en_service(self):
            return [(SimpleNamespace(id=1, semestre="ODD", parcours="MMI"), 3000)]

    monkeypatch.setattr(state, "get_repo", lambda: _Depot())
    impair = admin.get("/generations/regles/odd").json()
    assert "déjà en service" in impair["verrouille"]
    # Les règles livrées du semestre impair sont listées, sans pouvoir être retirées.
    assert {(r["code"], r["type"]) for r in impair["seances_longues"]} >= {("WR110", "TP"), ("WR104", "TD")}
    assert {r["code"] for r in impair["periodes"]} >= {"WR100BU", "WR308D"}
    assert all(r["id"] is None and r["origine"] == "livree" for r in impair["seances_longues"] + impair["periodes"])
    corps = {"code": "WR119", "type": "TD", "creneaux": 2, "motif": "m"}
    assert admin.post("/generations/regles/odd/seances-longues", json=corps).status_code == 409
    assert admin.post("/generations/regles/odd/periodes", json={"code": "WR119", "debut": "2026-10-01", "motif": "m"}).status_code == 409
    assert reglages.regles_de_modules(CONFIG, "doubles_seances") == []


# ── Début et fin des cours du semestre ────────────────────────────────


def test_sans_saisie_les_dates_des_semestres_ne_changent_pas():
    from datetime import date

    from cal_iut.calendar.academic import (
        build_default_calendar_2026_2027,
        default_horizon_weeks,
        periode_des_cours,
        semester_week_offset,
    )

    calendrier = build_default_calendar_2026_2027()
    assert calendrier.periodes == {}
    assert (semester_week_offset(calendrier, "S1"), default_horizon_weeks(calendrier, "S1")) == (0, 19)
    assert (semester_week_offset(calendrier, "S2"), default_horizon_weeks(calendrier, "S4")) == (19, 19)
    assert calendrier.teaching_mondays[19] == date(2027, 2, 1)
    assert periode_des_cours(calendrier, "even") == (date(2027, 2, 1), date(2027, 6, 30))
    # Les dates d'origine décrivent bien l'horizon d'origine.
    debut, fin = periode_des_cours(calendrier, "odd")
    assert calendrier.date_to_week_day_any(fin)[0] - calendrier.date_to_week_day_any(debut)[0] + 1 == 19


def test_les_dates_saisies_deplacent_le_debut_et_l_horizon_du_semestre():
    from datetime import date

    from cal_iut.calendar.academic import build_default_calendar_2026_2027, default_horizon_weeks, semester_week_offset
    from cal_iut.generation import verification

    reglages.definir_dates_semestre(CONFIG, "even", "2027-01-04", "2027-06-11", "admin")
    calendrier = build_default_calendar_2026_2027()
    assert calendrier.periodes == {"even": (date(2027, 1, 4), date(2027, 6, 11))}
    assert semester_week_offset(calendrier, "S2") == semester_week_offset(calendrier, "S6") == 15
    # Du 4 janvier (index 15) à la semaine du 7 juin (index 34) : 20 semaines.
    assert default_horizon_weeks(calendrier, "S2") == 20
    assert verification.horizon(CONFIG.parents[1], "even") == 20
    # L'impair n'a pas bougé.
    assert (semester_week_offset(calendrier, "S1"), default_horizon_weeks(calendrier, "S3")) == (0, 19)

    reglages.definir_dates_semestre(CONFIG, "even", None, None, "admin")
    assert build_default_calendar_2026_2027().periodes == {}
    for debut, fin in (("2027-02-01", None), ("2027-06-01", "2027-02-01"), ("bientôt", "2027-06-01")):
        with pytest.raises(reglages.ReglageInvalide):
            reglages.definir_dates_semestre(CONFIG, "even", debut, fin, "admin")


def test_regler_les_dates_du_semestre_depuis_l_ecran_nouveau_semestre(admin, generations_isolees):
    from cal_iut.api.state import get_state

    depart = admin.get("/generations/periode/even").json()
    assert depart["verrouille"] is None and depart["personnalise"] is False
    assert (depart["debut"], depart["fin"], depart["semaines"]) == ("2027-02-01", "2027-06-30", 19)
    assert depart["vacances"] == [
        {"debut": "2027-02-22", "fin": "2027-02-26"},
        {"debut": "2027-04-19", "fin": "2027-04-30"},
    ]
    assert depart["autre"] == {"libelle": "Semestre impair", "debut": "2026-08-31", "fin": "2027-01-29", "chevauche": False}

    reponse = admin.put("/generations/periode/even", json={"debut": "2027-01-04", "fin": "2027-06-11"})
    assert reponse.status_code == 200, reponse.text
    corps = reponse.json()
    assert (corps["debut"], corps["fin"], corps["semaines"], corps["personnalise"]) == ("2027-01-04", "2027-06-11", 20, True)
    assert corps["autre"]["chevauche"] is True
    assert corps["origine"] == {"debut": "2027-02-01", "fin": "2027-06-30", "fin_alternants": None}
    # Le serveur lit les nouvelles dates sans redémarrage.
    assert "even" in get_state().calendar.periodes

    for debut, fin in (
        ("2027-02-06", "2027-06-11"),  # samedi
        ("2027-02-22", "2027-06-11"),  # vacances d'hiver
        ("2027-02-01", "2027-08-02"),  # hors de l'année
        ("2027-06-11", "2027-02-01"),
        ("2027-02-01", "2027-02-12"),  # deux semaines
        ("bientôt", "2027-06-11"),
    ):
        assert admin.put("/generations/periode/even", json={"debut": debut, "fin": fin}).status_code == 422, (debut, fin)
    assert admin.put("/generations/periode/tout", json={"debut": "2027-02-01", "fin": "2027-06-11"}).status_code == 422

    reponse = admin.delete("/generations/periode/even")
    assert reponse.status_code == 200 and reponse.json()["personnalise"] is False
    assert get_state().calendar.periodes == {}


def test_les_dates_d_un_semestre_en_service_ne_se_modifient_pas(admin, generations_isolees, monkeypatch):
    from types import SimpleNamespace

    from cal_iut.api import state

    class _Depot:
        def runs_en_service(self):
            return [(SimpleNamespace(id=1, semestre="ODD", parcours="MMI"), 3000)]

    monkeypatch.setattr(state, "get_repo", lambda: _Depot())
    assert "déjà en service" in admin.get("/generations/periode/odd").json()["verrouille"]
    assert admin.put("/generations/periode/odd", json={"debut": "2026-09-07", "fin": "2027-01-29"}).status_code == 409
    assert admin.delete("/generations/periode/odd").status_code == 409
    assert reglages.dates_semestres(CONFIG) == {}


# ── Enseignants d'un module : répartition, ordre, duos ────────────────


def _enseignants_par_rang(code: str, type_: str) -> list[tuple[int, str, str]]:
    from cal_iut.ingestion.pipeline import run_ingestion

    seances = run_ingestion(CONFIG, semestre_group="even").sessions
    return sorted(
        (s.sequence_order, ",".join(s.group_ids), ",".join(s.teacher_codes))
        for s in seances
        if s.course_code == code and s.session_type.value == type_
    )


def test_repartition_ordre_et_duo_se_saisissent_a_l_ecran(admin, generations_isolees):
    from cal_iut.ingestion.config_loader import (
        load_course_teacher_orders,
        load_teacher_distributions,
        load_teacher_duos,
    )

    depart = admin.get("/generations/regles/even").json()
    module = next(m for m in depart["modules"] if m["code"] == "WR208")
    assert {e["code"] for e in module["enseignants"]} == {"ALO", "GLE"}
    assert module["groupes_tp"] == list("ABCDEFGH")
    assert depart["repartitions"] == [] and depart["ordres"] == [] and depart["duos"] == []
    assert {s["id"] for s in depart["salles"]} >= {"h017", "h022", "h201", "h203"}
    avant = _enseignants_par_rang("WR208", "TP")

    # Répartition
    rep = {"code": "WR208", "type": "TP", "mode": "alterne", "ordre": ["GLE", "ALO"], "motif": "Demande des enseignants"}
    reponse = admin.post("/generations/regles/even/repartitions", json=rep)
    assert reponse.status_code == 201, reponse.text
    saisie = reponse.json()["repartitions"][0]
    assert saisie["origine"] == "ajoutee" and saisie["id"] and saisie["libelle"].startswith("À tour de rôle")
    assert [e["code"] for e in saisie["ordre"]] == ["GLE", "ALO"]
    regle = next(r for r in load_teacher_distributions(CONFIG) if r.course_code == "WR208")
    assert (regle.mode, regle.semestre, regle.session_type.value, regle.teacher_order) == ("alterne", "S2", "TP", ["GLE", "ALO"])
    apres = _enseignants_par_rang("WR208", "TP")
    assert apres != avant and len(apres) == len(avant)
    assert admin.post("/generations/regles/even/repartitions", json=rep).status_code == 409
    assert admin.post("/generations/regles/even/repartitions", json={**rep, "type": None}).status_code == 409
    assert admin.post("/generations/regles/even/repartitions", json={**rep, "code": "WR201"}).status_code == 422
    assert admin.post("/generations/regles/even/repartitions", json={**rep, "code": "WR104"}).status_code == 404
    assert admin.delete(f"/generations/regles/even/repartitions/{saisie['id']}").status_code == 200
    assert _enseignants_par_rang("WR208", "TP") == avant
    for refus in ({"mode": "au hasard"}, {"type": "CM"}, {"motif": ""}, {"ordre": ["ZZZ"]}):
        assert admin.post("/generations/regles/even/repartitions", json={**rep, **refus}).status_code == 422, refus

    # Ordre dans le semestre
    ordre = {"code": "WR208", "ordre": ["ALO", "GLE"], "motif": "Les bases d'abord"}
    reponse = admin.post("/generations/regles/even/ordres", json=ordre)
    assert reponse.status_code == 201, reponse.text
    saisie = reponse.json()["ordres"][0]
    assert [e["code"] for e in saisie["ordre"]] == ["ALO", "GLE"] and saisie["ordre"][0]["nom"] != "ALO"
    assert [r.teacher_order for r in load_course_teacher_orders(CONFIG) if r.course_code == "WR208"] == [["ALO", "GLE"]]
    assert admin.post("/generations/regles/even/ordres", json=ordre).status_code == 409
    assert admin.delete(f"/generations/regles/even/ordres/{saisie['id']}").status_code == 200
    assert admin.post("/generations/regles/even/ordres", json={**ordre, "ordre": ["ALO", "ALO"]}).status_code == 422
    assert admin.post("/generations/regles/even/ordres", json={**ordre, "ordre": ["ALO", "ZZZ"]}).status_code == 422

    # Duo en salles voisines
    duo = {
        "code": "WR208", "enseignants": ["ALO", "GLE"], "salles": ["h201", "h203"],
        "groupes": {"ALO": ["A", "C"], "GLE": ["B", "D"]}, "motif": "Atelier commun",
    }
    reponse = admin.post("/generations/regles/even/duos", json=duo)
    assert reponse.status_code == 201, reponse.text
    saisie = reponse.json()["duos"][0]
    assert saisie["groupes"] == {"ALO": ["A", "C"], "GLE": ["B", "D"]}
    assert [s["label"] for s in saisie["salles"]] == ["H.201", "H.203"]
    charge = next(d for d in load_teacher_duos(CONFIG) if "WR208" in d.course_codes)
    assert charge.teacher_codes == ("ALO", "GLE") and charge.rare_rooms == ("h201", "h203")
    tp = {groupes: qui for _, groupes, qui in _enseignants_par_rang("WR208", "TP")}
    assert tp["but1-tp-a"] == tp["but1-tp-c"] == "ALO" and tp["but1-tp-b"] == tp["but1-tp-d"] == "GLE"
    assert admin.post("/generations/regles/even/duos", json=duo).status_code == 409
    assert admin.delete(f"/generations/regles/even/duos/{saisie['id']}").status_code == 200
    for refus in (
        {"salles": ["h201", "h201"]}, {"salles": ["h201", "nulle-part"]}, {"enseignants": ["ALO", "ALO"]},
        {"groupes": {"ALO": ["A"], "GLE": ["A"]}}, {"groupes": {"ALO": ["Z"], "GLE": ["B"]}}, {"code": "WR203"},
    ):
        assert admin.post("/generations/regles/even/duos", json={**duo, **refus}).status_code == 422, refus
    assert reglages.regles_de_modules(CONFIG, "duos") == []


def test_les_enseignants_d_un_semestre_en_service_ne_se_reglent_pas(admin, generations_isolees, monkeypatch):
    from types import SimpleNamespace

    from cal_iut.api import state

    class _Depot:
        def runs_en_service(self):
            return [(SimpleNamespace(id=1, semestre="ODD", parcours="MMI"), 3000)]

    monkeypatch.setattr(state, "get_repo", lambda: _Depot())
    assert admin.get("/generations/regles/odd").json()["duos"]
    for chemin, corps in (
        ("repartitions", {"code": "WR108", "mode": "alterne", "motif": "m"}),
        ("ordres", {"code": "WR108", "ordre": ["ALO", "GLE"], "motif": "m"}),
        ("duos", {"code": "WR108", "enseignants": ["ALO", "GLE"], "salles": ["h201", "h203"], "motif": "m"}),
    ):
        assert admin.post(f"/generations/regles/odd/{chemin}", json=corps).status_code == 409, chemin


# ── Fin des cours des alternants, réglages du calcul ──────────────────


def test_l_horizon_du_calcul_se_deduit_des_dates(admin, generations_isolees):
    from cal_iut.generation import taches

    # Dates d'origine : exactement la recette d'avant (24 semaines, FI jusqu'à la 18).
    impair = admin.get("/generations/periode/odd").json()
    assert (impair["fin_alternants"], impair["semaines"], impair["semaines_alternants"]) == ("2027-03-12", 19, 24)
    assert impair["origine"]["fin_alternants"] == "2027-03-12"
    origine = taches.parametres_par_defaut("odd")
    assert (origine["weeks"], origine["fi_max_week"]) == (24, 18)
    pair = taches.parametres_par_defaut("even")
    assert (pair["weeks"], pair["fi_max_week"]) == (None, None)

    # Les alternants du pair finissent deux semaines après les autres.
    dates = {"debut": "2027-02-01", "fin": "2027-06-11"}
    reponse = admin.put("/generations/periode/even", json={**dates, "fin_alternants": "2027-06-25"})
    assert reponse.status_code == 200, reponse.text
    corps = reponse.json()
    assert (corps["fin_alternants"], corps["semaines"], corps["semaines_alternants"]) == ("2027-06-25", 16, 18)
    pair = taches.parametres_par_defaut("even")
    assert (pair["weeks"], pair["fi_max_week"]) == (18, 15)
    # Sans le champ, la date des alternants ne bouge pas.
    assert admin.put("/generations/periode/even", json=dates).json()["fin_alternants"] == "2027-06-25"
    for mauvaise in ("2027-06-11", "2027-06-26", "2027-04-20", "un jour"):
        refus = admin.put("/generations/periode/even", json={**dates, "fin_alternants": mauvaise})
        assert refus.status_code == 422, mauvaise
    # Vide : ils finissent avec les autres.
    corps = admin.put("/generations/periode/even", json={**dates, "fin_alternants": None}).json()
    assert (corps["fin_alternants"], corps["semaines_alternants"], corps["personnalise"]) == (None, None, True)
    corps = admin.delete("/generations/periode/even").json()
    assert (corps["fin_alternants"], corps["personnalise"]) == (None, False)


def test_les_reglages_du_calcul_sont_retenus_pour_la_fois_suivante(admin, generations_isolees):
    from cal_iut.generation import taches

    accueil = admin.get("/generations").json()
    pair = next(g for g in accueil["groupes"] if g["cle"] == "even")
    assert pair["parametres"] == pair["parametres_d_origine"]
    assert pair["parametres"]["referent_sae_strict"] is False and pair["parametres"]["spread_weight"] == 8

    choix = {"semestre_group": "even", "tentatives": 3, "spread_weight": 12, "arret_si_complet": False}
    reponse = admin.post("/generations", json=choix)
    assert reponse.status_code == 201, reponse.text
    lances = reponse.json()["parametres"]
    assert (lances["tentatives"], lances["spread_weight"], lances["arret_si_complet"]) == (3, 12, False)
    retenus = taches.parametres_par_defaut("even")
    assert (retenus["tentatives"], retenus["spread_weight"], retenus["arret_si_complet"], retenus["heures"]) == (3, 12, False, 4.0)
    # L'autre semestre garde ses réglages, et l'origine reste connue.
    assert taches.parametres_par_defaut("odd")["tentatives"] == 6
    assert taches.parametres_d_origine("even")["tentatives"] == 6
    assert reglages.parametres_calcul(CONFIG)["even"] == {"tentatives": 3, "spread_weight": 12, "arret_si_complet": False}
    with pytest.raises(ValueError):
        taches.valider_parametres({"semestre_group": "even", "spread_weight": 500})


def test_le_referent_de_sae_strict_est_un_choix_du_lancement(tmp_path, monkeypatch):
    from cal_iut.generation import ouvrier

    commandes: list[list[str]] = []

    class _Processus:
        pid = 1

        def wait(self, *a, **k):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(ouvrier.subprocess, "Popen", lambda commande, **k: commandes.append(commande) or _Processus())
    for strict in (False, True):
        o = ouvrier.Ouvrier.__new__(ouvrier.Ouvrier)
        o.dossier, o.groupe = tmp_path, "even"
        o.params = {"spread_weight": 8, "num_workers": 1, "weeks": None, "fi_max_week": None, "referent_sae_strict": strict}
        try:
            o._lancer_solveur(1, tmp_path / "sortie.json")
        except Exception:  # noqa: BLE001 — seule la commande construite nous intéresse
            pass
    assert "--no-sae-supervisor-hard" in commandes[0]
    assert "--no-sae-supervisor-hard" not in commandes[1]


# ── Semaine type d'un enseignant ──────────────────────────────────────


def _semaine(admin, code: str) -> dict:
    return next((s for s in admin.get("/reglages").json()["semaines_types"] if s["teacher_code"] == code), None)


def test_la_semaine_type_d_un_enseignant_se_regle_a_l_ecran(admin):
    etat = get_state()
    depart = admin.get("/reglages").json()
    assert depart["jours"] == ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi"]
    # Kyllian Bresson : jamais à 8 h, c'est dans le fichier livré.
    kbr = _semaine(admin, "KBR")
    assert [0, 0] in kbr["origine"] and kbr["bloques"] == [] and kbr["liberes"] == [] and kbr["fixes"] == []

    # On lui rend le lundi 8 h et on lui retire le vendredi après-midi.
    voulue = [c for c in kbr["origine"] if c != [0, 0]] + [[4, 3], [4, 4], [4, 5]]
    assert admin.put("/reglages/semaines-types/KBR", json={"indisponibles": voulue}).status_code == 422  # motif
    reponse = admin.put("/reglages/semaines-types/KBR", json={"indisponibles": voulue, "motif": "Demande du 17/11"})
    assert reponse.status_code == 200, reponse.text
    kbr = next(s for s in reponse.json()["semaines_types"] if s["teacher_code"] == "KBR")
    assert kbr["liberes"] == [[0, 0]] and kbr["bloques"] == [[4, 3], [4, 4], [4, 5]]
    assert [0, 0] in kbr["origine"], "la semaine d'origine reste connue"
    # Le planning en service et la prochaine génération lisent la nouvelle semaine.
    en_service = {tuple(c) for c in next(t for t in etat.teacher_availability if t.teacher_code == "KBR").forbidden_slots}
    assert (0, 0) not in en_service and {(4, 3), (4, 4), (4, 5)} <= en_service and (1, 0) in en_service
    charge = next(t for t in load_teacher_availability(CONFIG) if t.teacher_code == "KBR")
    assert (0, 0) in {tuple(c) for c in charge.cancelled_forbidden_slots}

    # Un enseignant sans aucune contrainte connue.
    assert _semaine(admin, "ZZZ") is None
    assert admin.put("/reglages/semaines-types/ZZZ", json={"indisponibles": [[2, 5]], "motif": "m"}).status_code == 200
    assert _semaine(admin, "ZZZ")["bloques"] == [[2, 5]]
    assert admin.put("/reglages/semaines-types/ZZZ", json={"indisponibles": [[7, 0]], "motif": "m"}).status_code == 422
    assert admin.put("/reglages/semaines-types/..x", json={"indisponibles": [], "motif": "m"}).status_code in (404, 422)

    # Retour à la semaine d'origine.
    assert admin.delete("/reglages/semaines-types/KBR").status_code == 200
    assert admin.delete("/reglages/semaines-types/KBR").status_code == 404
    assert admin.delete("/reglages/semaines-types/ZZZ").status_code == 200
    en_service = {tuple(c) for c in next(t for t in etat.teacher_availability if t.teacher_code == "KBR").forbidden_slots}
    assert (0, 0) in en_service and (4, 3) not in en_service
    assert reglages.semaines_types(CONFIG) == {}


def test_une_liste_de_creneaux_possibles_ne_s_elargit_pas_a_l_ecran(admin):
    # Fabien Gillet déclare les créneaux où il PEUT venir : tout le reste est fixe.
    kng = _semaine(admin, "KNG")
    assert kng["fixes"] and all(c in kng["origine"] for c in kng["fixes"])
    moins = [c for c in kng["origine"] if c != kng["fixes"][0]]
    assert admin.put("/reglages/semaines-types/KNG", json={"indisponibles": moins, "motif": "m"}).status_code == 422
    libre = next([j, c] for j in range(5) for c in range(6) if [j, c] not in kng["origine"])
    plus = [*kng["origine"], libre]
    assert admin.put("/reglages/semaines-types/KNG", json={"indisponibles": plus, "motif": "m"}).status_code == 200
    assert _semaine(admin, "KNG")["bloques"] == [libre]
    assert admin.delete("/reglages/semaines-types/KNG").status_code == 200


# ── SAE : placement par le calcul, périodes d'encadrement ─────────────


def test_confier_une_sae_au_calcul_et_dire_qui_l_encadre_quand(admin, generations_isolees):
    from cal_iut.ingestion.config_loader import load_sae_teacher_phases, load_solver_scheduled_sae

    def _sae(code: str) -> dict:
        return next(s for s in admin.get("/generations/sae/even").json()["sae"] if s["code"] == code)

    depart = _sae("WS202")
    assert depart["placee_par_le_calcul"] is False and depart["phases"] == []
    assert {e["code"] for e in depart["enseignants"]} == {"ALO", "FLI", "JLE", "KBR"}

    # Placement par le calcul : seulement sans journées réservées, et avec un motif.
    assert admin.put("/generations/sae/even/WS202/placement", json={"par_le_calcul": True}).status_code == 422
    reponse = admin.put("/generations/sae/even/WS202/placement", json={"par_le_calcul": True, "motif": "Pas de dates"})
    assert reponse.status_code == 200, reponse.text
    assert _sae("WS202")["placee_par_le_calcul"] is True and _sae("WS202")["placement_saisi"] is True
    assert ("WS202", "S2") in load_solver_scheduled_sae(CONFIG)
    assert admin.put("/generations/sae/even/WS202", json={"dates": ["2027-03-08"]}).status_code == 422
    assert admin.put("/generations/sae/even/WS202/placement", json={"par_le_calcul": False}).status_code == 200
    assert ("WS202", "S2") not in load_solver_scheduled_sae(CONFIG)
    assert admin.put("/generations/sae/even/WS999/placement", json={"par_le_calcul": True, "motif": "m"}).status_code == 404

    dates = ["2027-03-08", "2027-03-09", "2027-03-10", "2027-03-11", "2027-03-12"]
    assert admin.put("/generations/sae/even/WS202", json={"dates": dates}).status_code == 200
    refus = admin.put("/generations/sae/even/WS202/placement", json={"par_le_calcul": True, "motif": "m"})
    assert refus.status_code == 422 and "journées réservées" in refus.json()["detail"]

    # Kyllian Bresson n'encadre que les deux premiers jours.
    phase = {"teacher_code": "KBR", "debut": "2027-03-08", "fin": "2027-03-09", "motif": "Lancement"}
    reponse = admin.post("/generations/sae/even/WS202/phases", json=phase)
    assert reponse.status_code == 201, reponse.text
    saisie = _sae("WS202")["phases"][0]
    assert (saisie["origine"], saisie["teacher_code"], saisie["debut"], saisie["fin"]) == ("ajoutee", "KBR", "2027-03-08", "2027-03-09")
    assert saisie["nom"] != "KBR" and saisie["id"]
    chargee = next(p for p in load_sae_teacher_phases(CONFIG) if p.course_code == "WS202")
    assert (chargee.teacher_code, chargee.semestre, chargee.debut, chargee.fin) == ("KBR", "S2", "2027-03-08", "2027-03-09")
    for refus in ({"teacher_code": "TPA"}, {"debut": "2027-03-10"}, {"fin": "bientôt"}):
        assert admin.post("/generations/sae/even/WS202/phases", json={**phase, **refus}).status_code == 422, refus
    assert admin.delete(f"/generations/sae/even/WS204/phases/{saisie['id']}").status_code == 404
    assert admin.delete(f"/generations/sae/even/WS202/phases/{saisie['id']}").status_code == 200
    assert _sae("WS202")["phases"] == []


def test_les_sae_d_un_semestre_en_service_gardent_leurs_reglages(admin, generations_isolees, monkeypatch):
    from types import SimpleNamespace

    from cal_iut.api import state

    class _Depot:
        def runs_en_service(self):
            return [(SimpleNamespace(id=1, semestre="ODD", parcours="MMI"), 3000)]

    monkeypatch.setattr(state, "get_repo", lambda: _Depot())
    sae = {s["code"]: s for s in admin.get("/generations/sae/odd").json()["sae"]}
    # Les réglages d'origine sont listés : WSA501D placée par le calcul, WS501D découpée.
    assert sae["WSA501D"]["placee_par_le_calcul"] is True and sae["WSA501D"]["placement_saisi"] is False
    assert len(sae["WS501D"]["phases"]) == 4 and all(p["origine"] == "livree" for p in sae["WS501D"]["phases"])
    phase = {"teacher_code": "ALO", "debut": "2026-11-12", "fin": "2026-11-13", "motif": "m"}
    assert admin.post("/generations/sae/odd/WS501D/phases", json=phase).status_code == 409
    assert admin.put("/generations/sae/odd/WSA310M/placement", json={"par_le_calcul": True, "motif": "m"}).status_code == 409


# ── Plafonds hebdomadaires ────────────────────────────────────────────


def test_les_plafonds_hebdomadaires_se_reglent_par_semestre(admin, generations_isolees):
    from cal_iut.solver.plafonds import ORIGINE, plafonds, plafonds_du_semestre

    depart = admin.get("/generations/plafonds/even").json()
    assert depart["plafonds"] == depart["origine"] == {"promo": 23, "alternants": 23, "enseignant": 26}
    assert depart["personnalise"] is False and depart["verrouille"] is None

    reponse = admin.put("/generations/plafonds/even", json={"promo": 22, "alternants": 23, "enseignant": 24})
    assert reponse.status_code == 200, reponse.text
    assert reponse.json()["plafonds"] == {"promo": 22, "alternants": 23, "enseignant": 24}
    assert reponse.json()["personnalise"] is True
    assert plafonds("even") == plafonds_du_semestre("S4") == {"promo": 22, "alternants": 23, "enseignant": 24}
    # Le semestre en service garde les siens.
    assert plafonds("odd") == plafonds_du_semestre("S1") == ORIGINE
    assert reglages.plafonds_hebdo(CONFIG) == {"even": {"promo": 22, "enseignant": 24}}

    for mauvais in ({"promo": 5}, {"enseignant": 31}, {"alternants": 0}):
        corps = {"promo": 23, "alternants": 23, "enseignant": 26, **mauvais}
        assert admin.put("/generations/plafonds/even", json=corps).status_code == 422, mauvais
    assert admin.put("/generations/plafonds/tout", json={"promo": 23, "alternants": 23, "enseignant": 26}).status_code == 422

    assert admin.delete("/generations/plafonds/even").json()["personnalise"] is False
    assert plafonds("even") == ORIGINE


def test_le_calcul_et_les_controles_lisent_les_plafonds_du_semestre(monkeypatch, tmp_path):
    from cal_iut import cli
    from cal_iut.solver import cpsat

    reglages.definir_plafonds_hebdo(CONFIG, "even", {"promo": 21, "enseignant": 25}, "admin")
    vus: dict = {}

    class _Solveur(cpsat.TimetableSolver):
        def __init__(self, config):
            vus.update(promo=config.fi_weekly_cap_slots, alternants=config.fc_weekly_cap_slots,
                       enseignant=config.teacher_weekly_cap_slots)
            raise SystemExit(0)

    monkeypatch.setattr(cli, "TimetableSolver", _Solveur)
    seances = tmp_path / "sessions.json"
    seances.write_text("[]", encoding="utf-8")
    with pytest.raises(SystemExit):
        cli.main(["solve", "--decomposed", "--semestre-group", "even", "--sessions", str(seances)])
    assert vus == {"promo": 21, "alternants": 23, "enseignant": 25}
    # Le plafond enseignant arrive bien jusqu'au solveur décomposé.
    import inspect

    assert "teacher_weekly_cap_slots=self.config.teacher_weekly_cap_slots" in inspect.getsource(
        cpsat.TimetableSolver.solve_decomposed
    )


def test_les_plafonds_d_un_semestre_en_service_ne_se_modifient_pas(admin, generations_isolees, monkeypatch):
    from types import SimpleNamespace

    from cal_iut.api import state

    class _Depot:
        def runs_en_service(self):
            return [(SimpleNamespace(id=1, semestre="ODD", parcours="MMI"), 3000)]

    monkeypatch.setattr(state, "get_repo", lambda: _Depot())
    assert "déjà en service" in admin.get("/generations/plafonds/odd").json()["verrouille"]
    corps = {"promo": 22, "alternants": 22, "enseignant": 24}
    assert admin.put("/generations/plafonds/odd", json=corps).status_code == 409
    assert admin.delete("/generations/plafonds/odd").status_code == 409


# ── Effectifs des groupes, capacité et type des salles (lot 5) ────────


def test_un_effectif_saisi_remplace_celui_du_fichier():
    from cal_iut.ingestion.config_loader import load_groups

    origine = {g.id: g.headcount for g in load_groups(CONFIG)}
    reglages.definir_effectif(CONFIG, "but1-td-ab", 34, "test")
    lus = {g.id: g.headcount for g in load_groups(CONFIG)}
    assert lus["but1-td-ab"] == 34
    assert {k: v for k, v in lus.items() if k != "but1-td-ab"} == {
        k: v for k, v in origine.items() if k != "but1-td-ab"
    }
    assert {g.id: g.headcount for g in load_groups(CONFIG, d_origine=True)} == origine
    with pytest.raises(reglages.ReglageInvalide):
        reglages.definir_effectif(CONFIG, "but1-td-ab", 0, "test")
    reglages.definir_effectif(CONFIG, "but1-td-ab", None, "test")
    assert {g.id: g.headcount for g in load_groups(CONFIG)} == origine


def test_la_capacite_et_le_type_saisis_remplacent_ceux_du_fichier():
    from cal_iut.ingestion.config_loader import load_rooms

    origine = {r.id: r for r in load_rooms(CONFIG)}
    reglages.definir_salle(CONFIG, "h005", {"capacity": 18, "room_type": "standard"}, "test")
    lues = {r.id: r for r in load_rooms(CONFIG)}
    assert (lues["h005"].capacity, lues["h005"].room_type.value) == (18, "standard")
    assert lues["h006"] == origine["h006"]
    assert {r.id: r for r in load_rooms(CONFIG, d_origine=True)} == origine
    reglages.definir_salle(CONFIG, "h005", None, "test")
    assert {r.id: r for r in load_rooms(CONFIG)} == origine


def test_regler_effectifs_et_salles_depuis_l_ecran(admin):
    etat = get_state()
    avant_salles, avant_groupes = etat.rooms, etat.groups
    try:
        lu = admin.get("/reglages").json()
        td = next(e for e in lu["effectifs"] if e["id"] == "but1-td-ab")
        assert td["effectif"] == td["origine"] and not td["modifie"]
        assert "reserve" not in lu["types_de_salle"] and "standard" in lu["types_de_salle"]

        r = admin.put("/reglages/effectifs/but1-td-ab", json={"effectif": 33})
        assert r.status_code == 200, r.text
        td = next(e for e in r.json()["effectifs"] if e["id"] == "but1-td-ab")
        assert (td["effectif"], td["modifie"]) == (33, True)
        assert next(g for g in get_state().groups if g.id == "but1-td-ab").headcount == 33
        assert admin.put("/reglages/effectifs/inconnu", json={"effectif": 33}).status_code == 404
        assert admin.put("/reglages/effectifs/but1-td-ab", json={"effectif": 0}).status_code == 422
        assert admin.delete("/reglages/effectifs/but1-td-ab").status_code == 200
        assert admin.delete("/reglages/effectifs/but1-td-ab").status_code == 404

        salle = next(s for s in lu["salles"] if s["id"] == "h005")
        r = admin.put("/reglages/salles/h005", json={"capacite": 20, "type": salle["type"], "placement_auto": False})
        assert r.status_code == 200, r.text
        apres = next(s for s in r.json()["salles"] if s["id"] == "h005")
        assert (apres["capacite"], apres["modifiee"], apres["placement_auto"]) == (20, True, False)
        assert apres["origine"]["capacite"] == salle["capacite"]
        en_service = next(x for x in get_state().rooms if x.id == "h005")
        assert (en_service.capacity, en_service.placement_auto) == (20, False)
        assert admin.put("/reglages/salles/h005", json={"capacite": 20, "type": "reserve"}).status_code == 422
        assert admin.put("/reglages/salles/h005", json={"capacite": 20, "type": "piscine"}).status_code == 422
        assert admin.put("/reglages/salles/inconnue", json={"capacite": 20, "type": "standard"}).status_code == 404
        assert admin.delete("/reglages/salles/h005").status_code == 200
        assert next(x for x in get_state().rooms if x.id == "h005").capacity == salle["capacite"]
        assert admin.delete("/reglages/salles/h005").status_code == 404
    finally:
        etat.rooms, etat.groups = avant_salles, avant_groupes


def test_la_generation_attribue_aussi_les_salles_ajoutees_a_l_ecran():
    from cal_iut import cli
    from cal_iut.api import custom_rooms
    from cal_iut.models.entities import Room, RoomType

    assert "annexe" not in {r.id for r in cli._salles_du_calcul(CONFIG)}
    custom_rooms.add_custom_room(Room(id="annexe", label="Annexe", capacity=40, room_type=RoomType.STANDARD))
    custom_rooms.set_room_override("h005", placement_auto=False)
    salles = {r.id: r for r in cli._salles_du_calcul(CONFIG)}
    assert salles["annexe"].capacity == 40
    assert salles["h005"].placement_auto is False


def test_une_regle_de_salle_saisie_passe_devant_celles_du_fichier():
    from cal_iut.ingestion.config_loader import load_room_assignment_rules
    from cal_iut.solver.rooms import _find_matching_rule, parse_room_rules

    def regle(code, type_seance, is_eval=False):
        return _find_matching_rule(parse_room_rules(load_room_assignment_rules(CONFIG)), code, type_seance, is_eval)

    avant_td, avant_tp = regle("WR104", "TD"), regle("WR104", "TP")
    avant_eval = regle("WR104", "TD", True)
    reglages.ajouter_regle_salle(
        CONFIG, {"course_code": "wr104", "session_types": ["TD"], "type_prefere": "tp_mac", "type_repli": "standard"}, "test"
    )
    apres = regle("WR104", "TD")
    assert [t.value for t in apres.preferred_room_types] == ["tp_mac"]
    assert [t.value for t in apres.fallback_room_types] == ["standard"]
    assert regle("WR104", "TP") == avant_tp
    assert regle("WR104", "TD", True) == avant_eval
    # Une nouvelle règle pour les mêmes séances remplace la précédente.
    reglages.ajouter_regle_salle(
        CONFIG, {"course_code": "WR104", "session_types": ["TD", "TP"], "type_prefere": "studio_av"}, "test"
    )
    saisies = reglages.regles_salles(CONFIG)
    assert [(s["course_code"], s["session_types"], s["type_prefere"]) for s in saisies] == [
        ("WR104", ["TD", "TP"], "studio_av")
    ]
    assert load_room_assignment_rules(CONFIG, d_origine=True) == load_room_assignment_rules(CONFIG)[:-1]
    assert reglages.retirer_regle_salle(CONFIG, saisies[0]["id"])
    assert regle("WR104", "TD") == avant_td
    with pytest.raises(reglages.ReglageInvalide):
        reglages.ajouter_regle_salle(CONFIG, {"course_code": "WR104", "session_types": [], "type_prefere": "amphi"}, "t")


def test_regler_la_salle_d_un_module_depuis_l_ecran(admin):
    etat = get_state()
    avant = etat.rooms, etat.groups, etat.room_rules
    try:
        corps = {"course_code": "WR104", "session_types": ["TD"], "type_prefere": "tp_mac", "type_repli": ""}
        r = admin.post("/reglages/regles-salles", json=corps)
        assert r.status_code == 201, r.text
        (saisie,) = r.json()["regles_salles"]
        assert (saisie["course_code"], saisie["type_prefere"]) == ("WR104", "tp_mac")
        assert get_state().room_rules[-1].course_code_patterns == ["WR104"]
        assert admin.post("/reglages/regles-salles", json={**corps, "type_prefere": "reserve"}).status_code == 422
        assert admin.post("/reglages/regles-salles", json={**corps, "session_types": []}).status_code == 422
        assert admin.delete(f"/reglages/regles-salles/{saisie['id']}").status_code == 200
        assert admin.delete(f"/reglages/regles-salles/{saisie['id']}").status_code == 404
        # Salles nommées, dans l'ordre : « H.103, sinon H.005 » (TP de WR207).
        nommee = {"course_code": "WR104", "session_types": ["TP"], "salles": ["h103", "h005"]}
        r = admin.post("/reglages/regles-salles", json=nommee)
        assert r.status_code == 201, r.text
        (saisie,) = r.json()["regles_salles"]
        assert saisie["salles"] == ["h103", "h005"]
        regle = get_state().room_rules[-1]
        assert regle.preferred_room_ids == ["h103", "h005"]
        assert [t.value for t in regle.preferred_room_types] == ["tp_anglais", "tp_standard"]
        from cal_iut.solver.rooms import salles_voulues

        assert salles_voulues(get_state().rooms, regle) == ["h103", "h005"]
        assert admin.post("/reglages/regles-salles", json={**nommee, "salles": ["inconnue"]}).status_code == 422
        assert admin.post("/reglages/regles-salles", json={**nommee, "salles": []}).status_code == 422
        assert admin.delete(f"/reglages/regles-salles/{saisie['id']}").status_code == 200
        assert all(r.course_code_patterns != ["WR104"] or r.is_eval is None for r in get_state().room_rules)
    finally:
        etat.rooms, etat.groups, etat.room_rules = avant


# ── Événements à date fixe et semaines des alternants (lot 6) ─────────


def test_un_evenement_saisi_s_ajoute_a_ceux_du_fichier_et_un_livre_se_retire():
    from cal_iut.ingestion.planning_loader import load_fixed_events

    racine = CONFIG.parents[1]
    avant = load_fixed_events(racine)
    reglages.ajouter(
        CONFIG, "evenements_fixes",
        {"parcours": ["*"], "date": "2027-02-11", "slots": [3, 4], "motif": "Forum des métiers"}, "test",
    )
    reglages.ajouter(
        CONFIG, "evenements_fixes",
        {"parcours": ["BUT1"], "date": "2027-02-12", "slots": [0], "motif": "Photo de promo"}, "test",
    )
    apres = load_fixed_events(racine)
    assert len(apres) == len(avant) + 2
    forum = next(e for e in apres if e.label == "Forum des métiers")
    assert forum.slots == [3, 4] and forum.day.isoformat() == "2027-02-11"
    assert {"BUT1", "BUT3-DEV-FC"} <= set(forum.parcours_keys)
    assert next(e for e in apres if e.label == "Photo de promo").parcours_keys == ["BUT1"]

    import json

    livre = json.loads((racine / "contraintes" / "10_dates_fixes.json").read_text(encoding="utf-8"))["evenements"][0]
    assert reglages.retirer(CONFIG, "evenements_fixes", reglages.cle_evenement(livre), livree=True)
    assert len(load_fixed_events(racine)) == len(avant) + 1


def test_les_semaines_des_alternants_se_completent_et_se_retirent():
    from cal_iut.ingestion.constraints_loader import load_alternance_presence_json, semaines_iut_livrees

    chemin = CONFIG.parents[1] / "contraintes" / "03_calendrier_alternance_officiel.json"
    origine = {tuple(p.parcours_keys): set(p.presence_dates) for p in load_alternance_presence_json(chemin)}
    assert {tuple(p.parcours_keys): set(p.presence_dates) for p in load_alternance_presence_json(chemin, CONFIG)} == origine

    reglages.ajouter_presence_alternants(CONFIG, {"annee": "BUT3", "debut": "2027-07-05", "fin": "2027-07-11"}, "test")
    premiere = semaines_iut_livrees(chemin)["BUT2"][0]
    assert reglages.retirer(CONFIG, "presence_alternants", reglages.cle_presence("BUT2", premiere["debut"]), livree=True)
    lues = {tuple(p.parcours_keys): set(p.presence_dates) for p in load_alternance_presence_json(chemin, CONFIG)}
    but3 = next(k for k in lues if k[0].startswith("BUT3"))
    but2 = next(k for k in lues if k[0].startswith("BUT2"))
    assert {d.isoformat() for d in lues[but3] - origine[but3]} == {
        "2027-07-05", "2027-07-06", "2027-07-07", "2027-07-08", "2027-07-09"
    }
    assert {d.isoformat() for d in origine[but2] - lues[but2]} == set(premiere["dates"])
    for mauvaise in (
        {"annee": "BUT1", "debut": "2027-07-05", "fin": "2027-07-09"},
        {"annee": "BUT2", "debut": "2027-07-09", "fin": "2027-07-05"},
        {"annee": "BUT2", "debut": "2027-07-10", "fin": "2027-07-11"},
    ):
        with pytest.raises(reglages.ReglageInvalide):
            reglages.ajouter_presence_alternants(CONFIG, mauvaise, "test")


def test_regler_evenements_et_semaines_des_alternants_depuis_l_ecran(admin):
    etat = get_state()
    avant = etat.student_presences, etat.teacher_availability, etat.calendar
    try:
        lu = admin.get("/reglages").json()
        assert "BUT1" in lu["parcours"] and lu["evenements_fixes"] and lu["presences_alternants"]

        corps = {"parcours": "BUT1", "date": "2027-02-12", "slots": [0, 1], "motif": "Photo de promo"}
        r = admin.post("/reglages/evenements-fixes", json=corps)
        assert r.status_code == 201, r.text
        saisi = next(e for e in r.json()["evenements_fixes"] if e["motif"] == "Photo de promo")
        assert (saisi["origine"], saisi["parcours"], saisi["slots"]) == ("ajoutee", "BUT1", [0, 1])
        assert admin.post("/reglages/evenements-fixes", json={**corps, "parcours": "BUT9"}).status_code == 422
        assert admin.post("/reglages/evenements-fixes", json={**corps, "motif": ""}).status_code == 422
        r = admin.delete("/reglages/evenements-fixes", params={"cle": saisi["cle"], "origine": "ajoutee"})
        assert r.status_code == 200 and len(r.json()["evenements_fixes"]) == len(lu["evenements_fixes"])
        livre = lu["evenements_fixes"][0]
        r = admin.delete("/reglages/evenements-fixes", params={"cle": livre["cle"], "origine": "livree"})
        assert r.status_code == 200 and len(r.json()["evenements_fixes"]) == len(lu["evenements_fixes"]) - 1

        r = admin.post("/reglages/presences-alternants", json={"annee": "BUT3", "debut": "2027-07-05", "fin": "2027-07-09"})
        assert r.status_code == 201, r.text
        periode = next(p for p in r.json()["presences_alternants"] if p["debut"] == "2027-07-05")
        assert (periode["origine"], periode["jours"]) == ("ajoutee", 5)
        but3 = next(p for p in get_state().student_presences if p.parcours_keys[0].startswith("BUT3"))
        assert "2027-07-07" in {d.isoformat() for d in but3.presence_dates}
        assert admin.post(
            "/reglages/presences-alternants", json={"annee": "BUT1", "debut": "2027-07-05", "fin": "2027-07-09"}
        ).status_code == 422
        r = admin.delete("/reglages/presences-alternants", params={"cle": periode["cle"]})
        assert r.status_code == 200
        assert admin.delete("/reglages/presences-alternants", params={"cle": periode["cle"]}).status_code == 404
    finally:
        etat.student_presences, etat.teacher_availability, etat.calendar = avant


# ── Cours hors maquette (lot 6) ───────────────────────────────────────


def test_un_cours_hors_maquette_saisi_devient_des_seances():
    avant = _seances("even", "WX2ATEL")
    assert avant == []
    reglages.ajouter_cours_hors_maquette(
        CONFIG,
        {"code": "wx2atel", "nom": "Atelier sérigraphie", "semestre": "S2", "parcours": "BUT1",
         "teacher_code": "VMA", "teacher_nom": "Mariot", "teacher_prenom": "Valérie",
         "cm": 1, "td": 2, "tp": 0, "groupes_td": 4, "groupes_tp": 8},
        "test",
    )
    seances = _seances("even", "WX2ATEL")
    par_type: dict[str, int] = {}
    for s in seances:
        par_type[s.session_type.value] = par_type.get(s.session_type.value, 0) + 1
    assert par_type == {"CM": 1, "TD": 8}
    assert {e.code for s in seances for e in s.teachers} == {"VMA"}
    assert {s.course_name for s in seances} == {"Atelier sérigraphie"}
    with pytest.raises(reglages.ReglageInvalide):
        reglages.ajouter_cours_hors_maquette(
            CONFIG, {"code": "WX2ATEL", "nom": "Bis", "semestre": "S2", "parcours": "BUT1", "teacher_code": "VMA", "td": 1},
            "test",
        )
    for mauvais in (
        {"code": "A B", "nom": "x", "teacher_code": "VMA", "td": 1},
        {"code": "WX2B", "nom": "", "teacher_code": "VMA", "td": 1},
        {"code": "WX2B", "nom": "x", "teacher_code": "VMA"},
        {"code": "WX2B", "nom": "x", "teacher_code": "", "td": 1},
    ):
        with pytest.raises(reglages.ReglageInvalide):
            reglages.ajouter_cours_hors_maquette(CONFIG, {"semestre": "S2", "parcours": "BUT1", **mauvais}, "test")


def test_ajouter_un_cours_hors_maquette_depuis_l_ecran(admin, generations_isolees, monkeypatch):
    lu = admin.get("/generations/cours-hors-maquette/even").json()
    assert lu["verrouille"] is None and lu["semestres"]["S2"] == ["BUT1"] and lu["enseignants"]
    assert all(p.startswith("BUT2") for p in lu["semestres"]["S4"])
    enseignant = lu["enseignants"][0]
    corps = {
        "code": "WX2ATEL", "nom": "Atelier sérigraphie", "semestre": "S2", "parcours": "BUT1",
        "teacher_code": enseignant["code"], "teacher_nom": enseignant["nom"], "teacher_prenom": enseignant["prenom"],
        "cm": 0, "td": 2, "tp": 0,
    }
    r = admin.post("/generations/cours-hors-maquette/even", json=corps)
    assert r.status_code == 201, r.text
    (ajoute,) = [c for c in r.json()["cours"] if c["origine"] == "ajoutee"]
    assert (ajoute["code"], ajoute["td"]) == ("WX2ATEL", 2)
    assert len(_seances("even", "WX2ATEL")) == 8  # 2 TD × 4 groupes de TD
    assert admin.post("/generations/cours-hors-maquette/even", json=corps).status_code == 422
    assert admin.post("/generations/cours-hors-maquette/even", json={**corps, "code": "WX2B", "parcours": "BUT2-DEV-FI"}).status_code == 422
    assert admin.delete(f"/generations/cours-hors-maquette/even/{ajoute['id']}").status_code == 200
    assert _seances("even", "WX2ATEL") == []
    assert admin.delete(f"/generations/cours-hors-maquette/even/{ajoute['id']}").status_code == 404

    from types import SimpleNamespace

    from cal_iut.api import state

    class _Depot:
        def runs_en_service(self):
            return [(SimpleNamespace(id=1, semestre="ODD", parcours="MMI"), 3000)]

    monkeypatch.setattr(state, "get_repo", lambda: _Depot())
    lu = admin.get("/generations/cours-hors-maquette/odd").json()
    assert "déjà en service" in lu["verrouille"]
    assert any(c["code"] == "WR100BU" and c["origine"] == "livree" for c in lu["cours"])
    assert admin.post("/generations/cours-hors-maquette/odd", json={**corps, "semestre": "S1"}).status_code == 409


# ── Années universitaires (lot 7) ─────────────────────────────────────

ANNEE_2027 = {
    "rentree": "2027-08-30", "fin_impair": "2028-01-28", "debut_pair": "2028-01-31", "fin": "2028-06-30",
    "vacances": [
        {"nom": "Toussaint", "debut": "2027-10-25", "fin": "2027-10-29"},
        {"nom": "Noël", "debut": "2027-12-20", "fin": "2027-12-31"},
        {"nom": "Hiver", "debut": "", "fin": ""},
    ],
    "feries": [{"date": "2027-11-11", "nom": "Armistice 1918"}, {"date": "2028-05-01", "nom": ""}],
}


def test_l_annee_d_origine_redonne_exactement_le_calendrier_en_service():
    from cal_iut.calendar import academic, annees

    construit = annees.construire(annees.annee_d_origine())
    en_service = academic.build_default_calendar_2026_2027()
    assert construit.teaching_mondays == en_service.teaching_mondays
    assert construit.blocked_dates == en_service.blocked_dates
    assert construit.holidays == en_service.holidays


def test_les_feries_d_une_annee_sont_calcules():
    from datetime import date

    from cal_iut.calendar import annees

    assert annees._paques(2027) == date(2027, 3, 28) and annees._paques(2028) == date(2028, 4, 16)
    proposes = {j["date"]: j["nom"] for j in annees.feries_proposes("2027-2028")}
    assert proposes["2028-04-17"] == "Lundi de Pâques" and proposes["2028-05-25"] == "Ascension"
    assert "2027-12-25" not in proposes  # un samedi
    proposition = annees.proposition("2027-2028")
    assert (proposition["rentree"], proposition["debut_pair"]) == ("2027-08-30", "2028-01-31")


def test_une_annee_saisie_est_validee_puis_donne_son_calendrier():
    from datetime import date

    from cal_iut.calendar import annees

    propre = annees.valider("2027-2028", ANNEE_2027)
    assert [v["nom"] for v in propre["vacances"]] == ["Toussaint", "Noël"]
    assert propre["feries"][1] == {"date": "2028-05-01", "nom": "Jour férié"}
    calendrier = annees.construire(propre)
    assert calendrier.teaching_mondays[0] == date(2027, 8, 30)
    assert date(2027, 10, 25) not in calendrier.teaching_mondays  # Toussaint : semaine entière en vacances
    assert date(2027, 11, 8) in calendrier.teaching_mondays and date(2027, 11, 11) in calendrier.holidays
    for label, donnees, message in (
        ("2026-2027", ANNEE_2027, "ne se modifient pas"),
        ("2027-2029", ANNEE_2027, "s'écrit"),
        ("2027-2028", {**ANNEE_2027, "fin_impair": "2028-02-15"}, "se suivre"),
        ("2027-2028", {**ANNEE_2027, "rentree": "2027-06-01"}, "rentrée"),
        ("2027-2028", {**ANNEE_2027, "vacances": [{"nom": "Noël", "debut": "2027-12-31", "fin": "2027-12-20"}]}, "après la fin"),
        ("2027-2028", {**ANNEE_2027, "vacances": [
            {"nom": "A", "debut": "2027-12-20", "fin": "2027-12-27"}, {"nom": "B", "debut": "2027-12-27", "fin": "2027-12-31"},
        ]}, "se chevauchent"),
        ("2027-2028", {**ANNEE_2027, "feries": [{"date": "2029-05-01"}]}, "n'est pas dans l'année"),
    ):
        with pytest.raises(annees.AnneeInvalide, match=message):
            annees.valider(label, donnees)


def test_preparer_une_annee_depuis_l_ecran(admin):
    lu = admin.get("/reglages/annees").json()
    assert [a["label"] for a in lu["annees"]] == ["2026-2027"] and lu["annees"][0]["origine"]
    assert (lu["annees"][0]["semaines"], lu["proposition"]["label"]) == (38, "2027-2028")
    assert admin.put("/reglages/annees/2026-2027", json=ANNEE_2027).status_code == 422
    assert admin.put("/reglages/annees/2028-2029", json=ANNEE_2027).status_code == 422
    r = admin.put("/reglages/annees/2027-2028", json=ANNEE_2027)
    assert r.status_code == 200, r.text
    preparee = r.json()["annees"][1]
    assert (preparee["label"], preparee["origine"], preparee["rentree"]) == ("2027-2028", False, "2027-08-30")
    assert preparee["semaines"] > 30 and preparee["semaines_impair"] + preparee["semaines_pair"] >= preparee["semaines"]
    assert r.json()["proposition"]["label"] == "2028-2029"
    # Rien ne change pour le planning en service.
    from cal_iut.calendar import academic

    assert academic.build_default_calendar_2026_2027().year_label == "2026-2027"
    assert admin.delete("/reglages/annees/2027-2028").status_code == 200
    assert admin.delete("/reglages/annees/2027-2028").status_code == 404


def test_passer_a_une_autre_annee_change_le_calendrier_de_l_application(admin):
    from datetime import date

    from cal_iut.api import state
    from cal_iut.calendar import academic

    assert admin.post("/reglages/annees/2027-2028/utiliser").status_code == 404
    assert admin.put("/reglages/annees/2027-2028", json=ANNEE_2027).status_code == 200
    reglages.definir_dates_semestre(CONFIG, "even", "2027-02-08", "2027-06-25", "test")
    assert admin.post("/reglages/annees/2026-2027/utiliser").status_code == 422  # déjà celle-là

    r = admin.post("/reglages/annees/2027-2028/utiliser")
    assert r.status_code == 200, r.text
    assert r.json()["en_cours"] == "2027-2028"
    assert [a["en_cours"] for a in r.json()["annees"]] == [False, True]

    calendrier = academic.build_default_calendar_2026_2027()
    assert calendrier.year_label == "2027-2028"
    assert calendrier.teaching_mondays[0] == date(2027, 8, 30)
    assert date(2027, 10, 25) not in calendrier.teaching_mondays  # Toussaint saisie
    assert state.etat_principal().calendar.year_label == "2027-2028"
    # La semaine de la rentrée reste la semaine 2 du département, comme en 2026.
    assert academic.department_week_number(date(2027, 8, 30)) == 2
    assert academic.periode_des_cours(calendrier, "odd") == (date(2027, 8, 30), date(2028, 1, 28))
    assert academic.periode_des_cours(calendrier, "even") == (date(2028, 1, 31), date(2028, 6, 30))
    # Les dates saisies pour l'année quittée ne suivent pas.
    assert academic.periodes_saisies() == {}
    assert academic.fin_des_alternants("odd") is None
    periode = admin.get("/generations/periode/even").json()
    assert (periode["debut"], periode["fin"]) == ("2028-01-31", "2028-06-30")

    # L'année utilisée ne se retire pas ; on revient à celle d'origine.
    assert admin.delete("/reglages/annees/2027-2028").status_code == 422
    r = admin.post("/reglages/annees/2026-2027/utiliser")
    assert r.status_code == 200 and r.json()["en_cours"] == "2026-2027"
    retour = academic.build_default_calendar_2026_2027()
    assert retour.year_label == "2026-2027" and retour.teaching_mondays[0] == date(2026, 8, 31)
    assert academic.department_week_number(date(2026, 8, 31)) == 2
    assert academic.fin_des_alternants("odd") == date(2027, 3, 12)


def test_l_annee_ne_change_pas_tant_qu_un_planning_est_en_service(admin, monkeypatch):
    from types import SimpleNamespace

    from cal_iut.api import state
    from cal_iut.calendar import academic

    assert admin.put("/reglages/annees/2027-2028", json=ANNEE_2027).status_code == 200

    class _Depot:
        def runs_en_service(self):
            return [(SimpleNamespace(id=1, semestre="ODD", parcours="MMI"), 3000)]

    monkeypatch.setattr(state, "get_repo", lambda: _Depot())
    assert "en service" in admin.get("/reglages/annees").json()["verrou"]
    r = admin.post("/reglages/annees/2027-2028/utiliser")
    assert r.status_code == 409 and "numéro de semaine" in r.json()["detail"]
    assert academic.build_default_calendar_2026_2027().year_label == "2026-2027"
    # Préparer ou corriger une année qui n'est pas utilisée reste permis.
    assert admin.put("/reglages/annees/2027-2028", json=ANNEE_2027).status_code == 200


def test_un_brouillon_d_avant_le_changement_d_annee_ne_se_publie_plus(admin):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    from cal_iut.api import brouillons

    ancien = SimpleNamespace(created_at=datetime.now(timezone.utc) - timedelta(hours=1))
    assert brouillons.calcule_avec_le_calendrier_actuel(ancien)  # jamais changé d'année
    assert admin.put("/reglages/annees/2027-2028", json=ANNEE_2027).status_code == 200
    assert admin.post("/reglages/annees/2027-2028/utiliser").status_code == 200
    assert not brouillons.calcule_avec_le_calendrier_actuel(ancien)
    recent = SimpleNamespace(created_at=datetime.now(timezone.utc) + timedelta(seconds=5))
    assert brouillons.calcule_avec_le_calendrier_actuel(recent)
    # Corriger l'année utilisée périme aussi les brouillons calculés avant.
    assert admin.put("/reglages/annees/2027-2028", json=ANNEE_2027).status_code == 200
    assert not brouillons.calcule_avec_le_calendrier_actuel(
        SimpleNamespace(created_at=datetime.now(timezone.utc) - timedelta(seconds=5))
    )
    # Revenu à l'année d'origine, les brouillons d'avant restent périmés.
    assert admin.post("/reglages/annees/2026-2027/utiliser").status_code == 200
    assert not brouillons.calcule_avec_le_calendrier_actuel(ancien)


def test_les_donnees_se_lisent_encore_avec_une_autre_annee(admin):
    """Les fichiers livrés portent des dates de 2026-2027 : avec une autre
    année, elles tombent hors calendrier et sont ignorées, sans erreur."""
    assert admin.put("/reglages/annees/2027-2028", json=ANNEE_2027).status_code == 200
    assert admin.post("/reglages/annees/2027-2028/utiliser").status_code == 200
    from cal_iut.ingestion.pipeline import run_ingestion

    resultat = run_ingestion(CONFIG, semestre_group="odd")
    assert resultat.sessions
    assert admin.get("/reglages").status_code == 200
    assert admin.get("/generations/periode/odd").json()["debut"] == "2027-08-30"


# ── Préférences du calcul : première semaine, journées des enseignants ──


def test_la_premiere_semaine_et_les_journees_a_une_seance_se_reglent_par_semestre(admin, generations_isolees):
    from cal_iut.solver.journee_enseignant import poids_du_groupe
    from cal_iut.solver.premiere_semaine import premiere_semaine_fi_du_groupe

    depart = admin.get("/generations/preferences/even").json()
    assert depart["premiere_semaine_fi"] == depart["origine"]["premiere_semaine_fi"] == 0
    assert depart["journee_a_une_seance"] == depart["origine"]["journee_a_une_seance"] == 60
    assert depart["personnalise"] is False and depart["verrouille"] is None
    # À l'écran on choisit une date : le lundi de chaque semaine proposable.
    assert depart["lundis"][:3] == ["2027-02-01", "2027-02-08", "2027-02-15"]
    assert admin.get("/generations/preferences/odd").json()["origine"]["premiere_semaine_fi"] == 1

    reponse = admin.put("/generations/preferences/even", json={"premiere_semaine_fi": 1, "journee_a_une_seance": 0})
    assert reponse.status_code == 200, reponse.text
    assert reponse.json()["premiere_semaine_fi"] == 1 and reponse.json()["journee_a_une_seance"] == 0
    assert reponse.json()["personnalise"] is True
    assert premiere_semaine_fi_du_groupe("even", CONFIG) == 1 and poids_du_groupe("even", CONFIG) == 0
    assert premiere_semaine_fi_du_groupe("odd", CONFIG) == 1 and poids_du_groupe("odd", CONFIG) == 60

    # Revenir à la valeur d'origine d'un champ efface son réglage.
    admin.put("/generations/preferences/even", json={"premiere_semaine_fi": 0, "journee_a_une_seance": 0})
    assert reglages.premiere_semaine_fi(CONFIG) == {} and reglages.poids_journee_a_une_seance(CONFIG) == {"even": 0}

    for mauvais in ({"premiere_semaine_fi": 9}, {"premiere_semaine_fi": -1}, {"journee_a_une_seance": 301}):
        corps = {"premiere_semaine_fi": 0, "journee_a_une_seance": 60, **mauvais}
        assert admin.put("/generations/preferences/even", json=corps).status_code == 422, mauvais
    assert admin.get("/generations/preferences/tout").status_code == 422

    assert admin.delete("/generations/preferences/even").json()["personnalise"] is False
    assert poids_du_groupe("even", CONFIG) == 60


def test_le_poids_des_journees_etirees_se_regle_par_semestre(admin, generations_isolees):
    """04/12/2026 : la préférence « pas de journée d'enseignant étirée »
    (PR 294) n'avait qu'une clé de réglage, sans écran."""
    from cal_iut.solver.journee_enseignant import poids_etiree_du_groupe

    depart = admin.get("/generations/preferences/even").json()
    assert depart["journee_etiree"] == depart["origine"]["journee_etiree"] == 40
    assert depart["personnalise"] is False

    corps = {"premiere_semaine_fi": 0, "journee_a_une_seance": 60, "journee_etiree": 80}
    reponse = admin.put("/generations/preferences/even", json=corps)
    assert reponse.status_code == 200, reponse.text
    assert reponse.json()["journee_etiree"] == 80 and reponse.json()["personnalise"] is True
    assert poids_etiree_du_groupe("even", CONFIG) == 80 and poids_etiree_du_groupe("odd", CONFIG) == 40

    # Un écran pas encore rechargé n'envoie pas ce champ : le poids reste.
    admin.put("/generations/preferences/even", json={"premiere_semaine_fi": 0, "journee_a_une_seance": 60})
    assert poids_etiree_du_groupe("even", CONFIG) == 80

    for mauvais in (301, -1):
        assert admin.put("/generations/preferences/even", json={**corps, "journee_etiree": mauvais}).status_code == 422
    assert poids_etiree_du_groupe("even", CONFIG) == 80

    # Revenir à la valeur d'origine efface le réglage.
    reponse = admin.put("/generations/preferences/even", json={**corps, "journee_etiree": 40})
    assert reglages.poids_journee_etiree(CONFIG) == {} and reponse.json()["personnalise"] is False

    admin.put("/generations/preferences/even", json={**corps, "journee_etiree": 0})
    assert admin.delete("/generations/preferences/even").json()["journee_etiree"] == 40


def test_les_preferences_d_un_semestre_en_service_ne_se_modifient_pas(admin, generations_isolees, monkeypatch):
    from types import SimpleNamespace

    from cal_iut.api import state

    class _Depot:
        def runs_en_service(self):
            return [(SimpleNamespace(id=1, semestre="ODD", parcours="MMI"), 3000)]

    monkeypatch.setattr(state, "get_repo", lambda: _Depot())
    assert "déjà en service" in admin.get("/generations/preferences/odd").json()["verrouille"]
    corps = {"premiere_semaine_fi": 2, "journee_a_une_seance": 10}
    assert admin.put("/generations/preferences/odd", json=corps).status_code == 409
    assert admin.delete("/generations/preferences/odd").status_code == 409


def test_la_journee_des_etudiants_et_le_debut_des_alternants_se_reglent_par_semestre(admin, generations_isolees):
    """02/12/2026 : « condenser les cours, privilégier les élèves », pas de
    lundi 8 h ni de vendredi après-midi, les alternants après le 12 mars.
    Chaque choix fait pour ce semestre se règle à l'écran pour les suivants."""
    from cal_iut.solver.journee_etudiant import ORIGINE, preferences_du_groupe

    depart = admin.get("/generations/journee-etudiants/even").json()
    assert depart["valeurs"] == depart["origine"]
    assert depart["valeurs"]["lundi_8h"] == ORIGINE.lundi_8h and depart["valeurs"]["parcours_sans_8h"] == ["BUT3-DEV-FC"]
    assert depart["personnalise"] is False and depart["verrouille"] is None
    assert (depart["poids_maxi"], depart["plafond_mini"], depart["plafond_maxi"]) == (500, 3, 6)
    # Un début par parcours en alternance, déduit tant que rien n'est saisi.
    assert depart["debuts"] == {"BUT2-CREACOM-FC": None, "BUT3-CREACOM-FC": None, "BUT3-DEV-FC": None}
    assert "BUT1" in depart["parcours"]
    try:
        valeurs = {**depart["valeurs"], "lundi_8h": 300, "parcours_sans_8h": ["BUT3-DEV-FC", "BUT3-CREACOM-FC"]}
        reponse = admin.put(
            "/generations/journee-etudiants/even",
            json={"valeurs": valeurs, "debuts": {"BUT3-DEV-FC": "2027-03-15", "BUT2-CREACOM-FC": ""}},
        )
        assert reponse.status_code == 200, reponse.text
        regle = reponse.json()
        assert regle["valeurs"]["lundi_8h"] == 300 and regle["personnalise"] is True
        assert regle["valeurs"]["parcours_sans_8h"] == ["BUT3-CREACOM-FC", "BUT3-DEV-FC"]
        assert regle["debuts"] == {"BUT2-CREACOM-FC": None, "BUT3-CREACOM-FC": None, "BUT3-DEV-FC": "2027-03-15"}
        assert preferences_du_groupe("even", CONFIG).lundi_8h == 300
        assert preferences_du_groupe("odd", CONFIG) == ORIGINE
        # Seul ce qui diffère de l'origine est gardé.
        assert set(reglages.journee_etudiant(CONFIG)["even"]) == {"lundi_8h", "parcours_sans_8h"}
        assert reglages.debuts_alternants(CONFIG) == {"even": {"BUT3-DEV-FC": "2027-03-15"}}

        for mauvais in (
            {"valeurs": {"lundi_8h": 501}},
            {"valeurs": {"plafond_autres": 7}},
            {"valeurs": {"inconnue": 1}},
            {"valeurs": {"parcours_sans_8h": ["BUT9"]}},
            {"valeurs": {}, "debuts": {"BUT1": "2027-03-15"}},
            {"valeurs": {}, "debuts": {"BUT3-DEV-FC": "15 mars"}},
        ):
            assert admin.put("/generations/journee-etudiants/even", json=mauvais).status_code == 422, mauvais
        assert admin.get("/generations/journee-etudiants/tout").status_code == 422
    finally:
        fin = admin.delete("/generations/journee-etudiants/even").json()
    assert fin["personnalise"] is False and fin["valeurs"] == fin["origine"]
    assert reglages.journee_etudiant(CONFIG) == {} and reglages.debuts_alternants(CONFIG) == {}


def test_une_sae_absente_du_fichier_de_l_etablissement_est_listee(admin, generations_isolees, monkeypatch):
    """WSA610D (MMI Prévi du 02/12/2026) : arrivée dans la maquette après le
    fichier des dates, elle doit pouvoir être datée ou confiée au calcul."""
    from cal_iut.api import generations_routes

    d_origine = generations_routes._modules_du_groupe

    def avec_une_sae_nouvelle(groupe: str) -> dict:
        modules = dict(d_origine(groupe))
        if groupe == "even":
            modules["WSA610D"] = {
                "code": "WSA610D", "nom": "Portfolio", "semestre": "S6", "parcours": "BUT3-DEV-FC",
                "types": {"TD": 5}, "enseignants": [],
            }
        return modules

    monkeypatch.setattr(generations_routes, "_modules_du_groupe", avec_une_sae_nouvelle)
    sae = {s["code"]: s for s in admin.get("/generations/sae/even").json()["sae"]}
    assert (sae["WSA610D"]["parcours"], sae["WSA610D"]["seances"]) == ("BUT3-DEV-FC", 5)
    assert sae["WSA610D"]["placee_par_le_calcul"] is False
    # Un module ordinaire n'y entre pas.
    assert not any(code.startswith("WR") for code in sae)
    assert "WSA610D" not in {s["code"] for s in admin.get("/generations/sae/odd").json()["sae"]}
