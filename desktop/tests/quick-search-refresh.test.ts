import { flushPromises, mount } from "@vue/test-utils";
import { defineComponent, h } from "vue";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import QuickSearch from "../src/components/QuickSearch.vue";
import { bridge } from "../src/api/bridge";
import type { FavoritesPage, HistoryItem, HistoryPage, SidecarEvent } from "../src/api/types";

vi.mock("../src/api/bridge", () => ({
  bridge: { history: vi.fn(), favorites: vi.fn(), onSidecarEvent: vi.fn() },
}));

/** A clipboard row, with whatever a case asserts on. */
function hit(overrides: Partial<HistoryItem> = {}): HistoryItem {
  return {
    id: "h1", timestamp: 1, content_type: "TEXT", pinned: false,
    preview: "旧结果", source_name: "Notes", source_app: "",
    source_title: "", paste_count: 0,
    ...overrides,
  };
}

function historyPage(items: HistoryItem[], total = items.length): HistoryPage {
  return { session_id: "s", seq: 0, offset: 0, total, items, has_history: items.length > 0 } as HistoryPage;
}

function favoritesPage(items: FavoritesPage["items"], total = items.length): FavoritesPage {
  return { items, total, offset: 0, groups: [], session_id: "s", seq: 0 } as FavoritesPage;
}

function favourite(id: string, title: string, group = "工作") {
  return { id, title, preview: "", group, position: 0, created: 1, updated: 1 };
}

/** The palette is rendered once inside the window's dialog and stays mounted
 *  while the dialog is closed; this host reproduces that, with the dialog's
 *  `open` state controllable so closing can be tested. */
const Host = defineComponent({
  props: { open: { type: Boolean, default: true } },
  setup(props) {
    return () => h("dialog", { open: props.open ? "" : undefined }, [h(QuickSearch)]);
  },
});

let handler: ((event: SidecarEvent) => void) | undefined;
let unlistenCalls = 0;

function mountPalette(open = true) {
  return mount(Host, { props: { open }, attachTo: document.body });
}

/** Type into the palette's box and let the typing pause pass. */
async function type(wrapper: ReturnType<typeof mountPalette>, text: string) {
  await wrapper.get('[aria-label="搜索历史与收藏"]').setValue(text);
  await vi.advanceTimersByTimeAsync(260);
  await flushPromises();
}

/** Let the refresh debounce and any resulting search settle. */
async function settle() {
  await vi.advanceTimersByTimeAsync(320);
  await flushPromises();
}

function emit(event: Partial<SidecarEvent>) {
  handler?.({ type: "event", session_id: "s", ...event } as SidecarEvent);
}

describe("quick search stays current while it is open", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    handler = undefined;
    unlistenCalls = 0;
    vi.mocked(bridge.onSidecarEvent).mockReset().mockImplementation(async (fn: any) => {
      handler = fn;
      return () => { unlistenCalls += 1; handler = undefined; };
    });
    vi.mocked(bridge.history).mockReset().mockResolvedValue(historyPage([hit()], 1));
    vi.mocked(bridge.favorites).mockReset()
      .mockResolvedValue(favoritesPage([favourite("f1", "周报模板")], 1));
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.mocked(bridge.history).mockReset();
    vi.mocked(bridge.favorites).mockReset();
    vi.mocked(bridge.onSidecarEvent).mockReset();
    Object.defineProperty(document, "hidden", { value: false, configurable: true });
    document.body.innerHTML = "";
  });

  it("re-runs the current query when history changes, keeping the input, focus and selection", async () => {
    vi.mocked(bridge.history)
      .mockResolvedValueOnce(historyPage([hit({ id: "h1", preview: "旧结果" })], 1))
      .mockResolvedValueOnce(historyPage([hit({ id: "h2", preview: "新结果" })], 2));
    const wrapper = mountPalette();
    try {
      await flushPromises();
      await type(wrapper, "会议");
      expect(wrapper.get(".quick-search-count").text()).toBe("找到 1 条");
      expect(wrapper.get(".quick-search-text").text()).toBe("旧结果");

      const input = wrapper.get('[aria-label="搜索历史与收藏"]');
      const element = input.element as HTMLInputElement;
      element.focus();
      element.setSelectionRange(1, 2);
      expect(document.activeElement).toBe(element);

      // The list changes elsewhere while the palette is open and the reader is
      // still looking at the word: the rows under it go stale.
      emit({ name: "history.changed" });
      // A short debounce, so a burst is one read; not before it.
      await vi.advanceTimersByTimeAsync(120);
      expect(bridge.history).toHaveBeenCalledTimes(1);
      await settle();

      expect(bridge.history).toHaveBeenCalledTimes(2);
      expect(bridge.history).toHaveBeenLastCalledWith("会议", 0, 6, "all", "newest");
      expect(wrapper.get(".quick-search-count").text()).toBe("找到 2 条");
      expect(wrapper.get(".quick-search-text").text()).toBe("新结果");
      // The query the reader typed and where they were in it are untouched.
      expect(element.value).toBe("会议");
      expect(wrapper.get('[aria-label="搜索历史与收藏"]').element).toBe(element);
      expect(document.activeElement).toBe(element);
      expect(element.selectionStart).toBe(1);
      expect(element.selectionEnd).toBe(2);
    } finally {
      wrapper.unmount();
    }
  });

  it("coalesces a burst of history/favorites/data/resync events into one re-read", async () => {
    vi.mocked(bridge.history)
      .mockResolvedValueOnce(historyPage([hit({ id: "h1", preview: "旧结果" })], 1))
      .mockResolvedValueOnce(historyPage([hit({ id: "h2", preview: "新结果" })], 2));
    const wrapper = mountPalette();
    try {
      await flushPromises();
      await type(wrapper, "会议");
      expect(bridge.history).toHaveBeenCalledTimes(1);

      emit({ name: "history.changed" });
      await vi.advanceTimersByTimeAsync(60);
      emit({ name: "favorites.changed" });
      emit({ name: "data.changed" });
      emit({ type: "resync" });
      await settle();

      expect(bridge.history).toHaveBeenCalledTimes(2);
      expect(wrapper.get(".quick-search-text").text()).toBe("新结果");
    } finally {
      wrapper.unmount();
    }
  });

  it("refreshes a favorites search on favorites.changed without resetting the scope", async () => {
    vi.mocked(bridge.favorites)
      .mockResolvedValueOnce(favoritesPage([favourite("f1", "旧模板")], 1))
      .mockResolvedValueOnce(favoritesPage([favourite("f2", "新模板"), favourite("f3", "另一个")], 2));
    const wrapper = mountPalette();
    try {
      await flushPromises();
      await type(wrapper, "周报");
      await wrapper.findAll(".quick-search-scopes button")[1].trigger("click");
      await flushPromises();
      expect(wrapper.get(".quick-search-text").text()).toBe("旧模板");

      emit({ name: "favorites.changed" });
      await settle();
      expect(bridge.favorites).toHaveBeenCalledTimes(2);
      expect(bridge.favorites).toHaveBeenLastCalledWith("周报", "", 0, 6);
      expect(wrapper.findAll(".quick-search-text").map(node => node.text())).toEqual(["新模板", "另一个"]);
      expect(wrapper.findAll(".quick-search-scopes button")[1].attributes("aria-pressed")).toBe("true");
    } finally {
      wrapper.unmount();
    }
  });

  it("asks nothing while the dialog is closed, and refreshes again once it reopens", async () => {
    vi.mocked(bridge.history)
      .mockResolvedValueOnce(historyPage([hit({ id: "h1", preview: "旧结果" })], 1))
      .mockResolvedValueOnce(historyPage([hit({ id: "h2", preview: "新结果" })], 2));
    const wrapper = mountPalette();
    try {
      await flushPromises();
      await type(wrapper, "会议");
      expect(bridge.history).toHaveBeenCalledTimes(1);

      await wrapper.setProps({ open: false });
      await flushPromises();
      emit({ name: "history.changed" });
      emit({ type: "resync" });
      await settle();
      expect(bridge.history).toHaveBeenCalledTimes(1);

      await wrapper.setProps({ open: true });
      await flushPromises();
      emit({ name: "history.changed" });
      await settle();
      expect(bridge.history).toHaveBeenCalledTimes(2);
      expect(wrapper.get(".quick-search-text").text()).toBe("新结果");
    } finally {
      wrapper.unmount();
    }
  });

  it("catches up when the window comes back after an event arrived while it was hidden", async () => {
    vi.mocked(bridge.history)
      .mockResolvedValueOnce(historyPage([hit({ id: "h1", preview: "旧结果" })], 1))
      .mockResolvedValueOnce(historyPage([hit({ id: "h2", preview: "新结果" })], 2));
    const wrapper = mountPalette();
    try {
      await flushPromises();
      await type(wrapper, "会议");
      expect(bridge.history).toHaveBeenCalledTimes(1);
      // Hidden window: the event is not acted on while nobody can see it.
      Object.defineProperty(document, "hidden", { value: true, configurable: true });
      emit({ name: "history.changed" });
      await settle();
      expect(bridge.history).toHaveBeenCalledTimes(1);
      // Back on screen: the open palette re-runs its query, so the change the
      // event announced is not left for the next keystroke to discover.
      Object.defineProperty(document, "hidden", { value: false, configurable: true });
      document.dispatchEvent(new Event("visibilitychange"));
      await settle();
      expect(bridge.history).toHaveBeenCalledTimes(2);
      expect(wrapper.get(".quick-search-text").text()).toBe("新结果");
    } finally {
      wrapper.unmount();
    }
  });

  it("does not search after a reset even if an event arrives", async () => {
    const wrapper = mountPalette();
    try {
      await flushPromises();
      await type(wrapper, "会议");
      expect(bridge.history).toHaveBeenCalledTimes(1);
      (wrapper.getComponent(QuickSearch).vm as unknown as { reset: () => void }).reset();
      await flushPromises();
      emit({ name: "history.changed" });
      await settle();
      expect(bridge.history).toHaveBeenCalledTimes(1);
      expect(wrapper.get(".note").text()).toContain("输入关键词");
    } finally {
      wrapper.unmount();
    }
  });

  it("keeps the refreshed answer when an older in-flight query lands after it", async () => {
    let settleSlow: (page: HistoryPage) => void = () => {};
    vi.mocked(bridge.history)
      .mockReturnValueOnce(new Promise<HistoryPage>(resolve => { settleSlow = resolve; }))
      .mockResolvedValueOnce(historyPage([hit({ id: "h2", preview: "新结果" })], 2));
    const wrapper = mountPalette();
    try {
      await flushPromises();
      // The first query is still in flight when the list changes.
      await type(wrapper, "会议");
      emit({ name: "history.changed" });
      await settle();
      expect(wrapper.get(".quick-search-text").text()).toBe("新结果");
      // The old answer arrives late; it belongs to the query the refresh
      // already replaced.
      settleSlow(historyPage([hit({ id: "h1", preview: "旧结果" })], 1));
      await flushPromises();
      expect(wrapper.get(".quick-search-text").text()).toBe("新结果");
      expect(wrapper.get(".quick-search-count").text()).toBe("找到 2 条");
    } finally {
      wrapper.unmount();
    }
  });

  it("unsubscribes on unmount, including a subscription that was still being made", async () => {
    let settleListener: (off: () => void) => void = () => {};
    vi.mocked(bridge.onSidecarEvent).mockReset()
      .mockReturnValueOnce(new Promise(resolve => { settleListener = resolve; }) as any);
    const first = mountPalette();
    first.unmount();
    const off = vi.fn();
    settleListener(off);
    await flushPromises();
    // The component was gone before the channel answered, so it lets go at once.
    expect(off).toHaveBeenCalledTimes(1);

    // A normal unmount calls the off function handed back by the channel.
    let liveOff: (() => void) | undefined;
    vi.mocked(bridge.onSidecarEvent).mockReset().mockImplementation(async () => {
      liveOff = () => { unlistenCalls += 1; };
      return liveOff;
    });
    const second = mountPalette();
    await flushPromises();
    expect(unlistenCalls).toBe(0);
    second.unmount();
    expect(unlistenCalls).toBe(1);
  });
});
