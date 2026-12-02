/**
 * Nouveau semestre → Journées des étudiants (02/12/2026).
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { JourneeEtudiants } from "./JourneeEtudiants";

const ORIGINE = {
  trou: 100,
  jour_de_presence: 40,
  seance_seule: 80,
  lundi_8h: 150,
  vendredi_apres_midi: 120,
  huit_heures: 80,
  parcours_sans_8h: ["BUT3-DEV-FC"],
  journee_8h_18h30: 60,
  plafond_alternants_but3: 5,
  plafond_autres: 6,
  depassement: 200,
};

const BASE = {
  semestre_group: "even",
  verrouille: null,
  valeurs: ORIGINE,
  origine: ORIGINE,
  poids_maxi: 500,
  plafond_mini: 3,
  plafond_maxi: 6,
  parcours: ["BUT1", "BUT3-CREACOM-FC", "BUT3-DEV-FC"],
  debuts: { "BUT3-CREACOM-FC": null, "BUT3-DEV-FC": null },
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

describe("Journées des étudiants", () => {
  it("règle les poids, le 8 h par parcours et le début des alternants", async () => {
    const appels = stubFetch(BASE);
    const onModifie = vi.fn();
    render(<JourneeEtudiants groupe="even" onModifie={onModifie} />);
    expect(
      await screen.findByText(/5 créneaux par jour au plus pour les alternants.*6 pour les autres.*valeurs d’origine/),
    ).toBeInTheDocument();
    const bouton = screen.getByRole("button", { name: "Enregistrer ces préférences" });
    expect(bouton).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Revenir aux valeurs d’origine" })).toBeNull();
    expect(screen.getByRole("checkbox", { name: "BUT3-DEV-FC" })).toBeChecked();
    expect(screen.getAllByText("déduit automatiquement")).toHaveLength(2);

    fireEvent.change(screen.getByLabelText("Cours le lundi à 8 h"), { target: { value: "600" } });
    expect(bouton).toBeDisabled(); // hors bornes
    fireEvent.change(screen.getByLabelText("Cours le lundi à 8 h"), { target: { value: "300" } });
    expect(screen.getByText(/poids \(origine : 150\)/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: "BUT3-CREACOM-FC" }));
    fireEvent.change(screen.getByLabelText("Premier jour de cours, BUT3-DEV-FC"), {
      target: { value: "2027-03-15" },
    });
    fireEvent.click(bouton);
    await waitFor(() => expect(onModifie).toHaveBeenCalled());

    const envoi = appels.find((a) => a.init?.method === "PUT");
    expect(envoi?.url).toContain("/generations/journee-etudiants/even");
    const corps = JSON.parse(String(envoi?.init?.body));
    expect(corps.valeurs.lundi_8h).toBe(300);
    expect(corps.valeurs.parcours_sans_8h).toEqual(["BUT3-DEV-FC", "BUT3-CREACOM-FC"]);
    expect(corps.debuts).toEqual({ "BUT3-CREACOM-FC": null, "BUT3-DEV-FC": "2027-03-15" });
  });

  it("ne propose rien à modifier quand le semestre est en service", async () => {
    stubFetch({ ...BASE, verrouille: "Le semestre impair est déjà en service." });
    render(<JourneeEtudiants groupe="odd" onModifie={vi.fn()} />);
    expect(await screen.findByText("Le semestre impair est déjà en service.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Enregistrer ces préférences" })).toBeNull();
  });
});
