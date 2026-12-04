/**
 * Routage par fragment d'URL (`#vue=prof&prof=KBR&mode=prof`) — même schéma
 * que la page HTML/JS historique (`export/templates/timetable.html`), pour
 * que les liens personnels générés côté serveur (annuaire, mailto) restent
 * valides quelle que soit l'interface qui les ouvre.
 *
 * Le fragment n'est JAMAIS envoyé au serveur : un lien `mode=prof` fonctionne
 * identiquement que la page soit servie par `cal-iut serve` ou ouverte
 * localement — propriété volontairement conservée du portage HTML.
 */

import { useCallback, useEffect, useState } from "react";

export type RouteView =
  | "accueil"
  | "semaine"
  | "groupe"
  | "prof"
  | "promo"
  | "reference"
  | "contraintes"
  | "apf"
  | "taches"
  | "aplacer"
  | "salle"
  | "salles-libres"
  | "cours"
  | "comptes"
  | "celcat"
  | "sauvegardes"
  | "generation"
  | "trafic"
  | "mcp";

/** Écrans du système de comptes (31/08/2026) — pré-authentification,
 * distincts des `RouteView` (qui supposent une session active) : lus AVANT
 * de savoir si quelqu'un est connecté. `confirme` est la cible du lien
 * envoyé par mail (`GET /auth/confirm-email`, redirection serveur) ;
 * `reinitialiser` celle du lien de mot de passe oublié — les deux portent
 * un jeton dans le fragment, jamais envoyé au serveur autrement que via le
 * paramètre `token` de leur propre requête POST. */
export type RouteCompte = "" | "inscription" | "mot-de-passe-oublie" | "confirme" | "reinitialiser";

export type RoutePanel = "" | "aplacer";

export interface Route {
  vue: RouteView | "";
  prof: string;
  groupe: string;
  salle: string;
  cours: string;
  panel: RoutePanel;
  sem: number | null;
  /** Jour (0 = lundi) — utilisé par la Vue Promo, qui affiche un jour à la
   *  fois : sans lui, un lien « telle séance, tel créneau » ouvre le bon
   *  écran mais pas le bon jour. */
  jour: number | null;
  /** "promo" (retour utilisateur 31/08/2026 : « un lien en plus ouvert à
   * tout le monde [...] accès à la vue promo ») — contrairement à
   * "prof"/"groupe", ne cible aucune entité : la Vue Promo entière, en
   * lecture seule. Même mécanisme public que les deux autres (cf.
   * `api/auth.py::verify_personal_link_param` — seule la présence de `t`
   * compte, jamais son contenu).
   * "salles" (retour utilisateur 25/09/2026, Jules, dicté : « on met ça en
   * lien public, comme ça les gens peuvent consulter ») — même mécanisme,
   * cible le tableau d'occupation des salles (`vue=salles-libres`) plutôt
   * qu'une entité ou toute la Vue Promo. */
  mode: "prof" | "groupe" | "promo" | "salles" | "";
  /** Code du lien personnel (prof ou groupe) — public depuis le
   * 28/08/2026 (`api/auth.py`), seul moyen pour un lien personnel de
   * contourner le mot de passe partagé. Jamais envoyé au serveur par LE
   * FRAGMENT lui-même (comme le reste du routage), mais lu une fois au
   * démarrage (App.tsx) pour être rejoué en paramètre de requête sur
   * chaque appel API (`api/client.ts::setAccessToken`). */
  t: string;
  /** Jeton d'un lien de relecture (04/12/2026, cf. `api/relecture.py`) : la
   * page publique montre le brouillon partagé avec les enseignants à la
   * place du planning en service. */
  relecture: string;
  /** Parcours à pré-sélectionner en Vue Promo (retour utilisateur
   * 05/09/2026 : chercher un groupe CM et cliquer dessus n'affichait QUE
   * les CM, sans pouvoir choisir les TD de la même promo). Posé par la
   * recherche globale (nouveau résultat « Promo », un par parcours
   * distinct) — la Vue Promo lit ce champ pour se filtrer sur l'arrivée,
   * exactement comme `sem`/`jour` la font déjà pour la semaine/le jour. */
  parcours: string;
  /** Écran de compte à afficher (inscription/reset/confirmation) — lu
   * indépendamment de `vue`, avant de savoir si une session existe. */
  compte: RouteCompte;
  /** Résultat de `GET /auth/confirm-email` (redirection serveur,
   * `#compte=confirme&statut=ok|erreur`) — jamais posé par le frontend
   * lui-même. */
  statut: "" | "ok" | "erreur";
  /** Jeton de réinitialisation de mot de passe (`#compte=reinitialiser
   * &token=...`, lien envoyé par mail) — à usage unique côté serveur. */
  token: string;
  /** Onglet d'un écran à onglets (Référence : `codes-celcat`…), pour qu'un
   * lien — « Données à compléter », blocages Celcat — ouvre le bon onglet
   * (30/09/2026, onglet « Codes Celcat »). */
  onglet: string;
  /** Sous-onglet (Codes Celcat : `cours`, `salles`, `enseignants`, `groupes`). */
  famille: string;
  /** Ligne visée dans cet onglet (code de cours, salle, trigramme…). */
  cle: string;
}

const EMPTY_ROUTE: Route = {
  vue: "",
  prof: "",
  groupe: "",
  salle: "",
  cours: "",
  panel: "",
  sem: null,
  jour: null,
  mode: "",
  t: "",
  relecture: "",
  compte: "",
  statut: "",
  token: "",
  parcours: "",
  onglet: "",
  famille: "",
  cle: "",
};

const ENTITY_RESET: Pick<
  Route,
  "prof" | "groupe" | "salle" | "cours" | "panel" | "compte" | "statut" | "token" | "parcours" | "onglet" | "famille" | "cle"
> = {
  prof: "",
  groupe: "",
  salle: "",
  cours: "",
  panel: "",
  compte: "",
  statut: "",
  token: "",
  parcours: "",
  onglet: "",
  famille: "",
  cle: "",
};

function asPanel(value: string | null): RoutePanel {
  return value === "aplacer" ? "aplacer" : "";
}

function canonicalize(route: Route): Route {
  if (route.vue === "aplacer") {
    return { ...route, vue: "promo", panel: "aplacer" };
  }
  return route;
}

const VUES_RETIREES: ReadonlySet<string> = new Set(["occupations"]);

function readHash(): Route {
  const raw = (window.location.hash || "").replace(/^#/, "");
  const params = new URLSearchParams(raw);
  // Vues retirées : un ancien lien (`#vue=occupations`, vue « Occupé ailleurs »
  // supprimée le 02/10/2026) retombe sur l'accueil au lieu d'une page vide.
  const brut = params.get("vue") ?? "";
  const vue = (VUES_RETIREES.has(brut) ? "" : brut) as RouteView | "";
  return canonicalize({
    vue,
    prof: params.get("prof") || "",
    groupe: params.get("groupe") || "",
    salle: params.get("salle") || "",
    cours: params.get("cours") || "",
    panel: asPanel(params.get("panel")),
    sem: params.get("sem") ? Number(params.get("sem")) : null,
    jour: params.get("jour") !== null ? Number(params.get("jour")) : null,
    mode: (params.get("mode") as Route["mode"]) || "",
    t: params.get("t") || "",
    relecture: params.get("relecture") || "",
    compte: (params.get("compte") as RouteCompte) || "",
    statut: (params.get("statut") as Route["statut"]) || "",
    token: params.get("token") || "",
    parcours: params.get("parcours") || "",
    onglet: params.get("onglet") || "",
    famille: params.get("famille") || "",
    cle: params.get("cle") || "",
  });
}

function toHash(route: Partial<Route>): string {
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(route)) {
    if (v !== "" && v !== null && v !== undefined) params.set(k, String(v));
  }
  return "#" + params.toString();
}

/** Construit un lien ABSOLU (partageable tel quel — mail, copier-coller). */
export function buildLink(patch: Partial<Route>): string {
  return window.location.origin + window.location.pathname + toHash(patch);
}

/** Vrai si la page vient d'être RECHARGÉE (F5), faux pour un lien ouvert ou
 *  collé. Tâche #24 : la semaine/le jour d'un clic passé (`#…&sem=21`)
 *  restaient dans l'adresse et ramenaient la même semaine à chaque
 *  rechargement, au lieu de la semaine du jour. Un lien partagé, lui, garde
 *  sa semaine : on ne purge que sur rechargement. */
function pageRechargee(): boolean {
  try {
    const nav = window.performance?.getEntriesByType?.("navigation")?.[0] as PerformanceNavigationTiming | undefined;
    return nav?.type === "reload";
  } catch {
    return false;
  }
}

export function routeInitiale(): Route {
  if (typeof window === "undefined") return EMPTY_ROUTE;
  const route = readHash();
  if (!pageRechargee() || (route.sem === null && route.jour === null)) return route;
  const purgee = { ...route, sem: null, jour: null };
  window.history.replaceState(null, "", toHash(purgee));
  return purgee;
}

export function useHashRoute(): {
  route: Route;
  setRoute: (patch: Partial<Route>) => void;
} {
  const [route, setRouteState] = useState<Route>(routeInitiale);

  useEffect(() => {
    const onHashChange = () => setRouteState(readHash());
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  const setRoute = useCallback((patch: Partial<Route>) => {
    setRouteState((prev) => {
      const base =
        patch.vue !== undefined && patch.vue !== prev.vue ? { ...prev, ...ENTITY_RESET, ...patch } : { ...prev, ...patch };
      const next = canonicalize(base);
      const hash = toHash(next);
      if (hash !== window.location.hash) {
        window.history.replaceState(null, "", hash);
      }
      return next;
    });
  }, []);

  return { route, setRoute };
}
