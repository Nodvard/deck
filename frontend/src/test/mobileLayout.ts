import { expect } from "vitest";
import type { Page } from "playwright";

type CheckViewport = (page: Page, width: number) => Promise<void>;

export const mobileBrowserEnabled = Boolean(
  (globalThis as { process?: { env: Record<string, string | undefined> } }).process?.env.DECK_MOBILE_BROWSER,
);

export async function withTailwindStyles(element: Element, check: () => void) {
  const { default: postcss } = await import("postcss");
  const { default: tailwindcss } = await import("tailwindcss");
  const { css } = await postcss([tailwindcss({ content: [{ raw: element.outerHTML }], theme: {}, plugins: [] })])
    .process("@tailwind utilities;", { from: undefined });
  const style = document.createElement("style");
  style.textContent = css;
  document.head.append(style);
  try {
    check();
  } finally {
    style.remove();
  }
}

export async function withMobilePage(element: Element, check: (page: Page) => Promise<void>) {
  const name = "playwright";
  const { chromium } = await import(/* @vite-ignore */ name);
  const { default: postcss } = await import("postcss");
  const { default: tailwindcss } = await import("tailwindcss");
  const html = element.outerHTML;
  const { css } = await postcss([tailwindcss({ content: [{ raw: html }], theme: {}, plugins: [] })]).process("@tailwind base; @tailwind utilities;", { from: undefined });
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    await page.setContent(`<style>${css}</style><main style="padding:16px">${html}</main>`);
    await check(page);
  } finally {
    await browser.close();
  }
}

export async function mobileLayout(element: Element, textSelector?: string, breakpoint = 640, checkViewport?: CheckViewport) {
  if (!mobileBrowserEnabled) return;
  await withMobilePage(element, async page => {
    const checkLayout = async (width: number) => {
      await page.setViewportSize({ width, height: 844 });
      return page.evaluate(() => {
        const main = document.querySelector("main")!;
        const tables = [...main.querySelectorAll("table")];
        const rows = tables.flatMap(table => [...table.querySelectorAll("tbody > tr")]);
        return {
          overflow: document.documentElement.scrollWidth > window.innerWidth,
          tables: tables.map(table => getComputedStyle(table).display),
          rows: rows.map(row => getComputedStyle(row).display),
          labels: [...main.querySelectorAll("td[data-label]")].filter(cell => getComputedStyle(cell).display !== "none")
            .map(cell => {
              const before = getComputedStyle(cell, "::before");
              return [cell.getAttribute("data-label"), before.content.replace(/^"|"$/g, ""), before.display];
            }),
          dialogs: [...main.querySelectorAll('[role="dialog"]')].map(dialog => {
            const box = dialog.getBoundingClientRect();
            return box.left >= 15 && box.right <= window.innerWidth - 15;
          }),
        };
      });
    };
    for (const width of [390, 640, 767, 768, 899, 900, 1024]) {
      const layout = await checkLayout(width);
      const cards = width < breakpoint;
      expect(layout.overflow).toBe(false);
      expect(layout.tables.every((display: string) => display === (cards ? "block" : "table"))).toBe(true);
      expect(layout.rows.every((display: string) => cards ? display === "flex" || display === "block" : display === "table-row")).toBe(true);
      expect(layout.labels.every(([label, content, display]) => cards ? label === content && display !== "none" : display === "none")).toBe(true);
      expect(layout.dialogs.every(Boolean)).toBe(true);
      await checkViewport?.(page, width);
    }
    await page.setViewportSize({ width: 390, height: 844 });
    if (textSelector) {
      const textBounds = await page.locator(textSelector).evaluateAll((elements: Element[]) => elements.map(element => {
        const cell = element.closest("td")!;
        const box = cell.getBoundingClientRect();
        const range = document.createRange();
        range.selectNodeContents(element);
        return {
          text: element.textContent,
          fits: [...range.getClientRects()].every(rect => rect.left >= box.left - 1 && rect.right <= box.right + 1),
        };
      }));
      expect(textBounds.length).toBeGreaterThan(0);
      expect(textBounds.filter((entry: { fits: boolean }) => !entry.fits)).toEqual([]);
    }
  });
}

export async function cardTable(table: Element, labels: string[], breakpoint = "sm", checkViewport?: CheckViewport) {
  expect(table.classList).toContain(`${breakpoint}:table`);
  const rows = [...table.querySelectorAll("tbody > tr")].filter(row => row.querySelector("td"));
  expect(rows.length).toBeGreaterThan(0);
  for (const row of rows) {
    expect(row.classList).toContain("flex-col");
    expect(row.classList).toContain(`${breakpoint}:table-row`);
  }
  for (const label of labels) expect(table.querySelector(`td[data-label="${label}"]`)).not.toBeNull();
  await mobileLayout(table, undefined, breakpoint === "min-[900px]" ? 900 : breakpoint === "md" ? 768 : 640, checkViewport);
}

export async function containerTableLayout(element: Element, width: number) {
  const name = "playwright";
  const { chromium } = await import(/* @vite-ignore */ name);
  const { default: postcss } = await import("postcss");
  const { default: tailwindcss } = await import("tailwindcss");
  const configPath = "../../tailwind.config.js";
  const { default: config } = await import(/* @vite-ignore */ configPath);
  const html = element.outerHTML;
  const { css } = await postcss([tailwindcss({ ...config, content: [{ raw: html }] })])
    .process("@tailwind base; @tailwind utilities;", { from: undefined });
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ viewport: { width, height: 844 } });
    await page.setContent(`<style>${css}</style><main>${html}</main>`);
    const layout = await page.evaluate(() => {
      const table = document.querySelector("table")!;
      const scroll = table.parentElement!;
      const headers = [...table.querySelectorAll("th")];
      const cells = [...table.querySelectorAll("tbody > tr:first-child > td")];
      const bounds = (element: Element) => {
        const rect = element.getBoundingClientRect();
        return { left: rect.left, right: rect.right, width: rect.width };
      };
      const textBounds = (element: Element) => {
        const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
        const rects: DOMRect[] = [];
        while (walker.nextNode()) {
          if (!walker.currentNode.textContent?.trim()) continue;
          const range = document.createRange();
          range.selectNodeContents(walker.currentNode);
          rects.push(...range.getClientRects());
        }
        return rects;
      };
      const textFits = (element: Element) => {
        const box = element.getBoundingClientRect();
        return textBounds(element).every(rect => rect.left >= box.left - 1 && rect.right <= box.right + 1
          && rect.top >= box.top - 1 && rect.bottom <= box.bottom + 1);
      };
      const headerText = headers.map(header => {
        const rects = textBounds(header);
        return { left: Math.min(...rects.map(rect => rect.left)), right: Math.max(...rects.map(rect => rect.right)) };
      });
      return {
        viewport: innerWidth,
        pageWidth: document.documentElement.scrollWidth,
        display: getComputedStyle(table).display,
        headDisplay: getComputedStyle(table.querySelector("thead")!).display,
        rowDisplays: [...table.querySelectorAll("tbody > tr")].map(row => getComputedStyle(row).display),
        labels: cells.filter(cell => cell.hasAttribute("data-label"))
          .map(cell => [cell.getAttribute("data-label"), getComputedStyle(cell, "::before").content.replace(/^"|"$/g, "")]),
        scroll: bounds(scroll),
        overflowX: getComputedStyle(scroll).overflowX,
        table: bounds(table),
        headers: headers.map(bounds),
        cells: cells.map(bounds),
        textFits: [...headers, ...cells].map(textFits),
        headerGaps: headerText.slice(1).map((rect, index) => rect.left - headerText[index].right),
      };
    });
    expect(layout.viewport).toBe(width);
    expect(layout.pageWidth).toBeLessThanOrEqual(width);
    expect(layout.scroll.width).toBeGreaterThan(0);
    expect(layout.scroll.left).toBeGreaterThanOrEqual(0);
    expect(layout.scroll.right).toBeLessThanOrEqual(width);
    expect(layout.overflowX).toBe("auto");
    expect(layout.headers).toHaveLength(7);
    expect(layout.cells).toHaveLength(7);
    if (width < 900) {
      expect(layout.display).toBe("block");
      expect(layout.headDisplay).toBe("none");
      expect(layout.rowDisplays).toEqual(["flex"]);
      expect(layout.table.width).toBeLessThanOrEqual(layout.scroll.width);
      expect(layout.labels).toEqual([["CPU", "CPU"], ["RAM", "RAM"]]);
    } else {
      expect(layout.display).toBe("table");
      expect(layout.headDisplay).toBe("table-header-group");
      expect(layout.table.width).toBeGreaterThanOrEqual(1088);
      for (const [index, cell] of layout.cells.entries()) {
        expect(cell.width).toBeGreaterThan(0);
        expect(Math.abs(cell.left - layout.headers[index].left)).toBeLessThanOrEqual(1);
        expect(Math.abs(cell.right - layout.headers[index].right)).toBeLessThanOrEqual(1);
        if (index > 0) expect(cell.left).toBeGreaterThanOrEqual(layout.cells[index - 1].right - 1);
      }
      for (const gap of layout.headerGaps) expect(gap).toBeGreaterThanOrEqual(8);
    }
    expect(layout.textFits).toEqual(Array(14).fill(true));

    const actions = await page.locator("tbody > tr:first-child > td:last-child button, tbody > tr:first-child > td:last-child a")
      .evaluateAll((elements: Element[]) => elements.map(element => {
        element.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
        const rect = element.getBoundingClientRect();
        const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
        const scroll = element.closest("table")!.parentElement!.getBoundingClientRect();
        return {
          text: element.textContent,
          reachable: rect.width > 0 && rect.height > 0 && rect.left >= Math.max(0, scroll.left) - 1
            && rect.right <= Math.min(innerWidth, scroll.right) + 1 && rect.top >= 0 && rect.bottom <= innerHeight
            && hit !== null && element.contains(hit),
        };
      }));
    expect(actions.map((action: { text: string }) => action.text)).toEqual([
      "Neustart", "Stoppen", "Details", "Konsole", "Logs", "Öffnen", "Adresse",
    ]);
    expect(actions.filter((action: { reachable: boolean }) => !action.reachable)).toEqual([]);
  } finally {
    await browser.close();
  }
}
