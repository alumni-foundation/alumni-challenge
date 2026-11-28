import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { backoffDelay, LiveConnection, type SessionCheck, type Source } from "./connection";

class FakeSource {
  readyState = 0;
  closed = false;
  onerror: ((e: Event) => void) | null = null;
  private handlers: Record<string, (e: unknown) => void> = {};
  addEventListener = ((type: string, handler: (e: unknown) => void) => void (this.handlers[type] = handler)) as Source["addEventListener"];
  close = () => void ((this.closed = true), (this.readyState = 2));
  emit(type: string, data: unknown = {}) {
    this.handlers[type]?.({ data: JSON.stringify(data) });
  }
  /** What the browser does after an error status: closed for good. */
  fail() {
    this.readyState = 2;
    this.onerror?.({} as Event);
  }
}

function setup(session: SessionCheck = "signed-in") {
  const sources: FakeSource[] = [];
  const onReady = vi.fn();
  const onEvent = vi.fn();
  const check = vi.fn(async () => session);
  const connection = new LiveConnection({
    onReady,
    onEvent,
    check,
    random: () => 0.5,
    createSource: () => {
      const source = new FakeSource();
      sources.push(source);
      return source;
    },
  });
  return { connection, sources, onReady, onEvent, check };
}

beforeEach(() => void vi.useFakeTimers());
afterEach(() => void vi.useRealTimers());

describe("backoffDelay", () => {
  it("starts at 1s and doubles up to 30s", () => {
    expect([0, 1, 2, 3, 4, 5, 6, 20].map((n) => backoffDelay(n, () => 0.5))).toEqual([1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000]);
  });

  it("adds jitter and never passes 30s", () => {
    expect(backoffDelay(0, () => 0)).toBe(800);
    expect(backoffDelay(0, () => 0.999)).toBeGreaterThan(1100);
    expect(backoffDelay(10, () => 0.999)).toBe(30000);
  });
});

describe("LiveConnection", () => {
  it("opens one stream however often it is started, and closes it on stop", () => {
    const { connection, sources } = setup();
    connection.start();
    connection.start();
    expect(sources).toHaveLength(1);
    connection.stop();
    expect(sources[0].closed).toBe(true);
  });

  it("passes on ready and the events", () => {
    const { connection, sources, onReady, onEvent } = setup();
    connection.start();
    sources[0].emit("ready");
    sources[0].emit("unread.changed", { total: 2 });
    expect(onReady).toHaveBeenCalledTimes(1);
    expect(onEvent).toHaveBeenCalledWith({ type: "unread.changed", data: { total: 2 } });
  });

  it("leaves a network drop to the browser", async () => {
    const { connection, sources, check } = setup();
    connection.start();
    sources[0].onerror?.({} as Event); // still connecting
    await vi.advanceTimersByTimeAsync(60_000);
    expect(check).not.toHaveBeenCalled();
    expect(sources).toHaveLength(1);
  });

  it("replaces a stream that closed for good, waiting longer each time, and starts again at 1s after ready", async () => {
    const { connection, sources } = setup();
    connection.start();
    for (const [index, delay] of [1000, 2000, 4000].entries()) {
      sources[index].fail();
      await vi.advanceTimersByTimeAsync(delay - 1);
      expect(sources).toHaveLength(index + 1);
      await vi.advanceTimersByTimeAsync(1);
      expect(sources).toHaveLength(index + 2);
    }
    sources[3].emit("ready");
    sources[3].fail();
    await vi.advanceTimersByTimeAsync(1000);
    expect(sources).toHaveLength(5);
  });

  it("stops when the sign-in cannot be refreshed", async () => {
    const { connection, sources, check } = setup("signed-out");
    connection.start();
    sources[0].fail();
    await vi.advanceTimersByTimeAsync(120_000);
    expect(check).toHaveBeenCalledTimes(1);
    expect(sources).toHaveLength(1);
  });

  it("keeps trying when the server cannot say", async () => {
    const { connection, sources } = setup("unknown");
    connection.start();
    sources[0].fail();
    await vi.advanceTimersByTimeAsync(1000);
    expect(sources).toHaveLength(2);
  });

  it("opens nothing after stop, even with an answer or a timer still pending", async () => {
    const { connection, sources } = setup();
    connection.start();
    sources[0].fail();
    connection.stop();
    await vi.advanceTimersByTimeAsync(120_000);
    expect(sources).toHaveLength(1);
  });

  it("tries at once when the network returns", async () => {
    const { connection, sources } = setup();
    connection.start();
    sources[0].fail();
    await vi.advanceTimersByTimeAsync(0);
    connection.retryNow();
    expect(sources).toHaveLength(2);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(sources).toHaveLength(2);
  });
});
