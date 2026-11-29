import { describe, expect, it } from "vitest";

import { CARD_BODY, CARD_CELL, CARD_HEAD, CARD_ROW, CARD_TABLE } from "./cardTable";

describe("Erweiterungstabellen", () => {
  it("bleiben unter 900 px gestapelte Karten", () => {
    expect(CARD_TABLE).toContain("min-[900px]:table");
    expect(CARD_HEAD).toContain("min-[900px]:table-header-group");
    expect(CARD_BODY).toContain("min-[900px]:table-row-group");
    expect(CARD_ROW).toContain("min-[900px]:table-row");
    expect(CARD_CELL).toContain("min-[900px]:table-cell");
  });
});
