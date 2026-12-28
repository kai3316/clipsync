import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SidecarEvent, Transfer } from "../src/api/types";
import TransferProgress from "../src/transfer-progress/TransferProgress.vue";
import { transferProgressApi } from "../src/transfer-progress/api";
import {
  CHAT_DONE_LINGER_MS,
  CHAT_PROGRESS_STALE_MS,
  PASTE_PREP_STALE_MS,
  TRANSFER_PROGRESS_HIDE_GRACE_MS,
  TRANSFER_PROGRESS_POLL_MS,
  applyChatEvent,
  applyChatFeed,
  buildRows,
  directionLabel,
  isLiveTransfer,
  prepareRow,
  statusLabel,
  syncChatRows,
  type ChatProgress,
  type ProgressRow,
  type TransferProgressSnapshot,
} from "../src/transfer-progress/progress";
import { setLocale, t } from "../src/i18n";

// The panel reads its three host commands and its forwarded events through its
// own api module; nothing here reaches the main window's bridge.
vi.mock("../src/transfer-progress/api", () => ({
  transferProgressApi: {
    state: vi.fn(),
    settings: vi.fn(),
    hide: vi.fn(),
    onEvent: vi.fn(),
  },
}));

/** A live transfer row as `transfers.list` maps one. */
function transfer(overrides: Partial<Transfer> = {}): Transfer {
  return {
    id: "t1",
    filename: "report.pdf",
    size: 1000,
    direction: "down",
    status: "receiving",
    progress: 40,
    speed: 2048,
    eta: "3s",
    ...overrides,
  };
}

function snapshot(active: Transfer[] = [], feed: TransferProgressSnapshot["feed"] = {}, now = Date.now()): TransferProgressSnapshot {
  return { transfers: { active }, feed: feed || {}, now };
}

function emptySnapshot(now = Date.now()): TransferProgressSnapshot {
  return { transfers: { active: [] }, feed: { chat: null, paste: null }, now };
}

describe("the progress model", () => {
  it("keeps only transfers that are actually moving bytes", () => {
    // The in-flight states: waiting for the peer to accept, sending,
    // receiving, retransmitting and finalizing.
    for (const status of ["awaiting_ack", "awaiting_retransmit", "sending", "receiving", "finalizing"]) {
      expect(isLiveTransfer({ status }), status).toBe(true);
    }
    // An offer waiting for the user's answer and a transfer the user paused are
    // not in flight; terminal rows and a missing status are not either.
    for (const status of ["pending", "paused", "completed", "cancelled", "failed", "rejected", ""]) {
      expect(isLiveTransfer({ status }), status).toBe(false);
    }
    expect(isLiveTransfer(null)).toBe(false);
  });

  it("draws a transfer row with the filename, direction, percent, bytes, speed and ETA", () => {
    const rows = buildRows(snapshot([transfer()]), new Map(), 5_000);
    expect(rows).toHaveLength(1);
    const row = rows[0];
    expect(row.kind).toBe("transfer");
    expect(row.filename).toBe("report.pdf");
    expect(row.direction).toBe("down");
    expect(row.percent).toBe(40);
    // 40% of 1000 bytes: the transferred figure is derived from the same
    // percentage the bar draws, so the two cannot disagree.
    expect(row.size).toBe(1000);
    expect(row.transferred).toBe(400);
    expect(row.speed).toBe(2048);
    expect(row.eta).toBe("3s");
    expect(row.status).toBe("receiving");
    expect(directionLabel(row)).toBe(t("接收"));
    expect(statusLabel(row)).toBe("");
  });

  it("names an unnamed row, clamps its percentage and labels the non-obvious stages", () => {
    const rows = buildRows(
      snapshot([
        transfer({ id: "up", filename: "", direction: "up", status: "awaiting_ack", progress: 0 }),
        transfer({ id: "over", status: "finalizing", progress: 140 }),
        transfer({ id: "under", status: "awaiting_retransmit", progress: -5 }),
      ]),
      new Map(),
      5_000,
    );
    expect(rows.map(row => row.filename)).toEqual([t("未知文件"), "report.pdf", "report.pdf"]);
    expect(rows[0].direction).toBe("up");
    expect(directionLabel(rows[0])).toBe(t("发送"));
    expect(statusLabel(rows[0])).toBe(t("等待对方接受…"));
    expect(rows[1].percent).toBe(100);
    expect(rows[1].transferred).toBe(1000);
    expect(statusLabel(rows[1])).toBe(t("正在写入对方设备…"));
    expect(rows[2].percent).toBe(0);
    expect(rows[2].transferred).toBe(0);
    expect(statusLabel(rows[2])).toBe(t("正在重传…"));
  });

  it("passes over offers, paused rows and terminal rows in the active list", () => {
    const rows = buildRows(
      snapshot([
        transfer({ id: "offer", status: "pending" }),
        transfer({ id: "paused", status: "paused" }),
        transfer({ id: "done", status: "completed" }),
        transfer({ id: "live", status: "sending", filename: "live.bin" }),
      ]),
      new Map(),
      5_000,
    );
    expect(rows.map(row => row.filename)).toEqual(["live.bin"]);
  });

  it("puts live transfers before chat rows and the folder-preparation row", () => {
    const tracker = new Map<string, ChatProgress>();
    applyChatEvent(tracker, {
      name: "chat.file.progress",
      data: { transfer_id: "chat-1", session_id: "s", fraction: 0.5 },
    }, 4_000);
    const rows = buildRows(
      snapshot([transfer()], { paste: { entry_id: "e1", phase: "extracting", at: 4_000 } }),
      tracker,
      5_000,
    );
    expect(rows.map(row => row.kind)).toEqual(["transfer", "chat", "prepare"]);
    expect(rows[1].filename).toBe(t("聊天文件"));
    expect(rows[1].percent).toBe(50);
    expect(rows[2].filename).toBe(t("正在准备文件夹…"));
    expect(rows[2].percent).toBeNull();
  });

  it("shows a chat file's percentage from the forwarded event, and 100% for the success linger", () => {
    const tracker = new Map<string, ChatProgress>();
    applyChatEvent(tracker, {
      name: "chat.file.progress",
      data: { transfer_id: "c1", session_id: "s", fraction: 0.25 },
    }, 1_000);
    let rows = syncChatRows(tracker, 1_000);
    expect(rows).toHaveLength(1);
    expect(rows[0].filename).toBe(t("聊天文件"));
    expect(rows[0].percent).toBe(25);
    expect(rows[0].direction).toBe("");

    applyChatEvent(tracker, {
      name: "chat.file.done",
      data: { transfer_id: "c1", session_id: "s", success: true, status: "success" },
    }, 2_000);
    // Held at 100% for the linger, then gone.
    rows = syncChatRows(tracker, 2_000 + CHAT_DONE_LINGER_MS - 1);
    expect(rows).toHaveLength(1);
    expect(rows[0].percent).toBe(100);
    rows = syncChatRows(tracker, 2_000 + CHAT_DONE_LINGER_MS);
    expect(rows).toEqual([]);
    expect(tracker.size).toBe(0);
  });

  it("drops a failed or cancelled chat file at once instead of holding it at 100%", () => {
    const tracker = new Map<string, ChatProgress>();
    applyChatEvent(tracker, {
      name: "chat.file.progress",
      data: { transfer_id: "c1", session_id: "s", fraction: 0.8 },
    }, 1_000);
    applyChatEvent(tracker, {
      name: "chat.file.done",
      data: { transfer_id: "c1", session_id: "s", success: false, status: "cancelled" },
    }, 2_000);
    expect(syncChatRows(tracker, 2_000)).toEqual([]);
    expect(tracker.size).toBe(0);
  });

  it("ages a chat row out when its progress stops arriving", () => {
    const tracker = new Map<string, ChatProgress>();
    applyChatEvent(tracker, {
      name: "chat.file.progress",
      data: { transfer_id: "c1", session_id: "s", fraction: 0.1 },
    }, 1_000);
    expect(syncChatRows(tracker, 1_000 + CHAT_PROGRESS_STALE_MS)).toHaveLength(1);
    expect(syncChatRows(tracker, 1_000 + CHAT_PROGRESS_STALE_MS + 1)).toEqual([]);
    expect(tracker.size).toBe(0);
  });

  it("does not let a poll's older buffered chat frame rewind progress that arrived live", () => {
    const tracker = new Map<string, ChatProgress>();
    // A live event is stamped at receipt time (2_000 here); the host's buffer
    // still holds the earlier 10% frame stamped 1_000.
    applyChatEvent(tracker, {
      name: "chat.file.progress",
      data: { transfer_id: "c1", session_id: "s", fraction: 0.9 },
    }, 2_000);
    applyChatFeed(tracker, { transfer_id: "c1", session_id: "s", fraction: 0.1, at: 1_000 }, 2_000);
    expect(tracker.get("c1")!.fraction).toBe(0.9);
    // An empty tracker (page loaded after the event) does take the buffer, so
    // the first event whose emit landed before the page loaded still shows.
    const fresh = new Map<string, ChatProgress>();
    applyChatFeed(fresh, { transfer_id: "c2", session_id: "s", fraction: 0.35, at: 1_000 }, 1_100);
    expect(fresh.get("c2")!.fraction).toBe(0.35);
    expect(syncChatRows(fresh, 1_100)[0].percent).toBe(35);
    // A buffered outcome, too, survives a late page load.
    const late = new Map<string, ChatProgress>();
    applyChatFeed(late, { transfer_id: "c3", success: true, at: 1_000 }, 1_100);
    expect(late.get("c3")!.done).toBe(true);
  });

  it("shows the folder-preparation row only while extracting and not once it is stale", () => {
    expect(prepareRow({ entry_id: "e1", phase: "extracting", at: 1_000 }, 2_000)).not.toBeNull();
    expect(prepareRow({ entry_id: "e1", phase: "extracting", at: 1_000 }, 1_000 + PASTE_PREP_STALE_MS)).not.toBeNull();
    expect(prepareRow({ entry_id: "e1", phase: "extracting", at: 1_000 }, 1_000 + PASTE_PREP_STALE_MS + 1)).toBeNull();
    // The host clears the slot on ready/failed, so an absent or non-extracting
    // phase draws nothing.
    expect(prepareRow(null, 2_000)).toBeNull();
    expect(prepareRow({ entry_id: "e1", phase: "ready", at: 2_000 }, 2_000)).toBeNull();
  });
});

/** The handler the panel registered for forwarded `sidecar:event`s. */
let sidecarHandler: ((event: SidecarEvent) => void) | undefined;
let unlistenSpy: ReturnType<typeof vi.fn>;

function registerEventMock() {
  vi.mocked(transferProgressApi.onEvent).mockImplementation(async (handler) => {
    sidecarHandler = handler;
    return () => {
      if (sidecarHandler === handler) sidecarHandler = undefined;
    };
  });
}

async function emitEvent(name: string, data: Record<string, unknown> = {}) {
  sidecarHandler?.({ type: "event", name, session_id: "s", data });
  await flushPromises();
}

async function mountPanel() {
  const wrapper = mount(TransferProgress);
  await flushPromises();
  await flushPromises();
  return wrapper;
}

describe("the transfer progress panel", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    sidecarHandler = undefined;
    vi.mocked(transferProgressApi.settings).mockResolvedValue({
      language: "zh-CN",
      appearance_mode: "system",
      file_retention_days: 7,
    });
    vi.mocked(transferProgressApi.hide).mockResolvedValue({ hidden: true });
    vi.mocked(transferProgressApi.state).mockResolvedValue(emptySnapshot());
    registerEventMock();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.clearAllMocks();
    setLocale("zh-CN");
  });

  it("draws a live transfer and keeps the finished frame through the grace before hiding", async () => {
    vi.mocked(transferProgressApi.state).mockResolvedValue(snapshot([transfer()]));
    const wrapper = await mountPanel();
    try {
      expect(wrapper.text()).toContain("report.pdf");
      expect(wrapper.text()).toContain("40%");
      expect(wrapper.text()).toContain(t("接收"));
      expect(wrapper.text()).toContain("400 B / 1000 B");
      expect(wrapper.text()).toContain("2.0 KB/s");
      expect(wrapper.text()).toContain(t("剩余 {eta}", { eta: "3s" }));
      expect(wrapper.text()).toContain(
        t("局域网直传，完成后可直接在目标位置粘贴；下载文件默认保留 {days} 天，可在设置调整。", { days: 7 }),
      );
      expect(transferProgressApi.hide).not.toHaveBeenCalled();

      // The transfer ends: the next poll has nothing, but the last frame stays
      // through the grace instead of vanishing the instant the row is gone.
      vi.mocked(transferProgressApi.state).mockResolvedValue(emptySnapshot());
      await vi.advanceTimersByTimeAsync(TRANSFER_PROGRESS_POLL_MS);
      expect(wrapper.text()).toContain("report.pdf");
      expect(transferProgressApi.hide).not.toHaveBeenCalled();

      await vi.advanceTimersByTimeAsync(TRANSFER_PROGRESS_HIDE_GRACE_MS - 1);
      expect(transferProgressApi.hide).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(1);
      expect(transferProgressApi.hide).toHaveBeenCalledTimes(1);
      await flushPromises();
      // The window is hidden: the next poll has nothing to draw.
      expect(wrapper.text()).not.toContain("report.pdf");
    } finally {
      wrapper.unmount();
    }
  });

  it("replaces a transfer row with the waiting label while the peer has not accepted yet", async () => {
    vi.mocked(transferProgressApi.state).mockResolvedValue(
      snapshot([transfer({ status: "awaiting_ack", progress: 0, eta: "" })]),
    );
    const wrapper = await mountPanel();
    try {
      expect(wrapper.text()).toContain(t("等待对方接受…"));
      expect(wrapper.text()).toContain("0%");
    } finally {
      wrapper.unmount();
    }
  });

  it("shows a chat file row from the forwarded event and lets it linger at 100% before hiding", async () => {
    const wrapper = await mountPanel();
    try {
      expect(wrapper.text()).not.toContain(t("聊天文件"));
      await emitEvent("chat.file.progress", { session_id: "s", transfer_id: "c1", fraction: 0.5 });
      expect(wrapper.text()).toContain(t("聊天文件"));
      expect(wrapper.text()).toContain("50%");

      // Each poll gets a fresh host clock, as the real command would.
      vi.mocked(transferProgressApi.state).mockImplementation(async () => emptySnapshot());
      await emitEvent("chat.file.done", { session_id: "s", transfer_id: "c1", success: true, status: "success" });
      // Done holds 100% through the linger, then the grace before hiding.
      expect(wrapper.text()).toContain("100%");
      await vi.advanceTimersByTimeAsync(TRANSFER_PROGRESS_POLL_MS);
      expect(wrapper.text()).toContain("100%");
      await vi.advanceTimersByTimeAsync(TRANSFER_PROGRESS_HIDE_GRACE_MS + TRANSFER_PROGRESS_POLL_MS);
      expect(transferProgressApi.hide).toHaveBeenCalled();
      await flushPromises();
      expect(wrapper.text()).not.toContain(t("聊天文件"));
    } finally {
      wrapper.unmount();
    }
  });

  it("shows a chat file whose event landed before the page loaded, from the host buffer", async () => {
    // The page mounts with the host still holding the first event; its first
    // poll reads the buffer back even though the emit was missed.
    vi.mocked(transferProgressApi.state).mockResolvedValue(
      snapshot([], { chat: { session_id: "s", transfer_id: "c1", fraction: 0.7, at: 5_000 } }, 5_000),
    );
    const wrapper = await mountPanel();
    try {
      expect(wrapper.text()).toContain(t("聊天文件"));
      expect(wrapper.text()).toContain("70%");
    } finally {
      wrapper.unmount();
    }
  });

  it("shows the folder-preparation row only while the paste is extracting", async () => {
    vi.mocked(transferProgressApi.state).mockResolvedValue(
      snapshot([], { paste: { entry_id: "e1", phase: "extracting", at: 5_000 } }, 5_000),
    );
    const wrapper = await mountPanel();
    try {
      expect(wrapper.text()).toContain(t("正在准备文件夹…"));
      expect(wrapper.find(".tp-bar--indeterminate").exists()).toBe(true);

      vi.mocked(transferProgressApi.state).mockResolvedValue(emptySnapshot());
      await emitEvent("clip_files.paste_ready", { entry_id: "e1", paths: ["C:/x"] });
      expect(wrapper.text()).not.toContain(t("正在准备文件夹…"));
      await vi.advanceTimersByTimeAsync(TRANSFER_PROGRESS_HIDE_GRACE_MS);
      expect(transferProgressApi.hide).toHaveBeenCalled();
    } finally {
      wrapper.unmount();
    }
  });

  it("hides on a failed or cancelled transfer without showing an error", async () => {
    vi.mocked(transferProgressApi.state).mockResolvedValue(snapshot([transfer({ status: "sending" })]));
    const wrapper = await mountPanel();
    try {
      expect(wrapper.text()).toContain("report.pdf");
      vi.mocked(transferProgressApi.state).mockResolvedValue(emptySnapshot());
      await vi.advanceTimersByTimeAsync(TRANSFER_PROGRESS_POLL_MS + TRANSFER_PROGRESS_HIDE_GRACE_MS);
      expect(transferProgressApi.hide).toHaveBeenCalledTimes(1);
      await flushPromises();
      expect(wrapper.text()).not.toContain("report.pdf");
    } finally {
      wrapper.unmount();
    }
  });

  it("treats a sidecar that cannot answer as idle and hides, clearing stale chat rows", async () => {
    vi.mocked(transferProgressApi.state).mockResolvedValue(
      snapshot([], { chat: { session_id: "s", transfer_id: "c1", fraction: 0.4, at: 5_000 } }, 5_000),
    );
    const wrapper = await mountPanel();
    try {
      expect(wrapper.text()).toContain("40%");
      vi.mocked(transferProgressApi.state).mockRejectedValue({ code: "SIDECAR_UNAVAILABLE" });
      await vi.advanceTimersByTimeAsync(TRANSFER_PROGRESS_POLL_MS + TRANSFER_PROGRESS_HIDE_GRACE_MS);
      expect(transferProgressApi.hide).toHaveBeenCalled();
      await flushPromises();
      expect(wrapper.text()).not.toContain(t("聊天文件"));
    } finally {
      wrapper.unmount();
    }
  });

  it("picks polling back up when the host refuses a hide that raced a new event", async () => {
    // The grace fires and asks to hide; meanwhile the host has already shown
    // the panel for a new transfer, so it answers hidden:false.  The panel
    // must keep looking rather than stay hidden with a live row.
    vi.mocked(transferProgressApi.hide).mockResolvedValue({ hidden: false });
    const wrapper = await mountPanel();
    try {
      await vi.advanceTimersByTimeAsync(TRANSFER_PROGRESS_HIDE_GRACE_MS);
      expect(transferProgressApi.hide).toHaveBeenCalledTimes(1);
      await flushPromises();
      vi.mocked(transferProgressApi.state).mockResolvedValue(
        snapshot([transfer({ id: "t2", filename: "late.bin", status: "sending", progress: 5 })]),
      );
      await vi.advanceTimersByTimeAsync(TRANSFER_PROGRESS_POLL_MS);
      expect(wrapper.text()).toContain("late.bin");
    } finally {
      wrapper.unmount();
    }
  });

  it("wakes from idle when an event arrives after it hid", async () => {
    const wrapper = await mountPanel();
    try {
      await vi.advanceTimersByTimeAsync(TRANSFER_PROGRESS_HIDE_GRACE_MS);
      expect(transferProgressApi.hide).toHaveBeenCalledTimes(1);
      await flushPromises();
      const callsBefore = vi.mocked(transferProgressApi.state).mock.calls.length;
      vi.mocked(transferProgressApi.state).mockResolvedValue(
        snapshot([transfer({ id: "t3", filename: "again.bin", status: "receiving", progress: 10 })]),
      );
      await emitEvent("transfer.progress", { transfer_id: "t3", progress: 0.1 });
      expect(wrapper.text()).toContain("again.bin");
      expect(vi.mocked(transferProgressApi.state).mock.calls.length).toBeGreaterThan(callsBefore);
    } finally {
      wrapper.unmount();
    }
  });

  it("reads the retention promise from the settings and follows the chosen language", async () => {
    vi.mocked(transferProgressApi.settings).mockResolvedValue({
      language: "en",
      appearance_mode: "dark",
      file_retention_days: 30,
    });
    const wrapper = await mountPanel();
    try {
      expect(wrapper.attributes("aria-label")).toBe("File transfer progress");
      expect(wrapper.text()).toContain("kept for 30 days");
      expect(document.documentElement.dataset.theme).toBe("dark");
      // Let the idle panel hide and stop polling; the next event wakes it and
      // re-reads the settings for the new showing.
      await vi.advanceTimersByTimeAsync(TRANSFER_PROGRESS_HIDE_GRACE_MS);
      await flushPromises();
      vi.mocked(transferProgressApi.settings).mockResolvedValue({
        language: "en",
        appearance_mode: "system",
        file_retention_days: 0,
      });
      vi.mocked(transferProgressApi.state).mockResolvedValue(
        snapshot([transfer({ id: "t4", status: "sending", progress: 10 })]),
      );
      await emitEvent("transfers.changed");
      // A fresh showing re-reads the settings; 0 means no auto-clean sentence.
      await flushPromises();
      expect(wrapper.text()).toContain("not cleaned up automatically");
    } finally {
      wrapper.unmount();
      delete document.documentElement.dataset.theme;
    }
  });

  it("stops its timers and its event listener when the window goes away", async () => {
    unlistenSpy = vi.fn();
    vi.mocked(transferProgressApi.onEvent).mockImplementation(
      async () => unlistenSpy as unknown as () => void,
    );
    const wrapper = await mountPanel();
    wrapper.unmount();
    expect(unlistenSpy).toHaveBeenCalledTimes(1);
    const calls = vi.mocked(transferProgressApi.state).mock.calls.length;
    await vi.advanceTimersByTimeAsync(TRANSFER_PROGRESS_POLL_MS * 3);
    expect(vi.mocked(transferProgressApi.state).mock.calls.length).toBe(calls);
    expect(transferProgressApi.hide).not.toHaveBeenCalled();
  });
});

/** Compile-time guard: the row type the template binds is the one exported. */
const _rowShape: ProgressRow = {
  key: "k", kind: "chat", filename: "f", direction: "", percent: 0,
  size: 0, transferred: 0, speed: 0, eta: "", status: "",
};
void _rowShape;
