"""Point d'entrée CLI."""

import argparse
import os
import json
import sys
from pathlib import Path

from cal_iut.ingestion.config_loader import (
    load_groups,
    load_objective_weights,
    load_room_assignment_rules,
    load_rooms,
    load_teacher_availability,
    load_teacher_duos,
)
from cal_iut.ingestion.fetch import fetch_all_exports_sync, save_exports
from cal_iut.ingestion.pipeline import SEMESTRE_GROUP_ANCHOR, SEMESTRE_GROUPS, run_ingestion
from cal_iut.models.session import SessionToPlace
from cal_iut.models.timetable import DAYS_PER_WEEK, SLOTS_PER_DAY
from cal_iut.solver.cpsat import SolverConfig, TimetableSolver
from cal_iut.solver.quality import compute_quality
from cal_iut.solver.rooms import assign_rooms, parse_room_rules


def _default_config_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "data" / "config"


def _default_output_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "data" / "generated"


def _salles_du_calcul(config_dir: Path) -> list:
    """Les salles que la génération peut attribuer : celles du bâtiment,
    plus celles ajoutées depuis l'interface, avec le choix « placement
    automatique » fait à l'écran. Avant le 17/11/2026 le calcul ne lisait
    que `rooms.yaml` : une salle ajoutée ou écartée à l'écran ne comptait
    que pour les retouches, pas pour une nouvelle génération."""
    from cal_iut.api import custom_rooms
    from cal_iut.celcat.fichiers import FichierEtatIllisible

    salles = load_rooms(config_dir)
    try:
        return custom_rooms.merge_into(salles)
    except FichierEtatIllisible:
        return salles


def _salles_deja_prises(config_dir: Path, calendar, semestre: str | None) -> dict[str, set[int]]:
    """Salles réservées par des tiers (écran Réglages) et salles prises dans
    Celcat (autres départements, cours restants), en créneaux comptés depuis
    le début du semestre calculé — le repère des placements du calcul.

    Avant le 30/11/2026 les réservations saisies étaient comptées depuis la
    rentrée, quel que soit le semestre : au semestre pair elles tombaient
    cinq mois trop tôt et n'étaient donc jamais respectées."""
    from types import SimpleNamespace

    from cal_iut.api.occupations_externes import reservations_effectives
    from cal_iut.calendar.academic import semester_week_offset
    from cal_iut.ingestion.config_loader import load_room_reservations

    decalage = semester_week_offset(calendar, semestre) if (calendar is not None and semestre) else 0
    reservees = load_room_reservations(config_dir, calendar, decalage)
    return reservations_effectives(SimpleNamespace(calendar=calendar, room_reservations=reservees), semestre)


def cmd_fetch(args: argparse.Namespace) -> int:
    output = Path(args.output)
    maquette, progression = fetch_all_exports_sync()
    save_exports(output, maquette, progression)
    print(f"Exports saved to {output}")
    print(f"  maquette: {len(maquette)} matières")
    print(f"  progression: {len(progression)} matières")
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    config_dir = Path(args.config_dir)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    maquette = progression = None
    if args.from_cache:
        cache = Path(args.from_cache)
        maquette = json.loads((cache / "maquette.json").read_text(encoding="utf-8"))
        progression = json.loads((cache / "progression.json").read_text(encoding="utf-8"))

    result = run_ingestion(
        config_dir,
        maquette=maquette,
        progression=progression,
        parcours=args.parcours,
        semestre=args.semestre,
        semestre_group=getattr(args, "semestre_group", None),
    )

    courses_path = output_dir / "courses.json"
    sessions_path = output_dir / "sessions.json"
    stats_path = output_dir / "stats.json"

    courses_path.write_text(
        json.dumps([c.model_dump() for c in result.courses], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    sessions_path.write_text(
        json.dumps([s.model_dump() for s in result.sessions], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    stats_path.write_text(
        json.dumps(result.stats, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print("Ingestion complete.")
    for key, value in result.stats.items():
        print(f"  {key}: {value}")
    print(f"\nOutput:\n  {courses_path}\n  {sessions_path}\n  {stats_path}")
    return 0


def _construire_etat_pour_completion(racine: Path):
    """Construit l'`AppState` utilisé par `cmd_completer` — MÊME assemblage
    que `api/main.py::startup()`, factorisé pour être testable sans lancer une
    complétion complète (potentiellement des dizaines de minutes).

    Historique (27/08/2026) : une première version de `cmd_completer`
    chargeait `teacher_availability.yaml` SEUL, sans le fusionner avec les
    contraintes réelles extraites du CSV établissement (`load_all_constraints`
    -> `merge_teacher_availability`) — elle ne voyait alors qu'une poignée
    d'indisponibilités illustratives au lieu des 23 enseignants réellement
    contraints. Trouvé en auditant un run complété par cette commande : 90
    séances placées sur des créneaux que l'enseignant avait pourtant
    explicitement déclarés indisponibles, silencieusement. Même défaut pour
    `student_presences` (semaines de présence IUT des alternants FC), absent
    de l'ancienne version.
    """
    from cal_iut.api.state import get_state
    from cal_iut.ingestion.config_loader import (
        load_groups,
        load_room_assignment_rules,
        load_room_reservations,
        load_rooms,
        load_teacher_availability,
        load_teacher_duos,
    )
    from cal_iut.ingestion.constraints_loader import (
        augment_teacher_availability_with_sae_supervision as _augment_sae,
    )
    from cal_iut.ingestion.constraints_loader import load_all_constraints, merge_teacher_availability
    from cal_iut.ingestion.pipeline import SEMESTRE_GROUPS
    from cal_iut.ingestion.planning_loader import (
        load_mmi_planning_for_semestres,
        sae_supervisor_dates_by_teacher,
    )
    from cal_iut.solver.rooms import parse_room_rules

    config = racine / "data" / "config"
    bundle = load_all_constraints(racine)

    etat = get_state()
    etat.config_dir = config
    etat.groups = load_groups(config)
    etat.rooms = load_rooms(config)
    etat.room_rules = parse_room_rules(load_room_assignment_rules(config))
    etat.calendar = bundle.calendar
    etat.student_presences = bundle.student_presences
    etat.current_run_id = None
    etat.teacher_availability = merge_teacher_availability(load_teacher_availability(config), bundle.teachers)

    # Supervision SAE = très peu disponible ces jours-là pour un cours
    # classique (même mécanisme que `api/main.py::startup()`, docs/DATA.md
    # §48.2/§49) — sur TOUS les semestres connus, pas seulement celui du
    # fichier traité, par cohérence avec l'application.
    tous_semestres = sorted({s for grp in SEMESTRE_GROUPS.values() for s in grp})
    planning_tout = load_mmi_planning_for_semestres(racine, tous_semestres)
    dates_supervision = sae_supervisor_dates_by_teacher(planning_tout)
    etat.teacher_availability = _augment_sae(etat.teacher_availability, dates_supervision)
    etat.room_reservations = load_room_reservations(config, etat.calendar)
    etat.teacher_duos = load_teacher_duos(config)
    etat.corrections = []
    etat.courses = []
    return etat


def cmd_completer(args: argparse.Namespace) -> int:
    """Poser les séances qu'un run a laissées de côté, sans lancer de serveur.

    Le solveur ne place pas tout : le reliquat bute sur des combinaisons
    infaisables *dans la semaine que l'étage 2 leur a assignée*, pas sur une
    impossibilité absolue — sur le run réel, la quasi-totalité de ces séances
    a un créneau parfaitement valable ailleurs dans le semestre
    (cf. docs/DATA.md §66).

    Même moteur que le bouton « Tout placer automatiquement » de l'application,
    utilisable en ligne de commande pour enchaîner génération et complétion
    dans un script.
    """
    import json as _json

    from cal_iut.api.main import app as _app
    from cal_iut.models.session import SessionToPlace
    from cal_iut.solver.rooms import PlacedSessionWithRoom

    try:
        from fastapi.testclient import TestClient
    except ImportError:  # pragma: no cover - dépendance présente en pratique
        print("fastapi/httpx requis pour cette commande.")
        return 1

    racine = Path(__file__).resolve().parents[2]
    genere = racine / "data" / "generated"

    chemin = Path(args.timetable)
    if not chemin.exists():
        print(f"Emploi du temps introuvable : {chemin}")
        return 1
    fichier_seances = genere / "sessions.json"
    if not fichier_seances.exists():
        print("data/generated/sessions.json manquant — lancez d'abord `cal-iut ingest`.")
        return 1

    seances = [SessionToPlace(**s) for s in _json.loads(fichier_seances.read_text(encoding="utf-8"))]
    donnees = _json.loads(chemin.read_text(encoding="utf-8"))

    etat = _construire_etat_pour_completion(racine)
    etat.sessions = seances
    etat.sessions_by_id = {s.id: s for s in seances}
    etat.timetable = [
        PlacedSessionWithRoom(
            session_id=p["session_id"], week=p["week"], day=p["day"], slot=p["slot"],
            course_code=p["course_code"], group_ids=p["group_ids"],
            teacher_codes=p["teacher_codes"],
            room_id=p.get("room_id"), room_label=p.get("room_label"),
        )
        for p in donnees.get("placements", [])
    ]

    client = TestClient(_app)
    avant = len(etat.timetable)
    rapport = client.post("/placements/completer").json()

    print()
    print("COMPLÉTION DU PLANNING")
    print("=" * 70)
    print(f"  avant  : {avant} séances placées")
    print(f"  {rapport['resume']}")
    print(f"  après  : {len(etat.timetable)} séances placées sur {len(seances)}")

    if rapport["refusees"]:
        from collections import Counter

        print()
        print("  Restent à traiter à la main (onglet « À placer ») :")
        for motif, nombre in Counter(r["raison"] for r in rapport["refusees"]).most_common():
            print(f"    {nombre:4d}  {motif}")

    sortie = Path(args.output) if args.output else chemin
    donnees["placements"] = [
        {
            "session_id": p.session_id, "week": p.week, "day": p.day, "slot": p.slot,
            "course_code": p.course_code, "group_ids": p.group_ids,
            "teacher_codes": p.teacher_codes,
            "room_id": p.room_id, "room_label": p.room_label,
        }
        for p in etat.timetable
    ]
    sortie.write_text(_json.dumps(donnees, ensure_ascii=False), encoding="utf-8")
    print()
    print(f"  écrit : {sortie}")
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    """Audit complet sans lancer le solveur (cf. `cal_iut.audit`)."""
    from cal_iut.audit import run_audit

    project_root = Path(args.project_root) if args.project_root else Path(__file__).resolve().parents[2]
    timetable = Path(args.timetable) if args.timetable else None
    report = run_audit(
        project_root,
        timetable_path=timetable,
        weeks=args.weeks,
        fi_max_week=args.fi_max_week,
        semestre_group=args.semestre_group,
    )
    if args.json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.to_text(show_ok=args.tout))
    # Code de sortie exploitable en CI : 1 dès qu'une erreur bloquante existe.
    return 1 if report.erreurs() else 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """« Est-ce que tout est en place ? » — cf. `cal_iut.onboarding.doctor`."""
    from cal_iut.onboarding import run_doctor

    project_root = Path(args.project_root) if args.project_root else Path(__file__).resolve().parents[2]
    checks, etapes = run_doctor(project_root)

    print()
    print("ÉTAT DE L'INSTALLATION")
    print("=" * 70)
    for c in checks:
        marque = "[OK]  " if c.ok else ("[KO]  " if c.bloquant else "[~]   ")
        print(f"{marque} {c.libelle:38s} {c.detail}")
        if not c.ok and c.action:
            print(f"       -> {c.action}")
    print()
    print("=" * 70)
    for ligne in etapes:
        print(ligne)
    print()
    return 0 if all(c.ok or not c.bloquant for c in checks) else 1


def cmd_regles(args: argparse.Namespace) -> int:
    """Liste en français les règles métier actuellement déclarées."""
    from cal_iut.onboarding import inventorier

    project_root = Path(args.project_root) if args.project_root else Path(__file__).resolve().parents[2]
    inventaire = inventorier(project_root)
    if args.json:
        print(json.dumps(
            [
                {"categorie": r.categorie, "resume": r.resume, "raison": r.raison, "ou": r.ou}
                for r in inventaire.regles
            ],
            ensure_ascii=False, indent=2,
        ))
    else:
        print(inventaire.to_text())
    return 0


def cmd_refresh(args: argparse.Namespace) -> int:
    """Récupère maquette + progression officielles et montre ce qui change."""
    from cal_iut.onboarding import refresh_sources

    project_root = Path(args.project_root) if args.project_root else Path(__file__).resolve().parents[2]
    depuis = Path(args.depuis) if args.depuis else None
    resumes, messages = refresh_sources(project_root, ecrire=args.ecrire, depuis_fichiers=depuis)

    print()
    for m in messages:
        print(m)
    if resumes:
        print()
        print("CE QUI CHANGE")
        print("=" * 70)
        for r in resumes:
            print(r.to_text())
    if any(m.startswith("ERREUR") for m in messages):
        return 1
    print()
    if args.ecrire:
        print("À FAIRE MAINTENANT :")
        print("  1. python scripts/build_contraintes.py    -> régénérer les contraintes")
        print("  2. cal-iut ingest --semestre-group odd    -> préparer les séances")
        print("  3. cal-iut audit                          -> vérifier avant de résoudre")
    print()
    return 0


def cmd_annee(args: argparse.Namespace) -> int:
    """Déroule toute la chaîne, en s'arrêtant à la première étape qui coince.

    Une seule commande à retenir pour produire un emploi du temps complet. Chaque
    étape annonce ce qu'elle fait ; un échec dit quoi corriger plutôt que de
    laisser une trace Python.
    """
    import subprocess

    project_root = Path(args.project_root) if args.project_root else Path(__file__).resolve().parents[2]
    py = sys.executable

    etapes: list[tuple[str, list[str]]] = []
    if not args.sans_build:
        etapes.append((
            "Régénérer les contraintes depuis les fichiers sources",
            [py, str(project_root / "scripts" / "build_contraintes.py")],
        ))
    etapes.append((
        "Préparer les séances à placer",
        [py, "-m", "cal_iut.cli", "ingest", "--semestre-group", args.semestre_group],
    ))
    etapes.append((
        "Vérifier les données avant de résoudre",
        [py, "-m", "cal_iut.cli", "audit", "--semestre-group", args.semestre_group],
    ))
    etapes.append((
        f"Construire l'emploi du temps (jusqu'à {args.runs} tentatives)",
        [py, str(project_root / "scripts" / "solve_until_ok.py"),
         "--max-runs", str(args.runs), "--max-hours", str(args.heures),
         "--semestre-group", args.semestre_group],
    ))

    for numero, (libelle, cmd) in enumerate(etapes, start=1):
        print()
        print("=" * 70)
        print(f"ÉTAPE {numero}/{len(etapes)} — {libelle}")
        print("=" * 70, flush=True)
        code = subprocess.call(cmd, cwd=project_root)
        if code != 0 and "audit" in cmd:
            # L'audit signale des problèmes de données : on s'arrête, mais en
            # expliquant que ce n'est pas une panne de l'outil.
            print()
            print("ARRÊT : l'audit a trouvé des erreurs bloquantes (voir ci-dessus).")
            print("Chaque ligne [ERREUR] dit quoi corriger. Corrigez, puis relancez")
            print("`cal-iut annee`. Pour passer outre volontairement : --sans-audit")
            if not args.sans_audit:
                return 1
        elif code != 0:
            print()
            print(f"ARRÊT : l'étape « {libelle} » a échoué.")
            print("Lancez `cal-iut doctor` pour savoir ce qui manque.")
            return code

    print()
    print("=" * 70)
    print("TERMINÉ. Emploi du temps dans data/generated/timetable_best.json")
    print("  - le visualiser      : cal-iut serve")
    print("  - l'envoyer par mail : cal-iut export --format html --output planning.html")
    print("  - le vérifier        : cal-iut audit --timetable data/generated/timetable_best.json")
    print("=" * 70)
    return 0


def _load_sessions(path: Path, args: argparse.Namespace) -> list[SessionToPlace]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    sessions = [SessionToPlace.model_validate(s) for s in raw]
    if args.limit:
        sessions = sessions[: args.limit]
    if args.course:
        sessions = [s for s in sessions if s.course_code == args.course]
    return sessions


def cmd_solve(args: argparse.Namespace) -> int:
    sessions_path = Path(args.sessions)
    if not sessions_path.exists():
        print(f"Sessions file not found: {sessions_path}", file=sys.stderr)
        print("Run: cal-iut ingest --parcours BUT1 --semestre S1", file=sys.stderr)
        return 1

    config_dir = Path(args.config_dir)
    sessions = _load_sessions(sessions_path, args)
    weights = load_objective_weights(config_dir)
    teacher_avail = load_teacher_availability(config_dir)

    from cal_iut.ingestion.constraints_loader import (
        load_all_constraints,
        merge_teacher_availability,
    )

    project_root = config_dir.parents[1]
    bundle = load_all_constraints(project_root)
    teacher_avail = merge_teacher_availability(teacher_avail, bundle.teachers)
    # Occupation Celcat des enseignants (autres départements, cours restants) :
    # contrainte dure, comme dans POST /solve. Fichier absent = rien à ajouter ;
    # c'est « À régler avant de générer » qui refuse de lancer sans relevé.
    from cal_iut.api.occupations_externes import disponibilites_avec_externes

    teacher_avail = disponibilites_avec_externes(None, teacher_avail)

    groups = load_groups(config_dir)
    duos = load_teacher_duos(config_dir)
    solver_config_kwargs: dict[str, object] = dict(
        weeks=args.weeks,
        gap_weight=args.gap_weight or weights.get("gap_penalty", 100),
        optimize_gaps=not args.no_gaps,
        enforce_ordonnancement=not args.no_ordonnancement,
        time_limit_seconds=args.time_limit,
        num_workers=args.num_workers,
        data_root=project_root,
        fi_max_week=getattr(args, "fi_max_week", None),
        enforce_sae_supervisor_availability=not getattr(args, "no_sae_supervisor_hard", False),
    )
    if getattr(args, "random_seed", None) is not None:
        solver_config_kwargs["random_seed"] = args.random_seed
    if getattr(args, "last_resort_seconds", None) is not None:
        solver_config_kwargs["last_resort_seconds"] = args.last_resort_seconds
    if getattr(args, "last_resort_seeds", None) is not None:
        solver_config_kwargs["last_resort_seeds"] = args.last_resort_seeds
    if getattr(args, "benders_rounds", None) is not None:
        solver_config_kwargs["benders_rounds"] = args.benders_rounds
    if getattr(args, "spread_weight", None) is not None:
        solver_config_kwargs["spread_weight"] = args.spread_weight
    semestre_group = getattr(args, "semestre_group", None)
    if semestre_group:
        # Plafonds hebdomadaires réglés sur l'écran « Nouveau semestre ».
        from cal_iut.solver.plafonds import plafonds

        choisis = plafonds(semestre_group, config_dir)
        solver_config_kwargs.update(
            fi_weekly_cap_slots=choisis["promo"],
            fc_weekly_cap_slots=choisis["alternants"],
            teacher_weekly_cap_slots=choisis["enseignant"],
        )
    if semestre_group:
        semestre = SEMESTRE_GROUP_ANCHOR[semestre_group]
        found = {s.semestre for s in sessions}
        unexpected = found - SEMESTRE_GROUPS[semestre_group]
        if unexpected:
            print(
                f"Attention : --semestre-group={semestre_group} attendu {SEMESTRE_GROUPS[semestre_group]}, "
                f"mais sessions.json contient aussi {unexpected} (ré-ingérer avec --semestre-group={semestre_group} ?)",
                file=sys.stderr,
            )
    else:
        semestre = sessions[0].semestre if sessions else None

    # Salles, règles d'attribution et salles déjà prises (réservations +
    # Celcat) : lues AVANT le calcul, qui s'en sert pour ne pas surcharger
    # les salles uniques, puis par l'attribution des salles.
    rooms = _salles_du_calcul(config_dir)
    rules = parse_room_rules(load_room_assignment_rules(config_dir))
    reservees = _salles_deja_prises(config_dir, bundle.calendar, semestre)
    salles_rares = None
    if args.decomposed and not args.no_rooms:
        from cal_iut.solver import salles_rares as rares

        salles_rares = rares.construire(sessions, rooms, rules, reservees)
        solver_config_kwargs["salles_rares"] = salles_rares
        if salles_rares:
            print(
                f"Salles uniques : {len(salles_rares.exigences)} séances en exigent une "
                f"({', '.join(sorted(salles_rares.salles))})"
            )
    solver = TimetableSolver(SolverConfig(**solver_config_kwargs))

    hints = None
    if args.warm_start:
        warm_path = Path(args.warm_start)
        if warm_path.exists():
            warm_raw = json.loads(warm_path.read_text(encoding="utf-8"))
            warm_placements = warm_raw.get("placements", warm_raw) if isinstance(warm_raw, dict) else warm_raw
            slots_per_week = DAYS_PER_WEEK * SLOTS_PER_DAY
            hints = {
                p["session_id"]: p["week"] * slots_per_week + p["day"] * SLOTS_PER_DAY + p["slot"]
                for p in warm_placements
            }
            print(f"Warm-start: {len(hints)} hints loaded from {warm_path}")
        else:
            print(f"Warm-start file not found, ignoring: {warm_path}", file=sys.stderr)

    if args.decomposed:
        solve_fn = solver.solve_decomposed
    elif args.legacy_weighted:
        solve_fn = solver.solve
    else:
        solve_fn = solver.solve_tiered
    solve_kwargs: dict[str, object] = dict(
        calendar=bundle.calendar,
        student_presences=bundle.student_presences,
        semestre=semestre,
        groups=groups,
        hints=hints,
        duos=duos,
    )
    if args.decomposed and getattr(args, "attempts", None) is not None:
        solve_kwargs["max_attempts"] = args.attempts
    result = solve_fn(sessions, teacher_avail, **solve_kwargs)

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    sessions_by_id = {s.id: s for s in sessions}
    placements = result.placements
    room_data: list[dict[str, object]] = []

    if not args.no_rooms and result.status in ("OPTIMAL", "FEASIBLE"):
        with_rooms = assign_rooms(
            placements, sessions_by_id, rooms, groups, rules, duos, reserved=reservees
        )
        room_data = [
            {
                "session_id": p.session_id,
                "week": p.week,
                "day": p.day,
                "slot": p.slot,
                "course_code": p.course_code,
                "group_ids": p.group_ids,
                "teacher_codes": p.teacher_codes,
                "room_id": p.room_id,
                "room_label": p.room_label,
            }
            for p in with_rooms
        ]
    else:
        room_data = [
            {
                "session_id": p.session_id,
                "week": p.week,
                "day": p.day,
                "slot": p.slot,
                "course_code": p.course_code,
                "group_ids": p.group_ids,
                "teacher_codes": p.teacher_codes,
            }
            for p in placements
        ]

    quality = None
    if result.status in ("OPTIMAL", "FEASIBLE"):
        quality = compute_quality(placements, sessions_by_id, groups)

    payload = {
        "status": result.status,
        "objective_value": result.objective_value,
        "gap_penalty": result.gap_penalty,
        "tier_values": result.tier_values,
        "placements": room_data,
        "quality": quality.__dict__ if quality else None,
    }
    if salles_rares:
        from cal_iut.solver.salles_rares import depassements

        en_trop = depassements(
            placements, salles_rares, {s.id: max(1, s.duration_slots) for s in sessions}
        )
        payload["salles_uniques"] = {"seances": len(salles_rares.exigences), "depassements": en_trop}
        print(f"  Salles uniques : {len(en_trop)} créneau(x) avec plus de séances que de salles libres")
    output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"Solver status: {result.status}")
    print(f"  Placed: {len(result.placements)} sessions")
    print(f"  Objective: {result.objective_value}")
    if quality:
        print(f"  Gaps: {quality.total_gaps}")
        print(f"  Isolated days: {quality.isolated_days}")
    print(f"  Output: {output_path}")
    return 0 if result.status in ("OPTIMAL", "FEASIBLE") else 1


def cmd_load_run(args: argparse.Namespace) -> int:
    from cal_iut.db.load_run import load_run_from_json

    timetable_path = Path(args.timetable)
    if not timetable_path.exists():
        print(f"Not found: {timetable_path}", file=sys.stderr)
        print(
            "Ce fichier n'est sur main que via feature/sync-laptop-run — "
            "faites: git checkout feature/sync-laptop-run && git pull",
            file=sys.stderr,
        )
        return 1
    try:
        run = load_run_from_json(
            timetable_path,
            semestre_group=args.semestre_group,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Run #{run.id} chargé (semestre={run.semestre}, {run.weeks} semaines).")
    print("Lancez: cal-iut serve")
    return 0


def cmd_poste(args: argparse.Namespace) -> int:
    """Calculer un semestre sur ce poste avec les données de la production,
    puis déposer le résultat en production comme brouillon. Cf.
    `cal_iut/generation/poste.py`."""
    from dotenv import load_dotenv

    from cal_iut.generation import poste, taches
    from cal_iut.sync.prod import SyncError, prod_depuis_env

    load_dotenv()

    if args.action == "generer":
        demande: dict[str, object] = {"semestre_group": args.semestre_group}
        for cle in ("tentatives", "heures", "num_workers"):
            if getattr(args, cle) is not None:
                demande[cle] = getattr(args, cle)
        try:
            etat = poste.generer(demande)
        except taches.GenerationDejaEnCours as exc:
            print(
                f"Une génération est déjà en cours sur ce poste ({exc.etat['id']}).\n"
                "Si elle a été interrompue, supprimer son dossier dans data/state/generations/.",
                file=sys.stderr,
            )
            return 1
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"\nGénération {etat['id']} : {etat['statut']}")
        if etat.get("erreur"):
            print(f"  {etat['erreur']}")
        resultat = etat.get("resultat") or {}
        if resultat:
            print(
                f"  {resultat['placees']} séances placées sur {resultat['a_placer']}, "
                f"{len(resultat['non_placees'])} à placer à la main, {resultat['sans_salle']} sans salle"
            )
        if etat["statut"] == "terminee":
            print("  Pour l'envoyer en production comme brouillon : cal-iut poste envoyer")
        return 0 if etat["statut"] == "terminee" else 1

    try:
        distante = prod_depuis_env()
    except SyncError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        with distante:
            if args.action == "recuperer":
                if taches.active() is not None:
                    print("Une génération est en cours sur ce poste : ses données ne se remplacent pas.", file=sys.stderr)
                    return 1
                r = distante.client.get("/generations/dossier", timeout=120.0)
                if r.status_code != 200:
                    print(f"Refusé par la production (HTTP {r.status_code}) : {r.text[:300]}", file=sys.stderr)
                    return 1
                fait = poste.installer(r.content)
                print(f"Données de la production du {fait['exporte_le']} : {fait['fichiers']} fichier(s) déposé(s).")
                print(f"  {len(fait['prives_appliques'])} fichier(s) privé(s) des enseignants appliqué(s) sur le dépôt.")
                if fait["prives_appliques"] and not fait["masques_a_git"]:
                    print("  ATTENTION : ils n'ont pas pu être masqués à git. Ne PAS les commiter (dépôt public).")
                return 0

            # action == "envoyer"
            if args.generation:
                try:
                    etat = taches.lire(args.generation)
                except taches.GenerationIntrouvable:
                    print(f"Génération introuvable : {args.generation}", file=sys.stderr)
                    return 1
            else:
                etat = poste.derniere_terminee(args.semestre_group)
                if etat is None:
                    print("Aucune génération terminée sur ce poste.", file=sys.stderr)
                    return 1
            corps = poste.planning_a_envoyer(etat)
            print(f"Génération {etat['id']} : {len(corps['placements'])} séances placées ({corps['semestre_group']}).")
            if not args.appliquer:
                print("SIMULATION : rien n'est envoyé. Relancer avec `--appliquer` pour déposer le brouillon.")
                return 0
            r = distante.client.post("/brouillons/importer", json=corps, timeout=120.0)
            if r.status_code != 201:
                print(f"Refusé par la production (HTTP {r.status_code}) : {r.text[:500]}", file=sys.stderr)
                return 1
            recu = r.json()
            print(
                f"Brouillon n° {recu['run_id']} déposé : {recu['placements']} séances, "
                f"{recu['non_placees']} non placée(s). À relire sur l'écran « Nouveau semestre »."
            )
            return 0
    except SyncError as exc:
        print(str(exc), file=sys.stderr)
        return 1


def cmd_prod(args: argparse.Namespace) -> int:
    """Compare / tire / pousse le planning entre le poste local et la
    production. Cf. `cal_iut/sync/prod.py` pour le pourquoi de chaque choix.
    """
    from dotenv import load_dotenv

    from cal_iut.sync.prod import (
        Instance,
        SyncError,
        comparer,
        planning_local_depuis_db,
        pousser,
        prod_depuis_env,
    )

    load_dotenv()
    try:
        distante = prod_depuis_env()
    except SyncError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        with distante:
            if args.local_url:
                with Instance(
                    args.local_url, os.environ.get("CAL_IUT_PASSWORD", ""), os.environ.get("CAL_IUT_EMAIL", "")
                ) as locale:
                    plan_local = locale.planning()
            else:
                plan_local = planning_local_depuis_db()
            plan_prod = distante.planning()
            comp = comparer(plan_local, plan_prod)
            print(f"local : {len(plan_local)} séances | production : {len(plan_prod)} séances")
            print(comp.resume())
            for genre, items in sorted(comp.par_genre().items()):
                print(f"\n  --- {genre.replace('_', ' ')} ({len(items)}) ---")
                for d in items[: args.detail]:
                    print(f"    {d.session_id:44s} local={d.local}  prod={d.distant}")
                if len(items) > args.detail:
                    print(f"    … et {len(items) - args.detail} autre(s)")

            if args.action == "diff":
                return 0

            if args.action == "pull":
                # Sens inverse, MÊME code : on applique en local ce que la
                # production porte (cf. `Comparaison.inverser`). Utile dès que
                # quelqu'un modifie le planning en ligne — ce qui est le cas
                # normal, pas l'exception.
                locale = Instance(
                    args.local_url or "http://127.0.0.1:8000",
                    os.environ.get("CAL_IUT_PASSWORD", ""),
                    os.environ.get("CAL_IUT_EMAIL", ""),
                )
                with locale:
                    res = pousser(locale, comp.inverser(), appliquer=args.appliquer)
                if not args.appliquer:
                    print(f"\nSIMULATION — {len(res.appliquees)} séance(s) seraient ramenées en local.")
                    print("Relancer avec `--appliquer` pour appliquer réellement.")
                    return 0
                print("\n" + res.resume())
                for sid, motif in res.echecs[:15]:
                    print(f"  ÉCHEC {sid} : {motif}")
                return 1 if res.echecs else 0

            if args.action == "pull-fichier":
                print(
                    "\n`pull` n'est pas automatisé : ramener la production en local revient à "
                    "écraser le travail local en cours.\n"
                    "Pour le faire sciemment : arrêter le serveur local, puis copier la base "
                    "de production récupérée depuis Dokploy vers `data/state/cal-iut.db`."
                )
                return 0

            # action == "push"
            res = pousser(distante, comp, appliquer=args.appliquer)
            if not args.appliquer:
                print(f"\nSIMULATION — {len(res.appliquees)} séance(s) seraient poussées en production.")
                print("Relancer avec `--appliquer` pour envoyer réellement.")
                if res.ignorees:
                    print(f"{len(res.ignorees)} ignorée(s) (présentes d'un seul côté : décision humaine).")
                return 0
            print("\n" + res.resume())
            for sid, motif in res.echecs[:15]:
                print(f"  ÉCHEC {sid} : {motif}")
            return 1 if res.echecs else 0
    except SyncError as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _afficher_proposition(prop: dict) -> None:
    """Rapport lisible d'une proposition de lissage (dict `Proposition.as_dict`)."""
    def total(cle: str, cote: str) -> int:
        return sum(int(m.get(cle) or 0) for m in prop[cote])

    print(f"{prop['parcours']} — {prop['message']} ({prop['statut']}, {prop['duree_s']} s)")
    print(f"  {'':18s}{'avant':>8s}{'après':>8s}")
    for cle, libelle in (("cours_8h", "cours à 8h"), ("trous", "trous"), ("cours_17h", "cours à 17h"),
                         ("journees_isolees", "journées à 1 cours"),
                         ("trous_enseignants", "trous enseignants")):
        print(f"  {libelle:18s}{total(cle, 'avant'):8d}{total(cle, 'apres'):8d}")
    par_semaine: dict[int, list[dict]] = {}
    for d in prop["deplacements"]:
        par_semaine.setdefault(d["vers"][0], []).append(d)
    apres = {m["semaine"]: m for m in prop["apres"]}
    for m in prop["avant"]:
        a = apres.get(m["semaine"], m)
        print(f"\n{m['libelle']} : charge/jour {m['charges']} → {a['charges']}")
        for d in par_semaine.get(m["semaine"], []):
            salle = f" [{d['salle']}]" if d.get("salle") else ""
            print(f"    {d['course_code']:9s} {d['libelle_de']:>18s} → {d['libelle_vers']:<18s} "
                  f"{'/'.join(d['enseignants'])}{salle}")
    if prop.get("verification"):
        print("\nCONTRE-VÉRIFICATION — conflits trouvés, proposition NON applicable :")
        for v in prop["verification"]:
            print(f"  - {v}")


# ── Anti-aspiration (29/09/2026, cf. docs/ANTI-ASPIRATION.md) ──
# `--prod` passe par l'API d'administration (clé `CAL_IUT_PROD_API_KEY` d'un
# compte ADMIN, cf. `cmd_lisser`) ; sans, on travaille sur la liste de
# blocage locale (`data/state/blocages.json`), que le serveur relit seul en
# quelques secondes — utile dans le conteneur (`docker exec … cal-iut
# bloquer …`) quand l'interface est injoignable.


def _appel_admin_prod(methode: str, chemin: str, **kw):
    """(code HTTP, corps JSON) d'un appel à l'API admin de production, ou
    lève `SyncError` avec un message lisible."""
    from dotenv import load_dotenv

    from cal_iut.sync.prod import SyncError, prod_depuis_env

    load_dotenv()
    with prod_depuis_env() as distante:
        r = distante.client.request(methode, chemin, **kw)
    if r.status_code in (401, 403):
        raise SyncError(f"Refus du serveur (HTTP {r.status_code}) : la clé doit appartenir à un compte admin.")
    try:
        corps = r.json()
    except ValueError:
        corps = {"message": r.text}
    return r.status_code, corps


def _message(corps) -> str:
    if isinstance(corps, dict):
        return str(corps.get("message") or corps.get("detail") or corps)
    return str(corps)


def _afficher_blocages(blocages: list[dict]) -> None:
    if not blocages:
        print("Aucun blocage actif.")
        return
    print(f"{len(blocages)} blocage(s) actif(s) :")
    for b in blocages:
        fin = b.get("expire_le") or "permanent"
        source = b.get("source") or ("debit" if b.get("automatique") else "manuel")
        auto = {"refus": " [auto : refus 401/403]", "debit": " [auto : débit]"}.get(source, "")
        print(f"  {b['id']}  {b['type']:<10} {b['valeur']:<24} jusqu'à {fin}{auto} — {b['motif']} ({b['auteur']})")


def cmd_trafic(args: argparse.Namespace) -> int:
    """Plus gros clients (IP) et liste de blocage — l'écran « Trafic » en
    terminal. Les compteurs vivent dans la mémoire du serveur : sans
    `--prod`, seuls les réglages et la liste locale sont affichés."""
    from cal_iut.api import anti_aspiration as aa

    if not args.prod:
        etat = aa.etat_public()
        prot = etat["protections"]
        print(
            f"Protections toujours actives (blocage, bannissement sur refus 401/403) : "
            f"{'oui' if prot['actives'] else 'NON'} ({prot['variable']})"
        )
        print(f"Limitation de débit : {etat['mode']} ({aa.MODE_ENV})")
        print("Les compteurs de trafic vivent dans la mémoire du serveur : `cal-iut trafic --prod`, ou l'écran Trafic.")
        _afficher_blocages([b.__dict__ for b in aa.blocages.lister()])
        return 0

    from cal_iut.sync.prod import SyncError

    try:
        code, corps = _appel_admin_prod("GET", "/admin/trafic", params={"fenetre": args.fenetre, "limite": args.limite})
        if code != 200:
            print(f"Refus du serveur (HTTP {code}) : {_message(corps)}", file=sys.stderr)
            return 1
        _, liste = _appel_admin_prod("GET", "/admin/blocages")
    except SyncError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    prot = corps.get("protections") or {}
    print(
        f"Protections toujours actives : {'oui' if prot.get('actives', True) else 'NON'} — "
        f"limitation de débit : {corps['mode']} — fenêtre {corps['fenetre']}"
    )
    if not corps["comptage_actif"]:
        print("Comptage désactivé (CAL_IUT_AA_PROTECTIONS=off).")
    else:
        r = corps["resume"]
        print(
            f"{r['requetes']} requêtes, {r['clients']} clients, {r['depassements']} dépassements, "
            f"{r['refus_403']} refus (403), {r['ip_bloquees']} IP/plages bloquées\n"
        )
        print(f"{'IP':<40} {'15 min':>7} {'1 h':>7} {'24 h':>7} {'public':>7} {'dépas.':>7}  User-Agent")
        for c in corps["clients"]:
            marque = " [bloqué]" if c.get("blocage_id") else ""
            print(
                f"{c['ip']:<40} {c['requetes_15min']:>7} {c['requetes_1h']:>7} {c['requetes_24h']:>7} "
                f"{round(c['part_publique'] * 100):>6}% {c['depassements']:>7}  {c['user_agent'][:60]}{marque}"
            )
    print()
    _afficher_blocages(liste.get("blocages", []))
    return 0


def cmd_bloquer(args: argparse.Namespace) -> int:
    from cal_iut.api import anti_aspiration as aa

    if args.ua:
        type_, valeur = "user_agent", args.ua
    elif args.cible:
        type_, valeur = ("cidr" if "/" in args.cible else "ip"), args.cible
    else:
        print("Préciser une IP, une plage (CIDR) ou --ua <motif>.", file=sys.stderr)
        return 2
    duree = None if args.duree in (None, "", "permanent") else args.duree

    if args.prod:
        from cal_iut.sync.prod import SyncError

        try:
            code, corps = _appel_admin_prod("POST", "/admin/blocages", json={
                "type": type_, "valeur": valeur, "motif": args.motif, "duree": duree, "forcer": args.forcer,
            })
        except SyncError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if code != 201:
            print(f"Refus du serveur (HTTP {code}) : {_message(corps)}", file=sys.stderr)
            return 1
        _afficher_blocages([corps])
        return 0

    try:
        duree_s = aa.lire_duree(duree) if duree else None
        blocage = aa.blocages.ajouter(type_, valeur, args.motif, f"cli:{os.environ.get('USER', 'local')}", duree_s)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    _afficher_blocages([blocage.__dict__])
    if not aa.protections_actives() and aa.mode() == "off":
        print(f"Note : {aa.PROTECTIONS_ENV}=off ici — la liste ne s'applique pas tant qu'elle est coupée.")
    return 0


def cmd_debloquer(args: argparse.Namespace) -> int:
    if args.prod:
        from cal_iut.sync.prod import SyncError

        try:
            code, corps = _appel_admin_prod("DELETE", f"/admin/blocages/{args.id}")
        except SyncError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if code != 200:
            print(f"Refus du serveur (HTTP {code}) : {_message(corps)}", file=sys.stderr)
            return 1
        print(f"Blocage {args.id} retiré.")
        return 0

    from cal_iut.api import anti_aspiration as aa

    if aa.blocages.retirer(args.id) is None:
        print(f"Blocage {args.id} introuvable.", file=sys.stderr)
        return 1
    print(f"Blocage {args.id} retiré.")
    return 0


def cmd_sauvegarder_base(args: argparse.Namespace) -> int:
    """Sauvegarde cohérente de la base SQLite (cf. `api/sauvegardes_db.py`) :
    le fichier du jour dans `data/state/sauvegardes_db/`, ou `--sortie`.
    Écrase la sauvegarde du jour si elle existe déjà (demande explicite)."""
    from cal_iut.api import sauvegardes_db
    from cal_iut.api.state import DB_PATH

    source = Path(args.base) if args.base else DB_PATH
    try:
        cible = sauvegardes_db.sauvegarder(source, Path(args.sortie) if args.sortie else None)
    except Exception as exc:  # noqa: BLE001 — message lisible, code retour non nul
        print(f"Sauvegarde impossible : {exc}", file=sys.stderr)
        return 1
    if not args.sortie:
        for jour in sauvegardes_db.purger_anciennes():
            print(f"Sauvegarde du {jour} supprimée (plus de {sauvegardes_db.RETENTION_JOURS} jours)")
    print(f"Base sauvegardée : {cible} ({cible.stat().st_size} octets)")
    return 0


def cmd_lisser(args: argparse.Namespace) -> int:
    """Lisse le planning d'une promo (cf. `api/lissage.py`) : propose, et
    n'applique qu'avec `--appliquer`. `--prod` travaille sur la production
    par son API (clé `CAL_IUT_PROD_API_KEY`, compte administrateur). Plus de
    bouton dans l'interface : ligne de commande ou API seulement."""
    import json
    import time as _time

    if args.prod:
        from dotenv import load_dotenv

        from cal_iut.sync.prod import SyncError, prod_depuis_env

        load_dotenv()
        try:
            with prod_depuis_env() as distante:
                c = distante.client
                c.timeout = 60.0
                r = c.post("/placements/lissage", json={
                    "parcours": args.parcours, "entre_semaines": not args.meme_semaine,
                    "temps_max_s": args.temps,
                })
                if r.status_code != 200:
                    print(f"Refus du serveur (HTTP {r.status_code}) : {r.text}", file=sys.stderr)
                    return 1
                job = r.json()["job_id"]
                print(f"Calcul lancé en production ({job}), environ {int(args.temps) + 30} s…")
                while True:
                    _time.sleep(5)
                    st = c.get(f"/placements/lissage/{job}").json()
                    if st["status"] != "running":
                        break
                if st["status"] == "error":
                    print(st.get("error"), file=sys.stderr)
                    return 1
                prop = st["proposition"]
                _afficher_proposition(prop)
                if args.json:
                    Path(args.json).write_text(json.dumps(prop, ensure_ascii=False, indent=1), encoding="utf-8")
                if not args.appliquer:
                    print("\nSIMULATION — rien n'a été écrit. Relancer avec `--appliquer` pour appliquer.")
                    return 0
                if prop.get("verification"):
                    return 1
                r = c.post(f"/placements/lissage/{job}/appliquer", json={"exclure": []})
                res = r.json()
                print(f"\n{len(res.get('appliques', []))} déplacement(s) appliqué(s) en production.")
                if res.get("echec"):
                    print(f"Arrêt sur {res['echec']['session_id']} : {res['echec']['detail']}", file=sys.stderr)
                    return 1
                return 0
        except SyncError as exc:
            print(str(exc), file=sys.stderr)
            return 1

    from cal_iut.api import lissage
    from cal_iut.api.main import charger_etat_applicatif
    from cal_iut.api.state import get_state

    charger_etat_applicatif()
    etat = get_state()
    try:
        prop = lissage.proposer(
            etat, args.parcours, entre_semaines=not args.meme_semaine, temps_max_s=args.temps,
        )
    except lissage.LissageErreur as exc:
        print(str(exc), file=sys.stderr)
        return 1
    _afficher_proposition(prop.as_dict())
    if args.json:
        Path(args.json).write_text(json.dumps(prop.as_dict(), ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    if not args.appliquer:
        print("\nSIMULATION — rien n'a été écrit. Relancer avec `--appliquer` pour appliquer.")
        return 0
    if prop.verification:
        return 1
    res = lissage.appliquer(etat, prop)
    print(f"\n{len(res.appliques)} déplacement(s) appliqué(s).")
    if res.echec:
        print(f"Arrêt sur {res.echec['session_id']} : {res.echec['detail']}", file=sys.stderr)
        return 1
    return 0


def cmd_celcat_reseau(args: argparse.Namespace) -> int:
    """Diagnostic d'accès à Celcat, qui vit derrière le VPN de l'URCA.

    Une commande à part, et pas un contrôle noyé dans la saisie : quand la
    saisie refuse de démarrer, il faut pouvoir vérifier le réseau SEUL,
    sans risquer d'envoyer quoi que ce soit à Celcat.
    """
    from dotenv import load_dotenv

    from cal_iut.celcat import reseau

    # Même raison que `cmd_serve` : l'URL et les identifiants Celcat vivent
    # dans `.env`, jamais dans le dépôt. `override=False` par défaut, donc
    # une variable déjà posée dans l'environnement réel garde la priorité.
    load_dotenv()

    outil, exe = reseau.client_disponible()
    print(f"client VPN        : {outil or 'aucun'}{f' ({exe})' if exe else ''}")
    print(f"état du VPN       : {reseau.etat_vpn()}")

    url = args.url or os.environ.get("CELCAT_URL", "")
    if not url:
        print()
        print("URL de Celcat inconnue : passez --url, ou renseignez CELCAT_URL dans .env.")
        return 1

    # L'accès DIRECT d'abord, toujours — y compris avec `--connecter`. Sur
    # place, à l'IUT, Celcat répond sans VPN : monter un tunnel inutile
    # ralentirait la saisie et exposerait à une coupure pour rien.
    diagnostic = reseau.verifier(url)
    print(f"accès direct      : {'OK' if diagnostic else 'NON'} — {diagnostic.detail}")

    if not diagnostic and args.connecter:
        montage = reseau.connecter()
        print(f"montage du VPN    : {montage.detail}")
        if montage:
            # Pas `verifier` : le DNS et les routes arrivent quelques secondes
            # APRÈS le montage. Vérifier dans la foulée annonçait « NON »
            # (code 1) sur un tunnel bon six secondes plus tard — essai du
            # 02/10/2026 dans le conteneur du robot.
            diagnostic = reseau.attendre_acces(url)
            print(f"accès via le VPN  : {'OK' if diagnostic else 'NON'} — {diagnostic.detail}")

    return 0 if diagnostic else 1


def cmd_celcat_essai_regle(args: argparse.Namespace) -> int:
    """Essai d'une règle d'envoi — QUEL QUE SOIT l'interrupteur
    `CAL_IUT_REGLES_ENVOI` : c'est l'outil qui sert à valider une règle
    avant de l'activer. Le forçage ne vaut que pour ce processus."""
    from cal_iut.celcat.mapping import VARIABLE_REGLES, regles_actives, regles_forcees

    etat = "actives" if regles_actives() else "INACTIVES (essai seulement : rien ne part par le robot)"
    print(f"Règles d'envoi en service ({VARIABLE_REGLES}) : {etat}")
    with regles_forcees():
        return _essai_regle(args)


def _essai_regle(args: argparse.Namespace) -> int:
    """Essai d'une règle d'envoi (celcat.yaml::regles_envoi) contre Celcat.

    Simulation par défaut (lecture seule, même sur URCA_2026) ; `--ecrire`
    crée, relit et supprime UN évènement dans la base d'ENTRAÎNEMENT, jamais
    ailleurs. Fait pour être lancé avec le VPN (conteneur du robot Celcat ou
    poste de l'administrateur) : docs/CELCAT.md § 5, docs/A-TESTER-SUR-CELCAT.md.
    """
    import json as _json

    from dotenv import load_dotenv

    from cal_iut.celcat import essai_regle as essai
    from cal_iut.celcat import navigateur as nav
    from cal_iut.celcat import reseau

    load_dotenv()
    base = args.base
    if args.ecrire and base != nav.BASE_ENTRAINEMENT:
        print(
            f"REFUSÉ : --ecrire n'écrit que dans {nav.BASE_ENTRAINEMENT} (base d'entraînement), "
            f"jamais dans {base}. Sans --ecrire, la simulation lit {base} sans rien y écrire.",
            file=sys.stderr,
        )
        return 2
    if bool(args.cours) == bool(args.type):
        print("Préciser --cours COURS (ex. WR100BU) ou --type TYPE (ex. PTUT), l'un ou l'autre.", file=sys.stderr)
        return 2

    from cal_iut.api.main import charger_etat_applicatif
    from cal_iut.api.state import get_state
    from cal_iut.celcat.etat import worker_en_pause
    from cal_iut.celcat.mapping import entrees_pour_state, load_celcat_config
    from cal_iut.celcat.nuit import _masque_pour
    from cal_iut.celcat.rpc_config import charger_methodes

    charger_etat_applicatif()
    state = get_state()
    cfg = load_celcat_config(state.config_dir)
    cle = (args.cours or args.type).strip().upper()
    regle = (cfg.regles_cours if args.cours else cfg.regles_types).get(cle)
    if regle is None:
        print(f"Aucune règle d'envoi pour {'le cours' if args.cours else 'le type'} {cle} dans celcat.yaml.", file=sys.stderr)
        return 2
    entrees = entrees_pour_state(state)
    if args.cours:
        toutes = [e for e in entrees.values() if e.course_code.upper() == cle]
    else:
        toutes = [e for e in entrees.values() if e.type_seance_nom.upper() == cle]
    envoyees = [e for e in toutes if e.regle == cle]
    print(f"Règle {regle.portee} {cle} : catégorie {regle.categorie!r}, remarque {regle.remarque!r}, "
          f"département {regle.departement!r}, module {regle.module!r}, enseignants {', '.join(regle.enseignants) or 'tous'}")
    print(f"Séances placées : {len(toutes)} — envoyées par la règle : {len(envoyees)} "
          f"(dont sans module : {sum(1 for e in envoyees if e.sans_module)}), autres : {len(toutes) - len(envoyees)}")
    for e in toutes:
        if e.regle != cle:
            print(f"  non envoyée par cette règle : {e.session_id} — {e.non_envoyee or '; '.join(e.bloquants) or e.regle_libelle}")
    try:
        if args.type and args.comme_type:
            if not args.seance:
                print("--comme-type exige --seance <identifiant d'une séance placée>.", file=sys.stderr)
                return 2
            entree = essai.entree_comme_type(state, args.seance, cle)
            print(f"Séance de démonstration : {args.seance} traitée COMME une séance {cle} (essai seulement).")
        else:
            entree = essai.choisir_entree(
                entrees, cours=args.cours or "", type_seance=args.type or "", seance=args.seance or ""
            )
    except LookupError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"Séance essayée : {entree.session_id} — {entree.nom_groupe_celcat}, salle {entree.salle}, "
          f"enseignant {entree.code_enseignant}, lundi {entree.lundi} jour {entree.jour} "
          f"{entree.heure_debut}-{entree.heure_fin}, {entree.regle_libelle or 'hors règle'}, "
          f"module {entree.code_module or 'aucun'}")
    if not entree.regle:
        print(f"Cette séance ne part pas sous la règle {cle} : {entree.non_envoyee or '; '.join(entree.bloquants)}",
              file=sys.stderr)
        return 2
    if entree.bloquants:
        print(f"  ATTENTION, bloquants côté appli : {'; '.join(entree.bloquants)}")
    masque = _masque_pour(entree)

    url = os.environ.get("CELCAT_URL", "")
    if not url:
        print("CELCAT_URL absent (.env).", file=sys.stderr)
        return 2
    if not worker_en_pause():
        print("ATTENTION : le robot Celcat n'est pas en pause. Mettez-le en pause dans l'écran Celcat "
              "pendant l'essai (VPN et compte partagés).")
    methodes = charger_methodes(Path(state.config_dir))

    from playwright.sync_api import sync_playwright

    role = nav.ROLE_ECRITURE if args.ecrire else nav.ROLE_LECTURE
    from contextlib import ExitStack

    # Le VPN est rendu en sortant (`reseau.acces`), y compris sur erreur.
    pile = ExitStack()
    try:
        diag = pile.enter_context(reseau.acces(url, monter_le_vpn=args.vpn))
    except reseau.AccesIndisponible as exc:
        print(f"Celcat injoignable : {exc}", file=sys.stderr)
        return 3
    with pile:
        print(f"Accès à Celcat : {diag.detail}")
        with sync_playwright() as p:
            navigateur = p.chromium.launch(headless=True)
            page = navigateur.new_page(viewport={"width": 1920, "height": 1080})
            try:
                print(f"Connexion {base}, rôle {role}…")
                nav.connexion(page, base=base, role=role)
                res = essai.preparer(page, entree, base=base, masque=masque, group_id=args.group_id)
                print(f"Groupe : {res.groupe_lu or '?'}")
                print(f"Identifiants résolus : {res.ids}")
                if not res.ok:
                    print(f"BLOQUÉ — {res.erreur}")
                    print("Le robot bloquerait cette séance pour la même raison : rien ne serait envoyé.")
                    return 1
                print("Charge qui serait envoyée (udlTimetables.save) :")
                print(_json.dumps(res.charge, ensure_ascii=False, indent=2, default=str))
                if not args.ecrire:
                    print("SIMULATION — rien n'a été écrit. `--ecrire` crée puis supprime un évènement "
                          f"dans {nav.BASE_ENTRAINEMENT}.")
                    return 0

                def _attendre(r) -> None:
                    if args.attendre:
                        input(f"Évènement {r.event_id} créé dans {base}. Vérifiez-le dans Celcat "
                              "(onglets Détails et « Remarques et personnaliser »), puis Entrée pour le supprimer… ")

                res = essai.ecrire_relire_supprimer(
                    page, res, methode=methodes.methode_ecriture,
                    methode_suppression=methodes.methode_suppression, avant_suppression=_attendre,
                )
                print(f"Créé : event_id {res.event_id}")
                print("Relu dans Celcat :")
                for cle, valeur in res.relu.items():
                    print(f"  {cle:28} {valeur}")
                print(f"Suppression : {res.detail_suppression}")
                if args.json:
                    Path(args.json).write_text(
                        _json.dumps({"charge": res.charge, "relu": res.relu, "event_id": res.event_id,
                                     "suppression": res.detail_suppression}, ensure_ascii=False, indent=2, default=str),
                        encoding="utf-8",
                    )
                if not res.supprime:
                    print(f"À SUPPRIMER À LA MAIN dans {base} : event_id {res.event_id}, group_id {res.group_id}.",
                          file=sys.stderr)
                    return 1
                return 0 if res.ok else 1
            finally:
                try:
                    nav.deconnexion(page)
                except Exception as exc:  # noqa: BLE001 — la déconnexion ne doit pas masquer le résultat
                    print(f"(déconnexion de Celcat en échec : {exc})", file=sys.stderr)
                navigateur.close()


def cmd_celcat_occupations(args: argparse.Namespace) -> int:
    """Occupations HORS MMI des salles et enseignants surveillés, lues dans
    Celcat — LECTURE SEULE, toujours (rôle `985_consultation`).

    C'est la commande que l'admin lance dans le conteneur `celcat-nuit` (ou
    sur son PC, VPN monté) pour vérifier ce que le sidecar relève toutes les
    2 h (cf. docs/A-TESTER-SUR-CELCAT.md). `--simulation` rejoue un relevé
    enregistré, sans réseau.
    """
    from datetime import date

    from cal_iut.celcat import occupations

    def _date(valeur: str | None) -> date | None:
        return date.fromisoformat(valeur) if valeur else None

    try:
        du, au = _date(args.du), _date(args.au)
    except ValueError as exc:
        print(f"date invalide : {exc}", file=sys.stderr)
        return 2
    filtre = [r for brut in args.ressource or [] for r in brut.split(",") if r.strip()]
    kwargs = dict(
        filtre=filtre or None, du=du, au=au, ecrire_fichier=args.ecrire_fichier,
        base=args.base, details=args.details,
    )
    if args.simulation:
        page = occupations.PageSimulee.depuis_fichier(Path(args.simulation))
        occupations.executer(page, **kwargs)
        return 0

    from dotenv import load_dotenv

    from cal_iut.celcat.session_lecture import CelcatInjoignable, session_lecture

    load_dotenv()
    try:
        with session_lecture(base=args.base, vpn=args.vpn) as page:
            print(f"Connecté à {args.base} en lecture seule.")
            occupations.executer(page, **kwargs)
    except CelcatInjoignable as exc:
        print(str(exc), file=sys.stderr)
        return 3
    return 0


def cmd_celcat_matieres_doubles(args: argparse.Namespace) -> int:
    """Liste les séances Celcat à plusieurs matières, d'après le dernier
    relevé du sidecar — LECTURE SEULE, aucun accès à Celcat (tâche 34)."""
    from cal_iut.celcat import instantane, matieres_doubles

    releve = instantane.lire()
    if releve.releve_le is None:
        print("Aucun relevé Celcat disponible.", file=sys.stderr)
        return 3
    print(f"Relevé du {releve.releve_le} ({len(releve.evenements)} évènements).")
    print(matieres_doubles.rapport(matieres_doubles.lister(releve.evenements)))
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn
    from dotenv import load_dotenv

    # Charge `.env` à la racine du projet (mot de passe partagé, clé Resend,
    # URL publique...) — jamais commité (cf. .gitignore), pratique pour un
    # lancement local sans repositionner chaque variable à la main à chaque
    # fois. Volontairement PAS appelé au niveau du module `api/main.py` :
    # les tests l'importent directement (`TestClient(app)`, sans passer par
    # `cal-iut serve`) et ne doivent jamais lire un `.env` local — sinon une
    # vraie clé Resend qui y traînerait changerait silencieusement le
    # comportement des tests qui vérifient justement le cas "non configuré".
    # `override=False` (défaut) : une variable déjà présente dans
    # l'environnement réel garde la priorité, `.env` ne fait que COMPLÉTER.
    load_dotenv()
    # Journal applicatif (audit du 29/09/2026, P1-6) : les `logger.exception`
    # de `cal_iut.*` (restauration du planning, file Celcat...) doivent
    # sortir sur la sortie d'erreur, lue par `docker logs`.
    import logging

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s : %(message)s"
    )

    # IP réelle du client (anti-aspiration, 29/09/2026) : uvicorn ne lit
    # `X-Forwarded-For` que s'il vient d'un proxy de confiance (réseau Docker
    # interne), et le lit de droite à gauche. Remplace `FORWARDED_ALLOW_IPS=*`
    # (Dockerfile), qui prenait la première adresse de l'en-tête — celle
    # qu'écrit le client lui-même. Explicite ici : la variable
    # `FORWARDED_ALLOW_IPS` n'est plus lue.
    from cal_iut.api.anti_aspiration import proxys_de_confiance

    uvicorn.run(
        "cal_iut.api.main:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        proxy_headers=True,
        forwarded_allow_ips=proxys_de_confiance(),
    )
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    from cal_iut.export.formatter import build_export_rows, to_csv, to_json
    from cal_iut.models.session import SessionToPlace
    from cal_iut.solver.rooms import PlacedSessionWithRoom

    timetable_path = Path(args.timetable)
    sessions_path = Path(args.sessions)
    if not timetable_path.exists():
        print(f"Not found: {timetable_path}", file=sys.stderr)
        return 1

    raw = json.loads(timetable_path.read_text(encoding="utf-8"))
    placements_raw = raw.get("placements", raw) if isinstance(raw, dict) else raw

    sessions_by_id: dict[str, SessionToPlace] = {}
    if sessions_path.exists():
        for s in json.loads(sessions_path.read_text(encoding="utf-8")):
            sessions_by_id[s["id"]] = SessionToPlace.model_validate(s)

    if args.format == "html":
        from cal_iut.export.html_view import build_and_render
        from cal_iut.ingestion.config_loader import (
            load_groups,
            load_rooms,
            load_teacher_availability,
            load_teacher_contacts,
        )
        from cal_iut.ingestion.constraints_loader import (
            load_all_constraints,
            merge_teacher_availability,
        )
        from cal_iut.ingestion.planning_loader import (
            load_mmi_planning_for_semestres,
            planning_events_as_week_days,
            sae_windows_as_week_days,
        )

        config_dir = Path(args.config_dir)
        project_root = config_dir.parents[1]
        groups = load_groups(config_dir)
        rooms = _salles_du_calcul(config_dir)
        sessions_list = list(sessions_by_id.values())
        semestre = sessions_list[0].semestre if sessions_list else None

        bundle = load_all_constraints(project_root)
        teacher_avail = merge_teacher_availability(load_teacher_availability(config_dir), bundle.teachers)

        sae_days_by_course = None
        planning_events = None
        if semestre:
            week_offset = 0
            from cal_iut.calendar.academic import semester_week_offset

            week_offset = semester_week_offset(bundle.calendar, semestre)
            n_weeks = (max((p["week"] for p in placements_raw), default=-1)) + 1
            # cf. docs/DATA.md §37 : `semestre` peut n'être que l'ancre d'un
            # groupe multi-parcours — charger tous les semestres réels présents.
            real_semestres = sorted({s.semestre for s in sessions_list}) or [semestre]
            planning = load_mmi_planning_for_semestres(project_root, real_semestres)
            sae_days_by_course = sae_windows_as_week_days(
                planning, bundle.calendar.date_to_week_day, week_offset, n_weeks
            )
            planning_events = planning_events_as_week_days(
                planning, bundle.calendar.date_to_week_day_any, week_offset, n_weeks
            )

        contacts = load_teacher_contacts(config_dir)

        def _render(scoped_sessions, **overrides):
            return build_and_render(
                raw,
                scoped_sessions,
                groups,
                calendar=bundle.calendar,
                semestre=semestre,
                teacher_availability=teacher_avail,
                sae_days_by_course=sae_days_by_course,
                rooms=rooms,
                planning_events=planning_events,
                teacher_contacts=contacts,
                **overrides,
            )

        if args.per_teacher:
            # Un fichier autonome PAR enseignant (retour utilisateur 10/08/2026).
            # Chacun ne contient que les séances de l'intéressé : rien à
            # filtrer côté lecteur, et aucune donnée des autres promotions ne
            # circule — contrairement au fichier commun + lien, où tout le
            # planning voyage avec.
            out_dir = Path(args.per_teacher)
            out_dir.mkdir(parents=True, exist_ok=True)
            placed_codes = sorted({c for p in placements_raw for c in p["teacher_codes"]})
            written = 0
            for code in placed_codes:
                own = [s for s in sessions_list if code in s.teacher_codes]
                if not own:
                    continue
                path = out_dir / f"planning-{code}.html"
                path.write_text(
                    _render(
                        own,
                        heading=f"Planning de {code}",
                        subheading=(
                            "Vue personnelle en lecture seule — pour toute correction, "
                            "contactez le responsable des emplois du temps."
                        ),
                    ),
                    encoding="utf-8",
                )
                written += 1
            print(f"Exported {written} per-teacher HTML files -> {out_dir}")
            return 0

        output = Path(args.output)
        output.write_text(_render(sessions_list), encoding="utf-8")
        print(f"Exported HTML timetable -> {output}")
        return 0

    placements = [
        PlacedSessionWithRoom(
            session_id=p["session_id"],
            week=p["week"],
            day=p["day"],
            slot=p["slot"],
            course_code=p["course_code"],
            group_ids=p.get("group_ids", []),
            teacher_codes=p.get("teacher_codes", []),
            room_id=p.get("room_id"),
            room_label=p.get("room_label"),
        )
        for p in placements_raw
    ]

    from cal_iut.calendar.academic import semester_week_offset
    from cal_iut.ingestion.constraints_loader import load_all_constraints as _load_cal

    _bundle = _load_cal(config_dir.parents[1])
    # `sessions` n'existait pas ici (NameError à chaque `cal-iut export
    # --format csv|json`, trouvé par `ruff check --select F82` en CI).
    _sessions = list(sessions_by_id.values())
    _semestre = _sessions[0].semestre if _sessions else "S1"
    rows = build_export_rows(
        placements, sessions_by_id,
        _bundle.calendar, semester_week_offset(_bundle.calendar, _semestre),
    )
    output = Path(args.output)

    if args.format == "csv":
        output.write_text(to_csv(rows), encoding="utf-8-sig")
    else:
        output.write_text(json.dumps(to_json(rows), ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"Exported {len(rows)} rows -> {output}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Générateur d'emplois du temps IUT MMI Troyes")
    sub = parser.add_subparsers(dest="command", required=True)

    doctor_parser = sub.add_parser(
        "doctor", help="Vérifier que tout est en place et dire quoi faire ensuite"
    )
    doctor_parser.add_argument("--project-root", default=None)
    doctor_parser.set_defaults(func=cmd_doctor)

    refresh_parser = sub.add_parser(
        "refresh", help="Récupérer maquette + progression officielles et voir ce qui change"
    )
    refresh_parser.add_argument("--project-root", default=None)
    refresh_parser.add_argument(
        "--ecrire", action="store_true",
        help="Appliquer réellement (sans ce drapeau, rien n'est modifié)",
    )
    refresh_parser.add_argument(
        "--depuis", default=None,
        help="Dossier local contenant maquette.json et progression.json (au lieu du serveur)",
    )
    refresh_parser.set_defaults(func=cmd_refresh)

    regles_parser = sub.add_parser(
        "regles", help="Lister en français les règles métier actuellement déclarées"
    )
    regles_parser.add_argument("--project-root", default=None)
    regles_parser.add_argument("--json", action="store_true")
    regles_parser.set_defaults(func=cmd_regles)

    annee_parser = sub.add_parser(
        "annee", help="Tout dérouler : contraintes -> séances -> audit -> emploi du temps"
    )
    annee_parser.add_argument("--project-root", default=None)
    annee_parser.add_argument("--semestre-group", default="odd", choices=["odd", "even"])
    annee_parser.add_argument("--runs", type=int, default=6, help="Tentatives de résolution")
    annee_parser.add_argument("--heures", type=float, default=4.0, help="Budget horaire total")
    annee_parser.add_argument(
        "--sans-build", action="store_true",
        help="Ne pas régénérer les contraintes (si elles sont déjà à jour)",
    )
    annee_parser.add_argument(
        "--sans-audit", action="store_true",
        help="Continuer malgré les erreurs d'audit (déconseillé)",
    )
    annee_parser.set_defaults(func=cmd_annee)

    audit_parser = sub.add_parser(
        "audit",
        help="Vérifier données, configuration, capacité et résultat (ne résout rien)",
    )
    audit_parser.add_argument("--project-root", default=None)
    audit_parser.add_argument(
        "--timetable",
        default=None,
        help="Emploi du temps à vérifier en plus (ex. data/generated/timetable.json)",
    )
    audit_parser.add_argument("--weeks", type=int, default=24)
    audit_parser.add_argument("--fi-max-week", type=int, default=18)
    audit_parser.add_argument("--semestre-group", default="odd", choices=["odd", "even"])
    audit_parser.add_argument("--json", action="store_true", help="Sortie machine")
    audit_parser.add_argument(
        "--tout", action="store_true", help="Afficher aussi les contrôles passés"
    )
    audit_parser.set_defaults(func=cmd_audit)

    completer_parser = sub.add_parser(
        "completer",
        help="Placer les séances qu'un run a laissées de côté (sans serveur)",
    )
    completer_parser.add_argument(
        "--timetable",
        required=True,
        help="Emploi du temps à compléter (ex. data/generated/timetable.json)",
    )
    completer_parser.add_argument(
        "--output",
        default=None,
        help="Fichier de sortie (par défaut : réécrit le fichier d'entrée)",
    )
    completer_parser.set_defaults(func=cmd_completer)

    fetch_parser = sub.add_parser("fetch", help="Télécharger les exports JSON")
    fetch_parser.add_argument(
        "--output",
        default=str(Path(__file__).resolve().parents[2] / "data" / "exports"),
    )
    fetch_parser.set_defaults(func=cmd_fetch)

    ingest_parser = sub.add_parser("ingest", help="Fusionner et normaliser les données")
    ingest_parser.add_argument("--config-dir", default=str(_default_config_dir()))
    ingest_parser.add_argument("--output-dir", default=str(_default_output_dir()))
    ingest_parser.add_argument("--parcours", default=None, help="Ex: BUT1, BUT2-DEV-FI")
    ingest_parser.add_argument("--semestre", default=None, help="Ex: S1")
    ingest_parser.add_argument("--from-cache", default=None, help="Dossier avec maquette.json")
    ingest_parser.add_argument(
        "--semestre-group",
        choices=["odd", "even"],
        default=None,
        help=(
            "Run global multi-parcours : ingère TOUS les parcours pour un groupe de "
            "semestres concurrents (odd=S1+S3+S5, even=S2+S4+S6) au lieu d'un seul "
            "parcours/semestre — prioritaire sur --parcours/--semestre si fourni."
        ),
    )
    ingest_parser.set_defaults(func=cmd_ingest)

    solve_parser = sub.add_parser("solve", help="Lancer le solveur CP-SAT")
    solve_parser.add_argument("--config-dir", default=str(_default_config_dir()))
    solve_parser.add_argument("--sessions", default=str(_default_output_dir() / "sessions.json"))
    solve_parser.add_argument(
        "--weeks",
        type=int,
        default=None,
        help="Par défaut (non fourni) : calculé depuis le calendrier réel jusqu'au 1er février 2027 (S2) pour S1/S3/S5",
    )
    solve_parser.add_argument(
        "--fi-max-week",
        type=int,
        default=None,
        help=(
            "Mode --decomposed uniquement : borne les parcours FI (non-FC) à cette "
            "semaine-index (incluse), permet à --weeks d'étendre l'horizon pour les "
            "seuls parcours FC (retour utilisateur 06/08/2026, cf. docs/DATA.md §33). "
            "Non fourni = comportement inchangé, tous les parcours bornés à --weeks."
        ),
    )
    solve_parser.add_argument(
        "--time-limit",
        type=int,
        default=900,
        help="900s par défaut : nécessaire empiriquement pour un run complet BUT1-S1 (cf. docs/DATA.md §12.3)",
    )
    solve_parser.add_argument(
        "--num-workers",
        type=int,
        default=None,
        help=(
            "Parallélisme CP-SAT. Non fourni = nombre de processeurs logiques de "
            "la machine (détecté automatiquement). En mode --decomposed, ce budget "
            "est réparti entre les semaines résolues simultanément et les workers "
            "accordés à chacune."
        ),
    )
    solve_parser.add_argument(
        "--legacy-weighted",
        action="store_true",
        help=(
            "Utilise l'ancien mode somme pondérée (solve()) au lieu du mode par "
            "défaut en paliers lexicographiques (solve_tiered()) — filet de "
            "sécurité, cf. docs/DATA.md §12.3 pour le comparatif chiffré."
        ),
    )
    solve_parser.add_argument(
        "--decomposed",
        action="store_true",
        help=(
            "Utilise le solveur décomposé (ordre -> semaine -> jour/créneau, "
            "solve_decomposed()) au lieu du mode paliers — recommandé pour un "
            "run BUT1-S1 complet (plus fiable, ~1400 séances) là où le modèle "
            "joint peut ne pas converger dans le budget de temps ; cf. "
            "docs/DATA.md §14 pour l'architecture et le comparatif chiffré. "
            "Prioritaire sur --legacy-weighted si les deux sont fournis."
        ),
    )
    solve_parser.add_argument(
        "--warm-start",
        default=None,
        help="timetable.json d'un run précédent, utilisé comme point de départ (accélère sans changer les règles)",
    )
    solve_parser.add_argument(
        "--random-seed",
        type=int,
        default=None,
        help=(
            "Graine CP-SAT (défaut 2027). Deux graines différentes explorent des "
            "zones différentes de l'espace de recherche : c'est le levier le plus "
            "efficace quand un run échoue sur quelques semaines (cf. "
            "`_solve_week_with_retry`). Utilisé par `scripts/solve_until_ok.py` "
            "pour relancer jusqu'à obtenir un run complet."
        ),
    )
    solve_parser.add_argument(
        "--last-resort-seconds",
        type=float,
        default=None,
        help=(
            "Budget (s) de chaque tentative de DERNIER RECOURS sur une semaine "
            "en échec — défaut 300, 8 graines par semaine. L'abaisser fait "
            "échouer un run difficile plus vite, ce qui est préférable quand on "
            "relance en boucle (`scripts/solve_until_ok.py`)."
        ),
    )
    solve_parser.add_argument("--last-resort-seeds", type=int, default=None)
    solve_parser.add_argument(
        "--benders-rounds",
        type=int,
        default=None,
        help=(
            "Tours de la boucle de retour étage 3 -> étage 2 : chaque semaine "
            "PROUVÉE infaisable est réinjectée dans l'affectation des semaines "
            "comme interdiction explicite, puis on recommence. 0 désactive."
        ),
    )
    solve_parser.add_argument(
        "--attempts",
        type=int,
        default=None,
        help=(
            "Nombre de fois où TOUT le pipeline est relancé en interne si des "
            "semaines échouent (défaut 3). Mettre 1 quand on boucle déjà à "
            "l'extérieur (`scripts/solve_until_ok.py`) : la diversité de graines "
            "vient alors de la boucle, et chaque tentative est journalisée."
        ),
    )
    solve_parser.add_argument("--gap-weight", type=int, default=None)
    solve_parser.add_argument("--no-gaps", action="store_true", help="Désactiver objectif trous")
    solve_parser.add_argument("--no-ordonnancement", action="store_true")
    solve_parser.add_argument("--no-rooms", action="store_true")
    solve_parser.add_argument("--limit", type=int, default=None)
    solve_parser.add_argument("--course", default=None)
    solve_parser.add_argument("--output", default=str(_default_output_dir() / "timetable.json"))
    solve_parser.add_argument(
        "--semestre-group",
        choices=["odd", "even"],
        default=None,
        help=(
            "Résout un run global multi-parcours (odd=S1+S3+S5, even=S2+S4+S6) — "
            "`--sessions` doit provenir d'un `cal-iut ingest --semestre-group <même valeur>`. "
            "Résout l'horizon/calendrier depuis le semestre ancre du groupe (S1 pour odd, "
            "S2 pour even) puisque les 3 semestres d'un même groupe partagent le même axe "
            "temporel par construction (cf. SEMESTRE_GROUPS)."
        ),
    )
    solve_parser.add_argument(
        "--no-sae-supervisor-hard",
        action="store_true",
        help=(
            "Indisponibilité référent SAE (retour utilisateur 11/08/2026) en objectif MOU "
            "(pénalité, évitée si possible) au lieu de blocage dur. Par défaut, dur — mais "
            "confirmé empiriquement catastrophique en --decomposed sur un run complet réel "
            "(2 semaines en échec sans ce mécanisme -> 13 avec, cf. docs/DATA.md §49) : "
            "utiliser ce drapeau pour tout run --decomposed multi-semestres complet."
        ),
    )
    solve_parser.add_argument(
        "--spread-weight",
        type=int,
        default=None,
        help=(
            "Lissage étage 2 (--decomposed uniquement, cf. assign_weeks) : étale les séances "
            "d'un même cours/type/groupe sur l'horizon au lieu de les regrouper. Non fourni = "
            "défaut historique (2, calibré pour le modèle joint). Recommandé : 8 pour un run "
            "--decomposed multi-semestres complet — a résolu un blocage combinatoire sur 2 "
            "semaines (aucune ressource individuellement saturée) là où 2 échouait, cf. "
            "docs/DATA.md §49."
        ),
    )
    solve_parser.set_defaults(func=cmd_solve)

    load_run_parser = sub.add_parser(
        "load-run",
        help="Importer un timetable.json déjà résolu en base (pour cal-iut serve)",
    )
    load_run_parser.add_argument(
        "timetable",
        nargs="?",
        default=str(Path(__file__).resolve().parents[2] / "data" / "timetable_odd_fresh.json"),
    )
    load_run_parser.add_argument(
        "--semestre-group",
        choices=["odd", "even"],
        default="odd",
    )
    load_run_parser.set_defaults(func=cmd_load_run)

    prod_parser = sub.add_parser(
        "prod",
        help="Comparer / pousser le planning vers la production (cf. sync/prod.py)",
    )
    prod_parser.add_argument(
        "action",
        choices=["diff", "push", "pull", "pull-fichier"],
        help="diff = ne change rien ; push = local -> prod ; pull = prod -> local",
    )
    # Par défaut, le local est lu DIRECTEMENT dans SQLite : le serveur local
    # n'a pas à tourner pour savoir ce qui diffère de la production, et c'est
    # exactement la même source que celle que l'API sert.
    prod_parser.add_argument(
        "--local-url",
        default=None,
        help="lire le local via une API en marche plutôt que dans data/state/cal-iut.db",
    )
    prod_parser.add_argument(
        "--appliquer", action="store_true",
        help="push : envoyer RÉELLEMENT (sans ce drapeau, simple simulation)",
    )
    prod_parser.add_argument("--detail", type=int, default=10, help="lignes affichées par catégorie")
    prod_parser.set_defaults(func=cmd_prod)

    poste_parser = sub.add_parser(
        "poste",
        help="Calculer un semestre sur ce poste avec les données de la production (cf. generation/poste.py)",
    )
    poste_parser.add_argument(
        "action",
        choices=["recuperer", "generer", "envoyer"],
        help="recuperer = prod -> poste (données du calcul) ; generer = calcul ici ; envoyer = brouillon -> prod",
    )
    poste_parser.add_argument("--semestre-group", choices=["odd", "even"], default="even")
    poste_parser.add_argument("--tentatives", type=int, default=None)
    poste_parser.add_argument("--heures", type=float, default=None)
    poste_parser.add_argument("--num-workers", type=int, default=None, dest="num_workers")
    poste_parser.add_argument("--generation", default=None, help="envoyer : identifiant (défaut : la dernière terminée)")
    poste_parser.add_argument(
        "--appliquer", action="store_true",
        help="envoyer : déposer RÉELLEMENT le brouillon (sans ce drapeau, simple simulation)",
    )
    poste_parser.set_defaults(func=cmd_poste)

    lisser_parser = sub.add_parser(
        "lisser",
        help="Lisser le planning d'une promo (pas de 8h, pas de trou, journées équilibrées) — simulation par défaut",
    )
    lisser_parser.add_argument("--parcours", default="BUT3-DEV-FC")
    lisser_parser.add_argument("--temps", type=float, default=90.0, help="secondes de calcul (défaut 90)")
    lisser_parser.add_argument("--meme-semaine", action="store_true", help="aucune séance ne change de semaine")
    lisser_parser.add_argument("--prod", action="store_true", help="travailler sur la production (clé API du .env)")
    lisser_parser.add_argument("--appliquer", action="store_true", help="écrire réellement (sinon simulation)")
    lisser_parser.add_argument("--json", default=None, help="enregistrer la proposition dans ce fichier")
    lisser_parser.set_defaults(func=cmd_lisser)

    trafic_parser = sub.add_parser(
        "trafic", help="Plus gros clients (IP) et liste de blocage — anti-aspiration (docs/ANTI-ASPIRATION.md)"
    )
    trafic_parser.add_argument("--prod", action="store_true", help="lire la production (clé API admin du .env)")
    trafic_parser.add_argument("--fenetre", choices=["15min", "1h", "24h"], default="1h")
    trafic_parser.add_argument("--limite", type=int, default=30, help="nombre de clients affichés")
    trafic_parser.set_defaults(func=cmd_trafic)

    bloquer_parser = sub.add_parser(
        "bloquer", help="Bloquer une IP, une plage (CIDR) ou un User-Agent (403) — anti-aspiration"
    )
    bloquer_parser.add_argument("cible", nargs="?", help="IP (203.0.113.7) ou plage (203.0.113.0/24)")
    bloquer_parser.add_argument("--ua", default=None, help="motif de User-Agent (sous-chaîne, casse ignorée)")
    bloquer_parser.add_argument("--motif", required=True, help="pourquoi (visible dans l'écran Trafic)")
    bloquer_parser.add_argument("--duree", default="24h", help="1h, 24h, 7j… ou « permanent » (défaut 24h)")
    bloquer_parser.add_argument("--forcer", action="store_true", help="même si le blocage vise votre propre accès")
    bloquer_parser.add_argument("--prod", action="store_true", help="bloquer en production (clé API admin du .env)")
    bloquer_parser.set_defaults(func=cmd_bloquer)

    debloquer_parser = sub.add_parser("debloquer", help="Retirer un blocage (identifiant donné par `cal-iut trafic`)")
    debloquer_parser.add_argument("id")
    debloquer_parser.add_argument("--prod", action="store_true", help="en production (clé API admin du .env)")
    debloquer_parser.set_defaults(func=cmd_debloquer)

    sauvegarder_base_parser = sub.add_parser(
        "sauvegarder-base",
        help="Sauvegarder la base SQLite (copie cohérente, data/state/sauvegardes_db/, 30 jours)",
    )
    sauvegarder_base_parser.add_argument("--base", default=None, help="base à sauvegarder (défaut : data/state/cal-iut.db)")
    sauvegarder_base_parser.add_argument("--sortie", default=None, help="fichier de sortie (défaut : sauvegarde du jour)")
    sauvegarder_base_parser.set_defaults(func=cmd_sauvegarder_base)

    reseau_parser = sub.add_parser(
        "celcat-reseau", help="Vérifier l'accès à Celcat (VPN AnyConnect)"
    )
    reseau_parser.add_argument("--url", help="URL de Celcat (defaut : CELCAT_URL du .env)")
    reseau_parser.add_argument(
        "--connecter",
        action="store_true",
        help="tenter de monter le VPN (identifiants VPN_* du .env) avant de vérifier",
    )
    reseau_parser.set_defaults(func=cmd_celcat_reseau)

    essai_parser = sub.add_parser(
        "celcat-essai-regle",
        aliases=["celcat-essai-sans-module"],
        help="Essayer une règle d'envoi de celcat.yaml (WR100BU, PTUT) : simulation, ou canari en base d'entraînement",
    )
    essai_parser.add_argument("--cours", default="", help="règle d'un cours (ex. WR100BU)")
    essai_parser.add_argument("--type", default="", help="règle d'un type de séance (ex. PTUT)")
    essai_parser.add_argument("--seance", default="", help="identifiant de séance (défaut : la première envoyée par la règle)")
    essai_parser.add_argument(
        "--comme-type", action="store_true",
        help="avec --type et --seance : essayer cette séance COMME si elle était de ce type (aucune séance du type placée)",
    )
    essai_parser.add_argument(
        "--base", default="URCA_FORMATION",
        help="base Celcat (défaut URCA_FORMATION ; URCA_2026 accepté en simulation seulement)",
    )
    essai_parser.add_argument(
        "--ecrire", action="store_true",
        help="créer, relire puis supprimer UN évènement — base d'entraînement seulement",
    )
    essai_parser.add_argument("--vpn", action="store_true", help="monter le VPN si Celcat n'est pas joignable en direct")
    essai_parser.add_argument("--group-id", type=int, default=None, help="group_id Celcat à utiliser (sinon celcat_groupes.yaml)")
    essai_parser.add_argument("--attendre", action="store_true", help="attendre Entrée avant de supprimer l'évènement")
    essai_parser.add_argument("--json", default=None, help="écrire la charge et la relecture dans ce fichier")
    essai_parser.set_defaults(func=cmd_celcat_essai_regle)


    celcat_parser = sub.add_parser("celcat", help="Celcat en lecture seule (occupations hors MMI…)")
    celcat_sub = celcat_parser.add_subparsers(dest="celcat_commande", required=True)
    occ_parser = celcat_sub.add_parser(
        "occupations",
        help="Occupations HORS MMI des salles et enseignants surveillés (lecture seule)",
    )
    occ_parser.add_argument(
        "--ressource", action="append", metavar="H018|AFR",
        help="salle (H018, H.018, h018) ou trigramme enseignant ; répétable ou séparé par des virgules",
    )
    occ_parser.add_argument("--du", help="début de période (AAAA-MM-JJ, défaut : lundi de cette semaine)")
    occ_parser.add_argument("--au", help="fin de période (AAAA-MM-JJ, défaut : 31 juillet)")
    occ_parser.add_argument(
        "--ecrire-fichier", action="store_true",
        help="dépose data/state/celcat_occupations_externes.json (relevé complet seulement, sans --ressource)",
    )
    occ_parser.add_argument("--vpn", action="store_true", help="monter le VPN si Celcat n'est pas joignable en direct")
    occ_parser.add_argument("--base", default="URCA_2026", help="base Celcat (lecture seule ; défaut URCA_2026)")
    occ_parser.add_argument("--details", action="store_true", help="liste aussi les évènements ignorés et pourquoi")
    occ_parser.add_argument("--simulation", metavar="FICHIER", help="rejoue un relevé JSON, sans réseau")
    occ_parser.set_defaults(func=cmd_celcat_occupations)

    md_parser = celcat_sub.add_parser(
        "matieres-doubles",
        help="Séances Celcat à plusieurs matières, d'après le dernier relevé (lecture seule)",
    )
    md_parser.set_defaults(func=cmd_celcat_matieres_doubles)

    serve_parser = sub.add_parser("serve", help="Démarrer l'API FastAPI")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8000)
    serve_parser.add_argument("--reload", action="store_true")
    serve_parser.set_defaults(func=cmd_serve)

    export_parser = sub.add_parser("export", help="Exporter le planning CSV/JSON/HTML")
    export_parser.add_argument("--timetable", default=str(_default_output_dir() / "timetable.json"))
    export_parser.add_argument("--sessions", default=str(_default_output_dir() / "sessions.json"))
    export_parser.add_argument("--config-dir", default=str(_default_config_dir()))
    export_parser.add_argument("--format", choices=["csv", "json", "html"], default="csv")
    export_parser.add_argument("--output", default=str(_default_output_dir() / "export.csv"))
    export_parser.add_argument(
        "--per-teacher",
        metavar="DOSSIER",
        default=None,
        help=(
            "--format html uniquement : écrit un fichier HTML autonome par "
            "enseignant dans ce dossier (planning-XXX.html), ne contenant que "
            "ses propres séances. Alternative au fichier commun + liens "
            "personnels, quand on préfère ne rien faire circuler d'autre."
        ),
    )
    export_parser.set_defaults(func=cmd_export)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
