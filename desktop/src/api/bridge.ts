import { invoke, isTauri } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { getCurrentWebview, type DragDropEvent } from "@tauri-apps/api/webview";
import { t } from "../i18n";
import type { AppStatus, ChatMessagesPage, ChatSessionsPage, Device, DeviceCertificate, DeviceProbeResult, DiagnosticAction, DiagnosticsReport, Favorite, FavoritesPage, HistoryPage, HistoryPreview, InternetPairingStatus, MacosPermissions, Overview, QuickPasteChooseResult, QuickPasteSettings, RelayTestResult, Settings, SidecarEvent, TransferProgressSettings, TransferProgressSnapshot, TransfersPage, UpdateCheckResult, UpdateDownloadResult, UpdateInstallResult, UpdateOpenFolderResult, UpdateStatusResult } from "./types";

export function inDesktop(): boolean {
  return isTauri();
}

/** The surfaces the native tray can ask this window to open. */
export type MenuAction = "about" | "qr" | "send-url" | "settings" | "export-logs" | "check-update";

/** The remote-access tunnel that carries the phone page when LAN is unreachable. */
export interface PhoneChatMessage {
  id: number;
  sender: "phone" | "desktop";
  text: string;
  ts: number;
  read: boolean;
}

export interface CompanionRemoteStatus {
  enabled: boolean;
  /** The companion HTTP service the tunnel proxies; remote is useless off.
   *  Optional because an older sidecar does not send it. */
  companion_running?: boolean;
  token_set: boolean;
  mode: "readonly" | "full";
  brokers: string[];
  /** What "restore defaults" restores; the sidecar owns the list. */
  default_brokers: string[];
  page_url: string;
  connected: boolean;
  broker: string;
  phone_online: boolean;
  phone_id: string;
  last_seen: number;
  rx: number;
  tx: number;
  error: string;
}

/** Every one, so the listener and its test cannot miss a new entry. */
export const MENU_ACTIONS: readonly MenuAction[] = [
  "about", "qr", "send-url", "settings", "export-logs", "check-update",
];

async function command<T>(name: string, args?: Record<string, unknown>): Promise<T> {
  if (!inDesktop()) {
    throw { code: "NATIVE_HOST_REQUIRED", message: t("请在 ClipSync 桌面窗口中打开"), retryable: false };
  }
  return invoke<T>(name, args);
}

function batchIds(entryIds: string[]): string[] {
  const ids = [...new Set(entryIds)];
  if (!ids.length || ids.length > 100 || ids.some((id) => typeof id !== "string" || !id.trim())) {
    throw { code: "INVALID_BATCH", message: t("请选择 1 至 100 条有效记录"), retryable: false };
  }
  return ids;
}

export function requireAiSuccess(result: Record<string, unknown>): Record<string, unknown> {
  if (result.ok === false) {
    throw { code: "AI_OPERATION_FAILED", message: String(result.error || t("AI 配置操作失败")), retryable: false };
  }
  return result;
}

export function requireAiPull(result: Record<string, unknown>): Record<string, unknown> {
  requireAiSuccess(result);
  if (typeof result.requested !== "number" || !Number.isInteger(result.requested) || result.requested <= 0) {
    throw { code: "AI_PULL_REJECTED",
      message: Array.isArray(result.errors) && result.errors.length
        ? result.errors.map(String).join(", ") : t("未发送任何配置拉取请求"),
      retryable: false };
  }
  return result;
}

export const bridge = {
  favorites: (query: string, group: string, offset: number, limit: number) =>
    command<FavoritesPage>("list_favorites", { query, group, offset, limit }),
  favorite: (favoriteId: string) => command<{ favorite: Favorite }>("get_favorite", { favoriteId }),
  /** Add a favourite.  Without `force` a body already in the library comes
   *  back as `duplicate` with no `favorite`: the caller decides whether the
   *  second copy is wanted, because the same snippet under two titles is
   *  something readers do on purpose. */
  addFavorite: (title: string, content: string, group: string, force = false) =>
    command<{ favorite: Favorite | null; duplicate?: { id: string; title: string; group: string } | null }>(
      "add_favorite", { title, content, group, force }),
  updateFavorite: (favoriteId: string, title: string, content: string, group: string, position: number) =>
    command<{ favorite: Favorite }>("update_favorite", { favoriteId, title, content, group, position }),
  // One gesture that moves several favourites is one request, so the other
  // surfaces see the finished order rather than each row of it.  The ids go in
  // their new order and the positions come back decided by the host, which is
  // the only party that knows the whole library.
  reorderFavorites: (favoriteIds: string[]) =>
    command<{ moved: number }>("reorder_favorites", { favoriteIds }),
  deleteFavorite: (favoriteId: string) => command<{ deleted: boolean }>("delete_favorite", { favoriteId }),
  /** Delete a selection as one call: `ids` is what actually went, which is what
   *  an editor left open on one of them needs to know. */
  deleteFavorites: (favoriteIds: string[]) =>
    command<{ deleted: number; ids: string[] }>("batch_delete_favorites", { favoriteIds }),
  copyFavorite: (favoriteId: string) => command<{ copied: boolean }>("copy_favorite", { favoriteId }),
  createFavoriteGroup: (name: string) =>
    command<{ groups: string[] }>("create_favorite_group", { name }),
  renameFavoriteGroup: (name: string, renameTo: string) =>
    command<{ renamed: number; groups: string[] }>("rename_favorite_group", { name, renameTo }),
  deleteFavoriteGroup: (name: string, purge = false) =>
    command<{ moved: number; removed: number; removed_ids: string[]; groups: string[] }>(
      "delete_favorite_group", { name, purge }),
  exportFavorites: (format: string) =>
    command<{ filepath: string; filename: string; count: number; format: string }>(
      "export_favorites", { format }),
  /** Add the favourites in a file the reader picked, keeping the ones already
   *  here: `added` is what landed, `skipped` what the library already held. */
  importFavorites: (path: string) =>
    command<{ added: number; skipped: number; total: number }>("import_favorites", { path }),
  /** Send this machine's library to one device and apply the library it sends
   *  back, as one exchange: `sent` and `applied` are what moved in each
   *  direction, `skipped` what the other side already held.  The peer id is the
   *  device the reader picked; the sidecar owns both ends of the exchange. */
  syncFavorites: (peerId: string) =>
    command<{ ok: boolean; sent: number; applied: number; skipped: number }>(
      "sync_favorites", { peerId }),
  status: () => command<AppStatus>("get_app_status"),
  history: (query: string, offset: number, limit: number, kind: string, sort: string) =>
    command<HistoryPage>("list_history", { query, offset, limit, kind, sort }),
  devices: () => command<{ items: Device[] }>("list_devices"),
  /** Ask the LAN who is here, then read the device list: what the refresh
   *  button calls.  The sidecar announces this device, queries the network and
   *  waits for the answers (about a second), so the list read immediately
   *  afterwards is one that was just asked for rather than whatever the last
   *  background round left behind.  Answers with the discovery flags — a scan
   *  with discovery switched off changes nothing, and says so — and the
   *  refreshed rows arrive through `devices.changed`. */
  scanDevices: () => command<{ enabled: boolean; visible: boolean }>("scan_devices"),
  setDeviceNote: (deviceId: string, note: string) => command<{ ok: boolean }>("set_device_note", { deviceId, note }),
  /** Dial an address the user typed when discovery found nothing.  The peer is
   *  still authenticated by the ordinary handshake and pairing flow. */
  manualConnect: (address: string, port: number) =>
    command<Record<string, unknown>>("manual_connect", { address, port }),
  connectDevice: (deviceId: string) => command<{ accepted: boolean }>("connect_device", { deviceId }),
  disconnectDevice: (deviceId: string) => command<{ disconnected: boolean }>("disconnect_device", { deviceId }),
  forgetDevice: (deviceId: string) => command<{ forgotten: boolean }>("forget_device", { deviceId }),
  /** Tell a device on an older build that this one has a newer one, and offer
   *  it the cached installer.  Needs no pairing: the peer answers with a
   *  request for the asset, and the bytes it gets are checked against the
   *  published release digest before they can be installed.
   *
   *  The installer is the one this machine's own upgrade downloaded and kept,
   *  so the click either sends it or fails; nothing here downloads anything.
   *  A machine with nothing installed from this feature yet is refused with
   *  `update.no_asset`, and the row says so.
   *
   *  `reason` is the sidecar's word for what the peer did with the offer, and
   *  it is what the row reports: "accepted" when the peer asked for the asset
   *  (the transfer follows on its own), "not_newer" / "other_platform" when it
   *  declined, "no_asset" and "send_failed" when this side could not serve, and
   *  "no_answer" when the peer said nothing at all — an older build with no
   *  answer frame.  The click used to report that a frame had left this machine,
   *  which was equally true of an offer the peer threw away. */
  offerDeviceUpdate: (deviceId: string) =>
    command<{ sent: boolean; reason: string }>("offer_device_update", { deviceId }),
  /** Ask a device on a newer build to send this one its installer, which is
   *  verified against the published release digest and then staged for install.
   *  The same exchange as `offerDeviceUpdate`, started from the older device —
   *  which is the one with a reason to click. */
  fetchDeviceUpdate: (deviceId: string) =>
    command<{ sent: boolean }>("fetch_device_update", { deviceId }),
  restoreDevice: (deviceId: string) => command<{ restored: boolean }>("restore_device", { deviceId }),
  purgeDevice: (deviceId: string) => command<{ purged: boolean }>("purge_device", { deviceId }),
  testDevice: (deviceId: string) => command<DeviceProbeResult>("test_device", { deviceId }),
  deviceCerts: () => command<{ devices: DeviceCertificate[] }>("device_certs"),
  retrustDevice: (deviceId: string) => command<{ trusted: boolean }>("device_retrust", { deviceId }),
  sendUrl: (deviceId: string, url: string) =>
    command<{ sent: boolean; device_id: string }>("send_url", { deviceId, url }),
  pushText: (text: string) =>
    command<{ ok: boolean; len: number; sent: boolean }>("push_text", { text }),
  discoveryStatus: () => command<{ enabled: boolean; visible: boolean }>("discovery_status"),
  setDiscoveryEnabled: (enabled: boolean) =>
    command<{ enabled: boolean; visible: boolean }>("set_discovery_enabled", { enabled }),
  setDiscoveryVisible: (enabled: boolean) =>
    command<{ enabled: boolean; visible: boolean }>("set_discovery_visible", { enabled }),
  settings: () => command<Settings>("get_settings"),
  // `access_url` carries the token and goes null once it is cleared, while
  // `url` is the same address without one — the address a phone opens when the
  // companion is deliberately serving token-free.
  companionStatus: () => command<{ enabled: boolean; port: number; running: boolean; state: string; access_url: string | null; url: string | null; remote: CompanionRemoteStatus }>("companion_status"),
  companionRemoteStatus: () => command<CompanionRemoteStatus>("companion_remote_status"),
  companionRemoteConfigure: (values: {
    enabled?: boolean;
    brokers?: string[];
    rotateToken?: boolean;
    clearToken?: boolean;
    pageUrl?: string;
    mode?: "readonly" | "full";
  }) => command<CompanionRemoteStatus>("companion_remote_configure", {
    enabled: values.enabled,
    brokers: values.brokers,
    rotateToken: values.rotateToken,
    clearToken: values.clearToken,
    pageUrl: values.pageUrl,
    mode: values.mode,
  }),
  companionRemoteQr: (pageUrl?: string) =>
    command<{ ok: boolean; url: string | null; qr: string | null; error?: string }>(
      "companion_remote_qr",
      { pageUrl },
    ),
  phoneChatList: (afterId = 0) =>
    command<{ messages: PhoneChatMessage[]; last_id: number }>("phone_chat_list", { afterId }),
  phoneChatSend: (text: string) =>
    command<{ ok: boolean; message: PhoneChatMessage }>("phone_chat_send", { text }),
  phoneChatRead: () => command<{ ok: boolean }>("phone_chat_read"),
  configureCompanion: (enabled: boolean, port: number, rotateToken = false, clearToken = false) =>
    command<{ enabled: boolean; port: number; running: boolean; state: string; access_url: string | null; url: string | null; remote: CompanionRemoteStatus }>("configure_companion", { enabled, port, rotateToken, clearToken }),
  updateSettings: (values: Record<string, unknown>) => command("update_settings", { values }),
  /** Hand the OS the window's global hotkeys, replacing what was there.
   *  Resolves to the actions the OS refused — a combination another
   *  application already owns, most often — so the settings card can mark
   *  exactly those rows instead of claiming all twelve took. */
  setHotkeys: (enabled: boolean, bindings: Record<string, string>) =>
    command<string[]>("set_hotkeys", { enabled, bindings }),
  translate: (text: string, targetLang = "en", sourceLang = "auto") =>
    command<Record<string, unknown>>("translate_text", { text, targetLang, sourceLang }),
  aiProfiles: () => command<Record<string, unknown>>("ai_profiles"),
  updateAiProfiles: (tools: string[], customPaths: string[]) =>
    command<Record<string, unknown>>("update_ai_profiles", { tools, customPaths }),
  aiInventory: (refresh = false, peerId = "") =>
    command<Record<string, unknown>>("ai_inventory", { refresh, peerId }),
  aiPreview: async (peerId: string, tool: string, root: string, relPath: string) =>
    requireAiSuccess(await command<Record<string, unknown>>("ai_preview", { peerId, tool, root, relPath })),
  aiPull: async (peerId: string, items: Array<Record<string, unknown>>, mode = "copy", batchId = "") =>
    requireAiPull(await command<Record<string, unknown>>("ai_pull", { peerId, items, mode, batchId })),
  aiLocal: async (action: string, tool = "", root = "", relPath = "", content?: string) =>
    requireAiSuccess(await command<Record<string, unknown>>("ai_local", { action, tool, root, relPath, content })),
  autostartStatus: () => command<boolean>("autostart_status"),
  transfers: () => command<TransfersPage>("list_transfers"),
  // One path or several: several are the picker's multi-select, and the sidecar
  // puts them in one archive so they arrive as one transfer rather than N.
  sendFiles: (paths: string[], deviceId: string) => command<{ transfer_id: string }>("send_files", { paths, deviceId }),
  // `kind` picks the dialog's filter, not what may be imported: the sidecar
  // reads the file either way, and refuses anything that is not its own shape.
  chooseFile: (kind?: "history" | "favorites" | "backup" | "any") =>
    command<string | null>("choose_file", { kind }),
  // The send picker, unlike the history/backup one above, is multi-select — the
  // legacy 发送文件 dialog was, and cancelling answers with no paths rather than
  // with an error.
  chooseFiles: () => command<string[]>("choose_files"),
  // A folder goes to the sidecar as a path like any other pick; the sidecar
  // archives it, because the wire carries files and the archive has to outlive
  // the transfer it is sent by.
  chooseFolder: () => command<string | null>("choose_folder"),
  transferAction: (action: string, transferId: string) =>
    command("transfer_action", { action, transferId }),
  // The sidecar reads the live transfer list itself, so this cancels transfers
  // the window has not seen yet too — and it is one round trip, not one per row.
  cancelAllTransfers: () => command<{ cancelled: number }>("cancel_all_transfers"),
  // Records only, and counted by the sidecar: a transfer that finished since the
  // page's last poll is one the page's own list would not have counted.
  clearTransferHistory: () => command<{ cleared: number }>("clear_transfer_history"),
  // The 下载 button on a row whose file lives on another device.  The request
  // names the entry and the device; the peer resolves the paths against its own
  // history, which is what keeps the ask to files that peer published.  The
  // answer is only "the request went out" — the download arrives as a transfer
  // and a refusal as a `clip.file.denied` event, so nothing here claims bytes
  // have moved.
  requestEntryFiles: (entryId: string, deviceId: string) =>
    command<{ requested: boolean }>("request_entry_files", { entryId, deviceId }),
  startSpeedTest: () => command<{ test_id: string }>("start_speed_test"),
  sendChatFile: (sessionId: string, path: string) =>
    command<{ ok: boolean; transfer_id: string }>("send_chat_file", { sessionId, path }),
  chatFileAction: (action: string, sessionId: string, transferId: string) =>
    command<{ ok: boolean }>("chat_file_action", { action, sessionId, transferId }),
  listBackups: () => command<{ backups: Array<Record<string, unknown>> }>("list_backups"),
  // A non-empty password wraps the archive in the encrypted `.csbak` container;
  // the host forwards it and never stores it.  Omitted (or "") is the legacy
  // plaintext zip, which restore still accepts.
  createBackup: (password = "") =>
    command<{ backup_path: string; encrypted: boolean }>("create_backup", { password }),
  restoreBackup: (path: string, password = "") =>
    command<Record<string, unknown>>("restore_backup", { path, password }),
  exportHistory: (format: string, path: string | null = null) =>
    command<Record<string, unknown>>("export_history", { format, path }),
  /** The native save dialog for a history export.  Returns null when the reader
   *  cancelled: the window then exports nothing rather than guessing a path. */
  chooseSaveFile: (format: string) =>
    command<string | null>("choose_save_file", { format }),
  importHistory: (path: string) => command<Record<string, unknown>>("import_history", { path }),
  chatDevices: () => command<{ devices: Device[] }>("list_chat_devices"),
  chatSessions: () => command<ChatSessionsPage>("list_chat_sessions"),
  setChatMuted: (peerId: string, muted: boolean) =>
    command<{ ok: boolean; muted: string[] }>("set_chat_muted", { peerId, muted }),
  /**
   * Whether this machine sends what it copies to one device.
   *
   * The window draws the switch from `Device.syncs_to`, which the devices
   * payload carries, so this only has to write it -- and the sidecar answers
   * with what it stored rather than what was asked for.
   */
  setDeviceSync: (peerId: string, enabled: boolean) =>
    command<{ ok: boolean; peer_id: string; enabled: boolean }>("set_device_sync", {
      peerId,
      enabled,
    }),
  setDeviceReceiveSync: (peerId: string, enabled: boolean) =>
    command<{ ok: boolean; peer_id: string; enabled: boolean }>("set_device_receive_sync", {
      peerId,
      enabled,
    }),
  /** The conversation's newest `limit` entries, or all of them at 0.
   *
   * The page reads the open conversation once every second and a half, and
   * every one of those reads used to carry the whole transcript back.  The
   * limit is a ceiling on a poll rather than a change to what a conversation
   * shows: the reader asks for more, and only when they ask. */
  chatMessages: (sessionId: string, limit = 0) =>
    command<ChatMessagesPage>("list_chat_messages", { sessionId, limit }),
  openChatFile: (sessionId: string, transferId: string) =>
    command<{ ok: boolean }>("open_chat_file", { sessionId, transferId }),
  revealChatFile: (sessionId: string, transferId: string) =>
    command<{ ok: boolean; folder: string }>("reveal_chat_file", { sessionId, transferId }),
  // `chat_session_id`, not `session_id`: the frame envelope reads a top-level
  // `session_id` as the sidecar's own session, and a result putting a chat
  // session there is refused as an invalid frame — which the host treats as
  // fatal. The sidecar validates its results for the same reason
  // (`validate_result` in `internal/adapters/sidecar/rpc.py`).
  inviteChat: (peerId: string, peerName: string) =>
    command<{ chat_session_id: string | null; connecting: boolean }>("invite_chat", { peerId, peerName }),
  // Only reachable with "anyone nearby may send" turned off: with it on, an
  // invitation opens the conversation on arrival and there is nothing to accept.
  acceptChatInvite: (sessionId: string) => command<{ ok: boolean }>("accept_chat_invite", { sessionId }),
  declineChatInvite: (sessionId: string) => command<{ ok: boolean }>("decline_chat_invite", { sessionId }),
  sendChatText: (sessionId: string, text: string) =>
    command<{ ok: boolean }>("send_chat_text", { sessionId, text }),
  resendChatText: (sessionId: string, entryId: string) =>
    command<{ ok: boolean }>("resend_chat_text", { sessionId, entryId }),
  /** Remove one row from this machine's copy of a conversation.  The peer keeps
   *  its own: a recall would need both ends to agree, which is a protocol
   *  feature rather than something a page can promise. */
  deleteChatMessage: (sessionId: string, entryId: string) =>
    command<{ ok: boolean }>("delete_chat_message", { sessionId, entryId }),
  sendChatTyping: (sessionId: string, typing: boolean) =>
    command<{ ok: boolean }>("chat_typing", { sessionId, typing }),
  markChatRead: (sessionId: string) => command<{ ok: boolean }>("mark_chat_read", { sessionId }),
  closeChat: (sessionId: string) => command<{ ok: boolean }>("close_chat", { sessionId }),
  startPairing: (deviceId: string) => command<{ accepted: boolean }>("start_pairing", { deviceId }),
  confirmPairing: (deviceId: string, code: string) =>
    command<{ paired: boolean; status: string }>("confirm_pairing", { deviceId, code }),
  rejectPairing: (deviceId: string) => command<{ accepted: boolean }>("reject_pairing", { deviceId }),
  unpairDevice: (deviceId: string) => command<{ accepted: boolean }>("unpair_device", { deviceId }),
  internetPairingStatus: () => command<InternetPairingStatus>("internet_pairing_status"),
  generateInternetPairingCode: () => command<{ code: string }>("internet_pairing_generate"),
  // The answer names the provisional tag the code was written under and says
  // the pairing is only half done — the partner's reply is what makes it a
  // device.  Returning here is not a success, and the panel must not report one.
  enterInternetPairingCode: (code: string) =>
    command<{ peer_id: string; waiting?: boolean }>("internet_pairing_enter", { code }),
  renameInternetPeer: (peerId: string, name: string) =>
    command<{ ok: boolean }>("internet_pairing_rename", { peerId, name }),
  unpairInternetPeer: (peerId: string) =>
    command<{ ok: boolean }>("internet_pairing_unpair", { peerId }),
  // An empty list tests the saved brokers; the relay card passes the staged
  // ones so a reader can check what they are about to save.
  testRelayBrokers: (brokers: string[] = []) =>
    command<RelayTestResult>("internet_pairing_test", { brokers }),
  relayDeliveryStatus: (peerId = "") =>
    command<{ pending: number; items: Array<Record<string, unknown>>; seq?: number }>(
      "relay_delivery_status", { peerId }),
  setSyncEnabled: (enabled: boolean) => command<{ enabled: boolean }>("set_sync_enabled", { enabled }),
  pauseSync: (minutes: number) => command<{ enabled: boolean; until: number }>("pause_sync", { minutes }),
  resumeSync: () => command<{ enabled: boolean }>("resume_sync"),
  copyHistory: (entryId: string, plainText = false) =>
    command<{ copied: boolean }>("copy_history", { entryId, plainText }),
  // Local clipboard only.  Different from pushText, which also sends the text
  // to every paired device: the context menu copies things that are not clips.
  copyText: (text: string) => command<{ copied: boolean }>("copy_text", { text }),
  /**
   * Type the system paste chord into whatever application has the focus.
   *
   * The second half of a hotkey that pastes: the sidecar has already put the
   * clip on the clipboard, and the host waits for the keypress that took the
   * shortcut to finish (~90 ms) before it types Ctrl/Cmd+V.  It rejects with
   * `PASTE_FAILED` when the OS refused the injection, and the clipboard still
   * holds the clip — that is what makes "copied, press it yourself" the honest
   * answer there rather than an error.
   */
  injectPaste: (options: { delayMs?: number } = {}) =>
    command<{ ok: true }>("inject_paste", options.delayMs === undefined ? {} : { delayMs: options.delayMs }),
  /**
   * Hide the main window first, then paste into the application behind it.
   *
   * The history row's 「粘贴到当前应用」: a paste aimed at the window itself
   * would land in the window, so the host steps out of the way and only then
   * types the chord.  Rejects with `PASTE_FAILED` after re-showing this window,
   * so the fallback sentence is visible.
   */
  hideMainAndPaste: () => command<{ ok: true }>("hide_main_and_paste"),
  // ── Quick paste: the overlay window's own commands (label `quick-paste`) ──
  /** Ask the host to open the quick-paste overlay.  Main window only; the
   *  tray and the hotkey reach the same window through the host itself. */
  openQuickPaste: () => command<{ ok: true }>("open_quick_paste"),
  /** The overlay's search.  Same page shape as `list_history`, and the same
   *  `kind` vocabulary (`all`/`text`/`image`/`file`/`link`).  `sort` is the
   *  host's order — `newest` (the default) or `oldest` — because the rows the
   *  panel wants first are the rows the sidecar must select first. */
  quickPasteList: (query: string, kind: string, limit: number, sort: "newest" | "oldest" = "newest", offset = 0) =>
    command<HistoryPage>("quick_paste_list", { query, kind, limit, sort, offset }),
  /** Take one row: the host writes the clipboard, hides the overlay and pastes
   *  into the application that had the focus.  `plain` is the same text-only
   *  form `copyHistory`'s flag asks for.  A paste failure comes back as a value
   *  rather than a rejection — the clipboard write did land, and the overlay is
   *  re-shown to say why — so the caller has to read `ok`. */
  quickPasteChoose: (entryId: string, plain: boolean) =>
    command<QuickPasteChooseResult>("quick_paste_choose", { entryId, plain }),
  /** The 收藏 mode of the overlay: the saved library, searched and pasted the
   *  same way a history row is.  A separate command from `listFavorites`
   *  because the overlay's ACL knows only the panel's own commands. */
  quickPasteFavorites: (query: string, limit = 20) =>
    command<FavoritesPage>("quick_paste_favorites", { query, limit }),
  quickPasteChooseFavorite: (favoriteId: string) =>
    command<QuickPasteChooseResult>("quick_paste_choose_favorite", { favoriteId }),
  /** Hide the overlay without choosing anything (Esc, or the focus leaving).
   *  `restoreMain` asks the host to bring the main window back, which only
   *  happens when the overlay was opened from that window and Esc asked for it;
   *  a close caused by the focus leaving leaves the user where they went. */
  quickPasteClose: (restoreMain = false) =>
    command<{ ok: true }>("quick_paste_close", { restoreMain }),
  /** Pin the panel open: while pinned, the blur that normally dismisses the
   *  overlay leaves it in place (Esc still closes it).  Per showing. */
  quickPasteSetPinned: (pinned: boolean) =>
    command<{ pinned: boolean }>("quick_paste_set_pinned", { pinned }),
  /** The overlay's two shapes: the full list, and a compact panel to keep
   *  pinned out of the way. */
  quickPasteResize: (compact: boolean) =>
    command<{ compact: boolean; width: number; height: number }>("quick_paste_resize", { compact }),
  /** The overlay's bootstrap: the language to render in and the stored theme
   *  (the window is a second document with no `App.vue` to have received
   *  either), plus the auto-paste switch for callers that need to word what a
   *  hotkey will do. */
  quickPasteSettings: () => command<QuickPasteSettings>("quick_paste_settings"),
  // ── On-demand paste of a remote-file row (1.3.1) ──────────────────────
  /** Start fetching the files behind a remote-file history row, ready to paste.
   *
   *  The user's paste action is the only thing that starts a transfer; the
   *  answer is only "the fetch started" — `clip_files.paste_ready` /
   *  `clip_files.paste_failed` are the outcomes.  Rejects with
   *  `PASTE_CONFIRM_REQUIRED` for a paste over the confirm threshold, which the
   *  caller answers by asking and calling again with `confirmed: true`; the
   *  other refusals (`PASTE_TOO_LARGE`, `PASTE_RELAY_TOO_LARGE`,
   *  `PASTE_NOT_AVAILABLE`, `NOT_CONNECTED`, `NOT_PAIRED`) end it before any
   *  transfer leaves.  Authorised for both the main window and the overlay. */
  preparePasteEntry: (entryId: string, confirmed = false, asArchive = false) =>
    command<Record<string, unknown>>("prepare_paste_entry", { entryId, confirmed, asArchive }),
  /** Abandon a started paste: cancels whatever it had moving and reports
   *  `clip_files.paste_failed` with reason `cancelled`. */
  cancelPasteEntry: (entryId: string) =>
    command<{ cancelled?: number; entry_id?: string }>("cancel_paste_entry", { entryId }),
  overview: () => command<Overview>("get_overview"),
  readHistoryText: (entryId: string) =>
    command<{ id: string; text: string; truncated: boolean }>("read_history_text", { entryId }),
  // The hover card's read.  It answers with an empty card rather than an error
  // for a row there is nothing to show about, so an unreachable sidecar is the
  // only way this rejects — and the card simply stays as it was.
  previewHistoryEntry: (entryId: string) =>
    command<HistoryPreview>("preview_history_entry", { entryId }),
  openHistoryLink: (entryId: string) =>
    command<{ opened: boolean; url: string }>("open_history_link", { entryId }),
  unlock: (password: string) => command("unlock_app", { password }),
  deleteHistory: (entryId: string) => command("delete_history", { entryId }),
  pinHistory: (entryId: string, pinned: boolean) =>
    command("set_history_pinned", { entryId, pinned }),
  batchPinHistory: async (entryIds: string[], pinned: boolean) =>
    command<{ updated: number }>("batch_pin_history", { entryIds: batchIds(entryIds), pinned }),
  batchDeleteHistory: async (entryIds: string[]) =>
    command<{ deleted: number }>("batch_delete_history", { entryIds: batchIds(entryIds) }),
  batchFavoriteHistory: async (entryIds: string[], group: string) =>
    command<{ added: number; ids: string[] }>(
      "batch_favorite_history", { entryIds: batchIds(entryIds), group }),
  clearHistory: () => command<{ cleared: number }>("clear_history"),
  readLogs: (lines = 200) =>
    command<{ logs: string[]; problems: string[] }>("read_logs", { lines }),
  exportLogs: (defaultName: string) =>
    command<{ cancelled?: boolean; path?: string; bytes?: number }>("export_logs", { defaultName }),
  /** Ask one device for its own log, for debugging.
   *
   *  Answered with an ordinary transfer the sidecar files under
   *  `~/Downloads/ClipSync-logs/`, named for the device it came from.  The peer
   *  only answers if its own 「允许其他设备取走本机日志」 switch is on; when it is
   *  off, `log.unavailable` says so rather than nothing arriving. */
  collectDeviceLog: (deviceId: string) =>
    command<{ sent: boolean }>("collect_device_log", { deviceId }),
  /** Ask every device on the network for its log.
   *
   *  Returns once the requests are away — each log lands afterwards and is
   *  announced on its own — so the click reports how many devices were asked. */
  collectAllLogs: () =>
    command<{ requested: number; devices: { device_id: string; name: string }[] }>(
      "collect_all_logs",
    ),
  /** Reveal the folder collected logs are filed in.  No path crosses the
   *  boundary: the sidecar owns the folder and opens it. */
  openLogsFolder: () => command<{ ok: boolean; folder: string }>("open_logs_folder"),
  diagnosticsReport: () => command<DiagnosticsReport>("diagnostics_report"),
  diagnosticsRequest: (action: DiagnosticAction) =>
    command<{ ok: boolean; error?: string }>("diagnostics_request", { action }),
  macosPermissionStatus: () => command<MacosPermissions>("macos_permission_status"),
  updateCheck: () => command<UpdateCheckResult>("update_check"),
  updateStatus: () => command<UpdateStatusResult>("update_status"),
  updateDownload: () => command<UpdateDownloadResult>("update_download"),
  updateOpenFolder: () => command<UpdateOpenFolderResult>("update_open_folder"),
  updateInstall: () => command<UpdateInstallResult>("update_install"),
  updateInstallReady: () => command<UpdateInstallResult>("update_install_ready"),
  // The install the "install anyway" choice asks for: a candidate the sidecar
  // kept instead of deleting, whose authenticity it could not settle.  This is
  // the only route to it, and the host re-checks the bytes it was handed before
  // running anything -- the sidecar never installs a rejected candidate itself.
  updateInstallUnverified: () =>
    command<{ ok: boolean; installed: boolean; reason?: string }>("update_install_unverified"),
  openDataFolder: (which: "data" | "backups") =>
    command<{ ok: boolean; folder: string }>("open_data_folder", { which }),
  openAboutLink: (target: "homepage" | "releases" | "sponsor") =>
    command<{ ok: boolean; url: string }>("open_about_link", { target }),
  companionQr: () =>
    command<{ ok: boolean; url: string | null; qr: string | null; error?: string }>("companion_qr"),
  shareFileToPhone: (path: string) =>
    command<{ ok: boolean; name: string; path: string; size: number }>("share_file_to_phone", {
      path,
    }),
  onMenuAction: async (handler: (action: MenuAction) => void): Promise<UnlistenFn> => {
    // The native tray's entries that open one of this window's own surfaces.
    // One listener per action, because Tauri matches an event name exactly —
    // and one unlisten, so the caller holds one handle however many these are.
    if (!inDesktop()) return () => {};
    const offs = await Promise.all(
      MENU_ACTIONS.map((action) =>
        listen(`ui:${action}`, () => handler(action)),
      ),
    );
    return () => { for (const off of offs) off(); };
  },
  // Files dragged onto the window.  The window is the drop target rather than
  // the page: the native side is what holds the real paths, and the webview's
  // own HTML5 drop event carries File objects whose paths the browser does not
  // expose — which is why `dragDropEnabled` is true in `tauri.conf.json`, since
  // with it false Tauri hands the drop to the webview and the paths are gone.
  // One listener for all four phases (enter / over / drop / leave): they are one
  // gesture, and the caller's state reads them together.
  onFileDrop: async (handler: (event: DragDropEvent) => void): Promise<UnlistenFn> => {
    if (!inDesktop()) return () => {};
    return getCurrentWebview().onDragDropEvent(({ payload }) => handler(payload));
  },
  // A global hotkey the host fired.  `show_window` never arrives here — the
  // host raises the window itself — so every action that does arrive needs a
  // live webview, which is exactly what having this listener implies.
  onHotkey: async (handler: (action: string) => void): Promise<UnlistenFn> => {
    if (!inDesktop()) return () => {};
    return listen<string>("hotkey", ({ payload }) => handler(payload));
  },
  // The sidecar's own event stream, without the state channel `subscribe` also
  // needs: the quick-paste overlay is a second window and only a handful of
  // events are forwarded to it (transfer progress and paste outcomes), so it
  // listens to this one name rather than subscribing to a lifecycle it does not
  // have a bar for.
  onSidecarEvent: async (handler: (event: SidecarEvent) => void): Promise<UnlistenFn> => {
    if (!inDesktop()) return () => {};
    return listen<SidecarEvent>("sidecar:event", ({ payload }) => handler(payload));
  },
  // The host's "this is a new opening of the overlay" signal.  An already
  // focused (for example pinned) window gets no DOM focus event on a second
  // shortcut press, so this is what distinguishes "opened again" from "the
  // reader clicked back into the panel they kept".
  onQuickPasteOpen: async (handler: () => void): Promise<UnlistenFn> => {
    if (!inDesktop()) return () => {};
    return listen<Record<string, never>>("quick-paste:open", () => handler());
  },
  // The sidecar lifecycle channel the main window already listens to.  The
  // overlay needs it too: an ordinary sidecar restart does not emit a
  // `resync`, so `ready` is the reliable signal to re-read its list.
  onSidecarState: async (
    handler: (state: {
      state: string;
      error?: string;
      message?: string;
      retryable?: boolean;
      attempt?: number;
    }) => void,
  ): Promise<UnlistenFn> => {
    if (!inDesktop()) return () => {};
    return listen<{
      state: string;
      error?: string;
      message?: string;
      retryable?: boolean;
      attempt?: number;
    }>("sidecar:state", ({ payload }) => handler(payload));
  },
  restartApp: () => command("restart_app"),
  // Relaunches only the background process; the window and its state survive.
  restartSidecar: () => command("restart_sidecar"),
  // The always-on-top transfer progress panel's own commands (1.4.7).  A third
  // window (`transfer-progress`) reads the live transfers it draws, reads the
  // few settings it shows, and hides itself once nothing is in flight.  The
  // host authorises each by window label and its capability file grants only
  // these three; the main window's pages never call them.
  transferProgressState: () => command<TransferProgressSnapshot>("transfer_progress_state"),
  transferProgressSettings: () => command<TransferProgressSettings>("transfer_progress_settings"),
  // `since` is the panel's last observed activity: the host refuses the hide
  // (hidden: false) when a newer transfer event re-showed the panel meanwhile.
  transferProgressHide: (since = 0) => command<{ hidden?: boolean }>("transfer_progress_hide", { since }),
  // Moves damaged configuration, identity or history aside — never deletes —
  // and brings the background process back on the repaired directory. The only
  // way out of a data directory the sidecar itself refuses to start on.
  recoverDataDir: () => command("recover_data_dir"),
  factoryReset: () => command("factory_reset"),
  // Puts the window away without ending the session; quitting is the tray's.
  minimize: () => command("minimize_app"),
  quit: () => command("quit_app"),
  subscribe: async (
    onEvent: (event: SidecarEvent) => void,
    onState: (state: { state: string; error?: string; message?: string; retryable?: boolean; attempt?: number }) => void,
  ): Promise<UnlistenFn> => {
    if (!inDesktop()) return () => {};
    const offEvent = await listen<SidecarEvent>("sidecar:event", ({ payload }) => onEvent(payload));
    try {
      const offState = await listen<{ state: string; error?: string; message?: string; retryable?: boolean; attempt?: number }>(
        "sidecar:state", ({ payload }) => onState(payload),
      );
      return () => { offEvent(); offState(); };
    } catch (error) {
      offEvent();
      throw error;
    }
  },
};
