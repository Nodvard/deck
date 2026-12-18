import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { OsUpdateState } from "./OsUpdateState";

const state = {
  current_version: "0.8.1",
  available_update: { version: "0.9.0" },
  last_update_attempt: {
    at: "2026-12-05T18:42:00Z",
    result: "failed",
    version: "0.9.0",
    message: "Prüfsumme stimmt nicht",
  },
};

describe("OsUpdateState", () => {
  it("zeigt Version, verfügbares Update und den letzten Versuch", () => {
    render(<OsUpdateState state={state} />);
    expect(screen.getByText("0.8.1")).toBeInTheDocument();
    expect(screen.getByText("0.9.0")).toBeInTheDocument();
    expect(screen.getByText(/Fehlgeschlagen auf 0.9.0, Prüfsumme stimmt nicht/)).toBeInTheDocument();
  });

  it("fasst den Update-Zustand für die Serverübersicht zusammen", () => {
    render(<OsUpdateState state={state} compact />);
    expect(screen.getByTestId("os-update-compact")).toHaveTextContent("Nodvard OS 0.8.1 · Update 0.9.0 verfügbar");
    expect(screen.getByTestId("os-update-compact")).toHaveTextContent("Letzter Update-Versuch: Fehlgeschlagen auf 0.9.0");
  });

  it("zeigt bei unbekannter Verfügbarkeit nur die installierte Version", () => {
    render(<OsUpdateState state={{ ...state, available_update: null, last_update_attempt: null }} compact />);
    expect(screen.getByTestId("os-update-compact").textContent).toBe("Nodvard OS 0.8.1");
  });
});
