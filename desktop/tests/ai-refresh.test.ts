import { flushPromises, mount } from "@vue/test-utils";
import { reactive } from "vue";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import AiView from "../src/components/AiView.vue";
import { bridge } from "../src/api/bridge";

vi.mock("../src/api/bridge", () => ({
  bridge: {
    aiInventory: vi.fn(),
    aiLocal: vi.fn(),
    aiProfiles: vi.fn(),
    updateAiProfiles: vi.fn(),
    aiPreview: vi.fn(),
    aiPull: vi.fn(),
  },
}));

/** A paired device row as the picker reads one. */
function device(id: string, name: string) {
  return { id, name, paired: true, relay: false, connection_state: "online" } as any;
}

/** One remote entry, as a peer's inventory reports it. */
function entry(rel_path: string) {
  return { tool: "custom", root: "", rel_path, is_dir: false };
}

type Store = {
  state: {
    devices: any[];
    aiFileEvents: any[];
    aiInventoryEvents: Array<{ revision: number; peerId: string; event: any }>;
  };
  setError: ReturnType<typeof vi.fn>;
};

function makeStore(devices: any[]): Store {
  return {
    state: reactive({
      devices,
      aiFileEvents: [] as any[],
      aiInventoryEvents: [] as Array<{ revision: number; peerId: string; event: any }>,
    }),
    setError: vi.fn(),
  };
}

/** Mount the page the way the window does: the store handed down, no visit yet. */
function mountView(devices: any[] = [device("a", "First"), device("b", "Second")]) {
  const store = makeStore(devices);
  const wrapper = mount(AiView, { props: { store: store as any } });
  return { wrapper, store };
}

/** Open the 其他设备 panel where the peer picker lives. */
async function openPeerPanel(wrapper: ReturnType<typeof mountView>["wrapper"]) {
  await wrapper.get('[data-tab-id="peer"]').trigger("click");
}

/** The picker's current selection, set the way a reader sets it. */
async function choosePeer(wrapper: ReturnType<typeof mountView>["wrapper"], peerId: string) {
  await wrapper.get('[aria-label="AI 配置远程设备"]').setValue(peerId);
  await flushPromises();
}

/** One `aiconfig_inventory` announcement, appended to the store's ordered queue
 *  exactly as the store does when the sidecar pushes one. */
function announce(store: Store, peerId: string, revision: number) {
  store.state.aiInventoryEvents.push({
    revision,
    peerId,
    event: {
      type: "event", name: "aiconfig.file", session_id: "s",
      data: { type: "aiconfig_inventory", peer_id: peerId },
    },
  });
}

describe("the AI page's remote inventory freshness", () => {
  beforeEach(() => {
    vi.mocked(bridge.aiProfiles).mockReset().mockResolvedValue({
      tools: [], enabled: [], custom_paths: [],
    });
    vi.mocked(bridge.aiLocal).mockReset().mockResolvedValue({ entries: [], roots: [] });
    vi.mocked(bridge.aiInventory).mockReset().mockResolvedValue({ peers: {} });
    vi.mocked(bridge.aiPreview).mockReset();
    vi.mocked(bridge.aiPull).mockReset();
    HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
      this.setAttribute("open", "");
    });
    HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
      this.removeAttribute("open");
      this.dispatchEvent(new Event("close"));
    });
  });

  afterEach(() => {
    vi.mocked(bridge.aiInventory).mockReset();
  });

  it("reads the selected peer's cached inventory on selecting it and on entering the page", async () => {
    vi.mocked(bridge.aiInventory).mockResolvedValue({
      peers: { a: { entries: [entry("a.md")] } },
    });
    const { wrapper } = mountView();
    try {
      await flushPromises();
      // Mounting is not a visit, and nothing is selected yet: no read.
      expect(bridge.aiInventory).not.toHaveBeenCalled();
      await openPeerPanel(wrapper);
      await choosePeer(wrapper, "a");
      // A peer switch reads the runtime cache for the peer now on screen; it
      // does not ask the peer to re-send anything.
      expect(bridge.aiInventory).toHaveBeenLastCalledWith(false, "a");
      expect(wrapper.find('[aria-label="预览 a.md"]').exists()).toBe(true);

      // Visiting the page again is a fresh look: same device, cache re-read.
      vi.mocked(bridge.aiInventory).mockClear();
      (wrapper.vm as unknown as { enter: () => void }).enter();
      await flushPromises();
      expect(bridge.aiInventory).toHaveBeenLastCalledWith(false, "a");
      expect(vi.mocked(bridge.aiInventory).mock.calls.every(call => call[0] === false)).toBe(true);

      // With nothing selected, a visit refreshes the picker's counts from the
      // cache instead of leaving the old map in place.
      await choosePeer(wrapper, "");
      vi.mocked(bridge.aiInventory).mockClear();
      (wrapper.vm as unknown as { enter: () => void }).enter();
      await flushPromises();
      expect(bridge.aiInventory).toHaveBeenLastCalledWith(false, "");
    } finally {
      wrapper.unmount();
    }
  });

  it("shows the newer list and count after another device's inventory arrives and is chosen", async () => {
    // The runtime's cache, mutable the way the sidecar's would be.
    const peers: Record<string, { entries: any[] }> = {
      a: { entries: [entry("a-old.md")] },
      b: { entries: [entry("b-old.md")] },
    };
    // A local listing that matches A makes the picker's diff counts real, so
    // the new list is visible as a changed count as well as changed rows.
    vi.mocked(bridge.aiLocal).mockResolvedValue({
      entries: [entry("a-old.md"), entry("b-old.md")], roots: [],
    });
    vi.mocked(bridge.aiInventory).mockImplementation(async () => ({
      peers: { a: { entries: [...peers.a.entries] }, b: { entries: [...peers.b.entries] } },
    }));
    const { wrapper, store } = mountView();
    try {
      await openPeerPanel(wrapper);
      (wrapper.vm as unknown as { enter: () => void }).enter();
      await flushPromises();
      await choosePeer(wrapper, "a");
      expect(wrapper.find('[aria-label="预览 a-old.md"]').exists()).toBe(true);

      // B's inventory changes on the runtime while A is on screen.  A page
      // that only watched the selected peer dropped this announcement; the
      // change is remembered by the runtime and read when B is chosen.
      peers.b = { entries: [entry("b-new.md")] };
      const before = vi.mocked(bridge.aiInventory).mock.calls.length;
      announce(store, "b", 1);
      await flushPromises();
      // No read for a peer nobody is looking at.
      expect(vi.mocked(bridge.aiInventory).mock.calls.length).toBe(before);
      expect(wrapper.find('[aria-label="预览 b-new.md"]').exists()).toBe(false);

      await choosePeer(wrapper, "b");
      expect(bridge.aiInventory).toHaveBeenLastCalledWith(false, "b");
      expect(wrapper.find('[aria-label="预览 b-new.md"]').exists()).toBe(true);
      expect(wrapper.find('[aria-label="预览 b-old.md"]').exists()).toBe(false);
      // The picker's option count follows the new list too.
      const option = wrapper.findAll('[aria-label="AI 配置远程设备"] option')
        .find(node => node.attributes("value") === "b")!;
      expect(option.text()).toContain("1 项不同");
    } finally {
      wrapper.unmount();
    }
  });

  it("does not lose the selected device's event when another device's event lands in the same tick", async () => {
    // Whichever order the two announcements arrive in, the queue keeps both,
    // and the selected peer's event still causes its read.  A single-slot
    // mirror kept only the last event and the page dropped it when it named
    // another peer.
    const { wrapper, store } = mountView();
    try {
      await openPeerPanel(wrapper);
      await choosePeer(wrapper, "a");
      expect(bridge.aiInventory).toHaveBeenLastCalledWith(false, "a");

      vi.mocked(bridge.aiInventory).mockClear();
      announce(store, "b", 1);
      announce(store, "a", 2);
      await flushPromises();
      expect(bridge.aiInventory).toHaveBeenLastCalledWith(false, "a");
      expect(bridge.aiInventory).toHaveBeenCalledTimes(1);

      vi.mocked(bridge.aiInventory).mockClear();
      announce(store, "a", 3);
      announce(store, "b", 4);
      await flushPromises();
      expect(bridge.aiInventory).toHaveBeenLastCalledWith(false, "a");
      expect(bridge.aiInventory).toHaveBeenCalledTimes(1);
    } finally {
      wrapper.unmount();
    }
  });

  it("refreshes the selected device on a resync, and the picker when nothing is selected", async () => {
    const { wrapper, store } = mountView();
    try {
      await openPeerPanel(wrapper);
      await choosePeer(wrapper, "a");
      vi.mocked(bridge.aiInventory).mockClear();
      store.state.aiInventoryEvents.push({
        revision: 1, peerId: "",
        event: { type: "resync", session_id: "s" },
      });
      await flushPromises();
      expect(bridge.aiInventory).toHaveBeenLastCalledWith(false, "a");

      await choosePeer(wrapper, "");
      vi.mocked(bridge.aiInventory).mockClear();
      store.state.aiInventoryEvents.push({
        revision: 2, peerId: "",
        event: { type: "resync", session_id: "s" },
      });
      await flushPromises();
      expect(bridge.aiInventory).toHaveBeenLastCalledWith(false, "");
    } finally {
      wrapper.unmount();
    }
  });

  it("keeps the newer device's answer when a slower read for the previous device lands late", async () => {
    let settleSlow: (answer: any) => void = () => {};
    vi.mocked(bridge.aiInventory).mockImplementation((_refresh?: boolean, peerId?: string) => {
      if (peerId === "a") return new Promise(resolve => { settleSlow = resolve; });
      if (peerId === "b") {
        return Promise.resolve({ peers: { a: { entries: [entry("a-old.md")] }, b: { entries: [entry("b-new.md")] } } });
      }
      return Promise.resolve({
        peers: { a: { entries: [entry("a-old.md")] }, b: { entries: [entry("b-old.md")] } },
      });
    });
    const { wrapper } = mountView();
    try {
      await openPeerPanel(wrapper);
      (wrapper.vm as unknown as { enter: () => void }).enter();
      await flushPromises();
      // Choosing A starts a read that is held open; the reader changes to B
      // before it answers.
      await wrapper.get('[aria-label="AI 配置远程设备"]').setValue("a");
      await flushPromises();
      await wrapper.get('[aria-label="AI 配置远程设备"]').setValue("b");
      await flushPromises();
      expect(wrapper.find('[aria-label="预览 b-new.md"]').exists()).toBe(true);

      settleSlow({ peers: { a: { entries: [entry("a-old.md")] }, b: { entries: [entry("b-old.md")] } } });
      await flushPromises();
      // The old answer belongs to the device the reader already left.
      expect(wrapper.find('[aria-label="预览 b-new.md"]').exists()).toBe(true);
      expect(wrapper.find('[aria-label="预览 b-old.md"]').exists()).toBe(false);
    } finally {
      wrapper.unmount();
    }
  });

  it("keeps the manual refresh asking the peer, and the wizard reading fresh inventory", async () => {
    vi.mocked(bridge.aiInventory).mockResolvedValue({
      peers: { a: { entries: [entry("cached.md")] }, b: { entries: [entry("b.md")] } },
    });
    const { wrapper } = mountView();
    try {
      await openPeerPanel(wrapper);
      await choosePeer(wrapper, "a");
      vi.mocked(bridge.aiInventory).mockClear();
      await wrapper.findAll("button").find(button => button.text().includes("读取远程库存"))!.trigger("click");
      await flushPromises();
      // The button is the one way to ask the peer itself to re-send.
      expect(bridge.aiInventory).toHaveBeenLastCalledWith(true, "a");

      // Opening the wizard with a device already chosen reads the inventory
      // itself rather than trusting the cached list; changing the source in the
      // dialog reads the new device and only the new device.
      vi.mocked(bridge.aiInventory).mockClear();
      await wrapper.findAll("button").find(button => button.text().includes("迁移向导"))!.trigger("click");
      await flushPromises();
      expect(bridge.aiInventory).toHaveBeenLastCalledWith(true, "a");
      const readsOnOpen = vi.mocked(bridge.aiInventory).mock.calls.length;

      await wrapper.get('[aria-label="迁移来源设备"]').setValue("b");
      await flushPromises();
      expect(vi.mocked(bridge.aiInventory).mock.calls.length).toBe(readsOnOpen + 1);
      expect(bridge.aiInventory).toHaveBeenLastCalledWith(true, "b");
      expect(vi.mocked(bridge.aiInventory).mock.calls.some(call => call[0] === false && call[1] === "b")).toBe(false);
    } finally {
      wrapper.unmount();
    }
  });
});
