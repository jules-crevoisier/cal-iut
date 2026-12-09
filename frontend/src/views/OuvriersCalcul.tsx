/**
 * Ouvriers de calcul : les postes qui calculent les semestres à la place du
 * petit serveur de production (09/12/2026). Un administrateur crée un
 * ouvrier, copie la commande Docker affichée UNE fois (elle contient son
 * jeton) et la lance sur n'importe quel PC ; la demande de calcul posée ici
 * est prise par un ouvrier, qui dépose un brouillon à relire.
 */

import { useCallback, useEffect, useState } from "react";

import {
  annulerDemandeCalcul,
  creerOuvrierCalcul,
  listTravaux,
  poserDemandeCalcul,
  revoquerOuvrierCalcul,
} from "../api/client";
import type { DemandeCalcul, OuvrierCalcul } from "../api/client";
import { CopyButton } from "../components/CopyButton";
import { confirmAsync } from "../utils/confirmDialog";
import "./OuvriersCalcul.css";

const STATUTS: Record<DemandeCalcul["statut"], string> = {
  en_attente: "En attente d’un ouvrier",
  prise: "En cours de calcul",
  terminee: "Terminée (brouillon déposé)",
  echouee: "Échec",
  annulee: "Annulée",
};

const GROUPES = [
  { cle: "odd", libelle: "Semestres impairs (S1, S3, S5)" },
  { cle: "even", libelle: "Semestres pairs (S2, S4, S6)" },
];

export function commandeDocker(urlSite: string, jeton: string): string {
  return (
    "docker build -t cal-iut-worker -f deploy/worker/Dockerfile " +
    "https://github.com/jules-crevoisier/cal-iut.git#main && " +
    `docker run -d --name cal-iut-worker --restart unless-stopped -e CAL_IUT_URL=${urlSite} ` +
    `-e CAL_IUT_WORKER_TOKEN=${jeton} cal-iut-worker`
  );
}

export function OuvriersCalcul() {
  const [workers, setWorkers] = useState<OuvrierCalcul[]>([]);
  const [demandes, setDemandes] = useState<DemandeCalcul[]>([]);
  const [nom, setNom] = useState("");
  const [groupe, setGroupe] = useState("even");
  const [commande, setCommande] = useState<string | null>(null);
  const [erreur, setErreur] = useState<string | null>(null);
  const [enCours, setEnCours] = useState(false);
  // Rien n'est demandé au serveur tant que le bloc est fermé.
  const [ouvert, setOuvert] = useState(false);

  const recharger = useCallback(async () => {
    try {
      const r = await listTravaux();
      setWorkers(r.workers);
      setDemandes(r.demandes);
    } catch (e) {
      setErreur(e instanceof Error ? e.message : "Erreur");
    }
  }, []);

  useEffect(() => {
    if (!ouvert) return;
    void recharger();
    const t = window.setInterval(() => void recharger(), 15000);
    return () => window.clearInterval(t);
  }, [recharger, ouvert]);

  const agir = async (action: () => Promise<void>) => {
    setEnCours(true);
    setErreur(null);
    try {
      await action();
      await recharger();
    } catch (e) {
      setErreur(e instanceof Error ? e.message : "Erreur");
    } finally {
      setEnCours(false);
    }
  };

  const creer = (e: React.FormEvent) => {
    e.preventDefault();
    if (!nom.trim()) return;
    void agir(async () => {
      const cree = await creerOuvrierCalcul(nom.trim());
      setCommande(commandeDocker(window.location.origin, cree.jeton));
      setNom("");
    });
  };

  const revoquer = async (w: OuvrierCalcul) => {
    const ok = await confirmAsync(
      `L’ouvrier « ${w.nom} » ne pourra plus prendre de calcul. Son calcul en cours retourne dans la file.`,
      { title: "Révoquer cet ouvrier", confirmLabel: "Révoquer", variant: "danger" },
    );
    if (ok) void agir(() => revoquerOuvrierCalcul(w.id));
  };

  const actives = demandes.some((d) => d.statut === "en_attente" || d.statut === "prise");

  return (
    <details className="dates-sae ouvriers-calcul" onToggle={(e) => setOuvert(e.currentTarget.open)}>
      <summary>
        <h3>Ouvriers de calcul</h3>
        <span className="muted">
          {workers.length === 0 ? "aucun ouvrier" : `${workers.length} ouvrier${workers.length > 1 ? "s" : ""}`}
        </span>
      </summary>
      <p className="muted">
        Le serveur ne calcule pas les semestres : un ouvrier (un PC avec Docker) le fait avec tous ses cœurs et dépose
        un brouillon à relire. Rien n’est publié ni envoyé à Celcat.
      </p>
      {erreur && <p className="alerte" role="alert">{erreur}</p>}

      <ul className="ouvriers-liste">
        {workers.map((w) => (
          <li key={w.id}>
            <span>
              <strong>{w.nom}</strong>{" "}
              <span className="muted">
                {w.dernier_contact ? `vu le ${new Date(w.dernier_contact).toLocaleString("fr-FR")}` : "jamais connecté"}
              </span>
            </span>
            <button type="button" className="btn btn--ghost btn--sm" disabled={enCours} onClick={() => void revoquer(w)}>
              Révoquer
            </button>
          </li>
        ))}
      </ul>

      <form className="ouvriers-ajout" onSubmit={creer}>
        <input
          aria-label="Nom du nouvel ouvrier"
          placeholder="Nom (ex. PC de Jules)"
          value={nom}
          maxLength={60}
          onChange={(e) => setNom(e.target.value)}
        />
        <button type="submit" className="btn btn--primary" disabled={enCours || !nom.trim()}>
          Créer un ouvrier
        </button>
      </form>

      {commande && (
        <div className="ouvriers-commande panel">
          <p>
            <strong>Commande à lancer sur le poste</strong> (Docker requis). Elle contient le jeton de l’ouvrier,
            affiché une seule fois.
          </p>
          <code>{commande}</code>
          <CopyButton text={commande} idleLabel="Copier la commande" className="btn btn--primary" />
          <button type="button" className="btn btn--ghost" onClick={() => setCommande(null)}>
            J’ai copié la commande
          </button>
        </div>
      )}

      <h4>Demandes de calcul</h4>
      <div className="ouvriers-ajout">
        <select aria-label="Semestres à calculer" value={groupe} onChange={(e) => setGroupe(e.target.value)}>
          {GROUPES.map((g) => (
            <option key={g.cle} value={g.cle}>
              {g.libelle}
            </option>
          ))}
        </select>
        <button
          type="button"
          className="btn btn--primary"
          disabled={enCours || actives || workers.length === 0}
          onClick={() => void agir(async () => void (await poserDemandeCalcul(groupe)))}
        >
          Demander le calcul à un ouvrier
        </button>
      </div>
      <ul className="ouvriers-liste">
        {demandes.slice(0, 6).map((d) => (
          <li key={d.id}>
            <span>
              {GROUPES.find((g) => g.cle === d.parametres.semestre_group)?.libelle ?? d.parametres.semestre_group} ·{" "}
              <strong>{STATUTS[d.statut]}</strong>
              {d.run_id != null && <span className="muted"> · brouillon n° {d.run_id}</span>}
              {d.erreur && <span className="muted"> · {d.erreur}</span>}
            </span>
            {(d.statut === "en_attente" || d.statut === "prise") && (
              <button
                type="button"
                className="btn btn--ghost btn--sm"
                disabled={enCours}
                onClick={() => void agir(() => annulerDemandeCalcul(d.id))}
              >
                Annuler
              </button>
            )}
          </li>
        ))}
      </ul>
    </details>
  );
}
