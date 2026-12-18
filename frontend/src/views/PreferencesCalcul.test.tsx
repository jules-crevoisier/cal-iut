/**
 * Nouveau semestre → Début des cours et journées des enseignants (01/12/2026).
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { PreferencesCalcul, lundiEnClair } from "./PreferencesCalcul";

const BASE = {
  semestre_group: "even",
  verrouille: null,
  premiere_semaine_fi: 0,
  journee_a_une_seance: 60,
  journee_etiree: 40,
  jours_presence: 100,
  origine: { premiere_semaine_fi: 0, journee_a_une_seance: 60, journee_etiree: 40, jours_presence: 100 },
  lundis: ["2027-02-01", "2027-02-08", "2027-02-15"],
  poids_maxi: 300,
  personnalise: false,
};

function stubFetch(reponse: Record<string, unknown>) {
  const appels: { url: string; init?: RequestInit }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      appels.push({ url: String(url), init });
      return Promise.resolve({ ok: true, json: async () => reponse });
    }),
  );
  return appels;
}

afterEach(() => vi.unstubAllGlobals());

describe("Début des cours et journées des enseignants", () => {
  it("écrit le lundi en clair", () => {
    expect(lundiEnClair("2027-02-01")).toBe("lundi 1er février 2027");
    expect(lundiEnClair("2027-02-15")).toBe("lundi 15 février 2027");
  });

  it("montre une date plutôt qu’un numéro de semaine, et enregistre", async () => {
    const appels = stubFetch(BASE);
    const onModifie = vi.fn();
    render(<PreferencesCalcul groupe="even" onModifie={onModifie} />);
    expect(
      await screen.findByText(
        /Cours dès le lundi 1er février 2027, journées à une seule séance évitées, journées étirées évitées \(valeurs d’origine\)/,
      ),
    ).toBeInTheDocument();
    const bouton = screen.getByRole("button", { name: "Enregistrer ces préférences" });
    expect(bouton).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Revenir aux valeurs d’origine" })).toBeNull();
    expect(screen.getByRole("option", { name: "Semaine du lundi 1er février 2027 (origine)" })).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Poids des journées à une seule séance"), { target: { value: "400" } });
    expect(bouton).toBeDisabled(); // hors bornes
    fireEvent.change(screen.getByLabelText("Poids des journées à une seule séance"), { target: { value: "0" } });
    expect(screen.getByText(/coupée \(origine : 60\)/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Première semaine de cours"), { target: { value: "1" } });
    fireEvent.click(bouton);
    await waitFor(() => expect(onModifie).toHaveBeenCalled());
    const envoi = appels.find((a) => a.init?.method === "PUT")!;
    expect(envoi.url).toContain("/generations/preferences/even");
    expect(JSON.parse(String(envoi.init?.body))).toEqual({
      premiere_semaine_fi: 1,
      journee_a_une_seance: 0,
      journee_etiree: 40,
      jours_presence: 100,
    });
  });

  it("règle le poids des journées étirées", async () => {
    const appels = stubFetch(BASE);
    render(<PreferencesCalcul groupe="even" onModifie={() => undefined} />);
    const champ = await screen.findByLabelText("Poids des journées étirées");
    const bouton = screen.getByRole("button", { name: "Enregistrer ces préférences" });
    fireEvent.change(champ, { target: { value: "301" } });
    expect(bouton).toBeDisabled(); // hors bornes
    fireEvent.change(champ, { target: { value: "80" } });
    expect(screen.getByText(/de 0 à 300 \(origine : 40\)/)).toBeInTheDocument();
    fireEvent.click(bouton);
    await waitFor(() => expect(appels.some((a) => a.init?.method === "PUT")).toBe(true));
    const envoi = appels.find((a) => a.init?.method === "PUT")!;
    expect(JSON.parse(String(envoi.init?.body))).toEqual({
      premiere_semaine_fi: 0,
      journee_a_une_seance: 60,
      journee_etiree: 80,
      jours_presence: 100,
    });
  });

  it("ne propose plus de modifier un semestre en service", async () => {
    stubFetch({ ...BASE, verrouille: "Le semestre impair est déjà en service." });
    render(<PreferencesCalcul groupe="odd" onModifie={() => undefined} />);
    expect(await screen.findByText("Le semestre impair est déjà en service.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Enregistrer ces préférences" })).toBeNull();
  });
});
