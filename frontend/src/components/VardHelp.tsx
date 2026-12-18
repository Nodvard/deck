import * as Dialog from "@radix-ui/react-dialog";

export function VardHelp() {
  return (
    <Dialog.Portal>
      <Dialog.Overlay className="fixed inset-0 z-40 bg-black/60" />
      <Dialog.Content className="fixed left-1/2 top-1/2 z-50 max-h-[85dvh] w-[calc(100%-2rem)] max-w-md -translate-x-1/2 -translate-y-1/2 overflow-auto rounded-lg border border-white/10 bg-[var(--color-surface)] p-5 text-[var(--color-text)] shadow-xl">
        <Dialog.Title className="text-lg font-semibold">Willkommen bei Vard</Dialog.Title>
        <Dialog.Description className="mt-3 text-sm text-white/70">
          Vard ist dein Helfer in Nodvard Deck. Hier beginnt die geführte Hilfe zur Bedienung.
        </Dialog.Description>
        <p className="mt-3 text-sm text-white/70">
          Du öffnest die Hilfe selbst. Vard führt keine Serveraktionen aus. Unter Einstellungen → Darstellung
          kannst du Vard für dein Konto jederzeit ausschalten.
        </p>
        <div className="mt-5 flex justify-end">
          <Dialog.Close asChild>
            <button type="button" className="rounded-lg border border-white/10 px-3 py-2 text-sm hover:bg-white/10">Schließen</button>
          </Dialog.Close>
        </div>
      </Dialog.Content>
    </Dialog.Portal>
  );
}
