/**
 * Signalement du 02/12/2026 : « les blocs de 3 heures, c'est 2 fois 1 heure et
 * demie [...] il faut que dans l'affichage, ça soit bien 2 à 1 heure et demie,
 * collés ». Une séance `dur: 2` se montre comme deux cases de 1h30.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { PromoView } from "./PromoView";
import { construireSvg } from "../utils/imageEdt";
import { emptyPayload, placedRow, testRoute } from "../test/payloadFixture";

const bloc = placedRow({ id: "bloc", w: 0, d: 0, s: 0, c: "WR210", n: "Atelier", t: "TP", dur: 2, g: ["but1-td-ab"] });
const payload = emptyPayload({
  groupLabels: { "but1-td-ab": "TD AB" },
  groupParcours: { "but1-td-ab": "BUT1" },
  groupKind: { "but1-td-ab": "td" },
  groupCohort: { "but1-td-ab": ["but1-td-ab"] },
  rows: [bloc],
});

describe("séance de deux créneaux", () => {
  it("vue promo : deux cartes, aucune ne s'annonce « 3 h »", () => {
    render(<PromoView payload={payload} route={testRoute({ vue: "promo", jour: 0, sem: 0 })} readOnly />);
    const cartes = screen.getAllByText("WR210").map((e) => e.closest(".promo-chip") as HTMLElement);
    expect(cartes).toHaveLength(2);
    for (const carte of cartes) {
      expect(carte.textContent).not.toContain("3 h");
      expect(carte.innerHTML).not.toContain("3 h");
    }
  });

  it("export image : deux blocs de même hauteur, pas un grand", () => {
    const options = { titre: "T", sousTitre: "S", payload, couleursParMatiere: false };
    const hauteurs = (dur: number) =>
      [...construireSvg({ ...options, rows: [{ ...bloc, dur }] }).matchAll(/height="(\d+)" rx="6"/g)].map((m) => m[1]);
    const [simple] = hauteurs(1);
    expect(hauteurs(2)).toEqual([simple, simple]);
  });
});
