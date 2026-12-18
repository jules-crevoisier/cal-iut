"""Poids de la préférence « pas de journée à une seule séance » pour les
enseignants, par groupe de semestres.

Le calcul évite qu'un enseignant vienne une journée pour un seul créneau
d'1 h 30 (cf. `objectives.add_journee_a_une_seance_penalties`). C'est une
préférence : son poids se compare à celui d'un trou dans la journée des
étudiants (100). Sans réglage il vaut 60, donc on ne crée pas un trou pour
regrouper un enseignant. 0 coupe la préférence. Il se règle par groupe de
semestres (cf. `ingestion/reglages.py`), comme les plafonds.

Même chose pour « pas de journée étirée » (cf.
`objectives.add_journee_etiree_penalties`) : chaque créneau vide au-delà du
premier dans la journée d'un enseignant coûte `ORIGINE_ETIREE` (40). Deux
créneaux vides coûtent donc moins qu'une venue pour une seule séance (60) et
qu'un trou d'étudiants (100) : on ne crée ni l'un ni l'autre pour resserrer
une journée, on la resserre quand c'est gratuit ou presque.
"""

from __future__ import annotations

from pathlib import Path

_CONFIG = Path(__file__).resolve().parents[3] / "data" / "config"

ORIGINE = 60
ORIGINE_ETIREE = 40
ORIGINE_JOURS_PRESENCE = 100
MAXI = 300


def valider(valeur: object) -> int:
    """Le poids saisi. `ValueError` avec un message à afficher."""
    if isinstance(valeur, bool) or not isinstance(valeur, int) or not 0 <= valeur <= MAXI:
        raise ValueError(f"Le poids doit être un nombre entier entre 0 et {MAXI}.")
    return valeur


def poids_du_groupe(groupe: str | None, config_dir: Path | None = None) -> int:
    """Le poids en vigueur pour ce groupe (« odd », « even »)."""
    if not groupe:
        return ORIGINE
    try:
        from cal_iut.ingestion import reglages

        saisi = reglages.poids_journee_a_une_seance(config_dir or _CONFIG).get(str(groupe).lower())
        return ORIGINE if saisi is None else valider(saisi)
    except Exception:  # noqa: BLE001 — un réglage illisible ne doit pas empêcher de calculer
        return ORIGINE


def poids_du_semestre(semestre: str | None, config_dir: Path | None = None) -> int:
    """Idem, à partir d'un semestre (« S2 »)."""
    if not semestre:
        return ORIGINE
    from cal_iut.calendar.academic import groupe_du_semestre

    return poids_du_groupe(groupe_du_semestre(semestre), config_dir)


def poids_etiree_du_groupe(groupe: str | None, config_dir: Path | None = None) -> int:
    """Le poids d'un créneau vide de trop, pour ce groupe (« odd », « even »)."""
    if not groupe:
        return ORIGINE_ETIREE
    try:
        from cal_iut.ingestion import reglages

        saisi = reglages.poids_journee_etiree(config_dir or _CONFIG).get(str(groupe).lower())
        return ORIGINE_ETIREE if saisi is None else valider(saisi)
    except Exception:  # noqa: BLE001 — un réglage illisible ne doit pas empêcher de calculer
        return ORIGINE_ETIREE


def poids_etiree_du_semestre(semestre: str | None, config_dir: Path | None = None) -> int:
    """Idem, à partir d'un semestre (« S2 »)."""
    if not semestre:
        return ORIGINE_ETIREE
    from cal_iut.calendar.academic import groupe_du_semestre

    return poids_etiree_du_groupe(groupe_du_semestre(semestre), config_dir)


def poids_jours_presence_du_groupe(groupe: str | None, config_dir: Path | None = None) -> int:
    """Le poids d'un jour de présence d'un enseignant « journée compacte »,
    pour ce groupe (« odd », « even »). Voir
    `objectives.add_jours_presence_penalties`."""
    if not groupe:
        return ORIGINE_JOURS_PRESENCE
    try:
        from cal_iut.ingestion import reglages

        saisi = reglages.poids_jours_presence(config_dir or _CONFIG).get(str(groupe).lower())
        return ORIGINE_JOURS_PRESENCE if saisi is None else valider(saisi)
    except Exception:  # noqa: BLE001 — un réglage illisible ne doit pas empêcher de calculer
        return ORIGINE_JOURS_PRESENCE


def poids_jours_presence_du_semestre(semestre: str | None, config_dir: Path | None = None) -> int:
    """Idem, à partir d'un semestre (« S2 »)."""
    if not semestre:
        return ORIGINE_JOURS_PRESENCE
    from cal_iut.calendar.academic import groupe_du_semestre

    return poids_jours_presence_du_groupe(groupe_du_semestre(semestre), config_dir)
