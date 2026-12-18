import { useQuery, useQueryClient } from "@tanstack/react-query";
import { create } from "zustand";

import { currentSessionGuard, getSessionGeneration, useAuthStore } from "../state/auth";
import { apiFetch } from "./api";
import type { Preferences } from "./firstSteps";

interface VardState {
  isCurrentSession: () => boolean;
  target?: boolean;
  saving: boolean;
  error: string | null;
}

const empty: VardState = { isCurrentSession: () => false, saving: false, error: null };
const useVardState = create<VardState>(() => empty);

useAuthStore.subscribe(() => {
  const state = useVardState.getState();
  if (state !== empty && !state.isCurrentSession()) useVardState.setState(empty, true);
});

export function useVard() {
  const userId = useAuthStore((s) => s.user?.id);
  const session = useAuthStore(getSessionGeneration);
  const client = useQueryClient();
  const queryKey = ["me", "vard", userId, session];
  const preferences = useQuery({
    queryKey,
    queryFn: async ({ signal }) => {
      const isCurrentSession = currentSessionGuard();
      const data = await apiFetch<Preferences>("/me/preferences", { signal, isCurrentSession });
      if (!isCurrentSession()) throw new DOMException("Anmeldung gewechselt", "AbortError");
      return { enabled: data.vard_enabled, isCurrentSession };
    },
    enabled: !!userId,
    retry: false,
    refetchOnMount: "always",
  });
  const state = useVardState();
  const local = state.isCurrentSession() ? state : empty;
  const known = preferences.isFetchedAfterMount && preferences.isSuccess && preferences.data.isCurrentSession();
  const supported = known && typeof preferences.data?.enabled === "boolean";
  const enabled = supported && !local.saving && local.error === null && preferences.data?.enabled === true;

  async function save(target: boolean) {
    if (!supported || useVardState.getState().saving) return;
    const isCurrentSession = currentSessionGuard();
    useVardState.setState({ isCurrentSession, target, saving: true, error: null });
    const current = () => isCurrentSession() && useVardState.getState().isCurrentSession === isCurrentSession;
    try {
      await client.cancelQueries({ queryKey });
      const data = await apiFetch<Preferences>("/me/preferences", {
        method: "PATCH", body: JSON.stringify({ vard_enabled: target }), isCurrentSession,
      });
      if (!current()) return;
      if (data.vard_enabled !== target) throw new Error("Einstellung nicht bestätigt");
      await client.cancelQueries({ queryKey });
      if (!current()) return;
      client.setQueryData(queryKey, { enabled: target, isCurrentSession });
      useVardState.setState(empty, true);
    } catch {
      if (!current()) return;
      useVardState.setState({
        saving: false,
        error: target
          ? "Vard konnte nicht eingeschaltet werden. Bitte versuche es noch einmal."
          : "Vard bleibt für diese Sitzung ausgeblendet. Das Speichern für dein Konto ist fehlgeschlagen. Bitte versuche es noch einmal.",
      });
    }
  }

  return {
    enabled, supported, saving: local.saving, error: local.error,
    loading: preferences.isPending,
    loadError: preferences.isError,
    reload: () => void preferences.refetch(),
    save,
    retry: () => local.target !== undefined && void save(local.target),
  };
}
