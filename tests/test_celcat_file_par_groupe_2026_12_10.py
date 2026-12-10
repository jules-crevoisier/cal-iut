"""PTUT par TP : les évènements `<id>@TP A` n'étaient jamais mis en file.

Signalement du 10/12/2026 : la PR 299 éclate une séance commune à plusieurs
groupes en une entrée par groupe, mais la comparaison et la mise en file
continuaient d'utiliser l'identifiant nu, que le worker purge ensuite. 42
évènements de la PTUT WS301D n'étaient créés par personne. Même relevé : des
suppressions sans `group_id` restaient en file sans aucun message.
"""

from __future__ import annotations

import pytest
from celcat_sync_helpers import (  # type: ignore[import-not-found]
    SEMAINE,
    activer_saisie,
    jobs_en_attente,
    monter_planning,
    place,
    restaurer_etat,
    seance,
    snapshot_etat,
    vider_file,
)
from test_celcat_rpc import FaussePage  # type: ignore[import-not-found]

from cal_iut.api.state import get_state
from cal_iut.celcat import planification
from cal_iut.celcat.etat import charger, sauver
from cal_iut.celcat.file_attente import enfiler
from cal_iut.celcat.logs import tous as logs_tous
from cal_iut.celcat.mapping import EntreeCelcat, eclater_par_groupe
from cal_iut.celcat.nuit import _consommer_file
from cal_iut.celcat.ops import _group_id_celcat, apres_ecriture_planning

SID = "commune"
AB = f"{SID}@TD AB"
CD = f"{SID}@TD CD"


@pytest.fixture
def commune(db_isole):
    etat = get_state()
    ancien = snapshot_etat(etat)
    s = seance(SID)
    s.group_ids = ["but1-td-ab", "but1-td-cd"]
    client = monter_planning([(s, place(s))])
    activer_saisie(client)
    vider_file()
    yield client
    restaurer_etat(etat, ancien)


def _gid(groupe: str) -> int:
    s = seance("x", groupe=groupe)
    gid = _group_id_celcat(s)
    assert gid is not None
    return gid


def _journal(lignes: dict[str, tuple[int, int]]) -> None:
    doc = charger()
    doc["journal"] = {
        sid: {"session_id": sid, "event_id": str(eid), "group_id": str(gid), "semaine": str(SEMAINE)}
        for sid, (eid, gid) in lignes.items()
    }
    sauver(doc)


def _lignes(evenements: list[dict]) -> list[dict]:
    etat = get_state()
    return planification.lignes(
        etat,
        semaine=SEMAINE,
        semaine_celcat=planification.indice_celcat_de_semaine(etat, SEMAINE),
        evenements=evenements,
    )


def _evenement(event_id: int, groupe: str) -> dict:
    etat = get_state()
    return {
        "event_id": event_id,
        "semaine": planification.indice_celcat_de_semaine(etat, SEMAINE),
        "jour": 0,
        "heure_debut": "08:00",
        "module": "WR101 Cours",
        "groupe": f"BUT MMI S1 {groupe}",
        "salle": "H.101",
        "categorie": "[TD]",
    }


def test_eclatement_retire_le_bloquant_plusieurs_groupes() -> None:
    entree = EntreeCelcat(
        session_id="x", semaine=1, jour=1, heure_debut="08:00", heure_fin="09:30",
        code_enseignant="X", salle="H.101", code_module="M", type_seance=4,
        type_seance_nom="TD", groupe="TD AB, TD CD", semestre="S1", lundi="2026-09-07",
        bloquants=["plusieurs groupes (TD AB, TD CD) : Celcat n'en ouvre qu'un à la fois", "autre"],
    )
    assert [e.bloquants for e in eclater_par_groupe(entree)] == [["autre"], ["autre"]]


def test_la_comparaison_donne_une_ligne_par_groupe(commune) -> None:
    lignes = _lignes([])
    assert sorted(l["session_id"] for l in lignes) == [AB, CD]
    jobs = planification.jobs_depuis_lignes(lignes, semaine=SEMAINE, group_id_pour_nom=lambda n: 1)
    assert sorted(j["session_id"] for j in jobs) == [AB, CD]


def test_les_evenements_de_chaque_groupe_sont_reconnus(commune) -> None:
    """Sans cela, celui du second groupe ressortait « en trop », à supprimer."""
    lignes = _lignes([_evenement(1, "TD AB"), _evenement(2, "TD CD")])
    assert sorted((l["session_id"], l["celcat"]["event_id"]) for l in lignes) == [(AB, 1), (CD, 2)]
    assert "en_trop_celcat" not in {l["statut"] for l in lignes}


def test_une_modification_du_planning_enfile_un_job_par_groupe(commune) -> None:
    apres_ecriture_planning(SID, "update")
    assert sorted((j["action"], j["session_id"]) for j in jobs_en_attente()) == [
        ("create", AB), ("create", CD),
    ]


def test_un_evenement_deja_saisi_sous_l_identifiant_nu_est_modifie(commune) -> None:
    """Jamais un doublon à côté d'un évènement que le journal connaît."""
    _journal({SID: (555, _gid("but1-td-ab"))})
    apres_ecriture_planning(SID, "update")
    jobs = {j["session_id"]: j for j in jobs_en_attente()}
    assert (jobs[AB]["action"], jobs[AB]["event_id"]) == ("update", 555)
    assert jobs[CD]["action"] == "create"


def test_retirer_la_seance_supprime_les_evenements_de_chaque_groupe(commune) -> None:
    ab, cd = _gid("but1-td-ab"), _gid("but1-td-cd")
    _journal({AB: (11, ab), CD: (22, cd)})
    apres_ecriture_planning(SID, "delete")
    assert sorted((j["session_id"], j["event_id"], j["group_id"]) for j in jobs_en_attente()) == [
        (AB, 11, ab), (CD, 22, cd),
    ]


def test_suppression_d_une_seance_disparue_garde_le_group_id_du_journal(commune) -> None:
    _journal({"effacee": (33, 1661972)})
    apres_ecriture_planning("effacee", "delete")
    assert [(j["event_id"], j.get("group_id")) for j in jobs_en_attente()] == [(33, 1661972)]


def test_suppression_incomplete_est_signalee_et_reste_en_file(commune) -> None:
    enfiler({"action": "delete", "session_id": "orpheline", "event_id": 44})
    bilan = _consommer_file(FaussePage(), charger(), base="test", production_autorisee=False)
    assert [sid for sid, _ in bilan.ignores] == ["orpheline"]
    assert any(
        l["kind"] == "blocked" and l["session_id"] == "orpheline" and "44" in l["motif"]
        for l in logs_tous()
    )
    assert [j["session_id"] for j in jobs_en_attente()] == ["orpheline"]
