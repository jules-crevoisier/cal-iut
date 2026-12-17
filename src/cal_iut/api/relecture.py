"""Lien de relecture d'un brouillon, à donner aux enseignants (04/12/2026).

Demande de Kyllian Bresson : avant de publier le semestre pair, « faire
vérifier la cohérence pédagogique aux enseignants », avec « un lien à leur
passer pour qu'ils voient l'ensemble du planning + le leur ». Un brouillon
n'est lisible que par un admin (`api/brouillons.py`) ; le publier le mettrait
dans les agendas des étudiants. Ce lien montre le brouillon en lecture seule,
sans compte, dans les vues publiques habituelles (Vue Promo, vue d'un
enseignant).

- Un lien par groupe de semestres (« even », « odd »). Partager un brouillon
  plus récent du même groupe garde le même lien : les enseignants n'ont pas à
  en recevoir un autre après chaque nouveau calcul.
- Le jeton est tiré au hasard et comparé en temps constant. Contrairement au
  `?t=` des liens publics, dont la seule présence suffit, il faut le
  connaître : un brouillon n'est pas fait pour être trouvé par hasard.
- Ce qui sort est la version PUBLIQUE du payload (`main.expurger_payload`) :
  ni mails, ni contraintes des enseignants, ni séances non placées.
- Arrêter le partage, supprimer ou publier le brouillon coupe le lien.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Response

_verrou = threading.Lock()


def _chemin() -> Path:
    return Path(__file__).resolve().parents[3] / "data" / "state" / "relectures.json"


def _lire() -> dict[str, dict[str, object]]:
    try:
        contenu = json.loads(_chemin().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(contenu, dict):
        return {}
    return {
        str(groupe): dict(entree)
        for groupe, entree in contenu.items()
        if isinstance(entree, dict) and entree.get("jeton") and isinstance(entree.get("run_id"), int)
    }


def _ecrire(partages: dict[str, dict[str, object]]) -> None:
    chemin = _chemin()
    chemin.parent.mkdir(parents=True, exist_ok=True)
    provisoire = chemin.with_suffix(".tmp")
    provisoire.write_text(json.dumps(partages, ensure_ascii=False, indent=2), encoding="utf-8")
    provisoire.replace(chemin)


def partages() -> dict[int, dict[str, object]]:
    """`{run_id: {jeton, groupe, cree_le, par}}` des brouillons partagés."""
    return {
        int(entree["run_id"]): {**entree, "groupe": groupe}  # type: ignore[call-overload]
        for groupe, entree in _lire().items()
    }


def partager(run_id: int, groupe: str, par: str) -> dict[str, object]:
    """Partage ce brouillon. Le lien du groupe, s'il existe, est gardé et
    montre désormais ce brouillon."""
    with _verrou:
        tout = _lire()
        ancien = tout.get(groupe) or {}
        entree = {
            "jeton": str(ancien.get("jeton") or secrets.token_urlsafe(18)),
            "run_id": run_id,
            "cree_le": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "par": par,
        }
        tout[groupe] = entree
        _ecrire(tout)
    return {**entree, "groupe": groupe}


def arreter(run_id: int) -> bool:
    """Coupe le lien de ce brouillon. Un prochain partage tirera un nouveau jeton."""
    with _verrou:
        tout = _lire()
        restants = {g: e for g, e in tout.items() if e.get("run_id") != run_id}
        if len(restants) == len(tout):
            return False
        _ecrire(restants)
    return True


def duree_de_vie() -> timedelta:
    """Un lien de relecture expire (30 jours par défaut, `CAL_IUT_RELECTURE_JOURS`)
    à compter de son dernier partage : le jeton est dans l'URL, donc dans des
    historiques et des journaux. Re-partager le brouillon prolonge le lien."""
    try:
        jours = int(os.environ.get("CAL_IUT_RELECTURE_JOURS", "30"))
    except ValueError:
        jours = 30
    return timedelta(days=max(1, jours))


def _expire(entree: dict[str, object]) -> bool:
    try:
        cree = datetime.fromisoformat(str(entree["cree_le"]))
    except (KeyError, ValueError):
        return False
    if cree.tzinfo is None:
        cree = cree.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - cree > duree_de_vie()


def run_du_jeton(jeton: str) -> int | None:
    for entree in _lire().values():
        if secrets.compare_digest(str(entree["jeton"]).encode(), jeton.encode()):
            if _expire(entree):
                return None
            return int(entree["run_id"])  # type: ignore[call-overload]
    return None


# ── Mails de relecture, un par enseignant (15/12/2026) ────────────────

def _chemin_envois() -> Path:
    return Path(__file__).resolve().parents[3] / "data" / "state" / "relecture_envois.json"


def envois(run_id: int) -> dict[str, str]:
    """`{code: date ISO}` des mails de relecture déjà partis pour ce brouillon."""
    try:
        contenu = json.loads(_chemin_envois().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    pris = contenu.get(str(run_id)) if isinstance(contenu, dict) else None
    return {str(c): str(d) for c, d in pris.items()} if isinstance(pris, dict) else {}


def noter_envoi(run_id: int, code: str) -> None:
    with _verrou:
        try:
            contenu = json.loads(_chemin_envois().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            contenu = {}
        if not isinstance(contenu, dict):
            contenu = {}
        contenu.setdefault(str(run_id), {})[code] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        chemin = _chemin_envois()
        chemin.parent.mkdir(parents=True, exist_ok=True)
        provisoire = chemin.with_suffix(".tmp")
        provisoire.write_text(json.dumps(contenu, ensure_ascii=False, indent=2), encoding="utf-8")
        provisoire.replace(chemin)


def lien_personnel(base: str, code: str, jeton: str) -> str:
    """Même lien de relecture pour tous (le jeton du groupe), ouvert d'emblée
    sur la vue de l'enseignant : son code n'est pas un secret, le jeton si."""
    return f"{base.rstrip('/')}/#vue=prof&prof={code}&mode=prof&t=relecture&relecture={jeton}"


def texte_du_mail(nom: str, libelle: str, lien: str, seances: int, expire_jours: int) -> tuple[str, str, str]:
    """`(sujet, texte, html)` du mail de relecture d'un enseignant."""
    import html as _html

    e = _html.escape
    sujet = f"Relecture de votre emploi du temps — {libelle}"
    lignes = [
        f"Bonjour {nom},",
        "",
        f"Le planning du prochain semestre ({libelle}) est en préparation. Merci de le relire :",
        lien,
        "",
        f"Le lien ouvre votre planning ({seances} séance(s)) ; vous pouvez aussi voir celui des promos.",
        "ATTENTION : cette première relecture sert surtout à vérifier le bon ORDRE DES MODULES",
        "(quel module vient avant quel autre, et à peu près quand). Les créneaux précis (jours, heures, salles)",
        "ne sont PAS définitifs et seront encore ajustés. Ne prenez aucun engagement sur ces horaires.",
        "C'est une relecture, en lecture seule : rien n'est encore publié.",
        "Si l'ordre des modules ne vous convient pas, ou si vous voyez un oubli ou une indisponibilité à prendre en compte,",
        "répondez à ce mail (votre réponse arrive à Kyllian Bresson) ou appelez-le au 07 81 25 78 87.",
        f"Ce lien reste valable environ {expire_jours} jours.",
        "",
        "Cordialement,",
    ]
    html_body = (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#1a1a1a;line-height:1.5;">'
        f"<p>Bonjour {e(nom)},</p>"
        f"<p>Le planning du prochain semestre ({e(libelle)}) est en préparation. Merci de le relire :</p>"
        f'<p><a href="{e(lien)}">{e(lien)}</a></p>'
        f"<p>Le lien ouvre votre planning ({seances} séance(s)) ; vous pouvez aussi voir celui des promos.<br>"
        "C'est une relecture, en lecture seule : rien n'est encore publié.</p>"
        '<p style="background:#fff4d6;border-left:4px solid #e0a100;padding:8px 12px;">'
        "<strong>Cette première relecture sert surtout à vérifier le bon ordre des modules</strong> "
        "(quel module vient avant quel autre, et à peu près quand). Les créneaux précis (jours, heures, salles) "
        "<strong>ne sont pas définitifs</strong> et seront encore ajustés. Merci de ne prendre aucun engagement sur ces horaires.</p>"
        "<p>Si l'ordre des modules ne vous convient pas, ou si vous voyez un oubli ou une indisponibilité à prendre en compte, "
        "répondez à ce mail (votre réponse arrive à Kyllian Bresson) ou appelez-le au 07 81 25 78 87.</p>"
        f"<p>Ce lien reste valable environ {expire_jours} jours.</p>"
        "<p>Cordialement,</p></div>"
    )
    return sujet, "\n".join(lignes), html_body


# ── Lectures publiques ─────────────────────────────────────────────────

router = APIRouter(prefix="/relecture")

_INTROUVABLE = "Ce lien de relecture n'est plus valable."


def _brouillon(jeton: str):
    from cal_iut.api import brouillons

    run_id = run_du_jeton(jeton)
    if run_id is None:
        raise HTTPException(404, _INTROUVABLE)
    try:
        return brouillons.etat(run_id), brouillons.payload(run_id)
    except brouillons.BrouillonIntrouvable as exc:
        # Publié ou supprimé depuis : le lien ne mène plus nulle part.
        arreter(run_id)
        raise HTTPException(404, _INTROUVABLE) from exc


def _reponse(contenu: object) -> Response:
    from cal_iut.api import cache_http

    return Response(
        cache_http.serialiser_json(contenu),
        media_type="application/json",
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"},
    )


@router.get("/{jeton}/app-state")
def lire_le_brouillon_partage(jeton: str) -> Response:
    """Le brouillon partagé, sous la forme publique de `/app-state`."""
    from cal_iut.api import main as api

    _, contenu = _brouillon(jeton)
    return _reponse(api.expurger_payload(contenu))


@router.get("/{jeton}/timetable")
def lire_les_placements_du_brouillon_partage(
    jeton: str,
    group_id: str | None = None,
    teacher_code: str | None = None,
    room_id: str | None = None,
    week: int | None = None,
) -> Response:
    """Même réponse que `/timetable`, sur le brouillon partagé."""
    from cal_iut.api import main as api

    a_part, _ = _brouillon(jeton)
    return _reponse(api._calculer_timetable(group_id, teacher_code, room_id, week, state=a_part))
