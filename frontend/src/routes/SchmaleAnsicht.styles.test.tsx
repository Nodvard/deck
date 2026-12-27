import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import postcss from "postcss";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ButtonLink } from "../components/EmptyState";
import { respond } from "../preview/fixtures";
import { useAuthStore } from "../state/auth";
import { mobileBrowserEnabled, withAppShellPage, withTailwindStyles } from "../test/mobileLayout";
import { ActionsPage } from "./ActionsPage";
import { AppShell } from "./AppShell";
import { LoginPage } from "./LoginPage";
import { NotificationSettings } from "./settings/NotificationSettings";
import { Toggle } from "./settings/ui";

vi.mock("../lib/ws", () => ({ wsClient: { ensureConnected: vi.fn(), disconnect: vi.fn() }, useWsSubscription: vi.fn() }));
afterEach(() => vi.unstubAllGlobals());

const nodeFs = "node:" + "fs";
const { readFileSync } = await import(/* @vite-ignore */ nodeFs);
const stylePath = "../styles/index.css";
const css = postcss.parse(readFileSync(new URL(stylePath, import.meta.url), "utf8"));

function rulesWith(property: string, value: string) {
  const rules: postcss.Rule[] = [];
  css.walkDecls(property, (declaration) => {
    if (declaration.value === value && declaration.parent?.type === "rule") rules.push(declaration.parent);
  });
  return rules;
}

function expectNarrow(rule: postcss.Rule) {
  expect(rule.parent?.type).toBe("atrule");
  expect((rule.parent as postcss.AtRule).params).toBe("(max-width: 767px)");
}

// jsdom wertet die Bildschirmbreite nicht aus. Die Regeln des schmalen Bereichs
// kommen wie in der Anwendung hinter die generierten Klassen.
async function narrowStyles(element: Element, check: () => void) {
  await withTailwindStyles(element, () => {
    const style = document.createElement("style");
    css.walkAtRules("media", (rule) => {
      if (rule.params === "(max-width: 767px)" && rule.nodes) style.textContent += rule.nodes.map(String).join("\n");
    });
    document.head.append(style);
    try { check(); } finally { style.remove(); }
  });
}

async function renderControls() {
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => Response.json(respond(String(input), "GET") ?? {}));
  useAuthStore.setState({
    accessToken: "tok", status: "authenticated",
    user: { id: "u1", username: "demo", display_name: null, email: null, is_owner: true, locale: "de", permissions: ["*"] },
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { container } = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="/" element={<ActionsPage />} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  const [box] = await screen.findAllByRole("checkbox", { name: /^Auswählen:/ });
  return { container, box, menu: screen.getByRole("button", { name: "Menü öffnen" }) };
}

describe("Schmale Ansicht", () => {
  it("lässt Links im Fließtext in der Zeile und vergrößert Aktionslinks", async () => {
    vi.stubGlobal("fetch", async () => Response.json({ needed: false }));
    useAuthStore.setState({ status: "anonymous", mfaToken: null });
    const { container } = await act(async () => render(
      <MemoryRouter>
        <LoginPage />
        <main>
          <p>Zur <a href="/">Übersicht</a> wechseln.</p>
          <ButtonLink to="/hosts">Server hinzufügen</ButtonLink>
        </main>
      </MemoryRouter>,
    ));
    fireEvent.click(screen.getByRole("button", { name: "Passwort vergessen?" }));
    const guide = within(screen.getByTestId("forgot-guide")).getByRole("link");
    const action = screen.getByRole("link", { name: "Server hinzufügen" });
    await narrowStyles(container, () => {
      expect(getComputedStyle(screen.getByText("Übersicht")).display).not.toBe("inline-block");
      expect(getComputedStyle(guide).minHeight).not.toBe("44px");
      expect(getComputedStyle(guide).minWidth).not.toBe("44px");
      expect(getComputedStyle(guide).display).toBe("inline-flex");
      expect(getComputedStyle(action).minHeight).toBe("44px");
      expect(getComputedStyle(action).minWidth).toBe("44px");
    });
  });

  it("erhält die Wortbreite in der Tabelle der Meldungsarten", async () => {
    vi.stubGlobal("fetch", async (input: RequestInfo | URL) => Response.json(
      String(input).endsWith("/notification-types") ? [{ id: "backup", label: "Datensicherung" }] : [],
    ));
    const { container } = render(<main><NotificationSettings /></main>);
    const table = within(await screen.findByRole("table", { name: "Meldungsarten" }));
    await narrowStyles(container, () => {
      for (const cell of [table.getByRole("rowheader"), ...table.getAllByRole("cell"), table.getByRole("combobox")]) {
        expect(getComputedStyle(cell).overflowWrap).toBe("break-word");
      }
    });
  });

  it("vergrößert kleine Texte und lässt größere Schrift stehen", async () => {
    const { container } = render(
      <main>
        <p className="text-[11px]">Hinweis</p>
        <p className="text-sm">Klein</p>
        <p className="text-base">Normal</p>
        <p className="text-[18px]">Groß</p>
      </main>,
    );
    await narrowStyles(container, () => {
      expect(getComputedStyle(screen.getByText("Hinweis")).fontSize).toBe("15px");
      expect(getComputedStyle(screen.getByText("Klein")).fontSize).toBe("15px");
      expect(getComputedStyle(screen.getByText("Normal")).fontSize).toBe("16px");
      expect(getComputedStyle(screen.getByText("Groß")).fontSize).toBe("18px");
    });
  });

  it("verkleinert keine durch die Grundschrift bereits größeren Texte", async () => {
    const { container } = render(<main><p className="text-sm">Lesetext</p></main>);
    const root = document.documentElement;
    const previous = root.style.fontSize;
    root.style.fontSize = "20px";
    try {
      await narrowStyles(container, () => {
        expect(getComputedStyle(screen.getByText("Lesetext")).fontSize).toBe("17.5px");
      });
    } finally {
      root.style.fontSize = previous;
    }
  });

  it("hält Platz für den Knopf zum Anzeigen des Passworts frei", async () => {
    vi.stubGlobal("fetch", async () => Response.json({ needed: false }));
    useAuthStore.setState({ status: "anonymous", mfaToken: null });
    const { container } = render(<MemoryRouter><LoginPage /></MemoryRouter>);
    await narrowStyles(container, () => {
      const field = getComputedStyle(screen.getByLabelText("Passwort"));
      const button = getComputedStyle(screen.getByRole("button", { name: "Passwort anzeigen" }));
      const px = (value: string) => parseFloat(value) * (value.endsWith("rem") ? 16 : 1);
      expect(px(button.minWidth)).toBeGreaterThanOrEqual(44);
      expect(px(field.paddingRight)).toBeGreaterThanOrEqual(px(button.minWidth) + px(button.right));
    });
  });

  it("zentriert die Schalterleiste unabhängig von der Tippfläche", async () => {
    const { container } = render(<main><Toggle label="Aktiv" checked onChange={vi.fn()} /></main>);
    await narrowStyles(container, () => {
      const button = screen.getByRole("switch");
      expect(getComputedStyle(button).minHeight).toBe("44px");
      expect(getComputedStyle(button).alignItems).toBe("center");
      expect(getComputedStyle(button.firstElementChild!).width).toBe("36px");
      expect(getComputedStyle(button.firstElementChild!).height).toBe("20px");
    });
  });

  it("erfasst Menü und Aktionsauswahl mit ihren Tippflächen", async () => {
    const { container, box, menu } = await renderControls();
    await narrowStyles(container, () => {
      for (const target of [menu, box.closest("label") ?? box]) {
        expect.soft(getComputedStyle(target).minWidth).toBe("44px");
        expect.soft(getComputedStyle(target).minHeight).toBe("44px");
      }
    });
  });

  it.runIf(mobileBrowserEnabled)("390 px: Menü und Aktionsauswahl sind mindestens 44 × 44 Pixel groß", async () => {
    const { container } = await renderControls();
    await withAppShellPage(container, 390, async (page) => {
      const menu = page.getByRole("button", { name: "Menü öffnen" });
      const box = page.getByRole("checkbox", { name: /^Auswählen:/ }).first();
      for (const control of [menu, box]) {
        const size = await control.evaluate((node) => {
          const rect = (node.closest("label") ?? node).getBoundingClientRect();
          return [rect.width, rect.height];
        });
        for (const side of size) expect(side).toBeGreaterThanOrEqual(44);
      }
    }, { fullShell: true });
  });

  it("hält den noVNC-Inhalt innerhalb der verfügbaren Fläche", () => {
    const screen = rulesWith("overflow", "hidden").find((rule) => rule.selector.includes("console-screen"));
    expect(screen).toBeDefined();
    expectNarrow(screen!);
    const content = rulesWith("inset", "0").find((rule) => rule.selector.includes("console-screen"));
    expect(content).toBeDefined();
    expectNarrow(content!);
    expect(content!.nodes).toEqual(expect.arrayContaining([expect.objectContaining({ prop: "position", value: "absolute" })]));
  });
});
