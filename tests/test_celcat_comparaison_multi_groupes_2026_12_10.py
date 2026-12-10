"""PTUT sur plusieurs TP : la comparaison et le balayage éclatent aussi.

PR 299 n'éclatait que les entrées Celcat ; la comparaison gardait
l'identifiant nu, si bien qu'aucun job `<id>@TP A` n'était mis en file
(10/12/2026)."""
from types import SimpleNamespace

from celcat_sync_helpers import GROUPES, SEMAINE, place, seance
from cal_iut.celcat.comparaison import comparer
from cal_iut.celcat.mapping import SEPARATEUR_GROUPE, EntreeCelcat, eclater_par_groupe
from cal_iut.celcat.planification import contexte, jobs_depuis_lignes, placements_eclates

TPS = ["but2-dev-fi-tp-a", "but2-dev-fi-tp-b", "but2-dev-fi-tp-c"]


def _etat():
    s = seance("WS301D-S3-PTUT-CUSTOM2-x", groupe=TPS[0], code="WS301D")
    s.group_ids = list(TPS)
    p = place(s)
    p.group_ids = list(TPS)
    from pathlib import Path
    cfg = Path(__file__).resolve().parents[1] / "data" / "config"
    return SimpleNamespace(
        groups=GROUPES, timetable=[p, place(seance("autre-1"), week=SEMAINE)],
        sessions_by_id={s.id: s}, config_dir=cfg,
    ), s


def test_placements_eclates_un_par_tp():
    etat, s = _etat()
    ids = [p.session_id for p in placements_eclates(etat)]
    assert ids[:3] == [f"{s.id}{SEPARATEUR_GROUPE}TP {x}" for x in "ABC"]
    assert ids[3] == "autre-1"
    assert [p.group_ids for p in placements_eclates(etat)][:3] == [[g] for g in TPS]


def test_contexte_une_entree_par_tp():
    etat, s = _etat()
    ctx = contexte(etat)
    assert ctx.groupes_celcat[f"{s.id}@TP B"].endswith("TP B")
    assert s.id not in ctx.groupes_celcat


def test_comparaison_donne_un_job_create_par_tp():
    etat, s = _etat()
    ctx = contexte(etat)
    lignes = comparer(
        placements=placements_eclates(etat), evenements=[], semaine=SEMAINE, semaine_celcat=SEMAINE,
        groupes_celcat=ctx.groupes_celcat, salles_celcat=ctx.salles_celcat,
        codes_celcat=None, types_seance=ctx.types_seance,
    )
    jobs = jobs_depuis_lignes(lignes, semaine=SEMAINE, group_id_pour_nom=lambda n: None)
    creations = sorted(j["session_id"] for j in jobs if j["action"] == "create" and j["session_id"].startswith(s.id))
    assert creations == [f"{s.id}@TP {x}" for x in "ABC"]


def test_eclatement_retire_le_bloquant_plusieurs_groupes():
    e = EntreeCelcat(
        session_id="X", semaine=1, jour=1, heure_debut="08:00", heure_fin="09:30",
        code_enseignant="X", salle="", code_module="", type_seance="PTUT", type_seance_nom="PTUT",
        groupe="TP A, TP B", semestre="S3", lundi="2026-09-07", course_code="WS301D",
        bloquants=["plusieurs groupes (TP A, TP B) : Celcat n'en ouvre qu'un à la fois", "autre"],
    )
    for sortie in eclater_par_groupe(e):
        assert sortie.bloquants == ["autre"]


def test_evenements_par_tp_deja_crees_ne_sont_ni_en_trop_ni_a_supprimer():
    """Une fois un évènement par TP créé (journal tenu par `@TP`), la
    comparaison ne propose aucune suppression ni aucune création."""
    etat, s = _etat()
    ctx = contexte(etat)
    evenements = [
        {"event_id": 900 + i, "semaine": SEMAINE, "jour": 0, "heure_debut": "08:00",
         "groupe": f"BUT MMI S3 TP {x}", "module": "WS301D", "salle": ""}
        for i, x in enumerate("ABC")
    ]
    journal = {f"{s.id}@TP {x}": 900 + i for i, x in enumerate("ABC")}
    lignes = comparer(
        placements=placements_eclates(etat)[:3], evenements=evenements,
        semaine=SEMAINE, semaine_celcat=SEMAINE,
        groupes_celcat=ctx.groupes_celcat, salles_celcat=ctx.salles_celcat,
        codes_celcat=None, types_seance=ctx.types_seance, journal=journal,
    )
    assert not [l for l in lignes if l["statut"] == "en_trop_celcat"]
    assert not [l for l in lignes if l["statut"] == "absente_celcat"]
    jobs = jobs_depuis_lignes(lignes, semaine=SEMAINE, group_id_pour_nom=lambda n: None)
    assert not [j for j in jobs if j["action"] == "delete" or j["action"] == "create"]
