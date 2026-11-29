import { describe, expect, it, vi } from "vitest";
import { bridge } from "../src/api/bridge";
import { chatReceipt, createDeliveryStore } from "../src/stores/delivery";

vi.mock("../src/api/bridge", () => ({
  bridge: { relayDeliveryStatus: vi.fn() },
}));

/** The store reads a peer's ledger; these two are its only gates.
 *
 * `apply` is the fold behind the `relay.delivery.changed` event and `load` the
 * one-shot fetch that fills in whatever happened before this window opened, so
 * every case here is about one of those two agreeing with the other.
 */
describe("relay delivery receipts", () => {
  it("stamps an outgoing text bubble, and leaves every other bubble alone", () => {
    const messages = { m1: "delivered" as const };
    const bubble = { outgoing: true, kind: "text", status: "done", msg_id: "m1" };
    expect(chatReceipt(bubble, messages)).toBe("delivered");
    // Incoming messages owe no receipt, and a file bubble has its own state.
    expect(chatReceipt({ ...bubble, outgoing: false }, messages)).toBeNull();
    expect(chatReceipt({ ...bubble, kind: "file" }, messages)).toBeNull();
    // A message that never left keeps its failed label and its resend button.
    expect(chatReceipt({ ...bubble, status: "failed" }, messages)).toBeNull();
    // No id (an older host), or an id the ledger never mentioned: no pill.
    expect(chatReceipt({ ...bubble, msg_id: "" }, messages)).toBeNull();
    expect(chatReceipt({ ...bubble, msg_id: "m2" }, messages)).toBeNull();
    expect(chatReceipt(null, messages)).toBeNull();
  });

  it("counts queued and sent rows once until a receipt settles them", () => {
    const store = createDeliveryStore(() => true);
    expect(store.apply({ peer_id: "a", msg_id: "m1", status: "sent" })).toEqual(
      { peerId: "a", msgId: "m1", status: "sent" });
    expect(store.pending("a")).toBe(1);
    expect(store.apply({ peer_id: "a", msg_id: "m1", status: "queued" })).toEqual(
      { peerId: "a", msgId: "m1", status: "queued" });
    // The ledger re-broadcasts a status on every retry; counting each one would
    // inflate the badge for as long as the peer stays offline.
    store.apply({ peer_id: "a", msg_id: "m1", status: "queued" });
    expect(store.pending("a")).toBe(1);
    store.apply({ peer_id: "a", msg_id: "m1", status: "sent" });
    expect(store.pending("a")).toBe(1);
    store.apply({ peer_id: "a", msg_id: "m1", status: "delivered" });
    expect(store.lastStatus("a")).toBe("delivered");
    expect(store.state.messages.m1).toBe("delivered");
    expect(store.pending("a")).toBe(0);
  });

  it("ignores an event it cannot key or place", () => {
    const store = createDeliveryStore(() => true);
    expect(store.apply({ peer_id: "", msg_id: "m1", status: "sent" })).toBeNull();
    expect(store.apply({ peer_id: "a", msg_id: "m1", status: "read" })).toBeNull();
    expect(store.apply(null)).toBeNull();
    expect(store.pending("a")).toBe(0);
    expect(store.shown("a")).toBe(false);
  });

  it("seeds a peer from the ledger the host already holds, newest first", async () => {
    vi.mocked(bridge.relayDeliveryStatus).mockReset().mockResolvedValue({
      pending: 1,
      items: [
        { msg_id: "m2", status: "delivered" },
        { msg_id: "m1", status: "queued" },
      ],
    });
    const store = createDeliveryStore(() => true);
    expect(await store.load("a")).toBe(true);
    expect(bridge.relayDeliveryStatus).toHaveBeenCalledWith("a");
    // Rows arrive newest first, so the first one is the result the card names.
    expect(store.lastStatus("a")).toBe("delivered");
    expect(store.pending("a")).toBe(1);
    expect(store.shown("a")).toBe(true);
    // The fetched rows are what the chat bubbles read too, so a message sent
    // before this window opened still shows how it ended.
    expect(store.state.messages.m2).toBe("delivered");
  });

  it("lets a live transition win the race with a snapshot that started first", async () => {
    let resolve!: (value: { pending: number; items: Record<string, unknown>[] }) => void;
    vi.mocked(bridge.relayDeliveryStatus).mockReset().mockImplementation(
      () => new Promise((done) => { resolve = done; }));
    const store = createDeliveryStore(() => true);
    const loading = store.load("a");
    store.apply({ peer_id: "a", msg_id: "m1", status: "delivered" });
    resolve({ pending: 0, items: [{ msg_id: "m1", status: "queued" }] });
    expect(await loading).toBe(false);
    // The snapshot described a moment before the receipt; letting it write back
    // would walk the badge and the bubble backwards.
    expect(store.lastStatus("a")).toBe("delivered");
    expect(store.pending("a")).toBe(0);
  });

  it("does not let an older event undo a newer snapshot", async () => {
    vi.mocked(bridge.relayDeliveryStatus).mockReset().mockResolvedValue({
      pending: 0,
      seq: 10,
      items: [{ msg_id: "m1", status: "delivered" }],
    });
    const store = createDeliveryStore(() => true);
    expect(await store.load("a")).toBe(true);
    expect(store.apply({ peer_id: "a", msg_id: "m1", status: "queued" }, 9)).toBeNull();
    expect(store.lastStatus("a")).toBe("delivered");
    expect(store.state.messages.m1).toBe("delivered");
    expect(store.pending("a")).toBe(0);
  });

  it("ignores out-of-order events already covered by a newer transition", async () => {
    vi.mocked(bridge.relayDeliveryStatus).mockReset().mockResolvedValue({
      pending: 1,
      seq: 10,
      items: [{ msg_id: "m1", status: "queued" }],
    });
    const store = createDeliveryStore(() => true);
    expect(await store.load("a")).toBe(true);
    expect(store.apply({ peer_id: "a", msg_id: "m1", status: "delivered" }, 9)).toBeNull();
    expect(store.pending("a")).toBe(1);
    expect(store.apply({ peer_id: "a", msg_id: "m1", status: "delivered" }, 11)).toEqual(
      { peerId: "a", msgId: "m1", status: "delivered" });
    expect(store.pending("a")).toBe(0);
    expect(store.apply({ peer_id: "a", msg_id: "m1", status: "queued" }, 10)).toBeNull();
    expect(store.lastStatus("a")).toBe("delivered");
  });

  it("does not revive a forgotten peer when an older request settles", async () => {
    let resolve!: (value: { pending: number; items: Record<string, unknown>[] }) => void;
    vi.mocked(bridge.relayDeliveryStatus).mockReset().mockImplementation(
      () => new Promise((done) => { resolve = done; }));
    const store = createDeliveryStore(() => true);
    const loading = store.load("a");
    store.forget("a");
    resolve({ pending: 1, items: [{ msg_id: "old", status: "queued" }] });
    expect(await loading).toBe(false);
    expect(store.peer("a")).toBeNull();
    expect(store.state.messages.old).toBeUndefined();
  });

  it("does not revive reset or disposed state from an older request", async () => {
    let resolve!: (value: { pending: number; items: Record<string, unknown>[] }) => void;
    vi.mocked(bridge.relayDeliveryStatus).mockReset().mockImplementation(
      () => new Promise((done) => { resolve = done; }));
    const store = createDeliveryStore(() => true);
    const loading = store.load("a");
    store.reset();
    resolve({ pending: 1, items: [{ msg_id: "old", status: "queued" }] });
    expect(await loading).toBe(false);
    expect(store.peer("a")).toBeNull();
    expect(store.state.messages.old).toBeUndefined();

    const afterReset = store.load("a");
    store.dispose();
    resolve({ pending: 1, items: [{ msg_id: "older", status: "queued" }] });
    expect(await afterReset).toBe(false);
    expect(store.state).toEqual({ messages: {}, peers: {} });
  });

  it("keeps a newer request in flight when an older request settles", async () => {
    const resolvers: Array<(value: { pending: number; items: Record<string, unknown>[] }) => void> = [];
    vi.mocked(bridge.relayDeliveryStatus).mockReset().mockImplementation(
      () => new Promise((done) => { resolvers.push(done); }));
    const store = createDeliveryStore(() => true);
    const older = store.load("a");
    store.forget("a");
    const newer = store.load("a");
    resolvers[0]({ pending: 0, items: [{ msg_id: "old", status: "delivered" }] });
    expect(await older).toBe(false);
    // If the older finally deleted the newer request's marker, this would start
    // a third request instead of being refused.
    expect(await store.load("a")).toBe(false);
    expect(bridge.relayDeliveryStatus).toHaveBeenCalledTimes(2);
    resolvers[1]({ pending: 0, items: [{ msg_id: "new", status: "delivered" }] });
    expect(await newer).toBe(true);
    expect(store.state.messages).toEqual({ new: "delivered" });
  });

  it("does not apply an older request's failure to a newer peer state", async () => {
    const resolvers: Array<(reason: Error) => void> = [];
    vi.mocked(bridge.relayDeliveryStatus).mockReset().mockImplementation(
      () => new Promise((_done, fail) => { resolvers.push(fail); }));
    const store = createDeliveryStore(() => true);
    const older = store.load("a");
    store.reset();
    const newer = store.load("a");
    resolvers[0](new Error("old request failed"));
    expect(await older).toBe(false);
    // The replacement is still loading, so neither failure has been committed.
    expect(store.peer("a")).toBeNull();
    resolvers[1](new Error("new request failed"));
    expect(await newer).toBe(false);
    expect(store.peer("a")?.loadFailed).toBe(true);
  });

  it("hides the line when this host cannot report delivery at all", async () => {
    vi.mocked(bridge.relayDeliveryStatus).mockReset().mockRejectedValue(
      { code: "NOT_FOUND", message: "no relay", retryable: false });
    const store = createDeliveryStore(() => true);
    expect(await store.load("a")).toBe(false);
    // "Nothing queued" and "cannot tell" both leave the row off, so a host
    // without a relay never reads as a device with nothing pending.  The
    // refusal stays per-peer: nothing is raised above the row it belongs to.
    expect(store.shown("a")).toBe(false);
    expect(store.peer("a")?.loadFailed).toBe(true);
    // A later real transition still counts, refusal or not.
    store.apply({ peer_id: "a", msg_id: "m1", status: "queued" });
    expect(store.pending("a")).toBe(1);
  });
});
