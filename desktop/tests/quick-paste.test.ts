import { flushPromises, mount, type VueWrapper } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import QuickPaste from "../src/quick-paste/QuickPaste.vue";
import { bridge } from "../src/api/bridge";
import type { HistoryItem, HistoryPage, SidecarEvent, TransfersPage } from "../src/api/types";
import { setLocale, t } from "../src/i18n";

/** The overlay remembers the compact shape in localStorage; this environment's
 *  jsdom may expose no storage, so give it one rather than skipping the memory
 *  the feature is defined by. */
if (!window.localStorage) {
  const store = new Map<string, string>();
  Object.defineProperty(window, "localStorage", {
    configurable: true,
    value: {
      getItem: (key: string) => (store.has(key) ? store.get(key)! : null),
      setItem: (key: string, value: string) => { store.set(key, String(value)); },
      removeItem: (key: string) => { store.delete(key); },
      clear: () => { store.clear(); },
      key: (index: number) => [...store.keys()][index] ?? null,
      get length() { return store.size; },
    },
  });
}

// The overlay's own commands, the two on-demand paste verbs, the transfer list
// its progress panel reads, and the forwarded sidecar events.
vi.mock("../src/api/bridge", () => ({
  bridge: {
    quickPasteSettings: vi.fn(),
    quickPasteList: vi.fn(),
    quickPasteChoose: vi.fn(),
    quickPasteClose: vi.fn(),
    quickPasteSetPinned: vi.fn(),
    quickPasteResize: vi.fn(),
    quickPasteChooseFavorite: vi.fn(),
    quickPasteFavorites: vi.fn(),
    preparePasteEntry: vi.fn(),
    cancelPasteEntry: vi.fn(),
    transfers: vi.fn(),
    onSidecarEvent: vi.fn(),
    onQuickPasteOpen: vi.fn(),
    onSidecarState: vi.fn(),
    previewHistoryEntry: vi.fn(),
  },
}));

/** A clipboard row, with whatever a case asserts on. */
function hit(overrides: Partial<HistoryItem> = {}): HistoryItem {
  const id = overrides.id || "h1";
  return {
    id, timestamp: 1, content_type: "TEXT", pinned: false,
    preview: "会议纪要：周三下午三点", source_name: "Notes", source_app: "",
    source_title: "", paste_count: 0,
    ...overrides,
    content_key: overrides.content_key ?? `fixture:${id}`,
  };
}

function listPage(items: HistoryItem[], total = items.length, offset = 0): HistoryPage {
  return {
    session_id: "s", seq: 0, offset, total, items,
    has_history: items.length > 0,
  } as HistoryPage;
}

/** A remote-file row: its bytes are on another machine until a paste fetches
 *  them. */
function remoteFile(overrides: Partial<HistoryItem> = {}): HistoryItem {
  return hit({
    id: "file-1", content_type: "FILE_REMOTE", preview: "report.pdf",
    source_name: "Laptop", offer_entry: "peer-7", ...overrides,
  });
}

function transfersPage(rows: Array<Record<string, unknown>> = []): TransfersPage {
  return { active: rows as never[], history: [], speed_test: {} };
}

/** The handlers the overlay registered for `sidecar:event`, so a case can
 *  deliver an event the host would forward.  More than one exists while a
 *  remote-file fetch is running: the overlay's list listener and the fetch's
 *  own watcher both receive the same event in the real window. */
let sidecarHandler: ((event: SidecarEvent) => void) | undefined;
let sidecarHandlers: Array<(event: SidecarEvent) => void> = [];
let quickPasteOpenHandler: (() => void) | undefined;
let sidecarStateHandler: ((state: { state: string; attempt?: number; error?: string }) => void) | undefined;

/** Deliver one forwarded sidecar event, the way the host does. */
async function emitEvent(name: string, data: Record<string, unknown>) {
  for (const handler of [...sidecarHandlers]) {
    handler({ type: "event", name, session_id: "s", data });
  }
  await flushPromises();
  await flushPromises();
}

function registerSidecarHandlers() {
  vi.mocked(bridge.onSidecarEvent).mockImplementation(async (handler) => {
    sidecarHandlers.push(handler);
    sidecarHandler = handler;
    return () => {
      sidecarHandlers = sidecarHandlers.filter(item => item !== handler);
      if (sidecarHandler === handler) sidecarHandler = sidecarHandlers[sidecarHandlers.length - 1];
    };
  });
  vi.mocked(bridge.onQuickPasteOpen).mockImplementation(async (handler) => {
    quickPasteOpenHandler = handler;
    return () => { quickPasteOpenHandler = undefined; };
  });
  vi.mocked(bridge.onSidecarState).mockImplementation(async (handler) => {
    sidecarStateHandler = handler;
    return () => { sidecarStateHandler = undefined; };
  });
}

function resetSidecarHandlerMocks() {
  vi.mocked(bridge.onSidecarEvent).mockReset();
  vi.mocked(bridge.onQuickPasteOpen).mockReset();
  vi.mocked(bridge.onSidecarState).mockReset();
  sidecarHandler = undefined;
  sidecarHandlers = [];
  quickPasteOpenHandler = undefined;
  sidecarStateHandler = undefined;
}

/** Mount the overlay and let its two startup reads land: settings, then rows. */
async function mountOverlay(
  items: HistoryItem[] = [hit()],
  settings: { language: string; auto_paste_enabled: boolean; appearance_mode?: string } = {
    language: "zh-CN", auto_paste_enabled: true,
  },
) {
  vi.mocked(bridge.quickPasteSettings).mockResolvedValue(settings);
  vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage(items));
  const wrapper = mount(QuickPaste);
  // Two awaits, one per read: `initialise` waits for the settings before it
  // asks for the rows, so a single flush would catch the list still empty.
  await flushPromises();
  await flushPromises();
  return wrapper;
}

/** The current keyboard cursor, as the row it is drawn on. */
function selectedIndex(wrapper: VueWrapper): number {
  return wrapper.findAll(".quick-paste-row")
    .findIndex(row => row.classes("quick-paste-row--selected"));
}

/** A keypress the way the window receives one — the overlay listens on
 *  `window`, not on the search box, so the pointer can have moved the focus. */
async function press(key: string, init: KeyboardEventInit = {}) {
  window.dispatchEvent(new KeyboardEvent("keydown", { key, ...init }));
  await flushPromises();
}

describe("quick paste overlay", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    setLocale("zh-CN");
    window.localStorage.clear();
    resetSidecarHandlerMocks();
    vi.mocked(bridge.quickPasteSetPinned).mockImplementation(async (pinned: boolean) => ({ pinned }));
    vi.mocked(bridge.quickPasteResize).mockImplementation(async (compact: boolean) => ({
      compact, width: compact ? 480 : 760, height: compact ? 340 : 520,
    }));
    vi.mocked(bridge.quickPasteChoose).mockResolvedValue({ ok: true });
    vi.mocked(bridge.quickPasteClose).mockResolvedValue({ ok: true });
    vi.mocked(bridge.preparePasteEntry).mockResolvedValue({ requested: true });
    vi.mocked(bridge.cancelPasteEntry).mockResolvedValue({ cancelled: 1 });
    vi.mocked(bridge.transfers).mockResolvedValue(transfersPage());
    vi.mocked(bridge.previewHistoryEntry).mockResolvedValue({
      kind: "files", image: "", width: 0, height: 0, files: [], total: 0,
    });
    registerSidecarHandlers();
  });

  afterEach(() => {
    vi.useRealTimers();
    window.localStorage.clear();
    vi.mocked(bridge.quickPasteSettings).mockReset();
    vi.mocked(bridge.quickPasteSetPinned).mockReset();
    vi.mocked(bridge.quickPasteResize).mockReset();
    vi.mocked(bridge.quickPasteList).mockReset();
    vi.mocked(bridge.quickPasteChoose).mockReset();
    vi.mocked(bridge.quickPasteChooseFavorite).mockReset();
    vi.mocked(bridge.quickPasteFavorites).mockReset();
    vi.mocked(bridge.quickPasteClose).mockReset();
    vi.mocked(bridge.preparePasteEntry).mockReset();
    vi.mocked(bridge.cancelPasteEntry).mockReset();
    vi.mocked(bridge.transfers).mockReset();
    resetSidecarHandlerMocks();
    vi.mocked(bridge.previewHistoryEntry).mockReset();
    setLocale("zh-CN");
    // The overlay writes the theme on the shared jsdom document, like the main
    // window does: a case that picked one must not paint the next case.
    delete document.documentElement.dataset.theme;
  });

  it("lists the newest clips on open and puts the cursor on the first one", async () => {
    // Opening the window is the query: the rows a reader wants are the ones at
    // the top of the history, and an empty search box asking for nothing would
    // open on an empty list.
    const wrapper = await mountOverlay([
      hit({ id: "a", preview: "第一条" }),
      hit({ id: "b", preview: "第二条" }),
    ]);
    try {
      expect(bridge.quickPasteList).toHaveBeenCalledWith("", "all", 50, "newest");
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(2);
      // The cursor starts on the first row and the list says so: Enter with
      // nothing pressed else is "take the newest clip".
      expect(selectedIndex(wrapper)).toBe(0);
      expect(wrapper.findAll(".quick-paste-row")[0].attributes("aria-selected")).toBe("true");
      expect(wrapper.get(".quick-paste-text").text()).toBe("第一条");
      // The second line names the kind, the source and the time, which is what
      // tells two clips with the same words apart.
      expect(wrapper.get(".quick-paste-meta").text()).toContain("文本");
      expect(wrapper.get(".quick-paste-meta").text()).toContain("Notes");
    } finally {
      wrapper.unmount();
    }
  });

  it("shows adjacent copies once and pastes the row that remains visible", async () => {
    const wrapper = await mountOverlay([
      hit({ id: "a", preview: "重复内容", content_key: "text:same" }),
      hit({ id: "b", preview: "重复内容", content_key: "text:same", timestamp: 2 }),
      hit({ id: "c", preview: "另一段内容", content_key: "text:other" }),
      hit({ id: "d", preview: "重复内容", content_key: "text:same", timestamp: 3 }),
    ]);
    try {
      expect(wrapper.findAll(".quick-paste-row").map(row => row.get(".quick-paste-text").text()))
        .toEqual(["重复内容", "另一段内容", "重复内容"]);
      await press("Enter");
      expect(bridge.quickPasteChoose).toHaveBeenCalledWith("a", false);
    } finally {
      wrapper.unmount();
    }
  });

  it("merges a duplicate across a page boundary without changing raw pagination", async () => {
    const first = [hit({ id: "a", preview: "重复内容", content_key: "text:same" })];
    vi.mocked(bridge.quickPasteList)
      .mockResolvedValueOnce(listPage(first, 3))
      .mockResolvedValueOnce(listPage([
        hit({ id: "b", preview: "重复内容", content_key: "text:same" }),
        hit({ id: "c", preview: "最后一条", content_key: "text:last" }),
      ], 3, 1));
    const wrapper = await mountOverlay(first);
    try {
      await wrapper.get(".quick-paste-more button").trigger("click");
      await flushPromises();
      expect(bridge.quickPasteList).toHaveBeenLastCalledWith("", "all", 50, "newest", 1);
      expect(wrapper.findAll(".quick-paste-row").map(row => row.get(".quick-paste-text").text()))
        .toEqual(["重复内容", "最后一条"]);
      expect(wrapper.find(".quick-paste-more").exists()).toBe(false);
    } finally {
      wrapper.unmount();
    }
  });

  it("appends the next history page, dedupes it, and stops at the total", async () => {
    const first = [hit({ id: "a", preview: "第一条" }), hit({ id: "b", preview: "第二条" })];
    vi.mocked(bridge.quickPasteList)
      .mockResolvedValueOnce(listPage(first, 4))
      .mockResolvedValueOnce(listPage([
        hit({ id: "b", preview: "第二条" }),
        hit({ id: "c", preview: "第三条" }),
        hit({ id: "d", preview: "第四条" }),
      ], 4, 2));
    const wrapper = await mountOverlay(first);
    try {
      expect(wrapper.get(".quick-paste-more button").text()).toBe(t("加载更多历史记录"));
      await wrapper.get(".quick-paste-more button").trigger("click");
      await flushPromises();
      expect(bridge.quickPasteList).toHaveBeenLastCalledWith("", "all", 50, "newest", 2);
      expect(wrapper.findAll(".quick-paste-row").map(row => row.get(".quick-paste-text").text()))
        .toEqual(["第一条", "第二条", "第三条", "第四条"]);
      expect(wrapper.find(".quick-paste-more").exists()).toBe(false);
    } finally {
      wrapper.unmount();
    }
  });

  it("loads more when the list reaches the bottom", async () => {
    vi.mocked(bridge.quickPasteList)
      .mockResolvedValueOnce(listPage([hit({ id: "a" })], 2))
      .mockResolvedValueOnce(listPage([hit({ id: "b" })], 2, 1));
    const wrapper = await mountOverlay([hit({ id: "a" })]);
    try {
      const list = wrapper.get(".quick-paste-list").element as HTMLElement;
      Object.defineProperty(list, "scrollHeight", { configurable: true, value: 400 });
      Object.defineProperty(list, "clientHeight", { configurable: true, value: 200 });
      list.scrollTop = 200;
      await wrapper.get(".quick-paste-list").trigger("scroll");
      await flushPromises();
      expect(bridge.quickPasteList).toHaveBeenLastCalledWith("", "all", 50, "newest", 1);
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(2);
    } finally {
      wrapper.unmount();
    }
  });

  it("ignores a load-more answer that belongs to an older search", async () => {
    vi.mocked(bridge.quickPasteList).mockResolvedValueOnce(listPage([hit({ id: "old" })], 3));
    const wrapper = await mountOverlay([hit({ id: "old" })]);
    try {
      let settle: (page: HistoryPage) => void = () => {};
      vi.mocked(bridge.quickPasteList).mockReturnValueOnce(new Promise<HistoryPage>(resolve => {
        settle = resolve;
      }));
      await wrapper.get(".quick-paste-more button").trigger("click");
      vi.mocked(bridge.quickPasteList).mockResolvedValueOnce(listPage([hit({ id: "fresh", preview: "新结果" })]));
      await wrapper.get('[aria-label="搜索剪贴板历史"]').setValue("新");
      await vi.advanceTimersByTimeAsync(130);
      await flushPromises();
      settle(listPage([hit({ id: "stale", preview: "旧结果" })], 3, 1));
      await flushPromises();
      expect(wrapper.findAll(".quick-paste-row").map(row => row.get(".quick-paste-text").text()))
        .toEqual(["新结果"]);
    } finally {
      wrapper.unmount();
    }
  });

  it("keeps loaded rows when loading more fails and retries the same page", async () => {
    vi.mocked(bridge.quickPasteList)
      .mockResolvedValueOnce(listPage([hit({ id: "a" })], 2))
      .mockRejectedValueOnce({ code: "RPC_FAILED", message: "连接已断开" })
      .mockResolvedValueOnce(listPage([hit({ id: "b" })], 2, 1));
    const wrapper = await mountOverlay([hit({ id: "a" })]);
    try {
      await wrapper.get(".quick-paste-more button").trigger("click");
      await flushPromises();
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(1);
      expect(wrapper.get(".quick-paste-more [role='alert']").text()).toBe("连接已断开");
      expect(wrapper.get(".quick-paste-more button").text()).toBe(t("重试"));
      await wrapper.get(".quick-paste-more button").trigger("click");
      await flushPromises();
      expect(bridge.quickPasteList).toHaveBeenLastCalledWith("", "all", 50, "newest", 1);
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(2);
      expect(wrapper.find(".quick-paste-more").exists()).toBe(false);
    } finally {
      wrapper.unmount();
    }
  });

  it("shows a picture on an image row, and asks only for image rows", async () => {
    // The sidecar downscales the picture for the history card already; the
    // palette asks for the same card, so a glance at the list is enough to
    // recognise a screenshot without pasting it first.
    const image = hit({ id: "img-1", content_type: "IMAGE_PNG", preview: "[Image]" });
    const text = hit({ id: "text-1", content_type: "TEXT", preview: "会议纪要" });
    vi.mocked(bridge.previewHistoryEntry).mockResolvedValue({
      kind: "image", image: "data:image/png;base64,AAAA", width: 800, height: 600,
      files: [], total: 0,
    });
    const wrapper = await mountOverlay([image, text]);
    try {
      await flushPromises();
      expect(bridge.previewHistoryEntry).toHaveBeenCalledWith("img-1");
      expect(bridge.previewHistoryEntry).not.toHaveBeenCalledWith("text-1");
      const thumb = wrapper.get(".quick-paste-glyph--image img");
      expect(thumb.attributes("src")).toBe("data:image/png;base64,AAAA");
      // The text row keeps the kind glyph: one preview read is one image, not
      // one per row.
      expect(wrapper.findAll(".quick-paste-glyph--image")).toHaveLength(1);
    } finally {
      wrapper.unmount();
    }
  });

  it("opens the enlarged picture when the pointer rests on an image row", async () => {
    // The history list has done this since the preview card existed; the
    // palette now says the same thing without giving up a list column.
    vi.mocked(bridge.previewHistoryEntry).mockResolvedValue({
      kind: "image", image: "data:image/png;base64,AAAA", width: 800, height: 600,
      files: [], total: 0,
    });
    const wrapper = await mountOverlay([
      hit({ id: "img-3", content_type: "IMAGE_PNG", preview: "[Image]" }),
      hit({ id: "text-3", content_type: "TEXT", preview: "会议纪要" }),
    ]);
    try {
      await flushPromises();
      const rows = wrapper.findAll(".quick-paste-row");
      // A real hover: the pointer moved onto the row (mouseenter + mousemove).
      await rows[0].trigger("mouseenter", { clientX: 120, clientY: 160 });
      await rows[0].trigger("mousemove", { clientX: 120, clientY: 160 });
      vi.advanceTimersByTime(200);
      await flushPromises();
      const card = wrapper.get(".quick-paste-preview");
      expect(card.get("img").attributes("src")).toBe("data:image/png;base64,AAAA");
      expect(card.text()).toContain("800 × 600");

      await rows[0].trigger("mouseleave");
      expect(wrapper.find(".quick-paste-preview").exists()).toBe(false);

      // A text row is not a picture; resting on it must not open the card.
      await rows[1].trigger("mouseenter", { clientX: 120, clientY: 200 });
      await rows[1].trigger("mousemove", { clientX: 120, clientY: 200 });
      vi.advanceTimersByTime(200);
      await flushPromises();
      expect(wrapper.find(".quick-paste-preview").exists()).toBe(false);

      // A stationary pointer is not a hover: rows scroll under it when the
      // keyboard cursor moves, and the mouseenter that fires then must not
      // hand the cursor to the row that slid under the resting mouse.
      await press("ArrowDown"); // cursor wraps back to row 0
      expect(rows[0].classes()).toContain("quick-paste-row--selected");
      await rows[1].trigger("mouseenter", { clientX: 120, clientY: 200 });
      vi.advanceTimersByTime(200);
      await flushPromises();
      expect(rows[0].classes()).toContain("quick-paste-row--selected");
      expect(rows[1].classes()).not.toContain("quick-paste-row--selected");
      expect(wrapper.find(".quick-paste-preview").exists()).toBe(false);
    } finally {
      wrapper.unmount();
    }
  });

  it("keeps the kind glyph when an image preview cannot be read", async () => {    vi.mocked(bridge.previewHistoryEntry).mockRejectedValue(new Error("no preview"));
    const wrapper = await mountOverlay([hit({ id: "img-2", content_type: "IMAGE_PNG", preview: "[Image]" })]);
    try {
      await flushPromises();
      expect(wrapper.find(".quick-paste-glyph--image").exists()).toBe(false);
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(1);
      expect(bridge.previewHistoryEntry).toHaveBeenCalledTimes(1);
    } finally {
      wrapper.unmount();
    }
  });

  it("switches to the 收藏 library and pastes a favourite from it", async () => {
    vi.mocked(bridge.quickPasteFavorites).mockResolvedValue({
      items: [{
        id: "f1", title: "常用地址", preview: "北京市朝阳区…", group: "工作",
        position: 0, created: 1, updated: 2,
      }],
      total: 1, offset: 0, groups: ["工作"], session_id: "s", seq: 0,
    } as any);
    const wrapper = await mountOverlay([hit()]);
    try {
      const favoriteChip = wrapper.findAll("button")
        .find(node => (node.text() || "").includes("收藏"))!;
      await favoriteChip.trigger("click");
      await flushPromises();
      expect(bridge.quickPasteFavorites).toHaveBeenCalledWith("", 50);
      expect(wrapper.get(".quick-paste-text").text()).toBe("常用地址");
      // The filter controls do not vanish in 收藏 mode: the library is still
      // narrowed by type, time and order on this side; only the source-device
      // select has nothing to mean there.
      expect(wrapper.find(".quick-paste-kinds").exists()).toBe(true);
      expect(wrapper.find(".quick-paste-filters").exists()).toBe(true);
      expect(wrapper.find(".quick-paste-device").exists()).toBe(false);
      expect(wrapper.text()).toContain(t("收藏按保存时间筛选"));

      await press("Enter");
      expect(bridge.quickPasteChooseFavorite).toHaveBeenCalledWith("f1");
      expect(bridge.quickPasteChoose).not.toHaveBeenCalled();
    } finally {
      wrapper.unmount();
    }
  });

  it("keeps a device option after a page that no longer contains it", async () => {
    const webRow = hit({ id: "w1", source_device: "web", source_name: "Web" });
    const wrapper = await mountOverlay([webRow]);
    try {
      expect(wrapper.findAll("option").map(node => node.text())).toContain("Web");
      // A later page has no Web row, but the filter must not forget the device
      // the reader may still want to narrow to.
      vi.mocked(bridge.quickPasteList).mockResolvedValueOnce(listPage([hit({ id: "h2" })]));
      await wrapper.get('[aria-label="搜索剪贴板历史"]').setValue("会议");
      await vi.advanceTimersByTimeAsync(150);
      await flushPromises();
      expect(wrapper.findAll("option").map(node => node.text())).toContain("Web");
    } finally {
      wrapper.unmount();
    }
  });

  it("waits 120 ms after a keystroke before it searches", async () => {
    const wrapper = await mountOverlay();
    try {
      await wrapper.get('[aria-label="搜索剪贴板历史"]').setValue("会议");
      // The word is not one query per letter: the box waits for the typing to
      // stop, and the overlay waits less than the shell's pages because this
      // window is opened mid-gesture and closed by the same Return.
      expect(bridge.quickPasteList).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(100);
      expect(bridge.quickPasteList).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(30);
      await flushPromises();
      expect(bridge.quickPasteList).toHaveBeenLastCalledWith("会议", "all", 50, "newest");
    } finally {
      wrapper.unmount();
    }
  });

  it("searches at once when a kind chip is picked, with the chip's own id", async () => {
    const wrapper = await mountOverlay();
    try {
      await wrapper.findAll(".quick-paste-chip")[2].trigger("click");
      await flushPromises();
      // A chip is a decision rather than typing, so it has no pause to wait
      // out — and the id is the history page's own vocabulary.
      expect(bridge.quickPasteList).toHaveBeenLastCalledWith("", "image", 50, "newest");
      expect(wrapper.findAll(".quick-paste-chip")[2].attributes("aria-pressed")).toBe("true");
    } finally {
      wrapper.unmount();
    }
  });

  it("moves the cursor with the arrow keys, wrapping at both ends, and scrolls it into view", async () => {
    // jsdom has no layout, so `scrollIntoView` does not exist on its elements:
    // the stub is what a case can observe, and the browser the window really
    // runs in is what the call is for.
    const scrollIntoView = vi.fn();
    (HTMLElement.prototype as any).scrollIntoView = scrollIntoView;
    const wrapper = await mountOverlay([
      hit({ id: "a" }), hit({ id: "b" }), hit({ id: "c" }),
    ]);
    try {
      await press("ArrowDown");
      expect(selectedIndex(wrapper)).toBe(1);
      // The row the cursor moved to is brought into the visible part of the
      // list — a keyboard that moves a selection nobody can see is not a key
      // that works.
      expect(scrollIntoView).toHaveBeenCalled();
      await press("ArrowDown");
      await press("ArrowDown");
      // Past the last row is the first one, like every other list in the window.
      expect(selectedIndex(wrapper)).toBe(0);
      await press("ArrowUp");
      expect(selectedIndex(wrapper)).toBe(2);
    } finally {
      wrapper.unmount();
      delete (HTMLElement.prototype as any).scrollIntoView;
    }
  });

  it("pastes the selected row on Enter, and the words only on Shift+Enter", async () => {
    const wrapper = await mountOverlay([hit({ id: "a" }), hit({ id: "b" })]);
    try {
      await press("ArrowDown");
      await press("Enter");
      expect(bridge.quickPasteChoose).toHaveBeenLastCalledWith("b", false);
      // Shift+Enter is the same row's text form: a clip that also carries
      // formatting arrives as markup in a terminal, and this is the flag the
      // history page's own plain copy sends.
      await press("Enter", { shiftKey: true });
      expect(bridge.quickPasteChoose).toHaveBeenLastCalledWith("b", true);
      // The host hides the window on success; the overlay asks it for nothing.
      expect(bridge.quickPasteClose).not.toHaveBeenCalled();
    } finally {
      wrapper.unmount();
    }
  });

  it("pastes the row a click lands on, after one double-click interval", async () => {
    const wrapper = await mountOverlay([hit({ id: "a" }), hit({ id: "b" })]);
    try {
      // A click is a choice; the short delay is what keeps a reader's habitual
      // double click from pasting twice (or clicking the app behind once the
      // overlay closes).  Both gestures end as one paste.
      await wrapper.findAll(".quick-paste-row")[1].trigger("click");
      await wrapper.findAll(".quick-paste-row")[1].trigger("click");
      vi.advanceTimersByTime(200);
      await flushPromises();
      expect(bridge.quickPasteChoose).toHaveBeenCalledTimes(1);
      expect(bridge.quickPasteChoose).toHaveBeenLastCalledWith("b", false);
    } finally {
      wrapper.unmount();
    }
  });

  it("drops a pending click when the list changes under it", async () => {
    const wrapper = await mountOverlay([hit({ id: "a" }), hit({ id: "b" })]);
    try {
      await wrapper.findAll(".quick-paste-row")[1].trigger("click");
      // A filter chip re-reads the list inside the double-click pause.  The
      // row that slid into the clicked slot is not the row the reader chose,
      // and pasting it would paste a clip nobody asked for.
      vi.mocked(bridge.quickPasteList)
        .mockResolvedValue(listPage([hit({ id: "x" }), hit({ id: "y" })]));
      await wrapper.findAll(".quick-paste-chip")[2].trigger("click");
      await flushPromises();
      vi.advanceTimersByTime(200);
      await flushPromises();
      expect(bridge.quickPasteChoose).not.toHaveBeenCalled();
    } finally {
      wrapper.unmount();
    }
  });

  it("ignores Enter and the arrows an IME is still using", async () => {
    const wrapper = await mountOverlay();
    try {
      // Confirming a candidate with Enter is not a request to paste the row
      // under the cursor mid-composition.
      await press("Enter", { isComposing: true });
      await press("ArrowDown", { isComposing: true });
      expect(bridge.quickPasteChoose).not.toHaveBeenCalled();
      expect(selectedIndex(wrapper)).toBe(0);
    } finally {
      wrapper.unmount();
    }
  });

  it("takes one pick at a time, and hides when the focus leaves even mid-pick", async () => {
    const wrapper = await mountOverlay();
    try {
      let settle: (result: { ok: boolean }) => void = () => {};
      vi.mocked(bridge.quickPasteChoose).mockReturnValue(
        new Promise<{ ok: boolean }>(resolve => { settle = resolve; }));
      await press("Enter");
      await press("Enter");
      await press("Enter", { shiftKey: true });
      expect(bridge.quickPasteChoose).toHaveBeenCalledTimes(1);
      // The overlay hides on every blur now, the pick in flight included: the
      // reader looking away is the reader dismissing it, and a window that
      // "关不掉" while it waits for the host was the reported bug.
      window.dispatchEvent(new Event("blur"));
      await flushPromises();
      expect(bridge.quickPasteClose).toHaveBeenCalledOnce();
      settle({ ok: true });
      await flushPromises();
    } finally {
      wrapper.unmount();
    }
  });

  it("closes on Escape", async () => {
    const wrapper = await mountOverlay();
    try {
      await press("Escape");
      expect(bridge.quickPasteClose).toHaveBeenCalledOnce();
    } finally {
      wrapper.unmount();
    }
  });

  it("closes when the focus leaves the overlay", async () => {
    const wrapper = await mountOverlay();
    try {
      window.dispatchEvent(new Event("blur"));
      await flushPromises();
      expect(bridge.quickPasteClose).toHaveBeenCalledOnce();
    } finally {
      wrapper.unmount();
    }
  });

  it("starts a fresh search when the host shows the window again", async () => {
    // The host creates the window once and hides/shows it for every press, so
    // the page outlives each opening: without a reset the second press would
    // open on the last query and the last list, and the clip just copied would
    // not be on screen.
    const wrapper = await mountOverlay([hit({ id: "a" }), hit({ id: "b" })]);
    try {
      await wrapper.get('[aria-label="搜索剪贴板历史"]').setValue("会议");
      await vi.advanceTimersByTimeAsync(130);
      await wrapper.findAll(".quick-paste-chip")[2].trigger("click");
      await flushPromises();
      expect((wrapper.get('[aria-label="搜索剪贴板历史"]').element as HTMLInputElement).value)
        .toBe("会议");
      window.dispatchEvent(new Event("focus"));
      await flushPromises();
      await flushPromises();
      expect((wrapper.get('[aria-label="搜索剪贴板历史"]').element as HTMLInputElement).value).toBe("");
      expect(bridge.quickPasteList).toHaveBeenLastCalledWith("", "all", 50, "newest");
      expect(wrapper.findAll(".quick-paste-chip")[0].attributes("aria-pressed")).toBe("true");
    } finally {
      wrapper.unmount();
    }
  });

  it("does not reset out from under the failure the host re-showed the window for", async () => {
    vi.mocked(bridge.quickPasteChoose).mockResolvedValue({
      ok: false, copied: true, code: "PASTE_FAILED", message: "系统拒绝了粘贴",
    });
    const wrapper = await mountOverlay();
    try {
      await press("Enter");
      expect(wrapper.get('[role="alert"]').text()).toBe("系统拒绝了粘贴");
      // The focus the host gives back to show that sentence is not a new press;
      // a reset here would take away the only thing the window was re-shown for.
      const reads = vi.mocked(bridge.quickPasteList).mock.calls.length;
      window.dispatchEvent(new Event("focus"));
      await flushPromises();
      expect(wrapper.get('[role="alert"]').text()).toBe("系统拒绝了粘贴");
      expect(vi.mocked(bridge.quickPasteList).mock.calls.length).toBe(reads);
    } finally {
      wrapper.unmount();
    }
  });

  it("keeps the rows and says why when the paste half is refused", async () => {
    // `{ok: false, copied: true}` is not "nothing happened": the clipboard holds
    // the clip, and the host re-shows the window so the sentence can be read
    // and the row tried again.
    vi.mocked(bridge.quickPasteChoose).mockResolvedValue({
      ok: false, copied: true, code: "PASTE_FAILED", message: "系统拒绝了粘贴",
    });
    const wrapper = await mountOverlay();
    try {
      await press("Enter");
      expect(wrapper.get('[role="alert"]').text()).toBe("系统拒绝了粘贴");
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(1);
    } finally {
      wrapper.unmount();
    }
  });

  it("says a read failed instead of showing rows a word no longer matches", async () => {
    vi.mocked(bridge.quickPasteSettings).mockResolvedValue({
      language: "zh-CN", auto_paste_enabled: true,
    });
    vi.mocked(bridge.quickPasteList).mockRejectedValue({
      code: "RPC_FAILED", message: "连接已断开",
    });
    const wrapper = mount(QuickPaste);
    try {
      await flushPromises();
      await flushPromises();
      expect(wrapper.get(".quick-paste-empty-title").text()).toBe(t("读取剪贴板历史失败"));
      expect(wrapper.get(".quick-paste-error").text()).toBe("连接已断开");
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(0);
      // The failure keeps a retry: the list is the whole window, and the only
      // thing that can fix a failed read is another read.
      vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage([hit()]));
      await wrapper.findAll("button").find(node => node.text() === t("重试"))!.trigger("click");
      await flushPromises();
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(1);
    } finally {
      wrapper.unmount();
    }
  });

  it("names an empty history, an empty filter and a missing word differently", async () => {
    const wrapper = await mountOverlay([]);
    try {
      expect(wrapper.get(".quick-paste-empty-title").text()).toBe(t("还没有可粘贴的记录"));
      // A word that found nothing is not an empty history: the hint says which
      // one it is, because the fix is different.
      await wrapper.get('[aria-label="搜索剪贴板历史"]').setValue("会议");
      await vi.advanceTimersByTimeAsync(130);
      await flushPromises();
      expect(wrapper.get(".quick-paste-empty-title").text()).toBe("没有找到“会议”");
      await wrapper.get('[aria-label="搜索剪贴板历史"]').setValue("");
      await vi.advanceTimersByTimeAsync(130);
      await wrapper.findAll(".quick-paste-chip")[2].trigger("click");
      await flushPromises();
      expect(wrapper.get(".quick-paste-empty-title").text()).toBe(t("还没有{type}", { type: t("图片") }));
    } finally {
      wrapper.unmount();
    }
  });

  /* ── Order and the two client-side filters (1.2.4) ───────────────────── */

  it("asks the host for the order it shows, instead of reversing the page", async () => {
    const wrapper = await mountOverlay();
    try {
      const sortChip = wrapper.get(".quick-paste-sort");
      expect(sortChip.text()).toContain(t("最新优先"));
      await sortChip.trigger("click");
      await flushPromises();
      // "oldest" is a different read: the oldest rows of the history are what
      // the choice is for, and they are not the tail of the first page.
      expect(bridge.quickPasteList).toHaveBeenLastCalledWith("", "all", 50, "oldest");
      expect(wrapper.get(".quick-paste-sort").text()).toContain(t("最旧优先"));
      await wrapper.get(".quick-paste-sort").trigger("click");
      await flushPromises();
      expect(bridge.quickPasteList).toHaveBeenLastCalledWith("", "all", 50, "newest");
    } finally {
      wrapper.unmount();
    }
  });

  it("narrows the panel by time on this side, asking for a wider page first", async () => {
    const now = Date.now();
    const wrapper = await mountOverlay([
      hit({ id: "today", preview: "今天复制的", timestamp: now / 1000 - 60 }),
      hit({ id: "old", preview: "很久以前", timestamp: now / 1000 - 3 * 24 * 3600 }),
    ]);
    try {
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(2);
      // 今天 is a calendar question, and the filter is client-side: the first
      // page it narrows is widened so it is more likely to contain the answer.
      // 100 is the host's own cap.
      await wrapper.findAll(".quick-paste-time").find(node => node.text() === t("今天"))!.trigger("click");
      await flushPromises();
      await flushPromises();
      expect(bridge.quickPasteList).toHaveBeenLastCalledWith("", "all", 100, "newest");
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(1);
      expect(wrapper.get(".quick-paste-row").text()).toContain("今天复制的");
    } finally {
      wrapper.unmount();
    }
  });

  it("narrows by source device, offering the devices the page contains", async () => {
    const wrapper = await mountOverlay([
      hit({ id: "local", preview: "本机的", source_device: "", source_name: "" }),
      hit({ id: "laptop", preview: "笔记本的", source_device: "peer-1", source_name: "Laptop" }),
      hit({ id: "studio", preview: "工作站的", source_device: "peer-2", source_name: "Studio" }),
    ]);
    try {
      const options = wrapper.findAll(".quick-paste-device option").map(node => node.text());
      // The local option exists because a local row does; each device is named
      // by its source_name rather than by its id.
      expect(options).toEqual([t("全部设备"), t("本机"), "Laptop", "Studio"]);
      await wrapper.get(".quick-paste-device").setValue("peer-1");
      await flushPromises();
      await flushPromises();
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(1);
      expect(wrapper.get(".quick-paste-row").text()).toContain("笔记本的");
    } finally {
      wrapper.unmount();
    }
  });

  it("offers more history when a filter empties only the loaded rows", async () => {
    const timestamp = Date.now() / 1000 - 30 * 24 * 3600;
    const first = Array.from({ length: 50 }, (_, index) => hit({
      id: `old-${index}`, preview: `上个月的 ${index}`, timestamp,
    }));
    vi.mocked(bridge.quickPasteList).mockResolvedValueOnce(listPage(first, 51));
    const wrapper = await mountOverlay(first);
    try {
      vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage(first, 51));
      await wrapper.findAll(".quick-paste-time").find(node => node.text() === t("今天"))!.trigger("click");
      await flushPromises();
      await flushPromises();
      expect(wrapper.find(".quick-paste-empty").exists()).toBe(false);
      expect(wrapper.get(".quick-paste-more button").text()).toBe(t("加载更多历史记录"));
    } finally {
      wrapper.unmount();
    }
  });

  it("says the filters are what emptied the list", async () => {
    const wrapper = await mountOverlay([
      hit({ id: "old", preview: "上个月的", timestamp: Date.now() / 1000 - 30 * 24 * 3600 }),
    ]);
    try {
      await wrapper.findAll(".quick-paste-time").find(node => node.text() === t("今天"))!.trigger("click");
      await flushPromises();
      await flushPromises();
      // "还没有可粘贴的记录" would be false — there is one, it is just older —
      // and a hint that only named the keyword would leave the time chip unseen.
      expect(wrapper.get(".quick-paste-empty-title").text()).toBe(t("没有符合当前筛选条件的记录"));
      expect(wrapper.get(".quick-paste-empty").text()).toContain(t("换个关键词或筛选条件试试。"));
    } finally {
      wrapper.unmount();
    }
  });

  it("takes its language from the host before it paints", async () => {
    const wrapper = await mountOverlay([hit()], { language: "en", auto_paste_enabled: true });
    try {
      // The overlay's document has no `App.vue` to have set a locale, so the
      // language arrives from `quick_paste_settings` — and it arrives before
      // the first search, so nothing flashes in the wrong language.
      expect(bridge.quickPasteSettings).toHaveBeenCalledOnce();
      expect(wrapper.get('input[type="search"]').attributes("placeholder"))
        .toBe("Search clipboard history…");
      expect(wrapper.get(".quick-paste-footer").text()).toContain("Enter: paste");
    } finally {
      wrapper.unmount();
      setLocale("zh-CN");
    }
  });

  it("paints in the theme the host stored, and falls back to system for one it does not know", async () => {
    // The overlay is a second document: it does not inherit the main window's
    // `data-theme`, so a reader on 午夜 would have got a light overlay until the
    // host started sending the choice through `quick_paste_settings`.
    const themed = await mountOverlay([hit()], {
      language: "zh-CN", auto_paste_enabled: true, appearance_mode: "midnight",
    });
    try {
      expect(document.documentElement.dataset.theme).toBe("midnight");
    } finally {
      themed.unmount();
    }
    // A value from a newer build is not a theme this stylesheet has: it reads
    // as `system` rather than leaving the document with no tokens at all.
    const unknown = await mountOverlay([hit()], {
      language: "zh-CN", auto_paste_enabled: true, appearance_mode: "neon",
    });
    try {
      expect(document.documentElement.dataset.theme).toBe("system");
    } finally {
      unknown.unmount();
    }
    // A host older than the field sends no theme; the OS preference is what
    // such a build could have shown anyway.
    const legacy = await mountOverlay([hit()], { language: "zh-CN", auto_paste_enabled: true });
    try {
      expect(document.documentElement.dataset.theme).toBe("system");
    } finally {
      legacy.unmount();
    }
  });

  it("re-reads a pinned panel in place when history.changed arrives", async () => {
    // The reported bug: the host reuses this window and a pinned panel never
    // refocused/reset, so a clip copied after pinning was not listed until the
    // reader closed and reopened the panel.  history.changed was forwarded but
    // nobody listened to it.
    const wrapper = await mountOverlay([hit({ id: "old", preview: "旧内容" })]);
    try {
      await wrapper.get('[aria-label="固定面板（点击其他位置不关闭）"]').trigger("click");
      await flushPromises();
      expect(bridge.quickPasteSetPinned).toHaveBeenCalledWith(true);
      vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage([
        hit({ id: "fresh", preview: "刚复制的内容" }),
        hit({ id: "old", preview: "旧内容" }),
      ]));
      await emitEvent("history.changed", { id: "fresh" });
      // Coalesced: not one read per event, and not read before the short delay.
      expect(bridge.quickPasteList).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(150);
      await flushPromises();
      await flushPromises();
      expect(bridge.quickPasteList).toHaveBeenCalledTimes(2);
      expect(bridge.quickPasteList).toHaveBeenLastCalledWith("", "all", 50, "newest");
      expect(wrapper.text()).toContain("刚复制的内容");
      // Refreshing in place does not unpin or reset the panel.
      expect(wrapper.get('[aria-label="取消固定面板"]')).toBeTruthy();
    } finally {
      wrapper.unmount();
    }
  });

  it("keeps the query, highlighted row and paste error across an event refresh", async () => {
    const wrapper = await mountOverlay([
      hit({ id: "a", preview: "第一条" }),
      hit({ id: "b", preview: "第二条" }),
      hit({ id: "c", preview: "第三条" }),
    ]);
    try {
      await wrapper.get('[aria-label="搜索剪贴板历史"]').setValue("会议");
      await vi.advanceTimersByTimeAsync(130);
      await flushPromises();
      await press("ArrowDown");
      expect(selectedIndex(wrapper)).toBe(1);
      // A paste failure is the news the reader is looking at; a history update
      // arriving at the same moment must not wipe it.
      vi.mocked(bridge.quickPasteChoose).mockResolvedValue({
        ok: false, copied: true, code: "PASTE_FAILED", message: "系统拒绝了粘贴",
      });
      await press("Enter");
      expect(wrapper.get('[role="alert"]').text()).toBe("系统拒绝了粘贴");
      const reads = vi.mocked(bridge.quickPasteList).mock.calls.length;
      vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage([
        hit({ id: "new", preview: "新的一条" }),
        hit({ id: "b", preview: "第二条" }),
      ]));
      await emitEvent("history.changed", {});
      await vi.advanceTimersByTimeAsync(150);
      await flushPromises();
      await flushPromises();
      expect(vi.mocked(bridge.quickPasteList).mock.calls.length).toBe(reads + 1);
      expect(bridge.quickPasteList).toHaveBeenLastCalledWith("会议", "all", 50, "newest");
      expect((wrapper.get('[aria-label="搜索剪贴板历史"]').element as HTMLInputElement).value).toBe("会议");
      expect(wrapper.get('[role="alert"]').text()).toBe("系统拒绝了粘贴");
      // "b" is still the highlighted clip, now at row 1 after the new row.
      expect(selectedIndex(wrapper)).toBe(1);
      expect(wrapper.findAll(".quick-paste-row")[1].text()).toContain("第二条");
    } finally {
      wrapper.unmount();
    }
  });

  it("coalesces a burst of history events and ignores unrelated ones", async () => {
    const wrapper = await mountOverlay([hit()]);
    try {
      vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage([hit({ id: "n", preview: "新的" })]));
      await emitEvent("history.changed", {});
      await emitEvent("history.changed", { id: "again" });
      await emitEvent("favorites.changed", {});
      await emitEvent("device.connected", { name: "X" });
      await vi.advanceTimersByTimeAsync(150);
      await flushPromises();
      await flushPromises();
      // Initial read + one coalesced read; favorites/device events in history
      // mode did not cause extra history reads.
      expect(bridge.quickPasteList).toHaveBeenCalledTimes(2);
      expect(bridge.quickPasteFavorites).not.toHaveBeenCalled();
    } finally {
      wrapper.unmount();
    }
  });

  it("re-reads the favorites library when favorites.changed arrives, not on history events", async () => {
    const favorite = (id: string, title: string) => ({
      id, title, preview: title, group: "工作", position: 0, created: 1, updated: 2,
    });
    vi.mocked(bridge.quickPasteFavorites).mockResolvedValue({
      items: [favorite("f1", "旧收藏")], total: 1, offset: 0, groups: ["工作"], session_id: "s", seq: 0,
    } as any);
    const wrapper = await mountOverlay([hit()]);
    try {
      const favoriteChip = wrapper.findAll("button").find(node => (node.text() || "").includes("收藏"))!;
      await favoriteChip.trigger("click");
      await flushPromises();
      expect(wrapper.get(".quick-paste-text").text()).toBe("旧收藏");
      vi.mocked(bridge.quickPasteFavorites).mockResolvedValue({
        items: [favorite("f2", "新收藏"), favorite("f1", "旧收藏")], total: 2, offset: 0,
        groups: ["工作"], session_id: "s", seq: 0,
      } as any);
      await emitEvent("history.changed", {});
      await vi.advanceTimersByTimeAsync(150);
      await flushPromises();
      expect(bridge.quickPasteFavorites).toHaveBeenCalledTimes(1);
      await emitEvent("favorites.changed", {});
      await vi.advanceTimersByTimeAsync(150);
      await flushPromises();
      await flushPromises();
      expect(bridge.quickPasteFavorites).toHaveBeenCalledTimes(2);
      expect(wrapper.text()).toContain("新收藏");
    } finally {
      wrapper.unmount();
    }
  });

  it("drops cached device choices and previews after data.changed", async () => {
    const wrapper = await mountOverlay([
      hit({ id: "l1", source_device: "laptop", source_name: "Laptop", preview: "旧电脑的剪贴" }),
    ]);
    try {
      expect(wrapper.findAll("option").map(node => node.text())).toContain("Laptop");
      vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage([
        hit({ id: "n1", preview: "恢复后的内容" }),
      ]));
      await emitEvent("data.changed", { restored: true });
      await vi.advanceTimersByTimeAsync(150);
      await flushPromises();
      await flushPromises();
      expect(wrapper.text()).toContain("恢复后的内容");
      expect(wrapper.findAll("option").map(node => node.text())).not.toContain("Laptop");
    } finally {
      wrapper.unmount();
    }
  });

  it("re-reads settings and the list when a restarted sidecar sends resync", async () => {
    const wrapper = await mountOverlay([hit()], { language: "zh-CN", auto_paste_enabled: true });
    try {
      expect(wrapper.get('input[type="search"]').attributes("placeholder")).toBe("搜索剪贴板历史…");
      vi.mocked(bridge.quickPasteSettings).mockResolvedValue({
        language: "en", auto_paste_enabled: true, appearance_mode: "midnight",
      } as any);
      vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage([hit({ id: "after", preview: "After restart" })]));
      sidecarHandler?.({ type: "resync", session_id: "fresh" });
      await flushPromises();
      await vi.advanceTimersByTimeAsync(150);
      await flushPromises();
      await flushPromises();
      expect(bridge.quickPasteSettings).toHaveBeenCalledTimes(2);
      expect(wrapper.get('input[type="search"]').attributes("placeholder")).toBe("Search clipboard history…");
      expect(document.documentElement.dataset.theme).toBe("midnight");
      expect(wrapper.text()).toContain("After restart");
      expect(bridge.quickPasteList).toHaveBeenLastCalledWith("", "all", 50, "newest");
    } finally {
      wrapper.unmount();
    }
  });

  it("re-reads a pinned panel on focus as a fallback for a missed event", async () => {
    const wrapper = await mountOverlay([hit({ id: "old", preview: "旧内容" })]);
    try {
      await wrapper.get('[aria-label="固定面板（点击其他位置不关闭）"]').trigger("click");
      await flushPromises();
      await wrapper.get('[aria-label="搜索剪贴板历史"]').setValue("会议");
      await vi.advanceTimersByTimeAsync(130);
      await flushPromises();
      vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage([
        hit({ id: "new", preview: "失去事件时的新内容" }),
      ]));
      window.dispatchEvent(new Event("focus"));
      await vi.advanceTimersByTimeAsync(150);
      await flushPromises();
      await flushPromises();
      expect(wrapper.text()).toContain("失去事件时的新内容");
      // In-place: the query survives and the panel stays pinned.
      expect((wrapper.get('[aria-label="搜索剪贴板历史"]').element as HTMLInputElement).value).toBe("会议");
      expect(wrapper.get('[aria-label="取消固定面板"]')).toBeTruthy();
    } finally {
      wrapper.unmount();
    }
  });

  it("resets a pinned panel when the host signals a new opening", async () => {
    // A pinned panel already has focus, so a second shortcut press produces no
    // DOM focus event.  The host's open signal is what distinguishes "new
    // opening" (reset query, unpin, re-read) from "clicked back into the pin".
    const wrapper = await mountOverlay([hit({ id: "a", preview: "第一次打开" })]);
    try {
      await wrapper.get('[aria-label="固定面板（点击其他位置不关闭）"]').trigger("click");
      await flushPromises();
      await wrapper.get('[aria-label="搜索剪贴板历史"]').setValue("会议");
      await vi.advanceTimersByTimeAsync(130);
      await flushPromises();
      expect(wrapper.get('[aria-label="取消固定面板"]')).toBeTruthy();
      vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage([
        hit({ id: "fresh", preview: "新打开的内容" }),
      ]));
      quickPasteOpenHandler?.();
      await flushPromises();
      await flushPromises();
      await flushPromises();
      await flushPromises();
      expect((wrapper.get('[aria-label="搜索剪贴板历史"]').element as HTMLInputElement).value).toBe("");
      expect(wrapper.get('[aria-label="固定面板（点击其他位置不关闭）"]')).toBeTruthy();
      expect(wrapper.text()).toContain("新打开的内容");
      expect(bridge.quickPasteList).toHaveBeenLastCalledWith("", "all", 50, "newest");
    } finally {
      wrapper.unmount();
    }
  });

  it("re-reads when the sidecar is ready again, without a resync frame", async () => {
    // Ordinary restarts do not emit resync (that only fills a journal gap);
    // sidecar:state ready is the reliable signal a pinned overlay listens to.
    const wrapper = await mountOverlay([hit({ id: "old", preview: "重启前的内容" })]);
    try {
      sidecarStateHandler?.({ state: "restarting", attempt: 2 });
      await flushPromises();
      expect(wrapper.text()).toContain("重新启动");
      // The last good rows stay on screen while the sidecar restarts.
      expect(wrapper.text()).toContain("重启前的内容");
      vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage([
        hit({ id: "new", preview: "重启后的内容" }),
      ]));
      sidecarStateHandler?.({ state: "ready" });
      await flushPromises();
      await vi.advanceTimersByTimeAsync(150);
      await flushPromises();
      await flushPromises();
      expect(wrapper.text()).toContain("重启后的内容");
      expect(wrapper.find("[data-refresh-error]").exists()).toBe(false);
    } finally {
      wrapper.unmount();
    }
  });

  it("keeps loaded pages, the selected row and the scroll anchor across an event refresh", async () => {
    const wrapper = await mountOverlay([hit({ id: "a", preview: "A" }), hit({ id: "b", preview: "B" })]);
    try {
      vi.mocked(bridge.quickPasteList).mockImplementation(async (_query, _kind, _limit, _sort, offset = 0) => (
        offset === 0
          ? listPage([hit({ id: "a", preview: "A" }), hit({ id: "b", preview: "B" })], 3, 0)
          : listPage([hit({ id: "c", preview: "C" })], 3, 2)
      ));
      await wrapper.get('[aria-label="搜索剪贴板历史"]').setValue("分页");
      await vi.advanceTimersByTimeAsync(130);
      await flushPromises();
      await wrapper.get(".quick-paste-more button").trigger("click");
      await flushPromises();
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(3);
      // Simulate a scrolled list anchored on the third row ("C").
      const list = wrapper.get("#quick-paste-list").element as HTMLElement;
      const children = Array.from(list.children) as HTMLElement[];
      children.forEach((element, index) => {
        Object.defineProperty(element, "offsetTop", { configurable: true, value: index * 40 });
        Object.defineProperty(element, "offsetHeight", { configurable: true, value: 40 });
      });
      list.scrollTop = 90;
      await press("ArrowDown");
      await press("ArrowDown");
      expect(selectedIndex(wrapper)).toBe(2);
      // A new clip arrives above; the reload must still read the second page
      // (to keep "C" on screen) and keep the rows, selection and scroll.
      vi.mocked(bridge.quickPasteList).mockImplementation(async (_query, _kind, _limit, _sort, offset = 0) => (
        offset === 0
          ? listPage([
            hit({ id: "new", preview: "新到的" }),
            hit({ id: "a", preview: "A" }),
            hit({ id: "b", preview: "B" }),
          ], 4, 0)
          : listPage([hit({ id: "c", preview: "C" })], 4, 3)
      ));
      await emitEvent("history.changed", {});
      await vi.advanceTimersByTimeAsync(150);
      await flushPromises();
      await flushPromises();
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(4);
      expect(wrapper.text()).toContain("新到的");
      expect(selectedIndex(wrapper)).toBe(3);
      expect(wrapper.findAll(".quick-paste-row")[3].text()).toContain("C");
      // The last call is the continuation page (offset 3), not a collapsed page 1.
      expect(bridge.quickPasteList).toHaveBeenLastCalledWith("分页", "all", 50, "newest", 3);
      expect(list.scrollTop).toBeGreaterThan(0);
    } finally {
      wrapper.unmount();
    }
  });

  it("keeps the rows and offers retry when a background refresh fails", async () => {
    const wrapper = await mountOverlay([hit({ id: "old", preview: "仍然可用" })]);
    try {
      vi.mocked(bridge.quickPasteList).mockRejectedValueOnce(new Error("连接已断开"));
      await emitEvent("history.changed", {});
      await vi.advanceTimersByTimeAsync(150);
      await flushPromises();
      await flushPromises();
      // No full-page error: the last good row stays.
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(1);
      expect(wrapper.find(".quick-paste-empty--error").exists()).toBe(false);
      expect(wrapper.get("[data-refresh-error]").text()).toContain("连接已断开");
      expect(wrapper.text()).toContain("仍然可用");
      vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage([hit({ id: "new", preview: "恢复了" })]));
      await wrapper.get("[data-refresh-error] button").trigger("click");
      await vi.advanceTimersByTimeAsync(150);
      await flushPromises();
      await flushPromises();
      expect(wrapper.text()).toContain("恢复了");
      expect(wrapper.find("[data-refresh-error]").exists()).toBe(false);
    } finally {
      wrapper.unmount();
    }
  });

  it("shows and selects the newest row when a refresh lands while the list is at the top", async () => {
    const wrapper = await mountOverlay([
      hit({ id: "a", preview: "A" }),
      hit({ id: "b", preview: "B" }),
    ]);
    try {
      const list = wrapper.get("#quick-paste-list").element as HTMLElement;
      const children = Array.from(list.children) as HTMLElement[];
      children.forEach((element, index) => {
        Object.defineProperty(element, "offsetTop", { configurable: true, value: index * 40 });
        Object.defineProperty(element, "offsetHeight", { configurable: true, value: 40 });
      });
      list.scrollTop = 0;
      expect(selectedIndex(wrapper)).toBe(0);
      // A new clip arrives above; the reader was at the top and expects to see
      // it, not to be anchored on the old first row below the viewport.
      vi.mocked(bridge.quickPasteList).mockResolvedValueOnce(listPage([
        hit({ id: "new", preview: "新到的" }),
        hit({ id: "a", preview: "A" }),
        hit({ id: "b", preview: "B" }),
      ], 3));
      await emitEvent("history.changed", {});
      await vi.advanceTimersByTimeAsync(150);
      await flushPromises();
      await flushPromises();
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(3);
      expect(wrapper.findAll(".quick-paste-row")[0].text()).toContain("新到的");
      expect(selectedIndex(wrapper)).toBe(0);
      expect(list.scrollTop).toBe(0);
    } finally {
      wrapper.unmount();
    }
  });

  it("resets a scrolled list to the newest row on a fresh opening", async () => {
    const wrapper = await mountOverlay([
      hit({ id: "a", preview: "A" }),
      hit({ id: "b", preview: "B" }),
    ]);
    try {
      const list = wrapper.get("#quick-paste-list").element as HTMLElement;
      // The cursor stayed on the first row while the reader wheeled down, then
      // closed the panel.  A fresh opening must show the newest clipboard, not
      // leave the list where the last session left it.
      list.scrollTop = 200;
      expect(selectedIndex(wrapper)).toBe(0);
      vi.mocked(bridge.quickPasteList).mockResolvedValueOnce(listPage([
        hit({ id: "fresh", preview: "新打开的内容" }),
        hit({ id: "a", preview: "A" }),
        hit({ id: "b", preview: "B" }),
      ], 3));
      quickPasteOpenHandler?.();
      await flushPromises();
      await flushPromises();
      await flushPromises();
      await flushPromises();
      expect(wrapper.findAll(".quick-paste-row")[0].text()).toContain("新打开的内容");
      expect(selectedIndex(wrapper)).toBe(0);
      expect(list.scrollTop).toBe(0);
    } finally {
      wrapper.unmount();
    }
  });

  it("brings the top result into view when a new search starts from a scrolled list", async () => {
    const wrapper = await mountOverlay([
      hit({ id: "a", preview: "A" }),
      hit({ id: "b", preview: "B" }),
      hit({ id: "c", preview: "C" }),
    ]);
    try {
      const list = wrapper.get("#quick-paste-list").element as HTMLElement;
      list.scrollTop = 120;
      // The cursor was already on the first row, so selecting it again does not
      // fire the watcher that would scroll it into view.
      expect(selectedIndex(wrapper)).toBe(0);
      vi.mocked(bridge.quickPasteList).mockResolvedValueOnce(listPage([
        hit({ id: "r1", preview: "第一条结果" }),
        hit({ id: "r2", preview: "第二条结果" }),
      ], 2));
      await wrapper.get('[aria-label="搜索剪贴板历史"]').setValue("结果");
      await vi.advanceTimersByTimeAsync(130);
      await flushPromises();
      expect(wrapper.findAll(".quick-paste-row")[0].text()).toContain("第一条结果");
      expect(selectedIndex(wrapper)).toBe(0);
      expect(list.scrollTop).toBe(0);
    } finally {
      wrapper.unmount();
    }
  });

  it("pastes a favorite correctly after data.changed even before the re-read lands", async () => {
    vi.mocked(bridge.quickPasteFavorites).mockResolvedValue({
      items: [{
        id: "f1", title: "常用地址", preview: "北京市朝阳区", group: "工作",
        position: 0, created: 1, updated: 2,
      }],
      total: 1, offset: 0, groups: ["工作"], session_id: "s", seq: 0,
    } as any);
    vi.mocked(bridge.quickPasteChooseFavorite).mockResolvedValue({ ok: true });
    const wrapper = await mountOverlay([hit()]);
    try {
      const favoriteChip = wrapper.findAll("button").find(node => (node.text() || "").includes("收藏"))!;
      await favoriteChip.trigger("click");
      await flushPromises();
      expect(wrapper.get(".quick-paste-text").text()).toBe("常用地址");
      // The cache reset used to clear favoriteIds synchronously before the
      // re-read; Enter during that gap called the history command with "fav:f1".
      await emitEvent("data.changed", { restored: true });
      await press("Enter");
      expect(bridge.quickPasteChooseFavorite).toHaveBeenCalledWith("f1");
      expect(bridge.quickPasteChoose).not.toHaveBeenCalled();
    } finally {
      wrapper.unmount();
    }
  });

  it("defers a history refresh while a remote-file fetch owns the panel, then runs it", async () => {
    vi.mocked(bridge.transfers).mockResolvedValue(transfersPage([{
      id: "t1", filename: "report.pdf", size: 2048, direction: "down",
      status: "running", progress: 42, speed: 1024, eta: "1 分钟", paste_entry: "file-1",
    }]));
    const wrapper = await mountOverlay([remoteFile()]);
    try {
      const initialReads = vi.mocked(bridge.quickPasteList).mock.calls.length;
      await press("Enter");
      await flushPromises();
      await flushPromises();
      expect(wrapper.find(".quick-paste-transfer").exists()).toBe(true);
      // The transfer watcher registered its own sidecar listener; the global
      // list listener must still see history.changed (handlers run in parallel).
      await emitEvent("history.changed", {});
      await vi.advanceTimersByTimeAsync(150);
      await flushPromises();
      expect(wrapper.find(".quick-paste-transfer").exists()).toBe(true);
      expect(bridge.quickPasteList).toHaveBeenCalledTimes(initialReads);
      vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage([
        hit({ id: "after", preview: "取回结束后的更新" }),
      ]));
      await wrapper.findAll("button").find(node => node.text() === "取消取回")!.trigger("click");
      await flushPromises();
      await flushPromises();
      await vi.advanceTimersByTimeAsync(150);
      await flushPromises();
      await flushPromises();
      expect(bridge.quickPasteList).toHaveBeenCalledTimes(initialReads + 1);
      expect(wrapper.text()).toContain("取回结束后的更新");
    } finally {
      wrapper.unmount();
    }
  });

  it("reloads language and theme on settings.changed without disturbing the list", async () => {
    const wrapper = await mountOverlay([hit({ id: "a", preview: "保留的行" })]);
    try {
      expect(wrapper.get('input[type="search"]').attributes("placeholder")).toBe("搜索剪贴板历史…");
      vi.mocked(bridge.quickPasteSettings).mockResolvedValue({
        language: "en", auto_paste_enabled: true, appearance_mode: "midnight",
      } as any);
      await emitEvent("settings.changed", { fields: ["appearance_mode"] });
      await flushPromises();
      await flushPromises();
      expect(wrapper.get('input[type="search"]').attributes("placeholder")).toBe("Search clipboard history…");
      expect(document.documentElement.dataset.theme).toBe("midnight");
      expect(wrapper.text()).toContain("保留的行");
    } finally {
      wrapper.unmount();
    }
  });

  it("registers its event listeners before the first list read", async () => {
    let releaseListeners: () => void = () => {};
    const listenersGate = new Promise<void>(resolve => { releaseListeners = resolve; });
    vi.mocked(bridge.quickPasteSettings).mockResolvedValue({ language: "zh-CN", auto_paste_enabled: true });
    vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage([hit({ id: "a", preview: "第一页" })]));
    const onEvent = vi.fn(async (handler: (event: SidecarEvent) => void) => {
      await listenersGate;
      sidecarHandlers.push(handler);
      sidecarHandler = handler;
      return () => {};
    });
    vi.mocked(bridge.onSidecarEvent).mockImplementation(onEvent);
    vi.mocked(bridge.onQuickPasteOpen).mockImplementation(async () => { await listenersGate; return () => {}; });
    vi.mocked(bridge.onSidecarState).mockImplementation(async () => { await listenersGate; return () => {}; });
    const wrapper = mount(QuickPaste);
    try {
      await flushPromises();
      await flushPromises();
      expect((bridge.quickPasteList as any).mock.calls.length).toBe(0);
      releaseListeners();
      await flushPromises();
      await flushPromises();
      await flushPromises();
      await flushPromises();
      expect((bridge.quickPasteList as any).mock.calls.length).toBe(1);
      expect(wrapper.text()).toContain("第一页");
    } finally {
      wrapper.unmount();
    }
  });
});

/** The remote-file paste: choose the row, fetch it, watch it, paste it.
 *
 * Its state machine is the point of the 1.3.1 overlay work, so these cases are
 * about the panel rather than the list: which call starts a fetch, what the
 * confirmation asks, what the progress panel reads, and which events end it. */
describe("on-demand paste of a remote file", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    setLocale("zh-CN");
    resetSidecarHandlerMocks();
    vi.mocked(bridge.quickPasteChoose).mockResolvedValue({ ok: true });
    vi.mocked(bridge.quickPasteClose).mockResolvedValue({ ok: true });
    vi.mocked(bridge.preparePasteEntry).mockResolvedValue({ requested: true });
    vi.mocked(bridge.cancelPasteEntry).mockResolvedValue({ cancelled: 1 });
    vi.mocked(bridge.transfers).mockResolvedValue(transfersPage());
    vi.mocked(bridge.previewHistoryEntry).mockResolvedValue({
      kind: "files", image: "", width: 0, height: 0, files: [], total: 0,
    });
    registerSidecarHandlers();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.mocked(bridge.quickPasteSettings).mockReset();
    vi.mocked(bridge.quickPasteList).mockReset();
    vi.mocked(bridge.quickPasteChoose).mockReset();
    vi.mocked(bridge.quickPasteClose).mockReset();
    vi.mocked(bridge.preparePasteEntry).mockReset();
    vi.mocked(bridge.cancelPasteEntry).mockReset();
    vi.mocked(bridge.transfers).mockReset();
    resetSidecarHandlerMocks();
    vi.mocked(bridge.previewHistoryEntry).mockReset();
    setLocale("zh-CN");
  });

  it("marks a row whose bytes are still on the other machine", async () => {
    const wrapper = await mountOverlay([
      remoteFile(),
      hit({ id: "plain", preview: "just words" }),
    ]);
    try {
      // The row says where it came from and what pressing Enter will do, before
      // the key is pressed: one of these rows is not a copy.
      expect(wrapper.get(".quick-paste-remote").text()).toBe("来自 Laptop · 粘贴时取回");
      expect(wrapper.findAll(".quick-paste-remote")).toHaveLength(1);
    } finally { wrapper.unmount(); }
  });

  it("unpacks a remote folder by default", async () => {
    const folder = remoteFile({ id: "folder-1", preview: "Documents", remote_kind: "dir" });
    const wrapper = await mountOverlay([folder]);
    try {
      expect(wrapper.get(".quick-paste-remote").text()).toContain("解压");
      expect(wrapper.get(".quick-paste-footer").text()).toContain("粘贴文件夹");
      await press("Enter");
      expect(bridge.preparePasteEntry).toHaveBeenCalledWith("folder-1", false, false);
    } finally { wrapper.unmount(); }
  });

  it("keeps the archive when Shift+Enter is used on a folder", async () => {
    const folder = remoteFile({ id: "folder-1", preview: "Documents", remote_kind: "dir" });
    const wrapper = await mountOverlay([folder]);
    try {
      await press("Enter", { shiftKey: true });
      expect(bridge.preparePasteEntry).toHaveBeenCalledWith("folder-1", false, true);
    } finally { wrapper.unmount(); }
  });

  it("starts the fetch on Enter and draws its progress", async () => {
    vi.mocked(bridge.transfers).mockResolvedValue(transfersPage([{
      id: "t1", filename: "report.pdf", size: 2048, direction: "down",
      status: "running", progress: 42, speed: 1024, eta: "1 分钟",
      paste_entry: "file-1",
    }]));
    const wrapper = await mountOverlay([remoteFile()]);
    try {
      await press("Enter");
      expect(bridge.preparePasteEntry).toHaveBeenCalledWith("file-1", false, false);
      // The list becomes the panel: a file must move before anything is pasted.
      expect(wrapper.find(".quick-paste-transfer").exists()).toBe(true);
      expect(wrapper.get(".quick-paste-transfer-name").text()).toBe("report.pdf");
      expect(wrapper.get(".quick-paste-transfer-percent").text()).toBe("42%");
      expect(wrapper.text()).toContain("1 分钟");
      // It is not pasted yet: the files are still arriving.
      expect(bridge.quickPasteChoose).not.toHaveBeenCalled();
    } finally { wrapper.unmount(); }
  });

  it("asks before starting a paste the sidecar wants confirmed", async () => {
    vi.mocked(bridge.preparePasteEntry)
      .mockRejectedValueOnce({ code: "PASTE_CONFIRM_REQUIRED", message: "large", retryable: false })
      .mockResolvedValueOnce({ requested: true });
    const wrapper = await mountOverlay([remoteFile()]);
    try {
      await press("Enter");
      expect(wrapper.get(".quick-paste-confirm").text()).toContain("这个文件较大");
      // The answer is the same call with the confirmation attached.
      await wrapper.get(".quick-paste-confirm").findAll("button")
        .find(node => node.text() === "继续取回")!.trigger("click");
      await flushPromises();
      expect(bridge.preparePasteEntry).toHaveBeenLastCalledWith("file-1", true, false);
      expect(wrapper.find(".quick-paste-transfer").exists()).toBe(true);
    } finally { wrapper.unmount(); }
  });

  it("shows the paste's size when the offer can be read", async () => {
    // PASTE_CONFIRM_REQUIRED carries no byte count through the host, so the
    // panel reads the row's offer — the same preview the hover card uses — and
    // sums the files.  A folder offer would answer 0 and keep the general
    // wording; a plain file offer can say how much is about to move.
    vi.mocked(bridge.previewHistoryEntry).mockResolvedValue({
      kind: "files", image: "", width: 0, height: 0,
      files: [{ name: "video.mov", size: 2 * 1024 * 1024, kind: "file", exists: false }],
      total: 1,
    } as any);
    vi.mocked(bridge.preparePasteEntry).mockRejectedValueOnce({
      code: "PASTE_CONFIRM_REQUIRED", message: "large", retryable: false,
    });
    const wrapper = await mountOverlay([remoteFile()]);
    try {
      await press("Enter");
      expect(wrapper.get(".quick-paste-confirm").text())
        .toContain(t("文件约 {size}，粘贴前需先从另一台设备传输。继续？", { size: "2.0 MB" }));
    } finally { wrapper.unmount(); }
  });

  it("continues the large-file question with Enter", async () => {
    // The confirmation panel advertises Enter 继续 in its hint, so Enter has to
    // do it: the panel is a question, and the window's one key answers it.
    vi.mocked(bridge.preparePasteEntry)
      .mockRejectedValueOnce({ code: "PASTE_CONFIRM_REQUIRED", message: "large", retryable: false })
      .mockResolvedValueOnce({ requested: true });
    const wrapper = await mountOverlay([remoteFile()]);
    try {
      await press("Enter");
      expect(wrapper.find(".quick-paste-confirm").exists()).toBe(true);
      await press("Enter");
      expect(bridge.preparePasteEntry).toHaveBeenLastCalledWith("file-1", true, false);
      expect(wrapper.find(".quick-paste-transfer").exists()).toBe(true);
    } finally { wrapper.unmount(); }
  });

  it("lets the focused cancel button answer the large-file question", async () => {
    vi.mocked(bridge.preparePasteEntry).mockRejectedValueOnce({
      code: "PASTE_CONFIRM_REQUIRED", message: "large", retryable: false,
    });
    vi.mocked(bridge.quickPasteSettings).mockResolvedValue({ language: "zh-CN", auto_paste_enabled: true });
    vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage([remoteFile()]));
    const wrapper = mount(QuickPaste, { attachTo: document.body });
    try {
      await flushPromises();
      await flushPromises();
      await press("Enter");
      const cancel = wrapper.get(".quick-paste-confirm").findAll("button")
        .find(node => node.text() === "取消")!;
      await cancel.trigger("keydown", { key: "Enter" });
      expect(bridge.preparePasteEntry).toHaveBeenCalledTimes(1);
      await cancel.trigger("click");
      expect(wrapper.find(".quick-paste-confirm").exists()).toBe(false);
      expect(document.activeElement).toBe(wrapper.get('input[type="search"]').element);
    } finally { wrapper.unmount(); }
  });

  it("keeps the caret in the search box while the filters are used", async () => {
    // The overlay's gesture is one word and Return: a chip that took the focus
    // ended the word at the first click, and the reader had to click back into
    // the box before typing the next one.
    vi.mocked(bridge.quickPasteSettings).mockResolvedValue({ language: "zh-CN", auto_paste_enabled: true });
    vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage([hit()]));
    const wrapper = mount(QuickPaste, { attachTo: document.body });
    try {
      await flushPromises();
      await flushPromises();
      const search = wrapper.get('input[type="search"]').element as HTMLInputElement;
      search.focus();
      await wrapper.findAll(".quick-paste-time").find(node => node.text() === t("今天"))!.trigger("click");
      await flushPromises();
      expect(document.activeElement).toBe(search);
      await wrapper.get(".quick-paste-sort").trigger("click");
      await flushPromises();
      expect(document.activeElement).toBe(search);
      await wrapper.get(".quick-paste-device").setValue("all");
      await flushPromises();
      expect(document.activeElement).toBe(search);
    } finally {
      wrapper.unmount();
    }
  });

  it("pastes the row once the files are here", async () => {
    const wrapper = await mountOverlay([remoteFile()]);
    try {
      await press("Enter");
      await emitEvent("clip_files.paste_ready", { entry_id: "file-1", paths: ["C:/files/report.pdf"] });
      // By the time the event lands the row is a local file and the clipboard
      // holds it, so the overlay's ordinary choose is all that is left.
      expect(bridge.quickPasteChoose).toHaveBeenCalledWith("file-1", false);
      expect(wrapper.find(".quick-paste-transfer").exists()).toBe(false);
    } finally { wrapper.unmount(); }
  });

  it("finishes a fast fetch whose ready event lands while prepare is still in flight", async () => {
    // Same race as the main window's bar: the overlay registers its listener
    // before the request leaves, so a small file's terminal event is buffered
    // and replayed once prepare answers instead of leaving the panel on its
    // progress phase until the stall timer.
    let releasePrepare!: (value: { requested: boolean }) => void;
    vi.mocked(bridge.preparePasteEntry).mockReset().mockImplementation(
      () => new Promise((resolve) => { releasePrepare = resolve; }));
    const wrapper = await mountOverlay([remoteFile()]);
    try {
      await press("Enter");
      expect(sidecarHandler).toBeTypeOf("function");
      sidecarHandler?.({
        type: "event", name: "clip_files.paste_ready", session_id: "s",
        data: { entry_id: "file-1", paths: ["C:/files/report.pdf"] },
      });
      await flushPromises();
      releasePrepare({ requested: true });
      await flushPromises();
      await flushPromises();
      expect(bridge.quickPasteChoose).toHaveBeenCalledWith("file-1", false);
      expect(wrapper.find(".quick-paste-transfer").exists()).toBe(false);
    } finally { wrapper.unmount(); }
  });

  it("shows a failed transfer row's reason when the terminal event is lost", async () => {
    vi.mocked(bridge.transfers).mockResolvedValue(transfersPage([{
      id: "t1", filename: "report.pdf", size: 2048, direction: "down",
      status: "running", progress: 40, speed: 1024, eta: "", paste_entry: "file-1",
    }]));
    const wrapper = await mountOverlay([remoteFile()]);
    try {
      await press("Enter");
      expect(wrapper.find(".quick-paste-transfer").exists()).toBe(true);
      // The row moved to history and lost its paste_entry; paste_failed never came.
      vi.mocked(bridge.transfers).mockResolvedValue({
        active: [],
        history: [{
          id: "t1", filename: "report.pdf", size: 2048, direction: "down",
          status: "failed", reason: "error_disk", progress: 40, speed: 0, eta: "", paste_entry: "",
        }],
        speed_test: {},
      } as any);
      await vi.advanceTimersByTimeAsync(400);
      await flushPromises();
      expect(wrapper.get('[role="alert"]').text()).toBe("取回失败：error_disk");
      expect(bridge.quickPasteChoose).not.toHaveBeenCalled();
    } finally { wrapper.unmount(); }
  });

  it("keeps a failed fetch on screen with a reason and a way to retry", async () => {
    const wrapper = await mountOverlay([remoteFile()]);
    try {
      await press("Enter");
      await emitEvent("clip_files.paste_failed", { entry_id: "file-1", reason: "timeout" });
      expect(wrapper.get('[role="alert"]').text()).toBe("等待传输超时，请重试");
      expect(wrapper.findAll("button").map(node => node.text())).toEqual(expect.arrayContaining(["重试", "关闭"]));
      // Retrying asks the sidecar to fetch it again rather than replaying a
      // failure that is already over.
      await wrapper.findAll("button").find(node => node.text() === "重试")!.trigger("click");
      await flushPromises();
      expect(bridge.preparePasteEntry).toHaveBeenLastCalledWith("file-1", true, false);
    } finally { wrapper.unmount(); }
  });

  it("cancels the fetch from the panel, and from Esc", async () => {
    const wrapper = await mountOverlay([remoteFile()]);
    try {
      await press("Enter");
      await wrapper.findAll("button").find(node => node.text() === "取消取回")!.trigger("click");
      await flushPromises();
      expect(bridge.cancelPasteEntry).toHaveBeenCalledWith("file-1");
      // Back to the list, not closed: the reader may pick another row.
      expect(wrapper.find(".quick-paste-transfer").exists()).toBe(false);
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(1);

      await press("Enter");
      await press("Escape");
      expect(bridge.cancelPasteEntry).toHaveBeenCalledTimes(2);
      expect(bridge.quickPasteClose).toHaveBeenCalledOnce();
    } finally { wrapper.unmount(); }
  });

  it("takes one fetch at a time, and cancels it when the window is dismissed", async () => {
    const wrapper = await mountOverlay([remoteFile()]);
    try {
      await press("Enter");
      await press("Enter");
      await press("Enter", { shiftKey: true });
      expect(bridge.preparePasteEntry).toHaveBeenCalledTimes(1);
      expect(wrapper.find(".quick-paste-transfer").exists()).toBe(true);
      // Blur now hides from every state, progress panel included (1.2.4): the
      // reader turning away from a fetch is the reader cancelling it, and the
      // cancel goes to the runtime before the window goes away.
      window.dispatchEvent(new Event("blur"));
      await flushPromises();
      expect(bridge.cancelPasteEntry).toHaveBeenCalledWith("file-1");
      expect(bridge.quickPasteClose).toHaveBeenCalledOnce();
    } finally { wrapper.unmount(); }
  });

  it("shows a refused start where the list is, and stays listable", async () => {
    vi.mocked(bridge.preparePasteEntry).mockRejectedValue({
      code: "PASTE_NOT_AVAILABLE", message: "gone", retryable: false,
    });
    const wrapper = await mountOverlay([remoteFile()]);
    try {
      await press("Enter");
      expect(wrapper.get('[role="alert"]').text()).toBe("这个条目已无法从另一台设备取回");
      // Nothing started, so the list is still what the reader has.
      expect(wrapper.find(".quick-paste-transfer").exists()).toBe(false);
      expect(wrapper.findAll(".quick-paste-row")).toHaveLength(1);
    } finally { wrapper.unmount(); }
  });

  it("reports a final paste failure on the panel instead of closing", async () => {
    vi.mocked(bridge.quickPasteChoose).mockResolvedValueOnce({
      ok: false, copied: true, code: "PASTE_FAILED", message: "系统拒绝了粘贴",
    });
    const wrapper = await mountOverlay([remoteFile()]);
    try {
      await press("Enter");
      await emitEvent("clip_files.paste_ready", { entry_id: "file-1", paths: ["C:/files/report.pdf"] });
      expect(wrapper.get('[role="alert"]').text()).toBe("系统拒绝了粘贴");
      // The bytes are here; retrying only repeats the paste.
      await wrapper.findAll("button").find(node => node.text() === "重试")!.trigger("click");
      await flushPromises();
      expect(bridge.quickPasteChoose).toHaveBeenCalledTimes(2);
      expect(bridge.preparePasteEntry).toHaveBeenCalledTimes(1);
    } finally { wrapper.unmount(); }
  });
});


/** The panel's own strip: pin it open, shrink it, and keep the list state a pin
 *  exists to protect. */
describe("the panel's own strip", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    setLocale("zh-CN");
    window.localStorage.clear();
    vi.mocked(bridge.quickPasteSettings).mockResolvedValue({
      language: "zh-CN", auto_paste_enabled: true,
    } as never);
    vi.mocked(bridge.quickPasteList).mockResolvedValue(listPage([hit()]));
    vi.mocked(bridge.quickPasteClose).mockResolvedValue({ ok: true });
    vi.mocked(bridge.quickPasteSetPinned).mockImplementation(async (pinned: boolean) => ({ pinned }));
    vi.mocked(bridge.quickPasteResize).mockImplementation(async (compact: boolean) => ({
      compact, width: compact ? 480 : 760, height: compact ? 340 : 520,
    }));
  });
  afterEach(() => {
    vi.useRealTimers();
    window.localStorage.clear();
    vi.mocked(bridge.quickPasteSettings).mockReset();
    vi.mocked(bridge.quickPasteList).mockReset();
    vi.mocked(bridge.quickPasteClose).mockReset();
    vi.mocked(bridge.quickPasteSetPinned).mockReset();
    vi.mocked(bridge.quickPasteResize).mockReset();
  });

  async function mountStrip() {
    const wrapper = mount(QuickPaste);
    await flushPromises();
    await flushPromises();
    return wrapper;
  }

  it("keeps a pinned panel open through the blur that dismisses it", async () => {
    const app = await mountStrip();
    await app.get('[aria-label="固定面板（点击其他位置不关闭）"]').trigger("click");
    await flushPromises();
    expect(bridge.quickPasteSetPinned).toHaveBeenCalledWith(true);
    expect(app.find(".quick-paste-bar__button--on").exists()).toBe(true);

    window.dispatchEvent(new Event("blur"));
    await flushPromises();
    expect(bridge.quickPasteClose).not.toHaveBeenCalled();

    // Unpin: the same click away is the dismissal it always was.
    await app.get('[aria-label="取消固定面板"]').trigger("click");
    await flushPromises();
    expect(bridge.quickPasteSetPinned).toHaveBeenLastCalledWith(false);
    window.dispatchEvent(new Event("blur"));
    await flushPromises();
    expect(bridge.quickPasteClose).toHaveBeenCalled();
    app.unmount();
  });

  it("switches to the compact shape and remembers it for the next opening", async () => {
    const app = await mountStrip();
    await app.get('[aria-label="小窗模式"]').trigger("click");
    await flushPromises();
    expect(bridge.quickPasteResize).toHaveBeenCalledWith(true);
    expect(app.get(".quick-paste").classes()).toContain("quick-paste--compact");
    expect(window.localStorage.getItem("clipsync.quick-paste.compact")).toBe("1");
    app.unmount();

    // The host window is reused, so the remembered shape has to be re-applied to
    // it on the next mount rather than shown at the wrong size.
    vi.mocked(bridge.quickPasteResize).mockClear();
    const again = await mountStrip();
    await flushPromises();
    expect(bridge.quickPasteResize).toHaveBeenCalledWith(true);
    again.unmount();
  });
});
