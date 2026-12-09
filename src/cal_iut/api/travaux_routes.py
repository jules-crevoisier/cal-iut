"""Demandes de calcul et ouvriers : routes d'administration et routes de l'ouvrier.

- `/travaux` (administrateur) : poser une demande, la suivre, l'annuler,
  créer et révoquer des ouvriers ;
- `/travaux/worker/*` (jeton d'ouvrier `calw_…`, jamais le cookie) :
  prendre une demande, télécharger les données, donner signe de vie,
  déposer le résultat.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from cal_iut.api import accounts
from cal_iut.generation import poste, taches, travaux

router = APIRouter(prefix="/travaux", dependencies=[Depends(accounts.require_role("admin"))])
router_ouvrier = APIRouter(prefix="/travaux/worker")


class DemandeRequest(BaseModel):
    semestre_group: str
    tentatives: int | None = None
    heures: float | None = None
    weeks: int | None = None
    fi_max_week: int | None = None
    spread_weight: int | None = None
    arret_si_complet: bool | None = None
    referent_sae_strict: bool | None = None


class WorkerRequest(BaseModel):
    nom: str


def _par(request: Request) -> str:
    utilisateur = getattr(request.state, "user", None)
    return getattr(utilisateur, "email", None) or "administrateur"


@router.get("")
def etat() -> dict:
    return {"demandes": travaux.lister_demandes(), "workers": travaux.lister_workers()}


@router.post("", status_code=201)
def poser_demande(body: DemandeRequest, request: Request) -> dict:
    try:
        return travaux.creer_demande(body.model_dump(), _par(request))
    except travaux.TravauxErreur as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{demande_id}/annuler")
def annuler(demande_id: str) -> dict:
    try:
        return travaux.annuler_demande(demande_id)
    except travaux.TravauxErreur as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/workers", status_code=201)
def creer_ouvrier(body: WorkerRequest, request: Request) -> dict:
    try:
        worker, jeton = travaux.creer_worker(body.nom, _par(request))
    except travaux.TravauxErreur as exc:
        raise HTTPException(422, str(exc)) from exc
    return {**worker, "jeton": jeton}


@router.delete("/workers/{worker_id}")
def revoquer_ouvrier(worker_id: str) -> dict:
    if not travaux.revoquer_worker(worker_id):
        raise HTTPException(404, "Ouvrier introuvable.")
    return {"ok": True}


# ── Côté ouvrier ───────────────────────────────────────────────────────


def ouvrier_connecte(request: Request) -> dict:
    entete = request.headers.get("Authorization") or ""
    worker = travaux.worker_depuis_jeton(entete[len("Bearer "):].strip()) if entete.startswith("Bearer ") else None
    if worker is None:
        raise HTTPException(401, "Jeton d'ouvrier absent ou révoqué.")
    return worker


class ResultatRequest(BaseModel):
    semestre_group: str
    placements: list[dict[str, object]]
    status: str = "FEASIBLE"
    objective_value: int | None = None
    gap_penalty: int = 0
    resume: dict | None = None


class EchecRequest(BaseModel):
    erreur: str


@router_ouvrier.post("/prendre")
def prendre(worker: dict = Depends(ouvrier_connecte)) -> dict:
    demande = travaux.prendre(worker["id"])
    return {"demande": demande}


@router_ouvrier.get("/{demande_id}/dossier")
def dossier(demande_id: str, worker: dict = Depends(ouvrier_connecte)) -> Response:
    """Les données de calcul (elles contiennent des données d'enseignants) :
    seulement pour l'ouvrier à qui la demande est confiée."""
    if travaux.demande_de_l_ouvrier(worker["id"], demande_id) is None:
        raise HTTPException(403, "Cette demande n'est pas confiée à cet ouvrier.")
    return Response(poste.exporter(), media_type="application/zip", headers={"Cache-Control": "no-store"})


@router_ouvrier.post("/{demande_id}/battement")
def battement(demande_id: str, worker: dict = Depends(ouvrier_connecte)) -> dict:
    return {"statut": travaux.battement(worker["id"], demande_id)}


@router_ouvrier.post("/{demande_id}/resultat", status_code=201)
def resultat(demande_id: str, body: ResultatRequest, worker: dict = Depends(ouvrier_connecte)) -> dict:
    if travaux.demande_de_l_ouvrier(worker["id"], demande_id) is None:
        raise HTTPException(403, "Cette demande n'est pas confiée à cet ouvrier.")
    from cal_iut.api.brouillons import ImportRefuse, importer

    try:
        recu = importer(
            body.semestre_group, body.placements, status=body.status,
            objective_value=body.objective_value, gap_penalty=body.gap_penalty,
        )
    except ImportRefuse as exc:
        travaux.conclure(worker["id"], demande_id, run_id=None, resume=None, erreur=f"Brouillon refusé : {exc}")
        raise HTTPException(409, str(exc)) from exc
    travaux.conclure(worker["id"], demande_id, run_id=recu.get("run_id"), resume=body.resume, erreur=None)
    return recu


@router_ouvrier.post("/{demande_id}/echec")
def echec(demande_id: str, body: EchecRequest, worker: dict = Depends(ouvrier_connecte)) -> dict:
    try:
        travaux.conclure(worker["id"], demande_id, run_id=None, resume=None, erreur=body.erreur or "Échec du calcul")
    except travaux.TravauxErreur as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True}


__all__ = ["router", "router_ouvrier", "taches"]
