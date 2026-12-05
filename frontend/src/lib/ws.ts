/**
 * Client für den WS-Multiplex-Hub (docs/04-API.md, core/ws_hub.py, api/v1/ws.py): eine Verbindung für die ganze App,
 * Widgets und Seiten abonnieren nur Kanäle. Protokoll: `auth` -> `auth_ok`/`auth_error`, `subscribe`/`unsubscribe` ->
 * `subscribed`, `ping` -> `pong`, `event` nur an abonnierte und berechtigte Verbindungen.
 */
import { useEffect, useRef } from "react";

import { useAuthStore } from "../state/auth";
import { getWsLimitMessage, onWsLimitChange, setWsLimitMessage } from "./wsLimit";

type EventHandler = (payload: unknown) => void;

type ServerMessage =
  | { type: "auth_ok" }
  | { type: "auth_error" }
  | { type: "subscribed"; channel: string; payload?: { subscribed: boolean } }
  | { type: "ping" }
  | { type: "pong" }
  | { type: "event"; channel: string; payload: unknown }
  | { type: "error"; payload: { title: string } };

const RECONNECT_DELAYS_MS = [500, 1000, 2000, 5000, 10000];
/** Close-Code des Servers, wenn das Konto schon zu viele Live-Verbindungen offen hat (api/v1/ws.py). */
export const WS_TOO_MANY_CLOSE_CODE = 4429;
export const WS_TOO_MANY_MESSAGE = "Zu viele offene Live-Verbindungen für dieses Konto. Schließe nicht benötigte Tabs.";

class WsMultiplexClient {
  private socket: WebSocket | null = null;
  private authenticated = false;
  private reconnectAttempt = 0;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private handlers = new Map<string, Map<EventHandler, (() => void) | undefined>>();
  private desiredChannels = new Set<string>();
  private connectRequested = false;
  private lastError: string | null = null;

  ensureConnected(): void {
    this.connectRequested = true;
    // Ein neuer Versuch würde wieder abgewiesen; erst `retry()` versucht es erneut.
    if (getWsLimitMessage() !== null) return;
    if (this.socket && (this.socket.readyState === WebSocket.OPEN || this.socket.readyState === WebSocket.CONNECTING)) {
      return;
    }
    this.open();
  }

  disconnect(): void {
    this.connectRequested = false;
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    this.reconnectTimer = null;
    this.authenticated = false;
    this.socket?.close();
    this.socket = null;
    setWsLimitMessage(null);
  }

  /** Klartext, solange der Server die Verbindung wegen zu vieler offener Tabs abweist, sonst `null`. */
  getLimitMessage = getWsLimitMessage;

  onLimitChange = onWsLimitChange;

  /** Neuer Versuch nach einer Abweisung, etwa nachdem andere Tabs geschlossen wurden. */
  retry(): void {
    setWsLimitMessage(null);
    this.reconnectAttempt = 0;
    this.ensureConnected();
  }

  subscribe(channel: string, handler: EventHandler, onSubscribed?: () => void): () => void {
    let handlers = this.handlers.get(channel);
    if (!handlers) {
      handlers = new Map();
      this.handlers.set(channel, handlers);
    }
    handlers.set(handler, onSubscribed);
    this.desiredChannels.add(channel);
    this.ensureConnected();
    if (this.authenticated) this.send({ type: "subscribe", channel });

    return () => {
      handlers.delete(handler);
      if (handlers.size === 0) {
        this.handlers.delete(channel);
        this.desiredChannels.delete(channel);
        if (this.authenticated) this.send({ type: "unsubscribe", channel });
      }
    };
  }

  private open(): void {
    const token = useAuthStore.getState().accessToken;
    if (!token) return;

    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(`${protocol}//${window.location.host}/api/v1/ws`);
    this.socket = socket;
    this.lastError = null;

    // Ereignisse einer abgelösten Verbindung zählen nicht mehr: Ein verspätetes `close` öffnete sonst eine weitere,
    // und die aktuelle bliebe unverwaltet offen.
    socket.addEventListener("open", () => {
      if (this.socket !== socket) return;
      this.send({ type: "auth", token: useAuthStore.getState().accessToken });
    });

    socket.addEventListener("message", (ev: MessageEvent<string>) => {
      if (this.socket !== socket) return;
      let message: ServerMessage;
      try {
        message = JSON.parse(ev.data) as ServerMessage;
      } catch {
        return;
      }
      this.handleMessage(message);
    });

    socket.addEventListener("close", (ev: CloseEvent) => {
      if (this.socket !== socket) return;
      this.socket = null;
      this.authenticated = false;
      if (ev.code === WS_TOO_MANY_CLOSE_CODE) {
        setWsLimitMessage(this.lastError ?? WS_TOO_MANY_MESSAGE);
        return;
      }
      if (this.connectRequested) this.scheduleReconnect();
    });

    socket.addEventListener("error", () => {
      socket.close();
    });
  }

  private handleMessage(message: ServerMessage): void {
    switch (message.type) {
      case "auth_ok":
        this.authenticated = true;
        this.reconnectAttempt = 0;
        for (const channel of this.desiredChannels) {
          this.send({ type: "subscribe", channel });
        }
        break;
      case "auth_error":
        this.authenticated = false;
        // Token vermutlich abgelaufen: Ein stiller Refresh (state/auth.ts) plus Reconnect zieht nach. Ist der Server
        // gerade nicht erreichbar, wirft refresh(); der Takt in lib/tokenRefresh.ts versucht es dann weiter.
        useAuthStore.getState().refresh().catch(() => {});
        break;
      case "ping":
        this.send({ type: "pong" });
        break;
      case "event": {
        const handlers = this.handlers.get(message.channel);
        if (handlers) for (const handler of handlers.keys()) handler(message.payload);
        break;
      }
      case "error":
        this.lastError = typeof message.payload?.title === "string" ? message.payload.title : null;
        break;
      case "subscribed": {
        if (message.payload?.subscribed === false) break;
        const handlers = this.handlers.get(message.channel);
        if (handlers) for (const onSubscribed of handlers.values()) onSubscribed?.();
        break;
      }
      case "pong":
        break;
    }
  }

  private send(message: unknown): void {
    if (this.socket?.readyState === WebSocket.OPEN) {
      this.socket.send(JSON.stringify(message));
    }
  }

  private scheduleReconnect(): void {
    if (this.reconnectTimer) return;
    const delay = RECONNECT_DELAYS_MS[Math.min(this.reconnectAttempt, RECONNECT_DELAYS_MS.length - 1)];
    this.reconnectAttempt += 1;
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      // Über `ensureConnected`: Hat inzwischen ein Abonnent neu verbunden, bleibt es bei dieser einen Verbindung.
      if (this.connectRequested) this.ensureConnected();
    }, delay);
  }
}

export const wsClient = new WsMultiplexClient();

/** Abonniert einen Kanal und ruft `onSubscribed` auch nach erneutem Verbinden auf, sobald der Server das Abo bestätigt. */
export function useWsSubscription(
  channel: string | null | undefined, onEvent: EventHandler, onSubscribed?: () => void,
): void {
  const handlerRef = useRef(onEvent);
  const subscribedRef = useRef(onSubscribed);
  handlerRef.current = onEvent;
  subscribedRef.current = onSubscribed;

  useEffect(() => {
    if (!channel) return;
    return wsClient.subscribe(channel, (payload) => handlerRef.current(payload), () => subscribedRef.current?.());
  }, [channel]);
}
