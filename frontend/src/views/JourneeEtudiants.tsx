/**
 * Nouveau semestre → « Journées des étudiants » (02/12/2026).
 *
 * Demande de Jules : condenser les cours pour les étudiants (peu de jours de
 * présence, pas de trous, pas de lundi 8 h ni de vendredi après-midi, pas de
 * journée de 8 h à 18 h 30), et ne commencer le semestre des alternants
 * qu'une fois leurs cours de l'autre semestre terminés. Chaque choix fait
 * pour le printemps 2027 se règle ici pour les semestres suivants.
 */
import { useEffect, useState } from "react";

import {
  lireJourneeEtudiants,
  reglerJourneeEtudiants,
  retablirJourneeEtudiants,
  type JourneeEtudiants as Valeurs,
  type JourneeEtudiantsReponse,
} from "../api/client";

type ClePoids = Exclude<keyof Valeurs, "parcours_sans_8h" | "plafond_alternants_but3" | "plafond_autres">;

const POIDS: { cle: ClePoids; libelle: string }[] = [
  { cle: "trou", libelle: "Trou dans la journée" },
  { cle: "jour_de_presence", libelle: "Jour de présence en plus" },
  { cle: "seance_seule", libelle: "Journée à une seule séance" },
  { cle: "lundi_8h", libelle: "Cours le lundi à 8 h" },
  { cle: "vendredi_apres_midi", libelle: "Cours le vendredi après-midi" },
  { cle: "journee_8h_18h30", libelle: "Journée de 8 h à 18 h 30" },
  { cle: "huit_heures", libelle: "Cours à 8 h (parcours cochés ci-dessous)" },
  { cle: "depassement", libelle: "Créneau au-delà du maximum par jour" },
];

const PLAFONDS: { cle: "plafond_alternants_but3" | "plafond_autres"; libelle: string }[] = [
  { cle: "plafond_alternants_but3", libelle: "Créneaux par jour, alternants et 3e année" },
  { cle: "plafond_autres", libelle: "Créneaux par jour, autres promotions" },
];

/** Case et libellé sur une ligne : les `label` du formulaire sont en colonne. */
const LIGNE = { display: "flex", flexDirection: "row", alignItems: "center", gap: "0.4rem" } as const;
const CADRE = {
  flexBasis: "100%",
  border: "1px solid var(--border, currentColor)",
  borderRadius: "8px",
  display: "flex",
  flexWrap: "wrap",
  gap: "0.4rem 1.2rem",
} as const;

function identiques(a: Valeurs, b: Valeurs): boolean {
  return (
    POIDS.every(({ cle }) => a[cle] === b[cle]) &&
    PLAFONDS.every(({ cle }) => a[cle] === b[cle]) &&
    [...a.parcours_sans_8h].sort().join() === [...b.parcours_sans_8h].sort().join()
  );
}

export function JourneeEtudiants({ groupe, onModifie }: { groupe: string; onModifie: () => void }) {
  const [donnees, setDonnees] = useState<JourneeEtudiantsReponse | null>(null);
  const [saisie, setSaisie] = useState<Valeurs | null>(null);
  const [debuts, setDebuts] = useState<Record<string, string | null>>({});
  const [occupe, setOccupe] = useState(false);
  const [erreur, setErreur] = useState<string | null>(null);

  const recevoir = (r: JourneeEtudiantsReponse) => {
    setDonnees(r);
    setSaisie({ ...r.valeurs, parcours_sans_8h: [...r.valeurs.parcours_sans_8h] });
    setDebuts({ ...r.debuts });
  };

  useEffect(() => {
    let perime = false;
    setDonnees(null);
    setSaisie(null);
    setErreur(null);
    lireJourneeEtudiants(groupe)
      .then((r) => {
        if (!perime && r?.valeurs && r?.origine && Array.isArray(r?.parcours)) recevoir(r);
      })
      .catch(() => undefined);
    return () => {
      perime = true;
    };
  }, [groupe]);

  if (!donnees || !saisie) return null;

  const verrouille = donnees.verrouille !== null;
  const alternants = Object.keys(donnees.debuts).sort();
  const change =
    !identiques(saisie, donnees.valeurs) || alternants.some((p) => (debuts[p] || null) !== donnees.debuts[p]);
  const valide =
    POIDS.every(({ cle }) => Number.isInteger(saisie[cle]) && saisie[cle] >= 0 && saisie[cle] <= donnees.poids_maxi) &&
    PLAFONDS.every(
      ({ cle }) =>
        Number.isInteger(saisie[cle]) && saisie[cle] >= donnees.plafond_mini && saisie[cle] <= donnees.plafond_maxi,
    );

  const agir = async (action: () => Promise<JourneeEtudiantsReponse>) => {
    setOccupe(true);
    setErreur(null);
    try {
      recevoir(await action());
      onModifie();
    } catch (e) {
      setErreur(e instanceof Error ? e.message : "L’enregistrement a échoué");
    } finally {
      setOccupe(false);
    }
  };

  const basculer = (parcours: string) =>
    setSaisie({
      ...saisie,
      parcours_sans_8h: saisie.parcours_sans_8h.includes(parcours)
        ? saisie.parcours_sans_8h.filter((p) => p !== parcours)
        : [...saisie.parcours_sans_8h, parcours],
    });

  return (
    <details className="dates-sae regles-modules">
      <summary>
        <h3>Journées des étudiants</h3>
        <span className="muted">
          Cours regroupés, {donnees.valeurs.plafond_alternants_but3} créneaux par jour au plus pour les alternants et
          les 3e année, {donnees.valeurs.plafond_autres} pour les autres
          {donnees.personnalise ? "" : " (valeurs d’origine)"}
        </span>
      </summary>
      <p className="muted">
        Le calcul regroupe les cours de chaque étudiant sur peu de jours et sans trous, et évite le lundi à 8 h, le
        vendredi après-midi et les journées de 8 h à 18 h 30. Ce sont des préférences : plus un poids est élevé, plus
        elle passe avant les autres, et avant le confort des enseignants. De 0 à {donnees.poids_maxi}, 0 la coupe.
      </p>
      {donnees.verrouille && <p className="muted">{donnees.verrouille}</p>}
      {erreur && (
        <p className="alerte" role="alert">
          {erreur}
        </p>
      )}
      {!verrouille && (
        <form
          className="seances-annulees-ajout"
          onSubmit={(e) => {
            e.preventDefault();
            if (!change || !valide) return;
            void agir(() => reglerJourneeEtudiants(groupe, saisie, debuts));
          }}
        >
          {POIDS.map(({ cle, libelle }) => (
            <label key={cle}>
              {libelle}
              <span className="plafonds-champ">
                <input
                  type="number"
                  min={0}
                  max={donnees.poids_maxi}
                  value={Number.isFinite(saisie[cle]) ? saisie[cle] : ""}
                  aria-label={libelle}
                  onChange={(e) => setSaisie({ ...saisie, [cle]: e.target.valueAsNumber })}
                />
                <span className="muted">
                  {saisie[cle] === 0 ? "coupée" : "poids"}
                  {saisie[cle] !== donnees.origine[cle] && ` (origine : ${donnees.origine[cle]})`}
                </span>
              </span>
            </label>
          ))}
          {PLAFONDS.map(({ cle, libelle }) => (
            <label key={cle}>
              {libelle}
              <span className="plafonds-champ">
                <input
                  type="number"
                  min={donnees.plafond_mini}
                  max={donnees.plafond_maxi}
                  value={Number.isFinite(saisie[cle]) ? saisie[cle] : ""}
                  aria-label={libelle}
                  onChange={(e) => setSaisie({ ...saisie, [cle]: e.target.valueAsNumber })}
                />
                <span className="muted">
                  de {donnees.plafond_mini} à {donnees.plafond_maxi}
                  {saisie[cle] !== donnees.origine[cle] && ` (origine : ${donnees.origine[cle]})`}
                </span>
              </span>
            </label>
          ))}
          <fieldset style={CADRE}>
            <legend>Parcours pour lesquels le 8 h est évité tous les jours</legend>
            {donnees.parcours.map((parcours) => (
              <label key={parcours} style={LIGNE}>
                <input
                  type="checkbox"
                  checked={saisie.parcours_sans_8h.includes(parcours)}
                  onChange={() => basculer(parcours)}
                />{" "}
                {parcours}
              </label>
            ))}
          </fieldset>
          {alternants.length > 0 && (
            <fieldset style={CADRE}>
              <legend>Premier jour de cours des alternants</legend>
              <p className="muted" style={{ flexBasis: "100%", margin: 0 }}>
                Sans date, le calcul commence la semaine qui suit leur dernier cours de l’autre semestre.
              </p>
              {alternants.map((parcours) => (
                <label key={parcours}>
                  {parcours}
                  <span className="plafonds-champ">
                    <input
                      type="date"
                      value={debuts[parcours] ?? ""}
                      aria-label={`Premier jour de cours, ${parcours}`}
                      onChange={(e) => setDebuts({ ...debuts, [parcours]: e.target.value || null })}
                    />
                    <span className="muted">{debuts[parcours] ? "date saisie" : "déduit automatiquement"}</span>
                  </span>
                </label>
              ))}
            </fieldset>
          )}
          <button type="submit" className="btn btn--sm" disabled={occupe || !change || !valide}>
            Enregistrer ces préférences
          </button>
          {donnees.personnalise && (
            <button
              type="button"
              className="btn btn--sm"
              disabled={occupe}
              onClick={() => void agir(() => retablirJourneeEtudiants(groupe))}
            >
              Revenir aux valeurs d’origine
            </button>
          )}
        </form>
      )}
    </details>
  );
}
