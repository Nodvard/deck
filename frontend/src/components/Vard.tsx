import * as Dialog from "@radix-ui/react-dialog";
import { useState } from "react";

import { useVard } from "../lib/vard";
import { useAuthStore } from "../state/auth";
import { useEditionStore } from "../state/edition";
import { VardHelp } from "./VardHelp";

export function Vard() {
  const deck = useEditionStore((s) => s.loaded && s.edition.id === "deck");
  const userId = useAuthStore((s) => s.status === "authenticated" ? s.user?.id : undefined);
  return deck && userId ? <AccountVard key={userId} /> : null;
}

function AccountVard() {
  const { enabled } = useVard();
  return enabled ? <VardButton /> : null;
}

function VardButton() {
  const [imageFailed, setImageFailed] = useState(false);
  return (
    <Dialog.Root>
      <Dialog.Trigger asChild>
        <button type="button" className="flex h-[var(--vard-button-height,3rem)] flex-none items-center gap-1 rounded-lg px-1 text-xs text-white/80 hover:bg-white/5 focus-visible:outline focus-visible:outline-2 focus-visible:outline-[var(--color-accent)]">
          <span className="flex h-full w-10 flex-none items-center justify-center" aria-hidden="true">
            {!imageFailed && <img src="/vard/vard_sitzen_256.webp" alt="" width={48} height={48} className="h-full w-auto max-w-none object-contain" onError={() => setImageFailed(true)} />}
          </span>
          <span className="w-20 text-left leading-tight">Vard-Hilfe öffnen</span>
        </button>
      </Dialog.Trigger>
      <VardHelp />
    </Dialog.Root>
  );
}
