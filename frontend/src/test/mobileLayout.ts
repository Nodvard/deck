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

export async function withAppShellPage(
  element: Element,
  width: number,
  check: (page: Page) => Promise<void>,
  options: { settings?: boolean; fullShell?: boolean } = {},
) {
  const name = "playwright";
  const { chromium } = await import(/* @vite-ignore */ name);
  const { default: postcss } = await import("postcss");
  const { default: tailwindcss } = await import("tailwindcss");
  const fsModule = "node:fs";
  const { readFileSync } = await import(/* @vite-ignore */ fsModule);
  const configPath = "../../tailwind.config.js";
  const { default: config } = await import(/* @vite-ignore */ configPath);
  const indexCss = readFileSync(new URL("../styles/index.css", import.meta.url), "utf8");
  const inner = options.settings
    ? `<div class="mx-auto flex w-full max-w-6xl flex-col gap-6 p-4 sm:p-6 lg:flex-row"><div class="hidden lg:block lg:w-60 lg:flex-none"></div><div class="min-w-0 flex-1">${element.outerHTML}</div></div>`
    : element.outerHTML;
  const body = options.fullShell ? inner : `<div class="flex"><aside class="hidden w-60 flex-none min-[900px]:block"></aside><main class="min-w-0 flex-1">${inner}</main></div>`;
  const { css } = await postcss([tailwindcss({ ...config, content: [{ raw: body }] })]).process(indexCss, { from: undefined });
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ viewport: { width, height: 844 } });
    await page.setContent(`<style>${css}</style>${body}`);
    await check(page);
  } finally {
    await browser.close();
  }
}

export async function containerTableLayout(element: Element, width: number) {
  await withAppShellPage(element, width, async page => {
    expect(await page.getByRole("combobox", { name: "Container sortieren" }).isVisible()).toBe(width < 1280);
    const layout = await page.evaluate(() => {
      const table = document.querySelector("table")!;
      const headers = [...table.querySelectorAll("th")];
      const cells = [...table.querySelectorAll("tbody > tr:first-child > td")];
      const bounds = (node: Element) => {
        const rect = node.getBoundingClientRect();
        return { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom, width: rect.width, height: rect.height };
      };
      const textBounds = (node: Element) => {
        const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
        const rects: DOMRect[] = [];
        while (walker.nextNode()) {
          if (!walker.currentNode.textContent?.trim()) continue;
          const range = document.createRange();
          range.selectNodeContents(walker.currentNode);
          rects.push(...range.getClientRects());
        }
        return rects;
      };
      const textFits = (node: Element) => {
        const box = node.getBoundingClientRect();
        return textBounds(node).every(rect => rect.left >= box.left - 1 && rect.right <= box.right + 1
          && rect.top >= box.top - 1 && rect.bottom <= box.bottom + 1);
      };
      const headerText = headers.map(header => {
        const rects = textBounds(header);
        return { left: Math.min(...rects.map(rect => rect.left)), right: Math.max(...rects.map(rect => rect.right)) };
      });
      const directTriggers = [
        ...table.querySelectorAll("tbody > tr:first-child > td:last-child > div > button, tbody > tr:first-child > td:last-child > div > details > summary"),
      ].map(control => {
        const rect = control.getBoundingClientRect();
        const style = getComputedStyle(control);
        const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
        return {
          text: control.textContent?.trim() ?? "",
          top: rect.top,
          bottom: rect.bottom,
          borderTopWidth: parseFloat(style.borderTopWidth),
          visible: rect.width > 0 && rect.height > 0 && rect.left >= 0 && rect.right <= innerWidth
            && rect.top >= 0 && rect.bottom <= innerHeight && hit !== null && control.contains(hit),
        };
      });
      const cpu = bounds(cells[4]);
      const ram = bounds(cells[5]);
      return {
        viewport: innerWidth,
        pageWidth: document.documentElement.scrollWidth,
        display: getComputedStyle(table).display,
        headDisplay: getComputedStyle(table.querySelector("thead")!).display,
        rowDisplays: [...table.querySelectorAll("tbody > tr")].map(row => getComputedStyle(row).display),
        labels: cells.filter(cell => cell.hasAttribute("data-label"))
          .map(cell => [cell.getAttribute("data-label"), getComputedStyle(cell, "::before").content.replace(/^"|"$/g, "")]),
        table: bounds(table),
        headers: headers.map(bounds),
        cells: cells.map(bounds),
        cpu,
        ram,
        textFits: [...headers, ...cells].map(textFits),
        headerGaps: headerText.slice(1).map((rect, index) => rect.left - headerText[index].right),
        directTriggers,
      };
    });
    expect(layout.viewport).toBe(width);
    expect(layout.pageWidth).toBeLessThanOrEqual(width);
    expect(layout.headers).toHaveLength(7);
    expect(layout.cells).toHaveLength(7);
    expect(layout.cpu.left).toBeGreaterThanOrEqual(0);
    expect(layout.cpu.right).toBeLessThanOrEqual(width + 1);
    expect(layout.ram.left).toBeGreaterThanOrEqual(0);
    expect(layout.ram.right).toBeLessThanOrEqual(width + 1);
    expect(layout.directTriggers.map(trigger => trigger.text)).toEqual(["Neustart", "Stoppen", "Logs", "Mehr"]);
    expect(layout.directTriggers.every(trigger => trigger.visible)).toBe(true);
    expect(layout.directTriggers.every(trigger => trigger.borderTopWidth >= 1)).toBe(true);
    if (width < 1280) {
      expect(layout.display).toBe("block");
      expect(layout.headDisplay).toBe("none");
      expect(layout.rowDisplays).toEqual(["flex"]);
      expect(layout.table.right).toBeLessThanOrEqual(width + 1);
      expect(layout.labels).toEqual([["CPU", "CPU"], ["RAM", "RAM"]]);
    } else {
      expect(layout.display).toBe("table");
      expect(layout.headDisplay).toBe("table-header-group");
      expect(layout.table.right).toBeLessThanOrEqual(width + 1);
      for (const [index, cell] of layout.cells.entries()) {
        expect(cell.width).toBeGreaterThan(0);
        expect(Math.abs(cell.left - layout.headers[index].left)).toBeLessThanOrEqual(1);
        expect(Math.abs(cell.right - layout.headers[index].right)).toBeLessThanOrEqual(1);
        if (index > 0) expect(cell.left).toBeGreaterThanOrEqual(layout.cells[index - 1].right - 1);
      }
      for (const gap of layout.headerGaps) expect(gap).toBeGreaterThanOrEqual(8);
      const tops = layout.directTriggers.map(trigger => trigger.top);
      const bottoms = layout.directTriggers.map(trigger => trigger.bottom);
      expect(Math.max(...tops) - Math.min(...tops)).toBeLessThanOrEqual(2);
      expect(Math.max(...bottoms) - Math.min(...bottoms)).toBeLessThanOrEqual(2);
    }
    expect(layout.textFits).toEqual(Array(14).fill(true));

    await page.locator("tbody > tr:first-child > td:last-child details > summary").click();
    const menuItems = await page.locator("tbody > tr:first-child > td:last-child details > div > button, tbody > tr:first-child > td:last-child details > div > a")
      .evaluateAll((elements: Element[]) => elements.map(node => {
        const rect = node.getBoundingClientRect();
        const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
        return {
          text: node.textContent?.trim() ?? "",
          reachable: rect.width > 0 && rect.height > 0 && rect.left >= 0 && rect.right <= innerWidth
            && rect.top >= 0 && rect.bottom <= innerHeight && hit !== null && node.contains(hit),
        };
      }));
    expect(menuItems.map(item => item.text)).toEqual(["Details", "Konsole", "Öffnen", "Adresse"]);
    expect(menuItems.filter(item => !item.reachable)).toEqual([]);
  });
}

export async function settingsTabBarLayout(element: Element, width: number) {
  await withAppShellPage(element, width, async page => {
    const result = await page.evaluate(() => {
      const nav = document.querySelector('nav[aria-label="Einstellungen"]')!;
      const list = nav.querySelector("ul")!;
      if (list.scrollWidth > list.clientWidth) list.scrollLeft = Math.round((list.scrollWidth - list.clientWidth) / 2);
      const leftBtn = nav.querySelector<HTMLButtonElement>('button[aria-label="Nach links blättern"]');
      const rightBtn = nav.querySelector<HTMLButtonElement>('button[aria-label="Nach rechts blättern"]');
      const isOpaque = (color: string) => {
        const match = color.match(/^rgba?\(([^)]+)\)$/);
        if (!match) return false;
        const parts = match[1].split(",").map(part => parseFloat(part.trim()));
        return parts.length === 3 || (parts.length === 4 && parts[3] === 1);
      };
      const box = (node: Element | null) => {
        if (!node) return null;
        const rect = node.getBoundingClientRect();
        const style = getComputedStyle(node);
        return {
          left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom,
          width: rect.width, height: rect.height, display: style.display,
          opaque: isOpaque(style.backgroundColor),
        };
      };
      const listBox = list.getBoundingClientRect();
      const visibleLinks = [...list.querySelectorAll("a")]
        .map(link => {
          const rect = link.getBoundingClientRect();
          const left = Math.max(rect.left, listBox.left);
          const right = Math.min(rect.right, listBox.right);
          return right > left ? { left, right, top: rect.top, bottom: rect.bottom } : null;
        })
        .filter((entry): entry is { left: number; right: number; top: number; bottom: number } => entry !== null);
      const overlaps = (button: { left: number; right: number; top: number; bottom: number } | null) =>
        Boolean(button && visibleLinks.some(link =>
          button.left < link.right - 0.5 && button.right > link.left + 0.5
          && button.top < link.bottom - 0.5 && button.bottom > link.top + 0.5));
      return {
        pageWidth: document.documentElement.scrollWidth,
        listDirection: getComputedStyle(list).flexDirection,
        overflows: list.scrollWidth > list.clientWidth,
        list: box(list)!,
        left: box(leftBtn),
        right: box(rightBtn),
        leftOverlaps: overlaps(box(leftBtn)),
        rightOverlaps: overlaps(box(rightBtn)),
      };
    });
    expect(result.pageWidth).toBeLessThanOrEqual(width);
    if (width < 1024) {
      expect(result.overflows).toBe(true);
      expect(result.left).not.toBeNull();
      expect(result.right).not.toBeNull();
      expect(result.left!.width).toBeGreaterThan(0);
      expect(result.right!.width).toBeGreaterThan(0);
      expect(result.left!.opaque).toBe(true);
      expect(result.right!.opaque).toBe(true);
      expect(result.left!.right).toBeLessThanOrEqual(result.list.left + 1);
      expect(result.right!.left).toBeGreaterThanOrEqual(result.list.right - 1);
      expect(result.leftOverlaps).toBe(false);
      expect(result.rightOverlaps).toBe(false);
    } else {
      expect(result.listDirection).toBe("column");
      expect(result.left?.display ?? "none").toBe("none");
      expect(result.right?.display ?? "none").toBe("none");
    }
  });
}

export async function auditBadgeLayout(element: Element, width: number, badgeText = "Fehlgeschlagen") {
  await withAppShellPage(element, width, async page => {
    const result = await page.evaluate((wanted: string) => {
      const badge = [...document.querySelectorAll("td span")].find(node => node.textContent?.trim() === wanted);
      if (!badge) return null;
      const cell = badge.closest("td")!;
      const range = document.createRange();
      range.selectNodeContents(badge);
      const rects = [...range.getClientRects()];
      const badgeBox = badge.getBoundingClientRect();
      const cellBox = cell.getBoundingClientRect();
      return {
        pageWidth: document.documentElement.scrollWidth,
        whiteSpace: getComputedStyle(badge).whiteSpace,
        lineCount: rects.length,
        fitsCell: badgeBox.left >= cellBox.left - 1 && badgeBox.right <= cellBox.right + 1,
        cellWidth: cellBox.width,
      };
    }, badgeText);
    expect(result).not.toBeNull();
    expect(result!.pageWidth).toBeLessThanOrEqual(width);
    expect(result!.whiteSpace).toBe("nowrap");
    expect(result!.lineCount).toBe(1);
    expect(result!.fitsCell).toBe(true);
    expect(result!.cellWidth).toBeGreaterThanOrEqual(120);
  }, { settings: true });
}
