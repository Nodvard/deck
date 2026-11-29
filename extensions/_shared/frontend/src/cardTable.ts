/**
 * Tabellen unter 900 px als gestapelte Karten (Beschriftung per CSS aus `data-label`, Zellen ohne Beschriftung mit
 * `CARD_CELL_PLAIN`), ab 900 px unverändert.
 */

export const CARD_TABLE = "block w-full text-sm min-[900px]:table";
export const CARD_HEAD = "hidden min-[900px]:table-header-group";
export const CARD_BODY = "block min-[900px]:table-row-group min-[900px]:divide-y min-[900px]:divide-white/5";
export const CARD_ROW =
  "relative mb-3 flex flex-col rounded-lg border border-white/10 p-3 min-[900px]:static min-[900px]:mb-0 min-[900px]:table-row min-[900px]:rounded-none min-[900px]:border-0 min-[900px]:p-0";
export const CARD_CELL_PLAIN = "block empty:hidden min-[900px]:table-cell min-[900px]:empty:table-cell";
export const CARD_CELL = `${CARD_CELL_PLAIN} before:mb-0.5 before:block before:text-xs before:opacity-60 before:content-[attr(data-label)] min-[900px]:before:hidden`;
