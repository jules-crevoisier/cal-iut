"""Jeton MMI Previ transmis au backend par docker-compose (30/11/2026).

Signalement de Jules : « Je t'avais donne un jeton [...] il marche pas ».
En production, le jeton n'etait pas configure, et `docker-compose.yml`, qui
transmet les variables une par une, ne transmettait pas celle-ci : la poser
dans Dokploy en mode « Docker Compose » n'aurait rien change.
"""

from pathlib import Path

import yaml

from cal_iut.ingestion import mmi_previ

COMPOSE = Path(__file__).resolve().parents[1] / "docker-compose.yml"


def test_le_backend_recoit_le_jeton_sans_valeur_dans_le_depot() -> None:
    environnement = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["backend"][
        "environment"
    ]
    assert environnement.get(mmi_previ.VAR_JETON) == "${CAL_IUT_MMI_PREVI_JETON:-}"
