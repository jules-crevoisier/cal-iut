"""Tâche #45 : jeudi après-midi autorisé pour la FI en janvier (PAC en février)."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from cal_iut.api.main import (
    JEUDI_FI_JANVIER_AVERTISSEMENT,
    _avertissement_jeudi_fi_janvier,
    _jeudi_fi_en_janvier,
)
from cal_iut.calendar.academic import build_default_calendar_2026_2027, semester_week_offset


def _semaine_du_jeudi(cal, cible: date, semestre: str = "S1") -> int:
    offset = semester_week_offset(cal, semestre)
    for w in range(40):
        if cal.week_day_to_date(offset + w, 3) == cible:
            return w
    raise AssertionError(cible)


def _etat():
    return SimpleNamespace(calendar=build_default_calendar_2026_2027())


def _seance(parcours="S1-DEV-FI", semestre="S1", duree=1):
    return SimpleNamespace(parcours=parcours, semestre=semestre, duration_slots=duree)


def test_janvier_fi_avertit_sans_bloquer():
    etat = _etat()
    w = _semaine_du_jeudi(etat.calendar, date(2027, 1, 14))
    assert _jeudi_fi_en_janvier(etat, _seance(), w)
    assert _avertissement_jeudi_fi_janvier(etat, _seance(), w, 3, 3) == [JEUDI_FI_JANVIER_AVERTISSEMENT]


def test_matin_ou_autre_jour_sans_avertissement():
    etat = _etat()
    w = _semaine_du_jeudi(etat.calendar, date(2027, 1, 14))
    assert _avertissement_jeudi_fi_janvier(etat, _seance(), w, 3, 1) == []
    assert _avertissement_jeudi_fi_janvier(etat, _seance(), w, 2, 3) == []


def test_bloc_de_3h_commencant_le_matin_avertit():
    etat = _etat()
    w = _semaine_du_jeudi(etat.calendar, date(2027, 1, 14))
    assert _avertissement_jeudi_fi_janvier(etat, _seance(duree=3), w, 3, 2)


def test_novembre_reste_verrouille():
    etat = _etat()
    w = _semaine_du_jeudi(etat.calendar, date(2026, 11, 12))
    assert not _jeudi_fi_en_janvier(etat, _seance(), w)
    assert _avertissement_jeudi_fi_janvier(etat, _seance(), w, 3, 3) == []


def test_fc_jamais_concernee():
    etat = _etat()
    w = _semaine_du_jeudi(etat.calendar, date(2027, 1, 14))
    assert not _jeudi_fi_en_janvier(etat, _seance(parcours="BUT2-DEV-FC"), w)
