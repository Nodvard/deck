export type BundleLoader = (url: string) => Promise<Record<string, unknown>>;

const importBundle: BundleLoader = (url) => import(/* @vite-ignore */ url);

let loader: BundleLoader = importBundle;

/** Lädt das Bundle einer Erweiterung; die Adresse steht erst zur Laufzeit fest, das Bundle gehört der Erweiterung. */
export function loadExtensionBundle(url: string): Promise<Record<string, unknown>> {
  return loader(url);
}

/** Nur für Tests: ersetzt den Lader (ohne Argument der echte). */
export function setExtensionBundleLoader(next?: BundleLoader): void {
  loader = next ?? importBundle;
}
