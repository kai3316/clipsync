import { flushPromises, mount, type VueWrapper } from "@vue/test-utils";
import { describe, expect, it, vi } from "vitest";
import App from "../src/App.vue";
import { bridge } from "../src/api/bridge";
import { setLocale, t } from "../src/i18n";

// The settings page is one tab of the shell, so mounting it means mounting the
// whole window; this is the same quiet bridge the app suite uses, kept local so
// this file can own the 1.4.7 file-retention rows without touching app.test.ts.
if (!globalThis.localStorage) {
  const values = new Map<string, string>();
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: {
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => { values.set(key, String(value)); },
      removeItem: (key: string) => { values.delete(key); },
      clear: () => { values.clear(); },
    },
  });
}

const defaultOverview = vi.hoisted(() => ({
  connected_count: 0, paired_count: 0, discovered_count: 0, connected_names: [],
  history_count: 0, history_today: 0, history_pinned: 0, history_images: 0,
  active_transfers: 0, transfer_completed: 0, discovering: false, visible: false,
  sync_enabled: false, web_enabled: false, uptime_seconds: 0, local_ip: "",
  port: 8765, platform: "Windows", version: "test", network_type: "lan",
  network_detail: "", recent_items: [],
}));

vi.mock("../src/api/bridge", () => ({
  inDesktop: () => true,
  bridge: {
    subscribe: vi.fn().mockResolvedValue(() => {}),
    status: vi.fn().mockResolvedValue({
      version: "test", health: "ready", device_name: "Local",
      session_id: "s", seq: 0, sync_state: "not_started",
    }),
    overview: vi.fn().mockResolvedValue(defaultOverview),
    devices: vi.fn().mockResolvedValue({ items: [] }),
    scanDevices: vi.fn().mockResolvedValue({ enabled: true, visible: true }),
    history: vi.fn().mockResolvedValue({
      session_id: "s", seq: 0, offset: 0, total: 0, items: [], has_history: false,
    }),
    quit: vi.fn(),
    minimize: vi.fn().mockResolvedValue(null),
    settings: vi.fn().mockResolvedValue({ settings: { device_name: "Local" } }),
    pauseSync: vi.fn().mockResolvedValue({ enabled: false, until: 0 }),
    resumeSync: vi.fn().mockResolvedValue({ enabled: true }),
    setSyncEnabled: vi.fn().mockResolvedValue({ enabled: true }),
    updateSettings: vi.fn().mockResolvedValue({}),
    updateAiProfiles: vi.fn().mockResolvedValue({}),
    autostartStatus: vi.fn().mockResolvedValue(false),
    aiProfiles: vi.fn().mockResolvedValue({ tools: [], enabled: [], custom_paths: [] }),
    internetPairingStatus: vi.fn().mockResolvedValue({ peers: [], enabled: true }),
    enterInternetPairingCode: vi.fn().mockResolvedValue({ peer_id: "", waiting: true }),
    relayDeliveryStatus: vi.fn().mockResolvedValue({ pending: 0, items: [] }),
    testRelayBrokers: vi.fn().mockResolvedValue({ results: [], reachable: 0, total: 0 }),
    chatDevices: vi.fn().mockResolvedValue({ devices: [] }),
    chatSessions: vi.fn().mockResolvedValue({ sessions: [], muted: [] }),
    chatMessages: vi.fn().mockResolvedValue({ messages: [] }),
    phoneChatList: vi.fn().mockResolvedValue({ messages: [], last_id: 0 }),
    phoneChatSend: vi.fn().mockResolvedValue({ ok: true }),
    phoneChatRead: vi.fn().mockResolvedValue({ ok: true }),
    companionRemoteStatus: vi.fn().mockResolvedValue({ enabled: true, token_set: true }),
    companionRemoteConfigure: vi.fn().mockResolvedValue({
      enabled: true, mode: "readonly", brokers: [], default_brokers: [], page_url: "",
      token_set: true, connected: false, broker: "", phone_online: false, phone_id: "",
      last_seen: 0, rx: 0, tx: 0, error: "",
    }),
    markChatRead: vi.fn().mockResolvedValue({ ok: true }),
    inviteChat: vi.fn().mockResolvedValue({ chat_session_id: null, connecting: true }),
    aiLocal: vi.fn().mockResolvedValue({ entries: [], roots: [] }),
    aiInventory: vi.fn(),
    aiPreview: vi.fn(),
    aiPull: vi.fn(),
    translate: vi.fn(),
    readHistoryText: vi.fn(),
    previewHistoryEntry: vi.fn().mockResolvedValue({ kind: "", image: "", width: 0, height: 0, files: [], total: 0 }),
    openHistoryLink: vi.fn().mockResolvedValue({ opened: true, url: "https://example.com" }),
    requestEntryFiles: vi.fn().mockResolvedValue({ requested: true }),
    companionStatus: vi.fn().mockResolvedValue({
      enabled: false, port: 8765, running: false, state: "off", access_url: null,
    }),
    configureCompanion: vi.fn(),
    chooseFile: vi.fn(),
    chooseFolder: vi.fn().mockResolvedValue(null),
    shareFileToPhone: vi.fn().mockResolvedValue({ ok: true, name: "notes.txt", path: "C:/share/notes.txt", size: 5 }),
    favorites: vi.fn().mockResolvedValue({
      items: [], total: 0, offset: 0, groups: [], session_id: "s", seq: 0,
    }),
    listBackups: vi.fn().mockResolvedValue({ backups: [] }),
    restoreBackup: vi.fn(),
    createBackup: vi.fn().mockResolvedValue({ backup_path: "C:/b/new.zip" }),
    exportHistory: vi.fn().mockResolvedValue({ filename: "history.json", filepath: "C:/b/history.json" }),
    chooseSaveFile: vi.fn(),
    importHistory: vi.fn().mockResolvedValue({ ok: true, imported: 0 }),
    confirmPairing: vi.fn().mockResolvedValue({ paired: false, status: "confirmed_waiting" }),
    unpairDevice: vi.fn().mockResolvedValue({ accepted: true }),
    setDeviceNote: vi.fn().mockResolvedValue({ ok: true }),
    renameInternetPeer: vi.fn().mockResolvedValue({ ok: true }),
    unpairInternetPeer: vi.fn().mockResolvedValue({ ok: true }),
    generateInternetPairingCode: vi.fn().mockResolvedValue({ code: "ABCD-EFGH-IJKL" }),
    connectDevice: vi.fn().mockResolvedValue({ accepted: true }),
    disconnectDevice: vi.fn().mockResolvedValue({ disconnected: true }),
    forgetDevice: vi.fn().mockResolvedValue({ forgotten: true }),
    offerDeviceUpdate: vi.fn().mockResolvedValue({ sent: true, reason: "accepted" }),
    fetchDeviceUpdate: vi.fn().mockResolvedValue({ sent: true }),
    restoreDevice: vi.fn().mockResolvedValue({ restored: true }),
    purgeDevice: vi.fn().mockResolvedValue({ purged: true }),
    testDevice: vi.fn(),
    deviceCerts: vi.fn().mockResolvedValue({ devices: [] }),
    retrustDevice: vi.fn().mockResolvedValue({ trusted: true }),
    sendUrl: vi.fn().mockResolvedValue({ sent: true, device_id: "p" }),
    pushText: vi.fn().mockResolvedValue({ ok: true, len: 5, sent: true }),
    readLogs: vi.fn().mockResolvedValue({ logs: [], problems: [] }),
    exportLogs: vi.fn().mockResolvedValue({ path: "C:/logs/clipsync.log", bytes: 12 }),
    restartApp: vi.fn().mockResolvedValue(null),
    factoryReset: vi.fn().mockResolvedValue(null),
    diagnosticsReport: vi.fn().mockResolvedValue({
      v2: true, summary: "ok", checks: [], groups: {}, discovery_running: false,
      server_running: true, connected_count: 0, paired_count: 0,
      web_companion_running: false, web_port: 8080, lan_ip: "", os: "Windows", version: "test",
    }),
    diagnosticsRequest: vi.fn().mockResolvedValue({ ok: true }),
    updateCheck: vi.fn().mockResolvedValue({ available: false, latest: "", current: "test", url: "" }),
    updateStatus: vi.fn().mockResolvedValue({ state: { phase: "idle", fraction: 0, downloaded: 0, total: 0, error: "", version: "", path: "" } }),
    updateDownload: vi.fn().mockResolvedValue({ ok: true, started: true, error: null }),
    updateOpenFolder: vi.fn().mockResolvedValue({ ok: true }),
    updateInstall: vi.fn().mockResolvedValue({ ok: true, installed: false, reason: "up_to_date" }),
    updateInstallReady: vi.fn().mockResolvedValue({ ok: true, installed: false, reason: "up_to_date" }),
    updateInstallUnverified: vi.fn().mockResolvedValue({ ok: true, installed: true }),
    syncFavorites: vi.fn().mockResolvedValue({ ok: true, sent: 0, applied: 0, skipped: 0 }),
    openDataFolder: vi.fn().mockResolvedValue({ ok: true, folder: "C:/data" }),
    openAboutLink: vi.fn().mockResolvedValue({ ok: true, url: "https://github.com/kai3316/clipsync" }),
    onMenuAction: vi.fn().mockResolvedValue(() => {}),
    onFileDrop: vi.fn().mockResolvedValue(() => {}),
    onHotkey: vi.fn().mockResolvedValue(() => {}),
    setHotkeys: vi.fn().mockResolvedValue([]),
    transfers: vi.fn().mockResolvedValue({ active: [], history: [], speed_test: {} }),
    sendFiles: vi.fn().mockResolvedValue({ transfer_id: "t1" }),
    sendChatFile: vi.fn().mockResolvedValue({ ok: true, transfer_id: "chat-1" }),
    companionQr: vi.fn().mockResolvedValue({ ok: true, url: "", qr: "" }),
    companionRemoteQr: vi.fn().mockResolvedValue({ ok: true, url: "", qr: "" }),
    discoveryStatus: vi.fn().mockResolvedValue({ enabled: true, visible: true }),
    setDiscoveryEnabled: vi.fn().mockResolvedValue({ enabled: false, visible: true }),
    setDiscoveryVisible: vi.fn().mockResolvedValue({ enabled: true, visible: false }),
    copyHistory: vi.fn().mockResolvedValue({ copied: true }),
    copyText: vi.fn().mockResolvedValue({ copied: true }),
    injectPaste: vi.fn().mockResolvedValue({ ok: true }),
    hideMainAndPaste: vi.fn().mockResolvedValue({ ok: true }),
    openQuickPaste: vi.fn().mockResolvedValue({ ok: true }),
    preparePasteEntry: vi.fn().mockResolvedValue({ requested: true }),
    cancelPasteEntry: vi.fn().mockResolvedValue({ cancelled: 1 }),
    onSidecarEvent: vi.fn().mockResolvedValue(() => {}),
    deleteHistory: vi.fn().mockResolvedValue({ deleted: true }),
    batchPinHistory: vi.fn().mockResolvedValue({ updated: 1 }),
    batchDeleteHistory: vi.fn().mockResolvedValue({ deleted: 1 }),
    batchFavoriteHistory: vi.fn().mockResolvedValue({ added: 1, ids: ["f1"] }),
    clearHistory: vi.fn().mockResolvedValue({ cleared: 1 }),
  },
}));

/** Open the settings page on its 文件 card, where the retention rows live. */
async function openFilesCard(app: VueWrapper) {
  await app.get(`[aria-label="${t("设置")}"]`).trigger("click");
  await flushPromises();
  await app.findAll(".settings-sections button")
    .find(chip => chip.text() === t("文件"))!.trigger("click");
  await flushPromises();
}

const input = (app: VueWrapper, label: string) => app.get(`[aria-label="${label}"]`);
const save = async (app: VueWrapper) => {
  // Once a save lands the footer button reads 已保存 until something changes
  // again; both labels are the same submit control.
  const labels = [t("保存设置"), t("已保存")];
  const button = app.findAll("button").find(node => labels.includes(node.text()));
  if (!button) throw new Error("no save button");
  await button.trigger("submit");
  await flushPromises();
};

describe("the file retention and auto-fetch settings", () => {
  it("draws the shipped defaults for a config that never stored them", async () => {
    setLocale("zh-CN");
    vi.clearAllMocks();
    vi.mocked(bridge.settings).mockResolvedValue({ settings: { device_name: "Local" } } as any);
    vi.mocked(bridge.updateSettings).mockResolvedValue({} as any);
    const app = mount(App);
    try {
      await flushPromises();
      await openFilesCard(app);
      // A legacy config reads as the sidecar's defaults: auto-fetch on, keep
      // seven days, 40 GB cache, and the 15 GiB single-file/batch ceiling.
      expect((input(app, t("局域网复制文件时自动取回（完成后直接 Ctrl+V 粘贴）")).element as HTMLInputElement).checked).toBe(true);
      expect((input(app, t("下载文件保留天数")).element as HTMLInputElement).value).toBe("7");
      expect((input(app, t("文件缓存上限（GB）")).element as HTMLInputElement).value).toBe("40");
      expect((input(app, t("单个文件大小上限")).element as HTMLInputElement).value).toBe("15360");
      // The copy says what is cleaned and where auto-fetch applies.
      expect(app.text()).toContain("只清理 ClipSync 自己下载的文件");
      expect(app.text()).toContain("仅在局域网直连且已配对时自动取回");
      expect(app.text()).toContain("15 GiB");

      // Saving without touching them sends those defaults, so a first visit
      // never writes a policy the user did not choose.
      await save(app);
      expect(bridge.updateSettings).toHaveBeenLastCalledWith(expect.objectContaining({
        clipboard_auto_fetch: true,
        file_retention_days: 7,
        file_cache_max_gb: 40,
        max_file_mb: 15360,
      }));
      expect(app.text()).toContain(t("所有更改都已保存"));
    } finally {
      app.unmount();
      vi.mocked(bridge.settings).mockResolvedValue({ settings: { device_name: "Local" } } as any);
      setLocale("zh-CN");
    }
  });

  it("loads stored values and saves changed ones through the existing save flow", async () => {
    setLocale("zh-CN");
    vi.clearAllMocks();
    vi.mocked(bridge.settings).mockResolvedValue({ settings: {
      device_name: "Local",
      clipboard_auto_fetch: false,
      file_retention_days: 30,
      file_cache_max_gb: 128,
    } } as any);
    vi.mocked(bridge.updateSettings).mockResolvedValue({} as any);
    const app = mount(App);
    try {
      await flushPromises();
      await openFilesCard(app);
      const autoFetch = input(app, t("局域网复制文件时自动取回（完成后直接 Ctrl+V 粘贴）"));
      expect((autoFetch.element as HTMLInputElement).checked).toBe(false);
      expect((input(app, t("下载文件保留天数")).element as HTMLInputElement).value).toBe("30");
      expect((input(app, t("文件缓存上限（GB）")).element as HTMLInputElement).value).toBe("128");

      await autoFetch.setValue(true);
      await input(app, t("下载文件保留天数")).setValue("10");
      await input(app, t("文件缓存上限（GB）")).setValue("64");
      await flushPromises();
      expect(app.text()).toContain(t("有未保存的更改"));
      await save(app);
      expect(bridge.updateSettings).toHaveBeenLastCalledWith(expect.objectContaining({
        clipboard_auto_fetch: true,
        file_retention_days: 10,
        file_cache_max_gb: 64,
      }));
      // What was saved is what the boxes hold.
      expect((input(app, t("下载文件保留天数")).element as HTMLInputElement).value).toBe("10");
      expect((input(app, t("文件缓存上限（GB）")).element as HTMLInputElement).value).toBe("64");
      expect(app.text()).toContain(t("所有更改都已保存"));
    } finally {
      app.unmount();
      vi.mocked(bridge.settings).mockResolvedValue({ settings: { device_name: "Local" } } as any);
      setLocale("zh-CN");
    }
  });

  it("keeps zero as a real value: no age cleanup and no cache ceiling", async () => {
    setLocale("zh-CN");
    vi.clearAllMocks();
    vi.mocked(bridge.settings).mockResolvedValue({ settings: { device_name: "Local" } } as any);
    vi.mocked(bridge.updateSettings).mockResolvedValue({} as any);
    const app = mount(App);
    try {
      await flushPromises();
      await openFilesCard(app);
      await input(app, t("下载文件保留天数")).setValue("0");
      await input(app, t("文件缓存上限（GB）")).setValue("0");
      await save(app);
      expect(bridge.updateSettings).toHaveBeenLastCalledWith(expect.objectContaining({
        file_retention_days: 0,
        file_cache_max_gb: 0,
      }));
      expect((input(app, t("下载文件保留天数")).element as HTMLInputElement).value).toBe("0");
      expect((input(app, t("文件缓存上限（GB）")).element as HTMLInputElement).value).toBe("0");
    } finally {
      app.unmount();
      vi.mocked(bridge.settings).mockResolvedValue({ settings: { device_name: "Local" } } as any);
      setLocale("zh-CN");
    }
  });

  it("clamps both numbers to the sidecar's bounds instead of failing the whole save", async () => {
    setLocale("zh-CN");
    vi.clearAllMocks();
    vi.mocked(bridge.settings).mockResolvedValue({ settings: { device_name: "Local" } } as any);
    vi.mocked(bridge.updateSettings).mockResolvedValue({} as any);
    const app = mount(App);
    try {
      await flushPromises();
      await openFilesCard(app);
      await input(app, t("下载文件保留天数")).setValue("99999");
      await input(app, t("文件缓存上限（GB）")).setValue("999999");
      await save(app);
      expect(bridge.updateSettings).toHaveBeenLastCalledWith(expect.objectContaining({
        file_retention_days: 3650,
        file_cache_max_gb: 10000,
      }));
      expect((input(app, t("下载文件保留天数")).element as HTMLInputElement).value).toBe("3650");
      expect((input(app, t("文件缓存上限（GB）")).element as HTMLInputElement).value).toBe("10000");

      await input(app, t("下载文件保留天数")).setValue("-5");
      await input(app, t("文件缓存上限（GB）")).setValue("-1");
      await save(app);
      expect(bridge.updateSettings).toHaveBeenLastCalledWith(expect.objectContaining({
        file_retention_days: 0,
        file_cache_max_gb: 0,
      }));
    } finally {
      app.unmount();
      vi.mocked(bridge.settings).mockResolvedValue({ settings: { device_name: "Local" } } as any);
      setLocale("zh-CN");
    }
  });

  it("names the rows in English when the window is in English", async () => {
    setLocale("en");
    vi.clearAllMocks();
    // The app applies the stored language on mount, so an English window needs
    // the stored setting to say en.
    vi.mocked(bridge.settings).mockResolvedValue({ settings: { device_name: "Local", language: "en" } } as any);
    vi.mocked(bridge.updateSettings).mockResolvedValue({} as any);
    const app = mount(App);
    try {
      await flushPromises();
      await openFilesCard(app);
      expect(app.find('[aria-label="Keep downloaded files for (days)"]').exists()).toBe(true);
      expect(app.find('[aria-label="File cache limit (GB)"]').exists()).toBe(true);
      expect(app.text()).toContain("Fetch copied files automatically on the local network");
      expect(app.text()).toContain("Only files ClipSync itself downloaded are cleaned up");
    } finally {
      app.unmount();
      vi.mocked(bridge.settings).mockResolvedValue({ settings: { device_name: "Local" } } as any);
      setLocale("zh-CN");
    }
  });
});
