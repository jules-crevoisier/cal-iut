/**
 * Nouveau semestre → « Début des cours et journées des enseignants » (01/12/2026).
 *
 * Deux choix que le calcul faisait seul : la semaine où commencent les cours
 * des étudiants en formation initiale (en septembre la première semaine est
 * une semaine d'accueil, pas en février), et l'importance donnée au fait de
 * ne pas faire venir un enseignant pour une seule séance. Ils se règlent
 * ici, par semestre.
 *
 * 04/12/2026 : troisième choix, les journées étirées. Retour de Kyllian
 * Bresson sur le planning du semestre pair, où un enseignant avait cours à
 * 8 h puis à 17 h le même jour.
 */
import { useEffect, useState } from "react";

import {
  lirePreferencesCalcul,
  reglerPreferencesCalcul,
  retablirPreferencesCalcul,
  type PreferencesCalcul as Preferences,
  type PreferencesCalculReponse,
} from "../api/client";

/** Un trou dans la journée des étudiants pèse 100 dans le calcul. */
const POIDS_D_UN_TROU = 100;

/** « 2027-02-01 » → « lundi 1er février 2027 ». */
export function lundiEnClair(iso: string): string {
  const [a, m, j] = iso.split("-").map(Number);
  const texte = new Date(a, m - 1, j).toLocaleDateString("fr-FR", {
    weekday: "long",
    day: "numeric",
    month: "long",
    year: "numeric",
  });
  return texte.replace(/ 1 /, " 1er ");
}

export function PreferencesCalcul({
  groupe,
  onModifie,
}: {
  groupe: string;
  onModifie: () => void;
}) {
  const [donnees, setDonnees] = useState<PreferencesCalculReponse | null>(null);
  const [saisie, setSaisie] = useState<Preferences | null>(null);
  const [occupe, setOccupe] = useState(false);
  const [erreur, setErreur] = useState<string | null>(null);

  const recevoir = (r: PreferencesCalculReponse) => {
    setDonnees(r);
    setSaisie({
      premiere_semaine_fi: r.premiere_semaine_fi,
      journee_a_une_seance: r.journee_a_une_seance,
      journee_etiree: r.journee_etiree,
      jours_presence: r.jours_presence,
    });
  };

  useEffect(() => {
    let perime = false;
    setDonnees(null);
    setSaisie(null);
    setErreur(null);
    lirePreferencesCalcul(groupe)
      .then((r) => {
        if (!perime && r?.origine && Array.isArray(r?.lundis)) recevoir(r);
      })
      .catch(() => undefined);
    return () => {
      perime = true;
    };
  }, [groupe]);

  if (!donnees || !saisie) return null;

  const verrouille = donnees.verrouille !== null;
  const change =
    saisie.premiere_semaine_fi !== donnees.premiere_semaine_fi ||
    saisie.journee_a_une_seance !== donnees.journee_a_une_seance ||
    saisie.journee_etiree !== donnees.journee_etiree ||
    saisie.jours_presence !== donnees.jours_presence;
  const poidsValide = (poids: number) => Number.isInteger(poids) && poids >= 0 && poids <= donnees.poids_maxi;
  const valide = poidsValide(saisie.journee_a_une_seance) && poidsValide(saisie.journee_etiree) &&
    poidsValide(saisie.jours_presence);
  const lundi = donnees.lundis[donnees.premiere_semaine_fi];

  const agir = async (action: () => Promise<PreferencesCalculReponse>) => {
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

  return (
    <details className="dates-sae regles-modules">
      <summary>
        <h3>Début des cours et journées des enseignants</h3>
        <span className="muted">
          Cours dès le {lundi ? lundiEnClair(lundi) : "début du semestre"},{" "}
          {donnees.journee_a_une_seance === 0
            ? "journées à une seule séance acceptées"
            : "journées à une seule séance évitées"}
          {donnees.journee_etiree === 0 ? ", journées étirées acceptées" : ", journées étirées évitées"}
          {donnees.personnalise ? "" : " (valeurs d’origine)"}
        </span>
      </summary>
      <p className="muted">
        La première semaine de cours concerne les étudiants en formation initiale : en septembre la
        première semaine du semestre est une semaine d’accueil, en février les cours commencent tout
        de suite. Les alternants suivent leur propre calendrier.
      </p>
      <p className="muted">
        Le calcul évite de faire venir un enseignant pour une seule séance de 1 h 30 dans la journée.
        C’est une préférence, pas une interdiction : plus le poids est élevé, plus elle passe avant le
        reste. Un trou dans la journée des étudiants pèse {POIDS_D_UN_TROU}. À 0, la préférence est
        coupée.
      </p>
      <p className="muted">
        Il évite aussi les journées étirées : un enseignant qui a cours tôt le matin puis en fin
        d’après-midi, avec plusieurs créneaux vides entre les deux. Un seul créneau vide est accepté
        (la pause de midi), chaque créneau vide de plus dans la journée compte pour ce poids.
      </p>
      <p className="muted">
        Pour les enseignants dont la journée est compacte (réglage « compacter la journée »), le calcul
        cherche aussi à regrouper leurs séances de la semaine sur le moins de jours possible : chaque
        jour de présence compte pour ce poids.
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
            void agir(() => reglerPreferencesCalcul(groupe, saisie));
          }}
        >
          <label>
            Première semaine de cours (formation initiale)
            <span className="plafonds-champ">
              <select
                value={saisie.premiere_semaine_fi}
                aria-label="Première semaine de cours"
                onChange={(e) => setSaisie({ ...saisie, premiere_semaine_fi: Number(e.target.value) })}
              >
                {donnees.lundis.map((iso, i) => (
                  <option key={iso} value={i}>
                    Semaine du {lundiEnClair(iso)}
                    {i === donnees.origine.premiere_semaine_fi ? " (origine)" : ""}
                  </option>
                ))}
              </select>
            </span>
          </label>
          <label>
            Éviter les journées à une seule séance (poids)
            <span className="plafonds-champ">
              <input
                type="number"
                min={0}
                max={donnees.poids_maxi}
                value={Number.isFinite(saisie.journee_a_une_seance) ? saisie.journee_a_une_seance : ""}
                aria-label="Poids des journées à une seule séance"
                onChange={(e) => setSaisie({ ...saisie, journee_a_une_seance: e.target.valueAsNumber })}
              />
              <span className="muted">
                {saisie.journee_a_une_seance === 0 ? "coupée" : `de 0 à ${donnees.poids_maxi}`}
                {saisie.journee_a_une_seance !== donnees.origine.journee_a_une_seance &&
                  ` (origine : ${donnees.origine.journee_a_une_seance})`}
              </span>
            </span>
          </label>
          <label>
            Éviter les journées étirées des enseignants (poids)
            <span className="plafonds-champ">
              <input
                type="number"
                min={0}
                max={donnees.poids_maxi}
                value={Number.isFinite(saisie.journee_etiree) ? saisie.journee_etiree : ""}
                aria-label="Poids des journées étirées"
                onChange={(e) => setSaisie({ ...saisie, journee_etiree: e.target.valueAsNumber })}
              />
              <span className="muted">
                {saisie.journee_etiree === 0 ? "coupée" : `de 0 à ${donnees.poids_maxi}`}
                {saisie.journee_etiree !== donnees.origine.journee_etiree &&
                  ` (origine : ${donnees.origine.journee_etiree})`}
              </span>
            </span>
          </label>
          <label>
            Regrouper les séances sur peu de jours (poids par jour de présence)
            <span className="plafonds-champ">
              <input
                type="number"
                min={0}
                max={donnees.poids_maxi}
                value={Number.isFinite(saisie.jours_presence) ? saisie.jours_presence : ""}
                aria-label="Poids des jours de présence"
                onChange={(e) => setSaisie({ ...saisie, jours_presence: e.target.valueAsNumber })}
              />
              <span className="muted">
                {saisie.jours_presence === 0 ? "coupée" : `de 0 à ${donnees.poids_maxi}`}
                {saisie.jours_presence !== donnees.origine.jours_presence &&
                  ` (origine : ${donnees.origine.jours_presence})`}
              </span>
            </span>
          </label>
          <button type="submit" className="btn btn--sm" disabled={occupe || !change || !valide}>
            Enregistrer ces préférences
          </button>
          {donnees.personnalise && (
            <button
              type="button"
              className="btn btn--sm"
              disabled={occupe}
              onClick={() => void agir(() => retablirPreferencesCalcul(groupe))}
            >
              Revenir aux valeurs d’origine
            </button>
          )}
        </form>
      )}
    </details>
  );
}
