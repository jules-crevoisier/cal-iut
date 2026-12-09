"""Séance commune à plusieurs TP (PTUT BUT2 DEV FI) : un évènement par TP.

Avant : le groupe « BUT MMI S3 TP A, TP B, TP C » n'existe pas côté Celcat,
d'où « groupe Celcat introuvable » à chaque passage (09/12/2026)."""
from cal_iut.celcat.mapping import SEPARATEUR_GROUPE, EntreeCelcat, eclater_par_groupe
from cal_iut.celcat.ecriture import _groupes_connus, _normaliser_groupe


def _entree(groupe: str) -> EntreeCelcat:
    return EntreeCelcat(
        session_id="WS301D-S3-PTUT-CUSTOM1-x", semaine=1, jour=1,
        heure_debut="08:00", heure_fin="09:30", code_enseignant="X", salle="",
        code_module="", type_seance="PTUT", type_seance_nom="PTUT",
        groupe=groupe, semestre="S3", lundi="2026-09-07", course_code="WS301D",
    )


def test_groupe_unique_inchange():
    e = _entree("TP A")
    assert eclater_par_groupe(e) == [e]


def test_multi_groupes_un_evenement_par_tp():
    sortie = eclater_par_groupe(_entree("TP A, TP B, TP C"))
    assert [e.groupe for e in sortie] == ["TP A", "TP B", "TP C"]
    assert [e.nom_groupe_celcat for e in sortie] == [
        "BUT MMI S3 TP A", "BUT MMI S3 TP B", "BUT MMI S3 TP C"]
    ids = [e.session_id for e in sortie]
    assert len(set(ids)) == 3
    assert all(i.startswith("WS301D-S3-PTUT-CUSTOM1-x" + SEPARATEUR_GROUPE) for i in ids)


def test_chaque_tp_est_dans_la_table():
    connus = {_normaliser_groupe(c) for c in _groupes_connus()}
    for e in eclater_par_groupe(_entree("TP A, TP B, TP C, TP D")):
        assert _normaliser_groupe(e.nom_groupe_celcat) in connus
