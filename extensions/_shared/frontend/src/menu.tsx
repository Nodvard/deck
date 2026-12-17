/**
 * Menü „Mehr“: seltene Aktionen hinter einem Knopf, damit eine Zeile nicht aus lauter Knöpfen besteht. Schließt nach einer
 * Wahl (Fokus zurück auf „Mehr“), mit Escape, bei Klick oder Antippen daneben und wenn der Fokus das Menü verlässt.
 * Eigene Datei wie AuthImage.tsx: Nur Bundles, die das Menü einbinden, ändern sich.
 */
import { useEffect, useRef, useState } from "react";

import { Icon, buttonClass } from "./ui";

export type MenuItem = {
  id: string;
  label: string;
  disabled?: boolean;
  title?: string;
  /** Rot: zerstörerisch oder riskant (z. B. hart ausschalten). */
  danger?: boolean;
  pressed?: boolean;
} & (
  | { run: () => void; href?: undefined; external?: undefined }
  | { href: string; external?: boolean; run?: undefined }
);

const MENU_WIDTH_PX = 232;

export function MoreMenu({
  items, label = "Mehr", title = "Weitere Aktionen", align = "left", small = false, testId, summaryClassName = "", className = "",
}: {
  items: MenuItem[];
  label?: string;
  title?: string;
  /** An welcher Kante des Knopfs das Menü ausgerichtet ist: rechts für Knöpfe am rechten Rand (sonst ragt es hinaus). */
  align?: "left" | "right";
  small?: boolean;
  testId?: string;
  summaryClassName?: string;
  className?: string;
}): JSX.Element {
  const ref = useRef<HTMLDetailsElement>(null);
  const [open, setOpen] = useState(false);
  const [side, setSide] = useState<"left" | "right">(align);
  const close = (refocus: boolean) => {
    const details = ref.current;
    if (!details) return;
    if (refocus) details.querySelector("summary")?.focus();
    details.open = false;
  };
  useEffect(() => {
    if (!open) return;
    // `pointerdown` statt nur `mousedown`: iOS schickt beim Antippen einer leeren Fläche keine Mausereignisse.
    const outside = (e: Event) => {
      if (ref.current && !ref.current.contains(e.target as Node)) close(false);
    };
    const escape = (e: KeyboardEvent) => {
      if (e.key === "Escape") close(true);
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("mousedown", outside);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("mousedown", outside);
      document.removeEventListener("keydown", escape);
    };
  }, [open]);
  const itemClass = (danger?: boolean) =>
    `block rounded-md px-3 py-2 text-left text-sm disabled:opacity-50 ${
      danger ? "text-red-300 hover:bg-red-500/15" : "hover:bg-white/[0.06]"
    }`;
  return (
    <details
      ref={ref}
      className={`relative ${className}`}
      data-testid={testId}
      onToggle={(e) => {
        const details = e.currentTarget as HTMLDetailsElement;
        if (details.open) {
          const box = details.getBoundingClientRect();
          if (box.width > 0) {
            if (align === "right" && box.right < MENU_WIDTH_PX && window.innerWidth - box.left >= MENU_WIDTH_PX) setSide("left");
            else if (align === "left" && window.innerWidth - box.left < MENU_WIDTH_PX && box.right >= MENU_WIDTH_PX) setSide("right");
            else setSide(align);
          } else {
            setSide(align);
          }
        }
        setOpen(details.open);
      }}
      onBlur={(e) => {
        if (ref.current?.open && e.relatedTarget && !ref.current.contains(e.relatedTarget as Node)) close(false);
      }}
    >
      {/* Name für Lesegeräte: sichtbarer Text plus `title` („Mehr: Weitere Aktionen für docker“). Mehrere „Mehr“ in
          einer Liste bleiben so unterscheidbar, und wer per Sprache „Mehr“ sagt, trifft den Knopf trotzdem. */}
      <summary title={title} aria-label={`${label}: ${title}`} className={`${buttonClass("secondary", small)} whitespace-nowrap cursor-pointer list-none [&::-webkit-details-marker]:hidden ${summaryClassName}`}>
        {label} <Icon name="chevron-down" size={small ? 12 : 14} />
      </summary>
      {/* Fester Hintergrund statt durchscheinend; nie breiter als der Bildschirm (Handy). */}
      <div
        className={`absolute ${side === "right" ? "right-0" : "left-0"} z-20 mt-1 flex w-56 max-w-[calc(100vw-2rem)] flex-col rounded-xl border border-white/10 bg-[var(--color-surface)] p-1 shadow-xl`}
      >
        {items.map((item) => (
          item.href !== undefined ? (
            <a
              key={item.id}
              href={item.href}
              target={item.external ? "_blank" : undefined}
              rel={item.external ? "noreferrer" : undefined}
              title={item.title}
              onClick={() => close(false)}
              className={itemClass(item.danger)}
            >
              {item.label}
            </a>
          ) : (
            <button
              key={item.id}
              type="button"
              disabled={item.disabled}
              title={item.title}
              aria-expanded={item.pressed}
              onClick={() => {
                close(true);
                item.run();
              }}
              className={itemClass(item.danger)}
            >
              {item.label}
            </button>
          )
        ))}
      </div>
    </details>
  );
}
