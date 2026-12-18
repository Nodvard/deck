import { render, screen, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { RunNotice } from "./RunNotice";
import { ROOT_ACCESS_MESSAGE } from "./ServerSetupLink";

beforeEach(() => {
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn(), promptDialog: vi.fn(), hasPermission: () => true,
  };
});

it.each([
  "Keine root-Rechte",
  "Auf dem Server fehlt das Hilfsskript von Nodvard Shield, ohne das geht diese Aktion nicht.",
])("ergänzt bei %s denselben Hinweis zur Einrichtung", (text) => {
  render(<RunNotice notice={{ kind: "error", text }} />);
  const alert = within(screen.getByRole("alert"));
  expect(alert.getByText(ROOT_ACCESS_MESSAGE)).toBeInTheDocument();
  expect(alert.getByRole("link", { name: "Zugang einrichten" })).toHaveAttribute("href", "/settings/hosts");
});

it("blendet den Einrichtungslink ohne das nötige Recht aus", () => {
  window.__nodvardDeck.hasPermission = () => false;
  render(<RunNotice notice={{ kind: "error", text: "Keine root-Rechte" }} />);
  expect(screen.getByText(ROOT_ACCESS_MESSAGE)).toBeInTheDocument();
  expect(screen.queryByRole("link")).not.toBeInTheDocument();
});

it("ordnet einen unbestätigten SSH-Schritt nicht als Rechtefehler ein", () => {
  render(<RunNotice notice={{ kind: "error", text: "Das SSH-Hilfsskript konnte den Schritt nicht bestätigen." }} />);
  expect(screen.queryByText(ROOT_ACCESS_MESSAGE)).not.toBeInTheDocument();
  expect(screen.queryByRole("link")).not.toBeInTheDocument();
});
