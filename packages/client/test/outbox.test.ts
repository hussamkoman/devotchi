import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ContentMessage } from "../src/connection.js";
import { Outbox } from "../src/outbox.js";

let outbox: Outbox | null = null;

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  outbox?.close();
  outbox = null;
  vi.useRealTimers();
});

function makeOutbox() {
  const sent: ContentMessage[] = [];
  outbox = new Outbox(
    (msg) => {
      sent.push(msg);
      return { sent: true, consumers: 0, devices: 1 };
    },
    () => ({ consumers: 0, devices: 1 }),
    { statusIntervalMs: 10_000 },
  );
  return { outbox, sent };
}

describe("Outbox", () => {
  it("keeps the mood of a queued status that a status without a mood replaces", () => {
    const { outbox, sent } = makeOutbox();
    outbox.submit({ type: "status", msg: "Running tests" });
    expect(outbox.submit({ type: "status", msg: "Tests failing", mood: "sad" }).throttled).toBe(true);
    expect(outbox.submit({ type: "status", msg: "Looking at the failure" }).throttled).toBe(true);
    vi.advanceTimersByTime(10_000);
    expect(sent.at(-1)).toEqual({ type: "status", msg: "Looking at the failure", mood: "sad" });
  });

  it("lets a later queued mood win over the mood of a replaced status", () => {
    const { outbox, sent } = makeOutbox();
    outbox.submit({ type: "status", msg: "Running tests" });
    outbox.submit({ type: "status", msg: "Tests failing", mood: "sad" });
    outbox.submit({ type: "mood", mood: "happy" });
    outbox.submit({ type: "status", msg: "All good" });
    vi.advanceTimersByTime(10_000);
    expect(sent.slice(1)).toEqual([
      { type: "mood", mood: "happy" },
      { type: "status", msg: "All good" },
    ]);
  });
});
