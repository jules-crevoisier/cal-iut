import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { confirmAsync } from "../utils/confirmDialog";
import { OuvriersCalcul, commandeDocker } from "./OuvriersCalcul";

vi.mock("../utils/confirmDialog", () => ({ confirmAsync: vi.fn() }));

const appels: string[] = [];

function ouvrir(container: HTMLElement) {
  const d = container.querySelector("details") as HTMLDetailsElement;
  d.open = true;
  fireEvent(d, new Event("toggle"));
}

beforeEach(() => {
  appels.length = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const methode = init?.method ?? "GET";
      appels.push(`${methode} ${url}`);
      if (url.includes("/travaux/workers") && methode === "POST") {
        return { ok: true, status: 201, json: async () => ({ id: "w2", nom: "PC", jeton: "calw_secret", cree_par: "a", cree_le: "", dernier_contact: null }) };
      }
      if (url.includes("/travaux/workers/") && methode === "DELETE") return { ok: true, status: 200, json: async () => ({ ok: true }) };
      return {
        ok: true,
        status: 200,
        json: async () => ({
          workers: [{ id: "w1", nom: "PC de Jules", cree_par: "a", cree_le: "", dernier_contact: null }],
          demandes: [{ id: "d1", parametres: { semestre_group: "even" }, statut: "en_attente", cree_par: "a", cree_le: "", worker_id: null, erreur: null, run_id: null }],
        }),
      };
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.mocked(confirmAsync).mockReset();
});

it("construit la commande Docker avec le jeton", () => {
  const c = commandeDocker("https://x.test", "calw_abc");
  expect(c).toContain("CAL_IUT_URL=https://x.test");
  expect(c).toContain("CAL_IUT_WORKER_TOKEN=calw_abc");
});

it("liste les ouvriers et les demandes", async () => {
  const { container } = render(<OuvriersCalcul />);
  ouvrir(container);
  await waitFor(() => expect(screen.getByText("PC de Jules")).toBeInTheDocument());
  expect(screen.getByText("En attente d’un ouvrier")).toBeInTheDocument();
  // Une demande est déjà active : on n'en pose pas une seconde.
  expect(screen.getByRole("button", { name: /demander le calcul/i })).toBeDisabled();
});

it("affiche la commande avec le jeton à la création d'un ouvrier", async () => {
  const { container } = render(<OuvriersCalcul />);
  ouvrir(container);
  await waitFor(() => expect(screen.getByText("PC de Jules")).toBeInTheDocument());
  fireEvent.change(screen.getByLabelText("Nom du nouvel ouvrier"), { target: { value: "PC" } });
  fireEvent.click(screen.getByRole("button", { name: /créer un ouvrier/i }));
  await waitFor(() => expect(screen.getByText(/CAL_IUT_WORKER_TOKEN=calw_secret/)).toBeInTheDocument());
});

it("ne révoque qu'après confirmation", async () => {
  vi.mocked(confirmAsync).mockResolvedValue(false);
  const { container } = render(<OuvriersCalcul />);
  ouvrir(container);
  await waitFor(() => expect(screen.getByText("PC de Jules")).toBeInTheDocument());
  fireEvent.click(screen.getByRole("button", { name: "Révoquer" }));
  await waitFor(() => expect(confirmAsync).toHaveBeenCalled());
  expect(appels.some((a) => a.startsWith("DELETE"))).toBe(false);
});

it("ne demande rien au serveur tant que le bloc est fermé", () => {
  render(<OuvriersCalcul />);
  expect(appels).toEqual([]);
});
