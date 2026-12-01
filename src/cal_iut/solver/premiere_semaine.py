"""Première semaine de cours des étudiants en formation initiale, par groupe
de semestres.

En septembre, la première semaine du semestre est une semaine d'accueil : les
cours commencent la semaine suivante. En février, il n'y a pas d'accueil : les
cours commencent dès la première semaine. Sans réglage, c'est donc la
semaine 1 pour le semestre impair et la semaine 0 pour le semestre pair
(numéros du calcul, la semaine 0 étant la première du semestre). La valeur se
règle par groupe de semestres (cf. `ingestion/reglages.py`).

Les alternants ne sont pas concernés : leur rentrée a sa propre date (cf.
`fc_rentree_first_week_by_parcours`).

SOURCE UNIQUE pour les deux solveurs, le rééquilibrage et le contrôle de
l'aperçu, comme `solver/plafonds.py` : une règle vérifiée à une valeur et
appliquée à une autre n'est pas une règle.
"""

from __future__ import annotations

from pathlib import Path

_CONFIG = Path(__file__).resolve().parents[3] / "data" / "config"

ORIGINE = {"odd": 1, "even": 0}
MAXI = 8


def valider(valeur: object) -> int:
    """La semaine saisie. `ValueError` avec un message à afficher."""
    if isinstance(valeur, bool) or not isinstance(valeur, int) or not 0 <= valeur <= MAXI:
        raise ValueError(f"La première semaine de cours doit être un nombre entier entre 0 et {MAXI}.")
    return valeur


def premiere_semaine_fi_du_groupe(groupe: str | None, config_dir: Path | None = None) -> int:
    """La première semaine de cours pour ce groupe (« odd », « even »)."""
    cle = str(groupe or "odd").lower()
    origine = ORIGINE.get(cle, 1)
    try:
        from cal_iut.ingestion import reglages

        saisie = reglages.premiere_semaine_fi(config_dir or _CONFIG).get(cle)
        return origine if saisie is None else valider(saisie)
    except Exception:  # noqa: BLE001 — un réglage illisible ne doit pas empêcher de calculer
        return origine


def premiere_semaine_fi(semestre: str | None, config_dir: Path | None = None) -> int:
    """Idem, à partir d'un semestre (« S2 »). Sans semestre : la semaine 1,
    comme avant ce réglage."""
    if not semestre:
        return 1
    from cal_iut.calendar.academic import groupe_du_semestre

    return premiere_semaine_fi_du_groupe(groupe_du_semestre(semestre), config_dir)
