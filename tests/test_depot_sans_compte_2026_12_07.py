"""La base livrée dans le dépôt ne contient aucun compte (07/12/2026).

La fusion #293 avait emporté la base d'un essai local : un compte
administrateur de test et un brouillon importé. Le dépôt est public et cette
base sert de graine à l'image Docker : elle ne doit porter ni compte ni jeton.
"""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

RACINE = Path(__file__).resolve().parents[1]


def _version_du_depot(chemin: str, tmp_path: Path) -> Path | None:
    """Le fichier tel qu'il est enregistré dans git (les tests écrivent dans
    la copie de travail)."""
    resultat = subprocess.run(["git", "show", f"HEAD:{chemin}"], cwd=RACINE, capture_output=True, check=False)
    if resultat.returncode != 0:
        return None
    copie = tmp_path / Path(chemin).name
    copie.write_bytes(resultat.stdout)
    return copie


def test_la_base_du_depot_n_a_aucun_compte(tmp_path):
    base = _version_du_depot("data/state/cal-iut.db", tmp_path)
    if base is None:  # archive sans git
        return
    with sqlite3.connect(base) as connexion:
        for table in ("users", "email_tokens", "mcp_keys"):
            assert connexion.execute(f"select count(*) from {table}").fetchone()[0] == 0, table


def test_les_liens_de_relecture_ne_sont_pas_dans_le_depot():
    suivis = subprocess.run(
        ["git", "ls-files", "data/state/relectures.json"], cwd=RACINE, capture_output=True, text=True, check=False
    )
    assert suivis.stdout.strip() == ""
