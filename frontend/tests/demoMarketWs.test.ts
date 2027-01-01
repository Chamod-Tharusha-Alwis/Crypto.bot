import test from "node:test";
import assert from "node:assert/strict";
import {
  DemoMarketWsController,
  WS_CLOSED,
  WS_CONNECTING,
  WS_OPEN,
  closeWebSocketSafely,
  type WebSocketLike,
  type WsConnectionState,
} from "../src/utils/demoMarketWs.ts";

class MockWebSocket implements WebSocketLike {
  readonly url: string;
  readyState: number = WS_CONNECTING;
  onopen: ((ev: unknown) => void) | null = null;
  onmessage: ((ev: { data: unknown }) => void) | null = null;
  onerror: ((ev: unknown) => void) | null = null;
  onclose: ((ev: unknown) => void) | null = null;
  closeCalls: Array<{ readyStateAtClose: number; code?: number; reason?: string }> = [];

  constructor(url: string) {
    this.url = url;
  }

  close(code?: number, reason?: string): void {
    this.closeCalls.push({ readyStateAtClose: this.readyState, code, reason });
    this.readyState = WS_CLOSED;
  }

  simulateOpen(): void {
    this.readyState = WS_OPEN;
    this.onopen?.({});
  }

  simulateMessage(data: string): void {
    this.onmessage?.({ data });
  }

  simulateErrorAndClose(): void {
    this.onerror?.({});
    this.readyState = WS_CLOSED;
    this.onclose?.({});
  }
}

test("closing a CONNECTING socket defers close() until onopen (never closes before established)", () => {
  const sock = new MockWebSocket("wss://fstream.binancefuture.com/stream?streams=btcusdt@markPrice@1s");
  assert.equal(sock.readyState, WS_CONNECTING);

  closeWebSocketSafely(sock);
  // MUST NOT call close() while CONNECTING!
  assert.equal(sock.closeCalls.length, 0);

  // Once the handshake finishes and onopen fires, it closes cleanly with code 1000.
  sock.simulateOpen();
  assert.equal(sock.closeCalls.length, 1);
  assert.equal(sock.closeCalls[0].readyStateAtClose, WS_OPEN);
  assert.equal(sock.closeCalls[0].code, 1000);
});

test("controller prevents duplicate connections and safely closes superseded CONNECTING socket", () => {
  const created: MockWebSocket[] = [];
  const states: Array<{ state: WsConnectionState; reason?: string }> = [];

  const ctrl = new DemoMarketWsController({
    wsFactory: (url) => {
      const s = new MockWebSocket(url);
      created.push(s);
      return s;
    },
    onMessage: () => {},
    onStateChange: (state, reason) => states.push({ state, reason }),
    isHidden: () => false,
  });

  const btcUrl = "wss://fstream.binancefuture.com/stream?streams=btcusdt@markPrice@1s";
  const ethUrl = "wss://fstream.binancefuture.com/stream?streams=ethusdt@markPrice@1s";

  // Connecting twice to the exact same URL creates ONLY 1 socket.
  ctrl.connect(btcUrl);
  ctrl.connect(btcUrl);
  assert.equal(created.length, 1);

  // Switching symbol while BTC socket is still CONNECTING must NOT call close() on CONNECTING socket.
  ctrl.connect(ethUrl);
  assert.equal(created.length, 2);
  assert.equal(created[0].closeCalls.length, 0);

  // When old BTC socket eventually opens, it closes itself immediately without affecting ETH.
  created[0].simulateOpen();
  assert.equal(created[0].closeCalls.length, 1);
  assert.equal(created[0].closeCalls[0].readyStateAtClose, WS_OPEN);
  assert.equal(ctrl.getActiveUrl(), ethUrl);

  // Disposing while ETH is still CONNECTING also defers close until onopen.
  ctrl.dispose();
  assert.equal(created[1].closeCalls.length, 0);
  created[1].simulateOpen();
  assert.equal(created[1].closeCalls.length, 1);
  assert.equal(created[1].closeCalls[0].readyStateAtClose, WS_OPEN);
});

test("bounded backoff prevents reconnect loops and transitions permanently to REST fallback", () => {
  const created: MockWebSocket[] = [];
  const scheduled: Array<{ fn: () => void; ms: number; cleared: boolean }> = [];
  const states: Array<{ state: WsConnectionState; reason?: string }> = [];

  const ctrl = new DemoMarketWsController({
    maxRetries: 3,
    baseBackoffMs: 2000,
    wsFactory: (url) => {
      const s = new MockWebSocket(url);
      created.push(s);
      return s;
    },
    onMessage: () => {},
    onStateChange: (state, reason) => states.push({ state, reason }),
    isHidden: () => false,
    setTimer: (fn, ms) => {
      const entry = { fn, ms, cleared: false };
      scheduled.push(entry);
      return entry as unknown as ReturnType<typeof setTimeout>;
    },
    clearTimer: (id) => {
      (id as unknown as { cleared: boolean }).cleared = true;
    },
  });

  ctrl.connect("wss://fstream.binancefuture.com/stream?streams=btcusdt@markPrice@1s");
  assert.equal(created.length, 1);

  // Simulate 4 consecutive connection failures (initial + 3 retries: 2s, 4s, 8s)
  created[0].simulateErrorAndClose();
  assert.equal(scheduled.length, 1);
  assert.equal(scheduled[0].ms, 2000);
  assert.equal(ctrl.getState(), "rest_fallback");

  scheduled[0].fn();
  assert.equal(created.length, 2);
  created[1].simulateErrorAndClose();
  assert.equal(scheduled.length, 2);
  assert.equal(scheduled[1].ms, 4000);

  scheduled[1].fn();
  assert.equal(created.length, 3);
  created[2].simulateErrorAndClose();
  assert.equal(scheduled.length, 3);
  assert.equal(scheduled[2].ms, 8000);

  scheduled[2].fn();
  assert.equal(created.length, 4);
  created[3].simulateErrorAndClose();

  // Retries exhausted: NO 4th timer scheduled (no infinite reconnect loop!), stays in rest_fallback.
  assert.equal(scheduled.length, 3);
  assert.equal(ctrl.getState(), "rest_fallback");
  const lastState = states[states.length - 1];
  assert.match(lastState.reason ?? "", /REST fallback/i);
});

test("dispose cancels pending reconnect timer and never reconnects afterward", () => {
  const created: MockWebSocket[] = [];
  const scheduled: Array<{ fn: () => void; ms: number; cleared: boolean }> = [];

  const ctrl = new DemoMarketWsController({
    maxRetries: 3,
    baseBackoffMs: 2000,
    wsFactory: (url) => {
      const s = new MockWebSocket(url);
      created.push(s);
      return s;
    },
    onMessage: () => {},
    onStateChange: () => {},
    isHidden: () => false,
    setTimer: (fn, ms) => {
      const entry = { fn, ms, cleared: false };
      scheduled.push(entry);
      return entry as unknown as ReturnType<typeof setTimeout>;
    },
    clearTimer: (id) => {
      (id as unknown as { cleared: boolean }).cleared = true;
    },
  });

  ctrl.connect("wss://fstream.binancefuture.com/stream?streams=btcusdt@markPrice@1s");
  created[0].simulateErrorAndClose();
  assert.equal(scheduled.length, 1);

  ctrl.dispose();
  assert.equal(scheduled[0].cleared, true);
  // Even if timer callback were invoked late, no new socket is opened.
  scheduled[0].fn();
  assert.equal(created.length, 1);
});
