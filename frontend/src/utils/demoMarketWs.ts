/**
 * Safe WebSocket lifecycle controller for Binance Demo Futures streams.
 *
 * Guarantees:
 * 1. Never closes a WebSocket while readyState === CONNECTING (defers close until onopen),
 *    eliminating "WebSocket is closed before the connection is established".
 * 2. At most one active connection per controller (no duplicate sockets).
 * 3. Bounded exponential backoff (no infinite reconnect loops); falls back cleanly to REST.
 * 4. Explicit disconnect/dispose cancels timers and suppresses all late socket callbacks.
 */

export const WS_CONNECTING = 0;
export const WS_OPEN = 1;
export const WS_CLOSING = 2;
export const WS_CLOSED = 3;

export type WsConnectionState = "idle" | "connecting" | "open" | "rest_fallback";

export interface WebSocketLike {
  readonly readyState: number;
  onopen: ((ev: unknown) => void) | null;
  onmessage: ((ev: { data: unknown }) => void) | null;
  onerror: ((ev: unknown) => void) | null;
  onclose: ((ev: unknown) => void) | null;
  close(code?: number, reason?: string): void;
}

export interface DemoMarketWsOptions {
  onMessage: (rawData: string) => void;
  onStateChange: (state: WsConnectionState, reason?: string) => void;
  wsFactory?: (url: string) => WebSocketLike;
  isHidden?: () => boolean;
  maxRetries?: number;
  baseBackoffMs?: number;
  setTimer?: (fn: () => void, ms: number) => ReturnType<typeof setTimeout>;
  clearTimer?: (id: ReturnType<typeof setTimeout>) => void;
}

/**
 * Safely close a WebSocket without triggering Chrome's
 * "WebSocket is closed before the connection is established" console error.
 */
export function closeWebSocketSafely(ws: WebSocketLike | null): void {
  if (!ws) return;
  ws.onmessage = null;
  ws.onclose = null;
  // Swallow late network errors on superseded/closing sockets.
  ws.onerror = () => {};

  try {
    if (ws.readyState === WS_CONNECTING) {
      ws.onopen = () => {
        ws.onopen = null;
        ws.onerror = null;
        try {
          if (ws.readyState === WS_OPEN) {
            ws.close(1000, "closed_after_open");
          }
        } catch {
          // ignore close errors on already-closing sockets
        }
      };
      return;
    }

    ws.onopen = null;
    if (ws.readyState === WS_OPEN) {
      ws.close(1000, "closed");
    }
  } catch {
    // ignore
  }
}

export class DemoMarketWsController {
  private readonly onMessage: (rawData: string) => void;
  private readonly onStateChange: (state: WsConnectionState, reason?: string) => void;
  private readonly wsFactory: (url: string) => WebSocketLike;
  private readonly isHidden: () => boolean;
  private readonly maxRetries: number;
  private readonly baseBackoffMs: number;
  private readonly setTimer: (fn: () => void, ms: number) => ReturnType<typeof setTimeout>;
  private readonly clearTimer: (id: ReturnType<typeof setTimeout>) => void;

  private activeWs: WebSocketLike | null = null;
  private activeUrl: string | null = null;
  private state: WsConnectionState = "idle";
  private retries = 0;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private disposed = false;
  private generation = 0;

  constructor(opts: DemoMarketWsOptions) {
    this.onMessage = opts.onMessage;
    this.onStateChange = opts.onStateChange;
    this.wsFactory =
      opts.wsFactory ??
      ((url: string) => new WebSocket(url) as unknown as WebSocketLike);
    this.isHidden =
      opts.isHidden ?? (() => typeof document !== "undefined" && Boolean(document.hidden));
    this.maxRetries = opts.maxRetries ?? 3;
    this.baseBackoffMs = opts.baseBackoffMs ?? 2000;
    this.setTimer = opts.setTimer ?? ((fn, ms) => setTimeout(fn, ms));
    this.clearTimer = opts.clearTimer ?? ((id) => clearTimeout(id));
  }

  getState(): WsConnectionState {
    return this.state;
  }

  getActiveUrl(): string | null {
    return this.activeUrl;
  }

  connect(url: string): void {
    if (this.disposed) return;

    // Deduplicate: do not open a second socket if already connecting/open to the exact same URL.
    if (
      this.activeUrl === url &&
      this.activeWs !== null &&
      (this.activeWs.readyState === WS_CONNECTING || this.activeWs.readyState === WS_OPEN)
    ) {
      return;
    }

    this.cancelReconnectTimer();
    const switchingUrl = this.activeUrl !== url;
    if (switchingUrl) {
      this.retries = 0;
    }

    if (this.activeWs) {
      const prev = this.activeWs;
      this.activeWs = null;
      closeWebSocketSafely(prev);
    }

    this.activeUrl = url;
    this.openSocket(url);
  }

  /** Called when browser tab returns to foreground after being hidden. */
  resumeIfNeeded(): void {
    if (this.disposed || !this.activeUrl || this.isHidden()) return;
    if (
      this.activeWs !== null &&
      (this.activeWs.readyState === WS_CONNECTING || this.activeWs.readyState === WS_OPEN)
    ) {
      return;
    }
    if (this.reconnectTimer !== null) return;
    // Allow one fresh reconnect pass if the tab was hidden before exhausting retries.
    if (this.retries < this.maxRetries) {
      this.openSocket(this.activeUrl);
    }
  }

  disconnect(reason = "disconnected"): void {
    this.generation += 1;
    this.cancelReconnectTimer();
    this.activeUrl = null;
    this.retries = 0;
    if (this.activeWs) {
      const prev = this.activeWs;
      this.activeWs = null;
      closeWebSocketSafely(prev);
    }
    this.emitState("rest_fallback", reason);
  }

  dispose(): void {
    this.disposed = true;
    this.generation += 1;
    this.cancelReconnectTimer();
    this.activeUrl = null;
    if (this.activeWs) {
      const prev = this.activeWs;
      this.activeWs = null;
      closeWebSocketSafely(prev);
    }
  }

  private openSocket(url: string): void {
    if (this.disposed) return;
    const gen = ++this.generation;
    this.emitState("connecting");

    let sock: WebSocketLike;
    try {
      sock = this.wsFactory(url);
    } catch {
      this.handleUnexpectedDrop(gen, url, "WebSocket constructor failed — using REST fallback");
      return;
    }

    this.activeWs = sock;

    sock.onopen = () => {
      if (this.disposed || gen !== this.generation || this.activeWs !== sock) {
        closeWebSocketSafely(sock);
        return;
      }
      this.emitState("open");
    };

    sock.onmessage = (evt) => {
      if (this.disposed || gen !== this.generation || this.activeWs !== sock) return;
      if (this.isHidden()) return;
      // Reset retry counter only once real stream traffic arrives.
      this.retries = 0;
      this.onMessage(String(evt.data));
    };

    sock.onerror = () => {
      // Do not schedule reconnect here; browsers always fire onclose after onerror.
      if (this.disposed || gen !== this.generation || this.activeWs !== sock) return;
      this.emitState("rest_fallback", "WebSocket error — using REST fallback");
    };

    sock.onclose = () => {
      if (this.disposed || gen !== this.generation || this.activeWs !== sock) return;
      this.activeWs = null;
      this.handleUnexpectedDrop(gen, url, "WebSocket closed — using REST fallback");
    };
  }

  private handleUnexpectedDrop(gen: number, url: string, reason: string): void {
    if (this.disposed || gen !== this.generation) return;

    if (this.isHidden()) {
      this.emitState("rest_fallback", "Tab hidden — REST fallback active");
      return;
    }

    if (this.retries >= this.maxRetries) {
      this.emitState(
        "rest_fallback",
        `WebSocket unavailable after ${this.maxRetries} retries — using REST fallback`
      );
      return;
    }

    const attempt = this.retries;
    this.retries += 1;
    const delayMs = this.baseBackoffMs * Math.pow(2, attempt);
    this.emitState(
      "rest_fallback",
      `${reason} (retry ${this.retries}/${this.maxRetries} in ${Math.round(delayMs / 1000)}s)`
    );

    this.cancelReconnectTimer();
    this.reconnectTimer = this.setTimer(() => {
      this.reconnectTimer = null;
      if (this.disposed || gen !== this.generation || this.activeUrl !== url) return;
      if (this.isHidden()) return;
      this.openSocket(url);
    }, delayMs);
  }

  private cancelReconnectTimer(): void {
    if (this.reconnectTimer !== null) {
      this.clearTimer(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private emitState(next: WsConnectionState, reason?: string): void {
    this.state = next;
    this.onStateChange(next, reason);
  }
}
