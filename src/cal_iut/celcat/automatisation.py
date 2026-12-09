"""Saisie Celcat automatique à 100 % (demande de Jules, 09/12/2026).

Deux interrupteurs, tous deux FERMÉS par défaut : ils élargissent ce qui
s'écrit dans le vrai Celcat, donc ils ne s'ouvrent qu'avec l'accord de Jules.

- `CAL_IUT_CELCAT_AUTO_SEMAINES=on` : plus besoin de cocher les semaines dans
  l'onglet « Celcat ». Le balayage de nuit reprend CHAQUE nuit toutes les
  semaines du planning servi qui ne sont pas passées (la comparaison rend le
  balayage idempotent : il ne crée que ce qui manque et ne corrige que les
  écarts), et les créations ne sont plus différées sous prétexte que la
  semaine n'est ni cochée ni « posée ». Sans ça, une salle libre un mercredi
  de janvier restait libre pour les autres départements tant que personne ne
  cochait la semaine (A.018, 27/01/2027).
- `CAL_IUT_CELCAT_REATTRIBUTION_SALLE=on` : une salle prise par un autre
  département est remplacée par une salle libre et compatible (voir
  `salles_prises.py`). Fermé : on signale seulement, avec la salle proposée.
"""

from __future__ import annotations

import os
from typing import Any

_VRAI = {"on", "1", "true", "oui", "yes"}


def _actif(nom: str) -> bool:
    return os.environ.get(nom, "").strip().lower() in _VRAI


def auto_semaines_actif() -> bool:
    return _actif("CAL_IUT_CELCAT_AUTO_SEMAINES")


def reattribution_salle_active() -> bool:
    return _actif("CAL_IUT_CELCAT_REATTRIBUTION_SALLE")


def semaines_a_balayer(state: Any, passees: set[int]) -> set[int]:
    """Indices (semaines du planning) portant au moins une séance placée,
    hors semaines passées."""
    return {
        int(p.week)
        for p in getattr(state, "timetable", []) or []
        if getattr(p, "week", None) is not None
    } - set(passees)


# Motifs qui disent « réessaie plus tard » : réseau, VPN, session Celcat
# expirée, surcharge. Tout le reste (ressource introuvable, droits, salle
# sans équivalent) ne se réglera pas en réessayant.
_MARQUES_TRANSITOIRES = (
    "timeout", "timed out", "délai", "connection", "connexion", "reset by peer",
    "502", "503", "504", "bad gateway", "temporarily", "session expir", "reconnect",
    "vpn", "net::err", "429", "too many requests",
)


def echec_transitoire(motif: str) -> bool:
    bas = (motif or "").lower()
    return any(m in bas for m in _MARQUES_TRANSITOIRES)


def qualifier_echec(motif: str) -> str:
    """Préfixe lisible pour le journal : l'équipe voit d'un coup d'œil si le
    robot réessaiera seul ou si un geste humain est attendu."""
    if echec_transitoire(motif):
        return f"[transitoire, nouvel essai automatique] {motif}"
    return f"[à traiter par un humain] {motif}"
