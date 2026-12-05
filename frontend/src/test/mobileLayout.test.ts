import { expect, it } from "vitest";

import { cardTable } from "./mobileLayout";

it("erwartet ohne Angabe den Tabellenumbruch bei sm", async () => {
  const table = document.createElement("table");
  table.className = "block md:table";
  table.innerHTML = '<tbody><tr class="flex flex-col md:table-row"><td data-label="Name">Beispiel</td></tr></tbody>';

  await expect(cardTable(table, ["Name"])).rejects.toThrow("sm:table");
});
