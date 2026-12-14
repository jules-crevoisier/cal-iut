"""Schémas API FastAPI."""

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

# Vérification légère du format, pas RFC5322 complet : suffisante pour
# rejeter une saisie clairement invalide avant qu'elle ne devienne un
# compte `pending_email` inutilisable (cf. revue qualité du 31/08/2026 —
# aucune validation de format n'existait, une adresse malformée passait
# jusqu'à l'échec silencieux de l'envoi Resend). Pas de dépendance
# `email-validator` ajoutée pour ça seul : ce regex suffit au besoin réel.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# « Évènement à horaire libre » — retour Jules 23/09/2026 (Kyllian Bresson :
# « m'ajouter une séance évènement [...] à 13h15 jusqu'à 14h [...] sans
# mettre d'enseignant »). Les six créneaux fixes (8h-9h30 ... 17h-18h30) ne
# couvrent pas 13h15-14h (pause méridienne, entre le créneau 2 et le
# créneau 3) : `heure_debut`/`heure_fin` permettent de le représenter à son
# horaire RÉEL plutôt que de le forcer sur un créneau qui ment.
_RE_HEURE_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _valider_horaire_libre(heure_debut: str | None, heure_fin: str | None) -> None:
    """Partagé par `CreerEvenementRequest` et
    `ModifierSeancePersonnaliseeRequest` : les deux champs vont TOUJOURS
    ensemble (jamais l'un sans l'autre), au format HH:MM, fin strictement
    après début."""
    if (heure_debut is None) != (heure_fin is None):
        raise ValueError(
            "« Heure de début » et « Heure de fin » vont ensemble : remplissez les deux, ou laissez les deux vides."
        )
    if heure_debut is None or heure_fin is None:
        return
    for nom, valeur in (("Heure de début", heure_debut), ("Heure de fin", heure_fin)):
        if not _RE_HEURE_HHMM.match(valeur):
            raise ValueError(f"{nom} invalide ({valeur!r}) — format attendu HH:MM.")
    if heure_fin <= heure_debut:
        raise ValueError("« Heure de fin » doit être après « Heure de début ».")


def _valider_email(valeur: str) -> str:
    valeur = valeur.strip()
    if not _EMAIL_RE.match(valeur):
        raise ValueError("Adresse email invalide.")
    return valeur


class LoginRequest(BaseModel):
    email: str
    password: str


class SignupRequest(BaseModel):
    email: str
    password: str = Field(min_length=10)

    _valider = field_validator("email")(_valider_email)


class SignupResponse(BaseModel):
    status: str


class ForgotPasswordRequest(BaseModel):
    email: str

    _valider = field_validator("email")(_valider_email)


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str = Field(min_length=10)


class MeResponse(BaseModel):
    id: int
    email: str
    role: str
    status: str


class McpKeyResponse(BaseModel):
    id: int
    prefix: str
    # Nom libre donné à la création (« Script agenda », « Appli de Paul »),
    # pour reconnaître une clé sans la révéler. `None` pour les clés
    # d'avant le 29/09/2026.
    nom: str | None = None
    created_at: str
    last_used_at: str | None = None


class McpKeyCreateRequest(BaseModel):
    nom: str | None = Field(default=None, max_length=60)


class McpKeyCreatedResponse(McpKeyResponse):
    token: str


class McpKeyListResponse(BaseModel):
    keys: list[McpKeyResponse]


class AdminUserResponse(BaseModel):
    id: int
    email: str
    role: str
    status: str
    created_at: str
    email_confirmed_at: str | None = None
    activated_at: str | None = None


class AdminUserListResponse(BaseModel):
    users: list[AdminUserResponse]


class AdminUserUpdateRequest(BaseModel):
    # `api` = « Accès API » (29/09/2026, cf. `accounts.ROLE_API`).
    role: Literal["read_only", "edit", "admin", "api"] | None = None
    status: Literal["active", "disabled"] | None = None


class IngestRequest(BaseModel):
    parcours: str | None = None
    semestre: str | None = None
    # Run global multi-parcours (cf. cli.py::SEMESTRE_GROUPS) : "odd" (S1+S3+S5)
    # ou "even" (S2+S4+S6), ingère TOUS les parcours pour ce groupe de
    # semestres concurrents — prioritaire sur parcours/semestre si fourni.
    semestre_group: str | None = None


class SolveRequest(BaseModel):
    parcours: str | None = None
    semestre: str | None = None
    # cf. IngestRequest.semestre_group — doit correspondre au groupe utilisé
    # au dernier /ingest pour donner un résultat cohérent.
    semestre_group: str | None = None
    weeks: int | None = None  # None = calculé depuis le calendrier (cf. default_horizon_weeks)
    optimize_gaps: bool = False
    gap_weight: int = 100
    assign_rooms: bool = True
    # Mode par défaut = résolution en paliers (cf. docs/DATA.md §12.3 : 0/204
    # violations d'ordonnancement et moins de trous que la somme pondérée sur
    # données réelles BUT1-S1, à budget de temps identique). L'ancien mode
    # reste disponible comme filet de sécurité.
    legacy_weighted: bool = False
    # Mode décomposé (ordre -> semaine -> jour/créneau, cf. docs/DATA.md §14) :
    # recommandé pour un run BUT1-S1 complet (~1400 séances), plus fiable que
    # le modèle joint (paliers ou somme pondérée) sur une instance de cette
    # taille. Prioritaire sur `legacy_weighted` si les deux sont à True.
    decomposed: bool = False


class MoveSessionRequest(BaseModel):
    week: int = Field(ge=0)
    day: int = Field(ge=0, le=4)
    slot: int = Field(ge=0, le=5)
    room_id: str | None = None
    lock: bool = False
    force: bool = False


class CreerSeanceRequest(BaseModel):
    """Ajouter une séance à une matière EXISTANTE et la placer dans le même
    geste — retour utilisateur 31/08/2026 : « il va falloir créer un
    système où l'on peut créer des cours pour une matière [...] imaginons
    dans une matière on veuille rajouter un CM éval ou un TD, il faut
    pouvoir le faire ».

    `course_code` doit désigner une matière déjà connue (une entrée de
    `state.courses`) : ce système AJOUTE une séance à un cours existant, il
    n'invente jamais une matière depuis rien. `group_ids` sert aussi à
    retrouver le bon `parcours` quand un code de cours en couvre plusieurs.
    """

    course_code: str
    session_type: str  # "CM" | "TD" | "TP" | "PTUT"
    group_ids: list[str] = Field(min_length=1)
    teacher_codes: list[str] = Field(default_factory=list)
    duration_slots: int = Field(default=1, ge=1, le=4)
    is_eval: bool = False
    note: str | None = None
    # Emplacement — retour utilisateur explicite : un seul écran, la
    # position se choisit dans le même formulaire, pas dans un second temps
    # via glisser-déposer.
    week: int = Field(ge=0)
    day: int = Field(ge=0, le=4)
    slot: int = Field(ge=0, le=5)
    room_id: str | None = None
    force: bool = False


class CreerEvenementRequest(BaseModel):
    """Événement HORS MAQUETTE affiché en clair sur l'EDT (réunion,
    conférence...) — jamais une matière : contrairement à
    `CreerSeanceRequest`, `libelle` invente volontairement un nouveau code
    (aucune entrée `state.courses` requise), puisqu'aucune progression, ni
    volume horaire, ni contrainte d'ordonnancement ne s'y applique jamais.

    Retour utilisateur 07/09/2026 : « il faudrait que l'on créer un module
    WR000Réunion ou WRréunion ou Conférence, pour indiqué sur cal-iut
    l'échange IA en clair sur l'emploi du temps des étudiants S1 ».
    """

    libelle: str = Field(min_length=1)  # ex. "Conférence"
    semestre: str
    group_ids: list[str] = Field(min_length=1)
    teacher_codes: list[str] = Field(default_factory=list)
    duration_slots: int = Field(default=1, ge=1, le=4)
    note: str | None = None
    week: int = Field(ge=0)
    day: int = Field(ge=0, le=4)
    slot: int = Field(ge=0, le=5)
    room_id: str | None = None
    force: bool = False
    # « Évènement à horaire libre » (retour Jules 23/09/2026, Kyllian
    # Bresson : « m'ajouter une séance évènement [...] à 13h15 jusqu'à
    # 14h »). Optionnels, toujours ensemble, format "HH:MM". Un
    # `heure_debut` dans la pause méridienne (>= 12h30 et < 14h) fait
    # basculer la séance en `metadata["pause_midi"]` — cf.
    # `main.py::creer_evenement`.
    heure_debut: str | None = None
    heure_fin: str | None = None

    @model_validator(mode="after")
    def _verifier_horaire(self) -> "CreerEvenementRequest":
        _valider_horaire_libre(self.heure_debut, self.heure_fin)
        return self


class ModifierSeancePersonnaliseeRequest(BaseModel):
    """Modifie une séance personnalisée déjà créée. Tous les champs sont
    optionnels : seuls ceux fournis changent. Fournir `week`/`day`/`slot`
    replace ensemble (les trois ou aucun) et déclenche une revalidation
    complète, exactement comme un déplacement normal."""

    # Matière (retour utilisateur du 30/09/2026 : séances de SAE saisies sous
    # WS103 au lieu de WS102, impossibles à corriger une fois placées). Doit
    # désigner une matière connue ; refusé sur un évènement, qui n'en a pas.
    course_code: str | None = None
    session_type: str | None = None
    group_ids: list[str] | None = None
    teacher_codes: list[str] | None = None
    duration_slots: int | None = Field(default=None, ge=1, le=4)
    is_eval: bool | None = None
    note: str | None = None
    week: int | None = Field(default=None, ge=0)
    day: int | None = Field(default=None, ge=0, le=4)
    slot: int | None = Field(default=None, ge=0, le=5)
    room_id: str | None = None
    force: bool = False
    # Même paire optionnelle que `CreerEvenementRequest` — édite l'horaire
    # réel d'un évènement déjà créé (ex. corriger 13h15 en 13h30).
    heure_debut: str | None = None
    heure_fin: str | None = None
    # Évènement seulement (tâche 16, 07/10/2026, Kyllian Bresson : « rouvrir
    # et modifier un évènement existant [...] avec les mêmes champs que lors
    # de sa création »). `libelle` et `semestre` étaient figés à la création ;
    # `sans_horaire` retire l'horaire libre pour revenir au créneau choisi
    # (l'absence de `heure_debut`/`heure_fin` veut dire « inchangé »).
    libelle: str | None = Field(default=None, min_length=1, max_length=120)
    semestre: str | None = Field(default=None, min_length=1, max_length=10)
    sans_horaire: bool = False

    @model_validator(mode="after")
    def _verifier_horaire(self) -> "ModifierSeancePersonnaliseeRequest":
        _valider_horaire_libre(self.heure_debut, self.heure_fin)
        if self.sans_horaire and self.heure_debut is not None:
            raise ValueError("« sans_horaire » et un horaire libre s'excluent.")
        return self


class PatchSeanceRequest(BaseModel):
    """Overlay maquette : au moins un champ. La durée 3 (et au-delà) est
    refusée en 400 par le handler — pas ici, pour ne pas renvoyer 422."""

    teacher_codes: list[str] | None = None
    session_type: str | None = None
    duration_slots: int | None = None
    week: int | None = None
    day: int | None = None
    slot: int | None = None
    room_id: str | None = None
    is_eval: bool | None = None
    # Note libre de la séance (tâche #30) : `None` = inchangée, chaîne vide
    # = effacée. Valable pour toute séance de maquette.
    note: str | None = Field(default=None, max_length=300)
    force: bool = False


class ChangeRoomRequest(BaseModel):
    """Changement de salle SEULE, à créneau inchangé (`PATCH /placements/
    {id}/salle`) — retour utilisateur 28/08/2026 : « on va vouloir sur la vue
    promo modifier uniquement les salles »."""

    # Chaîne VIDE = retirer la salle (retour utilisateur 29/08/2026 : « s'il
    # n'y a pas la salle de CM disponible il faut laisser la salle vide, elle
    # sera rentrée par la suite »). Une salle absente est un manque visible
    # que l'équipe complète ; une mauvaise salle passe inaperçue jusqu'au jour
    # J.
    room_id: str
    force: bool = False


class CreateRoomRequest(BaseModel):
    """Salle ajoutée à la main (`POST /rooms`) — retour utilisateur
    28/08/2026 : « il se peut que l'on utilise des salles autres que dans le
    bâtiment ». L'`id` n'est pas demandé : il est dérivé du libellé côté
    serveur, une personne qui ajoute « Amphi Descartes » n'a pas à inventer
    un identifiant technique."""

    label: str = Field(min_length=1, max_length=80)
    capacity: int = Field(default=30, ge=1, le=1000)
    # Coché par défaut (retour utilisateur 22/09/2026) — décocher réserve la
    # salle à un usage précis (ex. BU) : elle reste choisissable à la main,
    # jamais retenue seule par le placement automatique. Cf. `Room.
    # placement_auto`.
    placement_auto: bool = True


class UpdateRoomRequest(BaseModel):
    """Modification d'une salle EXISTANTE (`PATCH /rooms/{room_id}`, réservé
    admin) — retour utilisateur 22/09/2026 : « supprimer la BU du placement
    automatique des salles car elle est utilisée pour un seul module ».
    Persistée dans l'overlay `data/state/custom_rooms.json` (cf. `api/
    custom_rooms.py::set_room_override`), y compris pour une salle du
    bâtiment (`rooms.yaml`, jamais réécrit) — survit ainsi à un redéploiement
    sans passer par un correctif de code."""

    placement_auto: bool


class SlotSuggestionResponse(BaseModel):
    week: int
    day: int
    slot: int
    label: str


class ValidationResponse(BaseModel):
    valid: bool
    hard_conflicts: list[str]
    soft_warnings: list[str]
    # Sous-ensemble de `hard_conflicts` que `force` NE PEUT PAS lever
    # (indisponibilite enseignant declaree, verrou PAC/SAE/evenement
    # institutionnel). Ajoute le 29/08/2026 : l'interface proposait
    # « Forcer le deplacement » sur ces obstacles-la aussi, le bouton
    # echouait en 409 et la personne ne comprenait pas pourquoi. Vide =
    # tout ce qui reste est negociable par un humain.
    blocking_conflicts: list[str] = Field(default_factory=list)
    suggestions: list[SlotSuggestionResponse] = Field(default_factory=list)
    suggestions_note: str | None = None


class GroupMeta(BaseModel):
    id: str
    label: str
    parcours: str
    kind: str
    related_ids: list[str] = Field(default_factory=list)
    annee: str | None = None


class RoomMeta(BaseModel):
    id: str
    label: str
    capacity: int
    room_type: str
    # Cf. `Room.placement_auto` — retour utilisateur 22/09/2026.
    placement_auto: bool = True


class YearMeta(BaseModel):
    """Année scolaire = 2 semestres (1→S1/S2, 2→S3/S4, 3→S5/S6)."""

    id: int
    label: str
    semestres: list[str]
    parcours: list[str]


class MetaResponse(BaseModel):
    groups: list[GroupMeta]
    rooms: list[RoomMeta]
    parcours: list[str]
    semestres: list[str]
    years: list[YearMeta] = Field(default_factory=list)


class PlacementResponse(BaseModel):
    session_id: str
    week: int
    day: int
    slot: int
    course_code: str
    course_name: str
    session_type: str
    group_ids: list[str]
    teacher_codes: list[str]
    room_id: str | None = None
    room_label: str | None = None
    # Message à afficher quand une recherche automatique de salle n'a rien
    # trouvé (« Automatique » -> « Sans salle », tâche 33). Absent sinon.
    salle_message: str | None = None
    is_eval: bool = False
    locked: bool = False
    # Absent jusqu'au 27/08/2026 (retour utilisateur : « je vois des cours
    # WSA501D... mais ils ne sont pas en groupe de 3h ») — la Vue Semaine
    # (`TdWeekGrid.tsx`, la vue par défaut) construit sa grille depuis CETTE
    # réponse, pas depuis `/app-state` (qui, lui, porte déjà `dur`) : sans ce
    # champ, une séance de 3h (`duration_slots=2`, ex. WSA501D) n'occupait
    # visuellement qu'UN seul créneau de 1h30, jamais les deux.
    duration_slots: int = 1
    # Même raison que `duration_slots` juste au-dessus, pour le même champ
    # que `export/html_view.py::build_payload` (`row["hor"]`) : la Vue
    # Semaine (`TdWeekGrid.tsx`) construit sa grille depuis CETTE réponse,
    # pas depuis `/app-state`. Un évènement à horaire libre (retour Jules
    # 23/09/2026, présentation PAC 13h15-14h) reste affiché dans sa case de
    # STOCKAGE (créneau 3) ; sans ce champ, rien n'y écrirait son horaire
    # RÉEL. Absent/`None` sur toute séance normale.
    hor: str | None = None
    # `hor` tombe dans la pause méridienne (12h30-14h) : stocké sur le
    # créneau 3, mais à rendre dans la ligne « pause » (tâche 16, 07/10/2026 :
    # la Vue Semaine l'affichait dans la case 14h-15h30).
    midi: bool = False
    # Note libre saisie sur la séance (tâche #30) ; `None` si aucune. Sans ce
    # champ le formulaire de modification repartait d'une note vide et
    # l'écrasait à l'enregistrement.
    note: str | None = None


class NotificationConfigRequest(BaseModel):
    """Reglage des notifications (`PUT /notifications`) — retour utilisateur
    29/08/2026 : « fais en sorte que l'on puisse configurer pour quoi les
    mails partent dans l'interface, et que l'on puisse modifier l'email et en
    ajouter plusieurs en meme temps ». Champs tous optionnels : l'interface
    peut n'envoyer que ce qu'elle modifie."""

    destinataires: list[str] | None = None
    evenements: dict[str, bool] | None = None
    # Fenetre de regroupement. 0 = envoi immediat ; au-dela, les evenements
    # d'une meme rafale sont resumes en un seul mail.
    delai_minutes: int | None = None


class NotificationConfigResponse(BaseModel):
    destinataires: list[str]
    evenements: dict[str, bool]
    delai_minutes: int
    # Libelles des evenements, pour que l'interface n'ait pas a les
    # redupliquer (et a diverger le jour ou l'un change).
    libelles: dict[str, str]
    en_attente: int
    mail_configure: bool
    # Diagnostic PRÉCIS de ce qui manque — sans eux, un message ne citant
    # que RESEND_API_KEY a fait chercher dans la mauvaise direction alors
    # que c'était CAL_IUT_PUBLIC_URL l'absent (retour utilisateur
    # 31/08/2026 : « j'ai bien la key dans le env »). `mail_configure`
    # reste le booléen simple pour le reste du code qui n'a besoin que de
    # oui/non.
    mail_a_la_clef_api: bool
    mail_a_url_publique: bool


class EchangeRequest(BaseModel):
    """Echange de place entre deux seances (`POST /placements/echanger`) —
    retour utilisateur 29/08/2026 : « si l'on fait un glisser-deposer d'un
    cours sur un autre, cela nous propose un echange de cours tout en
    verifiant pareil »."""

    session_a: str
    session_b: str
    force: bool = False


class EchangeResponse(BaseModel):
    placements: list[PlacementResponse]


class QualityResponse(BaseModel):
    total_gaps: int
    isolated_days: int
    eval_days_with_multiple: int
    unbalanced_groups: list[str]
    gaps_by_group: dict[str, int]


class TimetableResponse(BaseModel):
    status: str
    objective_value: int | None
    gap_penalty: int
    placements: list[PlacementResponse]
    quality: QualityResponse | None = None
    run_id: int | None = None


class DiffEntryResponse(BaseModel):
    session_id: str
    course_code: str
    solver_week: int
    solver_day: int
    solver_slot: int
    current_week: int
    current_day: int
    current_slot: int
    changed: bool
    locked: bool


class DiffResponse(BaseModel):
    run_id: int | None
    total: int
    changed_count: int
    entries: list[DiffEntryResponse]


class FeedbackAnalysisResponse(BaseModel):
    patterns: list[str]
    suggestions: dict[str, int]
    top_courses: list[dict[str, object]]
    top_teachers: list[dict[str, object]]
    total_corrections: int


class WeightsResponse(BaseModel):
    weights: dict[str, int]
    reason: str | None = None


class ExceptionCreateRequest(BaseModel):
    kind: str  # "teacher_absence" | "room_unavailable"
    exception_date: str  # ISO "YYYY-MM-DD"
    teacher_code: str | None = None
    room_id: str | None = None
    slots: list[int] | None = None  # None = journée entière
    reason: str | None = None


class ExceptionResponse(BaseModel):
    id: int
    kind: str
    exception_date: str
    teacher_code: str | None = None
    room_id: str | None = None
    slots: list[int] | None = None
    reason: str | None = None
    active: bool = True


_COLONNES_TACHE = ("a_faire", "en_cours", "fait")
# Deux onglets au-dessus du tableau (Jules, dicté 25/09/2026 : « entre les
# affaires par rapport à l'emploi du temps [...] et les affaires à propos de
# la plateforme ») et l'urgence d'une carte (même demande) — cf.
# `db/models.py::Tache.categorie`/`priorite` pour le pourquoi du nullable.
_CATEGORIES_TACHE = ("edt", "plateforme")
_PRIORITES_TACHE = ("normale", "urgente")


def _valider_titre_tache(v: str) -> str:
    v = v.strip()
    if not v:
        raise ValueError("Le titre est obligatoire.")
    return v


def _valider_categorie_tache(v: str | None) -> str | None:
    if v is not None and v not in _CATEGORIES_TACHE:
        raise ValueError('Catégorie invalide — attendu "edt" ou "plateforme".')
    return v


def _valider_priorite_tache(v: str | None) -> str | None:
    if v is not None and v not in _PRIORITES_TACHE:
        raise ValueError('Priorité invalide — attendu "normale" ou "urgente".')
    return v


class TacheCreateRequest(BaseModel):
    """Carte du kanban « Tâches » (22/09/2026) — cf. `db/models.py::Tache`."""

    titre: str = Field(min_length=1, max_length=200)
    description: str | None = None
    colonne: Literal["a_faire", "en_cours", "fait"] = "a_faire"
    ordre: float | None = None
    enseignant_code: str | None = None
    # Qui doit agir (texte libre, ex. « Jules », « Kyllian ») — 25/09/2026.
    concerne: str | None = Field(default=None, max_length=64)
    # Onglet EDT / Plateforme et urgence (25/09/2026) — `mode="before"` sur
    # les validateurs ci-dessous : un message FRANÇAIS doit remplacer le
    # message anglais par défaut de `Literal` sur une valeur inconnue, donc
    # la vérification doit s'exécuter AVANT que pydantic-core ne rejette la
    # valeur de son côté.
    categorie: Literal["edt", "plateforme"] = "edt"
    priorite: Literal["normale", "urgente"] = "normale"
    date_debut: str | None = None  # ISO "YYYY-MM-DD"
    date_fin: str | None = None  # ISO "YYYY-MM-DD" — >= date_debut, cf. main.py

    _valider = field_validator("titre")(_valider_titre_tache)
    _valider_categorie = field_validator("categorie", mode="before")(_valider_categorie_tache)
    _valider_priorite = field_validator("priorite", mode="before")(_valider_priorite_tache)


class TacheUpdateRequest(BaseModel):
    """Mise à jour partielle — `None` = champ non fourni (même convention que
    `PatchSeanceRequest`/`AdminUserUpdateRequest`, pas de distinction entre
    "absent" et "remis à vide" pour les champs optionnels)."""

    titre: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    colonne: Literal["a_faire", "en_cours", "fait"] | None = None
    ordre: float | None = None
    enseignant_code: str | None = None
    concerne: str | None = Field(default=None, max_length=64)
    categorie: Literal["edt", "plateforme"] | None = None
    priorite: Literal["normale", "urgente"] | None = None
    date_debut: str | None = None
    date_fin: str | None = None

    @field_validator("titre")
    @classmethod
    def _valider(cls, v: str | None) -> str | None:
        return _valider_titre_tache(v) if v is not None else v

    _valider_categorie = field_validator("categorie", mode="before")(_valider_categorie_tache)
    _valider_priorite = field_validator("priorite", mode="before")(_valider_priorite_tache)


class ImageTacheResponse(BaseModel):
    """Image jointe à une tâche (30/09/2026) — cf. `api/pieces_jointes.py`."""

    id: int
    nom: str
    type: str  # "image/png" | "image/jpeg" | "image/webp" | "image/gif"
    taille: int  # octets, après nettoyage des métadonnées
    largeur: int | None = None
    hauteur: int | None = None
    cree_par: str
    cree_le: str
    # Adresse de lecture (`GET /taches/{id}/images/{image_id}`), à utiliser
    # telle quelle comme `src` d'une balise `<img>`.
    url: str


class TacheResponse(BaseModel):
    id: int
    titre: str
    description: str | None = None
    colonne: str
    ordre: float
    enseignant_code: str | None = None
    concerne: str | None = None
    categorie: Literal["edt", "plateforme"]
    priorite: Literal["normale", "urgente"]
    date_debut: str | None = None
    date_fin: str | None = None
    cree_par: str
    cree_le: str
    maj_le: str
    fait_le: str | None = None
    images: list[ImageTacheResponse] = []


class RegenRequest(BaseModel):
    week: int = Field(ge=0)
    extend_next: bool = False


class RegenResultResponse(BaseModel):
    status: str
    touched_weeks: list[int]
    placements: list[PlacementResponse]
    message: str = ""


class SeanceAPlacerResponse(BaseModel):
    """Une séance que le solveur n'a pas réussi à placer.

    Elle existe dans les séances à placer mais n'apparaît nulle part dans le
    planning : sans cet inventaire, elle disparaît purement et simplement — le
    planning a l'air complet alors qu'il manque des heures. Les libellés sont
    en clair : la personne qui reprendra ce travail l'an prochain n'a pas à
    savoir ce qu'est un `session_id`.
    """

    session_id: str
    course_code: str
    course_name: str
    session_type: str
    semestre: str
    parcours: str
    annee: str
    duration_slots: int
    duree_libelle: str
    group_ids: list[str]
    groupes_libelles: list[str]
    teacher_codes: list[str]
    enseignants_libelles: list[str]
    sequence_order: int | None = None
    semaines_possibles: list[int] = []
    raison: str = ""
    # Placée en forçant l'ordre pédagogique, pas encore validée — reste
    # listée ici plutôt que de disparaître silencieusement une fois posée
    # (retour utilisateur 28/08/2026 : « il faut le laisser dans la liste
    # pour peut-être revenir en arrière »). `None` = jamais placée du tout ;
    # rempli seulement si `placee_provisoirement` est vrai.
    placee_provisoirement: bool = False
    semaine_actuelle: int | None = None
    jour_actuel: int | None = None
    slot_actuel: int | None = None


class SeancesAPlacerResponse(BaseModel):
    total_a_placer: int
    total_placees: int
    manquantes: list[SeanceAPlacerResponse]
    par_parcours: dict[str, int] = {}
    resume: str = ""


class CreneauLibreResponse(BaseModel):
    week: int
    day: int
    slot: int
    label: str
    date: str = ""
    salle_label: str | None = None
    # Ce qui rend ce créneau meilleur ou moins bon qu'un autre, en clair.
    remarques: list[str] = []


class CreneauxLibresResponse(BaseModel):
    session_id: str
    creneaux: list[CreneauLibreResponse]
    note: str | None = None


class SeancePlaceeAutoResponse(BaseModel):
    session_id: str
    course_code: str
    week: int
    day: int
    slot: int
    date: str = ""


class SeanceRefuseeResponse(BaseModel):
    session_id: str
    course_code: str
    raison: str


class CompletionResponse(BaseModel):
    """Résultat du remplissage automatique du reliquat.

    Le rapport dit toujours ce qui n'a PAS pu être fait, et pourquoi. Un
    remplissage qui annoncerait seulement ses succès laisserait croire le
    planning complet — exactement le défaut qu'il est censé corriger.
    """

    placees: list[SeancePlaceeAutoResponse] = []
    refusees: list[SeanceRefuseeResponse] = []
    resume: str = ""


class TeacherMailPreviewResponse(BaseModel):
    """Une ligne de l'annuaire d'envoi — `email=None` : pas d'adresse connue
    dans `teacher_contacts.yaml`, cet enseignant ne peut pas être sélectionné
    à l'envoi (affiché quand même, pour que l'absence soit visible plutôt que
    silencieuse)."""

    code: str
    name: str
    email: str | None = None
    sent_at: str | None = None
    # Première ouverture détectée via le pixel de suivi. `None` ne prouve
    # PAS que le mail n'a pas été lu : beaucoup de clients mail bloquent
    # les images distantes par défaut (cf. `api/mailer.py::PIXEL_GIF`).
    opened_at: str | None = None


class TeacherMailPreviewListResponse(BaseModel):
    configured: bool
    # Même précision que `NotificationConfigResponse` — retour utilisateur
    # 31/08/2026 : un message qui ne nomme pas la variable manquante fait
    # chercher au mauvais endroit. Pas de défaut, comme `configured` : un
    # oubli à la construction doit échouer bruyamment, jamais laisser
    # croire que tout est en place.
    a_la_clef_api: bool
    a_url_publique: bool
    teachers: list[TeacherMailPreviewResponse] = []


class SendTeacherMailsRequest(BaseModel):
    codes: list[str]


class TeacherMailSendResultResponse(BaseModel):
    code: str
    ok: bool
    error: str | None = None


class SendTeacherMailsResponse(BaseModel):
    results: list[TeacherMailSendResultResponse] = []


class ForcagePedagogiqueResponse(BaseModel):
    """Retour de `POST /placements/{id}/valider` — `etait_en_attente=False` =
    no-op (rien à valider, déjà validé ou jamais forcé)."""

    session_id: str
    etait_en_attente: bool


class CelcatEntreeResponse(BaseModel):
    session_id: str
    course_code: str
    semaine: int
    jour: int
    heure_debut: str
    heure_fin: str
    salle: str | None = None
    groupe: str = ""
    action: str  # "creer" | "modifier" | "inchangee" | "bloquee" | "non_envoyee"
    bloquants: list[str] = []
    # Règle d'envoi (celcat.yaml::regles_envoi) : « sans module (règle
    # WR100BU) », « module du cours (règle PTUT) », « sans module — cours sans
    # code Celcat (règle PTUT) » ; la catégorie imposée (« TD0 », « Projet »)
    # et la remarque telle qu'elle partira. Vides pour une séance ordinaire.
    regle: str = ""
    module: str = ""
    categorie: str = ""
    remarque: str = ""
    # Pourquoi la séance ne part pas, quand action == "non_envoyee".
    motif_non_envoi: str = ""


class CelcatPlanResponse(BaseModel):
    """État de préparation de la saisie Celcat, SANS rien y avoir envoyé."""

    semaines: list[int] = []
    a_creer: int = 0
    a_modifier: int = 0
    a_supprimer: int = 0
    inchangees: int = 0
    bloquees: int = 0
    resume: str = ""
    # Motif -> nombre de séances concernées : c'est ce qui dit quoi
    # compléter dans `data/config/celcat.yaml` avant de pouvoir lancer.
    motifs_blocage: dict[str, int] = {}
    # « Sans code (voulu) » (30/09/2026) : jamais envoyées, pas à corriger.
    non_envoyees: int = 0
    motifs_non_envoi: dict[str, int] = {}
    # Règle d'envoi (libellé, catégorie, remarque, département) -> nombre de
    # séances qui partent par elle.
    regles_envoi: dict[str, int] = {}
    entrees: list[CelcatEntreeResponse] = []
    # Le pilote réel est-il utilisable (Playwright installé, URL renseignée) ?
    pilote_pret: bool = False
    pilote_message: str = ""
    # Les libellés du formulaire de création ont-ils été relevés ? Distinct de
    # `pilote_pret` : Playwright peut être installé et l'écriture rester
    # impossible faute d'avoir vu le formulaire une fois.
    formulaire_releve: bool = False
    formulaire_manques: list[str] = []


class CelcatSaisieRequest(BaseModel):
    """Lancement d'une saisie. Tout y est restrictif par défaut."""

    # Indices solveur, séparés par des virgules. Obligatoire : on saisit par
    # lots (« ajuster le nombre de semaines que l'on met »), jamais l'année
    # entière d'un seul geste.
    semaines: str = Field(min_length=1)
    # Simulation par DÉFAUT : le déroulé complet est rejoué sans navigateur.
    # Écrire dans Celcat doit être demandé explicitement.
    simuler: bool = True
    # Base d'entraînement par défaut côté pilote ; passer à `false` vise la
    # base annuelle réelle, celle dont dépend la paie.
    production: bool = False
    monter_le_vpn: bool = False
    # Les séances sans code (enseignant « 0 », module absent) restent
    # hors du lot ; les autres partent. Défaut False : un oubli ne doit
    # pas pousser un planning à moitié mappé.
    ignorer_bloquees: bool = False


class CelcatSaisieResponse(BaseModel):
    simulee: bool = True
    base: str = ""
    creees: list[str] = []
    modifiees: list[str] = []
    supprimees: list[str] = []
    # (session_id, motif) — une séance qui échoue n'arrête pas les suivantes.
    echecs: list[tuple[str, str]] = []
    interrompu: bool = False
    acces_perdu: bool = False
    resume: str = ""
    # Ce que le pilote a fait, dans l'ordre. Jamais de mot de passe.
    actions: list[str] = []


class CelcatAutoriserCreationRequest(BaseModel):
    """Autoriser (ou retirer l'autorisation de) la création sur une semaine
    CELCAT que le relevé voit encore vide — signalement du 28/09/2026.

    `semaine_celcat` est l'indice du MASQUE Celcat (celui que
    `GET /celcat/comparaison` rend sous `semaine_celcat`), pas l'indice du
    solveur ni la pastille de la grille : c'est lui que le worker compare à
    `semaines_posees`, et mélanger les trois numérotations a déjà coûté cher.
    """

    semaine_celcat: int = Field(ge=0)
    autorisee: bool = True


class CelcatSaisieActiveRequest(BaseModel):
    active: bool


class CelcatWorkerRequest(BaseModel):
    """Met le worker du sidecar en marche ou en pause.

    SÉPARÉ de `CelcatSaisieActiveRequest` : couper la saisie VIDE la file
    d'attente. Une pause ne doit rien détruire — elle rend seulement le VPN,
    partagé avec le compte Celcat de l'équipe.
    """

    actif: bool


class CelcatValiderRequest(BaseModel):
    semaines: list[int]


class CelcatCompteurs(BaseModel):
    created: int = 0
    modified: int = 0
    deleted: int = 0
    blocked: int = 0


class CelcatInstantaneResponse(BaseModel):
    """Ce que le sidecar a relevé dans Celcat, et QUAND.

    L'API ne lit jamais Celcat elle-même (son conteneur n'a ni VPN ni
    navigateur, cf. `celcat/instantane.py`) : elle sert un relevé déposé
    dans le volume partagé. `age_secondes` et `perime` ne sont donc pas des
    détails — sans eux, un relevé de trois heures s'afficherait comme l'état
    courant au moment précis où l'on cherche à vérifier quelque chose.
    """

    evenements: list[dict] = Field(default_factory=list)
    groupes: list[str] = Field(default_factory=list)
    releve_le: str | None = None
    age_secondes: float | None = None
    # Vrai tant qu'aucun relevé n'existe OU qu'il dépasse la cadence de 2 h.
    perime: bool = True
    # Un relevé demandé mais pas encore honoré par le sidecar : permet au
    # bouton d'afficher « relevé demandé… » au lieu de rester inerte.
    demande_en_cours: bool = False
    # Pourquoi le dernier relevé a échoué (VPN, session expirée…) — un
    # instantané vide sans explication renverrait au silence qu'on répare.
    erreur: str | None = None
    # Comptes, toujours servis — même quand `leger` omet les listes : ils
    # disent que le relevé existe sans transporter 790 Ko pour le prouver.
    nb_evenements: int = 0
    nb_groupes: int = 0


class CelcatInstantaneDemandeResponse(BaseModel):
    demande: bool
    message: str


class CelcatComparaisonResponse(BaseModel):
    """Celcat vs cal-iut, séance par séance, pour UNE semaine.

    Porte l'âge du relevé avec les lignes : comparer contre un instantané de
    trois heures en le présentant comme l'état courant serait la faute même
    que cette semaine a servi à réparer.
    """

    semaine: int
    semaine_celcat: int
    # Lundi de la semaine, pour afficher des DATES plutôt qu'un numéro : « lundi
    # 07/09 » se vérifie d'un coup d'oeil, « semaine 1 » demande de compter.
    lundi: str | None = None
    releve_le: str | None = None
    age_secondes: float | None = None
    perime: bool = True
    # Dernière erreur de lecture de Celcat, s'il y en a une (le relevé affiché
    # est alors le dernier réussi, avec sa date).
    erreur: str | None = None
    lignes: list[dict] = Field(default_factory=list)


class CelcatCorrigerResponse(BaseModel):
    """Ce que « Tout corriger » a ENFILÉ — pas ce qui est écrit.

    Le bouton n'écrit pas dans Celcat : il pose des jobs que le worker
    consomme avec ses garde-fous. Le compte rendu doit donc parler de ce qui
    est mis en file, jamais laisser croire que Celcat est déjà à jour.
    """

    modifications: int = 0
    creations: int = 0
    suppressions: int = 0
    total: int = 0
    # Séances sans équivalent module dans Celcat (BU, évènements officiels) :
    # comptées à part, jamais enfilées.
    hors_celcat: int = 0
    # Suppressions volontairement laissées de côté (`supprimer=false`), quand
    # quelqu'un travaille dans Celcat en même temps. Comptées à part : « aucune
    # suppression à faire » et « des suppressions épargnées » se lisent pareil
    # si on ne le dit pas.
    suppressions_ignorees: int = 0
    # Ce qui etait DEJA en file, donc non rajoute. `enfiler` dedoublonne en
    # silence : recliquer sur « Corriger » reaffichait « 12 corrections mises
    # en file » alors que zero job avait ete ajoute. C est precisement ce
    # compte rendu faux qui poussait a recliquer, a des heures differentes,
    # en croyant que rien n etait parti (retour utilisateur, 16/09/2026).
    deja_en_file: int = 0
    # Les ecarts qu on n a PAS su traduire en job, avec leur raison. Ils
    # tombaient jusqu ici dans un `continue` muet : l ecran annoncait neuf
    # ecarts et cinq corrections, et rien n expliquait les quatre autres.
    abandonnes: list[dict] = Field(default_factory=list)
    # Le compte rendu lisible. Il était CONSTRUIT par l'endpoint depuis
    # toujours, mais absent du schéma : Pydantic le supprimait donc à la
    # sérialisation, et l'écran affichait `undefined` après chaque
    # « Corriger » (trouvé le 08/09/2026 en écrivant le test du mode « sans
    # supprimer »). Un message que personne ne voit ne vaut pas mieux que
    # pas de message.
    message: str = ""


class CelcatResyncResponse(CelcatCorrigerResponse):
    """Ce qu'une resynchronisation a JETÉ, et ce qu'elle a reconstruit.

    `retires` compte autant que le reste : c'est la mesure de l'écart entre
    ce que la file croyait devoir faire et ce qui diverge réellement — 409
    créations en file pour 60 séances absentes, le 08/09/2026.
    """

    semaines: list[int] = Field(default_factory=list)
    retires: int = 0
    message: str = ""


class CelcatMappingEntree(BaseModel):
    """Une correspondance ajoutée depuis l'écran, avec son origine."""

    cle: str
    valeur: str
    ajoute_le: str | None = None
    ajoute_par: str = ""


class CelcatMappingsResponse(BaseModel):
    """Ce que l'écran peut compléter, et ce qui bloque faute de l'être.

    `manquants` est le point : une liste de correspondances vide ne dit pas
    s'il manque quelque chose. Les séances réellement bloquées, avec leur
    motif, disent quoi mapper — et se lisent sans ouvrir `docker logs`.
    """

    salles: list[CelcatMappingEntree] = Field(default_factory=list)
    enseignants: list[CelcatMappingEntree] = Field(default_factory=list)
    # Code de cours -> code module Celcat (`TSB…`), 29/09/2026.
    matieres: list[CelcatMappingEntree] = Field(default_factory=list)
    # Codes modules relevés (`celcat_matieres.yaml`) : les seuls que
    # l'écriture sait retrouver — la saisie est limitée à eux.
    matieres_celcat: list[str] = Field(default_factory=list)
    # Les valeurs que Celcat connaît vraiment, relevées sur l'instantané :
    # choisir dans une liste réelle vaut mieux que saisir un nom au jugé.
    salles_celcat: list[str] = Field(default_factory=list)
    manquants: list[dict] = Field(default_factory=list)
    # Ce qui bloque sur d'AUTRES semaines. Compté, jamais tu : filtrer trente
    # blocages à six sans le dire ferait croire que les autres sont réglés.
    bloques_autres_semaines: int = 0


class CelcatMappingRequest(BaseModel):
    famille: str
    cle: str
    valeur: str


class CelcatFileResponse(BaseModel):
    """Ce qui attend, et ce que le worker a fait en dernier.

    Deux informations qui ne disent PAS la même chose : la file dit ce qui
    reste à faire, le dernier passage dit si quelque chose avance. Une file
    de 38 jobs « depuis 2 secondes » et « depuis 3 heures » n'appellent pas
    le même geste — et c'est cette distinction manquante qui a laissé passer
    trois jours de panne silencieuse.
    """

    en_attente: int = 0
    par_action: dict[str, int] = Field(default_factory=dict)
    # Dernier passage du worker.
    passe_le: str | None = None
    age_secondes: float | None = None
    reussis: int = 0
    echecs: int = 0
    ignores: int = 0
    # Jobs en attente d'une semaine posée dans Celcat (consigne du
    # 08/09/2026). Distingué des échecs à l'écran : une file qui ne descend
    # pas parce qu'elle ATTEND l'équipe et une file qui ne descend pas parce
    # qu'elle ÉCHOUE appellent des gestes opposés.
    differes: int = 0
    resume: str = ""


class CelcatCorrectionEnCoursResponse(BaseModel):
    """Une correction encore en vol pour une semaine, retrouvée après avoir
    quitté l'onglet Celcat puis y être revenu (retour utilisateur du
    25/09/2026). L'état vit côté SERVEUR — Jules et Kyllian travaillent
    depuis des postes différents, et c'est le MÊME worker qu'ils attendent.

    `etat` :
    - "absente" : rien en file pour cette semaine, ou déjà résolu ;
    - "en_cours" : mise en file, en attente du worker et/ou d'un relevé frais ;
    - "termine" : le worker est repassé ET un relevé plus récent est arrivé ;
    - "expire" : le délai généreux (45 min) a couru sans conclure — les jobs
      restent en file, seul CE SUIVI a cessé d'être fiable.
    """

    semaine: int
    etat: str
    mise_en_file_le: str | None = None
    par: str = ""
    total: int = 0
    message: str = ""


class CelcatEtatResponse(BaseModel):
    saisie_active: bool
    semaines_validees: list[int] = []
    semaines_passees: list[int] = []
    # Le worker du sidecar tourne-t-il ? Vrai par défaut.
    worker_actif: bool = True
    semaines_lancees: list[int] = []
    # Semaines CELCAT (indices du masque) autorisées à la création par un
    # humain alors que le relevé les voit vides — cf. `etat._vide`, 28/09/2026.
    semaines_creation_autorisee: list[int] = []
    # Chips 1..30 (S1) dont plus AUCUNE séance ne pourrait encore atterrir —
    # retour utilisateur 03/09/2026 : "si la semaine 1 est entièrement
    # placée on la met comme placée". Calculé par différence, comme
    # `/placements/manquantes` : jamais garanti par le solveur seul.
    semaines_completes: list[int] = []
    valide_le: str | None = None
    dernier_job: dict[str, str] | None = None
    # Dernière fois qu'une modification faite dans l'appli a été RÉELLEMENT
    # appliquée dans Celcat (dernier `created`/`modified`/`deleted` du
    # journal — `blocked` exclu, ça n'a rien changé côté Celcat). Retour
    # utilisateur (03/09/2026) : « on voudrait la dernière fois qu'une
    # modification faite dans l'app a été appliquée dans Celcat » —
    # `valide_le`/`dernier_job` ne mesurent que des ACTIONS ADMIN (valider un
    # lot, lancer le job), jamais une écriture réelle confirmée.
    derniere_ecriture_celcat: str | None = None
    compteurs: CelcatCompteurs = CelcatCompteurs()
    # Interrupteur des règles d'envoi (WR100BU, PTUT) : variable
    # d'environnement `CAL_IUT_REGLES_ENVOI`, `off` par défaut.
    regles_envoi_actives: bool = False
    variable_regles_envoi: str = "CAL_IUT_REGLES_ENVOI"
    worker_ok: bool = True


class CelcatExtraActionResponse(BaseModel):
    statut: str
    session_id: str | None = None


class SaeJourResponse(BaseModel):
    semaine: int
    jour: int


class SaeFenetreResponse(BaseModel):
    """Une fenêtre SAE (projet/éval sur plusieurs jours COMPLETS, sans salle
    ni horaire précis — cf. `ingestion/planning_loader.py::SaeWindow`).
    Retour utilisateur 07/09/2026 : « les SAE, il faut que ça remonte » —
    un simple repère informatif sur l'EDT, jamais une réservation de
    créneau : de vraies séances (WS*) viendront s'y placer plus tard."""

    course_code: str
    label: str
    parcours: str | None = None
    group_labels: list[str] | None = None
    jours: list[SaeJourResponse]


class CalendrierSaeResponse(BaseModel):
    fenetres: list[SaeFenetreResponse]


class CelcatJournalLigne(BaseModel):
    """Une correspondance session_id ↔ event_id/group_id déjà constatée en
    direct sur Celcat — jamais un appel RPC ici, seulement la fusion dans le
    journal local (`data/state/celcat_sync.json`)."""

    session_id: str
    event_id: int | None = None
    group_id: int | None = None
    semaine: int | None = None
    signature: str | None = None


class CelcatJournalReconcilierRequest(BaseModel):
    # Retour utilisateur 07/09/2026 : une saisie poussée depuis une AUTRE
    # machine (via `pousser_manquants_celcat.py`) n'écrit que le journal
    # LOCAL à cette machine — jamais celui de la prod, qui reste vide côté
    # `event_id` et fait donc partir tout déplacement ultérieur en "create"
    # (doublon) plutôt qu'en "update". Cet endpoint comble ce trou : il fusionne
    # des lignes déjà connues (constatées ailleurs) dans le journal de CETTE
    # instance, sans jamais écraser une entrée déjà présente.
    lignes: list[CelcatJournalLigne]


class CelcatJournalReconcilierResponse(BaseModel):
    fusionnees: int
    deja_presentes: int
    ignorees: list[str] = []


# ── Sauvegardes JSON datées (item B, 22/09/2026) ──
# Todo : « Avoir un fichier JSON backup des semaines et séances placées à une
# date précise ». Cf. `api/sauvegardes.py` pour le format complet du fichier
# téléchargé (`GET /sauvegardes/{date}`, hors schéma Pydantic — servi tel
# quel comme fichier) ; ces deux schémas ne couvrent que la LISTE.


class SauvegardeMeta(BaseModel):
    """Une ligne de `GET /sauvegardes` — jamais le contenu complet du
    fichier (potentiellement des milliers de placements), juste de quoi
    peupler la liste et proposer le téléchargement."""

    date: str  # AAAA-MM-JJ
    taille_octets: int
    nb_placements: int


class SauvegardeListResponse(BaseModel):
    sauvegardes: list[SauvegardeMeta]


# ── Doublons salle / enseignant (retour Kyllian Bresson 25/09/2026) ──
# Cf. `api/doublons.py` pour le calcul — module pur, ces schémas n'en sont
# que la coquille HTTP.


class DoublonSeanceResponse(BaseModel):
    session_id: str
    course_code: str
    groupes: list[str]
    salle: str | None = None
    enseignants: list[str]


class DoublonResponse(BaseModel):
    semaine: int
    jour: int
    creneau: int
    type: Literal["salle", "enseignant"]
    ressource: str
    seances: list[DoublonSeanceResponse]


class DoublonsListResponse(BaseModel):
    doublons: list[DoublonResponse]


# ── Contrôle hebdomadaire des doublons (Jules Crevoisier, 25/09/2026) ──
# « on veut faire quelque chose qui vérifie chaque semaine [...] » — cf.
# `api/controle_doublons_hebdo.py` pour la logique (filet une fois par
# semaine ISO + historique borné), ces schémas n'en sont que la coquille HTTP.


class DoublonHebdoRunResponse(BaseModel):
    date: str  # AAAA-MM-JJ, jour calendaire du contrôle
    semaine_iso: str  # AAAA-Www, ex. « 2026-W39 »
    genere_le: str
    total: int
    par_type: dict[str, int]
    doublons: list[DoublonResponse]
    nouveaux: list[DoublonResponse]
    resolus: list[DoublonResponse]
    premier_controle: bool


class DoublonHebdoResponse(BaseModel):
    """`GET /controles/doublons/hebdo` — `dernier` est `None` tant qu'aucun
    contrôle n'a encore tourné (ni filet automatique, ni « Vérifier
    maintenant »)."""

    dernier: DoublonHebdoRunResponse | None = None


class LissageRequest(BaseModel):
    """Demande de lissage d'un parcours (cf. `api/lissage.py`)."""

    parcours: str = "BUT3-DEV-FC"
    # Index solveur des semaines à traiter ; absent = toutes les semaines futures.
    semaines: list[int] | None = None
    # Une ressource (WR*) peut changer de semaine si l'ordre pédagogique et la
    # présence le permettent ; les SAE restent toujours dans leur semaine.
    entre_semaines: bool = True
    temps_max_s: float = Field(default=90.0, ge=5.0, le=600.0)


class LissageApplicationRequest(BaseModel):
    # Séances de la proposition à NE PAS déplacer (décochées à l'écran).
    exclure: list[str] = Field(default_factory=list)


# ── Anti-aspiration (29/09/2026, cf. api/anti_aspiration.py et
# docs/ANTI-ASPIRATION.md) — écran d'admin « Trafic » ──


class BudgetTraficResponse(BaseModel):
    categorie: str
    nombre: int
    periode_s: float
    rafale: int
    description: str


class BannissementResponse(BaseModel):
    seuil: int
    fenetre_s: float
    duree_s: float


class ProtectionsResponse(BaseModel):
    """Protections toujours actives (liste de blocage, bannissement sur
    refus d'accès répétés, comptage) — distinctes de la limitation de débit
    (`mode`)."""

    actives: bool
    variable: str
    refus_actif: bool
    refus_variable: str
    refus_seuil: int
    refus_fenetre_s: float
    refus_duree_s: float


class CheminTraficResponse(BaseModel):
    chemin: str
    nb: int


class ClientTraficResponse(BaseModel):
    ip: str
    requetes: int
    requetes_15min: int
    requetes_1h: int
    requetes_24h: int
    part_publique: float
    depassements: int
    refus_403: int
    # 401/403 rendus par l'application (routes fermées) — ce que compte le
    # bannissement sur refus d'accès répétés.
    refus_acces: int = 0
    user_agent: str
    user_agents_distincts: int
    chemins: list[CheminTraficResponse]
    categorie: str
    compte_id: int | None = None
    compte_email: str | None = None
    liens_distincts: int
    dernier_passage: str
    blocage_id: str | None = None


class ResumeTraficResponse(BaseModel):
    requetes: int
    clients: int
    depassements: int
    refus_403: int
    refus_acces: int = 0
    ip_bloquees: int


class TraficResponse(BaseModel):
    mode: Literal["off", "observe", "enforce"]
    variable: str
    comptage_actif: bool
    fenetre: Literal["15min", "1h", "24h"]
    genere_le: str
    protections: ProtectionsResponse
    budgets: list[BudgetTraficResponse]
    bannissement: BannissementResponse
    exemptes: list[str]
    resume: ResumeTraficResponse
    clients: list[ClientTraficResponse]


class BlocageResponse(BaseModel):
    id: str
    type: Literal["ip", "cidr", "user_agent"]
    valeur: str
    motif: str
    auteur: str
    cree_le: str
    expire_le: str | None = None
    automatique: bool = False
    source: Literal["manuel", "refus", "debit"] = "manuel"


class BlocageListResponse(BaseModel):
    mode: Literal["off", "observe", "enforce"]
    blocages: list[BlocageResponse]


class BlocageCreateRequest(BaseModel):
    type: Literal["ip", "cidr", "user_agent"]
    valeur: str = Field(min_length=1, max_length=200)
    motif: str = Field(default="", max_length=200)
    # "1h", "24h", "7j"... ; absent ou null = permanent.
    duree: str | None = Field(default=None, max_length=20)
    # Le blocage viserait l'administrateur lui-même (son IP, sa plage ou son
    # navigateur) : refusé sauf confirmation explicite.
    forcer: bool = False
