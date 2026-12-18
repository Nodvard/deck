/** Für `href` mit einer Adresse aus Einstellungen oder Antworten eines Dienstes: nur http/https, sonst `undefined`
 * (kein Link). Gleiche Regel wie `safeHref` im Kern: Ein `javascript:`-Link kommt nie auf die Seite. */
export function safeHref(url: string | null | undefined): string | undefined {
  const text = url?.trim();
  if (!text || !/^https?:\/\//i.test(text)) return undefined;
  try {
    const parsed = new URL(text);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? text : undefined;
  } catch {
    return undefined;
  }
}
