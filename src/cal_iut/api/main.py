"""API REST FastAPI — générateur d'emplois du temps IUT MMI Troyes."""

import hashlib
import logging
import os
import re
import sys
import threading
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC
from datetime import date as _date
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from cal_iut.api import occupations_externes
from cal_iut.api import (
    accounts,
    anti_aspiration,
    auth,
    cache_http,
    controle_doublons_hebdo,
    custom_rooms,
    custom_sessions,
    doublons,
    evaluations_validees,
    forced_pending,
    limiteur,
    mailer,
    pieces_jointes,
    revision,
    sauvegardes,
    sauvegardes_db,
    session_overrides,
)
from cal_iut.api.regen import RegenError, regen_and_persist, resolve_semestre
from cal_iut.api.schemas import (
    AdminUserListResponse,
    AdminUserResponse,
    AdminUserUpdateRequest,
    CalendrierSaeResponse,
    CelcatAutoriserCreationRequest,
    CelcatComparaisonResponse,
    CelcatCompteurs,
    CelcatCorrectionEnCoursResponse,
    CelcatCorrigerResponse,
    CelcatEntreeResponse,
    CelcatEtatResponse,
    CelcatExtraActionResponse,
    CelcatFileResponse,
    CelcatInstantaneDemandeResponse,
    CelcatInstantaneResponse,
    CelcatJournalReconcilierRequest,
    CelcatJournalReconcilierResponse,
    CelcatMappingRequest,
    CelcatMappingsResponse,
    CelcatPlanResponse,
    CelcatResyncResponse,
    CelcatSaisieActiveRequest,
    CelcatSaisieRequest,
    CelcatSaisieResponse,
    CelcatValiderRequest,
    CelcatWorkerRequest,
    ChangeRoomRequest,
    CompletionResponse,
    CreateRoomRequest,
    CreerEvenementRequest,
    CreerSeanceRequest,
    CreneauLibreResponse,
    CreneauxLibresResponse,
    DiffEntryResponse,
    DiffResponse,
    DoublonHebdoResponse,
    DoublonHebdoRunResponse,
    DoublonResponse,
    DoublonsListResponse,
    EchangeRequest,
    EchangeResponse,
    ExceptionCreateRequest,
    ExceptionResponse,
    FeedbackAnalysisResponse,
    ForcagePedagogiqueResponse,
    ForgotPasswordRequest,
    GroupMeta,
    IngestRequest,
    LissageApplicationRequest,
    LissageRequest,
    LoginRequest,
    McpKeyCreatedResponse,
    McpKeyCreateRequest,
    McpKeyListResponse,
    McpKeyResponse,
    MeResponse,
    MetaResponse,
    ModifierSeancePersonnaliseeRequest,
    MoveSessionRequest,
    NotificationConfigRequest,
    NotificationConfigResponse,
    PatchSeanceRequest,
    PlacementResponse,
    QualityResponse,
    RegenRequest,
    RegenResultResponse,
    ResetPasswordRequest,
    RoomMeta,
    SaeFenetreResponse,
    SaeJourResponse,
    SauvegardeListResponse,
    SauvegardeMeta,
    SeanceAPlacerResponse,
    SeancePlaceeAutoResponse,
    SeanceRefuseeResponse,
    SeancesAPlacerResponse,
    SendTeacherMailsRequest,
    SendTeacherMailsResponse,
    SignupRequest,
    SignupResponse,
    SlotSuggestionResponse,
    SolveRequest,
    ImageTacheResponse,
    TacheCreateRequest,
    TacheResponse,
    TacheUpdateRequest,
    TeacherMailPreviewListResponse,
    TeacherMailPreviewResponse,
    TeacherMailSendResultResponse,
    TimetableResponse,
    UpdateRoomRequest,
    ValidationResponse,
    WeightsResponse,
    YearMeta,
)
from cal_iut.api.state import get_repo, get_state
from cal_iut.api.validation import suggest_alternative_slots, validate_move
from cal_iut.api.verrou import ecriture_planning, verrou_planning
from cal_iut.calendar.academic import semester_week_offset, week_status
from cal_iut.celcat.fichiers import FichierEtatIllisible
from cal_iut.db.accounts_repository import AccountRepository
from cal_iut.db.models import CurrentPlacement, User
from cal_iut.db.session import get_db, portee_sessions
from cal_iut.export.formatter import build_export_rows, to_csv, to_json
from cal_iut.export.html_view import build_and_render
from cal_iut.feedback.weights import analyze_corrections, apply_learned_weights
from cal_iut.ingestion import surcharges_reference
from cal_iut.ingestion.config_loader import (
    load_groups,
    load_objective_weights,
    load_room_assignment_rules,
    load_room_reservations,
    load_rooms,
    load_teacher_availability,
    load_teacher_duos,
)
from cal_iut.ingestion.constraints_loader import load_all_constraints, merge_teacher_availability
from cal_iut.ingestion.pipeline import SEMESTRE_GROUP_ANCHOR, run_ingestion
from cal_iut.models.entities import Group, SessionType
from cal_iut.models.group_scope import expand_group_filter, related_group_ids
from cal_iut.models.session import SessionToPlace
from cal_iut.solver.cpsat import PlacedSession, SolverConfig, TimetableSolver
from cal_iut.solver.plafonds import plafonds as _plafonds_du_groupe
from cal_iut.solver.quality import compute_quality
from cal_iut.solver.rooms import (
    PlacedSessionWithRoom,
    assign_rooms,
    build_manual_conflict_map,
    parse_room_rules,
)


def _export_semestre(state) -> str:
    """Semestre servant de référence temporelle à l'export (dates, numéros de
    semaine). Même résolution que la régénération, réutilisée telle quelle."""
    from cal_iut.api.regen import resolve_semestre

    return resolve_semestre(state)


YEAR_DEFINITIONS: list[tuple[int, str, list[str]]] = [
    (1, "1re année (S1–S2)", ["S1", "S2"]),
    (2, "2e année (S3–S4)", ["S3", "S4"]),
    (3, "3e année (S5–S6)", ["S5", "S6"]),
]


def _parcours_for_year(parcours_list: list[str], year: int) -> list[str]:
    prefix = f"BUT{year}"
    return sorted(p for p in parcours_list if p == prefix or p.startswith(f"{prefix}-"))

logger = logging.getLogger(__name__)

CONFIG_DIR = Path(__file__).resolve().parents[3] / "data" / "config"
FRONTEND_DIST = Path(__file__).resolve().parents[3] / "frontend" / "dist"


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # Le session manager Streamable HTTP ne tourne PAS tout seul sur un
    # sous-app monté : le lifespan de l'hôte doit l'ouvrir (docs MCP v2).
    # `startup()` est appelé ICI plutôt qu'en `@app.on_event` : passer
    # `lifespan=` à FastAPI remplace les handlers on_event, et sans cet
    # appel le planning n'était plus restauré au démarrage.
    from cal_iut.mcp.server import mcp

    async with mcp.session_manager.run():
        startup()
        yield


# Schéma OpenAPI et pages `/docs`, `/redoc` de TOUTE l'appli : désactivés
# (audit du 29/09/2026, P2-5 — ils étaient publics : la carte complète des
# routes internes, sans compte). Seul le schéma de l'API v1 publique est
# servi, sous `/api/v1/openapi.json` et `/api/v1/docs`, avec les mêmes droits
# que ses données (cf. `api/v1.py`). `app.openapi()` reste appelable en local.
app = FastAPI(
    title="cal-iut API", version="1.0.0", lifespan=_lifespan, docs_url=None, redoc_url=None, openapi_url=None,
)

# Revue qualité du 31/08/2026 (système de comptes) : un mot de passe trop
# court (`Field(min_length=10)`) déclenche une 422 dont le corps par défaut
# de FastAPI/Pydantic renvoie le champ `input` = LA VALEUR SOUMISE TELLE
# QUELLE — le mot de passe en clair repart donc dans la réponse HTTP,
# capturable par les devtools, un historique de requêtes, ou un futur
# middleware de logs. Les champs sensibles sont donc caviardés avant que le
# corps d'erreur ne quitte le serveur, sans toucher au reste du
# comportement de validation (toujours 422, toujours le même message côté
# type d'erreur).
_CHAMPS_SENSIBLES_VALIDATION = {"password", "new_password"}


@app.exception_handler(RequestValidationError)
async def _erreurs_validation_sans_secret(request: Request, exc: RequestValidationError) -> JSONResponse:
    erreurs = []
    for erreur in exc.errors():
        erreur = dict(erreur)
        # `ctx.error` porte l'exception Python BRUTE d'un validateur custom
        # (ex. `_valider_email`, `schemas.py`) — non sérialisable en JSON,
        # `JSONResponse` (contrairement au `jsonable_encoder` par défaut de
        # FastAPI) ne sait pas l'encoder : trouvé en testant ce correctif
        # lui-même (500 sur un email malformé au lieu du 422 attendu).
        # `msg` porte déjà le texte utile, `ctx` est donc retiré plutôt que
        # converti — rien à en tirer côté client.
        erreur.pop("ctx", None)
        if any(str(segment) in _CHAMPS_SENSIBLES_VALIDATION for segment in erreur.get("loc", ())):
            erreur.pop("input", None)
            erreur["msg"] = "Valeur invalide."
        erreurs.append(erreur)
    return JSONResponse(status_code=422, content={"detail": erreurs})


@app.exception_handler(FichierEtatIllisible)
async def _fichier_etat_illisible(request: Request, exc: FichierEtatIllisible) -> JSONResponse:
    """Fichier d'état JSON tronqué (audit du 29/09/2026, P0-4) : mis de côté
    par `lire_json_etat`, l'action est refusée plutôt que de réécrire le
    fichier à partir de rien. 503 : l'erreur tient au serveur, pas à la
    requête, et se répare côté serveur (restaurer la copie)."""
    logger.error("%s", exc)
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@dataclass
class SolveJob:
    """
    Suivi d'un `/solve` lancé en arrière-plan (`POST /solve/async`). Un seul
    job actif à la fois — cohérent avec l'état applicatif global (un seul
    `AppState`, pas de session par utilisateur) : lancer un 2e job pendant
    qu'un premier tourne remplacerait le même état partagé de toute façon,
    donc autant l'interdire explicitement plutôt que produire une course.
    """

    job_id: str
    status: str  # "running" | "done" | "error"
    result: object = None  # TimetableResponse une fois terminé
    error_detail: str | None = None
    error_status: int = 500


_job_lock = threading.Lock()
_current_job: SolveJob | None = None


@dataclass
class RegenJob:
    """Suivi d'un `POST /regen/week` — même patron que `SolveJob`."""

    job_id: str
    status: str  # "running" | "done" | "error"
    result: object = None  # RegenResultResponse une fois terminé
    error_detail: str | None = None
    error_status: int = 500


_current_regen_job: RegenJob | None = None


def _calcul_long_en_cours() -> str | None:
    """Motif de refus si un solve, une régénération ou un calcul de lissage
    tourne déjà, sinon `None`. À appeler sous `_job_lock`.

    Ces trois calculs lisent un instantané du planning puis l'écrivent
    (ou le proposent) des minutes plus tard : deux en parallèle, et le
    second écrase le premier (audit 29/09/2026, P1-4)."""
    if _current_job is not None and _current_job.status == "running":
        return f"Un solve est déjà en cours (job {_current_job.job_id})"
    if _current_regen_job is not None and _current_regen_job.status == "running":
        return f"Une régénération est déjà en cours (job {_current_regen_job.job_id})"
    if _current_lissage_job is not None and _current_lissage_job.status == "running":
        return f"Un lissage est déjà en cours de calcul (job {_current_lissage_job.job_id})"
    return None

class _GZipSaufMcp:
    """Compression gzip de toutes les réponses d'au moins 1 Ko, SAUF `/mcp`.

    `/app-state` partait en clair : ≈ 590 Ko de JSON, ≈ 48 Ko une fois
    compressé. `/mcp` est écarté par prudence : le transport Streamable HTTP
    peut répondre en flux, et un client MCP n'annonce pas toujours ce qu'il
    sait décompresser — rien à gagner à y toucher. Le pixel de suivi des
    mails (`image/gif`) et les flux `text/event-stream` sont déjà exclus par
    Starlette lui-même (`DEFAULT_EXCLUDED_CONTENT_TYPES`)."""

    def __init__(self, app: object) -> None:
        from starlette.middleware.gzip import GZipMiddleware

        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=1000, compresslevel=6)

    async def __call__(self, scope: dict, receive: object, send: object) -> None:
        if scope.get("type") == "http" and (scope.get("path") or "").startswith("/mcp"):
            await self.app(scope, receive, send)
            return
        await self.gzip(scope, receive, send)


# Ajouté AVANT tous les autres = le plus INTÉRIEUR, au plus près des routes.
# Placé à l'extérieur, il recevait les réponses déjà découpées en flux par
# les middlewares `@app.middleware("http")` (`require_auth`...) : il
# compressait alors tout, même 74 octets, sans `Content-Length` — le seuil
# `minimum_size` ne s'applique qu'à une réponse reçue d'un seul bloc.
app.add_middleware(_GZipSaufMcp)

def _origines_cors() -> list[str]:
    """Origines autorisées à lire l'API depuis un navigateur : l'adresse
    publique de l'appli (`CAL_IUT_PUBLIC_URL`) et celles de
    `CAL_IUT_CORS_ORIGINS` (séparées par des virgules). Aucune des deux
    posée (dev, tests) : `*`, comme avant."""
    origines = [o.strip().rstrip("/") for o in os.environ.get("CAL_IUT_CORS_ORIGINS", "").split(",") if o.strip()]
    publique = os.environ.get("CAL_IUT_PUBLIC_URL", "").strip().rstrip("/")
    if publique:
        origines.append(publique)
    return origines or ["*"]


app.add_middleware(
    CORSMiddleware,
    allow_origins=_origines_cors(),
    allow_methods=["*"],
    allow_headers=["*"],
)

# Chemins d'API réels (mêmes préfixes que le proxy de dev Vite,
# `frontend/vite.config.ts`) — tout ce qui n'est PAS ici (page HTML, JS/CSS
# buildés, favicon...) reste servi sans authentification : sans ça, le
# formulaire de mot de passe lui-même ne pourrait jamais s'afficher.
_PROTECTED_PREFIXES = (
    "/admin", "/api", "/app-state", "/calendrier", "/celcat", "/controles", "/corrections", "/diff", "/exceptions", "/export",
    "/feedback", "/generations", "/brouillons", "/ics", "/ingest", "/legacy", "/mail", "/meta", "/notifications",
    "/placements", "/travaux",
    "/auth/mcp-keys",
    "/reference", "/regen", "/reglages", "/rooms", "/sauvegardes", "/sessions", "/solve", "/taches", "/timetable", "/weeks", "/weights",
)


# Routes volontairement PUBLIQUES. Toute route hors de cette liste ET hors
# de `_PROTECTED_PREFIXES` fait échouer le démarrage (cf.
# `_verifier_couverture_auth`) : c'est exactement comme ça que `POST /rooms`
# est resté accessible sans mot de passe le 28/08/2026 — un nouveau endpoint
# dont le chemin ne commençait par aucun préfixe connu devenait public en
# silence, sans que rien ne le signale (trouvé par l'utilisateur, pas par le
# code). Un oubli doit casser bruyamment, jamais ouvrir l'accès.
_PUBLIC_PATHS = frozenset({
    "/auth/login", "/auth/logout", "/auth/status", "/health",
    "/auth/signup", "/auth/confirm-email", "/auth/forgot-password",
    "/auth/reset-password", "/auth/me",
    # Page d'installation du MCP, lue par un assistant : aucun secret.
    "/installer-mcp",
})

# Préfixes publics qui tombent DANS un préfixe protégé — l'exception doit
# donc être testée avant lui. Seul cas à ce jour : le pixel de suivi
# d'ouverture des mails, chargé par le client mail de l'enseignant, qui ne
# peut par nature présenter aucune session ni aucun lien perso.
# `/relecture/<jeton>/` (04/12/2026) : le brouillon partagé avec les
# enseignants. Le jeton tiré au hasard fait l'accès, vérifié par la route
# (`api/relecture.py`), qui ne sert que la version publique du planning.
# `/travaux/worker/` : routes des ouvriers de calcul, qui présentent leur
# propre jeton `calw_…` (vérifié par la route, `api/travaux_routes.py`).
_PUBLIC_PREFIXES = ("/mcp", "/mail/pixel/", "/relecture/", "/travaux/worker/")

# Seules routes qu'un lien personnel public (`?t=`, sans compte) peut lire —
# exactement ce qu'appellent les vues publiques du frontend (`mode=prof|
# groupe|promo|salles`, cf. `App.tsx`) et les agendas abonnés au flux `.ics`
# (`utils/ics.ts::subscribeUrl`). Tout le reste (`/legacy`, `/taches`,
# `/exceptions`, `/diff`, `/export`...) exige un compte. Égalité stricte ou
# sous-chemin, jamais un simple préfixe de chaîne : `/metadata` ne doit pas
# hériter de l'ouverture de `/meta`. `/api/v1/version` : le numéro de
# révision que les pages publiques sondent (toutes les 3 min, onglet
# visible) pour se remettre à jour sans tout retélécharger — un entier et
# une date, rien d'autre.
_LIEN_PERSO_CHEMINS = frozenset({"/app-state", "/meta", "/timetable", "/api/v1/version"})
_LIEN_PERSO_PREFIXES = ("/ics/",)
_PLAFONNEES_PUBLIQUES = ("/ics/", "/relecture/", "/auth/confirm-email")
_LIMITE_PUBLIC_IP = (600, 60.0)  # 600 requêtes / minute / IP


def _lien_perso_autorise(request: Request) -> bool:
    if request.method not in ("GET", "HEAD"):
        return False
    path = request.url.path
    return path in _LIEN_PERSO_CHEMINS or path.startswith(_LIEN_PERSO_PREFIXES)


# Rôle « Accès API » (`accounts.ROLE_API`, 29/09/2026) : tout ce qu'il
# peut atteindre, le reste est refusé en 403 par `require_auth` AVANT la
# route — la plupart des lectures (`/app-state`, `/meta`, `/timetable`,
# `/export/*`, `/reference/*`...) n'ont pas de `require_role` et ne sont
# gardées que par ce middleware : c'est donc ici, et pas route par route,
# que le périmètre doit être fermé. Vérifié sur la liste réelle des routes
# par `tests/test_role_api_2026_09_29.py`.
#   - cookie (l'appli) : ses clés, et la documentation de v1 ;
#   - clé : les lectures de v1, rien d'autre (ni la gestion des clés, ni les
#     routes internes, ni aucune écriture).
_ROLE_API_COOKIE_CHEMINS = frozenset({"/auth/mcp-keys"})
_ROLE_API_COOKIE_PREFIXES = ("/auth/mcp-keys/",)
_ROLE_API_COOKIE_LECTURES = frozenset({"/api/v1/docs", "/api/v1/openapi.json"})
_ROLE_API_CLE_PREFIXE = "/api/v1/"


def _perimetre_role_api(request: Request, via_cle: bool) -> bool:
    """`True` si un compte `api` peut atteindre cette requête."""
    path = request.url.path
    lecture = request.method in ("GET", "HEAD")
    if via_cle:
        return lecture and path.startswith(_ROLE_API_CLE_PREFIXE)
    if path in _ROLE_API_COOKIE_CHEMINS or path.startswith(_ROLE_API_COOKIE_PREFIXES):
        return True
    return lecture and path in _ROLE_API_COOKIE_LECTURES


def _routes_effectives(routes: list, prefixe: str = ""):
    """Toutes les routes, y compris celles d'un `APIRouter` inclus.

    Depuis FastAPI 0.14x, `app.include_router` n'aplatit plus les routes dans
    `app.routes` : il y pose UN objet `_IncludedRouter` sans `path`, qui
    garde ses routes pour lui. Sans cette descente, le contrôle ci-dessous
    ne voyait tout simplement pas les routes de `/api/v1` (trouvé en les
    ajoutant, 29/09/2026) — un routeur inclus aurait pu ouvrir n'importe quel
    chemin sans que le démarrage ne proteste."""
    for route in routes:
        inclus = getattr(route, "original_router", None)
        if inclus is not None:
            contexte = getattr(route, "include_context", None)
            yield from _routes_effectives(inclus.routes, prefixe + (getattr(contexte, "prefix", "") or ""))
            continue
        chemin = getattr(route, "path", None)
        yield (prefixe + chemin if chemin else None), route


def _verifier_couverture_auth() -> list[str]:
    """Chemins ni protégés ni explicitement publics — vide = tout est couvert."""
    oublis = []
    for chemin, route in _routes_effectives(app.routes):
        if not chemin or not getattr(route, "methods", None):
            continue
        if chemin.startswith(("/openapi", "/docs", "/redoc")):
            continue
        if chemin in _PUBLIC_PATHS or chemin.startswith(_PUBLIC_PREFIXES):
            continue
        if chemin.startswith(_PROTECTED_PREFIXES):
            continue
        oublis.append(chemin)
    return sorted(oublis)


def _account_repo() -> AccountRepository:
    return AccountRepository(get_db(get_state().db_path))


def _user_depuis_cle_api(request: Request) -> User | None:
    """Résout l'utilisateur depuis `Authorization: Bearer caliut_…` — même
    clé, même hash, même table que `/mcp` (`mcp.auth._principal_cle_user`),
    juste sans passer par le principal MCP puisqu'ici c'est un `User` complet
    qu'il faut, pour que `require_role` fonctionne à l'identique du cookie."""
    entete = request.headers.get("Authorization") or ""
    if not entete.startswith("Bearer "):
        return None
    brut = entete[len("Bearer ") :].strip()
    if not brut:
        return None
    from cal_iut.api.mcp_keys import hash_mcp_token

    repo = _account_repo()
    cle = repo.get_active_mcp_key_by_hash(hash_mcp_token(brut))
    if cle is None:
        return None
    user = repo.get_by_id(cle.user_id)
    if user is None:
        return None
    # Dernière utilisation (affichée dans l'écran des clés) : dans une AUTRE
    # session, par un UPDATE direct, au plus une fois par minute et par clé
    # — `user` ci-dessus, chargé dans `repo`, n'est pas touché.
    # Session REFERMÉE ici même, sans attendre la fin de la requête : ce code
    # tourne dans la boucle d'évènements, et une session d'écriture qui
    # traîne y fige tout le serveur (02/10/2026).
    session_date = get_db(get_state().db_path)
    try:
        AccountRepository(session_date).touch_mcp_key_si_ancien(cle.id, 60)
    except Exception:  # noqa: BLE001 — une date d'affichage ne doit jamais refuser une requête
        logger.exception("clé API : date de dernière utilisation non enregistrée")
    finally:
        session_date.close()
    # PAS de `touch_mcp_key` ici : ça commit(), qui EXPIRE tous les objets
    # de la session (dont `user`) — `require_role`, appelé bien plus tard
    # dans la requête, retomberait sur un `DetachedInstanceError` dès que
    # cette fonction (et sa session locale) sort de portée. La date de
    # dernier usage reste à jour via `/mcp`, qui suit le même chemin de clé
    # mais garde sa session ouverte tout du long (`mcp.auth._principal_cle_user`).
    return user


@app.middleware("http")
async def require_auth(request: Request, call_next):
    path = request.url.path
    # Routes publiques (flux .ics, liens de relecture, lien personnel `?t=`,
    # confirmation d'email) : plafond par IP, large pour un IUT derrière une
    # seule adresse mais qui coupe un moissonnage ou une énumération de
    # codes. Le middleware ne convertit pas une HTTPException : on répond ici.
    if path.startswith(_PLAFONNEES_PUBLIQUES) or (
        _lien_perso_autorise(request) and request.query_params.get("t")
    ):
        try:
            limiteur.limiteur.verifier(f"public:ip:{limiteur.ip_cliente(request)}", *_LIMITE_PUBLIC_IP)
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)
    if path.startswith(_PUBLIC_PREFIXES):
        return await call_next(request)
    if not path.startswith(_PROTECTED_PREFIXES):
        return await call_next(request)

    # Lien personnel (prof ou groupe) — public depuis le 28/08/2026, cf.
    # docstring de `auth.py` pour l'historique (jeton HMAC d'abord, puis
    # "on s'en fiche on veut qu'il soit public" en retour utilisateur final).
    # Audit du 29/09/2026 (P0-2) : `?t=` ouvrait TOUTE route protégée sans
    # `require_role` (`/legacy`, `/taches`, `/exceptions`... mails et
    # contraintes des enseignants). Il n'ouvre plus que les lectures des
    # vues publiques, cf. `_LIEN_PERSO_PREFIXES`.
    if _lien_perso_autorise(request) and auth.verify_personal_link_param(request.query_params.get("t")):
        return await call_next(request)

    # Version de session comprise (P1-2) : un cookie émis avant une
    # réinitialisation de mot de passe est refusé.
    user = accounts.utilisateur_depuis_jeton(
        _account_repo(), request.cookies.get(accounts.ACCOUNT_SESSION_COOKIE)
    )
    via_cle = user is None
    if user is None:
        # Pas de cookie (ou cookie invalide) : une clé « caliut_… » créée
        # via /auth/mcp-keys authentifie aussi les routes générales,
        # exactement comme /mcp (`mcp.auth.authentifier_bearer`) — même
        # table, même hash, même rôle relu sur le compte. Retour
        # utilisateur 05/09/2026 : accès programmatique (`cal-iut prod
        # diff/pull/push`) sans donner d'identifiants personnels.
        user = _user_depuis_cle_api(request)
    if user is None:
        return JSONResponse(status_code=401, content={"detail": "Authentification requise."})
    if user.status != "active":
        # Rôle et permissions précis restent du ressort de `require_role`
        # (Depends par route) — ce contrôle ICI ne fait que le PLANCHER
        # commun à toute route protégée : un compte encore en attente
        # d'activation admin, ou désactivé, ne doit accéder à RIEN de
        # protégé, même en lecture.
        return JSONResponse(
            status_code=403,
            content={"detail": "Compte en attente d'activation.", "status": user.status},
        )
    if accounts.est_role_api(user) and not _perimetre_role_api(request, via_cle):
        return JSONResponse(
            status_code=403,
            content={
                "detail": (
                    "Compte « Accès API » : lecture de l'API v1 avec une clé seulement."
                    if via_cle
                    else "Compte « Accès API » : cette page ne gère que vos clés d'accès à l'API."
                )
            },
        )
    request.state.user = user
    request.state.via_cle = via_cle
    return await call_next(request)


from cal_iut.mcp.auth import mcp_bearer_middleware

app.middleware("http")(mcp_bearer_middleware)


# Écritures (non-GET) qui ne changent RIEN de ce que voit un client du
# planning : comptes, administration Celcat, mails, notifications,
# sauvegardes, contrôles. Les laisser avancer la révision ferait
# retélécharger l'état complet à tous les onglets ouverts pour rien — le
# worker Celcat, à lui seul, écrit toutes les minutes. `/validate` est un
# POST de simulation (aucune écriture), appelé à chaque survol pendant un
# glisser-déposer. Le seul chemin `/celcat` qui modifie le planning
# (`/celcat/extras/{id}/ajouter`) passe par `creer_seance_personnalisee`,
# donc par `_apres_ecriture_planning`, qui avance la révision lui-même.
_ECRITURES_SANS_EFFET_VISIBLE = (
    "/auth/", "/admin", "/celcat", "/mail", "/notifications", "/sauvegardes", "/generations", "/brouillons", "/controles",
)


class _RevisionApresEcriture:
    """Filet de sécurité de `api/revision.py` : toute écriture RÉUSSIE (2xx)
    sur un chemin protégé avance la révision, même si la route a oublié de
    le faire elle-même. EN PLUS des appels explicites (cf.
    `_apres_ecriture_planning`), jamais à leur place : il ne voit ni `/mcp`
    (hors préfixes protégés), ni les threads d'arrière-plan (`/solve/async`,
    `/regen/week` répondent AVANT d'avoir écrit).

    ASGI pur plutôt que `@app.middleware("http")` : il n'a besoin que du
    statut, et n'a aucune raison de mettre la réponse en tampon."""

    def __init__(self, app: object) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: object, send: object) -> None:
        if scope.get("type") != "http" or scope.get("method") in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        chemin = scope.get("path") or ""
        concerne = (
            chemin.startswith(_PROTECTED_PREFIXES)
            and not chemin.startswith(_ECRITURES_SANS_EFFET_VISIBLE)
            and not chemin.endswith("/validate")
        )
        if not concerne:
            await self.app(scope, receive, send)
            return

        async def _send(message: dict) -> None:
            if message.get("type") == "http.response.start" and 200 <= int(message.get("status", 0)) < 300:
                revision.incrementer(f"{scope.get('method')} {chemin}")
            await send(message)

        await self.app(scope, receive, _send)


# Ajouté en dernier = le plus extérieur : il voit le statut réellement
# renvoyé, après tous les autres middlewares.
app.add_middleware(_RevisionApresEcriture)


class _GroupeDeLaRequete:
    """Sert la requête depuis l'état du groupe de semestres demandé par
    l'en-tête `X-Semestre-Groupe` (« odd » / « even », posé par le sélecteur
    de l'interface). Sans en-tête, ou pour un groupe qui n'est pas en
    service : l'état principal, comme avant.

    ASGI pur : la variable de contexte doit être posée dans la tâche qui
    exécute la route (`@app.middleware("http")` en lance une autre)."""

    def __init__(self, app: object) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: object, send: object) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        from cal_iut.api import state as etats

        demande = None
        for nom, valeur in scope.get("headers") or []:
            if nom == b"x-semestre-groupe":
                demande = valeur.decode("latin-1")
                break
        if not demande or not etats._secondaires:
            await self.app(scope, receive, send)
            return
        with etats.pour_le_groupe(demande):
            try:
                await self.app(scope, receive, send)
            finally:
                if scope.get("method") not in ("GET", "HEAD", "OPTIONS"):
                    etats.synchroniser_le_commun()


app.add_middleware(_GroupeDeLaRequete)


def _empreinte_etat() -> object:
    """Sonde de révision (cf. `api/revision.py`) : repère un état REMPLACÉ
    sans passer par une écriture de l'API — une liste réassignée (et non
    modifiée en place) change d'identité. Filet de plus, jamais la règle :
    toute écriture réelle avance déjà la révision explicitement. Quasi
    gratuit (des `id()` et des `len()`), relu à chaque lecture de révision."""
    state = get_state()
    return (
        id(state.timetable), len(state.timetable), id(state.sessions), len(state.sessions),
        id(state.groups), id(state.rooms), len(state.rooms), id(state.calendar),
        state.current_run_id, str(state.config_dir),
    )


def _fichiers_de_configuration() -> list[Path]:
    """Fichiers relus EN DIRECT par `/app-state` et les flux .ics (contacts
    enseignants, réservations de salles, fenêtres SAE...) : modifiés sur le
    disque sans redémarrage, ils doivent quand même invalider les caches."""
    racine = get_state().config_dir
    fichiers = list(racine.glob("*.yaml"))
    contraintes = racine.parents[1] / "contraintes" if len(racine.parents) > 1 else None
    if contraintes is not None and contraintes.is_dir():
        fichiers += list(contraintes.glob("*.json"))
    return fichiers


revision.enregistrer_sonde("etat", _empreinte_etat)
revision.enregistrer_sonde("configuration", revision.sonde_fichiers(_fichiers_de_configuration))
# Relevé des occupations hors MMI déposé par le sidecar dans le volume
# partagé : un nouveau relevé fait avancer la révision, l'écran se recharge.
revision.enregistrer_sonde("occupations_externes", occupations_externes.sonde)


class _FermerSessionsDb:
    """Referme en fin de requête toutes les `Session` SQLAlchemy ouvertes
    pendant celle-ci (`get_repo()`, `_account_repo()`...), jamais refermées
    par leurs appelants (audit du 29/09/2026, P1-9, cf. `db/session.py`).
    ASGI pur et ajouté EN DERNIER, donc le plus à l'extérieur : il englobe
    `require_auth` et la réponse entière, flux compris."""

    def __init__(self, app_asgi) -> None:
        self.app = app_asgi

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with portee_sessions():
            await self.app(scope, receive, send)


# Anti-aspiration (29/09/2026, cf. `api/anti_aspiration.py`) : à
# l'extérieur de `require_auth`, pour qu'un client bloqué soit refusé avant
# toute lecture de session. Inerte tant que `CAL_IUT_ANTI_ASPIRATION` n'est
# pas posée (défaut `off`). `EnTeteNoIndex`, lui, est toujours actif et
# englobe le précédent : ses 403/429 portent aussi l'en-tête.
app.add_middleware(anti_aspiration.AntiAspiration)
app.add_middleware(anti_aspiration.EnTeteNoIndex)
app.add_middleware(anti_aspiration.EnTetesSecurite)

app.add_middleware(_FermerSessionsDb)

# `require_admin_session` (mot de passe partagé, `auth.verify_session_token`)
# a existé ici avant le système de comptes du 31/08/2026 — remplacé
# partout par `Depends(require_role("admin"))`, plus aucun appelant : cf.
# rebase de la branche comptes-utilisateurs sur celle-ci, aucune route ne
# référence plus `require_admin_session` après fusion (vérifié par grep).


# Plafonds des routes publiques d'authentification (audit du 29/09/2026,
# P1-3, cf. `api/limiteur.py`) : (essais, fenêtre en secondes). Par IP
# larges (derrière un proxy mal configuré, tout le monde partage une IP),
# par email serrés.
_HEURE = 3600
_LIMITE_LOGIN_IP, _LIMITE_LOGIN_EMAIL = (30, 300), (10, 900)
_LIMITE_MAIL_IP, _LIMITE_MAIL_EMAIL = (10, _HEURE), (3, _HEURE)
_LIMITE_RESET_IP = (10, 900)


@app.post("/auth/signup", response_model=SignupResponse, status_code=201)
def auth_signup(body: SignupRequest, request: Request) -> SignupResponse | JSONResponse:
    limiteur.limiter(
        request, "signup", email=accounts.normalize_email(body.email),
        par_ip=_LIMITE_MAIL_IP, par_email=_LIMITE_MAIL_EMAIL,
    )
    # Vérifié EN PREMIER, avant toute écriture en base : un compte qu'aucun
    # mail de confirmation ne pourra jamais atteindre resterait bloqué en
    # `pending_email` pour toujours — même philosophie que l'ancien
    # `CAL_IUT_PASSWORD` absent (`api/auth.py`, historique) : un oubli de
    # configuration doit être visible, jamais confondu avec "ça a marché".
    # Corps `{"message": ...}` à PLAT, cf. `admin_update_user` pour pourquoi
    # `JSONResponse` directement plutôt que `HTTPException(detail=...)`.
    if not mailer.is_configured():
        return JSONResponse(
            status_code=503,
            content={"message": "Envoi d'email non configuré (RESEND_API_KEY/CAL_IUT_PUBLIC_URL absent)."},
        )

    email = accounts.normalize_email(body.email)
    repo = _account_repo()
    existing = repo.get_by_email(email)
    if existing is not None and existing.status != "pending_email":
        # Même réponse qu'une inscription réussie : un 409 permettait de
        # savoir quelles adresses ont un compte (énumération, passe de
        # sécurité du 09/12/2026). Aucun mail n'est envoyé.
        return SignupResponse(status="pending_email")

    password_hash = accounts.hash_password(body.password)
    if existing is None:
        user = repo.create_pending_user(email, password_hash)
    else:
        # Anti mail-scanner-prefetch (décision verrouillée) : un second
        # signup sur une adresse encore `pending_email` ne 409 PAS, il
        # réémet un jeton frais et invalide les précédents plutôt que de
        # laisser croire qu'il n'y a rien à faire.
        #
        # Audit du 29/09/2026 (P0-3) : cette réémission GARDAIT le mot de
        # passe de la PREMIÈRE inscription. Un tiers s'inscrivait avec
        # l'adresse d'un collègue et son propre mot de passe ; le collègue,
        # en s'inscrivant puis en confirmant, activait un compte dont le
        # tiers connaissait le mot de passe. Désormais la dernière
        # inscription remplace le mot de passe, et surtout c'est le mot de
        # passe porté par LE JETON CONFIRMÉ qui est appliqué à la
        # confirmation (`auth_confirm_email`) : seul le détenteur de la
        # boîte mail confirme, et il confirme le mot de passe qu'il a
        # lui-même choisi.
        user = existing
        user.password_hash = password_hash
        repo.db.commit()
        repo.invalidate_outstanding_tokens(user.id, "confirm_email")

    raw, token_hash = accounts.build_confirm_token()
    repo.create_token(
        user.id, token_hash, "confirm_email", accounts.confirm_token_expiry(),
        pending_password_hash=password_hash,
    )
    link = accounts.confirmation_link(raw)
    # Revue qualité du 31/08/2026 : contrairement à `/auth/forgot-password`,
    # cet envoi n'était pas protégé — une panne Resend (ou une adresse
    # rejetée) devenait une 500 brute côté client, alors que le compte
    # `pending_email` est déjà créé/committé à ce stade. Le compte reste
    # utilisable : un nouveau signup sur la même adresse réempruntera le
    # chemin "réémission" plus haut plutôt que d'échouer à nouveau à froid.
    try:
        mailer.send_email(
            email,
            "Confirmez votre compte cal-iut",
            f"Bonjour,\n\nConfirmez votre compte en cliquant sur ce lien : {link}\n\n"
            "Ce lien expire dans 48 heures.",
        )
    except Exception as exc:  # noqa: BLE001 — jamais une 500 brute pour un appel public non authentifié
        print(f"[auth_signup] échec d'envoi du mail de confirmation à {email} : {exc}", file=sys.stderr)
        return JSONResponse(
            status_code=502,
            content={"message": "Le compte a été créé mais l'email de confirmation n'a pas pu être envoyé. Réessayez dans un instant."},
        )
    return SignupResponse(status="pending_email")


@app.get("/auth/confirm-email")
def auth_confirm_email(token: str) -> RedirectResponse:
    base = accounts.public_base_url_or_placeholder()
    repo = _account_repo()
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    entry = repo.get_valid_token(token_hash, "confirm_email")
    if entry is None:
        return RedirectResponse(f"{base}/#compte=confirme&statut=erreur", status_code=302)

    user = repo.get_by_id(entry.user_id)
    mot_de_passe_du_jeton = entry.pending_password_hash
    repo.consume_token(entry)
    if user is not None:
        # Mot de passe de l'inscription qui a émis CE lien (P0-3, cf.
        # `auth_signup`) — `None` pour un jeton émis avant ce correctif.
        if mot_de_passe_du_jeton:
            user.password_hash = mot_de_passe_du_jeton
        # Aucun cookie émis avant la preuve de possession de l'adresse ne
        # doit survivre (P1-2).
        accounts.revoquer_sessions(user)
        repo.mark_email_confirmed(user)
    return RedirectResponse(f"{base}/#compte=confirme&statut=ok", status_code=302)


@app.post("/auth/login")
def auth_login(body: LoginRequest, request: Request, response: Response) -> dict:
    email = accounts.normalize_email(body.email)
    limiteur.limiter(request, "login", email=email, par_ip=_LIMITE_LOGIN_IP, par_email=_LIMITE_LOGIN_EMAIL)
    repo = _account_repo()
    user = repo.get_by_email(email)
    # Message et code IDENTIQUES pour un email inconnu et un mauvais mot de
    # passe — pas d'énumération de comptes.
    if user is None or not accounts.verify_password(body.password, user.password_hash):
        raise HTTPException(401, "Email ou mot de passe incorrect.")
    if user.status == "pending_email":
        raise HTTPException(403, "Confirmez votre email avant de vous connecter.")
    if user.status == "disabled":
        raise HTTPException(403, "Compte désactivé.")
    response.set_cookie(
        accounts.ACCOUNT_SESSION_COOKIE,
        accounts.make_account_session_token(user.id, accounts.version_session(user)),
        max_age=accounts.ACCOUNT_SESSION_MAX_AGE_S, httponly=True, samesite="lax",
        secure=accounts.cookie_secure(),
    )
    # Connexion réussie : les essais précédents sur cet email ne comptent plus.
    limiteur.limiteur.oublier(f"login:email:{email}")
    return {"role": user.role, "status": user.status}


@app.post("/auth/logout")
def auth_logout(response: Response) -> dict:
    response.delete_cookie(
        accounts.ACCOUNT_SESSION_COOKIE, httponly=True, samesite="lax", secure=accounts.cookie_secure(),
    )
    return {"ok": True}


@app.get("/auth/status")
def auth_status(request: Request) -> dict:
    return {"authenticated": accounts.get_current_user(request, optional=True) is not None}


@app.post("/auth/forgot-password")
def auth_forgot_password(body: ForgotPasswordRequest, request: Request) -> dict:
    # TOUJOURS 200 — un email inconnu ne doit jamais être distinguable d'un
    # email connu (même principe anti-énumération que `/auth/login`). Seule
    # exception : 429 au-delà des plafonds, pour tout email, connu ou non.
    email = accounts.normalize_email(body.email)
    limiteur.limiter(request, "forgot", email=email, par_ip=_LIMITE_MAIL_IP, par_email=_LIMITE_MAIL_EMAIL)
    repo = _account_repo()
    user = repo.get_by_email(email)
    if user is not None and user.status == "active":
        repo.invalidate_outstanding_tokens(user.id, "reset_password")
        raw, token_hash = accounts.build_reset_token()
        repo.create_token(user.id, token_hash, "reset_password", accounts.reset_token_expiry())
        link = accounts.reset_password_link(raw)
        try:
            mailer.send_email(
                email,
                "Réinitialisation de votre mot de passe cal-iut",
                f"Bonjour,\n\nRéinitialisez votre mot de passe en cliquant sur ce lien : {link}\n\n"
                "Ce lien expire dans 1 heure. Si vous n'êtes pas à l'origine de cette "
                "demande, ignorez cet e-mail.",
            )
        except Exception:  # noqa: BLE001, S110 — un échec d'envoi ne doit jamais se voir depuis l'extérieur (200 toujours)
            pass
    # Autres cas (inconnu, pending, disabled) : silencieux côté réponse,
    # mais jamais côté serveur — un compte non éligible reste une trace
    # utile en cas d'abus répété.
    return {"ok": True}


@app.post("/auth/reset-password")
def auth_reset_password(body: ResetPasswordRequest, request: Request) -> dict:
    limiteur.limiter(request, "reset", email=None, par_ip=_LIMITE_RESET_IP)
    repo = _account_repo()
    token_hash = hashlib.sha256(body.token.encode()).hexdigest()
    entry = repo.get_valid_token(token_hash, "reset_password")
    if entry is None:
        raise HTTPException(400, "Lien de réinitialisation invalide ou expiré.")
    user = repo.get_by_id(entry.user_id)
    if user is None:
        raise HTTPException(400, "Lien de réinitialisation invalide ou expiré.")
    if user.status == "disabled":
        raise HTTPException(403, "Compte désactivé.")

    user.password_hash = accounts.hash_password(body.new_password)
    # Audit du 29/09/2026 (P1-2) : un cookie volé restait valable 30 jours
    # après le changement de mot de passe. Tous les cookies de ce compte, y
    # compris celui de la personne qui réinitialise, sont invalidés : elle
    # se reconnecte avec le nouveau mot de passe.
    accounts.revoquer_sessions(user)
    repo.db.commit()
    repo.consume_token(entry)
    # Invalide TOUT le reste (y compris un autre jeton reset encore valide,
    # jamais utilisé lui-même) : un mot de passe qui vient de changer rend
    # tout lien de réinitialisation antérieur obsolète, y compris ceux dont
    # on ignore s'ils ont fuité.
    repo.invalidate_outstanding_tokens(user.id, "reset_password")
    return {"ok": True}


@app.get("/auth/me", response_model=MeResponse)
def auth_me(request: Request) -> MeResponse:
    user = accounts.get_current_user(request)
    return MeResponse(id=user.id, email=user.email, role=user.role, status=user.status)


def _mcp_key_to_response(cle: object, *, token: str | None = None) -> McpKeyResponse | McpKeyCreatedResponse:
    base = {
        "id": cle.id,
        "prefix": cle.prefix,
        "nom": cle.label,
        "created_at": cle.created_at.isoformat() if cle.created_at else "",
        "last_used_at": cle.last_used_at.isoformat() if cle.last_used_at else None,
    }
    if token is not None:
        return McpKeyCreatedResponse(token=token, **base)
    return McpKeyResponse(**base)


@app.get("/auth/mcp-keys", response_model=McpKeyListResponse, dependencies=[Depends(accounts.require_gestion_cles())])
def auth_list_mcp_keys(request: Request) -> McpKeyListResponse:
    user: User = request.state.user
    repo = _account_repo()
    return McpKeyListResponse(keys=[_mcp_key_to_response(c) for c in repo.list_active_mcp_keys(user.id)])


@app.post("/auth/mcp-keys", response_model=McpKeyCreatedResponse, dependencies=[Depends(accounts.require_gestion_cles())])
def auth_create_mcp_key(
    request: Request, body: McpKeyCreateRequest | None = None,
) -> McpKeyCreatedResponse | JSONResponse:
    from cal_iut.api.mcp_keys import (
        MCP_MAX_ACTIVE_KEYS,
        generate_raw_mcp_token,
        hash_mcp_token,
        visible_prefix,
    )

    user: User = request.state.user
    repo = _account_repo()
    if repo.count_active_mcp_keys(user.id) >= MCP_MAX_ACTIVE_KEYS:
        return JSONResponse(
            status_code=409,
            content={"message": f"Limite de {MCP_MAX_ACTIVE_KEYS} clés API actives atteinte. Révoquez-en une d'abord."},
        )
    brut = generate_raw_mcp_token()
    nom = " ".join((body.nom or "").split()) if body is not None else ""
    cle = repo.create_mcp_key(user.id, hash_mcp_token(brut), visible_prefix(brut), nom or None)
    return _mcp_key_to_response(cle, token=brut)


@app.delete("/auth/mcp-keys/{key_id}", dependencies=[Depends(accounts.require_gestion_cles())])
def auth_revoke_mcp_key(key_id: int, request: Request) -> dict:
    user: User = request.state.user
    repo = _account_repo()
    cle = repo.get_mcp_key_for_user(key_id, user.id)
    if cle is None:
        return JSONResponse(status_code=404, content={"message": "Clé introuvable."})
    repo.revoke_mcp_key(cle)
    return {"ok": True}


@app.get("/admin/users", response_model=AdminUserListResponse, dependencies=[Depends(accounts.require_role("admin"))])
def admin_list_users(status: str | None = None) -> AdminUserListResponse:
    repo = _account_repo()
    return AdminUserListResponse(users=[_user_to_admin_response(u) for u in repo.list_users(status=status)])


@app.patch("/admin/users/{user_id}", response_model=AdminUserResponse, dependencies=[Depends(accounts.require_role("admin"))])
def admin_update_user(user_id: int, body: AdminUserUpdateRequest, request: Request) -> AdminUserResponse | JSONResponse:
    # Corps d'erreur `{"message": ...}` à PLAT (pas sous `detail`, contrairement
    # au défaut de `HTTPException` — le contrat exige la même forme que le
    # reste des 409 de cette API) : construit via `JSONResponse` directement,
    # un route FastAPI peut rendre un `Response` en dehors de son
    # `response_model` sans que celui-ci intervienne.
    if body.role is None and body.status is None:
        return JSONResponse(status_code=400, content={"message": "Fournissez au moins `role` ou `status`."})

    repo = _account_repo()
    target = repo.get_by_id(user_id)
    if target is None:
        return JSONResponse(status_code=404, content={"message": "Utilisateur introuvable."})

    acting_admin: User = request.state.user  # posé par `require_auth`, toujours présent ici

    # Simule le résultat AVANT d'écrire quoi que ce soit, pour refuser
    # proprement (409) plutôt que de désactiver le dernier admin puis
    # constater le dégât.
    role_apres = body.role if body.role is not None else target.role
    status_apres = body.status if body.status is not None else target.status
    activation_implicite = (
        body.role is not None and body.status is None and target.status == "pending_admin_activation"
    )
    if activation_implicite:
        status_apres = "active"
    sera_admin_actif = role_apres == "admin" and status_apres == "active"
    etait_admin_actif = target.role == "admin" and target.status == "active"
    if etait_admin_actif and not sera_admin_actif and repo.count_active_admins() <= 1:
        return JSONResponse(
            status_code=409,
            content={"message": "Impossible de retirer le dernier administrateur actif."},
        )

    if activation_implicite:
        repo.activate(target, role_apres, acting_admin.id)
    else:
        if body.role is not None:
            repo.set_role(target, body.role)
        if body.status is not None:
            repo.set_status(target, body.status)

    return _user_to_admin_response(target)


@app.delete("/admin/users/{user_id}", response_model=None, dependencies=[Depends(accounts.require_role("admin"))])
def admin_delete_user(user_id: int, request: Request) -> dict | JSONResponse:
    """Supprime un compte JAMAIS activé (25/09/2026, retour utilisateur Jules :
    « des personnes qui se sont trompées ou qu'on ne veut pas ») — corps
    d'erreur à plat (`{"message": ...}`), même convention que
    `admin_update_user` juste en dessous pour ses propres 400/404/409.

    Refusé pour tout compte hors de `accounts.PENDING_STATUSES` (donc
    `active` ou `disabled`) : supprimer physiquement orphelinerait ce que ce
    compte a pu créer — `PATCH .../status=disabled` reste la bonne action
    pour celui-là. Un admin ne peut jamais se supprimer lui-même (et de
    toute façon, un admin est nécessairement `active`, jamais dans
    `PENDING_STATUSES`)."""
    repo = _account_repo()
    target = repo.get_by_id(user_id)
    if target is None:
        return JSONResponse(status_code=404, content={"message": "Utilisateur introuvable."})

    acting_admin: User = request.state.user  # posé par `require_auth`, toujours présent ici
    if target.id == acting_admin.id:
        return JSONResponse(
            status_code=409,
            content={"message": "Impossible de supprimer son propre compte."},
        )
    if target.status not in accounts.PENDING_STATUSES:
        return JSONResponse(
            status_code=409,
            content={
                "message": "Ce compte a déjà été activé : désactivez-le plutôt que de le supprimer.",
            },
        )

    repo.delete_user(target)
    return {"ok": True}


def _user_to_admin_response(user: object) -> AdminUserResponse:
    return AdminUserResponse(
        id=user.id,
        email=user.email,
        role=user.role,
        status=user.status,
        created_at=user.created_at.isoformat() if user.created_at else "",
        email_confirmed_at=user.email_confirmed_at.isoformat() if user.email_confirmed_at else None,
        activated_at=user.activated_at.isoformat() if user.activated_at else None,
    )


def startup() -> None:
    oublis = _verifier_couverture_auth()
    if oublis:
        raise RuntimeError(
            "Endpoint(s) sans protection d'authentification : "
            + ", ".join(oublis)
            + ". Ajoutez le préfixe à `_PROTECTED_PREFIXES`, ou le chemin à "
            "`_PUBLIC_PATHS` si l'accès public est VOULU."
        )

    charger_etat_applicatif()
    _dedoublonner_salles()
    # Sauvegarde du jour manquante (item B, 22/09/2026) : redémarrage un jour
    # où personne n'a encore rien modifié — `_apres_ecriture_planning` ne
    # tourne alors jamais, sans ce filet le jour n'aurait aucun instantané.
    sauvegardes.snapshot_si_necessaire(get_state())
    # Même filet pour la base SQLite elle-même (P1-10).
    sauvegardes_db.sauvegarder_si_necessaire(get_state().db_path)
    # Contrôle doublons de la semaine manquant (Jules Crevoisier, 25/09/2026)
    # — même filet, même raison : un redémarrage un lundi où personne n'a
    # encore rien modifié ne doit pas laisser passer la semaine sans
    # contrôle (cf. `api/controle_doublons_hebdo.py`).
    controle_doublons_hebdo.verifier_si_necessaire(get_state())
    # Une génération interrompue par ce redémarrage reprend d'elle-même
    # (cf. `generation/taches.py`) — après un délai, dans un fil à part.
    from cal_iut.generation import taches as _generations

    _generations.surveiller_reprises()
    # Salles prises par un autre département dans Celcat : signalées (et, si
    # Jules l'a autorisé, remplacées) sans qu'on ait à y penser.
    from cal_iut.celcat import salles_prises

    salles_prises.surveiller(_passe_salles_prises)


@ecriture_planning
def _passe_salles_prises() -> list[dict[str, str]]:
    from cal_iut.celcat import salles_prises

    state = get_state()
    if not state.timetable:
        return []

    def _enregistrer(placement: object, room_id: str | None, room_label: str | None) -> None:
        placement.room_id, placement.room_label = room_id, room_label
        if state.current_run_id:
            session = state.sessions_by_id.get(placement.session_id)
            get_repo().update_current_placement(
                placement.session_id, placement.week, placement.day, placement.slot,
                room_id, room_label, session.locked if session else False,
                run_id=state.current_run_id, course_code=placement.course_code,
            )

    return salles_prises.traiter(
        state,
        chercher_salle=lambda st, sess, w, d, sl: _resolve_room(st, sess, w, d, sl, None, capacite_stricte=True),
        enregistrer=_enregistrer,
        apres_ecriture=_apres_ecriture_planning,
    )


def _dedoublonner_salles() -> None:
    """Une salle ajoutée à la main sous le nom d'une salle qui existe déjà
    (cf. `api/dedoublonnage_salles.py`) : rattachée à l'autre au démarrage."""
    from cal_iut.api import dedoublonnage_salles

    try:
        state = get_state()
        batiment = load_rooms(CONFIG_DIR)
        if not dedoublonnage_salles.doublons(batiment):
            return
        get_repo()  # prépare le schéma
        fait = dedoublonnage_salles.dedoublonner(batiment, get_db(state.db_path))
        if fait:
            state.rooms = custom_rooms.merge_into(batiment)
    except Exception:
        logger.exception("Dédoublonnage des salles impossible, démarrage sans")


def charger_disponibilites(state: object) -> None:
    """Calendrier, présences étudiantes et disponibilités des enseignants.
    À part de `charger_etat_applicatif` pour être rejoué quand une
    indisponibilité est saisie depuis l'interface (`api/reglages_routes.py`)."""
    yaml_teachers = load_teacher_availability(CONFIG_DIR)
    project_root = CONFIG_DIR.parents[1]
    bundle = load_all_constraints(project_root)
    state.calendar = bundle.calendar
    state.student_presences = bundle.student_presences
    state.teacher_availability = merge_teacher_availability(yaml_teachers, bundle.teachers)

    # Référent SAE = très peu disponible ces jours-là pour un cours classique
    # (retour utilisateur 11/08/2026, cf. docs/DATA.md §48.2/§49) — augmenté
    # ICI, une seule fois au démarrage, pour que le glisser-déposer manuel
    # (`_teacher_availability_violations`) en tienne compte exactement comme
    # le solveur (même fonction `augment_teacher_availability_with_sae_supervision`).
    # Sur TOUS les semestres connus (pas seulement le groupe actuellement
    # chargé) : l'état applicatif peut changer de scope via `/ingest` sans
    # redémarrage, cette augmentation doit rester valable dans tous les cas.
    from cal_iut.ingestion.constraints_loader import (
        augment_teacher_availability_with_sae_supervision as _augment_sae,
    )
    from cal_iut.ingestion.pipeline import SEMESTRE_GROUPS
    from cal_iut.ingestion.planning_loader import (
        load_mmi_planning_for_semestres,
        sae_supervisor_dates_by_teacher,
    )

    all_semestres = sorted({s for group in SEMESTRE_GROUPS.values() for s in group})
    planning_all = load_mmi_planning_for_semestres(project_root, all_semestres)
    supervisor_dates = sae_supervisor_dates_by_teacher(planning_all)
    state.teacher_availability = _augment_sae(state.teacher_availability, supervisor_dates)


def charger_etat_applicatif() -> None:
    """Peuple l'état applicatif : maquette, groupes, salles, contraintes,
    calendrier, puis le dernier planning enregistré.

    PAS seulement pour l'API. `state.py` expose un `_state = AppState()`
    VIDE au chargement du module ; c'est cette fonction qui le remplit, et
    tout process qui appelle `get_state()` sans l'avoir appelée travaille
    sur du vide — sans la moindre erreur pour le lui dire.

    C'est ce qui est arrivé au worker Celcat jusqu'au 07/09/2026 : le
    sidecar ne démarre aucune application web, donc `startup()` n'était
    jamais exécuté chez lui. `entrees_pour_state()` ne trouvait rien, et
    ses 463 jobs en attente étaient tous écartés comme « séance inconnue
    de la maquette » — pendant que le planning en ligne, lui, était juste.
    D'où ce point d'entrée commun, appelé aussi par `scripts/
    celcat_immediat.py` et `scripts/celcat_nuit.py`.
    """
    state = get_state()
    state.config_dir = CONFIG_DIR
    state.groups = load_groups(CONFIG_DIR)
    # Salles du bâtiment + celles ajoutées depuis l'interface (volume
    # persistant, cf. `api/custom_rooms.py`).
    try:
        state.rooms = custom_rooms.merge_into(load_rooms(CONFIG_DIR))
    except FichierEtatIllisible:
        # Fichier mis de côté (`.corrompu-…`) : démarrer avec les seules
        # salles du bâtiment plutôt que pas du tout, mais le dire.
        logger.exception("Salles ajoutées illisibles, démarrage avec les seules salles du bâtiment")
        state.rooms = load_rooms(CONFIG_DIR)
    state.room_rules = parse_room_rules(load_room_assignment_rules(CONFIG_DIR))
    state.room_reservations = load_room_reservations(CONFIG_DIR, state.calendar)
    state.teacher_duos = load_teacher_duos(CONFIG_DIR)

    charger_disponibilites(state)

    repo = get_repo()
    db_weights = repo.weights_as_dict()
    yaml_weights = load_objective_weights(CONFIG_DIR)
    state.objective_weights = {**yaml_weights, **db_weights}

    from cal_iut.api import semestres_charges

    semestres_charges.restaurer(state)
    revision.incrementer("etat_applicatif_charge")


# Au-delà de cette proportion de placements sans séance, la purge des
# orphelins s'arrête (audit du 29/09/2026, P0-4) : une séance annulée de
# temps en temps, oui ; des centaines d'un coup, c'est une maquette mal
# relue ou un fichier d'état perdu, et supprimer leurs placements de la
# base rendrait la perte définitive.
_SEUIL_ORPHELINS = 0.05


def _orphelins_a_purger(orphelins: list, total: int) -> list:
    """Placements orphelins qu'il est sûr de retirer de la base.

    - Aucun si leur proportion dépasse `_SEUIL_ORPHELINS` : journalisé, la
      base est laissée intacte (les placements ne sont simplement pas
      affichés tant que leurs séances manquent).
    - Jamais ceux d'une séance personnalisée (`-CUSTOM` dans l'id, cf.
      `_id_seance_personnalisee`) : leur suppression normale passe par
      `DELETE /placements/personnalisees/...`, qui retire AUSSI la ligne en
      base. Un tel orphelin ne peut donc venir que d'un
      `custom_sessions.json` perdu ou illisible.
    """
    if total and len(orphelins) > _SEUIL_ORPHELINS * total:
        logger.error(
            "Restauration : %d placements sur %d n'ont plus de séance (> %d %%) — "
            "aucune purge, vérifiez la maquette et data/state/custom_sessions.json. "
            "Exemples : %s",
            len(orphelins), total, int(_SEUIL_ORPHELINS * 100),
            ", ".join(c.session_id for c in orphelins[:5]),
        )
        return []
    personnalises = [c for c in orphelins if "-CUSTOM" in c.session_id]
    if personnalises:
        logger.warning(
            "Restauration : %d placements de séances personnalisées sans séance, conservés en base : %s",
            len(personnalises), ", ".join(c.session_id for c in personnalises[:5]),
        )
    return [c for c in orphelins if "-CUSTOM" not in c.session_id]


def _try_restore_latest(state: object, run: object | None = None) -> None:
    """Relit dans `state` le planning en service. `run` : celui d'un groupe
    de semestres précis (`api/semestres_charges.py`) ; par défaut, le
    dernier run en service."""
    repo = get_repo()
    run = run or repo.get_latest_run()
    if not run:
        return
    state.current_run_id = run.id

    # Run global multi-parcours restauré depuis la DB : `PlanningRun.parcours`/
    # `.semestre` ne sont pas nullable (pas de migration de schéma pour ça),
    # donc encodés via un sentinel reconnu dans `semestre` (cf.
    # `scratchpad/load_group_a_to_db.py` — script one-off, pas dans le repo —
    # qui sauvegarde `semestre="ODD"`/`"EVEN"` pour un run `--semestre-group`).
    semestre_group = run.semestre.lower() if run.semestre in ("ODD", "EVEN") else None
    if semestre_group:
        state.filter_parcours = None
        state.filter_semestre = None
        state.semestre_group = semestre_group
    else:
        state.filter_parcours = run.parcours
        state.filter_semestre = run.semestre
        state.semestre_group = None

    try:
        result = run_ingestion(
            state.config_dir,
            parcours=state.filter_parcours,
            semestre=state.filter_semestre,
            semestre_group=semestre_group,
        )
        state.sessions = result.sessions
        state.courses = result.courses
        state.sessions_by_id = {s.id: s for s in result.sessions}
        # Séances ajoutées depuis l'interface (volume persistant, cf.
        # `api/custom_sessions.py`) — une ré-ingestion écrase `state.sessions`
        # entièrement, elles disparaîtraient sinon jusqu'au prochain ajout.
        state.sessions, state.sessions_by_id = custom_sessions.merge_into(
            state.sessions, state.sessions_by_id
        )
        session_overrides.apply_to(state.sessions_by_id)
        # Intitulés saisis dans l'appli pour les matières qui n'en ont pas
        # (`ingestion/surcharges_reference.py`, `api/reference.py`).
        surcharges_reference.appliquer_intitules(state.sessions, state.courses)

        current = repo.db.query(CurrentPlacement).filter_by(run_id=run.id).all()
        # Un placement dont la séance n'existe PLUS après ré-ingestion est un
        # fantôme : séance annulée (`seances_annulees.yaml`) ou disparue de la
        # maquette. Le garder l'afficherait sans groupe ni enseignant, il
        # occuperait une salle dans les contrôles de conflit, et il
        # reviendrait à chaque redémarrage. On le retire de la base au
        # passage, sinon la ligne morte survit indéfiniment.
        orphelins = [c for c in current if c.session_id not in state.sessions_by_id]
        if orphelins:
            for c in _orphelins_a_purger(orphelins, len(current)):
                repo.remove_current_placement(c.session_id)
            current = [c for c in current if c.session_id in state.sessions_by_id]
        if current:
            state.timetable = [
                PlacedSessionWithRoom(
                    session_id=c.session_id,
                    week=c.week,
                    day=c.day,
                    slot=c.slot,
                    course_code=c.course_code,
                    group_ids=state.sessions_by_id[c.session_id].group_ids,
                    teacher_codes=state.sessions_by_id[c.session_id].teacher_codes,
                    room_id=c.room_id,
                    room_label=c.room_label,
                )
                for c in current
            ]
            for c in current:
                s = state.sessions_by_id.get(c.session_id)
                if s:
                    s.locked = c.locked
    except Exception as exc:  # noqa: BLE001 — le serveur démarre quand même, mais le dit
        # Avant (audit du 29/09/2026, P1-6) : `pass` — une config cassée
        # après un déploiement démarrait le serveur sur un planning vide,
        # `/health` répondait `ok` et rien n'apparaissait dans les logs.
        logger.exception("Restauration du planning (run %s) impossible", run.id)
        state.restauration_erreur = f"{type(exc).__name__}: {exc}"
    else:
        state.restauration_erreur = None


@dataclass
class _AppContext:
    """Tout ce dont `build_payload` a besoin, calculé une seule fois et
    partagé entre `/app-state` (JSON, consommé par le frontend React) et
    `/legacy` (page HTML/JS historique) — même donnée, deux présentations."""

    timetable_dict: dict[str, object]
    semestre: str | None
    sae_days_by_course: dict[str, set[tuple[int, int]]] | None
    planning_events: list[dict[str, object]] | None
    planning_event_slots: list[dict[str, object]] | None
    exceptions: list[dict[str, object]]
    sae_supervisor_dates: dict[str, set] | None = None


def _build_app_context(state: object) -> _AppContext:
    if not state.timetable:
        raise HTTPException(404, "Aucun planning résolu — lancez POST /ingest puis POST /solve d'abord")

    timetable_dict = {
        "status": state.last_status or "CACHED",
        "objective_value": state.last_objective_value,
        "gap_penalty": state.last_gap_penalty,
        "placements": [
            {
                "session_id": p.session_id,
                "week": p.week,
                "day": p.day,
                "slot": p.slot,
                "course_code": p.course_code,
                "group_ids": p.group_ids,
                "teacher_codes": p.teacher_codes,
                "room_id": getattr(p, "room_id", None),
                "room_label": getattr(p, "room_label", None),
            }
            for p in state.timetable
        ],
    }

    sae_days_by_course = None
    planning_events = None
    planning_event_slots = None
    sae_supervisor_dates = None
    semestre = state.filter_semestre or (SEMESTRE_GROUP_ANCHOR.get(state.semestre_group) if state.semestre_group else None)
    if not semestre and state.sessions:
        semestre = state.sessions[0].semestre
    if semestre:
        from cal_iut.calendar.academic import semester_week_offset
        from cal_iut.ingestion.planning_loader import (
            load_mmi_planning_for_semestres,
            planning_events_as_week_day_slots,
            planning_events_as_week_days,
            sae_supervisor_dates_by_teacher,
            sae_windows_as_week_days,
        )

        week_offset = semester_week_offset(state.calendar, semestre)
        n_weeks = (max((p.week for p in state.timetable), default=-1)) + 1
        # cf. docs/DATA.md §37 : `semestre` n'est que l'ancre du groupe
        # multi-parcours ("S1" pour odd) — charger tous les semestres réels
        # présents, sinon BUT2/BUT3 n'ont ni SAE ni événements affichés.
        real_semestres = sorted({s.semestre for s in state.sessions}) or [semestre]
        planning = load_mmi_planning_for_semestres(state.config_dir.parents[1], real_semestres)
        sae_days_by_course = sae_windows_as_week_days(
            planning, state.calendar.date_to_week_day, week_offset, n_weeks
        )
        planning_events = planning_events_as_week_days(
            planning, state.calendar.date_to_week_day_any, week_offset, n_weeks
        )
        planning_event_slots = planning_events_as_week_day_slots(
            planning, state.calendar.date_to_week_day_any, week_offset, n_weeks
        )
        # Distingue, dans les violations enseignant affichées, un compromis
        # MOU accepté (référent SAE ce jour-là) d'une vraie indisponibilité
        # déclarée non respectée — cf. `_teacher_payload`, docs/DATA.md §59.
        # Sur TOUS les semestres, comme les disponibilités elles-mêmes
        # (`charger_disponibilites`) : un enseignant pris par une SAE de
        # l'autre semestre (alternants de l'impair jusqu'en mars) apparaissait
        # sinon comme « sur une date déclarée » en relisant le semestre pair.
        from cal_iut.ingestion.pipeline import SEMESTRE_GROUPS

        tous = sorted({s for groupe in SEMESTRE_GROUPS.values() for s in groupe})
        sae_supervisor_dates = sae_supervisor_dates_by_teacher(
            load_mmi_planning_for_semestres(state.config_dir.parents[1], tous)
        )

    repo = get_repo()
    exceptions = [_exception_to_response(r).model_dump() for r in repo.list_exceptions(active_only=True)]

    return _AppContext(
        timetable_dict=timetable_dict,
        semestre=semestre,
        sae_days_by_course=sae_days_by_course,
        planning_events=planning_events,
        planning_event_slots=planning_event_slots,
        exceptions=exceptions,
        sae_supervisor_dates=sae_supervisor_dates,
    )


# Clés du payload retirées pour une requête NON authentifiée (lien personnel
# public). Deux natures :
#   - données personnelles : adresses mail des enseignants, et leurs
#     contraintes déclarées en texte libre (« mercredi toute la journée »,
#     « possible lundi si besoin »...) — 32 adresses et une trentaine de
#     contraintes se retrouvaient sur une URL publique, alors qu'un lien
#     perso n'a besoin QUE d'afficher un planning ;
#   - données d'administration : inventaire des séances non placées,
#     vérifications de règles, exceptions — jamais affichées en lecture
#     seule, aucune raison d'être envoyées.
# Le nom des enseignants (`teacherLabels`) reste, lui : il s'affiche sur les
# séances de n'importe quel emploi du temps, c'est l'objet même de l'outil.
#   - identité (prénom, nom, type Enseignant / Vacataire, 01/10/2026) : le
#     type est une information de gestion ; un lien perso n'en a pas besoin.
# Le TÉLÉPHONE n'est dans AUCUNE variante du payload : il n'est servi que par
# `GET /reference/enseignants`, aux rôles `edit` et `admin`
# (`api/reference.py::annuaire_enseignants`).
_CLES_PRIVEES_PAYLOAD = (
    "teacherEmails", "teachers", "seancesNonPlacees", "ruleChecks", "exceptions", "surchargesReference",
    "intervenantsAppli", "teacherIdentites",
    # Occupations hors MMI (Celcat) : intitulés et groupes d'AUTRES
    # départements — rien à faire sur un lien public (01/10/2026).
    "occupationsExternes",
)


def variante_lecture(request: Request) -> str:
    """« complet » pour un compte ACTIF (cookie ou clé `Bearer caliut_…`),
    « public » sinon — lien personnel `t`, ou compte encore en attente.

    Relit d'abord `request.state.user`, posé par `require_auth` : sans ça,
    une clé API (sans cookie) recevait la version expurgée, puisque
    `accounts.get_current_user` ne lit QUE le cookie. Et `status ==
    "active"` exigé : un compte en attente d'activation qui ouvrait un lien
    perso (`t` court-circuite le contrôle de statut du middleware) recevait
    jusqu'ici le payload complet, adresses mail comprises.

    Sert aussi de clé de cache : les deux variantes ne doivent JAMAIS se
    servir l'une à la place de l'autre (cf. `api/cache_http.py`)."""
    user = getattr(request.state, "user", None) or accounts.get_current_user(request, optional=True)
    # Un compte « Accès API » ne lit aucune donnée par cookie : avec un lien
    # perso `?t=` (qui passe le middleware sans poser `request.state.user`),
    # son cookie ne doit pas débloquer la variante complète — il a la même
    # chose que n'importe quel visiteur du lien. Par clé, il lit v1 en
    # lecteur : `request.state.user` est posé, variante complète.
    if user is not None and accounts.est_role_api(user) and not getattr(request.state, "via_cle", False):
        return "public"
    return "complet" if user is not None and user.status == "active" else "public"


def noms_publics_masques() -> bool:
    """Interrupteur `CAL_IUT_MASQUER_NOMS_PUBLICS` (ÉTEINT par défaut).

    Éteint : les noms complets des enseignants s'affichent sur les pages
    publiques et dans les flux .ics, comme depuis le 28/08/2026. Allumé : ils
    sont remplacés par le code (trigramme) dans la variante publique du
    payload, dans `/ics/version` et dans les flux .ics. Les comptes connectés
    gardent les noms."""
    return os.environ.get("CAL_IUT_MASQUER_NOMS_PUBLICS", "").strip().lower() in ("1", "on", "true", "oui")


def expurger_payload(payload: dict[str, object]) -> dict[str, object]:
    """Version publique du payload (cf. `_CLES_PRIVEES_PAYLOAD`)."""
    vide: dict[str, object] = {
        "teacherEmails": {}, "surchargesReference": {}, "intervenantsAppli": {}, "teacherIdentites": {},
    }
    public = {k: (vide.get(k, []) if k in _CLES_PRIVEES_PAYLOAD else v) for k, v in payload.items()}
    if noms_publics_masques() and isinstance(public.get("teacherLabels"), dict):
        public["teacherLabels"] = {code: code for code in public["teacherLabels"]}
    return public


# Dernier payload complet calculé, avec la révision qui l'a produit — partagé
# par les deux variantes de `/app-state` et par l'API v1 (`api/v1.py`) :
# après une écriture, le premier lecteur paie les ≈ 150 ms, les suivants
# (quelle que soit leur variante) repartent de ce calcul.
_memo_payload: tuple[tuple[int, str], dict[str, object]] | None = None
_verrou_payload = threading.Lock()


def payload_app_state() -> dict[str, object]:
    """Payload COMPLET de `/app-state`, recalculé seulement si la révision
    a avancé (cf. `api/revision.py`). À ne jamais modifier en place : il est
    partagé entre les requêtes."""
    global _memo_payload
    from cal_iut.api.state import groupe_actif

    # Un payload par groupe de semestres ; un seul gardé, celui du dernier
    # groupe lu (on consulte presque toujours le semestre en cours).
    cle = (revision.actuelle().numero, groupe_actif())
    memo = _memo_payload
    if memo is not None and memo[0] == cle:
        return memo[1]
    with _verrou_payload:
        cle = (revision.actuelle().numero, groupe_actif())
        memo = _memo_payload
        if memo is not None and memo[0] == cle:
            return memo[1]
        payload = _calculer_payload_app_state()
        if revision.actuelle().numero == cle[0]:
            _memo_payload = (cle, payload)
        return payload


def _calculer_payload_app_state(state: object | None = None) -> dict[str, object]:
    """Par défaut, le planning en service. `state` : un autre état, pour
    relire un brouillon (`api/brouillons.py`) sans toucher à celui-là."""
    state = state or get_state()
    ctx = _build_app_context(state)
    from cal_iut.export.html_view import build_payload
    from cal_iut.ingestion.config_loader import load_teacher_contacts

    payload = build_payload(
        ctx.timetable_dict,
        state.sessions,
        state.groups,
        calendar=state.calendar,
        semestre=ctx.semestre,
        teacher_availability=state.teacher_availability,
        sae_days_by_course=ctx.sae_days_by_course,
        rooms=state.rooms,
        planning_events=ctx.planning_events,
        planning_event_slots=ctx.planning_event_slots,
        exceptions=ctx.exceptions,
        teacher_contacts=load_teacher_contacts(state.config_dir),
        sae_supervisor_dates=ctx.sae_supervisor_dates,
    )

    # TOUS les enseignants déclarés, pas seulement ceux qui ont déjà une
    # séance. `build_payload` ne listait que les codes vus dans les
    # placements : un vacataire qui n'enseigne encore rien n'apparaissait
    # donc pas dans « Nouvelle séance », et on ne pouvait pas lui créer sa
    # première séance. Demande du 22/09/2026 pour MNI, pourtant déclaré
    # dans la feuille officielle avec ses disponibilités.
    #
    # Complété ICI plutôt que dans `build_payload` : c'est l'écran React qui
    # propose de créer une séance, et un nom tiré des séances existantes reste
    # prioritaire — il est celui que tout le reste de l'écran affiche déjà.
    from cal_iut.ingestion.enseignants import enseignants_declares

    libelles = dict(payload.get("teacherLabels") or {})
    for code, nom in enseignants_declares(state.config_dir).items():
        # Un libellé qui n'est que le code n'est pas un nom : c'est ce que
        # rend une séance CRÉÉE depuis l'interface, dont l'enseignant n'a ni
        # prénom ni nom (seule la maquette les fournit). Signalement du
        # 22/09/2026 : « Alexia a disparu, elle est remplacée uniquement par
        # son raccourci APH » — dès sa première séance.
        if libelles.get(code, code) == code:
            libelles[code] = nom
    # Les intervenants de la maquette, même sans séance ni ligne dans la
    # feuille des contraintes. Signalement du 12/10/2026 : Sébastien Loizon
    # (SLO, WS501D en TP/PTUT seulement) n'apparaissait pas dans
    # « Enseignants & vacataires », alors que « Nouvel intervenant » refusait
    # de le créer — le code est pris dès qu'il est dans la maquette
    # (`codes_celcat.enseignants_connus`). La liste suit la même règle.
    for course in getattr(state, "courses", None) or []:
        for t in [bloc.teacher for bloc in course.profs or []] + [course.lead]:
            code = str(getattr(t, "code", "") or "").strip().upper()
            if not code:
                continue
            nom = f"{t.prenom or ''} {t.nom or ''}".strip() or code
            if libelles.get(code, code) == code:
                libelles[code] = nom
    # Nom corrigé dans l'appli (29/09/2026) : il a le dernier mot, y compris
    # sur le nom que donnent les séances de la maquette.
    for code, nom in surcharges_reference.valeurs("enseignants", "nom").items():
        if code in libelles:
            libelles[code] = nom
    # Prénom / nom corrigés séparément (onglet « Enseignants & vacataires »,
    # 01/10/2026) : le nom affiché partout devient « Prénom NOM ». Sans
    # correction, il reste tel quel. Les identités (prénom, nom, type) vont
    # dans `teacherIdentites` — une seule source pour l'onglet, l'annuaire,
    # la fiche et « Liens & partage ».
    from cal_iut.ingestion import identite_enseignants

    libelles, identites = identite_enseignants.appliquer(libelles)
    payload["teacherLabels"] = dict(sorted(libelles.items()))
    payload["teacherIdentites"] = dict(sorted(identites.items()))
    # Ce qui a été modifié dans l'appli, avec la valeur d'origine : l'écran
    # le marque (« modifiée dans l'appli ») et propose d'y revenir.
    from cal_iut.api.reference import intervenants_pour_payload, surcharges_pour_payload

    payload["surchargesReference"] = surcharges_pour_payload(state)
    # Intervenants créés dans l'appli (« Nouvel intervenant », 30/09/2026) :
    # la fiche dit par qui, quand, et propose « Supprimer » sans séance.
    payload["intervenantsAppli"] = intervenants_pour_payload(state)

    # Réservations de salles par des tiers (vue « Salles libres », 22/09/2026).
    from cal_iut.ingestion.config_loader import load_room_reservation_entries

    payload["roomReservations"] = load_room_reservation_entries(state.config_dir)
    # Occupations HORS MMI relevées dans Celcat par le sidecar (01/10/2026) :
    # blocs « Occupé ailleurs » / « Réservé dans Celcat », fraîcheur du
    # relevé, et séances déjà placées en conflit (« À traiter »).
    payload["occupationsExternes"] = occupations_externes.pour_payload(state)
    # Le groupe de semestres de ce payload, et ceux entre lesquels
    # l'interface peut basculer (sélecteur impair / pair, 16/11/2026).
    from cal_iut.api import semestres_charges

    payload["semestreGroupe"] = state.semestre_group
    payload["semestresCharges"] = semestres_charges.pour_payload()
    return payload


_cache_app_state = cache_http.CacheParRevision(taille_max=4)


@app.get("/app-state")
def app_state(request: Request) -> Response:
    """
    Tout l'état applicatif en JSON — même calcul (`build_payload`) que celui
    embarqué dans la page `/legacy`, exposé ici comme API pour le frontend
    React (retour utilisateur 11/08/2026 : « je veux react en local, passe
    toutes les fonctionnalités en local »). Source de vérité UNIQUE : les
    vérifications (contraintes, SAE, violations enseignant) restent calculées
    côté serveur, jamais redérivées côté client — cf. philosophie du projet
    (« jamais une affirmation pré-écrite »).

    Mis en cache par (révision, variante) depuis le 29/09/2026 (cf.
    `api/cache_http.py`) : ≈ 150 ms de calcul et ≈ 590 Ko de JSON à CHAQUE
    appel jusque-là, alors que rien n'avait changé entre deux appels dans
    l'immense majorité des cas. ETag + `If-None-Match` → 304 sans corps.

    Session de compte active = payload complet. Lien personnel public =
    version expurgée (cf. `_CLES_PRIVEES_PAYLOAD`, `variante_lecture`).
    Filtré ICI, à la sortie, plutôt qu'en amont dans `build_payload` : une
    seule liste à relire pour savoir ce qui sort, et `/legacy` (page admin)
    continue d'utiliser le calcul complet sans condition.
    """
    variante = variante_lecture(request)

    def _construire() -> bytes:
        payload = payload_app_state()
        return cache_http.serialiser_json(payload if variante == "complet" else expurger_payload(payload))

    return cache_http.repondre(request, _cache_app_state, ("app-state", variante), _construire)


@app.get(
    "/legacy", response_class=HTMLResponse, dependencies=[Depends(accounts.require_role("admin"))]
)
def timetable_view() -> HTMLResponse:
    """
    Réservée aux admins (audit du 29/09/2026, P0-2/P1-8) : la page embarque
    les adresses mail et les contraintes déclarées des enseignants, et son
    gabarit interpole des champs saisis par les comptes `edit` sans les
    échapper (XSS stockée).

    Page HTML/JS historique (même rendu que `cal-iut export --format html`),
    générée en direct depuis l'état courant du serveur. Conservée en accès
    direct pour qui préfère cette présentation ou veut vérifier un rendu
    identique à un fichier exporté ; l'interface par défaut est désormais le
    frontend React servi à `/` (retour utilisateur 11/08/2026).
    """
    state = get_state()
    ctx = _build_app_context(state)
    from cal_iut.ingestion.config_loader import load_teacher_contacts

    html = build_and_render(
        ctx.timetable_dict,
        state.sessions,
        state.groups,
        calendar=state.calendar,
        semestre=ctx.semestre,
        teacher_availability=state.teacher_availability,
        sae_days_by_course=ctx.sae_days_by_course,
        rooms=state.rooms,
        planning_events=ctx.planning_events,
        planning_event_slots=ctx.planning_event_slots,
        exceptions=ctx.exceptions,
        teacher_contacts=load_teacher_contacts(state.config_dir),
        sae_supervisor_dates=ctx.sae_supervisor_dates,
    )
    return HTMLResponse(html)


@app.get("/health")
def health() -> Response:
    """503 quand un planning existe en base mais n'a pas pu être chargé
    (audit du 29/09/2026, P1-6) : le `HEALTHCHECK` Docker marque alors le
    conteneur en échec au lieu de servir un planning vide en silence."""
    state = get_state()
    if state.current_run_id is not None and (state.restauration_erreur or not state.timetable):
        return JSONResponse(
            status_code=503,
            content={
                "status": "degraded",
                "version": "1.0.0",
                "detail": state.restauration_erreur or "Planning enregistré mais non chargé.",
            },
        )
    return JSONResponse({"status": "ok", "version": "1.0.0", "donnees_privees": _donnees_privees_en_place()})


def _donnees_privees_en_place() -> bool:
    """Vrai quand les fichiers privés des enseignants sont dans le volume
    (repère posé par `scripts/docker-entrypoint.sh`). Ne révèle aucun contenu."""
    import os
    from pathlib import Path

    prive = Path(os.environ.get("CAL_IUT_PRIVE_DIR") or Path(__file__).resolve().parents[3] / "data" / "state" / "prive")
    return (prive / ".copie_ok").is_file()


@app.get("/calendrier/sae", response_model=CalendrierSaeResponse)
def calendrier_sae(semestre: str = "") -> CalendrierSaeResponse:
    """Fenêtres SAE (projet/éval, plusieurs jours COMPLETS, sans salle ni
    horaire précis — cf. `SaeFenetreResponse`) — repère informatif pour
    l'EDT, jamais une réservation : de vraies séances WS* viendront s'y
    placer plus tard (retour utilisateur 07/09/2026). `semestre` vide =
    toutes les SAE connues, tous semestres confondus.

    `week_offset=0` volontairement : les `week` renvoyés sont ABSOLUS,
    directement comparables à `PlacedSessionWithRoom.week` — S1/S3/S5
    partagent de toute façon le même `semester_week_offset` (rentrée
    commune du 31/08/2026), donc ce choix ne change rien pour eux ; S2/S4/S6
    (rentrée du 01/02/2027) restent corrects puisque `date_to_week_day_any`
    calcule l'index absolu à partir du calendrier, pas d'un offset supposé.
    """
    from cal_iut.ingestion.planning_loader import (
        load_mmi_planning_for_semestres,
        sae_windows_as_week_days,
    )

    state = get_state()
    planning = load_mmi_planning_for_semestres(
        state.config_dir.parents[1], [semestre] if semestre else []
    )
    n_weeks = len(state.calendar.teaching_mondays)
    jours_par_code = sae_windows_as_week_days(
        planning, state.calendar.date_to_week_day_any, 0, n_weeks
    )

    fenetres: list[SaeFenetreResponse] = []
    for window in planning.sae_windows:
        jours: set[tuple[int, int]] = set()
        for code in window.course_codes:
            jours |= jours_par_code.get(code, set())
        if not jours:
            continue
        fenetres.append(
            SaeFenetreResponse(
                course_code=window.course_codes[0] if window.course_codes else window.label,
                label=window.label,
                parcours=window.parcours,
                group_labels=list(window.group_labels) if window.group_labels else None,
                jours=[
                    SaeJourResponse(semaine=w, jour=d)
                    for w, d in sorted(jours)
                ],
            )
        )
    return CalendrierSaeResponse(fenetres=fenetres)


_cache_lectures = cache_http.CacheParRevision(taille_max=256)


@app.get("/meta", response_model=MetaResponse)
def get_meta(request: Request) -> Response:
    """ETag + cache par révision (cf. `api/cache_http.py`) : relu à chaque
    démarrage de l'interface, il ne change pour ainsi dire jamais."""
    return cache_http.repondre(
        request, _cache_lectures, ("meta",), lambda: cache_http.serialiser_json(_calculer_meta())
    )


def _calculer_meta() -> MetaResponse:
    state = get_state()
    parcours_list = sorted({g.parcours for g in state.groups})
    # Même filtre que le payload de l'interface (cf. `html_view.build_payload`) :
    # un groupe sans aucune séance n'est pas proposé — cas des groupes TP des
    # cohortes à groupe unique, conservés côté solveur mais dont toutes les
    # séances sont émises en TD sur le groupe TD.
    groups_with_sessions = {gid for s in state.sessions for gid in s.group_ids}
    visible_groups = [g for g in state.groups if g.kind == "promo" or g.id in groups_with_sessions] or state.groups
    return MetaResponse(
        groups=[
            GroupMeta(
                id=g.id,
                label=g.label,
                parcours=g.parcours,
                kind=g.kind,
                related_ids=related_group_ids(g, state.groups),
                annee=g.annee,
            )
            for g in visible_groups
        ],
        rooms=[RoomMeta(id=r.id, label=r.label, capacity=r.capacity, room_type=r.room_type.value) for r in state.rooms],
        parcours=parcours_list,
        semestres=["S1", "S2", "S3", "S4", "S5", "S6"],
        years=[
            YearMeta(
                id=year_id,
                label=label,
                semestres=semestres,
                parcours=_parcours_for_year(parcours_list, year_id),
            )
            for year_id, label, semestres in YEAR_DEFINITIONS
        ],
    )


@app.get("/weights", response_model=WeightsResponse)
def get_weights() -> WeightsResponse:
    repo = get_repo()
    w = repo.get_or_create_weights()
    return WeightsResponse(weights=repo.weights_as_dict(), reason=w.reason)


# `/ingest`, `/solve`, `/solve/async`, `/regen/week` : réservées aux admins
# (audit 29/09/2026, P1-5). Aucun écran ne les appelle plus (la génération se
# fait en CLI), et chacune peut défaire le travail de tout le monde : `/solve`
# remplace tout le planning, `/ingest` remplace les séances en remettant
# leurs verrous à False.
@app.post("/ingest", dependencies=[Depends(accounts.require_role("admin"))])
@ecriture_planning
def ingest(body: IngestRequest) -> dict[str, object]:
    state = get_state()
    result = run_ingestion(
        state.config_dir,
        parcours=body.parcours,
        semestre=body.semestre,
        semestre_group=body.semestre_group,
    )
    state.sessions = result.sessions
    state.courses = result.courses
    state.sessions_by_id = {s.id: s for s in result.sessions}
    state.sessions, state.sessions_by_id = custom_sessions.merge_into(
        state.sessions, state.sessions_by_id
    )
    session_overrides.apply_to(state.sessions_by_id)
    surcharges_reference.appliquer_intitules(state.sessions, state.courses)
    state.filter_parcours = body.parcours
    state.filter_semestre = body.semestre
    state.semestre_group = body.semestre_group
    revision.incrementer("ingest")
    return result.stats


@app.get("/sessions")
def list_sessions(parcours: str | None = None, semestre: str | None = None, group_id: str | None = None) -> list[dict[str, object]]:
    state = get_state()
    sessions = state.sessions
    if parcours:
        sessions = [s for s in sessions if s.parcours == parcours]
    if semestre:
        sessions = [s for s in sessions if s.semestre == semestre]
    if group_id:
        scope = expand_group_filter(group_id, state.groups)
        sessions = [s for s in sessions if scope.intersection(s.group_ids)]
    return [s.model_dump(mode="json") for s in sessions]


def _solve_and_persist(body: SolveRequest) -> TimetableResponse:
    """
    Cœur de `/solve` : même logique de résolution (mode paliers par défaut,
    identique quel que soit l'appelant) — extrait pour être réutilisée à la
    fois par l'endpoint synchrone et par le job asynchrone
    (`POST /solve/async`), sans dupliquer ni dégrader la résolution elle-même.
    """
    state = get_state()
    if not state.sessions:
        raise HTTPException(400, "Run POST /ingest first")

    unlocked = _filter_unlocked(state.sessions, body.parcours, body.semestre)
    locked = [s for s in state.sessions if s.locked]
    gap_weight = body.gap_weight or state.objective_weights.get("gap_penalty", 100)

    optimize_gaps = body.optimize_gaps and len(unlocked) <= 150
    solver = TimetableSolver(
        SolverConfig(weeks=body.weeks, gap_weight=gap_weight, optimize_gaps=optimize_gaps)
    )
    all_sessions = unlocked + locked
    if body.decomposed:
        solve_fn = solver.solve_decomposed
    elif body.legacy_weighted:
        solve_fn = solver.solve
    else:
        solve_fn = solver.solve_tiered

    # Run global multi-parcours : le semestre "ancre" (S1 pour odd, S2 pour
    # even) résout calendrier/horizon — les 3 semestres d'un même groupe le
    # partagent déjà par construction (cf. SEMESTRE_GROUPS).
    semestre_group = body.semestre_group or state.semestre_group
    resolved_semestre = body.semestre or state.filter_semestre
    if semestre_group and not resolved_semestre:
        resolved_semestre = SEMESTRE_GROUP_ANCHOR[semestre_group]

    try:
        result = solve_fn(
            all_sessions,
            # + occupations hors MMI relevées dans Celcat : contraintes dures,
            # comme une indisponibilité datée (cf. `api/occupations_externes.py`).
            occupations_externes.disponibilites_avec_externes(state, state.teacher_availability),
            calendar=state.calendar,
            student_presences=state.student_presences,
            semestre=resolved_semestre,
            groups=state.groups,
            duos=state.teacher_duos,
        )
    except MemoryError:
        raise HTTPException(
            507,
            "Mémoire insuffisante pour le solveur — réessayez avec optimize_gaps=false",
        ) from None

    if result.status not in ("OPTIMAL", "FEASIBLE"):
        raise HTTPException(422, f"Solver failed: {result.status}")

    sessions_by_id = {s.id: s for s in all_sessions}
    placements = _merge_locked_placements(result.placements, locked, state.timetable)

    with_rooms = (
        assign_rooms(
            placements, sessions_by_id, state.rooms, state.groups, state.room_rules,
            state.teacher_duos, reserved=occupations_externes.reservations_effectives(state),
        )
        if body.assign_rooms
        else [
            PlacedSessionWithRoom(
                session_id=p.session_id,
                week=p.week,
                day=p.day,
                slot=p.slot,
                course_code=p.course_code,
                group_ids=p.group_ids,
                teacher_codes=p.teacher_codes,
            )
            for p in placements
        ]
    )

    quality = compute_quality(placements, sessions_by_id)
    # Résolution faite SANS le verrou (jusqu'à 15 min) ; seul le
    # remplacement du planning le prend (P1-4). Un solve remplace TOUT le
    # planning : c'est son contrat (route admin, cf. P1-5).
    with verrou_planning:
        state.timetable = with_rooms
        state.sessions_by_id = sessions_by_id
        state.last_status = result.status
        state.last_objective_value = result.objective_value
        state.last_gap_penalty = result.gap_penalty

        repo = get_repo()
        sauvegardes_db.sauvegarder_avant_remplacement(state.db_path)
        run = repo.save_run(
            # Run de groupe (S1+S3+S5 ou S2+S4+S6) : enregistré sous le
            # sentinelle ODD/EVEN, comme `cal-iut load-run`. Sous « S1 », un
            # run du groupe pair aurait remplacé le planning du groupe
            # impair (cf. `PlanningRepository.save_run`) et n'aurait pas été
            # reconnu au redémarrage (`_try_restore_latest`).
            parcours=body.parcours or state.filter_parcours or ("MMI" if semestre_group else "BUT1"),
            semestre=body.semestre
            or state.filter_semestre
            or (semestre_group.upper() if semestre_group else "S1"),
            status=result.status,
            objective_value=result.objective_value,
            gap_penalty=result.gap_penalty,
            weeks=solver.config.weeks,  # résolu (calendrier) par solver.solve(), plus jamais None ici
            solver_placements=[_placement_dict(p) for p in with_rooms],
            current_placements=[_placement_dict(p, sessions_by_id) for p in with_rooms],
        )
        state.current_run_id = run.id
        revision.incrementer("solve")

    return _build_response(result.status, result.objective_value, result.gap_penalty, with_rooms, sessions_by_id, quality, run.id)


@app.post("/solve", response_model=TimetableResponse, dependencies=[Depends(accounts.require_role("admin"))])
def solve(body: SolveRequest) -> TimetableResponse:
    global _current_job
    with _job_lock:
        motif = _calcul_long_en_cours()
        if motif:
            raise HTTPException(409, motif)
        # Enregistré comme un job : la régénération et le lissage refusent
        # ainsi de démarrer pendant un solve synchrone aussi.
        job = SolveJob(job_id=str(uuid.uuid4()), status="running")
        _current_job = job
    try:
        response = _solve_and_persist(body)
    except BaseException:
        job.status = "error"
        raise
    job.result = response
    job.status = "done"
    return response


@app.post("/solve/async", dependencies=[Depends(accounts.require_role("admin"))])
def solve_async(body: SolveRequest) -> dict[str, str]:
    """
    Variante non bloquante de `/solve` : lance la même résolution (identique,
    aucune perte de qualité) dans un thread d'arrière-plan et rend la main
    immédiatement — utile car un run BUT1-S1 complet peut prendre jusqu'à
    900s (cf. docs/DATA.md §12.3), largement au-delà d'un timeout HTTP
    raisonnable. Suivre l'avancement via `GET /solve/status`.
    """
    global _current_job
    state = get_state()
    if not state.sessions:
        raise HTTPException(400, "Run POST /ingest first")

    with _job_lock:
        motif = _calcul_long_en_cours()
        if motif:
            raise HTTPException(409, motif)
        job = SolveJob(job_id=str(uuid.uuid4()), status="running")
        _current_job = job

    def _worker() -> None:
        try:
            response = _solve_and_persist(body)
            job.result = response
            job.status = "done"
        except HTTPException as exc:
            job.error_detail = str(exc.detail)
            job.error_status = exc.status_code
            job.status = "error"
        except Exception as exc:  # sécurité : ne jamais laisser le job bloqué en "running"
            job.error_detail = str(exc)
            job.error_status = 500
            job.status = "error"

    threading.Thread(target=_worker, daemon=True, name=f"solve-{job.job_id}").start()
    return {"job_id": job.job_id, "status": "running"}


@app.get("/solve/status")
def solve_status(job_id: str | None = None) -> dict[str, object]:
    """Statut du dernier job `/solve/async` (ou d'un `job_id` précis)."""
    if _current_job is None or (job_id and job_id != _current_job.job_id):
        raise HTTPException(404, "Aucun job trouvé")
    job = _current_job
    if job.status == "done":
        return {"job_id": job.job_id, "status": "done", "result": job.result}
    if job.status == "error":
        return {"job_id": job.job_id, "status": "error", "error": job.error_detail}
    return {"job_id": job.job_id, "status": "running"}


@app.post("/regen/week", dependencies=[Depends(accounts.require_role("admin"))])
def regen_week(body: RegenRequest) -> dict[str, str]:
    """
    Régénère UNE semaine future, ou cette semaine + la suivante
    (`extend_next`) — jamais une semaine passée/en cours (cf.
    `week_status`), jamais tout le semestre. Même patron asynchrone que
    `POST /solve/async` (thread + verrou global) : un recalcul même sur 2
    semaines reste de l'ordre de la minute.
    """
    global _current_regen_job
    state = get_state()
    if not state.timetable:
        raise HTTPException(400, "Aucun planning — lancez POST /solve d'abord")

    weeks = [body.week, body.week + 1] if body.extend_next else [body.week]

    with _job_lock:
        motif = _calcul_long_en_cours()
        if motif:
            raise HTTPException(409, motif)
        job = RegenJob(job_id=str(uuid.uuid4()), status="running")
        _current_regen_job = job

    def _worker() -> None:
        try:
            repo = get_repo()
            result = regen_and_persist(state, repo, weeks)
            # Chaque séance déplacée part dans la file Celcat, comme un
            # déplacement manuel (P1-5) : sans ça, Celcat gardait l'ancien
            # créneau.
            for session_id in result.deplacees:
                _apres_ecriture_planning(session_id, "update")
            job.result = RegenResultResponse(
                status=result.status,
                touched_weeks=result.touched_weeks,
                placements=[_to_placement(p, state.sessions_by_id) for p in result.placements],
                message=result.message,
            )
            job.status = "done"
        except RegenError as exc:
            job.error_detail = str(exc)
            job.error_status = 409
            job.status = "error"
        except Exception as exc:  # sécurité : ne jamais laisser le job bloqué en "running"
            job.error_detail = str(exc)
            job.error_status = 500
            job.status = "error"
        finally:
            # Thread d'arrière-plan : la réponse HTTP est partie depuis
            # longtemps, le filet du middleware ne voit pas cette écriture.
            # `finally` : un échec à mi-chemin peut avoir déjà remplacé une
            # partie du planning.
            revision.incrementer("regen")

    threading.Thread(target=_worker, daemon=True, name=f"regen-{job.job_id}").start()
    return {"job_id": job.job_id, "status": "running"}


@app.get("/regen/status")
def regen_status(job_id: str | None = None) -> dict[str, object]:
    """Statut du dernier job `/regen/week` (ou d'un `job_id` précis)."""
    if _current_regen_job is None or (job_id and job_id != _current_regen_job.job_id):
        raise HTTPException(404, "Aucun job trouvé")
    job = _current_regen_job
    if job.status == "done":
        return {"job_id": job.job_id, "status": "done", "result": job.result}
    if job.status == "error":
        return {"job_id": job.job_id, "status": "error", "error": job.error_detail}
    return {"job_id": job.job_id, "status": "running"}


@app.get("/weeks/status")
def weeks_status() -> list[dict[str, object]]:
    """Statut past/current/future de chaque semaine affichée — sert au
    rendu initial ET au ré-affichage léger après une action (déplacement/
    régénération), sans recharger toute la page."""
    state = get_state()
    if not state.timetable:
        return []
    semestre = resolve_semestre(state)
    n_weeks = (max((p.week for p in state.timetable), default=-1)) + 1
    return [{"week": w, "status": week_status(state.calendar, semestre, w)} for w in range(n_weeks)]


@app.post("/exceptions", response_model=ExceptionResponse, dependencies=[Depends(accounts.require_role("edit"))])
def create_exception(body: ExceptionCreateRequest) -> ExceptionResponse:
    state = get_state()
    repo = get_repo()
    exc_date = _date.fromisoformat(body.exception_date)

    semestre = resolve_semestre(state)
    week_offset_mapped = state.calendar.date_to_week_day_any(exc_date)
    if week_offset_mapped is not None:
        rel_week = week_offset_mapped[0] - semester_week_offset(state.calendar, semestre)
        if week_status(state.calendar, semestre, rel_week) != "future":
            raise HTTPException(409, "Cette date tombe sur une semaine passée/en cours — non modifiable")

    row = repo.create_exception(
        kind=body.kind, exception_date=exc_date, teacher_code=body.teacher_code,
        room_id=body.room_id, slots=body.slots, reason=body.reason,
    )
    revision.incrementer("exception")
    return _exception_to_response(row)


@app.get("/exceptions", response_model=list[ExceptionResponse])
def list_exceptions(active_only: bool = True) -> list[ExceptionResponse]:
    repo = get_repo()
    return [_exception_to_response(r) for r in repo.list_exceptions(active_only=active_only)]


@app.delete("/exceptions/{exception_id}", dependencies=[Depends(accounts.require_role("edit"))])
def delete_exception(exception_id: int) -> dict[str, bool]:
    repo = get_repo()
    ok = repo.deactivate_exception(exception_id)
    if not ok:
        raise HTTPException(404, "Exception introuvable")
    revision.incrementer("exception")
    return {"deleted": True}


def _image_tache_to_response(image) -> ImageTacheResponse:
    return ImageTacheResponse(
        id=image.id, nom=image.nom, type=image.type_mime, taille=image.taille,
        largeur=image.largeur, hauteur=image.hauteur, cree_par=image.cree_par,
        cree_le=image.cree_le.isoformat(), url=f"/taches/{image.tache_id}/images/{image.id}",
    )


def _tache_to_response(row, images: list | None = None) -> TacheResponse:
    return TacheResponse(
        id=row.id, titre=row.titre, description=row.description, colonne=row.colonne, ordre=row.ordre,
        enseignant_code=row.enseignant_code, concerne=row.concerne,
        # `None` = ligne créée avant ces champs (colonnes nullables sans
        # défaut SQL, cf. `db/models.py::Tache`) — lue comme "edt" / "normale"
        # ici, jamais renvoyée telle quelle (le schéma `Literal` la refuserait).
        categorie=row.categorie or "edt",
        priorite=row.priorite or "normale",
        date_debut=row.date_debut.isoformat() if row.date_debut else None,
        date_fin=row.date_fin.isoformat() if row.date_fin else None,
        cree_par=row.cree_par, cree_le=row.cree_le.isoformat(), maj_le=row.maj_le.isoformat(),
        fait_le=row.fait_le.isoformat() if row.fait_le else None,
        images=[_image_tache_to_response(i) for i in images or []],
    )


def _parser_date_tache(valeur: str | None, champ: str) -> _date | None:
    if valeur is None:
        return None
    try:
        return _date.fromisoformat(valeur)
    except ValueError as exc:
        raise HTTPException(422, f"{champ} : date invalide (attendu AAAA-MM-JJ).") from exc


def _valider_plage_dates(date_debut: _date | None, date_fin: _date | None) -> None:
    if date_fin is not None and date_debut is None:
        raise HTTPException(422, "date_fin ne peut pas être renseignée sans date_debut.")
    if date_debut is not None and date_fin is not None and date_fin < date_debut:
        raise HTTPException(422, "La date de fin doit être postérieure ou égale à la date de début.")


@app.post("/taches", response_model=TacheResponse, dependencies=[Depends(accounts.require_role("edit"))])
def create_tache(body: TacheCreateRequest, request: Request) -> TacheResponse:
    user: User = request.state.user
    date_debut = _parser_date_tache(body.date_debut, "date_debut")
    date_fin = _parser_date_tache(body.date_fin, "date_fin")
    _valider_plage_dates(date_debut, date_fin)
    repo = get_repo()
    row = repo.create_tache(
        titre=body.titre, cree_par=user.email, description=body.description, colonne=body.colonne,
        ordre=body.ordre, enseignant_code=body.enseignant_code, concerne=body.concerne,
        categorie=body.categorie, priorite=body.priorite,
        date_debut=date_debut, date_fin=date_fin,
    )
    revision.incrementer("tache")
    return _tache_to_response(row)


@app.get("/taches", response_model=list[TacheResponse])
def list_taches() -> list[TacheResponse]:
    repo = get_repo()
    images = repo.images_par_tache()
    return [_tache_to_response(r, images.get(r.id)) for r in repo.list_taches()]


@app.patch("/taches/{tache_id}", response_model=TacheResponse, dependencies=[Depends(accounts.require_role("edit"))])
def update_tache(tache_id: int, body: TacheUpdateRequest) -> TacheResponse:
    repo = get_repo()
    existante = repo.get_tache(tache_id)
    if existante is None:
        raise HTTPException(404, "Tâche introuvable.")

    champs: dict[str, object] = {}
    if body.titre is not None:
        champs["titre"] = body.titre
    if body.description is not None:
        champs["description"] = body.description
    if body.colonne is not None:
        champs["colonne"] = body.colonne
    if body.ordre is not None:
        champs["ordre"] = body.ordre
    if body.enseignant_code is not None:
        champs["enseignant_code"] = body.enseignant_code
    if body.concerne is not None:
        # Chaîne vide acceptée = retirer l'attribution (une carte peut
        # redevenir « pour personne en particulier »), contrairement aux
        # autres champs où `None` signifie « non fourni ».
        champs["concerne"] = body.concerne.strip() or None
    if body.categorie is not None:
        champs["categorie"] = body.categorie
    if body.priorite is not None:
        champs["priorite"] = body.priorite

    # Dates : validées contre le mélange futur(champs fournis)/existant, pas
    # seulement contre ce que le PATCH apporte — un PATCH qui ne change QUE
    # `date_fin` doit quand même être comparé à `date_debut` déjà en base.
    date_debut = _parser_date_tache(body.date_debut, "date_debut") if body.date_debut is not None else existante.date_debut
    date_fin = _parser_date_tache(body.date_fin, "date_fin") if body.date_fin is not None else existante.date_fin
    if body.date_debut is not None:
        champs["date_debut"] = date_debut
    if body.date_fin is not None:
        champs["date_fin"] = date_fin
    _valider_plage_dates(date_debut, date_fin)

    row = repo.update_tache(tache_id, **champs)
    assert row is not None
    revision.incrementer("tache")
    return _tache_to_response(row, repo.images_de_tache(tache_id))


@app.delete("/taches/{tache_id}", dependencies=[Depends(accounts.require_role("edit"))])
def delete_tache(tache_id: int) -> dict[str, bool]:
    repo = get_repo()
    with pieces_jointes.verrou:
        ok = repo.delete_tache(tache_id)
        if not ok:
            raise HTTPException(404, "Tâche introuvable.")
        # Lignes des images supprimées avec la tâche (`repository.
        # delete_tache`) ; les fichiers ici, dossier entier.
        pieces_jointes.supprimer_dossier(tache_id)
    revision.incrementer("tache")
    return {"deleted": True}


# ── Images jointes aux tâches (30/09/2026) ──────────────────────────────
#
# Cf. `api/pieces_jointes.py` (vérification sur les octets, nettoyage des
# métadonnées, stockage dans le volume, limites). Droits = ceux des tâches :
# lecture pour tout compte actif qui lit `GET /taches` (jamais un lien
# public `?t=`, jamais un compte « Accès API » par cookie — cf.
# `_LIEN_PERSO_CHEMINS` et `_perimetre_role_api`, qui ne les ouvrent pas),
# ajout et suppression pour `edit`/`admin`. Une clé API lit les images par
# `/api/v1/taches/{id}/images/{image_id}` (`api/v1.py`).


def _entetes_image(image) -> dict[str, str]:
    return {
        "Content-Disposition": pieces_jointes.content_disposition(image.nom),
        "X-Content-Type-Options": "nosniff",
        # Le contenu d'un identifiant ne change jamais (identifiants jamais
        # réattribués, cf. `db/models.py::TacheImage`) : un jour de cache
        # NAVIGATEUR (`private` : jamais un proxy partagé).
        "Cache-Control": "private, max-age=86400",
        # Ouverte seule dans un onglet, l'image ne peut rien exécuter ni
        # charger (défense en plus du type vérifié et de `nosniff`).
        "Content-Security-Policy": "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; sandbox",
        "Cross-Origin-Resource-Policy": "same-origin",
    }


def servir_image_tache(tache_id: int, image_id: int):
    """Réponse fichier d'une image de tâche — partagée avec `api/v1.py`."""
    from fastapi.responses import FileResponse

    image = get_repo().get_image_tache(tache_id, image_id)
    if image is None:
        raise HTTPException(404, "Image introuvable.")
    if image.type_mime not in pieces_jointes.TYPES_ACCEPTES:
        raise HTTPException(404, "Image introuvable.")
    try:
        fichier = pieces_jointes.chemin(tache_id, image.fichier)
    except ValueError:
        raise HTTPException(404, "Image introuvable.") from None
    if not fichier.is_file():
        # Base restaurée sans le volume, fichier retiré à la main… (cf.
        # docstring de `api/pieces_jointes.py`, « Sauvegardes »).
        raise HTTPException(404, "Fichier de l'image introuvable sur le serveur.")
    return FileResponse(fichier, media_type=image.type_mime, headers=_entetes_image(image))


def _enregistrer_image_tache(tache_id: int, contenu: bytes, nom_client: str | None, auteur: str) -> TacheResponse:
    repo = get_repo()
    if repo.get_tache(tache_id) is None:
        raise HTTPException(404, "Tâche introuvable.")
    try:
        image = pieces_jointes.analyser(contenu)
    except pieces_jointes.ImageRefusee as exc:
        raise HTTPException(exc.statut, exc.message) from None
    with pieces_jointes.verrou:
        # Relue sous le verrou, dans une session neuve (la précédente
        # resservirait l'objet déjà chargé) : une tâche supprimée entre-temps
        # ne reçoit pas de fichier orphelin.
        repo = get_repo()
        if repo.get_tache(tache_id) is None:
            raise HTTPException(404, "Tâche introuvable.")
        existantes = repo.images_de_tache(tache_id)
        if len(existantes) >= pieces_jointes.MAX_IMAGES_PAR_TACHE:
            raise HTTPException(
                409, f"Cette tâche a déjà {pieces_jointes.MAX_IMAGES_PAR_TACHE} images : retirez-en une d'abord."
            )
        total = sum(i.taille for i in existantes) + len(image.contenu)
        if total > pieces_jointes.TAILLE_MAX_TOTALE_PAR_TACHE:
            raise HTTPException(
                413,
                "Images trop lourdes pour une seule tâche : "
                f"{pieces_jointes.libelle_taille(pieces_jointes.TAILLE_MAX_TOTALE_PAR_TACHE)} au total au maximum.",
            )
        fichier = pieces_jointes.ecrire(tache_id, image.contenu, image.extension)
        try:
            repo.ajouter_image_tache(
                tache_id=tache_id, fichier=fichier, nom=pieces_jointes.nom_affichable(nom_client, image.extension),
                type_mime=image.type_mime, taille=len(image.contenu), largeur=image.largeur,
                hauteur=image.hauteur, cree_par=auteur,
            )
        except Exception:
            pieces_jointes.supprimer(tache_id, fichier)
            raise
    revision.incrementer("tache")
    return _tache_to_response(repo.get_tache(tache_id), repo.images_de_tache(tache_id))


@app.post(
    "/taches/{tache_id}/images", response_model=TacheResponse,
    dependencies=[Depends(accounts.require_role("edit"))],
)
async def ajouter_image_tache(tache_id: int, request: Request) -> TacheResponse:
    """Une image par requête, `multipart/form-data`, champ `fichier`. Rend la
    tâche à jour (liste des images comprise).

    Corps lu à la main (et non par un paramètre `UploadFile`) : FastAPI
    lirait tout le corps AVANT tout contrôle, sans limite de taille. Ici la
    taille annoncée est vérifiée d'abord, puis au plus `TAILLE_MAX_IMAGE + 1`
    octets du fichier sont lus. Derrière nginx, `client_max_body_size`
    (9m sur cette seule route) coupe de toute façon avant."""
    from starlette.concurrency import run_in_threadpool
    from starlette.datastructures import UploadFile as _FichierRecu

    longueur = request.headers.get("content-length")
    if longueur is None:
        raise HTTPException(411, "Envoi sans taille annoncée (en-tête Content-Length manquant).")
    try:
        octets = int(longueur)
    except ValueError:
        raise HTTPException(400, "En-tête Content-Length invalide.") from None
    if octets > pieces_jointes.TAILLE_MAX_REQUETE:
        raise HTTPException(
            413, f"Image trop lourde : {pieces_jointes.libelle_taille(pieces_jointes.TAILLE_MAX_IMAGE)} au maximum."
        )
    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        raise HTTPException(415, "Envoi attendu en multipart/form-data, champ « fichier ».")
    formulaire = await request.form(max_files=1, max_fields=4)
    try:
        recu = formulaire.get("fichier")
        if not isinstance(recu, _FichierRecu):
            raise HTTPException(422, "Champ « fichier » manquant.")
        contenu = await recu.read(pieces_jointes.TAILLE_MAX_IMAGE + 1)
        nom_client = recu.filename
    finally:
        await formulaire.close()
    if len(contenu) > pieces_jointes.TAILLE_MAX_IMAGE:
        raise HTTPException(
            413, f"Image trop lourde : {pieces_jointes.libelle_taille(pieces_jointes.TAILLE_MAX_IMAGE)} au maximum."
        )
    user: User = request.state.user
    return await run_in_threadpool(_enregistrer_image_tache, tache_id, contenu, nom_client, user.email)


@app.get("/taches/{tache_id}/images/{image_id}")
def lire_image_tache(tache_id: int, image_id: int):
    return servir_image_tache(tache_id, image_id)


@app.delete(
    "/taches/{tache_id}/images/{image_id}", response_model=TacheResponse,
    dependencies=[Depends(accounts.require_role("edit"))],
)
def supprimer_image_tache(tache_id: int, image_id: int) -> TacheResponse:
    repo = get_repo()
    with pieces_jointes.verrou:
        fichier = repo.supprimer_image_tache(tache_id, image_id)
        if fichier is None:
            raise HTTPException(404, "Image introuvable.")
        pieces_jointes.supprimer(tache_id, fichier)
    revision.incrementer("tache")
    tache = repo.get_tache(tache_id)
    assert tache is not None
    return _tache_to_response(tache, repo.images_de_tache(tache_id))


def _exception_to_response(row) -> ExceptionResponse:
    return ExceptionResponse(
        id=row.id, kind=row.kind, exception_date=row.exception_date.isoformat(),
        teacher_code=row.teacher_code, room_id=row.room_id,
        slots=[int(s) for s in row.slots.split(",")] if row.slots else None,
        reason=row.reason, active=row.active,
    )


@app.get("/timetable", response_model=TimetableResponse)
def get_timetable(
    request: Request,
    group_id: str | None = None,
    teacher_code: str | None = None,
    room_id: str | None = None,
    week: int | None = None,
) -> Response:
    """Clé de cache = révision + filtres (cf. `api/cache_http.py`) : la Vue
    Semaine et la Vue Promo le relisent après chaque action."""
    cle = ("timetable", group_id or "", teacher_code or "", room_id or "", "" if week is None else week)
    return cache_http.repondre(
        request, _cache_lectures, cle,
        lambda: cache_http.serialiser_json(_calculer_timetable(group_id, teacher_code, room_id, week)),
    )


def _calculer_timetable(
    group_id: str | None, teacher_code: str | None, room_id: str | None, week: int | None,
    state: object | None = None,
) -> TimetableResponse:
    """`state` : un autre état que celui en service (relecture d'un
    brouillon, `api/brouillons.py`)."""
    state = state or get_state()
    if not state.timetable:
        raise HTTPException(404, "No timetable — run POST /solve first")

    filtered = _filter_timetable(state.timetable, group_id, teacher_code, room_id, week, state.groups)
    quality = compute_quality(_as_placed(filtered), state.sessions_by_id)
    return _build_response("CACHED", None, 0, filtered, state.sessions_by_id, quality, state.current_run_id)


@app.get("/diff", response_model=DiffResponse)
def get_diff(request: Request, run_id: int | None = None) -> Response:
    """Relu après chaque déplacement : ETag + cache par révision (les
    corrections enregistrées ne changent qu'avec une écriture de placement)."""
    return cache_http.repondre(
        request, _cache_lectures, ("diff", run_id or ""),
        lambda: cache_http.serialiser_json(_calculer_diff(run_id)),
    )


def _calculer_diff(run_id: int | None) -> DiffResponse:
    repo = get_repo()
    rid = run_id or get_state().current_run_id
    entries = repo.get_diff(rid)
    changed = [e for e in entries if e.changed]
    return DiffResponse(
        run_id=rid,
        total=len(entries),
        changed_count=len(changed),
        entries=[DiffEntryResponse(**e.__dict__) for e in entries if e.changed],
    )


@app.get("/feedback/analysis", response_model=FeedbackAnalysisResponse)
def feedback_analysis(request: Request) -> Response:
    def _construire() -> bytes:
        analysis = analyze_corrections(get_repo().list_corrections())
        return cache_http.serialiser_json(FeedbackAnalysisResponse(**analysis))

    return cache_http.repondre(request, _cache_lectures, ("feedback-analysis",), _construire)


@app.post("/feedback/apply", dependencies=[Depends(accounts.require_role("edit"))])
def feedback_apply() -> dict[str, object]:
    repo = get_repo()
    result = apply_learned_weights(repo)
    if result.get("applied"):
        get_state().objective_weights = result["weights"]
    return result


@app.get("/export/json")
def export_json() -> list[dict[str, object]]:
    state = get_state()
    if not state.timetable:
        raise HTTPException(404, "No timetable")
    rows = build_export_rows(
        state.timetable, state.sessions_by_id,
        state.calendar, semester_week_offset(state.calendar, _export_semestre(state)),
    )
    return to_json(rows)


@app.get("/export/csv")
def export_csv() -> Response:
    state = get_state()
    if not state.timetable:
        raise HTTPException(404, "No timetable")
    rows = build_export_rows(
        state.timetable, state.sessions_by_id,
        state.calendar, semester_week_offset(state.calendar, _export_semestre(state)),
    )
    content = to_csv(rows)
    return Response(content=content, media_type="text/csv", headers={"Content-Disposition": "attachment; filename=emploi_du_temps.csv"})


# Retour utilisateur 04/09/2026 : « en temps réel ou 1h max » — ce qu'on
# contrôle vraiment (le serveur) est à jour à chaque requête ; ce qu'on ne
# contrôle PAS, c'est la fréquence à laquelle Google/Outlook/Apple repollent
# une URL .ics abonnée (souvent plusieurs heures, parfois ~24h pour Google —
# aucun en-tête ne force ça depuis le serveur).
#
# `no-cache` (et plus `no-store`) depuis le 29/09/2026 : un intermédiaire ou
# un agenda peut garder la réponse, mais DOIT la revalider avant de s'en
# resservir — jamais de flux périmé, comme avant. Ce qui change : la
# revalidation (`If-None-Match` sur l'ETag, dérivé de la révision de l'état,
# cf. `api/revision.py`) répond 304 sans corps tant que rien n'a bougé, au
# lieu de reconstruire et renvoyer tout le calendrier à chaque sondage.
_ICS_CACHE_CONTROL = "no-cache"


def _ics_items_for_placements(state: object, placements: list) -> list:
    """`IcsItem` par placement — date calculée depuis le SEMESTRE PROPRE à
    chaque séance (pas un semestre de référence unique, cf. `ics_feed.py`
    pour pourquoi c'est important pour un flux personnel)."""
    from cal_iut.api.ics_feed import IcsItem
    from cal_iut.export.formatter import SLOT_TIMES as _ICS_SLOT_TIMES

    items = []
    # Dates de dernière modification, lues en UNE fois : une requête par
    # séance ferait des centaines d'allers-retours pour un flux d'agenda
    # re-téléchargé toutes les six heures par chaque abonné.
    modifie_le = _ics_placements_updated_at(state)

    for p in placements:
        session = state.sessions_by_id.get(p.session_id)
        semestre = getattr(session, "semestre", None) or _export_semestre(state)
        # `duration_slots` (ex. 2 = bloc de 3h, "2×1h30 collées" —
        # `double_sessions.yaml`) N'ÉTAIT PAS lu ici : la fin d'un bloc de 3h
        # se calculait sur le SEUL créneau de départ (`_ICS_SLOT_TIMES[p.slot]`),
        # tronquant silencieusement la seconde moitié — la Vue Promo affichait
        # bien les 2 créneaux (WSA501D 9h30-12h30, 4/09/2026), le flux .ics
        # s'arrêtait à 11h. Retour utilisateur (04/09/2026, capture d'écran à
        # l'appui) : "j'ai bien une séance à 11h to 12h30". Fin = fin du
        # DERNIER créneau occupé, pas du premier.
        duree = max(1, getattr(session, "duration_slots", None) or 1)
        slot_fin = p.slot + duree - 1
        start = _ICS_SLOT_TIMES[p.slot][0] if 0 <= p.slot < len(_ICS_SLOT_TIMES) else ""
        end = _ICS_SLOT_TIMES[slot_fin][1] if 0 <= slot_fin < len(_ICS_SLOT_TIMES) else start
        items.append(IcsItem(
            session_id=p.session_id,
            course_code=p.course_code,
            course_name=getattr(session, "course_name", "") if session else "",
            date=_date_iso(state, semestre, p.week, p.day),
            time_start=start,
            time_end=end,
            room_label=getattr(p, "room_label", None),
            group_ids=list(p.group_ids or []),
            teacher_codes=list(p.teacher_codes or []),
            # Alimente `SEQUENCE`/`LAST-MODIFIED` : sans elle, un agenda déjà
            # abonné ne voit pas qu'une séance a bougé (retour de David
            # Annebicque, 29/08/2026).
            updated_at=modifie_le.get(p.session_id),
        ))
    return items


def _ics_all_day_sae_items(state: object, parcours: str | None) -> list:
    """Repères journée entière des fenêtres SAE — retour utilisateur
    07/09/2026 : « les SAE il faut que ça remonte » dans l'EDT/ICS. Jamais
    une réservation de créneau : de vraies séances WS* viennent s'y placer
    plus tard, à leurs propres horaires, sans lien avec ce repère indicatif.

    Le découpage en plages et la fusion des corrections locales vivent dans
    `ics_feed.fenetres_sae_pour_ics` — une fonction PURE, testable sans état
    applicatif ni fichiers de planning. C'est ce qui a permis de reproduire
    le défaut du 09/09/2026 (un bandeau de 89 jours pour 22 jours de SAE)
    sur des données minimales plutôt que sur toute la production.
    """
    from cal_iut.api.ics_feed import fenetres_sae_pour_ics

    fenetres, parcours_par_code = sources_fenetres_sae(state)
    return fenetres_sae_pour_ics(
        fenetres,
        parcours,
        parcours_par_code,
        updated_at=_ics_sae_modifie_le(state),
    )


def sources_fenetres_sae(state: object) -> tuple[list, dict[str, str]]:
    """Fenêtres SAE (tous semestres, corrections locales comprises) et repli
    de parcours par code — l'entrée de `ics_feed.periodes_sae`, partagée par
    les flux .ics et l'API v1 (`api/v1.py`) pour qu'ils ne divergent pas."""
    from cal_iut.ingestion.planning_loader import load_mmi_planning_for_semestres

    planning = load_mmi_planning_for_semestres(state.config_dir.parents[1], [])
    # Repli de parcours, pour les corrections locales dont la fenêtre
    # d'origine a disparu : le code de la SAE se retrouve dans les séances.
    parcours_par_code = {
        str(getattr(s_, "course_code", "")): str(getattr(s_, "parcours", ""))
        for s_ in getattr(state, "sessions", []) or []
        if getattr(s_, "course_code", None) and getattr(s_, "parcours", None)
    }
    return list(planning.sae_windows), parcours_par_code


def _ics_sae_modifie_le(state: object) -> object:
    """Quand les fenêtres SAE ont changé pour la dernière fois.

    Elles ne viennent pas de la base mais de fichiers de configuration :
    aucun horodatage à lire, contrairement aux placements
    (`CurrentPlacement.updated_at`). On prend donc la date de modification la
    plus récente des fichiers qui les déterminent.

    Sans cet horodatage, le `SEQUENCE` de chaque fenêtre valait 0 pour
    toujours : un agenda DÉJÀ abonné ne remplace un évènement que si ce
    numéro augmente, donc déplacer une SAE — ou corriger la façon dont on
    l'écrit — ne parvenait jamais à ceux qui l'avaient déjà reçue. C'est
    précisément ce qui aurait empêché le correctif « journée entière » du
    09/09/2026 d'atteindre les agendas déjà abonnés.

    Une date de fichier illisible rend None, jamais une exception : un flux
    .ics sans numéro de révision reste utile, un flux en erreur non.
    """
    from datetime import datetime

    racine = state.config_dir.parents[1]
    horodatages = []
    for motif in ("data/config/sae_corrections.yaml", "data/config/*.yaml"):
        for chemin in racine.glob(motif):
            try:
                horodatages.append(chemin.stat().st_mtime)
            except OSError:
                continue
    if not horodatages:
        return None
    return datetime.fromtimestamp(max(horodatages), tz=UTC)


def _ics_placements_updated_at(state: object) -> dict[str, object]:
    """`session_id -> updated_at`, lu en UNE fois — même source que
    `_ics_items_for_placements` (`CurrentPlacement`), factorisé ici pour
    être réutilisé par `/ics/version` sans dupliquer la requête DB."""
    if not state.current_run_id:
        return {}
    try:
        from cal_iut.db.models import CurrentPlacement

        return {
            row.session_id: row.updated_at
            for row in get_repo().db.query(CurrentPlacement).filter_by(run_id=state.current_run_id).all()
        }
    except Exception:  # noqa: BLE001 — pas d'horodatage vaut mieux qu'un crash
        return {}


def _ics_versions(state: object) -> dict[str, list[dict[str, object]]]:
    """Pour CHAQUE groupe et CHAQUE enseignant : la date de dernière
    modification et le lien `.ics` à réinterroger si elle a avancé.

    Retour utilisateur (04/09/2026) : un collègue qui développe sa propre
    appli EDT repolle les flux `.ics` en boucle serrée pour détecter un
    changement — « ça fait des requêtes de fou ». Ici il peut sonder CET
    endpoint (petit JSON, pas cher) et n'aller rechercher le `.ics` complet
    que pour les groupes/enseignants dont `derniere_modification` a bougé
    depuis son dernier sondage — pas de nouvelle infra (webhook, SSE),
    juste une manière économique de savoir QUOI rafraîchir.
    """
    from cal_iut.models.group_scope import expand_group_filter

    modifie_le = _ics_placements_updated_at(state)

    # Index UNE fois : session_ids par group_id "brut" (avant fusion de
    # cohorte) et par code enseignant — évite de reparcourir tout
    # `state.timetable` pour chacun des ~80 groupes/enseignants.
    par_groupe_brut: dict[str, list[str]] = {}
    par_enseignant: dict[str, list[str]] = {}
    for p in state.timetable:
        for gid in p.group_ids or []:
            par_groupe_brut.setdefault(gid, []).append(p.session_id)
        for code in p.teacher_codes or []:
            par_enseignant.setdefault(code, []).append(p.session_id)

    def _plus_recent(session_ids: list[str]) -> str | None:
        horodatages = [modifie_le[sid] for sid in session_ids if modifie_le.get(sid) is not None]
        if not horodatages:
            return None
        recent = max(horodatages)
        return recent.isoformat() if hasattr(recent, "isoformat") else str(recent)

    groupes = []
    for g in state.groups:
        cohort = expand_group_filter(g.id, state.groups)
        ids = [sid for cid in cohort for sid in par_groupe_brut.get(cid, [])]
        groupes.append({
            "id": g.id, "label": g.label,
            "derniere_modification": _plus_recent(ids),
            "lien": f"/ics/groupe/{g.id}.ics",
        })

    noms = {} if noms_publics_masques() else _noms_enseignants(state)
    enseignants = []
    for code in sorted(par_enseignant):
        enseignants.append({
            "code": code, "label": noms.get(code, code),
            "derniere_modification": _plus_recent(par_enseignant[code]),
            "lien": f"/ics/prof/{code}.ics",
        })

    return {"groupes": groupes, "enseignants": enseignants}


def _ics_versions_tous_semestres() -> dict[str, list[dict[str, object]]]:
    """`_ics_versions` sur tous les groupes de semestres en service : pour
    chaque groupe d'étudiants ou enseignant, la modification la plus
    récente des deux semestres (un flux .ics couvre l'année)."""
    from cal_iut.api import semestres_charges

    fusion: dict[str, dict[str, dict[str, object]]] = {"groupes": {}, "enseignants": {}}
    for etat in semestres_charges.etats_pour_les_flux():
        for famille, lignes in _ics_versions(etat).items():
            for ligne in lignes:
                cle = "id" if famille == "groupes" else "code"
                connue = fusion[famille].get(str(ligne[cle]))
                if connue is None:
                    fusion[famille][str(ligne[cle])] = dict(ligne)
                elif (ligne["derniere_modification"] or "") > (connue["derniere_modification"] or ""):
                    connue["derniere_modification"] = ligne["derniere_modification"]
    return {
        "groupes": list(fusion["groupes"].values()),
        "enseignants": sorted(fusion["enseignants"].values(), key=lambda e: str(e["code"])),
    }


@app.get("/ics/version")
def ics_version(request: Request) -> Response:
    """Petit JSON — dernière modification par groupe/enseignant, et le lien
    `.ics` à réinterroger si elle a avancé (cf. `_ics_versions`). Pensé
    pour être sondé BEAUCOUP plus souvent que les flux `.ics` complets
    (aucun calcul de calendrier, juste des horodatages)."""
    import json as _json

    return cache_http.repondre(
        request, _cache_lectures, ("ics-version",),
        lambda: _json.dumps(_ics_versions_tous_semestres(), ensure_ascii=False).encode("utf-8"),
        media_type="application/json; charset=utf-8", cache_control=_ICS_CACHE_CONTROL,
    )


@app.get("/ics/prof/{code}.ics")
def ics_teacher(code: str, request: Request) -> Response:
    """Flux .ics abonnable pour UN enseignant — cf. `api/ics_feed.py`.
    ETag + 304 : cf. `_ICS_CACHE_CONTROL`."""

    def _construire() -> bytes:
        from cal_iut.api import semestres_charges

        state = get_state()
        # Les deux semestres dans le même agenda, chacun daté par SON état.
        items = []
        noms: dict[str, str] = {}
        for etat in semestres_charges.etats_pour_les_flux():
            items += _ics_items_for_placements(
                etat, [p for p in etat.timetable if code in (p.teacher_codes or [])]
            )
            noms = {**_noms_enseignants(etat), **noms}
        if noms_publics_masques():
            noms = {}
        group_labels = {g.id: g.label for g in state.groups}
        from cal_iut.api.ics_feed import build_ics

        return build_ics(items, noms.get(code, code), f"prof-{code}", group_labels, noms).encode("utf-8")

    return cache_http.repondre(
        request, _cache_lectures, ("ics-prof", code), _construire,
        media_type="text/calendar; charset=utf-8", cache_control=_ICS_CACHE_CONTROL,
        entetes={"Content-Disposition": f'inline; filename="planning-{code}.ics"'},
    )


@app.get("/ics/groupe/{group_id}.ics")
def ics_groupe(group_id: str, request: Request) -> Response:
    """Flux .ics abonnable pour UN groupe (cohorte complète : CM promo + TD
    + TP jumelé, mêmes séances que sur son lien personnel) — cf.
    `api/ics_feed.py`."""
    from cal_iut.models.group_scope import expand_group_filter

    state = get_state()
    if not any(g.id == group_id for g in state.groups):
        raise HTTPException(404, f"Groupe {group_id} inconnu")

    def _construire() -> bytes:
        from cal_iut.api import semestres_charges

        cohort = expand_group_filter(group_id, state.groups)
        items = []
        noms: dict[str, str] = {}
        for etat in semestres_charges.etats_pour_les_flux():
            items += _ics_items_for_placements(
                etat, [p for p in etat.timetable if cohort.intersection(p.group_ids or [])]
            )
            noms = {**_noms_enseignants(etat), **noms}
        if noms_publics_masques():
            noms = {}
        group_labels = {g.id: g.label for g in state.groups}
        label = group_labels.get(group_id, group_id)
        parcours = next((g.parcours for g in state.groups if g.id == group_id), None)
        sae_items = _ics_all_day_sae_items(state, parcours)
        from cal_iut.api.ics_feed import build_ics

        return build_ics(items, label, f"groupe-{group_id}", group_labels, noms, sae_items).encode("utf-8")

    return cache_http.repondre(
        request, _cache_lectures, ("ics-groupe", group_id), _construire,
        media_type="text/calendar; charset=utf-8", cache_control=_ICS_CACHE_CONTROL,
        entetes={"Content-Disposition": f'inline; filename="planning-{group_id}.ics"'},
    )


def _check_move_editable(
    state: object,
    session_id: str,
    source_week: int,
    source_day: int,
    dest_week: int,
    dest_day: int,
    *,
    force: bool = False,
) -> None:
    """
    Rejette un déplacement (manuel, glisser-déposer) touchant une semaine
    passée ou en cours — que ce soit la semaine SOURCE ou DESTINATION. Ce
    contrôle n'existait pas jusqu'ici sur l'endpoint unitaire (`PATCH
    /placements/{id}`), seule la régénération par lot (`/regen/week`) le
    faisait — retrofit nécessaire : un simple glisser-déposer aurait pu
    déplacer une séance déjà passée sans qu'aucun garde-fou ne l'empêche.

    CONTOURNABLE via `force` depuis le 29/08/2026 (retour utilisateur :
    « il faut que les séances soient modifiables à tout moment pour
    l'instant en forçant, on est en train de tester donc on va unlock cela,
    mais ce sera sûrement à remettre par la suite »). Le cas qui l'a rendu
    nécessaire : un vacataire signale son indisponibilité le samedi pour la
    semaine qui commence le lundi — or le week-end bascule déjà sur cette
    semaine-là (`current_relative_week`), qui devient donc non modifiable
    au moment PRÉCIS où il faut la corriger.

    Le garde-fou reste actif par défaut : forcer est un geste explicite,
    jamais le comportement normal.

    `source_day`/`dest_day` (22/09/2026) : en plus du verrou de SEMAINE
    ci-dessus, `_dates_passees_motifs` ajoute un motif à granularité JOUR —
    cf. sa docstring pour la distinction (todo « ne pas pouvoir déplacer ou
    créer de séances sur des dates passées [...] vraiment une popup pour le
    forcer »).
    """
    motifs = _semaines_non_modifiables(state, session_id, source_week, dest_week, force=force)
    motifs += _dates_passees_motifs(state, session_id, source_week, source_day, dest_week, dest_day, force=force)
    if motifs:
        raise _refus_semaine_verrouillee(motifs)


def _refus_semaine_verrouillee(motifs: list[str]) -> HTTPException:
    """Le refus d'une semaine verrouillée, sous une forme que l'écran sait FORCER.

    Il était levé en SIMPLE TEXTE (`HTTPException(409, motifs[0])`). Or
    l'écran ne propose « Forcer » / « Créer quand même » que devant un
    conflit STRUCTURÉ portant `hard_conflicts` (cf. `utils/placement.ts::
    detailConflit`) : devant un texte, il l'affichait et s'arrêtait là. Un
    verrou forçable, qu'aucun bouton ne permettait de forcer.

    Signalé le 21/09/2026 : « je souhaite créer une séance, sur cette semaine
    mais je ne peux pas la forcer ». Le glisser-déposer de la Vue Promo
    échappait au défaut par sa vérification à blanc ; la création et le
    placement manuel, qui n'en font pas, tombaient droit dessus.

    PAS dans `blocking_conflicts` : ce verrou se lève en forçant, et l'y
    mettre ferait afficher « Impossible (non forçable) » — précisément
    l'inverse de ce qu'il est. Le libellé, lui, ne change pas : la Vue Promo
    y cherche « non modifiable » pour titrer sa modale.
    """
    return HTTPException(409, detail={
        "message": "Conflit",
        "hard_conflicts": list(motifs),
        "soft_warnings": [],
        "suggestions": [],
        "suggestions_note": None,
    })


def _semaines_non_modifiables(
    state: object, session_id: str, source_week: int, dest_week: int, *, force: bool = False
) -> list[str]:
    """Les motifs de `_check_move_editable`, RENDUS au lieu d'être levés.

    Existe pour la vérification à blanc (`validate_placement`), qui doit
    DÉCRIRE un obstacle et non le refuser : côté navigateur, une erreur HTTP
    sur la validation sort par le `catch` de `performMove` et n'atteint
    jamais la modale « Forcer le déplacement ». Le glisser-déposer de la Vue
    Promo ne faisait donc plus rien du tout sur la semaine EN COURS, sans
    même dire pourquoi (retour utilisateur 29/08/2026). Un motif rendu ici
    devient un `hard_conflict` ordinaire, donc forçable — ce que le verrou de
    semaine est explicitement censé être.
    """
    if force:
        return []
    session = state.sessions_by_id.get(session_id)
    semestre = session.semestre if session else resolve_semestre(state)
    return [
        f"Semaine {w + 1} non modifiable (statut : {status})"
        for w in sorted({source_week, dest_week})
        if (status := week_status(state.calendar, semestre, w)) != "future"
    ]


def _today() -> _date:
    """Point d'injection UNIQUE pour « aujourd'hui » (item A, todo « ne pas
    pouvoir déplacer ou créer de séances sur des dates passées [...] vraiment
    une popup pour le forcer », revu le 22/09/2026 par Jules : tout reste
    forçable, mais toucher le passé exige une confirmation forte).

    Chaque appelant de `_dates_passees_motifs` passe par ICI plutôt que par
    `date.today()` directement, pour que les tests gèlent la date avec
    `monkeypatch.setattr(cal_iut.api.main, "_today", lambda: date(...))`."""
    return _date.today()


_JOURS_SEMAINE_FR = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")


def _libelle_jour_date(d: _date) -> str:
    """« lundi 21/09/2026 » — même format court que `_indisponibilites_strictes`
    (`%d/%m/%Y`), avec le jour de semaine en toutes lettres devant : les deux
    messages « Date passée » (cf. `_dates_passees_motifs`) le citent tels
    quels dans le libellé exact validé par Jules."""
    return f"{_JOURS_SEMAINE_FR[d.weekday()]} {d.strftime('%d/%m/%Y')}"


def _dates_passees_motifs(
    state: object,
    session_id: str,
    source_week: int | None,
    source_day: int | None,
    dest_week: int | None,
    dest_day: int | None,
    *,
    force: bool = False,
) -> list[str]:
    """Item A (todo « ne pas pouvoir déplacer ou créer de séances sur des
    dates passées ou alors vraiment une popup pour le forcer ») — décision de
    Jules, propriétaire, le 22/09/2026 : TOUT reste forçable — créer, placer,
    déplacer, patcher — mais toucher une date déjà écoulée doit déclencher
    une confirmation FORTE. Cette fonction ne fait que DÉTECTER le cas, à
    granularité JOUR (contrairement à `_semaines_non_modifiables`, qui
    raisonne en semaine) ; c'est `_today()` ci-dessus qui sert de point
    d'injection unique pour « aujourd'hui ».

    RENDU, jamais levé — même contrat que `_semaines_non_modifiables` : bâtir
    la liste est la responsabilité de l'appelant, qui la combine à ses
    propres motifs (verrou de semaine, contraintes institutionnelles…) avant
    de décider s'il lève `_refus_semaine_verrouillee`. TOUJOURS un
    `hard_conflict` forçable, JAMAIS un `blocking_conflict` — cf. docstring
    de `_refus_semaine_verrouillee`, le même principe s'applique ici.

    `source_*` = où la séance est ACTUELLEMENT placée (`None` à la création,
    qui n'a pas encore de position). `dest_*` = où elle va (ou RESTE, si
    aucun déplacement n'est demandé — cf. les appelants qui patchent une
    séance sur place). Chaque case produit AU PLUS un motif, avec un libellé
    différent selon le rôle (« cette séance a déjà eu lieu » pour la source,
    « est déjà écoulé » pour la destination) — jamais les deux pour la MÊME
    date (patch d'identité sans déplacement : un seul message, celui de la
    source, une case qui ne bouge pas n'est pas « une destination »).
    """
    if force:
        return []
    session = state.sessions_by_id.get(session_id)
    semestre = session.semestre if session else resolve_semestre(state)
    offset = semester_week_offset(state.calendar, semestre)

    def _date_du_creneau(week: int | None, day: int | None) -> _date | None:
        if week is None or day is None:
            return None
        return state.calendar.week_day_to_date(offset + week, day)

    date_source = _date_du_creneau(source_week, source_day)
    date_dest = _date_du_creneau(dest_week, dest_day)
    today = _today()

    motifs: list[str] = []
    if date_source is not None and date_source < today:
        motifs.append(f"Date passée : cette séance a déjà eu lieu ({_libelle_jour_date(date_source)}).")
    if date_dest is not None and date_dest < today and date_dest != date_source:
        motifs.append(f"Date passée : le {_libelle_jour_date(date_dest)} est déjà écoulé.")
    return motifs


def _is_duo_synced(session: object, duos: list) -> bool:
    """Séance faisant partie d'un duo enseignant salle rare (WR110/112/113,
    cf. `add_duo_synchronized_rare_room_constraints`) : déplacer UNE moitié
    sans l'autre casse la synchronisation — pas de suggestion automatique
    possible dans ce cas (une régénération de semaine reste correcte)."""
    if not session or not duos:
        return False
    teacher_codes = set(session.teacher_codes or [])
    type_ = getattr(getattr(session, "session_type", None), "value", None)
    for duo in duos:
        if type_ is not None and type_ not in (getattr(duo, "session_types", None) or ["TP"]):
            continue
        if session.course_code in (duo.course_codes or []) and teacher_codes & set(duo.teacher_codes or []):
            return True
    return False


_DUO_SYNC_NOTE = (
    "Cette séance fait partie d'un binôme enseignant synchronisé sur une salle rare "
    "(cf. WR110/112/113) : la déplacer seule casserait la synchronisation avec l'autre "
    "moitié. Aucune suggestion automatique n'est proposée dans ce cas — utilisez la "
    "régénération de semaine, qui respecte cette contrainte."
)


def _salles_voisines(state: object, session: object, week: int, day: int, slot: int) -> list[str]:
    """Salles des séances qui touchent celle-ci le même jour (juste avant ou
    juste après), pour le même groupe ou le même enseignant — son « parcours ».
    Même cours d'abord, puis la plus proche. Sert à la continuité de salle."""
    duree = max(1, getattr(session, "duration_slots", 1) or 1)
    groupes = set(getattr(session, "group_ids", None) or [])
    profs = set(getattr(session, "teacher_codes", None) or [])
    trouvees: list[tuple[int, str]] = []
    for p in state.timetable:
        room_id = getattr(p, "room_id", None)
        if not room_id or p.session_id == getattr(session, "id", None) or p.week != week or p.day != day:
            continue
        autre = state.sessions_by_id.get(p.session_id)
        duree_autre = max(1, getattr(autre, "duration_slots", 1) or 1) if autre else 1
        if p.slot + duree_autre != slot and p.slot != slot + duree:
            continue
        if not (groupes & set(p.group_ids or []) or profs & set(p.teacher_codes or [])):
            continue
        meme_cours = p.course_code == getattr(session, "course_code", None)
        trouvees.append((0 if meme_cours else 1, room_id))
    trouvees.sort(key=lambda t: t[0])
    return list(dict.fromkeys(rid for _, rid in trouvees))


def _resolve_room(
    state: object, session: object, week: int, day: int, slot: int, prefer_room_id: str | None,
    *, capacite_stricte: bool = False,
) -> object | None:
    """Salle libre et adaptée à ce créneau (`find_room_for_slot`) — garde
    `prefer_room_id` si elle est encore libre, recalcule sinon plutôt que de
    bloquer sur un conflit de salle évitable (retour utilisateur : "si on
    modifie [le créneau] il faut recalculer [la salle]")."""
    from cal_iut.solver.rooms import find_room_for_slot

    # `state.timetable` DIRECTEMENT (pas `_as_placed`, qui construit des
    # `PlacedSession` sans champ `room_id` — bug réel trouvé le 06/08/2026 en
    # testant en conditions réelles : `find_room_for_slot` ne voyait alors
    # AUCUNE salle comme occupée et laissait passer un double-booking).
    return find_room_for_slot(
        session, week, day, slot, state.timetable, state.sessions_by_id,
        state.rooms, state.groups, state.room_rules, prefer_room_id=prefer_room_id,
        # Réservations de tiers (`salles_reservees.yaml`) ET salles prises
        # dans Celcat (relevé du sidecar, cf. `api/occupations_externes.py`).
        reserved=occupations_externes.reservations_effectives(state),
        # Même carte que la validation qui suit (`validate_move`) : H.007 et
        # H.008 « c'est la même salle » pour un placement manuel (Kyllian
        # Bresson, 25/09/2026). Avec la carte de l'affectation automatique,
        # la salle proposée ici était refusée juste après.
        conflicts=build_manual_conflict_map(state.rooms),
        voisines=_salles_voisines(state, session, week, day, slot),
        capacite_stricte=capacite_stricte,
    )


_MSG_AUCUNE_SALLE = (
    "Aucune salle libre et assez grande sur ce créneau (séances MMI et "
    "réservations Celcat comprises) : la séance reste « Sans salle »."
)


def _hard_constraint_context(
    state: object, session: object
) -> tuple[set[tuple[int, int, int]], set[tuple[int, int, int]], set[int]]:
    """`(extra_blocked, extra_blocked_pedago, allowed_weeks)`, jours SAE
    COMPRIS dans `extra_blocked` : c'est ce que lisent les suggestions, la
    complétion automatique et le lissage, qui ne posent jamais une séance
    classique un jour de SAE. Seul le placement manuel confirmé
    (`_conflits_deplacement`) distingue le jour SAE, devenu forçable le
    09/10/2026, via `_contexte_dur_detaille`."""
    hors_sae, jours_sae, extra_blocked_pedago, allowed_weeks = _contexte_dur_detaille(state, session)
    extra_blocked = set(hors_sae)
    for w, d in jours_sae:
        for slot in range(6):
            extra_blocked.add((w, d, slot))
    return extra_blocked, extra_blocked_pedago, allowed_weeks


def _contexte_dur_detaille(
    state: object, session: object
) -> tuple[set[tuple[int, int, int]], dict[tuple[int, int], list[str]], set[tuple[int, int, int]], set[int]]:
    """
    `(extra_blocked_hors_sae, jours_sae, extra_blocked_pedago, allowed_weeks)`
    — même calcul que `_hard_constraint_context`, mais les jours SAE
    sanctuarisés sont rendus À PART (`(semaine, jour)` → codes des SAE
    concernées) au lieu d'être fondus dans les verrous institutionnels.

    Demandes de Kyllian Bresson (tâches 14 et 18, 06 et 09/10/2026) :
    pouvoir « replacer exceptionnellement une séance MMI pendant une semaine
    normalement réservée aux SAE », après un avertissement et une
    confirmation. La génération, elle, continue de respecter ces jours.

    Description historique, valable pour les deux fonctions :

    `(extra_blocked, extra_blocked_pedago, allowed_weeks)` pour une séance
    donnée — verrou jeudi PAC, jours SAE sanctuarisés, événements du planning
    officiel à horaire précis, ordre pédagogique. Réutilisé à la fois pour
    filtrer les suggestions ET pour bloquer RÉELLEMENT un déplacement qui
    violerait une de ces règles (cf. `_institutional_violations`/
    `_pedagogical_order_violations`, appelés depuis `move_session`/
    `validate_placement`/`placer_seance` — retour utilisateur : "vérifie bien
    toutes les contraintes avant que ça s'effectue". Avant ce correctif,
    ces règles ne servaient qu'à filtrer les suggestions ; un glisser-déposer
    direct sur une case arbitraire — hors suggestion — pouvait les violer
    sans qu'aucun garde-fou serveur ne l'empêche).

    `extra_blocked` (PAC, fin de semestre FI, présence alternant FC,
    événement planning officiel) reste JAMAIS contournable. Le jour SAE
    sanctuarisé, lui, se force à la main depuis le 09/10/2026
    (`_sae_violations`).
    `extra_blocked_pedago`/`allowed_weeks` (ordre pédagogique CM/TD/TP) sont
    séparés depuis le 28/08/2026 (retour utilisateur : « on veut que si on
    appuie sur forcer cela soit bon et que le placement se fasse ») — un
    humain qui force ici sait qu'il place sciemment une séance hors de
    l'ordre de contenu attendu, à la différence des verrous institutionnels
    ci-dessus, qui n'ont jamais de bonne raison d'être cassés.
    """
    semestre = session.semestre
    from cal_iut.ingestion.planning_loader import (
        ALL_PARCOURS,
        load_mmi_planning,
        planning_event_blocked_slots_by_parcours,
        sae_group_labels_by_course,
        sae_windows_as_week_days,
    )
    from cal_iut.solver.constraints import sae_blocked_days_by_group, sae_blocked_days_by_parcours
    from cal_iut.solver.decomposed import (
        FI_MAX_WEEK_DEFAULT,
        _build_sequence_neighbors,
        _movable_bounds,
    )

    week_offset = semester_week_offset(state.calendar, semestre)
    n_weeks = (max((p.week for p in state.timetable), default=-1)) + 1

    extra_blocked: set[tuple[int, int, int]] = set()
    jours_sae: dict[tuple[int, int], list[str]] = {}

    # Jours FÉRIÉS et fermetures (vacances, journées bloquées). Le solveur
    # les respecte depuis toujours (`constraints.py::
    # add_blocked_calendar_constraints`), mais ce chemin MANUEL ne les
    # regardait pas : un glisser-déposer pouvait poser un cours le 11
    # novembre, et c'est exactement ce qui est arrivé — une seule séance de
    # tout le planning, repérée par Kyllian Bresson le 30/08/2026 alors
    # qu'elle était déjà en production.
    #
    # Même famille de défaut que celui du 26/08 (les règles
    # institutionnelles ne servaient qu'à filtrer les suggestions) : une
    # contrainte que le solveur honore, mais qu'une porte manuelle
    # contourne sans que rien ne l'arrête.
    for week in range(n_weeks):
        for jour in range(5):
            jour_reel = state.calendar.week_day_to_date(week_offset + week, jour)
            if jour_reel is None:
                continue
            if jour_reel in state.calendar.holidays or jour_reel in state.calendar.blocked_dates:
                for slot in range(6):
                    extra_blocked.add((week, jour, slot))

    # Jeudi après-midi réservé aux PAC — jamais pour la FC.
    # Exception (tâche #45, 25/11/2026) : en janvier, les PAC ne reprennent
    # pas encore (février) — le jeudi après-midi redevient posable pour la FI
    # en placement manuel, avec un simple avertissement (cf.
    # `_avertissement_jeudi_fi_janvier`). Le solveur garde son verrou.
    if "FC" not in session.parcours:
        for week in range(n_weeks):
            if _jeudi_fi_en_janvier(state, session, week):
                continue
            for slot in (3, 4, 5):
                extra_blocked.add((week, 3, slot))

    # Fin de semestre FI (retour utilisateur 27/08/2026 : « les FI doivent
    # finir leur semestre le 1er février, les FC eux ont jusqu'au 12 mars »)
    # — jamais pour la FC, symétrique du verrou PAC ci-dessus. Trouvé le
    # même jour : `assign_weeks` respecte déjà cette borne dès la génération
    # (`fi_max_week`), mais ce chemin manuel (glisser-déposer, suggestions,
    # `cal-iut completer`) ne la connaissait pas du tout — une séance FI
    # manquante pouvait être "complétée" avec succès sur une semaine hors
    # délai, aussi silencieusement que les 76 séances FC placées hors
    # présence avant le correctif `alternance_presence` du même jour.
    if "FC" not in session.parcours:
        for week in range(FI_MAX_WEEK_DEFAULT + 1, n_weeks):
            for day in range(5):
                for slot in range(6):
                    extra_blocked.add((week, day, slot))

    # Alternants FC : présents à l'IUT seulement certains jours (calendrier
    # d'alternance). Le solveur l'impose comme contrainte DURE
    # (`add_student_presence_constraints`) ; ce chemin — placement manuel,
    # suggestions, complétion automatique — n'en avait AUCUNE connaissance
    # jusqu'au 27/08/2026, découvert en auditant un run complété : 76 séances
    # FC placées alors que les étudiants étaient en entreprise. Jamais
    # contournable, au même titre que le verrou PAC ci-dessus.
    if "FC" in session.parcours:
        presence = next(
            (p for p in (state.student_presences or []) if session.parcours in p.parcours_keys),
            None,
        )
        if presence and presence.presence_dates:
            from cal_iut.ingestion.constraints_loader import allowed_week_days_for_parcours

            allowed_days = allowed_week_days_for_parcours(presence, state.calendar, week_offset, n_weeks)
            if allowed_days:
                for week in range(n_weeks):
                    for day in range(5):
                        if (week, day) not in allowed_days:
                            for slot in range(6):
                                extra_blocked.add((week, day, slot))

    planning = load_mmi_planning(state.config_dir.parents[1], semestre)
    # Événements fixes : seuls ceux du parcours de la séance (ou sans parcours
    # déclaré) la bloquent — la rentrée BUT1 ne doit pas geler un créneau BUT3.
    event_blocked = planning_event_blocked_slots_by_parcours(
        planning, state.calendar.date_to_week_day_any, week_offset, n_weeks
    )
    extra_blocked |= event_blocked.get(ALL_PARCOURS, set())
    extra_blocked |= event_blocked.get(session.parcours, set())

    # Une SAE (WS*) ne sanctuarise PAS son propre jour : ce jour n'est bloqué
    # que pour les ressources classiques (WR/WRA), exactement comme le
    # solveur (`solver/constraints.py::add_sae_sanctuarization_constraints`,
    # `if session.is_unplaced_sae: continue`) — les enseignants planifient
    # eux-mêmes leurs séances SAE (`docs/DATA.md` §8.2/§15.1), donc placer une
    # séance WS un jour de SAE, potentiellement CE jour-là, doit rester
    # possible. Manquait ici (retour utilisateur 03/09/2026 : "on ne peut pas
    # placer des cours de SAE dans les SAE") — le déplacement manuel n'avait
    # jamais reçu cette exemption, contrairement au solveur.
    if not getattr(session, "is_unplaced_sae", False):
        sae_days_by_course = sae_windows_as_week_days(planning, state.calendar.date_to_week_day, week_offset, n_weeks)
        sae_group_labels = sae_group_labels_by_course(planning)
        blocked_by_parcours = sae_blocked_days_by_parcours(
            state.sessions, sae_days_by_course, sae_group_labels
        )
        blocked_days = set(blocked_by_parcours.get(session.parcours, set()))
        if sae_group_labels:
            blocked_by_group = sae_blocked_days_by_group(
                state.sessions, sae_days_by_course, sae_group_labels, state.groups
            )
            for gid in session.group_ids:
                blocked_days |= blocked_by_group.get(gid, set())
        # Codes des SAE du parcours de la séance, pour NOMMER la SAE dans
        # l'avertissement (« WS501C ») plutôt qu'un « jour de SAE » vague.
        codes_parcours = {s.course_code for s in state.sessions if s.parcours == session.parcours}
        for w, d in blocked_days:
            jours_sae[(w, d)] = sorted(
                code for code, jours in sae_days_by_course.items()
                if (w, d) in jours and code in codes_parcours
            )

    # Ordre pédagogique : mêmes bornes que la régénération ciblée
    # (`_movable_bounds`, déjà utilisé par `api/regen.py`) — ne jamais
    # autoriser une semaine qui violerait l'ordre avec un voisin de séquence.
    # `state.groups` : sans lui, les suggestions de créneau proposeraient des
    # semaines qui placent un CM après les TD qu'il doit précéder (les paires
    # inter-granularités CM promo ↔ TD/TP de sous-groupe seraient ignorées).
    neighbors = _build_sequence_neighbors(state.sessions, state.groups)
    week_by_session = {p.session_id: p.week for p in state.timetable}
    lo, hi = _movable_bounds(session.id, neighbors, week_by_session, n_weeks)
    allowed_weeks = set(range(lo, hi + 1))

    # Affinage AU CRÉNEAU sur les deux semaines-limites, ajouté le 27/08/2026.
    # `_movable_bounds` ne borne qu'à la SEMAINE (résolution utilisée pour le
    # rééquilibrage, moins coûteuse) — mais l'ordre pédagogique se vérifie au
    # créneau précis (comparaison stricte, cf. `export/html_view.py::
    # _rule_checks`, comparaison `t_of[a] < t_of[b]`). Deux séances liées
    # peuvent légitimement PARTAGER une semaine ; il faut alors seulement
    # garantir que leur jour/créneau respecte encore le sens de la relation.
    #
    # Trouvé en auditant un run complété : 102 séances (« ordre pédagogique
    # CM→TD→TP ») et 111 paires (« vu par l'étudiant ») en semaine correcte
    # mais créneau incorrect — le placement manuel et la complétion
    # automatique acceptaient sans le savoir des créneaux « techniquement
    # dans les clous » côté semaine, mais chronologiquement à l'envers.
    from cal_iut.models.timetable import DAYS_PER_WEEK as _DPW
    from cal_iut.models.timetable import SLOTS_PER_DAY as _SPD

    preds, succs = neighbors.get(session.id, ([], []))
    placement_by_id = {p.session_id: p for p in state.timetable}
    extra_blocked_pedago: set[tuple[int, int, int]] = set()
    temps_preds_a_lo = [
        placement_by_id[pid].day * _SPD + placement_by_id[pid].slot
        for pid in preds
        if pid in placement_by_id and week_by_session.get(pid) == lo
    ]
    if temps_preds_a_lo:
        seuil = max(temps_preds_a_lo)
        for day in range(_DPW):
            for slot in range(_SPD):
                if day * _SPD + slot <= seuil:
                    extra_blocked_pedago.add((lo, day, slot))
    temps_succs_a_hi = [
        placement_by_id[sid].day * _SPD + placement_by_id[sid].slot
        for sid in succs
        if sid in placement_by_id and week_by_session.get(sid) == hi
    ]
    if temps_succs_a_hi:
        seuil = min(temps_succs_a_hi)
        for day in range(_DPW):
            for slot in range(_SPD):
                if day * _SPD + slot >= seuil:
                    extra_blocked_pedago.add((hi, day, slot))

    return extra_blocked, jours_sae, extra_blocked_pedago, allowed_weeks


def _libelle_jour_ferme(state: object, semestre: str, week: int, day: int) -> str | None:
    """« férié (11/11/2026) » plutôt qu'un motif générique — sans la date, la
    personne qui lit le refus ne sait pas quoi vérifier."""
    try:
        offset = semester_week_offset(state.calendar, semestre)
        jour = state.calendar.week_day_to_date(offset + week, day)
    except Exception:  # noqa: BLE001
        return None
    if jour is None:
        return None
    if jour in state.calendar.holidays:
        return f"Jour férié ({jour.strftime('%d/%m/%Y')}) : l'IUT est fermé."
    if jour in state.calendar.blocked_dates:
        return f"Journée fermée ({jour.strftime('%d/%m/%Y')}) : vacances ou fermeture déclarée."
    return None


def _institutional_violations(
    week: int, day: int, slot: int,
    extra_blocked: set[tuple[int, int, int]],
    libelle_calendrier: str | None = None,
) -> list[str]:
    """
    Violations JAMAIS contournables via `force` (verrous institutionnels durs :
    jeudi PAC, fin de semestre FI, présence IUT d'un alternant FC, événement
    du planning officiel à horaire précis) —
    distinct des conflits de ressources groupe/enseignant/salle (force-ables,
    un humain peut avoir une bonne raison de les outrepasser ponctuellement)
    ET de l'ordre pédagogique (`_pedagogical_order_violations`, lui aussi
    force-able depuis le 28/08/2026) : casser un verrou institutionnel n'a
    jamais de bonne raison, casser l'ordre pédagogique peut légitimement en
    avoir une (retour utilisateur explicite).
    """
    violations: list[str] = []
    if (week, day, slot) in extra_blocked:
        # Le motif NOMME la cause quand on la connaît : « Jour férié
        # (11/11/2026) » se vérifie d'un coup d'œil, « créneau
        # institutionnellement bloqué » laisse chercher.
        violations.append(
            libelle_calendrier
            or (
                "Créneau institutionnellement bloqué (jeudi après-midi PAC, fin de semestre, "
                "événement du planning officiel à cet horaire précis, ou présence IUT d'un "
                "alternant) — non modifiable, même en forçant."
            )
        )
    return violations


# Préfixes EXACTS lus par le front (`frontend/src/utils/placement.ts`,
# `PREFIXE_SAE`) pour afficher la popup « ⚠ Semaine de SAE ».
PREFIXE_SEMAINE_SAE = "Semaine de SAE : "
PREFIXE_JOURNEE_SAE = "Journée de SAE : "


def _sae_violations(
    week: int, day: int, slot: int,
    jours_sae: dict[tuple[int, int], list[str]],
    extra_blocked_hors_sae: set[tuple[int, int, int]],
) -> list[str]:
    """
    Jour réservé à une SAE pour une séance classique — FORÇABLE depuis le
    09/10/2026 (tâches 14 et 18 de Kyllian Bresson : « pouvoir replacer
    exceptionnellement une séance MMI pendant une semaine normalement
    réservée aux SAE, tout en étant averti »). Seul le placement manuel
    confirmé force : la génération, les suggestions, la complétion et le
    lissage lisent toujours ces jours comme bloqués
    (`_hard_constraint_context`).

    « Semaine de SAE » quand les cinq jours de la semaine sont réservés,
    « Journée de SAE » sinon. Rien quand le créneau est DÉJÀ bloqué par un
    verrou plus fort (férié, PAC...) : on n'invite pas à forcer ce qui
    restera refusé.
    """
    if (week, day) not in jours_sae or (week, day, slot) in extra_blocked_hors_sae:
        return []
    codes = jours_sae[(week, day)]
    nom = f" ({', '.join(codes)})" if codes else ""
    if all((week, d) in jours_sae for d in range(5)):
        return [
            f"{PREFIXE_SEMAINE_SAE}ce créneau se situe pendant une semaine réservée à une SAE{nom}. "
            "Placement possible en forçant."
        ]
    return [
        f"{PREFIXE_JOURNEE_SAE}ce créneau est dédié à une SAE{nom}. Placement possible en forçant."
    ]


def _pedagogical_order_violations(
    week: int, day: int, slot: int,
    extra_blocked_pedago: set[tuple[int, int, int]], allowed_weeks: set[int],
) -> list[str]:
    """
    Violations d'ordre pédagogique (CM/TD/TP doivent rester dans le bon
    ordre de contenu par rapport à leurs voisins de séquence) — contournables
    via `force` depuis le 28/08/2026 (retour utilisateur : « on veut que si
    on appuie sur forcer cela soit bon et que le placement se fasse »), à la
    différence des verrous institutionnels (`_institutional_violations`),
    qui eux restent définitivement non contournables. Un humain qui force
    ici sait qu'il place sciemment une séance hors de l'ordre de contenu
    attendu (ex. avant le TD qui doit la précéder).
    """
    violations: list[str] = []
    if (week, day, slot) in extra_blocked_pedago:
        violations.append(
            "Ordre pédagogique : ce créneau précis contredit une séance voisine du "
            "même cours déjà placée dans la même semaine (contenu attendu avant/après)."
        )
    if allowed_weeks and week not in allowed_weeks:
        violations.append(
            "Ordre pédagogique : cette semaine contredit une séance voisine du "
            "même cours (contenu attendu avant/après)."
        )
    return violations


def _teacher_availability_violations(state: object, session: object, week: int, day: int, slot: int) -> list[str]:
    """
    Indisponibilité enseignant DÉCLARÉE — récurrente, dates précises, liste
    blanche, parité de semaine, ET supervision SAE (`state.teacher_availability`
    augmenté une fois au démarrage, cf. `startup()`). Signalée systématiquement
    (retour utilisateur 11/08/2026 : "vérifie bien toutes les contraintes
    avant que ça s'effectue" — avant ce correctif, ces indisponibilités ne
    servaient qu'à FILTRER les suggestions via `_teacher_free_at`, déjà
    appelé par `_suggestions_for` ; un glisser-déposer direct sur une case
    arbitraire, hors suggestion, pouvait les violer sans aucun garde-fou
    serveur).

    Contournable via `force` depuis le 03/09/2026 (retour Kyllian Bresson :
    « des fois ils acceptent de faire cours quand même haha ») — même
    traitement que l'ordre pédagogique (28/08/2026), à la différence du
    verrou PAC/SAE (`_institutional_violations`), qui lui reste
    définitivement non contournable : un humain peut avoir une bonne raison
    ponctuelle de placer un cours chez un enseignant indisponible sur le
    papier (accord donné à l'oral), jamais de casser un jeudi PAC.
    """
    from cal_iut.api.validation import _teacher_free_at

    if not session.teacher_codes or not state.teacher_availability:
        return []
    semestre = session.semestre
    week_offset = semester_week_offset(state.calendar, semestre)
    d = state.calendar.week_day_to_date(week_offset + week, day)
    if _teacher_free_at(
        session.teacher_codes, week, day, slot, d, state.teacher_availability, state.calendar, week_offset
    ):
        return []
    return [
        f"Enseignant indisponible à ce créneau ({', '.join(session.teacher_codes)}) — "
        "indisponibilité déclarée (contrainte enseignant ou encadrement SAE) — "
        "un placement manuel avec « Forcer » peut débloquer, si l'enseignant a "
        "accepté malgré tout."
    ]


JEUDI_FI_JANVIER_AVERTISSEMENT = (
    "Attention : vous positionnez une séance le jeudi après-midi pour un parcours FI."
)


def _jeudi_fi_en_janvier(state: object, session: object, week: int) -> bool:
    """Vrai si le jeudi de la semaine `week` tombe en janvier pour une séance
    FI (parcours sans « FC ») : les PAC ne reprennent qu'en février, le jeudi
    après-midi y est donc posable (tâche #45)."""
    if "FC" in (getattr(session, "parcours", "") or ""):
        return False
    try:
        offset = semester_week_offset(state.calendar, session.semestre)
        jeudi = state.calendar.week_day_to_date(offset + week, 3)
    except Exception:
        return False
    return jeudi is not None and jeudi.month == 1


def _avertissement_jeudi_fi_janvier(
    state: object, session: object, week: int, day: int, slot: int, duration: int | None = None
) -> list[str]:
    """Avertissement NON bloquant pour une séance FI posée sur le jeudi
    après-midi (créneaux 3 à 5) en janvier."""
    if day != 3 or not _jeudi_fi_en_janvier(state, session, week):
        return []
    duree = duration or getattr(session, "duration_slots", None) or 1
    if slot + duree - 1 < 3 or slot > 5:
        return []
    return [JEUDI_FI_JANVIER_AVERTISSEMENT]



def _conflits_deplacement(
    state: object, session: object, week: int, day: int, slot: int
) -> tuple[list[str], list[str]]:
    """Point d'entrée UNIQUE pour « qu'est-ce qui bloque ce créneau ? »,
    utilisé par `validate_placement`, `move_session`, `placer_seance`,
    `_controler_echange` ET le côté MCP (`mcp/tools.py::_evaluer_move`).

    Avant ce regroupement (03/09/2026), les cinq appelants recopiaient les
    mêmes quatre lignes — `_hard_constraint_context` puis
    `_institutional_violations`/`_pedagogical_order_violations`/
    `_teacher_availability_violations` assemblées à la main. Le risque
    concret : le 03/09/2026, rendre l'indisponibilité enseignant
    force-able a d'abord été fait sur les 4 appelants de `main.py` SEULEMENT
    — la copie MCP, oubliée dans le même geste, a fait échouer un test
    avant d'être retrouvée. Un seul point d'entrée empêche ce genre de
    divergence silencieuse entre les deux surfaces (HTTP et MCP).

    Rend `(institutional, forceable)` :
    - `institutional` — verrous JAMAIS contournables via `force` (PAC,
      fin de semestre, événement du planning officiel).
    - `forceable` — jour SAE (09/10/2026), ordre pédagogique +
      indisponibilité enseignant déclarée : signalés systématiquement,
      mais `force=True` les lève.
    """
    extra_blocked, jours_sae, extra_blocked_pedago, allowed_weeks = _contexte_dur_detaille(state, session)
    # Un évènement hors maquette (`metadata["evenement"]`, cf.
    # `POST /placements/evenements`) est exempté du verrou institutionnel —
    # retour utilisateur 07/09/2026 : « il faut créer un faux cours pour
    # afficher les séances bloquées ». Le verrou existe pour empêcher un VRAI
    # cours d'empiéter sur un créneau officiellement bloqué (PAC, SAE,
    # évènement du planning officiel...) ; un évènement créé exprès pour
    # REPRÉSENTER cet évènement officiel n'empiète sur rien, il EST la chose
    # que le verrou protège — sans quoi rien ne pourrait jamais rendre visible
    # un évènement déjà connu (ex. « Echange IA », 08/09/2026, H.018, cf.
    # `contraintes/10_dates_fixes.json`).
    # `getattr(..., "metadata", None)` : certains appelants (aperçu MCP,
    # `mcp/tools.py::_evaluer_custom_create`) évaluent une séance qui
    # n'existe pas encore avec un simple `SimpleNamespace` sans `metadata`
    # du tout — jamais une séance qui REPRÉSENTE un évènement officiel dans
    # ce cas, donc jamais exemptée, mais surtout jamais une AttributeError.
    if (getattr(session, "metadata", None) or {}).get("evenement"):
        institutional: list[str] = []
    else:
        institutional = _institutional_violations(
            week, day, slot, extra_blocked,
            _libelle_jour_ferme(state, session.semestre, week, day),
        )
    forceable = _sae_violations(week, day, slot, jours_sae, extra_blocked)
    forceable += _pedagogical_order_violations(week, day, slot, extra_blocked_pedago, allowed_weeks)
    strictes = _indisponibilites_strictes(state, session, week, day, slot)
    if strictes:
        # Déjà refusé sans appel : inutile d'ajouter le message « Forcer peut
        # débloquer », qui dirait le contraire.
        institutional = institutional + strictes
    else:
        forceable += _teacher_availability_violations(state, session, week, day, slot)
    # Enseignant déjà programmé AILLEURS dans Celcat (autre département,
    # réunion…), relevé par le sidecar (01/10/2026, cf.
    # `api/occupations_externes.py`). CONTRAINTE MOLLE depuis le 02/10/2026
    # (demande de Jules) : un avertissement, ajouté aux `soft_warnings` par
    # `occupations_externes.appliquer_salle` — plus rien ici. Seul le mode
    # `strict: true` de `celcat_occupations.yaml` en fait un blocage.
    if occupations_externes.strict():
        institutional = institutional + occupations_externes.conflits_enseignant(state, session, week, day, slot)
    return institutional, forceable


def _refuser_si_salle_externe_stricte(bloquants: list[str]) -> None:
    """Mode `strict` des occupations Celcat (`celcat_occupations.yaml`) : une
    salle prise dans Celcat refuse le placement sans « Forcer ». Hors mode
    strict, `occupations_externes.appliquer_salle` a déjà ajouté le conflit
    (forçable) au résultat de `validate_move` et rend une liste vide."""
    if bloquants:
        raise HTTPException(409, detail={
            "message": "Déplacement impossible",
            "hard_conflicts": bloquants,
            "blocking_conflicts": bloquants,
            "soft_warnings": [], "suggestions": [], "suggestions_note": None,
        })


def _indisponibilites_strictes(state: object, session: object, week: int, day: int, slot: int) -> list[str]:
    """Indisponibilités datées marquées `stricte: true` dans
    `teacher_availability.yaml` — les seules indisponibilités enseignant que
    `force` ne lève PAS (cf. `TeacherDateSlotRule.stricte`).

    Demande du 22/09/2026 : « en contrainte forte les indisponibilités de
    RDE […] il faut que dans l'interface on fasse en sorte que l'on
    ne puisse pas placer des séances de RDE à ces dates »."""
    codes = getattr(session, "teacher_codes", None) or []
    if not codes or not state.teacher_availability:
        return []
    d = state.calendar.week_day_to_date(semester_week_offset(state.calendar, session.semestre) + week, day)
    if d is None:
        return []
    iso = d.isoformat()
    motifs: list[str] = []
    for avail in state.teacher_availability:
        if avail.teacher_code not in codes:
            continue
        for regle in avail.forbidden_date_slots or []:
            if regle.stricte and regle.date == iso and slot in regle.slots:
                note = f" : {regle.note}" if regle.note else ""
                motifs.append(
                    f"{avail.teacher_code} indisponible le {d.strftime('%d/%m/%Y')}{note} — "
                    "contrainte forte, non forçable."
                )
                break
    return motifs


def _suggestions_for(state: object, session_id: str, match: object) -> tuple[list[SlotSuggestionResponse], str | None]:
    """
    Assemble le contexte complet de contraintes dures pour
    `suggest_alternative_slots` — retour utilisateur : "il faut que les
    suggestions... prennent en compte les contraintes et vérifient si cela
    est possible dans tous les autres parcours". Le conflit groupe/
    enseignant (déjà inter-parcours par construction, `validate_move` est
    appelé contre `state.timetable` COMPLET) est géré dans
    `suggest_alternative_slots` lui-même ; ici, on ajoute ce qui manquait :
    verrou jeudi PAC, jours SAE sanctuarisés, événements du planning
    officiel à horaire précis, ordre pédagogique — et la salle, recalculée
    par candidat plutôt que figée sur l'ancienne (une suggestion n'est
    écartée pour motif de salle que si AUCUNE salle adaptée n'est libre).

    Retourne `(suggestions, note)` — `note` explique pourquoi aucune
    suggestion n'est proposée quand c'est le cas (ex. duo synchronisé).
    """
    session = state.sessions_by_id.get(session_id)
    if session is None:
        return [], None

    if _is_duo_synced(session, state.teacher_duos):
        return [], _DUO_SYNC_NOTE

    extra_blocked, extra_blocked_pedago, allowed_weeks = _hard_constraint_context(state, session)
    original_room_id = getattr(match, "room_id", None)
    # `room_id=None` ici volontairement : le conflit de salle n'écarte plus un
    # candidat au 1er passage, il est résolu séparément ci-dessous (une salle
    # DIFFÉRENTE peut très bien convenir même si l'ancienne est prise).
    #
    # `extra_blocked_pedago` reste exclu ici même si l'ordre pédagogique est
    # devenu force-able (28/08/2026) : une SUGGESTION doit rester un créneau
    # ne nécessitant AUCUN forçage — sinon on proposerait à l'utilisateur, en
    # candidat "propre", un créneau qu'il faudrait ensuite forcer quand même.
    raw = suggest_alternative_slots(
        session_id, match.group_ids, match.teacher_codes, _as_placed(state.timetable),
        state.calendar, session.semestre, teacher_availability=occupations_externes.disponibilites_avec_externes(state, state.teacher_availability),
        room_id=None, search_from_week=match.week, max_suggestions=8,
        extra_blocked=extra_blocked | extra_blocked_pedago, allowed_weeks=allowed_weeks,
        sessions_by_id=state.sessions_by_id, groups=state.groups,
    )

    resolved: list[SlotSuggestionResponse] = []
    for s in raw:
        if len(resolved) >= 3:
            break
        room = _resolve_room(state, session, s.week, s.day, s.slot, original_room_id) if original_room_id else None
        if original_room_id and room is None:
            continue  # aucune salle disponible à ce créneau, pas une vraie alternative
        room_changed = bool(room and room.id != original_room_id)
        label = s.label + (f" (salle {room.label})" if room_changed else "")
        resolved.append(SlotSuggestionResponse(week=s.week, day=s.day, slot=s.slot, label=label))
    return resolved, None


@app.post("/placements/{session_id}/validate", response_model=ValidationResponse, dependencies=[Depends(accounts.require_role("edit"))])
def validate_placement(session_id: str, body: MoveSessionRequest) -> ValidationResponse:
    state = get_state()
    match = _find_placement(state, session_id)
    session = state.sessions_by_id.get(session_id)
    # RENDU, jamais levé : cet endpoint est un dry-run (cf.
    # `_semaines_non_modifiables`). Un 409 ici casse le glisser-déposer au
    # lieu de proposer le forçage.
    verrou_semaine = _semaines_non_modifiables(state, session_id, match.week, body.week, force=body.force)
    verrou_semaine += _dates_passees_motifs(
        state, session_id, match.week, match.day, body.week, body.day, force=body.force
    )

    # Règles institutionnelles/pédagogiques : contrôlées ICI, sur le
    # déplacement réellement demandé — pas seulement utilisées pour filtrer
    # les suggestions (retour utilisateur : "vérifie bien toutes les
    # contraintes avant que ça s'effectue"). Jamais contournables.
    if session and _is_duo_synced(session, state.teacher_duos):
        return ValidationResponse(valid=False, hard_conflicts=verrou_semaine + [_DUO_SYNC_NOTE], soft_warnings=[], blocking_conflicts=[], suggestions=[], suggestions_note=_DUO_SYNC_NOTE)

    institutional: list[str] = []
    pedago: list[str] = []
    if session:
        # Toujours calculer les deux familles, puis les ressources : l'UI doit
        # afficher TOUTES les contraintes d'un coup (brief 03/09/2026), pas
        # seulement le premier verrou institutionnel.
        institutional, pedago = _conflits_deplacement(state, session, body.week, body.day, body.slot)

    # Même résolution de salle que `move_session` — sinon un dry-run
    # pourrait signaler un conflit que le déplacement réel n'aurait pas
    # (puisque celui-ci recalcule la salle automatiquement).
    target_room_id = body.room_id or getattr(match, "room_id", None)
    if not body.room_id and session and target_room_id:
        resolved_room = _resolve_room(state, session, body.week, body.day, body.slot, target_room_id)
        if resolved_room is not None:
            target_room_id = resolved_room.id

    # `sessions_by_id`/`groups` OBLIGATOIRES ici, exactement comme dans
    # `move_session` : sans eux, `validate_move` ignore la DURÉE des séances
    # (un bloc de 3h n'est vu que sur son premier créneau) et la COHORTE
    # étudiante. Bug réel trouvé le 29/08/2026 : cet endroit — la
    # vérification À BLANC, celle qui prévient AVANT un glisser-déposer —
    # les avait perdus alors que le déplacement réel les passait déjà. Une
    # séance de 3h posée sur une autre était donc annoncée « valide », puis
    # refusée (ou forcée en créant un vrai conflit) au moment de l'appliquer.
    # Concrètement : deux cours du même groupe FC se sont retrouvés à 14h00,
    # et cette vérification a répondu « aucun conflit ».
    # `state.timetable` passé TEL QUEL (pas `_as_placed`, qui convertit en
    # `PlacedSession` et perd `room_id`) — cf. `build_manual_conflict_map`
    # ci-dessous pour pourquoi ce contrôle-ci a besoin de la salle RÉELLE,
    # contrairement à `compute_quality`/`suggest_alternative_slots` plus haut
    # qui n'en ont jamais eu besoin (rapport du 25/09/2026, Kyllian Bresson).
    result = validate_move(
        session_id, body.week, body.day, body.slot, state.timetable, match.group_ids, match.teacher_codes,
        target_room_id,
        sessions_by_id=state.sessions_by_id,
        groups=state.groups,
        conflicting_room_ids=build_manual_conflict_map(state.rooms).get(target_room_id, set()) if target_room_id else None,
        rooms=state.rooms,
    )
    # Salle prise dans Celcat (relevé du sidecar) : forçable, ou bloquante
    # en mode strict (cf. `occupations_externes.appliquer_salle`).
    institutional = institutional + occupations_externes.appliquer_salle(
        state, session, target_room_id, body.week, body.day, body.slot, result
    )
    # `blocking_conflicts` DOIT rester un sous-ensemble de `hard_conflicts`
    # (cf. schemas.ValidationResponse.blocking_conflicts) : un message
    # institutionnel doit donc apparaître dans les deux, pas seulement dans
    # `blocking`. Régression du 03/09/2026 repérée par la CI le 04/09/2026 —
    # `institutional` manquait ici, si bien qu'un motif "férié"/hors
    # présence n'apparaissait plus du tout dans `hard_conflicts`.
    hard = verrou_semaine + institutional + pedago + result.hard_conflicts
    blocking = list(institutional)
    soft = list(result.soft_warnings)
    if session:
        soft += _avertissement_jeudi_fi_janvier(state, session, body.week, body.day, body.slot)
    valide = not blocking and not hard
    suggestions, note = ([], None) if valide else _suggestions_for(state, session_id, match)
    return ValidationResponse(
        valid=valide,
        hard_conflicts=hard,
        soft_warnings=soft,
        blocking_conflicts=blocking,
        suggestions=suggestions,
        suggestions_note=note,
    )


@app.patch("/placements/{session_id}", dependencies=[Depends(accounts.require_role("edit"))])
@ecriture_planning
def move_session(session_id: str, body: MoveSessionRequest) -> PlacementResponse:
    state = get_state()
    match = _find_placement(state, session_id)
    session = state.sessions_by_id.get(session_id)

    if session and session.locked and not body.lock:
        raise HTTPException(409, "Session is locked")

    _check_move_editable(state, session_id, match.week, match.day, body.week, body.day, force=body.force)

    # Règles institutionnelles (PAC, fin de semestre FI, présence alternant
    # FC, événement planning officiel, SAE sanctuarisée) : JAMAIS
    # contournables via `force` (un humain peut avoir une bonne raison
    # ponctuelle de forcer un conflit de ressources ; casser un de ces
    # verrous n'en a jamais une bonne). Retour utilisateur : "vérifie bien
    # toutes les contraintes avant que ça s'effectue" — avant ce correctif,
    # ces règles ne servaient qu'à filtrer les suggestions, un
    # glisser-déposer direct sur une case arbitraire (hors suggestion)
    # pouvait les violer sans aucun garde-fou serveur.
    #
    # La synchro duo (WR110/112/113) EST contournable via `force` depuis le
    # 28/08/2026 (retour utilisateur : « il faut que je puisse forcer ») —
    # à la différence des règles ci-dessus, c'est une optimisation de
    # confort, pas une contrainte réglementaire. L'ordre pédagogique EST
    # AUSSI contournable via `force` depuis le 28/08/2026 (retour
    # utilisateur : « on veut que si on appuie sur forcer cela soit bon et
    # que le placement se fasse ») — cf. `_pedagogical_order_violations`,
    # vérifié séparément plus bas, après le bloc institutionnel ci-dessous.
    if session and _is_duo_synced(session, state.teacher_duos) and not body.force:
        raise HTTPException(409, detail={
            "message": "Conflit", "hard_conflicts": [_DUO_SYNC_NOTE],
            "soft_warnings": [], "suggestions": [], "suggestions_note": _DUO_SYNC_NOTE,
        })
    if session:
        # Institutionnel : jamais contournable, vérifié et refusé AVANT
        # tout le reste. Ordre pédagogique + indisponibilité enseignant :
        # contournables via `force` depuis le 28/08 et le 03/09/2026 (cf.
        # `_conflits_deplacement`) — calculés même si `force` est déjà vrai,
        # `forced_pending.sync_after_move` (plus bas, UNE FOIS le
        # déplacement réellement effectué) en a besoin pour savoir si CE
        # déplacement doit rester suivi.
        institutional, pedago = _conflits_deplacement(state, session, body.week, body.day, body.slot)
        if institutional:
            raise HTTPException(409, detail={
                "message": "Déplacement impossible",
                # `blocking_conflicts` est un sous-ensemble de `hard_conflicts`
                # (cf. schemas.ValidationResponse) : institutional y est donc
                # aussi, en plus des forçables listés pour que l'UI affiche
                # tout (brief 03/09/2026).
                "hard_conflicts": institutional + pedago,
                "blocking_conflicts": institutional,
                "soft_warnings": [], "suggestions": [], "suggestions_note": None,
            })
        if pedago and not body.force:
            raise HTTPException(409, detail={
                "message": "Conflit", "hard_conflicts": pedago,
                "soft_warnings": [], "suggestions": [], "suggestions_note": None,
            })
    else:
        pedago = []

    # Résolution de salle : garde l'actuelle si elle est encore libre à ce
    # créneau, recalcule sinon (retour utilisateur : "si on modifie [le
    # créneau] il faut recalculer [la salle]" — ne pas bloquer un
    # déplacement juste parce que la salle d'origine n'est plus libre, si
    # une autre salle adaptée l'est). Seulement quand l'utilisateur n'a PAS
    # explicitement demandé une salle précise (`body.room_id`) : dans ce
    # cas son choix est respecté tel quel, `validate_move` juge normalement.
    target_room_id = body.room_id or getattr(match, "room_id", None)
    if not body.room_id and session and target_room_id:
        resolved_room = _resolve_room(state, session, body.week, body.day, body.slot, target_room_id)
        if resolved_room is not None:
            target_room_id = resolved_room.id

    validation = validate_move(
        session_id, body.week, body.day, body.slot, state.timetable,
        match.group_ids, match.teacher_codes, target_room_id,
        # Sans ces deux-là, la validation ignorait la DURÉE des séances (un
        # bloc de 3h n'était vu que sur son premier créneau) et la COHORTE
        # étudiante (un TD posé sur le CM de sa promo passait sans conflit).
        sessions_by_id=state.sessions_by_id,
        groups=state.groups,
        # `state.timetable` tel quel (pas `_as_placed`) : sans ça, le conflit
        # de SALLE ne se déclenchait jamais (`room_id` disparaissait avant
        # d'atteindre `validate_move` — bug réel trouvé le 25/09/2026, retour
        # Kyllian Bresson, cf. `api/doublons.py`).
        conflicting_room_ids=build_manual_conflict_map(state.rooms).get(target_room_id, set()) if target_room_id else None,
        rooms=state.rooms,
    )
    _refuser_si_salle_externe_stricte(
        occupations_externes.appliquer_salle(state, session, target_room_id, body.week, body.day, body.slot, validation)
    )
    if session:
        validation.soft_warnings.extend(
            _avertissement_jeudi_fi_janvier(state, session, body.week, body.day, body.slot)
        )

    if not validation.valid and not body.force:
        suggestions, note = _suggestions_for(state, session_id, match)
        raise HTTPException(409, detail={
            "message": "Conflit",
            "hard_conflicts": validation.hard_conflicts,
            "soft_warnings": validation.soft_warnings,
            "suggestions": [s.model_dump() for s in suggestions],
            "suggestions_note": note,
        })

    proposed = {"week": match.week, "day": match.day, "slot": match.slot}
    avant_avis = {
        **proposed,
        "horaire": _horaire_avant_avis.get() or (dict(session.metadata["horaire"]) if session and session.metadata.get("horaire") else None),
    }
    match.week, match.day, match.slot = body.week, body.day, body.slot

    if target_room_id:
        room = next((r for r in state.rooms if r.id == target_room_id), None)
        if room:
            match.room_id, match.room_label = room.id, room.label

    if body.lock and session:
        session.locked = True
        session.locked_day = body.day
        session.locked_slot = body.slot
        session.metadata["locked_week"] = body.week

    if session:
        forced_pending.sync_after_move(session_id, body.week, body.day, body.slot, bool(pedago))

    correction = {
        "session_id": session_id,
        "proposed": proposed,
        "manual": {"week": body.week, "day": body.day, "slot": body.slot},
        "locked": body.lock,
        "forced": body.force,
    }
    state.corrections.append(correction)

    if state.current_run_id:
        repo = get_repo()
        repo.save_correction(
            state.current_run_id,
            session_id,
            proposed,
            {"week": body.week, "day": body.day, "slot": body.slot},
            body.lock,
            body.force,
            match.course_code,
            match.teacher_codes,
        )
        persiste = repo.update_current_placement(
            session_id, body.week, body.day, body.slot,
            getattr(match, "room_id", None), getattr(match, "room_label", None),
            body.lock or (session.locked if session else False),
            run_id=state.current_run_id, course_code=match.course_code,
        )
        if not persiste:
            # Ne jamais laisser croire qu'un déplacement est enregistré quand il
            # ne l'est pas : à l'écran il resterait visible jusqu'au prochain
            # redémarrage, puis disparaîtrait sans explication.
            raise HTTPException(
                500,
                detail={
                    "message": "Déplacement non enregistré : aucun run en base.",
                    "quoi_faire": "Relancer une génération (`POST /solve`) avant de modifier le planning.",
                },
            )

    _notifier("deplacement", f"{match.course_code} → {_ou(match)}")
    _prevenir_enseignants(state, session, avant_avis, match)
    resultat = _to_placement(match, state.sessions_by_id)
    _apres_ecriture_planning(session_id, "update")
    return resultat


@app.patch(
    "/placements/{session_id}/seance",
    response_model=PlacementResponse,
    dependencies=[Depends(accounts.require_role("edit"))],
)
@ecriture_planning
def patch_seance_maquette(session_id: str, body: PatchSeanceRequest) -> PlacementResponse:
    """Overlay enseignant / type / durée sur une séance de maquette.

    Date passée (item A, 22/09/2026) : PAS de contrôle ajouté ici quand la
    position ne bouge pas — ce cas ne passait déjà par AUCUN verrou de
    semaine avant ce contrat (`_controler_placement`, `api/session_patch.py`,
    ne le fait pas), et le contrat ne demande le contrôle QUE sur les chemins
    d'écriture qui passent DÉJÀ par lui. Quand `appliquer_patch_seance`
    repositionne réellement la séance, elle délègue à `move_session`, qui
    lève déjà `_check_move_editable` (étendu, cf. plus haut) — couvert sans
    rien ajouter ici.
    """
    from cal_iut.api.session_patch import appliquer_patch_seance

    resultat = appliquer_patch_seance(
        session_id,
        teacher_codes=body.teacher_codes,
        session_type=body.session_type,
        duration_slots=body.duration_slots,
        week=body.week,
        day=body.day,
        slot=body.slot,
        room_id=body.room_id,
        is_eval=body.is_eval,
        note=body.note,
        force=body.force,
    )
    _apres_ecriture_planning(session_id, "update")
    return resultat


@app.post("/placements/{session_id}/deposer", dependencies=[Depends(accounts.require_role("edit"))])
@ecriture_planning
def deposer_placement(session_id: str) -> dict[str, object]:
    """Retire la séance du planning, la laisse dans le catalogue (À placer)."""
    from cal_iut.api.deposer import deposer_seance
    from cal_iut.celcat.ops import noter_placement_retire

    state = get_state()
    actuel = next((p for p in state.timetable if p.session_id == session_id), None)
    if actuel is not None:
        noter_placement_retire(actuel)
    resultat = deposer_seance(session_id)
    _apres_ecriture_planning(session_id, "delete")
    return resultat


@app.post("/placements/echanger", response_model=EchangeResponse, dependencies=[Depends(accounts.require_role("edit"))])
@ecriture_planning
def echanger_placements(body: EchangeRequest) -> EchangeResponse:
    """Échange la place de deux séances, en une seule décision.

    Retour utilisateur 29/08/2026 : « si l'on fait un glisser-déposer d'un
    cours sur un autre, cela nous propose un échange de cours tout en
    vérifiant pareil ». Faire cet échange par DEUX appels à
    `PATCH /placements/{id}` serait faux : le premier déplacement pose
    forcément la séance sur une case encore occupée par l'autre, donc il
    faudrait forcer — et le forçage sauterait justement les vérifications
    qu'on veut garder. Ici les deux positions finales sont jugées ENSEMBLE,
    chacune sur la place libérée par l'autre (`ignore_session_ids`).

    Tout ou rien : si l'échange est refusé, les deux séances restent
    exactement où elles étaient. Un échange à moitié appliqué laisserait le
    planning dans un état que personne n'a demandé.
    """
    state = get_state()
    if body.session_a == body.session_b:
        raise HTTPException(400, "Une séance ne s'échange pas avec elle-même.")

    a = _find_placement(state, body.session_a)
    b = _find_placement(state, body.session_b)
    seance_a = state.sessions_by_id.get(body.session_a)
    seance_b = state.sessions_by_id.get(body.session_b)
    for identifiant, seance in ((body.session_a, seance_a), (body.session_b, seance_b)):
        if seance is not None and seance.locked:
            raise HTTPException(409, f"Séance {identifiant} verrouillée : la déverrouiller d'abord.")

    pos_a = (a.week, a.day, a.slot)
    pos_b = (b.week, b.day, b.slot)
    salle_a = getattr(a, "room_id", None)
    salle_b = getattr(b, "room_id", None)

    def _restaurer() -> None:
        a.week, a.day, a.slot = pos_a
        b.week, b.day, b.slot = pos_b

    # Positions échangées AVANT les contrôles : c'est l'état final qu'il faut
    # juger, pas un état intermédiaire qui n'existera jamais.
    a.week, a.day, a.slot = pos_b
    b.week, b.day, b.slot = pos_a
    ignorees = {body.session_a, body.session_b}
    try:
        # Date passée (item A, 22/09/2026) : AVANT le reste des contrôles —
        # `a`/`b` portent déjà leur position FINALE (post-échange, ci-dessus),
        # `pos_a`/`pos_b` leur position D'ORIGINE. Chaque séance échangée peut
        # donc quitter une date passée (source) ET/OU atterrir sur une date
        # passée (destination = la place de l'autre).
        for sid, origine, arrivee in (
            (body.session_a, pos_a, (a.week, a.day, a.slot)),
            (body.session_b, pos_b, (b.week, b.day, b.slot)),
        ):
            motifs_date = _dates_passees_motifs(
                state, sid, origine[0], origine[1], arrivee[0], arrivee[1], force=body.force
            )
            if motifs_date:
                raise _refus_semaine_verrouillee(motifs_date)
        durs, bloquants, doux = _controler_echange(state, [(a, seance_a, salle_a), (b, seance_b, salle_b)], ignorees, body.force)
    except Exception:
        _restaurer()
        raise

    if bloquants or (durs and not body.force):
        _restaurer()
        raise HTTPException(409, detail={
            "message": "Échange impossible" if bloquants else "Conflit",
            "hard_conflicts": durs,
            "blocking_conflicts": bloquants,
            "soft_warnings": doux,
            "suggestions": [],
            "suggestions_note": None,
        })

    # Salles recalculées une fois l'échange posé : `_resolve_room` lit
    # `state.timetable`, qui reflète désormais les positions finales — chaque
    # séance garde donc sa salle si elle y est encore libre, et en retrouve
    # une adaptée sinon (même règle que `move_session`).
    for placement, seance, salle_prefere in ((a, seance_a, salle_a), (b, seance_b, salle_b)):
        if seance is None or not salle_prefere:
            continue
        salle = _resolve_room(state, seance, placement.week, placement.day, placement.slot, salle_prefere)
        if salle is not None:
            placement.room_id, placement.room_label = salle.id, salle.label

    repo = get_repo() if state.current_run_id else None
    for placement, seance, ancienne in ((a, seance_a, pos_a), (b, seance_b, pos_b)):
        propose = {"week": ancienne[0], "day": ancienne[1], "slot": ancienne[2]}
        manuel = {"week": placement.week, "day": placement.day, "slot": placement.slot}
        if seance is not None:
            forced_pending.sync_after_move(placement.session_id, placement.week, placement.day, placement.slot, False)
        state.corrections.append({
            "session_id": placement.session_id, "proposed": propose,
            "manual": manuel, "locked": False, "forced": body.force,
        })
        if repo is not None:
            repo.save_correction(
                state.current_run_id, placement.session_id, propose, manuel, False, body.force,
                placement.course_code, placement.teacher_codes,
            )
            repo.update_current_placement(
                placement.session_id, placement.week, placement.day, placement.slot,
                getattr(placement, "room_id", None), getattr(placement, "room_label", None),
                seance.locked if seance else False,
                run_id=state.current_run_id, course_code=placement.course_code,
            )

    _notifier("echange", f"{a.course_code} ({_ou(a)}) ⇄ {b.course_code} ({_ou(b)})")
    for placement, seance, ancienne in ((a, seance_a, pos_a), (b, seance_b, pos_b)):
        _prevenir_enseignants(state, seance, {
            "week": ancienne[0], "day": ancienne[1], "slot": ancienne[2],
            "horaire": (dict(seance.metadata["horaire"]) if seance and seance.metadata.get("horaire") else None),
        }, placement)
    _apres_ecriture_planning(body.session_a, "update")
    _apres_ecriture_planning(body.session_b, "update")
    return EchangeResponse(placements=[_to_placement(a, state.sessions_by_id), _to_placement(b, state.sessions_by_id)])


def _controler_echange(
    state: object, cibles: list, ignorees: set[str], force: bool
) -> tuple[list[str], list[str], list[str]]:
    """Tous les contrôles d'un déplacement, appliqués aux DEUX séances.

    Rend `(durs, bloquants, doux)` — `bloquants` est le sous-ensemble de
    `durs` que `force` ne lève pas (verrous institutionnels UNIQUEMENT,
    depuis le 03/09/2026 — l'indisponibilité enseignant déclarée est
    devenue contournable via `force`, comme l'ordre pédagogique), exactement
    la même distinction que `validate_placement`, pour que l'interface
    décide de la même façon des deux côtés.
    """
    durs: list[str] = []
    bloquants: list[str] = []
    doux: list[str] = []
    for placement, seance, salle in cibles:
        durs += _semaines_non_modifiables(state, placement.session_id, placement.week, placement.week, force=force)
        if seance is not None:
            institutionnels, forcable = _conflits_deplacement(
                state, seance, placement.week, placement.day, placement.slot
            )
            bloquants += institutionnels
            durs += institutionnels
            # Ordre pédagogique + indisponibilité enseignant : dans `durs`
            # (négociable via `force`), jamais dans `bloquants`.
            durs += forcable
        resultat = validate_move(
            placement.session_id, placement.week, placement.day, placement.slot,
            state.timetable, placement.group_ids, placement.teacher_codes, salle,
            sessions_by_id=state.sessions_by_id,
            groups=state.groups,
            conflicting_room_ids=build_manual_conflict_map(state.rooms).get(salle, set()) if salle else None,
            rooms=state.rooms,
            ignore_session_ids=ignorees,
        )
        # Salle prise dans Celcat : forçable (ajoutée à `resultat`), ou
        # bloquante en mode strict.
        stricts_salle = occupations_externes.appliquer_salle(
            state, seance, salle, placement.week, placement.day, placement.slot, resultat
        )
        bloquants += stricts_salle
        durs += stricts_salle
        durs += resultat.hard_conflicts
        doux += resultat.soft_warnings
    return durs, bloquants, doux


@app.patch("/placements/{session_id}/salle", response_model=PlacementResponse, dependencies=[Depends(accounts.require_role("edit"))])
@ecriture_planning
def changer_salle(session_id: str, body: ChangeRoomRequest) -> PlacementResponse:
    """Change UNIQUEMENT la salle, à créneau inchangé — retour utilisateur
    28/08/2026 : « on va vouloir sur la vue promo modifier uniquement les
    salles ».

    Endpoint DISTINCT de `PATCH /placements/{id}` (qui sait déjà changer la
    salle au passage) parce que celui-ci refait tous les contrôles liés à la
    POSITION : ordre pédagogique, verrou PAC/SAE, synchro duo, disponibilité
    enseignant. Aucun ne peut changer de verdict quand le créneau ne bouge
    pas — mais tous peuvent REFUSER à tort une séance déjà posée à une
    position elle-même limite (typiquement une séance placée en forçant
    l'ordre pédagogique, cf. `forced_pending.py` : sa salle deviendrait
    impossible à corriger). Seul le conflit de SALLE est donc revérifié ici,
    le seul que ce changement peut réellement introduire.
    """
    state = get_state()
    match = _find_placement(state, session_id)
    session = state.sessions_by_id.get(session_id)

    # Verrou de semaine, en motifs plutôt qu'en exception. `_check_move_editable`
    # lève un 409 dont le `detail` est une simple CHAÎNE, que le frontend ne
    # sait pas relire : `detailConflit` attend la forme structurée, ne la
    # trouve pas, et le changement échouait en silence derrière un discret
    # message — retour utilisateur 31/08/2026 : « je clique sur une autre
    # salle et ça change pas, ça réaffiche la salle du début ». Le motif est
    # donc joint aux conflits de salle, dans le même format : l'utilisateur
    # voit ce qui bloque et peut confirmer.
    verrous = _semaines_non_modifiables(state, session_id, match.week, match.week, force=body.force)

    # « Automatique » (`__auto__`) : vraie recherche d'une salle libre pour CE
    # créneau, avec continuité sur les séances voisines et capacité vérifiée.
    # Aucune salle -> « Sans salle » et un message clair. Distinct du retrait
    # de salle (`room_id` vide), qui ne cherche rien.
    message_auto: str | None = None
    if body.room_id.strip() == "__auto__":
        if verrous:
            raise HTTPException(409, detail={
                "message": "Semaine non modifiable",
                "hard_conflicts": verrous,
                "soft_warnings": [],
                "suggestions": [], "suggestions_note": None,
            })
        trouvee = _resolve_room(
            state, session, match.week, match.day, match.slot, None, capacite_stricte=True,
        ) if session is not None else None
        if trouvee is None:
            message_auto = _MSG_AUCUNE_SALLE
            match.room_id, match.room_label = None, None
        else:
            match.room_id, match.room_label = trouvee.id, trouvee.label
        if state.current_run_id:
            get_repo().update_current_placement(
                session_id, match.week, match.day, match.slot,
                match.room_id, match.room_label,
                session.locked if session else False,
                run_id=state.current_run_id, course_code=match.course_code,
            )
        resultat = _to_placement(match, state.sessions_by_id)
        resultat.salle_message = message_auto
        _apres_ecriture_planning(session_id, "update")
        return resultat

    # Retrait de salle : `room_id` vide. Aucun conflit ni capacité à vérifier
    # — on n'occupe plus rien.
    if not body.room_id.strip():
        if verrous:
            raise HTTPException(409, detail={
                "message": "Semaine non modifiable",
                "hard_conflicts": verrous,
                "soft_warnings": [],
                "suggestions": [], "suggestions_note": None,
            })
        match.room_id, match.room_label = None, None
        if state.current_run_id:
            get_repo().update_current_placement(
                session_id, match.week, match.day, match.slot, None, None,
                session.locked if session else False,
                run_id=state.current_run_id, course_code=match.course_code,
            )
        resultat = _to_placement(match, state.sessions_by_id)
        _apres_ecriture_planning(session_id, "update")
        return resultat

    salle = next((r for r in state.rooms if r.id == body.room_id), None)
    if salle is None:
        raise HTTPException(404, f"Salle {body.room_id} inconnue")

    # Occupation de la salle calculée DIRECTEMENT plutôt qu'en filtrant les
    # messages de `validate_move` : celui-ci juge la position ENTIÈRE
    # (groupe/enseignant/salle), or à créneau inchangé les conflits groupe/
    # enseignant sont ceux qui existent DÉJÀ, indépendants de la salle
    # demandée — les laisser bloquer ferait échouer un simple changement de
    # salle pour une raison sans rapport. Trier ses messages par
    # sous-chaîne (« salle ») marcherait aujourd'hui mais casserait
    # silencieusement à la première reformulation du texte français.
    #
    # Salles combinées incluses (`build_manual_conflict_map`) : réserver
    # H.007-008 doit voir H.007 et H.008 comme occupées, et réciproquement —
    # ET, depuis le 25/09/2026 (retour Kyllian Bresson), H.007 et H.008
    # doivent aussi se bloquer mutuellement entre elles (même salle physique),
    # à la différence de `solver/rooms.py::_build_conflict_map` (affectation
    # AUTOMATIQUE), qui les garde volontairement indépendantes pour le hack
    # duo synchronisé — cf. le docstring de `build_manual_conflict_map`.
    conflits_ids = {salle.id} | build_manual_conflict_map(state.rooms).get(salle.id, set())
    duree = max(1, getattr(session, "duration_slots", 1) or 1) if session else 1
    creneaux_vises = {match.slot + k for k in range(duree)}
    occupants = []
    for p in state.timetable:
        if p.session_id == session_id or p.week != match.week or p.day != match.day:
            continue
        if getattr(p, "room_id", None) not in conflits_ids:
            continue
        autre = state.sessions_by_id.get(p.session_id)
        duree_autre = max(1, getattr(autre, "duration_slots", 1) or 1) if autre else 1
        if creneaux_vises & {p.slot + k for k in range(duree_autre)}:
            occupants.append(p.course_code)
    # Capacité : AVERTISSEMENT, jamais un refus sec — mettre 30 étudiants
    # dans une salle de 15 est presque toujours une erreur, mais pas
    # toujours (groupe partiellement absent, TP dédoublé...). Il faut donc
    # le dire clairement et laisser trancher, pas décider à la place de
    # l'utilisateur. Sans ça, changer une salle pour une trop petite passait
    # en silence — retour utilisateur 28/08/2026 : « il faut mettre un
    # warning quand l'on change de salle s'il y a un conflit ». Même calcul
    # d'effectif que le solveur (`rooms.py::_headcount_for_groups`), pour
    # que l'avertissement dise la même chose que l'affectation automatique.
    from cal_iut.solver.rooms import _headcount_for_groups

    avertissements: list[str] = []
    effectif = _headcount_for_groups(list(match.group_ids or []), state.groups)
    if salle.capacity < effectif:
        avertissements.append(
            f"Capacité insuffisante : {salle.label} a {salle.capacity} place(s) "
            f"pour un effectif de {effectif}."
        )

    # Salle prise dans Celcat (relevé du sidecar) : un conflit de plus,
    # forçable — ou un refus en mode strict.
    externes_salle = occupations_externes.conflits_salle(
        state, session, salle.id, match.week, match.day, match.slot
    ) if session is not None else []
    if externes_salle and occupations_externes.strict():
        _refuser_si_salle_externe_stricte(externes_salle)

    # Hors mode strict : un avertissement de plus (contrainte molle,
    # 02/10/2026), confirmé comme une capacité insuffisante.
    avertissements += externes_salle

    if (occupants or avertissements or verrous) and not body.force:
        conflits = verrous + (
            [f"Conflit salle : {', '.join(sorted(set(occupants)))} occupe(nt) déjà {salle.label} à ce créneau."]
            if occupants else []
        )
        raise HTTPException(409, detail={
            "message": "Conflit",
            "hard_conflicts": conflits,
            "soft_warnings": avertissements,
            "suggestions": [], "suggestions_note": None,
        })

    match.room_id, match.room_label = salle.id, salle.label

    if state.current_run_id:
        persiste = get_repo().update_current_placement(
            session_id, match.week, match.day, match.slot,
            salle.id, salle.label,
            session.locked if session else False,
            run_id=state.current_run_id, course_code=match.course_code,
        )
        if not persiste:
            raise HTTPException(500, detail={
                "message": "Changement de salle non enregistré : aucun run en base.",
                "quoi_faire": "Relancer une génération avant de modifier le planning.",
            })

    if not getattr(match, "room_id", None):
        _notifier("sans_salle", f"{match.course_code} ({_ou(match)}) n'a plus de salle")
    resultat = _to_placement(match, state.sessions_by_id)
    _apres_ecriture_planning(session_id, "update")
    return resultat


class ValidationEvaluationRequest(BaseModel):
    decision: Literal["eval", "pas_eval"] | None = None


@app.put(
    "/reference/evaluations/{session_id}/validation",
    dependencies=[Depends(accounts.require_role("edit"))],
)
def valider_evaluation(session_id: str, body: ValidationEvaluationRequest) -> dict[str, object]:
    """Réponse de l'enseignant sur un dernier CM « à confirmer » (Référence →
    Évaluations). `decision: null` annule. N'écrit dans AUCUN planning ni
    Celcat : seule la liste des évaluations change (cf.
    `api/evaluations_validees.py`)."""
    state = get_state()
    session = state.sessions_by_id.get(session_id)
    if session is None or session.session_type.value != "CM":
        raise HTTPException(404, "Séance inconnue ou qui n'est pas un CM.")
    if body.decision is not None and session.is_eval:
        raise HTTPException(409, "Ce CM est déjà marqué Éval dans la maquette.")
    evaluations_validees.enregistrer(session_id, body.decision)
    revision.incrementer("evaluation-validee")
    return {"session_id": session_id, "decision": body.decision}


@app.post("/rooms", response_model=RoomMeta, dependencies=[Depends(accounts.require_role("admin"))])
def creer_salle(body: CreateRoomRequest) -> RoomMeta:
    """Ajoute une salle hors bâtiment — retour utilisateur 28/08/2026 :
    « il se peut que l'on utilise des salles autres que dans le bâtiment,
    il faut donc laisser la possibilité de créer une salle ».

    Persistée dans le volume (`api/custom_rooms.py`), pas dans
    `data/config/rooms.yaml` qui est réécrit à chaque déploiement. Type
    `standard` imposé.

    `placement_auto` (22/09/2026, retour utilisateur : « supprimer la BU du
    placement automatique des salles car elle est utilisée pour un seul
    module ») décide si cette salle peut être retenue par la génération
    automatique (solveur, résolution API sans `room_id` explicite) — coché
    par défaut. Décoché, elle reste TOUJOURS choisissable au choix MANUEL de
    salle (Vue Promo, `changer_salle`) : c'est le seul comportement que
    change ce champ, pas la visibilité de la salle.
    """
    from cal_iut.models.entities import Room, RoomType

    state = get_state()
    libelle = body.label.strip()
    if not libelle:
        raise HTTPException(400, "Le nom de la salle ne peut pas être vide.")

    # Identifiant dérivé du libellé : « Amphi Descartes » -> « amphi-descartes ».
    base = "".join(c.lower() if c.isalnum() else "-" for c in libelle).strip("-")
    base = "-".join(filter(None, base.split("-"))) or "salle"
    room_id = base
    n = 2
    existants = {r.id for r in state.rooms}
    while room_id in existants:
        room_id = f"{base}-{n}"
        n += 1

    from cal_iut.api.dedoublonnage_salles import cle_libelle

    if any(cle_libelle(r.label) == cle_libelle(libelle) for r in state.rooms):
        raise HTTPException(409, f"Une salle nommée « {libelle} » existe déjà.")

    salle = Room(
        id=room_id, label=libelle, capacity=body.capacity, room_type=RoomType.STANDARD,
        placement_auto=body.placement_auto,
    )
    custom_rooms.add_custom_room(salle)
    state.rooms = state.rooms + [salle]
    revision.incrementer("salle")
    return RoomMeta(
        id=salle.id, label=salle.label, capacity=salle.capacity, room_type=salle.room_type.value,
        placement_auto=salle.placement_auto,
    )


@app.patch("/rooms/{room_id}", response_model=RoomMeta, dependencies=[Depends(accounts.require_role("admin"))])
def modifier_salle(room_id: str, body: UpdateRoomRequest) -> RoomMeta:
    """Modifie une salle EXISTANTE — retour utilisateur 22/09/2026 :
    « supprimer la BU du placement automatique des salles car elle est
    utilisée pour un seul module, celui de VMA ». Fonctionne pour
    une salle du bâtiment (`rooms.yaml`) COMME pour une salle personnalisée
    (créée depuis l'interface) — `custom_rooms.set_room_override` choisit lui
    même où persister selon le cas (cf. sa docstring), `rooms.yaml` n'est
    jamais réécrit.
    """
    state = get_state()
    salle = next((r for r in state.rooms if r.id == room_id), None)
    if salle is None:
        raise HTTPException(404, f"Salle « {room_id} » inconnue")

    custom_rooms.set_room_override(room_id, placement_auto=body.placement_auto)
    salle_maj = salle.model_copy(update={"placement_auto": body.placement_auto})
    state.rooms = [salle_maj if r.id == room_id else r for r in state.rooms]
    revision.incrementer("salle")
    return RoomMeta(
        id=salle_maj.id, label=salle_maj.label, capacity=salle_maj.capacity,
        room_type=salle_maj.room_type.value, placement_auto=salle_maj.placement_auto,
    )


def _apres_ecriture_planning(session_id: str, action: str) -> None:
    """File d'attente Celcat après un write planning, PUIS sauvegarde
    quotidienne (item B, 22/09/2026 — cf. `api/sauvegardes.py`) : au plus un
    instantané par jour, pris au tout premier écrit du jour. PUIS contrôle
    doublons de la semaine (Jules Crevoisier, 25/09/2026 — cf. `api/
    controle_doublons_hebdo.py`) : au plus un contrôle par semaine ISO, pris
    au tout premier écrit de la semaine. Aucun des trois n'échoue jamais —
    une file Celcat, une sauvegarde ou un contrôle raté ne doit jamais faire
    échouer le placement qui vient de réussir.

    Avance aussi la révision de l'état (`api/revision.py`) EN PREMIER :
    c'est elle qui invalide les caches de lecture et prévient les autres
    onglets ouverts (sondage de `GET /api/v1/version`). La faire après la
    file Celcat laisserait une fenêtre où un collègue relit l'ancien état
    alors que le nouveau est déjà en mémoire."""
    revision.incrementer(f"{action}:{session_id}")
    try:
        from cal_iut.celcat.ops import apres_ecriture_planning

        apres_ecriture_planning(session_id, action)
    except Exception:  # noqa: BLE001 — jamais d'échec du placement déjà réussi, mais tracé (P1-6)
        logger.exception("File Celcat : hook après écriture en échec (%s %s)", action, session_id)
    sauvegardes.snapshot_si_necessaire(get_state())
    sauvegardes_db.sauvegarder_si_necessaire(get_state().db_path)
    controle_doublons_hebdo.verifier_si_necessaire(get_state())


def _celcat_etat_public() -> CelcatEtatResponse:
    from cal_iut.celcat.etat import charger, semaines_celcat_passees
    from cal_iut.celcat.logs import tous
    from cal_iut.celcat.mapping import VARIABLE_REGLES, regles_actives

    doc = charger()
    compteurs = CelcatCompteurs()
    derniere_ecriture: str | None = None
    for item in tous():
        kind = item.get("kind")
        if kind == "created":
            compteurs.created += 1
        elif kind == "modified":
            compteurs.modified += 1
        elif kind == "deleted":
            compteurs.deleted += 1
        elif kind == "blocked":
            compteurs.blocked += 1
        # « created »/« modified »/« deleted » sont les SEULS kinds qui
        # correspondent à une écriture Celcat réellement réussie — « blocked »
        # n'a rien changé côté Celcat. Le journal est ajouté en ordre
        # chronologique (`celcat/logs.py::append`) : le dernier de ces trois
        # kinds rencontré en parcourant `tous()` est donc le plus récent.
        if kind in ("created", "modified", "deleted"):
            derniere_ecriture = item.get("at") or derniere_ecriture
    dernier = doc.get("dernier_job")
    return CelcatEtatResponse(
        saisie_active=bool(doc.get("saisie_active")),
        semaines_validees=list(doc.get("semaines_validees") or []),
        semaines_passees=semaines_celcat_passees(),
        worker_actif=bool(doc.get("worker_actif", True)),
        semaines_lancees=list(doc.get("semaines_lancees") or []),
        semaines_creation_autorisee=list(doc.get("semaines_creation_autorisee") or []),
        semaines_completes=_semaines_celcat_completes(),
        valide_le=doc.get("valide_le"),
        dernier_job=dernier if isinstance(dernier, dict) else None,
        derniere_ecriture_celcat=derniere_ecriture,
        compteurs=compteurs,
        worker_ok=_worker_joignable(),
        regles_envoi_actives=regles_actives(),
        variable_regles_envoi=VARIABLE_REGLES,
    )


# Au-delà, on considère que le worker ne répond plus. Il passe toutes les 30
# secondes et dépose sa trace à chaque tour ; dix minutes de silence ne sont
# donc pas un ralentissement, c'est un arrêt. La marge couvre le recul
# progressif, qui monte jusqu'à trente minutes en cas d'échec répété — d'où
# un seuil nettement plus large que la cadence nominale.
_SILENCE_WORKER_SECONDES = 45 * 60


def _worker_joignable() -> bool:
    """Le worker a-t-il donné signe de vie récemment ?

    `worker_ok` valait `True` EN DUR : la pastille « Worker joignable. »
    restait verte worker mort, c'est-à-dire précisément quand elle devait
    alerter. Elle affirmait donc que tout allait bien à l'écran où l'on vient
    vérifier pourquoi rien ne bouge.

    Le seul signal réel est l'âge du dernier passage, que le sidecar dépose
    dans le volume partagé. Une pause DÉLIBÉRÉE n'est pas une panne : le
    worker à l'arrêt sur demande est joignable, il ne travaille simplement
    pas — et l'écran le dit déjà par ailleurs.
    """
    from cal_iut.celcat.drainage import dernier as dernier_passage
    from cal_iut.celcat.etat import worker_en_pause

    if worker_en_pause():
        return True
    bilan = dernier_passage()
    if bilan.passe_le is None or bilan.age_secondes is None:
        # Jamais passé : ni joignable ni en panne. On ne crie pas au loup sur
        # un déploiement qui vient de démarrer — l'écran affiche déjà « le
        # worker n'est pas encore passé », qui est l'information juste.
        return True
    return bilan.age_secondes <= _SILENCE_WORKER_SECONDES


def _semaines_celcat_completes() -> list[int]:
    """Chips 1..30 (S1, cf. `celcat.etat.NB_SEMAINES_LOT`) dont plus aucune
    séance manquante ne pourrait encore atterrir — réutilise
    `_sessions_manquantes` (même filtre SAE, mêmes bornes d'ordre
    pédagogique que `/placements/manquantes`) plutôt qu'un nouveau calcul :
    une semaine « complète » l'est au même sens que « rien à placer »."""
    from cal_iut.celcat.etat import NB_SEMAINES_LOT

    state = get_state()
    semaines_visees: set[int] = set()
    for _session, semaines_ok, _provisoire, _actuel in _sessions_manquantes(state):
        semaines_visees |= semaines_ok
    return [n for n in range(1, NB_SEMAINES_LOT + 1) if (n - 1) not in semaines_visees]


def _entrees_celcat(state) -> list:
    """Traduit TOUT le planning courant en entrées Celcat (cf.
    `celcat/mapping.py`). Pure lecture : ne touche ni à Celcat, ni au
    journal de synchronisation."""
    from cal_iut.celcat.mapping import eclater_par_groupe, entree_pour_placement, load_celcat_config

    cfg = load_celcat_config(state.config_dir)
    libelle_groupe = {g.id: g.label for g in state.groups}
    entrees = []
    for p in state.timetable:
        session = state.sessions_by_id.get(p.session_id)
        # Évènement à horaire libre tombé dans la pause méridienne (retour
        # Jules 23/09/2026) : jamais traduit en entrée Celcat — SLOT_TIMES
        # ne connaît que les six créneaux fixes, le traduire pousserait
        # l'horaire FAUX de son créneau de stockage (14h-15h30 pour un
        # évènement 13h15-14h). Même exclusion que le hook immédiat
        # (`celcat/ops.py::_executer`), qui la journalise « blocked ».
        if (getattr(session, "metadata", None) or {}).get("pause_midi"):
            continue
        semestre = getattr(session, "semestre", "") or ""
        entrees.extend(eclater_par_groupe(entree_pour_placement(
            cfg,
            session_id=p.session_id,
            course_code=p.course_code,
            session_type=str(getattr(getattr(session, "session_type", None), "value", "")) if session else "",
            week=p.week, day=p.day, slot=p.slot,
            duration_slots=max(1, getattr(session, "duration_slots", 1) or 1) if session else 1,
            teacher_codes=list(p.teacher_codes or []),
            room_id=getattr(p, "room_id", None),
            groupe=", ".join(libelle_groupe.get(g, g) for g in (p.group_ids or [])),
            semestre=semestre,
            # Le LUNDI civil, pas l'index solveur : le sélecteur de semaines de
            # Celcat s'identifie par ses dates. `_date_iso` applique déjà le
            # décalage de semestre, que `p.week` seul n'intègre pas.
            lundi=_date_iso(state, semestre, p.week, 0) if semestre else "",
        )))
    return entrees


@app.get("/celcat/plan", response_model=CelcatPlanResponse, dependencies=[Depends(accounts.require_role("admin"))])
def celcat_plan(semaines: str = "", limite: int = 200) -> CelcatPlanResponse:
    """Ce qui serait saisi dans Celcat, sans rien y envoyer.

    `semaines` : indices solveur séparés par des virgules (ex. « 2,3,4 »).
    Vide = toutes les semaines du planning — utile pour voir l'état général,
    mais on saisit en pratique par lots (retour utilisateur : « ajuster le
    nombre de semaines que l'on met »).

    Réservé à la session admin : lance rien, mais expose le planning complet
    et l'état de la saisie, qui n'ont rien à faire derrière un lien public.
    """
    from cal_iut.celcat.driver import PilotePlaywright
    from cal_iut.celcat.formulaire import charger_carte
    from cal_iut.celcat.sync import construire_plan

    state = get_state()
    entrees = _entrees_celcat(state)
    if semaines.strip():
        try:
            voulues = {int(x) for x in semaines.split(",") if x.strip()}
        except ValueError:
            raise HTTPException(400, "Paramètre `semaines` invalide : indices séparés par des virgules.") from None
    else:
        voulues = {e.semaine for e in entrees}

    plan = construire_plan(entrees, voulues)

    motifs: dict[str, int] = {}
    for e in plan.bloquees:
        for b in e.bloquants:
            # Motif générique (sans le nom de la séance) : ce qu'on veut
            # montrer c'est « 95 CM sans code », pas 95 lignes distinctes.
            motifs[b] = motifs.get(b, 0) + 1

    non_envoi: dict[str, int] = {}
    for e in plan.non_envoyees:
        non_envoi[e.non_envoyee] = non_envoi.get(e.non_envoyee, 0) + 1

    # Règles d'envoi (01/10/2026, `celcat.yaml::regles_envoi`) : ce qui part
    # sous une règle, compté à part pour qu'on voie d'un coup d'œil que la
    # visite de la BU et les PTUT partent bien, et sous quelle forme.
    par_regle: dict[str, int] = {}
    for e in plan.a_creer + plan.a_modifier + plan.inchangees + plan.bloquees:
        if e.regle:
            cle = (
                f"{e.regle_libelle} : catégorie {e.categorie_celcat}, remarque {e.remarque}, "
                f"département {e.departement}"
            )
            par_regle[cle] = par_regle.get(cle, 0) + 1

    action_par_id = {}
    for e in plan.non_envoyees:
        action_par_id[e.session_id] = "non_envoyee"
    for e in plan.a_creer:
        action_par_id[e.session_id] = "creer"
    for e in plan.a_modifier:
        action_par_id[e.session_id] = "modifier"
    for e in plan.inchangees:
        action_par_id[e.session_id] = "inchangee"
    for e in plan.bloquees:
        action_par_id[e.session_id] = "bloquee"

    # Les bloquées d'abord : c'est ce sur quoi il y a à agir.
    ordre = {"bloquee": 0, "creer": 1, "modifier": 2, "inchangee": 3, "non_envoyee": 4}
    toutes = plan.bloquees + plan.a_creer + plan.a_modifier + plan.inchangees + plan.non_envoyees
    toutes.sort(key=lambda e: (ordre[action_par_id[e.session_id]], e.semaine, e.jour, e.heure_debut))

    pret, message = PilotePlaywright.disponible()
    carte = charger_carte(state.config_dir)
    return CelcatPlanResponse(
        formulaire_releve=carte.confirmee,
        formulaire_manques=carte.manques(),
        semaines=sorted(voulues),
        a_creer=len(plan.a_creer), a_modifier=len(plan.a_modifier),
        a_supprimer=len(plan.a_supprimer), inchangees=len(plan.inchangees),
        bloquees=len(plan.bloquees),
        resume=plan.resume(),
        motifs_blocage=dict(sorted(motifs.items(), key=lambda kv: -kv[1])),
        non_envoyees=len(plan.non_envoyees),
        motifs_non_envoi=dict(sorted(non_envoi.items(), key=lambda kv: -kv[1])),
        regles_envoi=dict(sorted(par_regle.items(), key=lambda kv: -kv[1])),
        entrees=[
            CelcatEntreeResponse(
                session_id=e.session_id, course_code=e.course_code, semaine=e.semaine,
                jour=e.jour, heure_debut=e.heure_debut, heure_fin=e.heure_fin,
                salle=e.salle, groupe=e.groupe,
                action=action_par_id[e.session_id], bloquants=e.bloquants,
                regle=e.regle_libelle, module=e.code_module or "",
                categorie=e.categorie_celcat, remarque=e.notes_celcat if e.regle else "",
                motif_non_envoi=e.non_envoyee,
            )
            for e in toutes[:max(0, limite)]
        ],
        pilote_pret=pret, pilote_message=message,
    )


@app.post("/celcat/saisie", response_model=CelcatSaisieResponse,
          dependencies=[Depends(accounts.require_role("admin"))])
def celcat_saisie(body: CelcatSaisieRequest) -> CelcatSaisieResponse:
    """Lance la saisie des semaines demandées. SIMULATION par défaut.

    Trois refus AVANT d'ouvrir quoi que ce soit, parce qu'échouer à la
    trentième séance laisse un Celcat à moitié rempli :

    1. une séance non saisissable dans le lot -> rien ne part ;
    2. Celcat injoignable (VPN) -> rien ne part ;
    3. formulaire de création non relevé -> rien ne part, et le message dit
       lesquels des libellés manquent.

    Le journal de synchronisation n'est alimenté qu'en saisie RÉELLE : une
    répétition qui marquerait les séances « déjà saisies » les ferait
    disparaître du prochain plan sans qu'elles existent dans Celcat.
    """
    import os

    from cal_iut.celcat.etat import charger as charger_celcat

    # Forme du paramètre validée AVANT l'interrupteur `saisie_active` : une
    # erreur de saisie (400, business) doit rester visible même verrou
    # désactivé — sinon un admin qui teste un paramètre voit toujours 409
    # "désactivée" sans jamais apprendre que sa valeur est invalide.
    try:
        voulues = {int(x) for x in body.semaines.split(",") if x.strip()}
    except ValueError:
        raise HTTPException(400, "Paramètre `semaines` invalide : indices séparés par des virgules.") from None
    if not voulues:
        raise HTTPException(400, "Aucune semaine demandée.")

    if not charger_celcat().get("saisie_active"):
        raise HTTPException(409, "Saisie Celcat désactivée")

    from cal_iut.celcat import navigateur as nav
    from cal_iut.celcat import reseau, sync
    from cal_iut.celcat.driver import PilotePlaywright, PiloteSimule, Rythme, SaisieCelcat
    from cal_iut.celcat.formulaire import charger_carte

    state = get_state()
    from cal_iut.celcat.planification import comparaison_prise_en_charge

    if not comparaison_prise_en_charge(state):
        raise HTTPException(
            409,
            "Semestre pair : l'envoi vers Celcat est verrouillé tant que son activation "
            "(CAL_IUT_CELCAT_SEMESTRE_PAIR) n'a pas été décidée.",
        )
    plan = sync.construire_plan(_entrees_celcat(state), voulues)
    if plan.bloquees and not body.ignorer_bloquees:
        raise HTTPException(409, plan.resume())
    if plan.total_actions == 0:
        return CelcatSaisieResponse(simulee=body.simuler, resume="Rien à saisir : tout est à jour.")

    rythme = Rythme()
    acces = None  # diagnostic d'accès, seulement en saisie réelle (cf. plus bas)
    if body.simuler:
        pilote = PiloteSimule()
        base = "(simulation)"
        journaliser = None
    else:
        pret, message = PilotePlaywright.disponible()
        if not pret:
            raise HTTPException(503, message)
        carte = charger_carte(state.config_dir)
        if not carte.confirmee:
            raise HTTPException(
                409,
                "Le formulaire de création Celcat n'a pas été relevé ("
                + ", ".join(carte.manques())
                + "). Voir data/config/celcat_formulaire.yaml. Rien n'a été envoyé.",
            )
        identifiant = os.environ.get("CELCAT_UTILISATEUR", "")
        motdepasse = os.environ.get("CELCAT_MOT_DE_PASSE", "")
        if not identifiant or not motdepasse:
            raise HTTPException(
                503, "CELCAT_UTILISATEUR / CELCAT_MOT_DE_PASSE absents de l'environnement (.env)."
            )
        try:
            acces = reseau.exiger_acces(
                PilotePlaywright.URL_CONNEXION, monter_le_vpn=body.monter_le_vpn
            )
        except reseau.AccesIndisponible as exc:
            raise HTTPException(503, str(exc)) from None
        base = nav.BASE_PRODUCTION if body.production else nav.BASE_ENTRAINEMENT
        pilote = PilotePlaywright(rythme, base=base, carte=carte, config_dir=state.config_dir)
        journaliser = sync.marquer_saisi

    saisie = SaisieCelcat(
        pilote, rythme, journaliser=journaliser,
        verifier_acces=None if body.simuler else (
            lambda: bool(reseau.verifier(PilotePlaywright.URL_CONNEXION))
        ),
    )
    identifiants = ("(simulation)", "") if body.simuler else (identifiant, motdepasse)
    try:
        resultat = saisie.executer(
            plan, *identifiants, ignorer_bloquees=body.ignorer_bloquees,
        )
    finally:
        # Même règle que dans le sidecar (`reseau.acces`) : la saisie finie,
        # on rend la session du compte partagé. Uniquement si c'est CET
        # appel qui a monté le tunnel — un AnyConnect ouvert à la main par
        # l'utilisateur ne nous appartient pas et le couper le mettrait
        # dehors de sa propre session.
        if acces is not None and acces.monte_par_nous:
            reseau.deconnecter()

    return CelcatSaisieResponse(
        simulee=body.simuler, base=base,
        creees=resultat.creees, modifiees=resultat.modifiees, supprimees=resultat.supprimees,
        echecs=resultat.echecs, interrompu=resultat.interrompu,
        acces_perdu=resultat.acces_perdu, resume=resultat.resume(),
        actions=list(getattr(pilote, "actions", [])),
    )


@app.get("/celcat/etat", response_model=CelcatEtatResponse, dependencies=[Depends(accounts.require_role("admin"))])
def celcat_etat() -> CelcatEtatResponse:
    return _celcat_etat_public()


@app.patch("/celcat/saisie", response_model=CelcatEtatResponse, dependencies=[Depends(accounts.require_role("admin"))])
def celcat_saisie_active(body: CelcatSaisieActiveRequest) -> CelcatEtatResponse:
    from cal_iut.celcat.etat import charger, sauver, verrou

    with verrou():
        doc = charger()
        doc["saisie_active"] = body.active
        sauver(doc)
    if not body.active:
        from cal_iut.celcat.file_attente import vider

        vider()
    return _celcat_etat_public()


@app.patch(
    "/celcat/semaines/creation",
    response_model=CelcatEtatResponse,
    dependencies=[Depends(accounts.require_role("admin"))],
)
def celcat_autoriser_creation(body: CelcatAutoriserCreationRequest) -> CelcatEtatResponse:
    """Autorise la CRÉATION sur une semaine que Celcat a encore vide.

    Signalement du 28/09/2026 : « on a lancé cette semaine-là avec le worker,
    elle est en lancé mais elle n'est toujours pas passée ». Le worker refuse
    de créer sur une semaine que le relevé ne voit pas « posée » — garde-fou
    voulu (ne jamais écrire dans une semaine que l'équipe n'a pas ouverte,
    cf. `celcat/semaines_posees.py`). Mais quand c'est justement à cal-iut de
    remplir la semaine, la garde attend une saisie manuelle qui ne viendra
    jamais : 492 créations en attente, zéro passage.

    Cette levée est donc EXPLICITE, par semaine, et jamais devinée : c'est un
    humain qui dit « cette semaine-là, vas-y ». Les autres garde-fous du
    worker (catégorie d'évènement, masque d'une seule semaine, journal
    anti-doublon) restent tous en place.
    """
    from cal_iut.celcat.etat import charger, sauver, verrou

    with verrou():
        doc = charger()
        autorisees = {int(s) for s in (doc.get("semaines_creation_autorisee") or [])}
        if body.autorisee:
            autorisees.add(int(body.semaine_celcat))
        else:
            autorisees.discard(int(body.semaine_celcat))
        doc["semaines_creation_autorisee"] = sorted(autorisees)
        sauver(doc)
    return _celcat_etat_public()


@app.patch("/celcat/worker", response_model=CelcatEtatResponse, dependencies=[Depends(accounts.require_role("admin"))])
def celcat_worker_actif(body: CelcatWorkerRequest) -> CelcatEtatResponse:
    """Met le worker du sidecar en marche ou en pause — SANS TOUCHER À RIEN.

    Le VPN et le compte Celcat sont partagés avec l'équipe pédagogique : tant
    que le worker tourne, il monte le tunnel toutes les 90 secondes et
    personne ne peut ouvrir une session durable à côté. D'où ce bouton.

    À NE PAS CONFONDRE AVEC `PATCH /celcat/saisie`, qui VIDE la file quand on
    la coupe : s'en servir comme d'une pause perdrait toutes les corrections
    en attente. Ici, la file, le journal et les semaines validées restent
    exactement en l'état, et le worker reprend là où il s'était arrêté.
    """
    from cal_iut.celcat.etat import charger, sauver, verrou

    with verrou():
        doc = charger()
        doc["worker_actif"] = bool(body.actif)
        sauver(doc)
    return _celcat_etat_public()


@app.post("/celcat/valider", response_model=CelcatEtatResponse, dependencies=[Depends(accounts.require_role("admin"))])
def celcat_valider(body: CelcatValiderRequest) -> CelcatEtatResponse:
    from datetime import datetime

    from cal_iut.celcat.etat import charger, sauver, verrou

    with verrou():
        doc = charger()
        doc["semaines_validees"] = [int(s) for s in body.semaines]
        doc["valide_le"] = datetime.now(UTC).isoformat()
        sauver(doc)
    # Balayé TOUT DE SUITE quand l'écriture est active (signalement du
    # 07/10/2026 : « s'il peut le faire au prochain passage directement,
    # c'est mieux ») : les jobs partent au prochain tour du robot, sans
    # attendre minuit. Écriture coupée, on enregistre seulement.
    if doc.get("saisie_active"):
        from cal_iut.celcat.nuit import executer_job_nuit

        executer_job_nuit()
    return _celcat_etat_public()


@app.post("/celcat/lancer-nuit", response_model=CelcatEtatResponse, dependencies=[Depends(accounts.require_role("admin"))])
def celcat_lancer_nuit() -> CelcatEtatResponse:
    from cal_iut.celcat.etat import charger
    from cal_iut.celcat.nuit import executer_job_nuit

    if not charger().get("saisie_active"):
        raise HTTPException(409, "Saisie Celcat désactivée")
    executer_job_nuit()
    return _celcat_etat_public()


@app.post(
    "/celcat/journal/reconcilier",
    response_model=CelcatJournalReconcilierResponse,
    dependencies=[Depends(accounts.require_role("admin"))],
)
def celcat_journal_reconcilier(
    body: CelcatJournalReconcilierRequest,
) -> CelcatJournalReconcilierResponse:
    from cal_iut.celcat.sync import reconcilier

    fusionnees, deja_presentes, ignorees = reconcilier([ligne.model_dump() for ligne in body.lignes])
    return CelcatJournalReconcilierResponse(
        fusionnees=fusionnees, deja_presentes=deja_presentes, ignorees=ignorees
    )


@app.get("/celcat/logs", dependencies=[Depends(accounts.require_role("admin"))])
def celcat_logs(limit: int = 50, cursor: str | None = None) -> dict[str, object]:
    from cal_iut.celcat.logs import paginer

    items, suivant = paginer(limit, cursor)
    return {"items": items, "cursor": suivant}


@app.get(
    "/celcat/instantane",
    response_model=CelcatInstantaneResponse,
    dependencies=[Depends(accounts.require_role("admin"))],
)
def celcat_instantane(leger: bool = False) -> CelcatInstantaneResponse:
    """Le dernier relevé Celcat déposé par le sidecar, avec son ÂGE.

    Cette route ne lit pas Celcat : le conteneur de l'application n'a ni VPN
    ni navigateur, et lui en donner couperait le site public (tunnel complet,
    cf. `celcat/reseau.py`). Elle sert ce que le sidecar a écrit dans le
    volume partagé — d'où l'importance de dire quand.
    """
    from cal_iut.celcat.instantane import demande_en_cours, lire

    releve = lire()
    # `leger` : les 2337 évènements pèsent 790 Ko, que plus aucun écran
    # n'affiche — seuls comptent la fraîcheur et l'erreur éventuelle. Une
    # réponse aussi lourde finissait par échouer, et l'écran, qui avalait
    # l'erreur, annonçait alors « aucun relevé » alors qu'il en existait un
    # de trente-six minutes (constaté le 20/09/2026).
    return CelcatInstantaneResponse(
        evenements=[] if leger else list(releve.evenements),
        groupes=[] if leger else list(releve.groupes),
        nb_evenements=len(releve.evenements),
        nb_groupes=len(releve.groupes),
        releve_le=releve.releve_le,
        age_secondes=releve.age_secondes,
        perime=releve.perime,
        demande_en_cours=demande_en_cours(),
        erreur=releve.erreur,
    )


@app.post(
    "/celcat/instantane/rafraichir",
    response_model=CelcatInstantaneDemandeResponse,
    dependencies=[Depends(accounts.require_role("admin"))],
)
def celcat_instantane_rafraichir() -> CelcatInstantaneDemandeResponse:
    """Demande un relevé au sidecar — une DEMANDE, pas un ordre.

    Le sidecar l'honore à son prochain passage (30 à 60 s), parce qu'il doit
    monter le VPN, et que ce VPN est partagé avec le compte Celcat de
    l'équipe. Le message le dit franchement plutôt que de laisser croire à
    un relevé immédiat.
    """
    from cal_iut.celcat.instantane import demander

    demander()
    return CelcatInstantaneDemandeResponse(
        demande=True,
        message="Relevé demandé — le sidecar le fera à son prochain passage (moins d'une minute).",
    )


def _infos_seance_comparaison(state: object, session_id: object) -> dict:
    """Nom du module et enseignants d'une séance, pour l'écran des écarts Celcat."""
    # `<id>@TP A` : l'évènement d'un groupe d'une séance commune.
    session = state.sessions_by_id.get(str(session_id or "").split("@", 1)[0])
    if session is None:
        return {"module_nom": None, "enseignants": []}
    noms = {}
    for t in getattr(session, "teachers", None) or []:
        complet = f"{getattr(t, 'prenom', '')} {getattr(t, 'nom', '')}".strip()
        if getattr(t, "code", None):
            noms[t.code] = complet or t.code
    return {
        "module_nom": getattr(session, "course_name", None) or None,
        "enseignants": [noms.get(c, c) for c in (getattr(session, "teacher_codes", None) or []) if c and c != "0"],
    }


@app.get(
    "/celcat/comparaison",
    response_model=CelcatComparaisonResponse,
    dependencies=[Depends(accounts.require_role("admin"))],
)
def celcat_comparaison(semaine: int = 0) -> CelcatComparaisonResponse:
    """Ce que cal-iut place, face à ce que Celcat contient, pour UNE semaine.

    La conversion d'indice se fait ICI parce que c'est ici qu'on a le
    calendrier : l'indice `weeks` de Celcat n'est pas le nôtre (semaine 1 du
    planning = indice 3), et `comparaison.comparer` exige les deux plutôt que
    d'appliquer une règle implicite qui mélangerait les semaines en silence.
    """
    from cal_iut.celcat.comparaison import comparer
    from cal_iut.celcat.etat import charger as charger_celcat
    from cal_iut.celcat.instantane import lire
    from cal_iut.celcat import planification as _planification_celcat
    from cal_iut.celcat.planification import contexte, journal_event_ids

    state = get_state()
    releve = lire()

    # LE MÊME CONTEXTE QUE LE ROBOT (`planification.contexte`) : tables de
    # salles et de groupes de l'écriture, type de chaque séance, séances
    # envoyées par une règle d'envoi. Cet écran construisait le sien à la
    # main, et chaque nouvelle règle de comparaison devait être écrite deux
    # fois — la garantie qu'un jour les deux divergent. Les raisons de chaque
    # table (« Amphi 3 MMI », « BUT MMI S1 CM » construit depuis la séance,
    # type pour la catégorie) sont dans `planification.contexte`.
    ctx = contexte(state)

    # `semaine` est une semaine DU PLANNING (relative au début du semestre) :
    # `planification` y ajoute le décalage du semestre pour trouver le lundi
    # et l'indice Celcat.
    lundi_semaine = _planification_celcat.lundi_de_semaine(state, semaine)
    semaine_celcat = _planification_celcat.indice_celcat_de_semaine(state, semaine)

    # Sans relevé, toutes les séances paraîtraient absentes de Celcat : un
    # écran qui hurlerait au désastre alors qu'on n'a simplement rien lu.
    # Un relevé SANS ÉVÈNEMENT dit la même chose (14/12/2026 : un échec VPN
    # avait déposé un relevé vide daté de l'instant, et l'écran annonçait
    # 183 séances « à créer » sur 183, pour toutes les semaines).
    # Par `planification.lignes`, comme le robot : mêmes garde-fous (les
    # évènements d'un autre semestre ne sont pas « en trop », le semestre
    # pair n'est pas encore comparé).
    from cal_iut.celcat import planification as _planification

    lignes = (
        _planification.lignes(
            state,
            semaine=semaine,
            semaine_celcat=semaine_celcat,
            evenements=list(releve.evenements),
            ctx=ctx,
            # Ce que NOUS avons ecrit, et ou. Sans cette table, deux seances
            # de meme matiere, meme groupe et meme jour peuvent echanger leur
            # evenement d'un releve a l'autre — et l'ecran montrerait alors
            # un ecart different a chaque rafraichissement, sur des donnees
            # pourtant inchangees.
            journal=journal_event_ids(charger_celcat()),
        )
        if releve.releve_le is not None and releve.evenements
        else []
    )

    # Nom du module et enseignant(s) de la séance côté cal-iut : le code seul
    # (« WR101 ») oblige à chercher de quoi on parle (tâche #41).
    for ligne in lignes:
        if ligne.get("caliut"):
            ligne["caliut"].update(_infos_seance_comparaison(state, ligne.get("session_id")))

    return CelcatComparaisonResponse(
        semaine=semaine,
        semaine_celcat=semaine_celcat,
        lundi=lundi_semaine.isoformat() if lundi_semaine is not None else None,
        releve_le=releve.releve_le,
        age_secondes=releve.age_secondes,
        perime=releve.perime,
        erreur=releve.erreur,
        lignes=lignes,
    )


@app.post(
    "/celcat/comparaison/corriger",
    response_model=CelcatCorrigerResponse,
    dependencies=[Depends(accounts.require_role("admin"))],
)
def celcat_comparaison_corriger(
    request: Request, semaine: int = 0, supprimer: bool = True
) -> CelcatCorrigerResponse:
    """Pousse les écarts d'une semaine vers Celcat — via la FILE D'ATTENTE.

    N'écrit jamais dans Celcat directement : chaque écart devient un job que
    le worker consomme avec ses garde-fous (catégorie d'évènement, masque
    d'une seule semaine, refus d'écrire sur URCA_2026 sans `--production`).
    Un bouton qui écrirait lui-même contournerait tout ce qui protège d'une
    mauvaise écriture.

    Un écart devient une MODIFICATION, jamais une création : créer poserait
    un doublon à côté de l'évènement existant.

    ENREGISTRE AUSSI le suivi serveur de cette correction (`correction_en_
    cours.py`), pour que revenir sur l'onglet plus tard RETROUVE l'attente au
    lieu de reproposer « Corriger » comme si rien n'était parti (retour
    utilisateur du 25/09/2026). Seulement s'il reste vraiment quelque chose en
    file après cet appel — sinon il n'y a rien à suivre.
    """
    from cal_iut.celcat.etat import charger as charger_celcat
    from cal_iut.celcat.instantane import lire

    # Sans relevé, toutes les séances paraissent absentes : « tout corriger »
    # créerait alors un doublon de tout le planning.
    #
    # Et un relevé PÉRIMÉ est refusé au même titre : la correction se calcule
    # entièrement dessus, si bien qu'une photo de trois heures ferait pousser
    # des modifications contre un Celcat qui a changé — et surtout supprimer
    # des évènements d'après un état qui n'existe plus. Le 08/09/2026, Celcat
    # est passé de 1484 à 1470 évènements en une heure pendant qu'un collègue
    # y travaillait à la main.
    _exiger_releve_exploitable(lire())
    # Sans saisie armée, `ops` ignore tout : les jobs partiraient dans le
    # vide et l'écran annoncerait un succès qui n'a pas eu lieu.
    doc_celcat = charger_celcat()
    if not doc_celcat.get("saisie_active"):
        raise HTTPException(
            409,
            "La saisie Celcat est désarmée : les corrections ne partiraient pas. "
            "Activez l’écriture, puis relancez.",
        )
    # LE WORKER AUSSI DOIT TOURNER. Seul `saisie_active` était vérifié : le
    # worker en pause, les jobs s'empilaient et le message promettait quand
    # même une poussée « en moins d'une minute ». Rien ne partait, jamais, et
    # l'écran affirmait le contraire — de quoi recliquer indéfiniment (retour
    # utilisateur du 16/09/2026). La file, elle, n'est pas touchée : elle
    # repartira telle quelle à la reprise.
    if doc_celcat.get("worker_actif", True) is False:
        raise HTTPException(
            409,
            "Le worker Celcat est en pause : les corrections attendraient sans "
            "jamais partir. Relancez-le depuis les réglages, puis réessayez.",
        )

    compte, hors, epargnees, deja, abandonnes = _enfiler_ecarts_semaine(
        semaine, supprimer=supprimer
    )
    total = sum(compte.values())
    total_deja = sum(deja.values())

    # Suivi SERVEUR de cette correction, pour que l'écran la RETROUVE en
    # revenant sur l'onglet au lieu de reproposer « Corriger » (retour
    # utilisateur du 25/09/2026). Rien à suivre si rien n'est resté en file —
    # ni nouveau ni déjà présent.
    if total + total_deja > 0:
        from cal_iut.celcat.correction_en_cours import enregistrer as suivre_correction

        utilisateur = getattr(getattr(request.state, "user", None), "email", "") or ""
        suivre_correction(semaine, par=utilisateur, total=total + total_deja)

    # Ce qui a été ÉPARGNÉ se dit, sinon « aucune suppression à faire » et
    # « des suppressions volontairement laissées » se lisent pareil.
    reste = (
        f" {epargnees} suppression(s) laissée(s) de côté."
        if epargnees
        else ""
    )
    # Ce qui attendait DÉJÀ se dit aussi. C'est la réponse à « j'ai cliqué
    # trois fois et rien ne bouge » : les corrections étaient parties du
    # premier coup, et les reclics n'ajoutaient rien.
    en_panne = [a for a in abandonnes if str(a.get("raison") or "").startswith("en_file_")]
    attendent = total_deja - len(en_panne)
    encore = (
        f" {attendent} attendai(en)t déjà d'être poussée(s)."
        if attendent > 0
        else ""
    )
    if en_panne:
        encore += (
            f" {len(en_panne)} déjà en file mais qui ne partent pas : "
            + " ; ".join(dict.fromkeys(str(a.get("explication") or "") for a in en_panne))
            + "."
        )
    # Et ce qu'on n'a PAS su traduire, plutôt qu'un écart de compteurs
    # inexpliqué entre le tableau et le message.
    bloques = [
        a for a in abandonnes
        if a.get("raison") != "suppression_epargnee"
        and not str(a.get("raison") or "").startswith("en_file_")
    ]
    impossible = (
        f" {len(bloques)} écart(s) n'ont pas pu être traduits : "
        + " ; ".join(dict.fromkeys(str(a.get("explication") or "") for a in bloques))
        if bloques
        else ""
    )
    return CelcatCorrigerResponse(
        modifications=compte["update"], creations=compte["create"],
        suppressions=compte["delete"], total=total, hors_celcat=hors,
        suppressions_ignorees=epargnees,
        deja_en_file=total_deja, abandonnes=abandonnes,
        message=(
            f"{total} correction(s) mises en file — le worker les pousse à son "
            f"prochain passage (moins d’une minute).{encore}{reste}{impossible}"
            if total
            else f"Rien de nouveau à mettre en file.{encore}{reste}{impossible}"
        ),
    )


@app.post(
    "/celcat/file/resynchroniser",
    response_model=CelcatResyncResponse,
    dependencies=[Depends(accounts.require_role("admin"))],
)
def celcat_file_resynchroniser(
    semaines: str = "", supprimer: bool = True
) -> CelcatResyncResponse:
    """Repart de la comparaison : jette ce qui attend, ré-enfile ce qui diverge.

    Demande utilisateur 08/09/2026 : « c'est possible de virer tout ce qui
    n'est pas nécessaire et repartir uniquement de la comparaison », « on
    veut uniquement modifier ce qui ne va pas ».

    La file contenait 491 jobs dont 409 créations, alors que la comparaison
    des mêmes semaines dit : 250 identiques (rien à faire), 21 écarts, 60
    absentes, 24 en trop — soit 105 jobs utiles. Les ~350 créations
    superflues visaient des cours que Celcat possède déjà, faute d'en
    connaître l'`event_id` : au mieux elles échouent, au pire elles posent un
    doublon.

    PORTÉE LIMITÉE aux semaines demandées. Vider la file entière perdrait un
    déplacement de séance demandé sur une semaine qu'on ne reconstruit pas —
    invisible pour celui qui l'avait demandé.
    """
    from cal_iut.celcat.etat import charger as charger_celcat
    from cal_iut.celcat.file_attente import retirer_semaines
    from cal_iut.celcat.instantane import lire

    # Sans relevé, toutes les séances paraissent absentes : resynchroniser
    # créerait alors un doublon de tout le planning. Même garde-fou que
    # « Corriger », pour la même raison.
    # Même exigence que « Corriger », et pour une raison plus forte encore :
    # la resynchronisation reconstruit la file ENTIÈRE depuis ce relevé.
    _exiger_releve_exploitable(lire())
    if not charger_celcat().get("saisie_active"):
        raise HTTPException(
            409,
            "La saisie Celcat est désarmée : les corrections ne partiraient pas. "
            "Activez l’écriture, puis relancez.",
        )

    demandees: list[int] = []
    for morceau in str(semaines or "").split(","):
        texte = morceau.strip()
        if not texte:
            continue
        try:
            demandees.append(int(texte))
        except ValueError:
            raise HTTPException(400, f"semaine illisible : « {texte} »") from None
    if not demandees:
        # Par défaut, le périmètre que l'établissement a validé — c'est
        # exactement celui que `executer_job_nuit` a rempli à l'aveugle.
        # Pastilles 1..30 -> indices, comme dans `executer_job_nuit` : ce
        # qui suit compare à `placement.week`, qui est un indice 0-basé.
        demandees = sorted(
            {int(s) - 1 for s in (charger_celcat().get("semaines_validees") or [])}
        )
    if not demandees:
        raise HTTPException(409, "Aucune semaine validée : rien à resynchroniser.")

    retires = retirer_semaines(set(demandees))
    compte = {"update": 0, "create": 0, "delete": 0}
    hors = 0
    epargnees = 0
    deja_total = 0
    abandonnes: list[dict] = []
    for semaine in demandees:
        partiel, hors_semaine, sans_suppr, deja, perdus = _enfiler_ecarts_semaine(
            semaine, supprimer=supprimer
        )
        for cle, valeur in partiel.items():
            compte[cle] += valeur
        hors += hors_semaine
        epargnees += sans_suppr
        deja_total += sum(deja.values())
        abandonnes.extend(perdus)

    total = sum(compte.values())
    reste = f" {epargnees} suppression(s) laissée(s) de côté." if epargnees else ""
    return CelcatResyncResponse(
        semaines=demandees,
        retires=retires,
        modifications=compte["update"],
        creations=compte["create"],
        suppressions=compte["delete"],
        suppressions_ignorees=epargnees,
        total=total,
        hors_celcat=hors,
        deja_en_file=deja_total,
        abandonnes=abandonnes,
        message=(
            f"{retires} job(s) retiré(s), {total} reconstruit(s) depuis la comparaison "
            f"({compte['update']} modification(s), {compte['create']} création(s), "
            f"{compte['delete']} suppression(s)).{reste}"
        ),
    )


def _exiger_releve_exploitable(releve: object) -> None:
    """Refuse d'agir sur un relevé absent, vide ou périmé.

    Les trois disent la même chose — « je ne sais pas ce que Celcat contient
    en ce moment » — et conduisent au même désastre : toutes les séances
    paraissent absentes, donc on créerait un doublon du planning entier, et
    on supprimerait des évènements d'après un état révolu.

    Le cas PÉRIMÉ est le plus traître des trois, parce que `releve_le` est
    renseigné : le relevé a l'air valide. Signalé le 08/09/2026 par la
    vérification du geste « Corriger », alors que Celcat passait de 1484 à
    1470 évènements en une heure sous l'effet d'une saisie manuelle.
    """
    if getattr(releve, "releve_le", None) is None or not getattr(releve, "evenements", None):
        raise HTTPException(
            409,
            "Aucun relevé Celcat exploitable : rien à comparer, donc rien à corriger. "
            "Utilisez « Rafraîchir » d'abord.",
        )
    if getattr(releve, "perime", False):
        raise HTTPException(
            409,
            "Relevé Celcat périmé : corriger d'après une photo dépassée pousserait "
            "des modifications contre un Celcat qui a changé, et supprimerait des "
            "évènements qui n'existent plus tels quels. Rafraîchissez d'abord.",
        )


def _enfiler_ecarts_semaine(
    semaine: int, *, supprimer: bool = True
) -> tuple[dict[str, int], int, int, dict[str, int], list[dict]]:
    """Enfile ce qui DIVERGE réellement sur une semaine, et rien d'autre.

    La comparaison est la source unique : ce qui concorde n'engendre aucun
    job, quelle que soit l'origine de la concordance. C'est ce qui manquait à
    `executer_job_nuit`, qui enfilait une création par séance dont le journal
    ignorait l'`event_id` — 409 créations pour 60 séances réellement
    absentes (constaté le 08/09/2026), les autres visant des cours que Celcat
    possède déjà.

    Un écart devient une MODIFICATION portant l'`event_id` relevé, jamais une
    création : créer poserait un doublon à côté de l'évènement existant, et
    `creer_manquants` n'a aucun garde-fou pour l'empêcher.

    `supprimer=False` pousse les modifications et les créations sans toucher
    aux « en trop ». Un écart et une absence sont auto-limitants — si
    quelqu'un a déjà corrigé dans Celcat, la comparaison rend « identique » et
    rien ne part. Une suppression, non : un évènement peut ressortir « en
    trop » parce qu'il fait double emploi, ou parce que notre rapprochement
    l'a raté, et les deux sont indiscernables. Le 08/09/2026, quatre des neuf
    « en trop » de la semaine 1 portaient des `event_id` très récents, sur les
    matières mêmes qu'un collègue corrigeait à la main : les supprimer aurait
    défait son travail, sans retour possible.

    LA TRADUCTION EST CELLE DE `planification.jobs_depuis_lignes`, et non plus
    une copie écrite ici. Cette copie existait depuis l'origine, alors même
    que la docstring de `planification.py` dit pourquoi ce module a été
    créé : « la dupliquer aurait garanti qu'elle diverge : c'est déjà arrivé
    le 08/09/2026 ». Le bouton et le worker pouvaient donc déjà ne pas voir le
    même monde. Un seul chemin de décision, désormais.

    REND AUSSI ce qui était DÉJÀ en file, et ce qui a été abandonné avec sa
    raison. `enfiler` déduplique en silence : compter les intentions faisait
    annoncer « 12 corrections mises en file » quand aucun job n'avait bougé —
    et c'est ce compte rendu faux qui poussait à recliquer.
    """
    from cal_iut.celcat.file_attente import enfiler, est_bloque, obtenir
    from cal_iut.celcat.planification import jobs_depuis_lignes

    state = get_state()
    comparaison = celcat_comparaison(semaine)
    from cal_iut.celcat import logs as journal_celcat

    # Dernier refus journalisé par séance (le worker ne le range pas sur le
    # job, hors « droits insuffisants ») ; une réussite postérieure l'efface.
    dernier_refus: dict[str, str] = {}
    for ligne_journal in journal_celcat.tous():
        sid_j = str(ligne_journal.get("session_id") or "")
        if ligne_journal.get("kind") in ("blocked", "echec"):
            dernier_refus[sid_j] = str(ligne_journal.get("motif") or "")
        elif ligne_journal.get("kind") == "created":
            dernier_refus.pop(sid_j, None)
    cours_par_seance = {
        str(l.get("session_id") or ""): str(l.get("course_code") or "")
        for l in comparaison.lignes
    }
    compte = {"update": 0, "create": 0, "delete": 0}
    deja = {"update": 0, "create": 0, "delete": 0}
    abandonnes: list[dict] = []
    hors = sum(1 for l in comparaison.lignes if l.get("statut") == "hors_celcat")

    for job in jobs_depuis_lignes(
        comparaison.lignes,
        semaine=semaine,
        group_id_pour_nom=lambda nom: _groupe_id_depuis_nom(state, nom),
        avec_suppressions=supprimer,
        abandonnes=abandonnes,
    ):
        action = str(job.get("action") or "")
        if action not in compte:
            continue
        if enfiler(job):
            compte[action] += 1
        else:
            deja[action] += 1
            # « Déjà en file » ne veut pas dire « va partir » : un job mis en
            # quarantaine ou qui échoue à chaque passage reste en file, et
            # l'écran annonçait quand même « elles partent au prochain
            # passage » (WS101, 19/10/2026 : quatre séances « À créer » après
            # passage du robot). On dit POURQUOI il ne part pas.
            sid = str(job.get("session_id") or "")
            actuel = obtenir(job) or {}
            bloque = est_bloque(actuel)
            motif = str(actuel.get("dernier_motif") or "") or dernier_refus.get(sid, "")
            if bloque or motif:
                abandonnes.append({
                    "statut": "absente_celcat" if action == "create" else action,
                    "session_id": sid,
                    "course_code": cours_par_seance.get(sid, ""),
                    "event_id": job.get("event_id"),
                    "groupe": None,
                    "raison": "en_file_bloquee" if bloque else "en_file_en_echec",
                    "explication": (
                        f"en file mais bloquée, le robot ne la retente plus : {motif}"
                        if bloque
                        else f"en file, mais le robot l'a refusée au dernier passage : {motif}"
                    ),
                })

    epargnees = sum(1 for a in abandonnes if a.get("raison") == "suppression_epargnee")
    return compte, hors, epargnees, deja, abandonnes


def _groupe_id_depuis_nom(state: object, nom: str) -> int | None:
    """ID Celcat d'un groupe depuis son nom (« BUT MMI S1 CM »).

    Lu dans `data/config/celcat_groupes.yaml`, la même source que
    l'écriture : deviner un identifiant produirait une suppression sur le
    mauvais groupe, ou aucune.
    """
    from pathlib import Path

    import yaml

    chemin = Path(state.config_dir) / "celcat_groupes.yaml"
    if not nom or not chemin.exists():
        return None
    data = yaml.safe_load(chemin.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        return None
    try:
        return int(data[nom])
    except (KeyError, TypeError, ValueError):
        return None


@app.get(
    "/celcat/mappings",
    response_model=CelcatMappingsResponse,
    dependencies=[Depends(accounts.require_role("admin"))],
)
def celcat_mappings(semaine: int | None = None) -> CelcatMappingsResponse:
    """Les correspondances ajoutées depuis l'écran, et ce qui manque encore.

    `celcat.yaml` vit dans l'image Docker : ajouter une salle demandait un
    déploiement. Cette surcouche vit dans le volume partagé et prend effet au
    passage suivant du worker.

    `manquants` est le cœur de la réponse : les séances que le worker écarte
    faute de correspondance, avec leur motif. Sans elles, l'écran afficherait
    une table vide sans dire ce qu'il faut y mettre.

    `semaine` restreint à la semaine regardée (demande du 20/09/2026 : « il
    faut afficher les séances bloquées de la semaine uniquement »). Ce qui
    bloque ailleurs est COMPTÉ à part, jamais tu : trente blocages réduits à
    six sans un mot feraient croire que les autres se sont réglés.

    LE JOURNAL NE PORTE PAS LA SEMAINE — c'est la FILE qui la porte. On les
    joint donc par `session_id`, ce qui écarte du même coup les blocages dont
    le job a quitté la file : un motif résolu cessait sinon d'être vrai sans
    cesser d'être affiché.
    """
    from cal_iut.celcat import mappings
    from cal_iut.celcat.file_attente import lister as jobs_en_file
    from cal_iut.celcat.instantane import lire
    from cal_iut.celcat.logs import tous as tous_les_logs
    from cal_iut.celcat.nuit import SANS_PLACEMENT

    doc = mappings.charger()

    # LA SEMAINE D'UN BLOCAGE VIENT DU PLACEMENT, PAS DU JOB.
    #
    # Le job porte la semaine pour laquelle il a été enfilé. Si la séance a
    # depuis été déplacée — ou retirée du planning — cette semaine ne veut
    # plus rien dire, et le blocage se rangeait sous une semaine où la
    # comparaison ne mentionne rien. Signalé le 20/09/2026 : « pourquoi on
    # parle de 303 alors qu'il n'est pas dans les différences ? ».
    #
    # Une séance SANS placement n'appartient donc à aucune semaine : elle est
    # montrée à part, toujours, plutôt que rangée sous une semaine au hasard.
    en_file = {str(job.get("session_id") or "") for job in jobs_en_file()}
    semaine_du_placement: dict[str, int] = {}
    for placement in getattr(get_state(), "timetable", []) or []:
        sid = str(getattr(placement, "session_id", "") or "")
        sem = getattr(placement, "week", None)
        if sid and isinstance(sem, int):
            semaine_du_placement[sid] = sem

    def _entrees(famille: str) -> list[dict]:
        return [
            {"cle": cle, "valeur": str(e.get("valeur") or ""),
             "ajoute_le": e.get("ajoute_le"), "ajoute_par": str(e.get("ajoute_par") or "")}
            for cle, e in sorted(doc.get(famille, {}).items())
        ]

    # Les salles que Celcat contient RÉELLEMENT, prises sur le dernier relevé :
    # choisir dans une liste vraie évite d'inventer un nom que l'écriture
    # refusera ensuite silencieusement.
    salles_celcat = sorted(
        {
            nom
            for ev in lire().evenements
            for nom in ([ev.get("salle")] + list(ev.get("salles") or []))
            if isinstance(nom, str) and nom.strip()
        }
    )

    # Ce qui bloque, groupé par motif — la même information que le journal,
    # mais réduite à ce qu'une correspondance peut débloquer.
    manquants: dict[str, dict] = {}
    ailleurs = 0
    for ligne in tous_les_logs():
        if ligne.get("kind") != "blocked":
            continue
        sid = str(ligne.get("session_id") or "")
        if sid not in en_file:
            # Le job n'est plus en file : le blocage a été réglé, ou la
            # séance a été retirée. L'afficher encore serait un mensonge.
            continue
        motif = str(ligne.get("motif") or "")
        # Les lignes écrites avant le 20/09/2026 portent l'ancien libellé.
        # Les fondre dans le nouveau évite d'afficher deux fois le même
        # blocage sous deux formulations.
        if "inconnue de la maquette" in motif:
            motif = SANS_PLACEMENT
        famille = _famille_du_motif(motif)
        cle = _cle_du_motif(motif)
        # UNE CORRESPONDANCE EXISTE DÉJÀ POUR CETTE CLÉ : le blocage n'est
        # plus « à mapper », il attend seulement le prochain passage du
        # worker, qui le retentera de lui-même (`mappings.py`, `nuit.py`).
        # Le job reste « en_file » jusqu'à ce passage — sans ce garde-fou,
        # cliquer « mapper » enregistrait bien la correspondance mais
        # l'écran continuait d'afficher le même blocage, identique, comme si
        # le clic n'avait rien fait (Kyllian Bresson, 25/09/2026).
        if famille and cle and cle in doc.get(famille, {}):
            continue
        place = semaine_du_placement.get(sid.split("@", 1)[0])
        if semaine is not None and place is not None and place != semaine:
            ailleurs += 1
            continue
        entree = manquants.setdefault(
            motif,
            {"motif": motif, "seances": [], "tentatives": 0, "famille": famille,
             "cle": cle, "sans_semaine": True},
        )
        if sid and sid not in entree["seances"]:
            entree["seances"].append(sid)
        entree["tentatives"] += int(ligne.get("repetitions") or 1)
        # Un blocage n'est « hors semaine » que si AUCUNE de ses séances n'est
        # placée : une seule qui l'est suffit à le rattacher au calendrier.
        if place is not None:
            entree["sans_semaine"] = False

    from cal_iut.api.reference import codes_modules_releves

    return CelcatMappingsResponse(
        salles=_entrees("salles"),
        enseignants=_entrees("enseignants"),
        matieres=_entrees("matieres"),
        matieres_celcat=sorted(codes_modules_releves(Path(get_state().config_dir))),
        salles_celcat=salles_celcat,
        manquants=sorted(manquants.values(), key=lambda m: -m["tentatives"]),
        bloques_autres_semaines=ailleurs,
    )


# « salle « e-102 » sans équivalent Celcat » -> famille `salles`, clé `e-102`.
# Lu sur le motif plutôt que porté par le journal : le journal est écrit par
# le worker, et lui ajouter des champs obligerait les deux conteneurs à être
# déployés ensemble pour que l'écran fonctionne.
_MOTIF_SALLE = re.compile(r"salle\s+«\s*([^»]+?)\s*»")
_MOTIF_ENSEIGNANT = re.compile(r"enseignant\s+([A-Z]{2,4})\s+sans code")
# « module WR100BU sans code Celcat » (`mapping.py`) — 29/09/2026.
_MOTIF_MATIERE = re.compile(r"module\s+(\S+)\s+sans code Celcat")


def _famille_du_motif(motif: str) -> str:
    if _MOTIF_SALLE.search(motif):
        return "salles"
    if _MOTIF_ENSEIGNANT.search(motif):
        return "enseignants"
    if _MOTIF_MATIERE.search(motif):
        return "matieres"
    return ""


def _cle_du_motif(motif: str) -> str:
    for regle in (_MOTIF_SALLE, _MOTIF_ENSEIGNANT, _MOTIF_MATIERE):
        trouve = regle.search(motif)
        if trouve:
            return trouve.group(1).strip()
    return ""


@app.put(
    "/celcat/mappings",
    response_model=CelcatMappingsResponse,
    dependencies=[Depends(accounts.require_role("admin"))],
)
def celcat_mappings_definir(
    body: CelcatMappingRequest, request: Request, semaine: int | None = None
) -> CelcatMappingsResponse:
    """Ajoute ou corrige une correspondance, et la rend active tout de suite.

    Aucun redémarrage : `load_celcat_config` relit la surcouche à chaque
    appel, et le worker la relit à son passage suivant. Les séances bloquées
    sur cette clé repartent d'elles-mêmes — elles n'ont jamais quitté la file.
    """
    from cal_iut.api import codes_celcat

    utilisateur = getattr(getattr(request.state, "user", None), "email", "") or ""
    famille = _FAMILLE_CODE.get(body.famille)
    if famille is None or not body.cle.strip():
        raise HTTPException(400, f"famille inconnue : « {body.famille} »")
    # La même fonction que l'onglet « Codes Celcat » et « Données à
    # compléter » (`api/codes_celcat.py`) : même format par famille, même
    # refus d'un code déjà pris, même trace — quel que soit l'écran.
    with verrou_planning:
        codes_celcat.definir_code(get_state(), famille, body.cle, body.valeur, par=utilisateur)
    revision.incrementer(f"codes-celcat:{famille}:{body.cle}")
    return celcat_mappings(semaine)


@app.delete(
    "/celcat/mappings",
    response_model=CelcatMappingsResponse,
    dependencies=[Depends(accounts.require_role("admin"))],
)
def celcat_mappings_oublier(
    famille: str, cle: str, request: Request, semaine: int | None = None
) -> CelcatMappingsResponse:
    from cal_iut.api import codes_celcat

    utilisateur = getattr(getattr(request.state, "user", None), "email", "") or ""
    famille_code = _FAMILLE_CODE.get(famille)
    if famille_code is None:
        raise HTTPException(400, f"famille inconnue : « {famille} »")
    try:
        with verrou_planning:
            codes_celcat.effacer_code(get_state(), famille_code, cle, par=utilisateur)
    except HTTPException as exc:
        # Rien à retirer : même réponse qu'avant, la liste telle qu'elle est.
        if exc.status_code != 404:
            raise
    else:
        revision.incrementer(f"codes-celcat:{famille_code}:{cle}")
    return celcat_mappings(semaine)


# Famille des correspondances de l'écran Celcat -> famille de l'onglet
# « Codes Celcat » (`api/codes_celcat.py`).
_FAMILLE_CODE = {"salles": "salles", "enseignants": "enseignants", "matieres": "cours"}


@app.get(
    "/celcat/file",
    response_model=CelcatFileResponse,
    dependencies=[Depends(accounts.require_role("admin"))],
)
def celcat_file() -> CelcatFileResponse:
    """Ce qui attend d'être poussé, et ce que le worker a fait en dernier.

    Répond au manque signalé le 08/09/2026 : après « 38 corrections mises en
    file », plus rien ne disait où ça en était. L'information existait dans
    `docker compose logs celcat-nuit`, c'est-à-dire nulle part pour qui
    utilise l'application.
    """
    import collections

    from cal_iut.celcat.drainage import dernier
    from cal_iut.celcat.file_attente import lister

    jobs = lister()
    bilan = dernier()
    return CelcatFileResponse(
        en_attente=len(jobs),
        par_action=dict(collections.Counter(str(j.get("action") or "?") for j in jobs)),
        passe_le=bilan.passe_le,
        age_secondes=bilan.age_secondes,
        reussis=bilan.reussis,
        echecs=bilan.echecs,
        ignores=bilan.ignores,
        differes=bilan.differes,
        resume=bilan.resume,
    )


@app.get("/celcat/extras", dependencies=[Depends(accounts.require_role("admin"))])
def celcat_extras(statut: str | None = None) -> dict[str, object]:
    from cal_iut.celcat.extras import lister

    return {"extras": lister(statut)}


@app.post("/celcat/extras/{extra_id}/ignorer", dependencies=[Depends(accounts.require_role("admin"))])
def celcat_extra_ignorer(extra_id: str) -> dict[str, str]:
    from cal_iut.celcat.etat import charger, sauver, verrou
    from cal_iut.celcat.extras import enregistrer, trouver

    extra = trouver(extra_id)
    if extra is None:
        extra = {"id": extra_id}
    extra["statut"] = "ignore"
    enregistrer(extra)
    with verrou():
        doc = charger()
        ignores = dict(doc.get("ignores") or {})
        ignores[extra_id] = True
        if extra.get("event_id") is not None:
            ignores[str(extra["event_id"])] = True
        doc["ignores"] = ignores
        sauver(doc)
    return {"statut": "ignore"}


@app.post(
    "/celcat/extras/{extra_id}/ajouter",
    response_model=CelcatExtraActionResponse,
    dependencies=[Depends(accounts.require_role("admin"))],
)
def celcat_extra_ajouter(extra_id: str) -> CelcatExtraActionResponse:
    from cal_iut.celcat.extras import enregistrer, trouver
    from cal_iut.celcat.mapping import SLOT_TIMES, load_celcat_config

    extra = trouver(extra_id)
    if extra is None:
        raise HTTPException(404, f"Extra {extra_id} introuvable")

    state = get_state()
    code = str(extra.get("course_code") or "").strip()
    cfg = load_celcat_config(state.config_dir)
    if not cfg.modules.get(code.upper()):
        raise HTTPException(409, f"{code} sans code Celcat")

    manques: list[str] = []
    jour_brut = extra.get("jour")
    try:
        jour = int(jour_brut) if jour_brut is not None else None
    except (TypeError, ValueError):
        jour = None
    if jour is None:
        manques.append("jour")
    heure = str(extra.get("heure_debut") or "").strip()
    if not heure:
        manques.append("heure_debut")
    try:
        week = int(extra["semaine"]) if extra.get("semaine") is not None else None
    except (TypeError, ValueError):
        week = None
    if week is None:
        manques.append("semaine")
    group_ids = extra.get("group_ids")
    if not isinstance(group_ids, list) or not group_ids:
        manques.append("group_ids")
    teacher_codes = extra.get("teacher_codes")
    if not isinstance(teacher_codes, list) or not teacher_codes:
        manques.append("teacher_codes")
    if manques:
        raise HTTPException(
            409,
            f"Extra {extra_id} incomplet ({', '.join(manques)}) — rien n'a été inventé.",
        )

    day = jour - 1 if jour >= 1 else 0
    day = max(0, min(4, day))
    slot = 0
    for i, (debut, _fin) in enumerate(SLOT_TIMES):
        if debut == heure:
            slot = i
            break
    session_type = str(extra.get("session_type") or "TD")

    placement = creer_seance_personnalisee(
        CreerSeanceRequest(
            course_code=code,
            session_type=session_type,
            group_ids=[str(g) for g in group_ids],
            teacher_codes=[str(t) for t in teacher_codes],
            week=week,
            day=day,
            slot=slot,
            force=False,
        )
    )
    extra["statut"] = "ajoute"
    extra["session_id"] = placement.session_id
    enregistrer(extra)
    return CelcatExtraActionResponse(statut="ajoute", session_id=placement.session_id)


@app.get(
    "/celcat/comparaison/en-cours",
    response_model=CelcatCorrectionEnCoursResponse,
    dependencies=[Depends(accounts.require_role("admin"))],
)
def celcat_comparaison_en_cours(semaine: int = 0) -> CelcatCorrectionEnCoursResponse:
    """Une correction envoyée pour cette semaine est-elle encore en vol ?

    Répond au retour utilisateur du 25/09/2026 : quitter l'onglet Celcat puis
    y revenir remettait « Corriger » en avant comme si rien n'était parti,
    pendant que le worker n'était pas encore repassé. L'écran lit CET état au
    montage pour reprendre l'attente au lieu de la reproposer — cf.
    `useBoucleCelcat.ts` côté front et `celcat/correction_en_cours.py` côté
    serveur, qui porte le détail du calcul.
    """
    from cal_iut.celcat.correction_en_cours import lire as lire_correction_en_cours

    etat = lire_correction_en_cours(semaine)
    return CelcatCorrectionEnCoursResponse(
        semaine=etat.semaine, etat=etat.etat, mise_en_file_le=etat.mise_en_file_le,
        par=etat.par, total=etat.total, message=etat.message,
    )


@app.delete(
    "/celcat/comparaison/en-cours",
    response_model=CelcatCorrectionEnCoursResponse,
    dependencies=[Depends(accounts.require_role("admin"))],
)
def celcat_comparaison_en_cours_effacer(semaine: int = 0) -> CelcatCorrectionEnCoursResponse:
    """Efface le suivi d'une correction — geste manuel de secours seulement :
    `celcat_comparaison_en_cours` l'efface déjà tout seul une fois le travail
    fini ou périmé. Ne touche JAMAIS la file d'attente elle-même — un job
    resté en échec doit pouvoir se retenter, suivi ou non."""
    from cal_iut.celcat.correction_en_cours import effacer as effacer_correction_en_cours
    from cal_iut.celcat.correction_en_cours import lire as lire_correction_en_cours

    effacer_correction_en_cours(semaine)
    etat = lire_correction_en_cours(semaine)
    return CelcatCorrectionEnCoursResponse(
        semaine=etat.semaine, etat=etat.etat, mise_en_file_le=etat.mise_en_file_le,
        par=etat.par, total=etat.total, message=etat.message,
    )


@app.get("/corrections")
def list_corrections() -> list[dict[str, object]]:
    state = get_state()
    repo = get_repo()
    db_rows = repo.list_corrections(state.current_run_id)
    if db_rows:
        return [
            {
                "id": r.id,
                "session_id": r.session_id,
                "course_code": r.course_code,
                "proposed": {"week": r.proposed_week, "day": r.proposed_day, "slot": r.proposed_slot},
                "manual": {"week": r.manual_week, "day": r.manual_day, "slot": r.manual_slot},
                "locked": r.locked,
                "forced": r.forced,
            }
            for r in db_rows
        ]
    return state.corrections


# ==========================================================================
# Placement manuel des séances que le solveur n'a pas su placer
# ==========================================================================
#
# Pourquoi ces routes existent (26/08/2026). Le solveur place ~96,5 % des
# séances ; les quelques dizaines restantes butent sur des combinaisons
# PROUVÉES infaisables par l'étage 3 (cf. `decomposed._cuts_from_failed_weeks`)
# — pas sur un manque de temps de calcul ni de capacité. Jusqu'ici elles
# disparaissaient purement et simplement : le planning avait l'air complet
# alors qu'il manquait des heures, et rien dans l'interface ne les mentionnait.
#
# Décision de l'utilisateur : accepter ce reliquat et le placer à la main, à
# condition que l'interface le permette. C'est à quoi servent ces routes —
# inventorier ce qui manque, proposer des créneaux réellement libres, et poser
# la séance en passant par EXACTEMENT les mêmes contrôles que le
# glisser-déposer (`move_session`), pour qu'un placement manuel ne puisse
# jamais introduire ce que le solveur s'interdit.


_LIBELLES_DUREE = {1: "1h30", 2: "3h", 3: "4h30", 4: "6h"}


def _noms_enseignants(state: object) -> dict[str, str]:
    """code -> « Prénom NOM », pour ne jamais afficher un trigramme seul.

    ALO, FME, BTO... ne parlent qu'aux initiés ; la personne qui reprendra ce
    travail l'an prochain doit pouvoir lire l'écran sans glossaire.
    """
    noms: dict[str, str] = {}
    for course in getattr(state, "courses", []) or []:
        candidats = [getattr(course, "lead", None)]
        candidats += [b.teacher for b in (getattr(course, "profs", None) or [])]
        for t in candidats:
            if t is not None and getattr(t, "code", None) and t.code not in noms:
                noms[t.code] = f"{t.prenom} {t.nom}".strip()
    # Noms corrigés dans l'appli (nom complet, puis prénom / nom séparés,
    # 01/10/2026) : les flux .ics affichent le même nom que l'écran.
    from cal_iut.ingestion import identite_enseignants, surcharges_reference

    for code, nom in surcharges_reference.valeurs("enseignants", "nom").items():
        if code in noms:
            noms[code] = nom
    return identite_enseignants.appliquer(noms)[0]


def _raison_non_placee(state: object, session: object, allowed_weeks: set[int], n_semaines: int) -> str:
    """Ce qui rend cette séance difficile, en une phrase.

    Un inventaire qui dit seulement « 85 séances manquantes » n'aide personne à
    les placer. On donne le motif le plus probable, annoncé comme tel : CP-SAT
    ne rend aucune justification d'infaisabilité, tout ce qui serait présenté
    comme une certitude serait inventé.

    Une fenêtre d'ordre pédagogique très étroite (1-2 semaines valides sur un
    horizon bien plus long) passe maintenant AVANT le motif "disponibilités
    enseignant" — trouvé le 28/08/2026 sur WR106-S1-CM-1 (retour utilisateur) :
    ce message accusait à tort la dispo de MRI (dont il existait bien UNE
    entrée quelque part dans `state.teacher_availability`, sans rapport avec
    ce blocage précis) alors que la vraie cause était deux TP voisins placés
    une semaine "en avance" par rapport à leurs pairs, réduisant la fenêtre
    pédagogiquement valide à une seule semaine déjà saturée pour le groupe.
    """
    motifs: list[str] = []
    duree = session.duration_slots or 1
    if duree >= 2:
        motifs.append(f"bloc de {_LIBELLES_DUREE.get(duree, '?')} d'affilée à caser")
    if len(session.teacher_codes or []) > 1:
        motifs.append("plusieurs enseignants à réunir sur le même créneau")
    fenetre_etroite = 0 < len(allowed_weeks) <= 2 < n_semaines
    if fenetre_etroite:
        libelle_fenetre = "une seule semaine" if len(allowed_weeks) == 1 else "deux semaines"
        motifs.insert(
            0,
            f"ordre pédagogique très contraint par des séances voisines (fenêtre réduite à "
            f"{libelle_fenetre}) — un placement manuel avec « Forcer » peut débloquer, si "
            "le contenu le permet",
        )
    else:
        for code in session.teacher_codes or []:
            if any(a.teacher_code == code for a in (state.teacher_availability or [])):
                motifs.append(f"disponibilités restreintes déclarées pour {code}")
                break
    if not motifs:
        motifs.append("semaine saturée pour ce groupe ou cet enseignant")
    return "Probablement : " + ", ".join(motifs) + "."


def _date_iso(state: object, semestre: str, week: int, day: int) -> str:
    from datetime import timedelta

    index = semester_week_offset(state.calendar, semestre) + week
    if 0 <= index < len(state.calendar.teaching_mondays):
        return (state.calendar.teaching_mondays[index] + timedelta(days=day)).isoformat()
    return ""


def _sessions_manquantes(state: object) -> list[tuple[object, set[int], bool, object | None]]:
    """`[(session, semaines_possibles, placée_provisoirement, placement_actuel)]`
    pour toute séance absente du planning (ou placée en forçant l'ordre
    pédagogique, pas encore validée) — le CŒUR de `/placements/manquantes`,
    extrait ici pour être réutilisé par `_celcat_etat_public` (semaines
    complètes) sans dupliquer le filtre SAE/le calcul de bornes.

    Exclut les SAE (WS*) jamais placées par le solveur (`is_unplaced_sae`) :
    retour utilisateur 04/09/2026, verbatim « toutes les séance de sae ws se
    retrouve dans a placer, il faut les retirer » — inverse le choix du
    03/09/2026 (`test_should_list_unplaced_ws_sae_in_manquantes`, qui les
    voulait ICI justement) : les lister dans « À placer » les rendait certes
    manuellement plaçables, mais noyait la liste sous des dizaines d'entrées
    SAE qui ne sont d'ailleurs pas vraiment « manquantes » au même sens
    qu'une TD/CM classique. `POST /placements/personnalisees` (« + Nouvelle
    séance ») reste le chemin dédié pour en créer une — même filet
    `is_unplaced_sae` côté SAE-day-block (`_hard_constraint_context`), donc
    toujours plaçable sur son propre jour de SAE, juste plus via cette
    liste-ci."""
    places = {p.session_id for p in state.timetable}
    placement_by_id = {p.session_id: p for p in state.timetable}
    en_attente = forced_pending.all_pending()

    from cal_iut.solver.decomposed import _build_sequence_neighbors, _movable_bounds

    voisins = _build_sequence_neighbors(state.sessions, state.groups)
    semaine_par_seance = {p.session_id: p.week for p in state.timetable}
    n_semaines = max((p.week for p in state.timetable), default=-1) + 1

    resultat: list[tuple[object, set[int], bool, object | None]] = []
    for session in state.sessions:
        if getattr(session, "is_unplaced_sae", False):
            continue
        provisoire = session.id in en_attente
        if session.id in places and not provisoire:
            continue
        lo, hi = _movable_bounds(session.id, voisins, semaine_par_seance, n_semaines)
        semaines_ok = set(range(lo, hi + 1))
        actuel = placement_by_id.get(session.id) if provisoire else None
        resultat.append((session, semaines_ok, provisoire, actuel))
    return resultat


@app.get("/placements/manquantes", response_model=SeancesAPlacerResponse)
def seances_manquantes() -> SeancesAPlacerResponse:
    """Inventaire des séances absentes du planning.

    Calculé par DIFFÉRENCE — séances à placer moins séances placées — plutôt
    que lu dans un champ du solveur : l'inventaire reste ainsi juste même si
    une séance disparaît par un autre chemin (reprise d'un run partiel,
    régénération de semaine interrompue, correction manuelle).
    """
    state = get_state()
    noms = _noms_enseignants(state)
    libelle_groupe = {g.id: g.label for g in state.groups}

    # Les bornes d'ordre pédagogique sont calculées ICI, une fois pour toutes
    # (`_sessions_manquantes`), au lieu de passer par `_hard_constraint_context`
    # séance par séance : celui-ci relit le planning officiel sur disque et
    # reparcourt les 3101 séances à chaque appel. Mesuré sur un run très
    # incomplet (795 séances manquantes) : 13,6 s pour dresser l'inventaire,
    # contre une fraction de seconde ici. Le résultat est identique —
    # `allowed_weeks` n'y vient que de `_movable_bounds`. Exclut aussi les SAE
    # non planifiées par le solveur (préfixe "WS", sauf `solver_scheduled_sae`,
    # ex. WSA501D) — même filtre que l'audit (`resultat.seances_non_placees`)
    # et `scripts/solve_until_ok.py::score_run`. Bug réel trouvé le 27/08/2026
    # (retour utilisateur : « j'ai 1121 à placer pas 426 ») : cet inventaire —
    # l'onglet « À placer » réel de l'appli — comptait encore les 695 séances
    # SAE dont la semaine vient du calendrier réel, jamais du solveur, jamais
    # censées être placées à la main.
    n_semaines = max((p.week for p in state.timetable), default=-1) + 1

    manquantes: list[SeanceAPlacerResponse] = []
    par_parcours: dict[str, int] = {}
    for session, semaines_ok, provisoire, actuel in _sessions_manquantes(state):
        par_parcours[session.parcours] = par_parcours.get(session.parcours, 0) + 1
        manquantes.append(SeanceAPlacerResponse(
            session_id=session.id,
            course_code=session.course_code,
            course_name=session.course_name,
            session_type=str(getattr(session.session_type, "value", session.session_type)),
            semestre=session.semestre,
            parcours=session.parcours,
            annee=session.annee,
            duration_slots=session.duration_slots or 1,
            duree_libelle=_LIBELLES_DUREE.get(session.duration_slots or 1, "?"),
            group_ids=list(session.group_ids or []),
            groupes_libelles=[libelle_groupe.get(g, g) for g in (session.group_ids or [])],
            teacher_codes=list(session.teacher_codes or []),
            enseignants_libelles=[noms.get(c, c) for c in (session.teacher_codes or [])],
            sequence_order=session.sequence_order,
            semaines_possibles=sorted(semaines_ok),
            raison=_raison_non_placee(state, session, semaines_ok, n_semaines),
            placee_provisoirement=provisoire,
            semaine_actuelle=actuel.week if actuel else None,
            jour_actuel=actuel.day if actuel else None,
            slot_actuel=actuel.slot if actuel else None,
        ))

    manquantes.sort(key=lambda m: (m.parcours, m.course_code, m.sequence_order or 0))
    total = len(state.sessions)
    n_provisoires = sum(1 for m in manquantes if m.placee_provisoirement)
    n_reellement_manquantes = len(manquantes) - n_provisoires
    if not manquantes:
        resume = "Toutes les séances sont placées."
    elif n_reellement_manquantes == 0:
        resume = (
            f"Toutes les séances sont placées. {n_provisoires} en attente de validation "
            "(ordre pédagogique forcé) — à vérifier ci-dessous."
        )
    else:
        resume = (
            f"{n_reellement_manquantes} séance(s) sur {total} restent à placer à la main"
            + (f", + {n_provisoires} en attente de validation (ordre pédagogique forcé)" if n_provisoires else "")
            + ". Ouvrez-en une : l'application ne propose que des créneaux où aucune "
            "règle n'est violée."
        )
    return SeancesAPlacerResponse(
        total_a_placer=total,
        total_placees=len(state.timetable),
        manquantes=manquantes,
        par_parcours=par_parcours,
        resume=resume,
    )


@app.get("/placements/{session_id}/creneaux-libres", response_model=CreneauxLibresResponse)
def creneaux_libres(session_id: str, depuis_semaine: int = 0, maximum: int = 12) -> CreneauxLibresResponse:
    """Créneaux où cette séance PEUT réellement aller.

    Même moteur que les suggestions du glisser-déposer, mais balayant tout
    l'horizon plutôt que six semaines : une séance jamais placée n'a pas de
    position d'origine autour de laquelle chercher.
    """
    state = get_state()
    session = state.sessions_by_id.get(session_id)
    if session is None:
        raise HTTPException(404, f"Séance {session_id} inconnue")
    if _is_duo_synced(session, state.teacher_duos):
        return CreneauxLibresResponse(session_id=session_id, creneaux=[], note=_DUO_SYNC_NOTE)

    extra_blocked, extra_blocked_pedago, allowed_weeks = _hard_constraint_context(state, session)
    # Les candidats proposés ici évitent aussi `extra_blocked_pedago` : une
    # suggestion doit rester un créneau ne nécessitant AUCUN forçage, même
    # si l'ordre pédagogique est devenu force-able (28/08/2026, cf. note
    # ci-dessous pour le cas où ça laisse zéro candidat).
    brutes = suggest_alternative_slots(
        session_id, list(session.group_ids or []), list(session.teacher_codes or []),
        _as_placed(state.timetable), state.calendar, session.semestre,
        teacher_availability=occupations_externes.disponibilites_avec_externes(state, state.teacher_availability), room_id=None,
        search_from_week=depuis_semaine,
        max_weeks=len(state.calendar.teaching_mondays),
        max_suggestions=maximum, extra_blocked=extra_blocked | extra_blocked_pedago, allowed_weeks=allowed_weeks,
        sessions_by_id=state.sessions_by_id, groups=state.groups,
    )

    creneaux: list[CreneauLibreResponse] = []
    for suggestion in brutes:
        salle = _resolve_room(state, session, suggestion.week, suggestion.day, suggestion.slot, None)
        remarques: list[str] = []
        if salle is None:
            # Signalé, pas éliminé : une séance sans salle reste plaçable, et
            # la salle peut très bien s'arbitrer hors application.
            remarques.append("aucune salle libre trouvée à ce créneau")
        if suggestion.slot >= 5:
            remarques.append("dernier créneau de la journée (17h-18h30)")
        creneaux.append(CreneauLibreResponse(
            week=suggestion.week, day=suggestion.day, slot=suggestion.slot,
            label=suggestion.label,
            date=_date_iso(state, session.semestre, suggestion.week, suggestion.day),
            salle_label=getattr(salle, "label", None),
            remarques=remarques,
        ))

    note = None
    if not creneaux:
        # Un deuxième balayage, SANS exclure `extra_blocked_pedago`, dit si
        # l'ordre pédagogique est la seule chose qui manque — dans ce cas
        # (28/08/2026) un placement manuel avec `force: true` peut réussir
        # là où aucune suggestion "propre" n'existe.
        forcable = suggest_alternative_slots(
            session_id, list(session.group_ids or []), list(session.teacher_codes or []),
            _as_placed(state.timetable), state.calendar, session.semestre,
            teacher_availability=occupations_externes.disponibilites_avec_externes(state, state.teacher_availability), room_id=None,
            search_from_week=depuis_semaine,
            max_weeks=len(state.calendar.teaching_mondays),
            max_suggestions=1, extra_blocked=extra_blocked, allowed_weeks=None,
            sessions_by_id=state.sessions_by_id, groups=state.groups,
        )
        if forcable:
            note = (
                "Aucun créneau ne respecte l'ordre pédagogique pour cette séance, mais "
                "d'autres existent une fois l'ordre pédagogique ignoré : posez-la à la "
                "main sur une case libre et confirmez « Forcer le placement » — ça "
                "fonctionnera, en plaçant sciemment cette séance hors de l'ordre de "
                "contenu attendu."
            )
        else:
            note = (
                "Aucun créneau ne respecte toutes les règles pour cette séance, même en "
                "forçant l'ordre pédagogique. Deux pistes : régénérer une semaine entière "
                "(elle réarrange les autres cours pour faire de la place), ou assouplir "
                "une contrainte dans les fichiers de configuration."
            )
    return CreneauxLibresResponse(session_id=session_id, creneaux=creneaux, note=note)


@app.post("/placements/{session_id}/placer", response_model=PlacementResponse, dependencies=[Depends(accounts.require_role("edit"))])
@ecriture_planning
def placer_seance(session_id: str, body: MoveSessionRequest) -> PlacementResponse:
    """Pose au planning une séance qui n'y était pas.

    `PATCH /placements/{id}` ne sait que DÉPLACER : il commence par chercher la
    séance dans le planning et rend 404 si elle n'y est pas — précisément le cas
    de toutes les séances que le solveur a laissées de côté. D'où cette route
    jumelle, qui applique les MÊMES contrôles dans le MÊME ordre : règles
    institutionnelles d'abord (jamais contournables), conflits de ressources
    ensuite (contournables via `force`). Un placement manuel ne doit pas pouvoir
    introduire ce qu'un déplacement manuel interdit.
    """
    state = get_state()
    session = state.sessions_by_id.get(session_id)
    if session is None:
        raise HTTPException(404, f"Séance {session_id} inconnue")
    if any(p.session_id == session_id for p in state.timetable):
        raise HTTPException(
            409,
            "Cette séance est déjà au planning : utilisez le déplacement plutôt "
            "que le placement.",
        )

    # Même verrou que le déplacement, et même contournement par `force`
    # (cf. `_check_move_editable`) : poser une séance manquante dans la
    # semaine en cours doit rester possible quand on corrige à chaud.
    statut = week_status(state.calendar, session.semestre, body.week)
    verrou_semaine = (
        [] if statut == "future" or body.force else [f"Semaine {body.week + 1} non modifiable (statut : {statut})"]
    )
    # Aucune position SOURCE : la séance n'est pas encore au planning — seule
    # la destination peut être « Date passée » ici (item A, 22/09/2026).
    verrou_semaine += _dates_passees_motifs(state, session_id, None, None, body.week, body.day, force=body.force)
    if verrou_semaine:
        raise _refus_semaine_verrouillee(verrou_semaine)

    # `force` contourne la synchro duo depuis le 28/08/2026 (retour
    # utilisateur : « il faut que je puisse forcer ») et l'ordre pédagogique
    # depuis le même jour, plus tard (retour utilisateur : « on veut que si
    # on appuie sur forcer cela soit bon et que le placement se fasse »,
    # cf. `_pedagogical_order_violations` plus bas) — jusque-là jamais
    # contournables, au même titre que PAC/SAE (cf. commentaire dans
    # `move_session` ci-dessus). Contrairement au bloc institutionnel
    # ci-dessous (toujours non contournable), une synchro duo est une
    # optimisation de confort (garder deux moitiés de cours alignées), pas
    # une contrainte réglementaire — un humain qui force ici sait qu'il
    # désynchronise sciemment le binôme.
    if _is_duo_synced(session, state.teacher_duos) and not body.force:
        raise HTTPException(409, detail={
            "message": "Conflit", "hard_conflicts": [_DUO_SYNC_NOTE],
            "soft_warnings": [], "suggestions": [], "suggestions_note": _DUO_SYNC_NOTE,
        })

    # Institutionnel : jamais contournable. Ordre pédagogique + indisponibilité
    # enseignant : contournables via `force` depuis le 28/08 et le 03/09/2026
    # (cf. `_conflits_deplacement`) — calculés même si `force` est déjà vrai,
    # `forced_pending.sync_after_move` (plus bas, UNE FOIS le placement
    # réellement effectué) en a besoin pour savoir si CE placement doit
    # rester suivi.
    institutional, pedago = _conflits_deplacement(state, session, body.week, body.day, body.slot)
    if institutional:
        raise HTTPException(409, detail={
            "message": "Placement impossible",
            # `blocking_conflicts` est un sous-ensemble de `hard_conflicts`
            # (cf. schemas.ValidationResponse) : institutional y est donc
            # aussi.
            "hard_conflicts": institutional + pedago,
            # Non contournables, meme avec `force` : l'interface ne doit donc
            # pas proposer « Forcer » ici (cf. `ValidationResponse.
            # blocking_conflicts`, meme distinction).
            "blocking_conflicts": institutional,
            "soft_warnings": [], "suggestions": [], "suggestions_note": None,
        })
    if pedago and not body.force:
        raise HTTPException(409, detail={
            "message": "Conflit", "hard_conflicts": pedago,
            "soft_warnings": [], "suggestions": [], "suggestions_note": None,
        })

    if body.room_id:
        salle = next((r for r in state.rooms if r.id == body.room_id), None)
        if salle is None:
            # Un identifiant inconnu retombait sur `None`, donc sur un
            # placement SANS salle rendu en 200 : la séance atterrissait au
            # planning dépourvue de salle, et rien ne le signalait. Une
            # salle manquante ne se remarque qu'en rouvrant le planning —
            # donc trop tard (constaté le 08/09/2026).
            raise HTTPException(404, f"Salle « {body.room_id} » inconnue")
    else:
        salle = _resolve_room(state, session, body.week, body.day, body.slot, None, capacite_stricte=True)

    salle_id = getattr(salle, "id", None)
    validation = validate_move(
        session_id, body.week, body.day, body.slot, state.timetable,
        list(session.group_ids or []), list(session.teacher_codes or []),
        salle_id,
        sessions_by_id=state.sessions_by_id, groups=state.groups,
        conflicting_room_ids=build_manual_conflict_map(state.rooms).get(salle_id, set()) if salle_id else None,
        rooms=state.rooms,
    )
    _refuser_si_salle_externe_stricte(
        occupations_externes.appliquer_salle(state, session, salle_id, body.week, body.day, body.slot, validation)
    )
    validation.soft_warnings.extend(
        _avertissement_jeudi_fi_janvier(state, session, body.week, body.day, body.slot)
    )
    if not validation.valid and not body.force:
        raise HTTPException(409, detail={
            "message": "Conflit",
            "hard_conflicts": validation.hard_conflicts,
            "soft_warnings": validation.soft_warnings,
            "suggestions": [], "suggestions_note": None,
        })

    place = PlacedSessionWithRoom(
        session_id=session_id, week=body.week, day=body.day, slot=body.slot,
        course_code=session.course_code, group_ids=list(session.group_ids or []),
        teacher_codes=list(session.teacher_codes or []),
        room_id=getattr(salle, "id", None), room_label=getattr(salle, "label", None),
    )
    state.timetable.append(place)
    forced_pending.sync_after_move(session_id, body.week, body.day, body.slot, bool(pedago))

    if body.lock:
        session.locked = True
        session.locked_day = body.day
        session.locked_slot = body.slot
        session.metadata["locked_week"] = body.week

    state.corrections.append({
        "session_id": session_id,
        # Aucune position proposée : le solveur ne l'avait pas placée du tout.
        "proposed": None,
        "manual": {"week": body.week, "day": body.day, "slot": body.slot},
        "locked": body.lock,
        "forced": body.force,
    })

    if state.current_run_id:
        persiste = get_repo().update_current_placement(
            session_id, body.week, body.day, body.slot,
            getattr(salle, "id", None), getattr(salle, "label", None),
            body.lock, run_id=state.current_run_id, course_code=session.course_code,
        )
        if not persiste:
            # Ne jamais laisser croire qu'un placement est enregistré quand il
            # ne l'est pas : à l'écran il resterait visible jusqu'au prochain
            # redémarrage, puis disparaîtrait sans explication.
            state.timetable.remove(place)
            raise HTTPException(500, detail={
                "message": "Placement non enregistré : aucun run en base.",
                "quoi_faire": "Relancer une génération avant de modifier le planning.",
            })

    _notifier("placement", f"{place.course_code} posée {_ou(place)}")
    resultat = _to_placement(place, state.sessions_by_id)
    if salle_id is None:
        resultat.salle_message = _MSG_AUCUNE_SALLE
    _apres_ecriture_planning(session_id, "create")
    return resultat


def _enseignants_valides(state: object, codes: list[str]) -> list[str]:
    """Codes enseignants normalisés (espaces retirés, majuscules), tous
    connus — sinon 422 (audit 29/09/2026, P1-8).

    « Connus » = ceux que l'écran propose : enseignants de la maquette et des
    séances existantes, plus les enseignants déclarés (feuille officielle,
    `enseignements_supplementaires`), cf. `codes_enseignants_connus`. Avant,
    n'importe quelle chaîne était enregistrée telle quelle, y compris du HTML
    réinjecté ensuite dans la page `/legacy`."""
    from cal_iut.api.session_patch import codes_enseignants_connus

    normalises = [t.strip().upper() for t in codes if t.strip()]
    if not normalises:
        return normalises
    inconnus = sorted(set(normalises) - codes_enseignants_connus(state))
    if inconnus:
        raise HTTPException(
            422,
            f"Enseignant(s) inconnu(s) : {', '.join(inconnus)}. Choisissez un enseignant de la liste "
            "(maquette ou enseignants déclarés).",
        )
    return normalises


def _reference_cours(state: object, course_code: str, group_ids: list[str]) -> object:
    """Retrouve une matière déjà connue par son code — jamais n'en invente
    une. `group_ids` sert à choisir le bon `parcours` quand un même code
    couvre plusieurs parcours (rare, mais `Course` est fusionnée par
    parcours) : on prend celui du premier groupe demandé."""
    code = course_code.strip().upper()
    candidats = [c for c in state.courses if c.code.upper() == code]
    if not candidats:
        raise HTTPException(
            404,
            f"Aucune matière « {code} » connue — impossible d'y ajouter une séance "
            "(ce système ajoute une séance à une matière existante, il n'en crée pas).",
        )
    if len(candidats) == 1:
        return candidats[0]
    parcours_du_groupe = next(
        (g.parcours for g in state.groups if g.id == (group_ids[0] if group_ids else None)), None
    )
    return next((c for c in candidats if c.parcours == parcours_du_groupe), candidats[0])


def _id_seance_personnalisee(course_code: str, semestre: str, session_type: str, group_ids: list[str]) -> str:
    """Identifiant lisible et JAMAIS confondu avec une séance de maquette —
    `CUSTOM<n>` là où la maquette écrit un numéro de séquence nu
    (`WRA508C-S5-TD-11-...`) : les heuristiques d'ordre pédagogique qui
    lisent `-TD-(\\d+)-` ailleurs dans le code ne doivent jamais confondre
    une séance ajoutée à la main avec la Nième séance d'une progression
    qu'elle ne suit pas."""
    suffixe = "-".join(sorted(group_ids))
    base = f"{course_code}-{semestre}-{session_type}-CUSTOM"
    n = 1
    state = get_state()
    existants = set(state.sessions_by_id)
    while f"{base}{n}-{suffixe}" in existants:
        n += 1
    return f"{base}{n}-{suffixe}"


@app.post("/placements/personnalisees", response_model=PlacementResponse, dependencies=[Depends(accounts.require_role("edit"))])
@ecriture_planning
def creer_seance_personnalisee(body: CreerSeanceRequest) -> PlacementResponse:
    """Ajoute une séance à une matière existante et la place — retour
    utilisateur 31/08/2026 (cf. `CreerSeanceRequest`). Délègue entièrement
    à `placer_seance` pour le placement : mêmes contrôles institutionnels,
    même ordre pédagogique, même résolution de salle, même persistance —
    aucune règle dupliquée. Persiste la MÉTADONNÉE de la séance
    (`api/custom_sessions.py`) seulement après un placement réussi : une
    séance dont le placement échoue ne doit laisser AUCUNE trace, ni en
    mémoire ni sur disque.
    """
    state = get_state()
    try:
        type_seance = SessionType(body.session_type.strip().upper())
    except ValueError:
        raise HTTPException(400, f"Type de séance inconnu : {body.session_type!r} (CM, TD, TP ou PTUT).") from None

    inconnus = [g for g in body.group_ids if g not in {gr.id for gr in state.groups}]
    if inconnus:
        raise HTTPException(400, f"Groupe(s) inconnu(s) : {', '.join(inconnus)}")

    enseignants = _enseignants_valides(state, body.teacher_codes)
    reference = _reference_cours(state, body.course_code, body.group_ids)
    session_id = _id_seance_personnalisee(reference.code, reference.semestre, type_seance.value, body.group_ids)

    seance = SessionToPlace(
        id=session_id,
        course_code=reference.code,
        course_name=reference.name,
        semestre=reference.semestre,
        parcours=reference.parcours,
        annee=reference.annee,
        session_type=type_seance,
        group_ids=list(body.group_ids),
        teacher_codes=enseignants,
        duration_slots=body.duration_slots,
        is_eval=body.is_eval,
        metadata={"custom_session": True, "note": (body.note or "").strip()},
    )
    state.sessions.append(seance)
    state.sessions_by_id[session_id] = seance

    try:
        resultat = placer_seance(
            session_id,
            MoveSessionRequest(
                week=body.week, day=body.day, slot=body.slot,
                room_id=body.room_id, lock=False, force=body.force,
            ),
        )
    except HTTPException:
        # Rien ne doit rester d'une séance dont le placement échoue — ni en
        # mémoire, ni a fortiori sur disque (jamais tenté à ce stade).
        state.sessions.remove(seance)
        del state.sessions_by_id[session_id]
        raise

    custom_sessions.add_custom_session(seance)
    return resultat


def _code_evenement(libelle: str) -> str:
    """Slug lisible depuis un libellé libre — ex. « Conférence » ->
    « CONFERENCE ». Jamais vide : un libellé sans lettre/chiffre retombe sur
    « EVENEMENT » plutôt que de produire un `course_code` illisible."""
    import unicodedata

    sans_accents = unicodedata.normalize("NFKD", libelle).encode("ascii", "ignore").decode("ascii")
    code = "".join(c if c.isalnum() else "-" for c in sans_accents.strip().upper())
    code = "-".join(filter(None, code.split("-")))
    return code or "EVENEMENT"


# ── Évènement à horaire libre (retour Jules 23/09/2026, Kyllian Bresson :
# « m'ajouter une séance évènement [...] à 13h15 jusqu'à 14h [...] sans
# mettre d'enseignant ») ──
#
# Les six créneaux fixes (8h-9h30 ... 17h-18h30) ne couvrent pas 13h15-14h
# (pause méridienne). Décision de Jules : afficher un tel évènement à son
# horaire RÉEL (Vue Promo, ligne "pause"), mais le STOCKER quand même sur le
# créneau 3 (14h-15h30) — une position de stockage, jamais affichée telle
# quelle, qui laisse `state.timetable` homogène (chaque placement porte
# toujours `slot` dans 0..5) sans réécrire tout le modèle de données pour un
# seul cas.
_MINUTES_DEBUT_PAUSE = 12 * 60 + 30  # 12h30
_MINUTES_FIN_PAUSE = 14 * 60  # 14h00 — exclu (créneau 3 normal à partir de là)
_SLOT_STOCKAGE_PAUSE = 3


def _minutes_horaire(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _dans_la_pause_meridienne(heure_debut: str) -> bool:
    minutes = _minutes_horaire(heure_debut)
    return _MINUTES_DEBUT_PAUSE <= minutes < _MINUTES_FIN_PAUSE


def _libelle_horaire(horaire: dict[str, str]) -> str:
    """Ex. `{"debut": "13:15", "fin": "14:00"}` -> "13h15–14h" — en dash,
    jamais "14h00" (minutes rondes tronquées). Dupliqué à dessein dans
    `celcat/ops.py::_libelle_horaire_pause` (même raison que `SLOT_TIMES`,
    déjà dupliqué entre `export/` et `celcat/` : pas de dépendance croisée
    entre les deux pour un si petit formatage)."""

    def _un(hhmm: str) -> str:
        h, m = hhmm.split(":")
        return f"{int(h)}h" if m == "00" else f"{int(h)}h{m}"

    return f"{_un(horaire['debut'])}–{_un(horaire['fin'])}"


def _conflit_salle_pause_midi(
    state: object, session_id: str, week: int, day: int, room_id: str | None, horaire: dict[str, str] | None
) -> str | None:
    """Deux évènements « pause méridienne » qui se recouvrent dans le temps
    ne peuvent PAS partager la même salle — le SEUL contrôle qui reste actif
    entre deux évènements (`validate_move` les exempte sinon complètement
    l'un de l'autre — groupe, enseignant, salle — cf. son docstring, retour
    Jules 23/09/2026).

    Vérifié ICI, À PART de `validate_move`, plutôt que dans son unique point
    d'exemption — pas (ou plus) parce que `validate_move` ignorerait la salle
    réelle des séances comparées : depuis le 25/09/2026 (retour Kyllian
    Bresson, « je dois faire des doublons » à la main faute de contrôle),
    tous ses appelants réels lui passent `state.timetable` TEL QUEL (plus
    `_as_placed`, qui convertissait `PlacedSessionWithRoom` en `PlacedSession`
    et perdait `room_id` en route — cf. `move_session`/`placer_seance`/
    `validate_placement`/`_controler_echange`). La vraie raison de séparer
    CETTE fonction : elle compare des HORAIRES RÉELS en minutes (12h30-14h,
    12h45-13h30, ...), alors que `validate_move` compare des CRÉNEAUX DE
    STOCKAGE (tout évènement pause vit sur le créneau 3, cf.
    `_SLOT_STOCKAGE_PAUSE`) — deux pauses non chevauchantes en vrai (13h-13h30
    et 13h30-14h) partageraient pourtant le même créneau de stockage, et
    `validate_move` ne sait pas départager les deux granularités.
    """
    if not room_id or not horaire:
        return None
    debut, fin = _minutes_horaire(horaire["debut"]), _minutes_horaire(horaire["fin"])
    for p in state.timetable:
        if p.session_id == session_id or p.week != week or p.day != day:
            continue
        if getattr(p, "room_id", None) != room_id:
            continue
        autre = state.sessions_by_id.get(p.session_id)
        autre_meta = getattr(autre, "metadata", None) or {}
        autre_horaire = autre_meta.get("horaire")
        if not autre_meta.get("pause_midi") or not autre_horaire:
            continue
        a_debut = _minutes_horaire(autre_horaire["debut"])
        a_fin = _minutes_horaire(autre_horaire["fin"])
        if debut < a_fin and a_debut < fin:
            return (
                f"Conflit salle : {p.course_code} occupe déjà cette salle sur la pause "
                f"méridienne ({_libelle_horaire(autre_horaire)})"
            )
    return None


@app.post("/placements/evenements", response_model=PlacementResponse, dependencies=[Depends(accounts.require_role("edit"))])
@ecriture_planning
def creer_evenement(body: CreerEvenementRequest) -> PlacementResponse:
    """Événement hors maquette affiché en clair sur l'EDT (réunion,
    conférence...) — cf. `CreerEvenementRequest`. Même mécanique que
    `creer_seance_personnalisee` (délègue à `placer_seance`, ne persiste la
    séance qu'après un placement réussi), mais invente son `course_code`
    depuis `libelle` au lieu d'exiger une matière déjà connue : ni
    progression, ni volume horaire, ni ordonnancement ne s'y applique
    jamais, donc rien n'exige que `state.courses` la connaisse.
    """
    state = get_state()

    inconnus = [g for g in body.group_ids if g not in {gr.id for gr in state.groups}]
    if inconnus:
        raise HTTPException(400, f"Groupe(s) inconnu(s) : {', '.join(inconnus)}")

    enseignants = _enseignants_valides(state, body.teacher_codes)
    premier_groupe = next((g for g in state.groups if g.id == body.group_ids[0]), None)
    parcours = premier_groupe.parcours if premier_groupe else ""
    annee = premier_groupe.annee if premier_groupe else ""

    code = _code_evenement(body.libelle)
    session_id = _id_seance_personnalisee(code, body.semestre, "CM", body.group_ids)

    # « Évènement à horaire libre » (retour Jules 23/09/2026) : optionnel,
    # cf. `CreerEvenementRequest`/`_valider_horaire_libre` pour le format.
    horaire = {"debut": body.heure_debut, "fin": body.heure_fin} if body.heure_debut and body.heure_fin else None
    pause_midi = bool(horaire and _dans_la_pause_meridienne(horaire["debut"]))
    # Position de STOCKAGE : le créneau 3, quel que soit le créneau demandé
    # (cf. commentaire au-dessus de `_SLOT_STOCKAGE_PAUSE`) — jamais affichée
    # telle quelle (Vue Promo la rend dans la ligne "pause").
    slot_stockage = _SLOT_STOCKAGE_PAUSE if pause_midi else body.slot

    if pause_midi:
        conflit = _conflit_salle_pause_midi(state, session_id, body.week, body.day, body.room_id, horaire)
        if conflit and not body.force:
            raise HTTPException(409, detail={
                "message": "Conflit", "hard_conflicts": [conflit],
                "soft_warnings": [], "suggestions": [], "suggestions_note": None,
            })

    seance = SessionToPlace(
        id=session_id,
        course_code=code,
        course_name=body.libelle.strip(),
        semestre=body.semestre,
        parcours=parcours,
        annee=annee,
        session_type=SessionType.CM,
        group_ids=list(body.group_ids),
        teacher_codes=enseignants,
        duration_slots=body.duration_slots,
        is_eval=False,
        metadata={
            "custom_session": True, "evenement": True, "note": (body.note or "").strip(),
            **({"horaire": horaire} if horaire else {}),
            **({"pause_midi": True} if pause_midi else {}),
        },
    )
    state.sessions.append(seance)
    state.sessions_by_id[session_id] = seance

    try:
        resultat = placer_seance(
            session_id,
            MoveSessionRequest(
                week=body.week, day=body.day, slot=slot_stockage,
                room_id=body.room_id, lock=False, force=body.force,
            ),
        )
    except HTTPException:
        state.sessions.remove(seance)
        del state.sessions_by_id[session_id]
        raise

    custom_sessions.add_custom_session(seance)
    return resultat


@app.patch("/placements/personnalisees/{session_id}", response_model=PlacementResponse, dependencies=[Depends(accounts.require_role("edit"))])
@ecriture_planning
def modifier_seance_personnalisee(session_id: str, body: ModifierSeancePersonnaliseeRequest) -> PlacementResponse:
    """Modifie une séance créée par ce système — jamais une séance de la
    maquette (rejeté avec un message explicite : `seances_annulees.yaml` +
    `sae_corrections.yaml` sont les outils prévus pour celles-là, une
    correction s'y annonce plutôt que de disparaître en silence)."""
    state = get_state()
    seance = state.sessions_by_id.get(session_id)
    if seance is None or not seance.metadata.get("custom_session"):
        raise HTTPException(
            404,
            f"Aucune séance personnalisée « {session_id} » — seules les séances créées "
            "par ce système peuvent être modifiées ici.",
        )

    # Signalement du 22/09/2026 : « je ne peux pas encore modifier la séance
    # une fois créée ». Trois défauts, sur la semaine en cours surtout — là où
    # l'on crée en urgence :
    #
    # 1. L'écran renvoie TOUJOURS semaine/jour/créneau. Ce chemin rejouait
    #    donc un DÉPLACEMENT même pour changer seulement l'enseignant, et le
    #    déplacement butait sur le verrou de la semaine en cours. On ne
    #    déplace plus que si la position change VRAIMENT ; sinon on contrôle
    #    la séance sur place, comme le PATCH maquette
    #    (`session_patch._controler_placement`).
    # 2. Les champs étaient modifiés AVANT le contrôle, et jamais restaurés
    #    en cas de refus : la séance en mémoire gardait une modification
    #    refusée, que la prochaine écriture aurait persistée.
    # 3. L'enseignant et les groupes n'étaient reportés que sur la séance,
    #    pas sur son placement — celui que la grille affiche et que la
    #    recopie Celcat lit.
    from cal_iut.api.session_patch import _conflit_structure, _controler_placement

    nouveau_type = seance.session_type
    if body.session_type is not None:
        try:
            nouveau_type = SessionType(body.session_type.strip().upper())
        except ValueError:
            raise HTTPException(400, f"Type de séance inconnu : {body.session_type!r}.") from None
    if body.group_ids is not None:
        inconnus = [g for g in body.group_ids if g not in {gr.id for gr in state.groups}]
        if inconnus:
            raise HTTPException(400, f"Groupe(s) inconnu(s) : {', '.join(inconnus)}")
    nouveaux_enseignants = (
        _enseignants_valides(state, body.teacher_codes) if body.teacher_codes is not None else None
    )
    # Changer de matière (30/09/2026 : WS103 saisie au lieu de WS102). L'id
    # de la séance ne change pas — il est opaque, et c'est lui qui relie la
    # séance à sa ligne en base et à son évènement Celcat.
    nouvelle_matiere = None
    if body.course_code is not None and body.course_code.strip().upper() != seance.course_code.upper():
        if seance.metadata.get("evenement"):
            raise HTTPException(400, "Un évènement n'a pas de matière : son libellé se change en le recréant.")
        nouvelle_matiere = _reference_cours(
            state, body.course_code, body.group_ids if body.group_ids is not None else seance.group_ids,
        )
    # Libellé et semestre d'un évènement (tâche 16, 07/10/2026) : jusque-là
    # figés, il fallait supprimer puis recréer. Le code suit le libellé comme
    # à la création (`_code_evenement`) ; l'id, opaque, ne change pas.
    est_evenement = bool(seance.metadata.get("evenement"))
    if (body.libelle is not None or body.semestre is not None or body.sans_horaire) and not est_evenement:
        raise HTTPException(400, "Libellé, semestre et horaire libre ne se modifient que sur un évènement.")

    placement = next((p for p in state.timetable if p.session_id == session_id), None)
    avant = {
        "course_code": seance.course_code, "course_name": seance.course_name,
        "semestre": seance.semestre, "parcours": seance.parcours, "annee": seance.annee,
        "session_type": seance.session_type, "group_ids": list(seance.group_ids),
        "teacher_codes": list(seance.teacher_codes), "duration_slots": seance.duration_slots,
        "is_eval": seance.is_eval, "note": seance.metadata.get("note"),
        # Évènement à horaire libre (retour Jules 23/09/2026) — mêmes
        # métadonnées que `creer_evenement`, à restaurer comme les autres si
        # le contrôle qui suit refuse la modification.
        "horaire": seance.metadata.get("horaire"),
        "pause_midi": bool(seance.metadata.get("pause_midi")),
    }
    avant_placement = (
        (list(placement.group_ids), list(placement.teacher_codes), placement.course_code)
        if placement is not None else None
    )

    def restaurer() -> None:
        for champ, valeur in avant.items():
            if champ in ("note", "horaire"):
                if valeur is None:
                    seance.metadata.pop(champ, None)
                else:
                    seance.metadata[champ] = valeur
            elif champ == "pause_midi":
                if valeur:
                    seance.metadata["pause_midi"] = True
                else:
                    seance.metadata.pop("pause_midi", None)
            else:
                setattr(seance, champ, valeur)
        if placement is not None and avant_placement is not None:
            placement.group_ids, placement.teacher_codes, placement.course_code = avant_placement

    if nouvelle_matiere is not None:
        seance.course_code = nouvelle_matiere.code
        seance.course_name = nouvelle_matiere.name
        seance.semestre = nouvelle_matiere.semestre
        seance.parcours = nouvelle_matiere.parcours
        seance.annee = nouvelle_matiere.annee
    seance.session_type = nouveau_type
    if body.group_ids is not None:
        seance.group_ids = list(body.group_ids)
    if nouveaux_enseignants is not None:
        seance.teacher_codes = nouveaux_enseignants
    if body.duration_slots is not None:
        seance.duration_slots = body.duration_slots
    if body.is_eval is not None:
        seance.is_eval = body.is_eval
    if body.note is not None:
        seance.metadata["note"] = body.note.strip()
    if body.libelle is not None and body.libelle.strip():
        seance.course_name = body.libelle.strip()
        seance.course_code = _code_evenement(body.libelle)
    if body.semestre is not None and body.semestre.strip():
        seance.semestre = body.semestre.strip()

    # Horaire réel modifié (les deux champs vont toujours ensemble, cf.
    # `_valider_horaire_libre`) — recalcule `pause_midi` depuis le nouvel
    # horaire, exactement comme `creer_evenement`.
    horaire_modifie = body.heure_debut is not None and body.heure_fin is not None
    nouveau_pause_midi = bool(seance.metadata.get("pause_midi"))
    if horaire_modifie:
        nouvel_horaire = {"debut": body.heure_debut, "fin": body.heure_fin}
        nouveau_pause_midi = _dans_la_pause_meridienne(body.heure_debut)
        seance.metadata["horaire"] = nouvel_horaire
        if nouveau_pause_midi:
            seance.metadata["pause_midi"] = True
        else:
            seance.metadata.pop("pause_midi", None)
    elif body.sans_horaire:
        nouveau_pause_midi = False
        seance.metadata.pop("horaire", None)
        seance.metadata.pop("pause_midi", None)

    if placement is not None:
        placement.group_ids = list(seance.group_ids)
        placement.teacher_codes = list(seance.teacher_codes)
        placement.course_code = seance.course_code

    identite = nouvelle_matiere is not None or any(
        v is not None
        for v in (body.session_type, body.group_ids, body.teacher_codes, body.duration_slots, body.is_eval)
    )
    # Position de STOCKAGE : comme `creer_evenement`, un évènement dans la
    # pause méridienne se stocke TOUJOURS sur le créneau 3, quel que soit le
    # créneau envoyé par le formulaire.
    slot_cible = _SLOT_STOCKAGE_PAUSE if (body.slot is not None and nouveau_pause_midi) else body.slot
    repositionne = (
        placement is not None
        and body.week is not None and body.day is not None and slot_cible is not None
        and (body.week, body.day, slot_cible) != (placement.week, placement.day, placement.slot)
    )
    if nouveau_pause_midi and body.room_id is not None and placement is not None:
        cible_semaine = body.week if body.week is not None else placement.week
        cible_jour = body.day if body.day is not None else placement.day
        conflit = _conflit_salle_pause_midi(
            state, session_id, cible_semaine, cible_jour, body.room_id, seance.metadata.get("horaire"),
        )
        if conflit and not body.force:
            restaurer()
            raise HTTPException(409, detail={
                "message": "Conflit", "hard_conflicts": [conflit],
                "soft_warnings": [], "suggestions": [], "suggestions_note": None,
            })
    try:
        if repositionne:
            jeton_avis = _horaire_avant_avis.set(avant["horaire"])
            try:
                resultat = move_session(
                    session_id,
                    MoveSessionRequest(
                        week=body.week, day=body.day, slot=slot_cible,
                        room_id=body.room_id, lock=False, force=body.force,
                    ),
                )
            finally:
                _horaire_avant_avis.reset(jeton_avis)
        else:
            # Date passée (item A, 22/09/2026) : PAS de contrôle ajouté ici —
            # ce chemin (position INCHANGÉE) ne passait déjà par AUCUN verrou
            # de semaine avant ce contrat (`_controler_placement` n'en
            # contrôle aucun), et le contrat ne demande le contrôle QUE sur
            # les chemins qui passent DÉJÀ par lui. Le cas REPOSITIONNÉ
            # (branche `if repositionne` ci-dessus) délègue à `move_session`,
            # qui lève déjà `_check_move_editable` (étendu) — couvert sans
            # rien ajouter ici non plus.
            if placement is not None and identite:
                _controler_placement(state, seance, placement, body.force)
            if body.room_id is not None and body.room_id != (placement.room_id if placement else None):
                # Salle SEULE, sans repositionner. Le `room_id` n'était transmis
                # qu'à l'intérieur du déplacement : l'envoyer seul rendait donc
                # 200 en gardant l'ancienne salle (constaté en production le
                # 08/09/2026 sur « Présentation des services »). Délégué à
                # `changer_salle`, qui ne revérifie QUE le conflit de salle.
                resultat = changer_salle(session_id, ChangeRoomRequest(room_id=body.room_id, force=body.force))
            else:
                match = _find_placement(state, session_id)
                resultat = _to_placement(match, state.sessions_by_id)
            if placement is not None and horaire_modifie:
                # Horaire réel changé sans déplacement de créneau : `move_session`
                # n'a pas tourné, on prévient ici (tâche #32).
                _prevenir_enseignants(
                    state, seance,
                    {"week": placement.week, "day": placement.day, "slot": placement.slot, "horaire": avant["horaire"]},
                    placement,
                )
    except HTTPException as exc:
        restaurer()
        raise _conflit_structure(exc) from exc
    except Exception:
        restaurer()
        raise

    custom_sessions.update_custom_session(seance)
    # Matière (ou libellé d'évènement) changée : le code est aussi dans la
    # ligne du placement en base, que le démarrage relit — sans cette
    # écriture, l'ancienne matière revenait au redémarrage suivant.
    if seance.course_code != avant["course_code"] and state.current_run_id:
        courant = _find_placement(state, session_id)
        if courant is not None:
            courant.course_code = seance.course_code
            get_repo().update_current_placement(
                session_id, courant.week, courant.day, courant.slot, courant.room_id, courant.room_label,
                bool(getattr(seance, "locked", False)),
                run_id=state.current_run_id, course_code=seance.course_code,
            )
            resultat = _to_placement(courant, state.sessions_by_id)
    # Enseignant, groupes ou type changés sur place : Celcat doit suivre.
    # `enfiler` déduplique, un second signal après `move_session` est sans effet.
    _apres_ecriture_planning(session_id, "update")
    return resultat


@app.delete("/placements/personnalisees/{session_id}", dependencies=[Depends(accounts.require_role("edit"))])
@ecriture_planning
def supprimer_seance_personnalisee(session_id: str) -> dict[str, bool]:
    """Retire entièrement une séance créée par ce système — métadonnée,
    placement courant et ligne en base. Jamais une séance de la maquette :
    `seances_annulees.yaml` est l'outil prévu pour celle-là, avec sa
    traçabilité (qui l'a demandé, quand) — une séance personnalisée n'a pas
    besoin de cette indirection puisqu'elle n'existe QUE parce que quelqu'un
    l'a créée ici."""
    state = get_state()
    seance = state.sessions_by_id.get(session_id)
    if seance is None or not seance.metadata.get("custom_session"):
        raise HTTPException(
            404,
            f"Aucune séance personnalisée « {session_id} » — seules les séances créées "
            "par ce système peuvent être supprimées ici.",
        )

    actuel = next((p for p in state.timetable if p.session_id == session_id), None)
    if actuel is not None:
        from cal_iut.celcat.ops import noter_placement_retire

        noter_placement_retire(actuel)
    state.timetable = [p for p in state.timetable if p.session_id != session_id]
    state.sessions = [s for s in state.sessions if s.id != session_id]
    del state.sessions_by_id[session_id]
    if state.current_run_id:
        get_repo().remove_current_placement(session_id)
    custom_sessions.remove_custom_session(session_id)
    _apres_ecriture_planning(session_id, "delete")
    return {"supprimee": True}


@app.post("/placements/{session_id}/valider", response_model=ForcagePedagogiqueResponse, dependencies=[Depends(accounts.require_role("edit"))])
@ecriture_planning
def valider_forcage_pedagogique(session_id: str) -> ForcagePedagogiqueResponse:
    """Confirme un placement qui avait dû forcer l'ordre pédagogique — le
    retire du suivi (`api/forced_pending.py`), il n'apparaît plus dans « À
    placer » (retour utilisateur 28/08/2026 : « il faut peut-être un bouton
    valider »). Idempotent : cliquer deux fois, ou valider quelque chose qui
    n'était pas en attente, ne fait rien de plus qu'un no-op — jamais
    d'erreur pour un état déjà atteint."""
    etait_en_attente = forced_pending.get(session_id) is not None
    forced_pending.clear(session_id)
    revision.incrementer(f"forcage_valide:{session_id}")
    return ForcagePedagogiqueResponse(session_id=session_id, etait_en_attente=etait_en_attente)


@app.delete("/placements/{session_id}", response_model=ForcagePedagogiqueResponse, dependencies=[Depends(accounts.require_role("edit"))])
@ecriture_planning
def retirer_placement_force(session_id: str) -> ForcagePedagogiqueResponse:
    """Retire du planning un placement qui avait forcé l'ordre pédagogique —
    la séance redevient une séance « à placer » normale (retour utilisateur
    28/08/2026 : « il faut le laisser dans la liste pour peut-être revenir
    en arrière »). Volontairement restreint aux placements EN ATTENTE de
    validation (`forced_pending`) : ce n'est pas un endpoint générique de
    suppression de placement — retirer un cours normalement placé n'a pas
    été demandé et mérite un chemin (et une confirmation) dédiés s'il l'est
    un jour."""
    if forced_pending.get(session_id) is None:
        raise HTTPException(
            400,
            "Ce placement n'est pas un forçage d'ordre pédagogique en attente de validation — rien à retirer ici.",
        )
    state = get_state()
    state.timetable[:] = [p for p in state.timetable if p.session_id != session_id]
    if state.current_run_id:
        get_repo().remove_current_placement(session_id)
    forced_pending.clear(session_id)
    revision.incrementer(f"forcage_retire:{session_id}")
    return ForcagePedagogiqueResponse(session_id=session_id, etait_en_attente=True)


@dataclass
class LissageJob:
    job_id: str
    status: str  # "running" | "done" | "error" | "applied"
    parcours: str
    proposition: object = None
    error_detail: str | None = None
    application: dict | None = None


_current_lissage_job: LissageJob | None = None


def _lissage_job(job_id: str) -> LissageJob:
    if _current_lissage_job is None or _current_lissage_job.job_id != job_id:
        raise HTTPException(404, "Aucune proposition de lissage avec cet identifiant (une seule est gardée à la fois).")
    return _current_lissage_job


@app.post("/placements/lissage", dependencies=[Depends(accounts.require_role("admin"))])
def lancer_lissage(body: LissageRequest) -> dict[str, str]:
    """Calcule, en tâche de fond, une proposition de lissage pour un parcours
    (demande du 29/09/2026 sur la 3e année DEV FC). N'ÉCRIT RIEN : la
    proposition se relit avec `GET /placements/lissage/{job_id}` et ne
    s'applique qu'avec `POST /placements/lissage/{job_id}/appliquer`."""
    global _current_lissage_job
    state = get_state()
    if not state.timetable:
        raise HTTPException(400, "Aucun planning chargé.")
    with _job_lock:
        motif = _calcul_long_en_cours()
        if motif:
            raise HTTPException(409, motif)
        job = LissageJob(job_id=str(uuid.uuid4()), status="running", parcours=body.parcours)
        _current_lissage_job = job

    def _worker() -> None:
        from cal_iut.api import lissage

        try:
            job.proposition = lissage.proposer(
                state, body.parcours, semaines=body.semaines,
                entre_semaines=body.entre_semaines, temps_max_s=body.temps_max_s,
            )
            job.status = "done"
        except lissage.LissageErreur as exc:
            job.error_detail = str(exc)
            job.status = "error"
        except Exception as exc:  # noqa: BLE001 — jamais un job bloqué en "running"
            job.error_detail = f"Erreur inattendue : {exc}"
            job.status = "error"

    threading.Thread(target=_worker, daemon=True, name=f"lissage-{job.job_id}").start()
    return {"job_id": job.job_id, "status": "running"}


@app.get("/placements/lissage/{job_id}", dependencies=[Depends(accounts.require_role("admin"))])
def statut_lissage(job_id: str) -> dict[str, object]:
    job = _lissage_job(job_id)
    reponse: dict[str, object] = {"job_id": job.job_id, "status": job.status, "parcours": job.parcours}
    if job.error_detail:
        reponse["error"] = job.error_detail
    if job.proposition is not None:
        reponse["proposition"] = job.proposition.as_dict()
    if job.application is not None:
        reponse["application"] = job.application
    return reponse


@app.post("/placements/lissage/{job_id}/appliquer", dependencies=[Depends(accounts.require_role("admin"))])
@ecriture_planning
def appliquer_lissage(job_id: str, body: LissageApplicationRequest) -> dict[str, object]:
    """Applique la proposition, déplacement par déplacement, par le chemin
    d'un déplacement manuel (mêmes contrôles, file Celcat, sauvegarde).
    S'arrête au premier refus — le planning a pu changer depuis le calcul."""
    import dataclasses

    from cal_iut.api import lissage

    job = _lissage_job(job_id)
    if job.status != "done" or job.proposition is None:
        raise HTTPException(409, f"Proposition non applicable (statut : {job.status}).")
    if job.proposition.verification:
        raise HTTPException(409, "La contre-vérification a trouvé des conflits : proposition non applicable.")
    with _job_lock:
        motif = _calcul_long_en_cours()
    if motif:
        # Un solve en cours écraserait ces déplacements ; une régénération
        # en cours abandonnerait (sa portée aurait bougé).
        raise HTTPException(409, motif)
    exclus = set(body.exclure)
    retenue = dataclasses.replace(
        job.proposition,
        deplacements=[m for m in job.proposition.deplacements if m.session_id not in exclus],
    )
    resultat = lissage.appliquer(get_state(), retenue)
    job.application = dataclasses.asdict(resultat)
    job.status = "applied"
    return job.application


@app.post("/placements/completer", response_model=CompletionResponse, dependencies=[Depends(accounts.require_role("edit"))])
@ecriture_planning
def completer() -> CompletionResponse:
    """Place d'un coup toutes les séances que le solveur a laissées de côté.

    Constat qui justifie cette route (26/08/2026) : sur 20 séances manquantes
    tirées du run réel, **20** avaient au moins un créneau parfaitement
    valable. Faire cliquer une personne 85 fois pour poser des séances que la
    machine sait poser serait un gâchis — et une source d'erreurs.

    Ce remplissage ne déplace jamais une séance déjà posée et ne cherche aucun
    optimum : il complète, il ne réarrange pas. Ce qu'il ne sait pas faire est
    rendu à la décision humaine avec son motif, jamais passé sous silence.
    """
    from cal_iut.solver.completion import completer_placements

    state = get_state()
    if not state.timetable:
        raise HTTPException(404, "Aucun planning chargé : lancez d'abord une génération.")

    semestre = next((s.semestre for s in state.sessions), "S1")
    horizon = max((p.week for p in state.timetable), default=-1) + 1

    def _candidats(session):
        if _is_duo_synced(session, state.teacher_duos):
            # Déplacer une moitié de duo sans l'autre casse la synchronisation
            # salle rare : jamais automatiquement.
            return []
        extra_blocked, extra_blocked_pedago, allowed_weeks = _hard_constraint_context(state, session)
        # La complétion automatique n'a personne pour DÉCIDER de forcer
        # l'ordre pédagogique (28/08/2026) : elle continue donc à l'exclure
        # comme un verrou institutionnel, au même titre que la synchro duo
        # ci-dessus — seul un placement manuel confirmé par un humain force.
        brutes = suggest_alternative_slots(
            session.id, list(session.group_ids or []), list(session.teacher_codes or []),
            _as_placed(state.timetable), state.calendar, session.semestre,
            teacher_availability=occupations_externes.disponibilites_avec_externes(state, state.teacher_availability), room_id=None,
            search_from_week=0, max_weeks=horizon, max_suggestions=25,
            extra_blocked=extra_blocked | extra_blocked_pedago, allowed_weeks=allowed_weeks,
            sessions_by_id=state.sessions_by_id, groups=state.groups,
        )
        return [(b.week, b.day, b.slot) for b in brutes]

    def _poser(session, week, day, slot) -> bool:
        try:
            placer_seance(
                session.id,
                MoveSessionRequest(week=week, day=day, slot=slot, lock=False, force=False),
            )
        except HTTPException:
            return False
        return True

    a_traiter = list(state.sessions)
    rapport = completer_placements(
        sessions=a_traiter,
        placements=list(state.timetable),
        groups=state.groups,
        calendar=state.calendar,
        semestre_par_defaut=semestre,
        config_dir=state.config_dir,
        teacher_availability=occupations_externes.disponibilites_avec_externes(state, state.teacher_availability),
        contexte_dur=lambda s: _hard_constraint_context(state, s),
        creneaux_candidats=_candidats,
        poser=_poser,
        plafond_cohorte=_plafonds_du_groupe(state.semestre_group)["promo"],
    )

    return CompletionResponse(
        placees=[
            SeancePlaceeAutoResponse(
                session_id=p.session_id, course_code=p.course_code,
                week=p.week, day=p.day, slot=p.slot, date=p.date_iso,
            )
            for p in rapport.placees
        ],
        refusees=[
            SeanceRefuseeResponse(session_id=r.session_id, course_code=r.course_code, raison=r.raison)
            for r in rapport.refusees
        ],
        resume=rapport.resume(),
    )


def _semestres_couverts_label(state: object) -> str:
    """Libellé humain des semestres couverts par le run chargé (« S1, S3 et
    S5 ») — dérivé de `state.semestre_group`, pas codé en dur (retour
    utilisateur 28/08/2026 : « préciser dans le mail que c'est les emploi du
    temps pour les semestre impaire S1 S3 et S5 ») : coder ça en dur serait
    devenu FAUX le jour où un run "even" (S2/S4/S6) est chargé à la place."""
    from cal_iut.ingestion.pipeline import SEMESTRE_GROUPS

    semestres = sorted(SEMESTRE_GROUPS.get(state.semestre_group or "", set()))
    if not semestres:
        # Groupe de semestres inconnu (run par parcours unique, pas par
        # groupe pair/impair) : reconstitue depuis ce qui est réellement
        # chargé plutôt que de ne rien dire.
        semestres = sorted({s.semestre for s in state.sessions if s.semestre})
    if not semestres:
        return ""
    if len(semestres) == 1:
        return semestres[0]
    return ", ".join(semestres[:-1]) + " et " + semestres[-1]


def _teacher_a_des_seances_non_placees(state: object, code: str) -> bool:
    """Un enseignant peut avoir des séances qui lui reviennent, mais que le
    solveur n'a pas su placer (cf. écran « À placer ») — sans ce signal, son
    lien perso lui montrerait un planning qui a l'air complet alors qu'il
    manque des heures, sans qu'il sache qu'il doit relancer quelqu'un.
    Aligné sur l'inventaire réel (y compris WS*)."""
    placees = {p.session_id for p in state.timetable}
    for s in state.sessions:
        if s.id in placees:
            continue
        if code not in (s.teacher_codes or []):
            continue
        return True
    return False


def _teacher_mail_text(state: object, code: str, name: str, link: str) -> tuple[str, str, str]:
    """`(subject, text_body, html_body)` — le texte brut reste la base
    identique au brouillon `mailto:` existant (`frontend/src/utils/
    mailto.ts`), pour que le contenu reste le même qu'un enseignant reçoive
    son lien via le mail auto ou via le bouton « Écrire » manuel de
    l'annuaire. Deux ajouts SPÉCIFIQUES à l'envoi auto, volontairement
    absents du brouillon manuel (celui-ci se rédige alors que l'admin
    regarde déjà l'écran de CET enseignant, ces deux infos y sont déjà
    visibles autrement) : le rappel des semestres couverts, et l'alerte
    "séances à placer" quand elle s'applique.

    Le HTML existe UNIQUEMENT pour que cette alerte ressorte comme un vrai
    encart d'avertissement (fond coloré, gras) — retour utilisateur
    28/08/2026 : « met l'invitation à placer les cours en warning pour que
    cela soit bien lu ». Un `text/plain` seul ne peut pas porter de mise en
    forme ; Resend (comme la plupart des clients mail) envoie les deux et
    laisse le client choisir, donc le texte brut reste la version de repli
    pour qui n'affiche pas le HTML."""
    items = [p for p in state.timetable if code in (p.teacher_codes or [])]
    sessions_by_id = state.sessions_by_id
    hours = sum((sessions_by_id[p.session_id].duration_slots or 1) if p.session_id in sessions_by_id else 1 for p in items) * 1.5
    hours_label = f"{hours:g}".replace(".", ",")
    semestres_label = _semestres_couverts_label(state)
    a_placer = _teacher_a_des_seances_non_placees(state, code)

    lignes = [
        f"Bonjour {name},",
        "",
        f"Voici votre emploi du temps : {link}",
        "",
        f"Il compte {len(items)} séance(s), soit {hours_label} h.",
        "Le lien ouvre directement votre planning ; un bouton permet d'exporter",
        "les séances vers votre agenda personnel (fichier .ics).",
    ]
    if semestres_label:
        lignes += ["", f"Cet emploi du temps couvre le(s) semestre(s) {semestres_label}."]
    if a_placer:
        lignes += [
            "",
            "⚠ Vous avez des séances qui n'ont pas encore pu être placées",
            "automatiquement dans l'emploi du temps. Merci de contacter le",
            "référent pour les positionner.",
        ]
    lignes += ["", "Une question ? Contactez Kyllian Bresson au 07 81 25 78 87.", "", "Cordialement,"]
    texte = "\n".join(lignes)

    import html as _html

    e = _html.escape
    # Pixel de suivi d'ouverture (retour utilisateur 28/08/2026) — présent
    # UNIQUEMENT dans la version HTML : la version texte brut ne peut pas
    # porter d'image, et y coller une URL nue serait à la fois inutile et
    # visible. Absent si l'URL publique n'est pas configurée : mieux vaut
    # aucun suivi qu'une balise pointant vers une adresse invalide dans un
    # mail réel.
    try:
        pixel_html = (
            f'<img src="{e(mailer.public_base_url())}/mail/pixel/{e(code)}.gif" '
            'width="1" height="1" alt="" style="display:none">'
        )
    except mailer.MailerNotConfigured:
        pixel_html = ""
    warning_html = (
        '<div style="margin:16px 0;padding:12px 16px;background:#fff3cd;'
        "border:1px solid #f0ad4e;border-left:4px solid #f0ad4e;border-radius:4px;"
        'color:#664d03;font-weight:bold;">'
        "⚠️ Vous avez des séances qui n'ont pas encore pu être placées automatiquement "
        "dans l'emploi du temps. Merci de contacter le référent pour les positionner."
        "</div>"
    ) if a_placer else ""
    semestres_html = f"<p>Cet emploi du temps couvre le(s) semestre(s) {e(semestres_label)}.</p>" if semestres_label else ""
    html_body = (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#1a1a1a;line-height:1.5;">'
        f"<p>Bonjour {e(name)},</p>"
        f'<p>Voici votre emploi du temps : <a href="{e(link)}">{e(link)}</a></p>'
        f"<p>Il compte {len(items)} séance(s), soit {hours_label} h.<br>"
        "Le lien ouvre directement votre planning ; un bouton permet d'exporter "
        "les séances vers votre agenda personnel (fichier .ics).</p>"
        f"{semestres_html}"
        f"{warning_html}"
        "<p>Une question ? Contactez Kyllian Bresson au 07 81 25 78 87.</p>"
        "<p>Cordialement,</p>"
        f"{pixel_html}"
        "</div>"
    )
    return "Votre emploi du temps MMI", texte, html_body


@app.get("/notifications", response_model=NotificationConfigResponse,
         dependencies=[Depends(accounts.require_role("admin"))])
def lire_notifications() -> NotificationConfigResponse:
    """Réglage des notifications. Admin seulement : la liste des
    destinataires est une donnée personnelle, elle n'a rien à faire dans un
    lien public (cf. `_CLES_PRIVEES_PAYLOAD`, même principe)."""
    from cal_iut.api import mailer, notifications

    cfg = notifications.config()
    return NotificationConfigResponse(
        destinataires=cfg["destinataires"],
        evenements=cfg["evenements"],
        delai_minutes=cfg["delai_minutes"],
        libelles=dict(notifications.EVENEMENTS),
        en_attente=notifications.en_attente(),
        mail_configure=mailer.is_configured(),
        mail_a_la_clef_api=mailer.has_api_key(),
        mail_a_url_publique=mailer.has_public_url(),
    )


@app.put("/notifications", response_model=NotificationConfigResponse,
         dependencies=[Depends(accounts.require_role("admin"))])
def ecrire_notifications(body: NotificationConfigRequest) -> NotificationConfigResponse:
    from cal_iut.api import notifications

    try:
        notifications.enregistrer_config(body.model_dump(exclude_none=True))
    except ValueError as exc:
        # 400 et pas 500 : c'est une saisie à corriger, et le message dit
        # laquelle (adresse invalide, événement inconnu).
        raise HTTPException(400, str(exc)) from exc
    return lire_notifications()


@app.post("/notifications/test", dependencies=[Depends(accounts.require_role("admin"))])
def tester_notifications() -> dict[str, object]:
    """Envoie un résumé de test aux destinataires enregistrés — le seul moyen
    de vérifier que la configuration marche sans attendre qu'un vrai
    changement se produise."""
    from cal_iut.api import notifications

    cfg = notifications.config()
    if not cfg["destinataires"]:
        raise HTTPException(400, "Aucun destinataire enregistré.")
    actifs = [c for c, ok in cfg["evenements"].items() if ok]
    if not actifs:
        raise HTTPException(400, "Aucun événement suivi : rien ne partirait.")
    # On passe par la file normale pour tester le chemin réel, pas un raccourci.
    with_evenement = actifs[0]
    notifications._file.append(("test", with_evenement, "Message de test — la configuration fonctionne."))
    envoye = notifications.vider_file()
    if not envoye:
        raise HTTPException(502, "L'envoi a échoué (RESEND_API_KEY manquante ou service indisponible).")
    return {"envoye_a": cfg["destinataires"]}


@app.get("/mail/pixel/{code}.gif")
def mail_pixel(code: str) -> Response:
    """Pixel de suivi d'ouverture — appelé par le client mail de
    l'enseignant, donc OBLIGATOIREMENT accessible sans authentification
    (cf. `_PUBLIC_PATHS`) : aucun client mail ne peut se connecter.
    N'expose rien en retour (une image vide de 43 octets) et n'enregistre
    que la PREMIÈRE ouverture d'un envoi déjà journalisé.

    Répond toujours 200 avec l'image, même pour un code inconnu : renvoyer
    une erreur afficherait une icône d'image cassée dans le mail d'un
    enseignant, pour un problème qui ne le concerne pas."""
    mailer.record_opened(code)
    return Response(
        content=mailer.PIXEL_GIF,
        media_type="image/gif",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )


@app.get("/mail/teacher-links/apercu/{code}", dependencies=[Depends(accounts.require_role("admin"))])
def mail_teacher_link_apercu(code: str) -> dict[str, str]:
    """Le mail EXACT tel qu'il partira, pour ce destinataire (retour
    utilisateur 28/08/2026 : pouvoir relire avant d'envoyer à 32 personnes).
    Rendu par la même fonction que l'envoi réel (`_teacher_mail_text`) —
    un aperçu calculé autrement finirait tôt ou tard par diverger de ce qui
    part vraiment, ce qui est pire que pas d'aperçu du tout."""
    state = get_state()
    noms = _noms_enseignants(state)
    try:
        lien = mailer.personal_link(code)
    except mailer.MailerNotConfigured:
        # Aperçu utile même sans URL publique configurée : on montre la
        # forme du lien, en disant clairement qu'elle n'est pas définitive.
        lien = f"(CAL_IUT_PUBLIC_URL non configurée)/#vue=prof&prof={code}&mode=prof&t={code}"
    sujet, texte, html_body = _teacher_mail_text(state, code, noms.get(code, code), lien)
    return {"subject": sujet, "text": texte, "html": html_body}


@app.get("/mail/teacher-links", response_model=TeacherMailPreviewListResponse, dependencies=[Depends(accounts.require_role("admin"))])
def mail_teacher_links_preview() -> TeacherMailPreviewListResponse:
    """Annuaire d'envoi : un enseignant par ligne, adresse connue ou non
    (affichée quand même — absence visible plutôt que silencieuse, même
    principe que le bouton « Écrire » existant), et date du dernier envoi
    si déjà contacté (garde-fou contre un ré-envoi accidentel, l'écran
    d'envoi peut alors avertir avant de laisser cocher à nouveau)."""
    state = get_state()
    from cal_iut.ingestion.config_loader import load_teacher_contacts

    contacts = load_teacher_contacts(state.config_dir)
    noms = _noms_enseignants(state)
    codes = sorted({code for p in state.timetable for code in (p.teacher_codes or [])})
    log = mailer.sent_log()
    return TeacherMailPreviewListResponse(
        configured=mailer.is_configured(),
        a_la_clef_api=mailer.has_api_key(),
        a_url_publique=mailer.has_public_url(),
        teachers=[
            TeacherMailPreviewResponse(
                code=code,
                name=noms.get(code, code),
                email=contacts.get(code),
                sent_at=log.get(code, {}).get("sent_at"),
                opened_at=log.get(code, {}).get("opened_at"),
            )
            for code in codes
        ],
    )


@app.post("/mail/teacher-links/send", response_model=SendTeacherMailsResponse, dependencies=[Depends(accounts.require_role("admin"))])
def mail_teacher_links_send(body: SendTeacherMailsRequest) -> SendTeacherMailsResponse:
    """Envoie le lien personnel à chaque code de `body.codes` — sélection
    TOUJOURS explicite depuis l'écran d'envoi, jamais un "tout le monde" par
    défaut côté serveur (retour utilisateur 25/08/2026, principe déjà
    appliqué ailleurs dans l'app : chaque ambiguïté se pose à l'utilisateur).
    Un échec sur UN enseignant n'interrompt pas les suivants — le rapport
    dit qui a réussi, qui a échoué, et pourquoi, jamais une réussite globale
    qui masquerait un échec partiel."""
    state = get_state()
    from cal_iut.ingestion.config_loader import load_teacher_contacts

    contacts = load_teacher_contacts(state.config_dir)
    noms = _noms_enseignants(state)
    resultats: list[TeacherMailSendResultResponse] = []
    for code in body.codes:
        email = contacts.get(code)
        if not email:
            resultats.append(TeacherMailSendResultResponse(code=code, ok=False, error="Aucune adresse connue pour ce trigramme."))
            continue
        try:
            link = mailer.personal_link(code)
            subject, texte, html_body = _teacher_mail_text(state, code, noms.get(code, code), link)
            message_id = mailer.send_email(email, subject, texte, html=html_body)
            mailer.record_sent(code, message_id)
            resultats.append(TeacherMailSendResultResponse(code=code, ok=True))
        except mailer.MailerNotConfigured as exc:
            resultats.append(TeacherMailSendResultResponse(code=code, ok=False, error=str(exc)))
        except Exception as exc:  # noqa: BLE001 — un envoi individuel raté ne doit jamais interrompre les autres
            resultats.append(TeacherMailSendResultResponse(code=code, ok=False, error=str(exc)))
    return SendTeacherMailsResponse(results=resultats)


_horaire_avant_avis: ContextVar = ContextVar("horaire_avant_avis", default=None)


def _prevenir_enseignants(state: object, session: object | None, avant: dict, placement: object) -> None:
    """E-mail aux enseignants si la date/l'heure a changé (tâche #32) —
    actif dès que Resend est configuré, jamais bloquant (cf. `api/avis_enseignants.py`)."""
    try:
        from cal_iut.api import avis_enseignants

        apres = {
            "week": placement.week, "day": placement.day, "slot": placement.slot,
            "horaire": (dict(session.metadata["horaire"]) if session and session.metadata.get("horaire") else None),
        }
        avis_enseignants.prevenir(
            state, session, avant, apres, getattr(placement, "room_label", None), _noms_enseignants(state),
        )
    except Exception:  # noqa: BLE001
        logger.exception("Avis enseignants : erreur ignorée")


def _notifier(evenement: str, texte: str) -> None:
    """Signale une modification du planning, sans jamais faire échouer
    l'appelant : une notification est un à-côté, le déplacement de séance
    qui l'a déclenchée doit aboutir même si le mail casse."""
    try:
        from cal_iut.api import notifications

        notifications.signaler(evenement, texte)
        notifications.envoyer_si_temps_ecoule()
    except Exception:  # noqa: BLE001
        pass


def _ou(placement: object) -> str:
    jours = ("lundi", "mardi", "mercredi", "jeudi", "vendredi")
    heures = ("8h", "9h30", "11h", "14h", "15h30", "17h")
    jour = jours[placement.day] if 0 <= placement.day < 5 else "?"
    heure = heures[placement.slot] if 0 <= placement.slot < 6 else "?"
    return f"S{placement.week + 1} {jour} {heure}"


def _find_placement(state: object, session_id: str) -> PlacedSessionWithRoom:
    if not state.timetable:
        raise HTTPException(404, "No timetable")
    match = next((p for p in state.timetable if p.session_id == session_id), None)
    if not match:
        raise HTTPException(404, f"Session {session_id} not found")
    return match


def _filter_unlocked(sessions: list[SessionToPlace], parcours: str | None, semestre: str | None) -> list[SessionToPlace]:
    result = [s for s in sessions if not s.locked]
    if parcours:
        result = [s for s in result if s.parcours == parcours]
    if semestre:
        result = [s for s in result if s.semestre == semestre]
    return result


def _merge_locked_placements(solver_placements: list[PlacedSession], locked: list[SessionToPlace], previous: list[object]) -> list[PlacedSession]:
    by_id = {p.session_id: p for p in solver_placements}
    prev = {p.session_id: p for p in previous} if previous else {}
    for s in locked:
        if s.id in by_id:
            continue
        p = prev.get(s.id)
        if p:
            by_id[s.id] = PlacedSession(s.id, p.week, p.day, p.slot, s.course_code, s.group_ids, s.teacher_codes)
        elif s.locked_day is not None:
            by_id[s.id] = PlacedSession(s.id, int(s.metadata.get("locked_week", 0)), s.locked_day, s.locked_slot, s.course_code, s.group_ids, s.teacher_codes)
    return list(by_id.values())


def _filter_timetable(
    timetable: list[PlacedSessionWithRoom],
    group_id: str | None,
    teacher_code: str | None,
    room_id: str | None,
    week: int | None,
    groups: list[Group] | None = None,
) -> list[PlacedSessionWithRoom]:
    result = list(timetable)
    if group_id:
        scope = expand_group_filter(group_id, groups or [])
        result = [p for p in result if scope.intersection(p.group_ids)]
    if teacher_code:
        result = [p for p in result if teacher_code in p.teacher_codes]
    if room_id:
        result = [p for p in result if getattr(p, "room_id", None) == room_id]
    if week is not None:
        result = [p for p in result if p.week == week]
    return result


def _as_placed(timetable: list[PlacedSessionWithRoom]) -> list[PlacedSession]:
    return [PlacedSession(p.session_id, p.week, p.day, p.slot, p.course_code, p.group_ids, p.teacher_codes) for p in timetable]


def _placement_dict(p: PlacedSessionWithRoom, sessions_by_id: dict[str, SessionToPlace] | None = None) -> dict[str, object]:
    locked = False
    if sessions_by_id and p.session_id in sessions_by_id:
        locked = sessions_by_id[p.session_id].locked
    return {
        "session_id": p.session_id,
        "week": p.week,
        "day": p.day,
        "slot": p.slot,
        "course_code": p.course_code,
        "room_id": getattr(p, "room_id", None),
        "room_label": getattr(p, "room_label", None),
        "locked": locked,
    }


def _build_response(status: str, objective: int | None, gap_penalty: int, placements: list[PlacedSessionWithRoom], sessions_by_id: dict[str, SessionToPlace], quality: object, run_id: int | None) -> TimetableResponse:
    return TimetableResponse(
        status=status,
        objective_value=objective,
        gap_penalty=gap_penalty,
        run_id=run_id,
        placements=[_to_placement(p, sessions_by_id) for p in placements],
        quality=QualityResponse(
            total_gaps=quality.total_gaps,
            isolated_days=quality.isolated_days,
            eval_days_with_multiple=quality.eval_days_with_multiple,
            unbalanced_groups=quality.unbalanced_groups,
            gaps_by_group=quality.gaps_by_group,
        ),
    )


def _to_placement(p: PlacedSessionWithRoom, sessions_by_id: dict[str, SessionToPlace]) -> PlacementResponse:
    s = sessions_by_id.get(p.session_id)
    return PlacementResponse(
        session_id=p.session_id,
        week=p.week,
        day=p.day,
        slot=p.slot,
        course_code=p.course_code,
        course_name=s.course_name if s else "",
        session_type=s.session_type.value if s else "",
        group_ids=p.group_ids,
        teacher_codes=p.teacher_codes,
        room_id=getattr(p, "room_id", None),
        room_label=getattr(p, "room_label", None),
        is_eval=s.is_eval if s else False,
        locked=s.locked if s else False,
        duration_slots=max(1, s.duration_slots) if s else 1,
        hor=_libelle_horaire(s.metadata["horaire"]) if s and s.metadata.get("horaire") else None,
        midi=bool(s and s.metadata.get("pause_midi")),
        note=(s.metadata.get("note") or None) if s else None,
    )


# ── Sauvegardes JSON datées (item B, 22/09/2026) ──
# Todo : « Avoir un fichier JSON backup des semaines et séances placées à une
# date précise ». Réservé admin comme le reste de l'administration Celcat/
# comptes (`Depends(require_role("admin"))`) — cf. `api/sauvegardes.py` pour
# le format du fichier et la logique d'écriture/purge (une par jour, 90
# jours de rétention). PAS de restauration ici : hors périmètre du contrat
# verrouillé — ce module ne fait que lister, prendre et servir des fichiers.


@app.get("/sauvegardes", response_model=SauvegardeListResponse, dependencies=[Depends(accounts.require_role("admin"))])
def lister_sauvegardes() -> SauvegardeListResponse:
    return SauvegardeListResponse(sauvegardes=[SauvegardeMeta(**s) for s in sauvegardes.lister()])


@app.post("/sauvegardes", response_model=SauvegardeMeta, dependencies=[Depends(accounts.require_role("admin"))])
def creer_sauvegarde() -> SauvegardeMeta:
    """Prend un instantané MAINTENANT, en écrasant celui du jour s'il existe
    déjà — geste explicite, distinct du filet automatique
    (`sauvegardes.snapshot_si_necessaire`, au plus un par jour SANS
    écrasement)."""
    sauvegardes.prendre_maintenant(get_state())
    sauvegardes.purger_anciennes()
    jour = next((s for s in sauvegardes.lister() if s["date"] == _date.today().isoformat()), None)
    if jour is None:
        # Ne devrait jamais arriver (on vient de l'écrire) — 500 explicite
        # plutôt qu'un `KeyError` opaque si jamais le disque refuse l'écriture
        # sans lever (cf. `ecrire_atomique`, qui lève normalement).
        raise HTTPException(500, "Sauvegarde non trouvée après écriture.")
    return SauvegardeMeta(**jour)


@app.get("/sauvegardes/{jour}", dependencies=[Depends(accounts.require_role("admin"))])
def telecharger_sauvegarde(jour: str) -> Response:
    """Téléchargement direct du fichier JSON — validation STRICTE du format
    AAAA-MM-JJ avant toute lecture disque (`sauvegardes.nom_fichier_valide`) :
    aucune traversée de chemin possible via ce paramètre (`../../etc/passwd`
    échoue au regex, jamais atteint `Path`)."""
    if not sauvegardes.nom_fichier_valide(jour):
        raise HTTPException(404, f"Sauvegarde « {jour} » introuvable.")
    cible = sauvegardes.chemin(jour)
    if not cible.exists():
        raise HTTPException(404, f"Sauvegarde « {jour} » introuvable.")
    return Response(
        content=cible.read_bytes(),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="cal-iut-{jour}.json"'},
    )


# ── Doublons salle / enseignant (retour Kyllian Bresson 25/09/2026) ──
# « une possibilité de vérification après placement pour salles et
# enseignants en double [...] que je puisse corriger cela rapidement » — cf.
# `api/doublons.py` pour le calcul (module pur), le fond du correctif
# (`build_manual_conflict_map`, `validate_move` recevant enfin la vraie
# salle) est documenté sur `move_session`/`validate_placement` plus haut.


@app.get("/controles/doublons", response_model=DoublonsListResponse, dependencies=[Depends(accounts.require_role("edit"))])
def controle_doublons(semaine: int | None = None) -> DoublonsListResponse:
    state = get_state()
    return DoublonsListResponse(doublons=[DoublonResponse(**d) for d in doublons.doublons(state, semaine)])


# ── Contrôle hebdomadaire AUTOMATIQUE des doublons (Jules Crevoisier,
# 25/09/2026) ── « on veut faire quelque chose qui vérifie chaque semaine
# [...] » — le filet lui-même tourne SANS écran (`_apres_ecriture_planning`
# et `startup()`, cf. `api/controle_doublons_hebdo.py`) ; ces deux endpoints
# ne font que SERVIR le dernier résultat et permettre de le déclencher à la
# demande (« Vérifier maintenant », écran « À traiter »).


@app.get(
    "/controles/doublons/hebdo",
    response_model=DoublonHebdoResponse,
    dependencies=[Depends(accounts.require_role("edit"))],
)
def controle_doublons_hebdo_dernier() -> DoublonHebdoResponse:
    run = controle_doublons_hebdo.dernier()
    return DoublonHebdoResponse(dernier=DoublonHebdoRunResponse(**run) if run else None)


@app.post(
    "/controles/doublons/hebdo",
    response_model=DoublonHebdoRunResponse,
    dependencies=[Depends(accounts.require_role("edit"))],
)
def controle_doublons_hebdo_executer() -> DoublonHebdoRunResponse:
    run = controle_doublons_hebdo.executer_maintenant(get_state())
    return DoublonHebdoRunResponse(**run)


# API v1 en lecture seule (29/09/2026, cf. `api/v1.py`) — protégée par le
# préfixe `/api` de `_PROTECTED_PREFIXES`, comme toute route générale.
from cal_iut.api.v1 import router as _router_v1

app.include_router(_router_v1)

# Trafic et liste de blocage (anti-aspiration, 29/09/2026) — sous `/admin`,
# donc protégé par `_PROTECTED_PREFIXES`, et réservé au rôle admin.
from cal_iut.api.admin_trafic import router as _router_admin_trafic

app.include_router(_router_admin_trafic)

# Compléter une information de référence manquante (29/09/2026, cf.
# `api/reference.py`) — protégé par le préfixe `/reference`.
from cal_iut.api.reference import router as _router_reference

app.include_router(_router_reference)

# Occupations hors MMI relevées dans Celcat (01/10/2026, cf.
# `api/occupations_externes.py`) — sous `/celcat`, réservé aux admins.
from cal_iut.api.occupations_externes_routes import router as _router_occupations_externes

app.include_router(_router_occupations_externes)

# Écran « Nouveau semestre » : génération d'un emploi du temps en tâche de
# fond (16/11/2026, cf. `api/generations_routes.py`) — sous `/generations`,
# réservé aux admins.
from cal_iut.api.generations_routes import router as _router_generations

app.include_router(_router_generations)

# File de demandes de calcul et ouvriers (09/12/2026).
from cal_iut.api.travaux_routes import router as _router_travaux
from cal_iut.api.travaux_routes import router_ouvrier as _router_travaux_ouvrier

app.include_router(_router_travaux_ouvrier)
app.include_router(_router_travaux)

# Relire un brouillon avant de le publier (16/11/2026, cf. `api/brouillons.py`).
from cal_iut.api.brouillons import router as _router_brouillons

app.include_router(_router_brouillons)

# Lien de relecture d'un brouillon pour les enseignants (04/12/2026).
from cal_iut.api.relecture import router as _router_relecture  # noqa: E402

app.include_router(_router_relecture)

# Réglages du quotidien saisis depuis l'interface (lot 6, 16/11/2026).
from cal_iut.api.reglages_routes import router as _router_reglages  # noqa: E402

app.include_router(_router_reglages)

# Onglet « Codes Celcat » de Référence (30/09/2026, cf. `api/codes_celcat.py`)
# — même préfixe `/reference`, donc même protection.
from cal_iut.api.codes_celcat import router as _router_codes_celcat

app.include_router(_router_codes_celcat)

from cal_iut.mcp.http_rpc import handle_mcp_post
from cal_iut.mcp.server import MCP_ASGI


@app.post("/mcp", include_in_schema=False)
async def mcp_jsonrpc(request: Request):
    """JSON-RPC MCP (initialize / tools) — Bearer via middleware, pas le cookie."""
    return await handle_mcp_post(request)


@app.get("/installer-mcp", include_in_schema=False)
def installer_mcp(request: Request):
    """Mode d'emploi du MCP à coller dans une conversation Claude (public)."""
    from fastapi.responses import PlainTextResponse

    from cal_iut.mcp.installation import adresse_publique, page_installation

    hote = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return PlainTextResponse(
        page_installation(adresse_publique(hote)),
        media_type="text/markdown; charset=utf-8",
    )


class _McpSlashFix:
    """Starlette Mount('/mcp') laisse path='' pour POST/GET /mcp sans slash."""

    def __init__(self, app: object) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: object, send: object) -> None:
        if scope.get("type") == "http" and not scope.get("path"):
            scope = {**scope, "path": "/"}
        await self.app(scope, receive, send)


app.mount("/mcp", _McpSlashFix(MCP_ASGI))

if FRONTEND_DIST.exists():
    # Racine de l'app : le frontend React (retour utilisateur 11/08/2026,
    # inverse la décision précédente qui servait la page HTML/JS ici — cf.
    # `/legacy`, conservée). DOIT rester le DERNIER mount/route déclaré dans ce
    # fichier : Starlette essaie les routes dans l'ORDRE D'AJOUT (donc l'ordre
    # du fichier), et `Mount("/")` matche n'importe quel chemin — placé plus
    # tôt, il aurait intercepté `/meta`, `/solve`, `/app-state`, etc. avant
    # qu'elles n'atteignent leur handler Python (bug réel évité ici, pas
    # théorique : c'était la position d'origine du mount avant ce correctif).
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIST), html=True), name="frontend")
