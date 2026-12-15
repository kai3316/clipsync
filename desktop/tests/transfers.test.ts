import { flushPromises, mount } from "@vue/test-utils";
import { describe, expect, it, vi } from "vitest";
import TransfersView from "../src/components/TransfersView.vue";
import { bridge } from "../src/api/bridge";
import { t } from "../src/i18n";

/** The snapshot every case reads unless it installs its own.
 *
 * Hoisted so the module mock can install it and a case can put it back.  A case
 * that overrides the read and then fails must not leave its own rows — or a
 * queued `mockResolvedValueOnce` — behind for the next case to read as its poll.
 */
const defaultTransfers = vi.hoisted(() => ({
  active: [
    { id: "incoming", filename: "request.txt", direction: "down", status: "pending", progress: 0 },
    { id: "paused", filename: "half.txt", direction: "up", status: "paused", progress: 50 },
  ],
  history: [],
}));

vi.mock("../src/api/bridge", () => ({
  bridge: {
    transfers: vi.fn().mockResolvedValue(defaultTransfers),
    transferAction: vi.fn().mockResolvedValue({}),
    cancelAllTransfers: vi.fn().mockResolvedValue({ cancelled: 2 }),
    clearTransferHistory: vi.fn().mockResolvedValue({ cleared: 2 }),
    chooseFile: vi.fn(),
    chooseFolder: vi.fn(),
    chooseFiles: vi.fn(),
    sendFiles: vi.fn(),
  },
}));

/** A peer as the devices list reports one. */
function device(id: string, name: string, overrides: Record<string, unknown> = {}) {
  return {
    id, name, paired: true, connection_state: "online",
    pairing_status: "paired", pairing_code: null, sas: null, ...overrides,
  };
}

describe("transfer controls", () => {
  it("ignores an older snapshot after a newer refresh completes", async () => {
    let resolve!: (value: any) => void;
    vi.mocked(bridge.transfers).mockReturnValueOnce(new Promise(done => { resolve = done; }));
    const view = mount(TransfersView);
    try {
      await view.get('[aria-label="刷新传输"]').trigger("click");
      await flushPromises();
      expect(view.text()).toContain("half.txt");
      resolve({ active: [], history: [] });
      await flushPromises();
      expect(view.text()).toContain("half.txt");
    } finally { view.unmount(); }
  });

  it("does not send a file selected after leaving the page", async () => {
    let resolve!: (value: string[]) => void;
    vi.mocked(bridge.chooseFiles).mockReturnValueOnce(new Promise(done => { resolve = done; }));
    vi.mocked(bridge.sendFiles).mockClear();
    const view = mount(TransfersView, { props: { devices: [device("dev-1", "Laptop")] } });
    await flushPromises();
    await view.get("select").setValue("dev-1");
    await view.get("button.primary").trigger("click");
    view.unmount();
    resolve(["C:/test.txt"]);
    await flushPromises();
    expect(bridge.sendFiles).not.toHaveBeenCalled();
  });

  it("names the machine a finished transfer was with, by the name the picker uses", async () => {
    // A history row said what was moved and when, and nothing about where —
    // so records from three machines read as one machine's.  See U135.
    vi.mocked(bridge.transfers).mockResolvedValue({
      active: [],
      history: [
        { id: "a", filename: "sent.txt", direction: "up", status: "completed",
          size: 2048, peer_id: "dev-1", timestamp: 1_700_000_000 },
        { id: "b", filename: "old.txt", direction: "up", status: "completed",
          size: 2048, peer_id: "gone", timestamp: 1_700_000_100 },
      ],
    } as any);
    const view = mount(TransfersView, { props: { devices: [device("dev-1", "Laptop", { note: "书房" })] } });
    try {
      await flushPromises();
      const rows = view.findAll(".transfer-list--history .transfer-row");
      // The name this window keeps for it, the way the picker names the target.
      expect(rows[0].text()).toContain("书房");
      // A peer that has been forgotten is not missed: eight characters of hex
      // is not information the reader can use.
      expect(rows[1].text()).not.toContain("gone");
    } finally {
      view.unmount();
      vi.mocked(bridge.transfers).mockResolvedValue(defaultTransfers as any);
    }
  });

  it("draws the newest fifty records and offers the rest rather than all of them", async () => {
    // `transfers.list` answers with every record there has ever been and the
    // list only grows, so a machine that has moved a few hundred files rendered
    // all of them on every tick.  The fold is the front end's, so 清除 still
    // counts what it always counted.  See U134.
    const records = Array.from({ length: 60 }, (_, index) => ({
      id: `r${index}`, filename: `file-${index}.txt`, direction: "up",
      status: "completed", size: 1024, progress: 100, timestamp: 1_700_000_000 + index,
    }));
    vi.mocked(bridge.transfers).mockResolvedValue({ active: [], history: records } as any);
    const view = mount(TransfersView);
    try {
      await flushPromises();
      const rows = () => view.findAll(".transfer-list--history .transfer-row");
      expect(rows().length).toBe(50);
      // The newest are the ones kept: the list is newest first.
      expect(rows()[0].text()).toContain("file-0.txt");
      const more = view.get(".transfer-more button");
      expect(more.text()).toBe("显示其余 10 条");
      expect(more.attributes("aria-expanded")).toBe("false");
      await more.trigger("click");
      expect(rows().length).toBe(60);
      expect(view.get(".transfer-more button").text()).toBe("只显示最近 50 条");
      expect(view.get(".transfer-more button").attributes("aria-expanded")).toBe("true");
      // And the whole list is still what 清除 counts, folded or not.
      // Wrapped so the next case reads the shared snapshot rather than these
      // sixty records — and so the dialog's own `showModal`, which jsdom does
      // not implement, is answered by a stub.
      HTMLDialogElement.prototype.showModal = vi.fn();
      HTMLDialogElement.prototype.close = vi.fn();
      await view.findAll("button").find(node => node.text().includes("清除传输历史"))!.trigger("click");
      await flushPromises();
      expect(view.get('[aria-labelledby="clear-transfers-title"]').text()).toContain("60");
    } finally {
      view.unmount();
      vi.mocked(bridge.transfers).mockResolvedValue(defaultTransfers as any);
    }
  });

  it("offers the two verdicts on a waiting file as words, not as a tick", async () => {
    // The row's own line already reads 接收 as the direction, so a tick on the
    // right answered "is this one fine?" instead of "yes, send it" — and a cross
    // beside a tick is the pair a reader most often gets wrong.  See U133.
    const view = mount(TransfersView);
    try {
      await flushPromises();
      const accept = view.get('[aria-label="接受文件"]');
      const reject = view.get('[aria-label="拒绝文件"]');
      expect(accept.text()).toBe("接收");
      expect(reject.text()).toBe("拒绝");
      expect(accept.classes()).toContain("transfer-verdict--yes");
      // The accessible name stays the longer one: two controls called 接收 on
      // one row is exactly what a reader arriving by name would trip over.
      expect(reject.classes()).not.toContain("transfer-verdict--yes");
    } finally { view.unmount(); }
  });

  it("does not erase action failures on a successful status refresh", async () => {
    vi.mocked(bridge.transferAction).mockRejectedValueOnce(new Error("peer disconnected"));
    const view = mount(TransfersView);
    try {
      await flushPromises();
      await view.get('[aria-label="接受文件"]').trigger("click");
      await flushPromises();
      await view.get('[aria-label="刷新传输"]').trigger("click");
      await flushPromises();
      expect(view.get('[role="alert"]').text()).toContain("peer disconnected");
    } finally { view.unmount(); }
  });
  it("lets go of a target that stops being reachable, and says which one it was", async () => {
    const view = mount(TransfersView, { props: { devices: [device("dev-1", "Laptop")] } });
    try {
      await flushPromises();
      await view.get("select").setValue("dev-1");
      // The laptop drops off: its option leaves the list, and a `<select>` left
      // holding a value with no option behind it draws as though nothing had
      // been chosen — so the picker read 选择接收设备 while 发送文件 stayed
      // enabled over a machine the reader could no longer see.
      await view.setProps({
        devices: [{ ...device("dev-1", "Laptop"), connection_state: "offline" }],
      });
      await flushPromises();
      expect((view.get("select").element as HTMLSelectElement).value).toBe("");
      expect(view.text()).toContain(t("Laptop 已无法接收文件，请重新选择接收设备。"));
      // Named rather than dropped silently: a picker that empties itself with no
      // word reads as one the reader never filled in.
      await view.setProps({ devices: [device("dev-1", "Laptop"), device("dev-2", "Phone")] });
      await view.get("select").setValue("dev-2");
      await flushPromises();
      expect(view.text()).not.toContain(t("Laptop 已无法接收文件，请重新选择接收设备。"));
      expect((view.get("select").element as HTMLSelectElement).value).toBe("dev-2");
    } finally { view.unmount(); }
  });

  it("accepts or rejects incoming requests and resumes paused transfers", async () => {
    const view = mount(TransfersView);
    try {
      await flushPromises();
      expect(view.get('progress[aria-label="half.txt 进度"]').attributes("value")).toBe("50");
      await view.get('[aria-label="接受文件"]').trigger("click");
      await flushPromises();
      expect(bridge.transferAction).toHaveBeenLastCalledWith("accept", "incoming");
      await view.get('[aria-label="拒绝文件"]').trigger("click");
      await flushPromises();
      expect(bridge.transferAction).toHaveBeenLastCalledWith("reject", "incoming");
      await view.get('[aria-label="恢复传输"]').trigger("click");
      await flushPromises();
      expect(bridge.transferAction).toHaveBeenLastCalledWith("resume", "paused");
      expect(view.find('[aria-label="暂停传输"]').exists()).toBe(false);
    } finally { view.unmount(); }
  });

  it("warns that a pending relay arrival travels over the internet, before it is accepted", async () => {
    vi.mocked(bridge.transferAction).mockClear();
    const page = {
      active: [
        { id: "relay-1", filename: "over-net.bin", direction: "down", status: "pending", progress: 0, size: 10, relay: true },
        { id: "relay-live", filename: "already-coming.bin", direction: "down", status: "receiving", progress: 20, size: 10, relay: true },
        { id: "lan-1", filename: "same-room.bin", direction: "down", status: "pending", progress: 0, size: 10 },
      ],
      history: [],
    };
    // The page polls on mount and again after the answer.
    vi.mocked(bridge.transfers).mockResolvedValue(page as any);
    const view = mount(TransfersView);
    try {
      await flushPromises();
      const rows = view.findAll(".transfer-list--active .transfer-row");
      const relayRow = rows.find((row) => row.text().includes("over-net.bin"))!;
      const lanRow = rows.find((row) => row.text().includes("same-room.bin"))!;
      const liveRow = rows.find((row) => row.text().includes("already-coming.bin"))!;

      // The route is named on the same row as the accept/reject pair that
      // answers it — that pair is the prompt, and the file has not been taken
      // while the row is still pending.
      expect(relayRow.get(".transfer-relay-warning").text())
        .toBe(t("此文件经互联网传输，速度比同一网络慢。确定要接收吗？"));
      // A LAN arrival asks its reader nothing new.
      expect(lanRow.find(".transfer-relay-warning").exists()).toBe(false);
      // Nor does a relay transfer that has already been accepted: the warning
      // belongs to the question, not to the row it was asked on.
      expect(liveRow.find(".transfer-relay-warning").exists()).toBe(false);

      expect(bridge.transferAction).not.toHaveBeenCalled();
      await relayRow.get('[aria-label="拒绝文件"]').trigger("click");
      await flushPromises();
      // Cancelling is an answer, and it does not take the file.
      expect(bridge.transferAction).toHaveBeenLastCalledWith("reject", "relay-1");
      expect(bridge.transferAction).not.toHaveBeenCalledWith("accept", "relay-1");
    } finally {
      view.unmount();
      vi.mocked(bridge.transfers).mockReset();
      vi.mocked(bridge.transfers).mockResolvedValue(defaultTransfers as any);
    }
  });

  it("keeps a LAN arrival's accept path exactly as it was", async () => {
    vi.mocked(bridge.transferAction).mockClear();
    const page = {
      active: [
        { id: "lan-2", filename: "same-room.bin", direction: "down", status: "pending", progress: 0, size: 10, relay: false },
      ],
      history: [],
    };
    vi.mocked(bridge.transfers).mockResolvedValue(page as any);
    const view = mount(TransfersView);
    try {
      await flushPromises();
      expect(view.find(".transfer-relay-warning").exists()).toBe(false);
      await view.get('[aria-label="接受文件"]').trigger("click");
      await flushPromises();
      expect(bridge.transferAction).toHaveBeenLastCalledWith("accept", "lan-2");
    } finally {
      view.unmount();
      vi.mocked(bridge.transfers).mockReset();
      vi.mocked(bridge.transfers).mockResolvedValue(defaultTransfers as any);
    }
  });

  it("opens and reveals a received file from the history", async () => {
    const page = { active: [], history: [
      { id: "done", filename: "report.pdf", direction: "down", status: "completed", progress: 100, path: "C:/recv/report.pdf" },
      { id: "sent", filename: "out.txt", direction: "up", status: "completed", progress: 100, path: "C:/src/out.txt" },
    ] };
    // Two snapshots: the mount poll and the refresh each action performs.
    vi.mocked(bridge.transfers).mockResolvedValueOnce(page as any).mockResolvedValueOnce(page as any);
    const view = mount(TransfersView);
    try {
      await flushPromises();
      // Only the received row offers open/reveal.
      expect(view.findAll('[aria-label="打开文件"]')).toHaveLength(1);
      await view.get('[aria-label="打开文件"]').trigger("click");
      await flushPromises();
      expect(bridge.transferAction).toHaveBeenLastCalledWith("open", "done");
      await view.get('[aria-label="打开所在文件夹"]').trigger("click");
      await flushPromises();
      expect(bridge.transferAction).toHaveBeenLastCalledWith("reveal", "done");
    } finally { view.unmount(); }
  });

  it("cancels every active transfer in one call and reports how many went", async () => {
    const view = mount(TransfersView);
    try {
      await flushPromises();
      // Scoped to the running card: the history card's header carries a
      // destructive button of its own, and a bare `button` would be whichever of
      // the two happens to come first in the document.  Both live in a card
      // header now — 全部取消 on the list it cancels, 清除传输历史 on the history
      // it clears — which is why the scope is the card rather than the bar.
      await view.get(".transfer-list--active button.danger-outline").trigger("click");
      await flushPromises();
      expect(bridge.cancelAllTransfers).toHaveBeenCalledTimes(1);
      // The count comes from the sidecar, which read the live list — not from
      // the rows this window happened to be showing.
      expect(view.get(".bulk-status").text()).toBe("已取消 2 个传输");
    } finally { view.unmount(); }
  });

  it("offers no cancel-all when nothing is running", async () => {
    // Shared module mock: the previous test's call would otherwise be counted.
    vi.mocked(bridge.cancelAllTransfers).mockClear();
    vi.mocked(bridge.transfers).mockResolvedValueOnce({ active: [], history: [] } as any);
    const view = mount(TransfersView);
    try {
      await flushPromises();
      // Neither list has a row, so the running card itself is not drawn: one
      // empty state for the page, not two stacked ones.  There is no cancel-all
      // control to press, which is the point of the case.
      expect(view.find(".transfer-list--active").exists()).toBe(false);
      expect(bridge.cancelAllTransfers).not.toHaveBeenCalled();
    } finally { view.unmount(); }
  });

  it("reports a cancel-all that could not run instead of pretending it worked", async () => {
    vi.mocked(bridge.cancelAllTransfers).mockRejectedValueOnce(new Error("runtime is stopping"));
    const view = mount(TransfersView);
    try {
      await flushPromises();
      await view.get(".transfer-list--active button.danger-outline").trigger("click");
      await flushPromises();
      expect(view.get('[role="alert"]').text()).toContain("runtime is stopping");
      expect(view.get(".transfer-list--active button.danger-outline").attributes("disabled")).toBeUndefined();
    } finally { view.unmount(); }
  });

  it("asks before clearing the transfer history, then reports what the sidecar deleted", async () => {
    // jsdom has no `showModal`, so the shell's dialogs are observed through a
    // stub — the same one the App tests install.  It does not set `open`, which
    // is why the assertions below read the call rather than the attribute.
    const showModal = HTMLDialogElement.prototype.showModal;
    const close = HTMLDialogElement.prototype.close;
    HTMLDialogElement.prototype.showModal = vi.fn();
    HTMLDialogElement.prototype.close = vi.fn();
    vi.mocked(bridge.clearTransferHistory).mockClear();
    vi.mocked(bridge.transfers).mockResolvedValue({
      active: [],
      history: [
        { id: "done-1", filename: "sent.txt", direction: "up", status: "completed", size: 10, timestamp: 1700000000 },
        { id: "done-2", filename: "failed.txt", direction: "up", status: "failed", reason: "timeout", size: 10, timestamp: 1700000001 },
      ],
    } as any);
    const view = mount(TransfersView);
    try {
      await flushPromises();
      // Nothing goes on the click that opens the confirm.
      await view.get(".transfer-list--history .transfer-list-header button").trigger("click");
      await flushPromises();
      expect(HTMLDialogElement.prototype.showModal).toHaveBeenCalledTimes(1);
      expect(bridge.clearTransferHistory).not.toHaveBeenCalled();
      const dialog = view.get("dialog");
      // The count in the confirm is the list's own — what is about to go.
      expect(dialog.text()).toContain("共 2 条传输记录将被移除");
      // Declining leaves the history alone and says nothing.
      await dialog.findAll("button").at(-2)!.trigger("click");
      await flushPromises();
      expect(bridge.clearTransferHistory).not.toHaveBeenCalled();
      expect(HTMLDialogElement.prototype.close).toHaveBeenCalledTimes(1);
      expect(view.find(".bulk-status").exists()).toBe(false);
      // Confirming goes through the sidecar and reports its count, which is the
      // live list's rather than the one this page last read.
      vi.mocked(bridge.clearTransferHistory).mockResolvedValueOnce({ cleared: 1 } as any);
      await view.get(".transfer-list--history .transfer-list-header button").trigger("click");
      await flushPromises();
      await view.get("dialog button.danger").trigger("click");
      await flushPromises();
      expect(bridge.clearTransferHistory).toHaveBeenCalledTimes(1);
      expect(view.get(".bulk-status").text()).toBe("已清除 1 条传输记录");
      expect(HTMLDialogElement.prototype.close).toHaveBeenCalledTimes(2);
    } finally {
      view.unmount();
      HTMLDialogElement.prototype.showModal = showModal;
      HTMLDialogElement.prototype.close = close;
      vi.mocked(bridge.transfers).mockResolvedValue({ active: [], history: [] } as any);
    }
  });

  it("reports file picker errors and releases the busy state", async () => {
    vi.mocked(bridge.chooseFiles).mockRejectedValueOnce(new Error("picker unavailable"));
    const view = mount(TransfersView, { props: { devices: [device("dev-1", "Laptop")] } });
    try {
      await flushPromises();
      await view.get("select").setValue("dev-1");
      await view.get("button.primary").trigger("click");
      await flushPromises();
      expect(view.get('[role="alert"]').text()).toContain("picker unavailable");
      expect(view.get("button.primary").attributes("disabled")).toBeUndefined();
      expect(bridge.sendFiles).not.toHaveBeenCalled();
    } finally { view.unmount(); }
  });

  it("sends several picked files as one transfer, and says it is packaging them", async () => {
    let finish!: (value: any) => void;
    vi.mocked(bridge.chooseFolder).mockClear();
    vi.mocked(bridge.chooseFiles).mockClear()
      .mockResolvedValueOnce(["C:/a.txt", "C:/b.txt", "C:/c.txt"]);
    vi.mocked(bridge.sendFiles).mockClear().mockReturnValueOnce(new Promise(done => { finish = done; }));
    const view = mount(TransfersView, { props: { devices: [device("dev-1", "Laptop")] } });
    try {
      await flushPromises();
      await view.get("select").setValue("dev-1");
      await view.get("button.primary").trigger("click");
      await flushPromises();
      expect(bridge.chooseFolder).not.toHaveBeenCalled();
      // Several picks leave as one archive and one transfer, not N sends, so the
      // line counts what is being packed — and it appears only when there is
      // something to pack, which one file is not.
      expect(view.get(".bulk-status").text()).toBe("正在打包 3 个文件…");
      expect(bridge.sendFiles).toHaveBeenCalledTimes(1);
      expect(bridge.sendFiles).toHaveBeenCalledWith(["C:/a.txt", "C:/b.txt", "C:/c.txt"], "dev-1");
      finish({ transfer_id: "t1" });
      await flushPromises();
      expect(view.find(".bulk-status").exists()).toBe(false);
    } finally { view.unmount(); }
  });

  it("sends nothing when the file picker is cancelled", async () => {
    // A cancelled picker answers with no paths rather than with an error, and an
    // empty pick is not a send of nothing — there is no archive and no transfer.
    vi.mocked(bridge.chooseFiles).mockClear().mockResolvedValueOnce([]);
    vi.mocked(bridge.sendFiles).mockClear();
    const view = mount(TransfersView, { props: { devices: [device("dev-1", "Laptop")] } });
    try {
      await flushPromises();
      await view.get("select").setValue("dev-1");
      await view.get("button.primary").trigger("click");
      await flushPromises();
      expect(bridge.sendFiles).not.toHaveBeenCalled();
      expect(view.find(".bulk-status").exists()).toBe(false);
    } finally { view.unmount(); }
  });

  it("offers every reachable device as a target, paired or not", async () => {
    // Pairing is deliberately not part of this: a device that is merely on the
    // same network is as good a place to send a file as a paired one, which is
    // what the setting beside it says in words.  What is left out is a device
    // nothing can be sent to — one that is not on this network at all.
    const view = mount(TransfersView, {
      props: {
        devices: [
          device("dev-1", "Laptop"),
          device("dev-2", "Phone", { paired: false }),
          device("dev-3", "Old tower", { connection_state: "offline" }),
          // A row that exists only on the relay: its `connection_state` is the
          // relay's own reading, so 在线 here means the relay can carry a file.
          device("dev-4", "Cousin", { relay: true }),
          // Seen but not connected.  Chat would offer it — an invitation is
          // what dials a discovered peer — and a file may not: the send goes to
          // a peer the transport can reach.
          device("dev-5", "Waking up", { connection_state: "discovered" }),
        ],
      },
    });
    try {
      await flushPromises();
      const options = view.findAll("select option");
      expect(options.map(option => option.text())).toEqual([
        "选择接收设备", "Laptop", "Phone", "Cousin",
      ]);
    } finally { view.unmount(); }
  });

  it("offers an internet-paired device whose relay is up, and says the route is slower", async () => {
    // The reported gap: 文件传输页 could not pick an internet-paired device at
    // all.  The sidecar sends the file over the relay now (chunks cut to a
    // broker message), so the target is offered — while it is the selected one,
    // the page says which route the file will take.
    const view = mount(TransfersView, {
      props: {
        devices: [
          device("relay-1", "Studio away", {
            relay: true, relay_paired: true, relay_online: true, connection_state: "offline",
          }),
          device("relay-2", "Gone since Tuesday", {
            relay: true, relay_paired: true, relay_online: false, connection_state: "offline",
          }),
          // LAN still works over the direct link and needs no warning.
          device("lan-1", "Desk"),
        ],
      },
    });
    try {
      await flushPromises();
      const options = view.findAll("select option");
      expect(options.map(option => option.text())).toEqual([
        "选择接收设备", "Studio away", "Desk",
      ]);
      // A relay the picker cannot reach is not a target: the send would answer
      // NOT_CONNECTED, which is the one thing this picker exists to avoid.
      expect(options.map(option => option.text())).not.toContain("Gone since Tuesday");

      await view.get("select").setValue("relay-1");
      await flushPromises();
      expect(view.get(".transfers-relay-note").text()).toBe(t("经互联网中继传输，速度较慢。"));

      await view.get("select").setValue("lan-1");
      await flushPromises();
      expect(view.find(".transfers-relay-note").exists()).toBe(false);
    } finally { view.unmount(); }
  });

  it("does not call a list with no reachable device 'no device is connected'", async () => {
    // The old sentence described a picker with no devices at all.  With devices
    // listed but none reachable (and no internet route up) it said the same
    // thing, which is a different and false claim.
    const unreachable = mount(TransfersView, {
      props: { devices: [device("old", "Old tower", { connection_state: "offline" })] },
    });
    const empty = mount(TransfersView, { props: { devices: [] } });
    try {
      await flushPromises();
      expect(unreachable.get("select option").text()).toBe(t("没有可用设备"));
      expect(empty.get("select option").text()).toBe(t("没有已连接的设备"));
    } finally {
      unreachable.unmount();
      empty.unmount();
    }
  });

  /** A file is the one thing on this page that cannot be taken back, and the
   *  picker is where the machine it goes to is named. */
  it("offers the target under the name this machine gave it", async () => {
    const view = mount(TransfersView, {
      props: { devices: [device("dev-1", "LIVINGROOM-PC", { note: "客厅主机" })] },
    });
    try {
      await flushPromises();
      const options = view.findAll("select option");
      expect(options).toHaveLength(2);
      expect(options[1].text()).toBe("客厅主机");
      expect(options[1].text()).not.toContain("LIVINGROOM-PC");
    } finally {
      view.unmount();
    }
  });

  it("stages a dropped file, sends it to the named device, and hands the paths back", async () => {
    // Shared module mocks: an earlier case's picker call and send would
    // otherwise be counted here.
    vi.mocked(bridge.chooseFiles).mockClear();
    vi.mocked(bridge.sendFiles).mockClear().mockResolvedValueOnce({ transfer_id: "t1" } as any);
    const view = mount(TransfersView, {
      props: {
        devices: [device("dev-1", "Laptop")],
        dropped: ["C:/Users/me/Desktop/report.pdf"],
      },
    });
    try {
      await flushPromises();
      // The drop answered the picker and nothing else: the picker is not
      // reopened, and nothing goes out while no device is named.
      expect(bridge.chooseFiles).not.toHaveBeenCalled();
      expect(view.get(".staged-drop").text()).toContain("已拖入 1 个文件");
      // The name is the path's last segment, because that is what the file is
      // called everywhere else in this page.
      expect(view.get(".staged-drop-names").text()).toBe("report.pdf");
      expect(view.get(".staged-drop button.primary").attributes("disabled")).toBeDefined();
      expect(bridge.sendFiles).not.toHaveBeenCalled();

      await view.get("select").setValue("dev-1");
      await view.get(".staged-drop button.primary").trigger("click");
      await flushPromises();
      expect(bridge.sendFiles).toHaveBeenCalledTimes(1);
      expect(bridge.sendFiles).toHaveBeenCalledWith(["C:/Users/me/Desktop/report.pdf"], "dev-1");
      // Once it has the paths the window must forget them, or coming back to
      // this page would stage a drop that has already been sent.
      expect(view.emitted("dropped")).toHaveLength(1);
      expect(view.find(".staged-drop").exists()).toBe(false);
    } finally { view.unmount(); }
  });

  it("stages a drop that arrives after the page is already open", async () => {
    const view = mount(TransfersView, { props: { devices: [device("dev-1", "Laptop")] } });
    try {
      await flushPromises();
      expect(view.find(".staged-drop").exists()).toBe(false);
      await view.setProps({ dropped: ["C:/late.txt"] });
      await flushPromises();
      expect(view.get(".staged-drop").text()).toContain("late.txt");
    } finally { view.unmount(); }
  });

  it("stops polling while the window is not on screen, and reads at once when it comes back", async () => {
    // The poll runs once a second and reads the whole page.  A window that is
    // minimized or behind another one has nobody looking at the answer, which
    // is the rule the overview's own two timers already keep — and coming back
    // is the moment the rows are looked at again, so it is read then rather
    // than a second later.
    vi.useFakeTimers();
    vi.mocked(bridge.transfers).mockClear();
    const hide = async (hidden: boolean) => {
      Object.defineProperty(document, "hidden", { value: hidden, configurable: true });
      document.dispatchEvent(new Event("visibilitychange"));
      await flushPromises();
    };
    const view = mount(TransfersView);
    try {
      await flushPromises();
      const reads = vi.mocked(bridge.transfers).mock.calls.length;
      await vi.advanceTimersByTimeAsync(3000);
      expect(vi.mocked(bridge.transfers).mock.calls.length).toBeGreaterThan(reads);
      // Away: the timer keeps running, the reads do not.
      await hide(true);
      const before = vi.mocked(bridge.transfers).mock.calls.length;
      await vi.advanceTimersByTimeAsync(5000);
      expect(vi.mocked(bridge.transfers).mock.calls.length).toBe(before);
      // Back: read immediately, without waiting out an interval.
      await hide(false);
      expect(vi.mocked(bridge.transfers).mock.calls.length).toBe(before + 1);
    } finally {
      view.unmount();
      Object.defineProperty(document, "hidden", { value: false, configurable: true });
      vi.useRealTimers();
    }
  });

  it("tells a failed record what it needs to say, and copies the same lines", async () => {
    // A failed row said what went wrong in its badge and offered 重试, and
    // nothing else: not the peer, not the time, not the path.  Those are the
    // four things anyone asking "why did this not arrive?" needs in order to ask
    // a second person.  See U138.
    vi.mocked(bridge.transfers).mockResolvedValue({
      active: [],
      history: [
        { id: "bad", filename: "failed.bin", direction: "up", status: "failed", reason: "timeout",
          size: 2048, timestamp: 1700000001, peer_id: "p1", path: "C:/out/failed.bin" },
        { id: "ok", filename: "sent.txt", direction: "up", status: "completed",
          size: 10, timestamp: 1700000002, peer_id: "p1" },
      ],
      speed_test: {},
    } as any);
    const view = mount(TransfersView, { props: { devices: [device("p1", "Studio")] as any } });
    try {
      await flushPromises();
      // Only the failed row has anything to explain.
      expect(view.findAll('[aria-label="详情"]')).toHaveLength(1);
      await view.get('[aria-label="详情"]').trigger("click");
      await flushPromises();
      const detail = view.get(".transfer-detail");
      expect(detail.text()).toContain("对端：Studio");
      expect(detail.text()).toContain("原因：传输超时");
      expect(detail.text()).toContain("路径：C:/out/failed.bin");
      expect(detail.text()).toContain("方向：发送");
      // The button writes the block it is showing, not a second summary.
      await detail.get('[aria-label="复制诊断"]').trigger("click");
      await flushPromises();
      // Closed again on the second press.
      await view.get('[aria-label="详情"]').trigger("click");
      await flushPromises();
      expect(view.find(".transfer-detail").exists()).toBe(false);
    } finally { view.unmount(); }
  });
});


describe("the pack behind a folder send", () => {
  /** The run the sidecar reports while it zips a folder, before any transfer
   * exists.  A few gigabytes used to be one sentence — 正在打包 — with nothing
   * behind it.  See U131/U132. */
  function packing(overrides: Record<string, unknown> = {}) {
    return {
      label: "Photos",
      files_done: 0,
      files_total: 40,
      bytes_done: 0,
      bytes_total: 3 * 1024 * 1024,
      done: false,
      ...overrides,
    };
  }

  it("says how much the folder is before a byte of it is packed", async () => {
    const view = mount(TransfersView, { props: { packing: packing() as any } });
    try {
      await flushPromises();
      // Count and size: the two numbers that say whether to wait or go and do
      // something else.
      expect(view.get(".packing-status").text()).toBe("正在打包 40 个文件 · 共 3.0 MB");
      // A progressbar, not a live region: the value changes several times a
      // second and must not be read out several times a second.
      const bar = view.get(".packing-status");
      expect(bar.attributes("role")).toBe("progressbar");
      expect(bar.attributes("aria-valuenow")).toBe("0");
      expect(bar.attributes("aria-valuemax")).toBe("40");
      expect(bar.attributes("aria-valuetext")).toBe("正在打包 40 个文件 · 共 3.0 MB");
      // Nothing has been archived yet, so the bar is empty rather than a quarter
      // full on a byte count the archive has not reached.
      expect(view.get(".packing-status-bar").attributes("style")).toContain("width: 0%");
    } finally { view.unmount(); }
  });

  it("counts the files in as they go, and fills the bar with the same reading", async () => {
    const view = mount(TransfersView, { props: { packing: packing({ files_done: 10, bytes_done: 1024 }) as any } });
    try {
      await flushPromises();
      expect(view.get(".packing-status").text()).toBe("已打包 10/40");
      expect(view.get(".packing-status").attributes("aria-valuenow")).toBe("10");
      // The bar and the text are the same number, not two readings that can
      // disagree on screen.
      expect(view.get(".packing-status-bar").attributes("style")).toContain("width: 25%");
    } finally { view.unmount(); }
  });

  it("takes the line away when the run is over", async () => {
    for (const running of [packing({ done: true }), packing({ files_total: 0 }), null]) {
      const view = mount(TransfersView, { props: { packing: running as any } });
      try {
        await flushPromises();
        // `done` is what the sidecar says about a pack that failed too, so a
        // stale line cannot outlive the run that raised it.
        expect(view.find(".packing-status").exists()).toBe(false);
        expect(view.find(".bulk-status").exists()).toBe(false);
      } finally { view.unmount(); }
    }
  });
});
