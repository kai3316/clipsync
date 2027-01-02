import { bridge } from "../api/bridge";
import type { SidecarEvent, Transfer, TransfersPage } from "../api/types";
import { t } from "../i18n";

/**
 * The on-demand paste of a remote-file row (1.3.1), as both windows run it.
 *
 * A file that lives on another device is not downloaded when its offer arrives:
 * the row remembers the peer, and the bytes move only when the reader actually
 * pastes it.  That makes one paste a small orchestration — start the fetch, watch
 * its transfers, hear the outcome — and it happens in two places: the quick-paste
 * overlay draws the whole progress panel, and the main window draws a bar for
 * the same fetch (and a headless version for the paste shortcuts).  The pieces
 * they must agree on live here: what a remote-file row is, how the transfer list
 * collapses into one progress reading, what the sidecar's failure reasons are
 * called in the reader's language, and the follow loop itself.
 *
 * The poll is the curve and the events are the steps: the transfer list carries
 * the filename, the size, the rate and the estimate, while
 * `clip_files.paste_ready` / `clip_files.paste_failed` are the only truthful
 * "done" — a row that vanished from the list is not a row that was pasted.
 */

/** How often the progress panel re-reads the transfer list.  Fast enough that a
 *  small file's bar still moves visibly, slow enough that it is four reads a
 *  second over a local pipe rather than a busy loop. */
export const PASTE_POLL_MS = 400;

/** How long a fetch may go without progress or a terminal event before the
 * window gives up.
 *
 * This is an idle watchdog, not a total-time cap: progress, stage changes and
 * a paused transfer all restart it, so a 13 GiB fetch that keeps moving is
 * never cut off by the UI.  The sidecar's own stall timer publishes the better
 * `clip_files.paste_failed` reason first; this sits just past it as the last
 * line of defence for a stream that stopped delivering events altogether. */
export const PASTE_FETCH_TIMEOUT_MS = 250_000;

/** How long unpacking a received folder may take after the bytes landed.
 *
 * The transfer rows are finished by then and there is no chunk progress to
 * observe; the sidecar emits `extracting` once and then only `paste_ready` or
 * `paste_failed`.  A large archive can legitimately unpack for many minutes, so
 * this phase gets a much longer, separate window rather than the transfer idle
 * watchdog. */
export const PASTE_EXTRACT_TIMEOUT_MS = 30 * 60 * 1000;

/** Whether a history row is a file that lives on another device.
 *
 * The same rule the history page's own actions use: the offer id is the proof,
 * the kind is the row's best label — a copy that carries the file's name as
 * text *and* the offer is labelled TEXT by a ranking that preferred the text,
 * and it can still be fetched. */
export function isRemoteFileRow(item: { content_type?: string; offer_entry?: string }): boolean {
  if (item.offer_entry) return true;
  return (item.content_type || "").toUpperCase() === "FILE_REMOTE";
}

/** Whether a remote row is one folder offer.  Only this kind is unpacked on
 *  paste; a zip the user copied as a file has kind "file" and stays a zip. */
export function isRemoteFolderRow(item: {
  content_type?: string;
  offer_entry?: string;
  remote_kind?: string;
}): boolean {
  return isRemoteFileRow(item) && item.remote_kind === "dir";
}

/** One paste's progress, collapsed out of however many transfer rows it has. */
export interface PasteFetchProgress {
  entryId: string;
  /** How many of the paste's files have a transfer row right now. */
  files: number;
  /** The first row's name, or "" when only the event fraction is known. */
  filename: string;
  /** 0–100; size-weighted when the rows carry sizes. */
  progress: number;
  /** Bytes per second, summed over the rows. */
  speed: number;
  /** Already formatted by the sidecar (`format_eta`), or "". */
  eta: string;
  /** Total bytes across the rows, best effort (0 when unknown). */
  size: number;
}

/** Collapse the transfer list into the one reading a progress panel shows.
 *
 * `history` is read as well as `active`: the last file of a paste can move out of
 * the active list a fraction of a second before `paste_ready` arrives, and a
 * panel that blinked to 0 % in that gap would look like a restart. */
export function pasteProgressFrom(page: TransfersPage | null | undefined, entryId: string): PasteFetchProgress | null {
  if (!page || !entryId) return null;
  const rows: Transfer[] = [...(page.active || []), ...(page.history || [])]
    .filter((row) => row.paste_entry === entryId);
  if (!rows.length) return null;
  const weight = (row: Transfer) => Math.max(1, Number(row.size) || 0);
  const totalWeight = rows.reduce((sum, row) => sum + weight(row), 0);
  const done = rows.reduce((sum, row) => sum + (Number(row.progress) || 0) * weight(row), 0);
  return {
    entryId,
    files: rows.length,
    filename: rows[0].filename || "",
    progress: totalWeight ? Math.min(100, Math.max(0, done / totalWeight)) : 0,
    speed: rows.reduce((sum, row) => sum + (Number(row.speed) || 0), 0),
    eta: rows.find((row) => row.eta)?.eta || "",
    size: rows.reduce((sum, row) => sum + (Number(row.size) || 0), 0),
  };
}

/** The entry id a `clip_files.paste_ready` event is about, or "". */
export function pasteReadyEntry(event: SidecarEvent | null | undefined): string {
  if (event?.type !== "event" || event.name !== "clip_files.paste_ready") return "";
  return String((event.data as Record<string, unknown> | undefined)?.entry_id || "");
}

/** The paths a `clip_files.paste_ready` event carried. */
export function pasteReadyPaths(event: SidecarEvent | null | undefined): string[] {
  const raw = (event?.data as Record<string, unknown> | undefined)?.paths;
  return Array.isArray(raw) ? raw.map(String) : [];
}

/** The `clip_files.paste_failed` event's entry id and reason, or null. */
export function pasteFailedEvent(event: SidecarEvent | null | undefined): { entryId: string; reason: string } | null {
  if (event?.type !== "event" || event.name !== "clip_files.paste_failed") return null;
  const data = event.data as Record<string, unknown> | undefined;
  const entryId = String(data?.entry_id || "");
  if (!entryId) return null;
  return { entryId, reason: String(data?.reason || "") };
}

/** The `clip_files.paste_progress` event's entry id and stage, or null.
 *
 *  Today the sidecar uses it for `"extracting"`: the bytes have arrived and the
 *  folder is being unpacked before the clipboard write.  The transfer poll has
 *  nothing to report in that gap, so without this event the panel would look
 *  finished while nothing had been pasted yet. */
export function pasteStageEvent(
  event: SidecarEvent | null | undefined,
): { entryId: string; stage: string } | null {
  if (event?.type !== "event" || event.name !== "clip_files.paste_progress") return null;
  const data = event.data as Record<string, unknown> | undefined;
  const entryId = String(data?.entry_id || "");
  if (!entryId) return null;
  return { entryId, stage: String(data?.phase || "") };
}

/** A finished paste's failure reason in the reader's words.
 *
 * The reasons are the sidecar's (`lan.py`): `cancelled` when the reader or the
 * stall timer stopped it, `timeout` when the peer went quiet, the two size
 * refusals, and the two halves that can fail after the bytes arrived.  Anything
 * else is a transfer status passed through, shown with the code so a bug report
 * can name it. */
export function pasteFailureText(reason: string): string {
  switch (String(reason || "")) {
    case "cancelled": return t("已取消取回");
    case "timeout": return t("等待传输超时，请重试");
    case "too_large": return t("文件超过当前大小上限，可在设置里调大");
    case "relay_too_large": return t("经互联网中继取回的文件超过上限");
    case "not_available": return t("这个条目已无法从另一台设备取回");
    case "clipboard_write_failed": return t("文件已取回，但写入剪贴板失败");
    case "history_update_failed": return t("文件已取回并写入剪贴板，但历史记录未能更新，可以直接粘贴");
    case "": return t("取回失败，请重试");
    default: return t("取回失败：{reason}", { reason: String(reason) });
  }
}

/** A `prepare_paste_entry` refusal in the reader's words.
 *
 * `PASTE_CONFIRM_REQUIRED` is not a failure: it is the sidecar asking a
 * question, and the caller answers it with its own dialog and a second call
 * carrying `confirmed: true` (see `isPasteConfirmRequired`). */
export function pastePrepareErrorText(code: string, message?: string): string {
  switch (String(code || "")) {
    case "PASTE_TOO_LARGE": return t("文件超过当前大小上限，可在设置里调大");
    case "PASTE_RELAY_TOO_LARGE": return t("经互联网中继取回的文件超过上限");
    case "PASTE_NOT_AVAILABLE": return t("这个条目已无法从另一台设备取回");
    case "PASTE_CONFIRM_REQUIRED": return t("文件较大，粘贴前需从另一台设备传输，继续？");
    case "NOT_CONNECTED": return t("对方设备不在线，无法取回文件");
    case "NOT_PAIRED": return t("与那台设备的配对已失效，无法取回文件");
    case "NATIVE_HOST_REQUIRED": return message || t("请在 ClipSync 桌面窗口中打开");
    default: return message || t("无法开始取回文件");
  }
}

/** The error code of a rejected command, as the host reports one. */
export function errorCode(error: unknown): string {
  return String((error as { code?: unknown } | null)?.code || "");
}

/** The error message of a rejected command, as the host reported it. */
export function errorMessage(error: unknown): string {
  return String((error as { message?: unknown } | null)?.message || "");
}

/** Whether the refusal is the sidecar's "ask first" question. */
export function isPasteConfirmRequired(error: unknown): boolean {
  return errorCode(error) === "PASTE_CONFIRM_REQUIRED";
}

/** What a running fetch reports back.  `onReady` and `onFailed` are terminal:
 *  the run has stopped itself by the time either is called. */
export interface PasteFetchHandlers {
  onProgress: (progress: PasteFetchProgress | null) => void;
  /** The fetch has finished and the sidecar is preparing the result: today only
   *  `"extracting"` for a folder.  Optional so the main window, which draws a
   *  simple bar, does not have to know about it. */
  onStage?: (stage: "extracting") => void;
  onReady: (paths: string[]) => void;
  onFailed: (reason: string) => void;
}

/** A started follow; `stop` just reads nothing more, `cancel` also tells the
 *  runtime to abandon the fetch. */
export interface PasteFetchRun {
  stop: () => void;
  cancel: () => Promise<void>;
}

/** A watch that is listening *before* the fetch is prepared.
 *
 * The gap this closes: `prepare_paste_entry` asks the peer for the files, and a
 * small file (or a refusal the peer answers at once) can produce
 * `clip_files.paste_ready` / `clip_files.paste_failed` before the command's own
 * reply has reached the window.  A listener registered after the await was not
 * there for that event, and Tauri does not replay it — the panel stayed on
 * 100 % and the quick-paste overlay on its progress state until the stall
 * timer.  So the watch is created first, its listener is allowed to finish
 * registering (`ready`), and terminal events that land during the prepare are
 * kept and replayed to `follow` once the caller knows the fetch started.
 */
export interface PasteFetchWatch {
  /** Resolves once the sidecar-event listener is registered (or known to be
   *  unavailable — the poll and the timeout still run). */
  ready: Promise<void>;
  /** Begin following.  Delivers any terminal event buffered during prepare. */
  follow: (handlers: PasteFetchHandlers) => PasteFetchRun;
  /** Drop the watch, e.g. when the prepare was refused and no fetch runs. */
  stop: () => void;
}

/** Watch one entry's fetch from before `prepare_paste_entry` until it ends.
 *
 * Two independent endings are watched for, because either path can be the one
 * that survives:
 *
 *  * the sidecar's events (`paste_ready`, `paste_failed`, `paste_progress`) —
 *    registered before the fetch starts and buffered until `follow`, so a fast
 *    file's terminal event can never be earlier than its listener;
 *  * the transfer rows — a failed/cancelled row that belonged to this paste
 *    (remembered by id while the row still carries `paste_entry`) is a terminal
 *    answer even if the event never arrives, and a hard timeout ends a fetch
 *    whose stream went silent.
 *
 * The row's `completed` state is deliberately not treated as success: the
 * bytes can have landed while writing the clipboard or rewriting the history
 * row still fails, and only the `paste_ready` event is the truthful "done".
 */
export function watchPasteFetch(entryId: string): PasteFetchWatch {
  let stopped = false;
  let attached = false;
  let listening = true;
  let unlisten: (() => void) | undefined;
  let handlers: PasteFetchHandlers | null = null;
  /** Events that arrived before `follow` was called, kept in order. */
  let buffered: SidecarEvent[] = [];
  /** A terminal event that arrived before `follow` was called. */
  let bufferedOutcome: { ready: string[] } | { failed: string } | null = null;
  /** The fraction from `transfer.progress`, when the list cannot be read. */
  let eventFraction: number | null = null;
  let timer: ReturnType<typeof setInterval> | undefined;
  let timeout: ReturnType<typeof setTimeout> | undefined;
  let polling = false;
  /** Signature of the last transfer-list progress reading. */
  let lastProgressKey = "";
  /** Set by the sidecar's `extracting` stage: the transfer is complete and the
   *  remaining wait is unpacking, not network progress. */
  let extracting = false;
  /** Transfer rows already seen carrying `paste_entry === entryId`, by id.  A
   *  row loses that tag the moment the fetch ends, so the ids are remembered
   *  here to read its terminal state on a later poll. */
  const known = new Map<string, Transfer>();

  let resolveReady!: () => void;
  const ready = new Promise<void>((resolve) => { resolveReady = resolve; });

  const release = () => {
    if (timer) clearInterval(timer);
    timer = undefined;
    if (timeout) clearTimeout(timeout);
    timeout = undefined;
    listening = false;
    unlisten?.();
    unlisten = undefined;
  };
  const stop = () => {
    if (stopped) return;
    stopped = true;
    release();
    buffered = [];
    bufferedOutcome = null;
  };
  const settleReady = (paths: string[]) => {
    if (stopped) return;
    if (!handlers) {
      bufferedOutcome = { ready: paths };
      release();
      return;
    }
    stop();
    handlers.onReady(paths);
  };
  const settleFailed = (reason: string) => {
    if (stopped) return;
    if (!handlers) {
      bufferedOutcome = { failed: reason };
      release();
      return;
    }
    stop();
    handlers.onFailed(reason);
  };
  /** Re-arm the idle watchdog.  Every observation of real movement calls this;
   *  a fetch that is merely slow is not a fetch that has gone silent. */
  const armTimeout = () => {
    if (timeout) clearTimeout(timeout);
    if (stopped) return;
    timeout = setTimeout(() => {
      timeout = undefined;
      if (!stopped) settleFailed("timeout");
    }, extracting ? PASTE_EXTRACT_TIMEOUT_MS : PASTE_FETCH_TIMEOUT_MS);
  };
  /** One event, with `handlers` known to be attached. */
  const dispatch = (event: SidecarEvent) => {
    if (stopped) return;
    const stage = pasteStageEvent(event);
    if (stage && stage.entryId === entryId && stage.stage === "extracting") {
      extracting = true;
      armTimeout();
      handlers?.onStage?.("extracting");
      return;
    }
    if (pasteReadyEntry(event) === entryId) {
      settleReady(pasteReadyPaths(event));
      return;
    }
    const failed = pasteFailedEvent(event);
    if (failed && failed.entryId === entryId) {
      settleFailed(failed.reason);
      return;
    }
    if (event?.type === "event" && event.name === "transfer.progress") {
      const data = event.data as Record<string, unknown> | undefined;
      if (String(data?.paste_entry || "") !== entryId) return;
      const fraction = Number(data?.progress);
      if (Number.isFinite(fraction)) {
        eventFraction = Math.min(1, Math.max(0, fraction));
        armTimeout();
      }
    }
  };
  const onEvent = (event: SidecarEvent) => {
    if (stopped) return;
    if (handlers) { dispatch(event); return; }
    // Listening before the fetch was prepared: only the terminal outcomes are
    // kept apart; everything else is buffered for replay (bounded — a long
    // prepare on a fast link can produce many progress events, and the last few
    // are all the panel needs).
    if (pasteReadyEntry(event) === entryId) { settleReady(pasteReadyPaths(event)); return; }
    const failed = pasteFailedEvent(event);
    if (failed && failed.entryId === entryId) { settleFailed(failed.reason); return; }
    if (buffered.length < 64) buffered.push(event);
  };

  /** Read the transfer list: the progress curve, and a failed row as a terminal
   *  fallback when the event stream lost the `paste_failed`. */
  const poll = async () => {
    if (stopped || polling) return;
    polling = true;
    let progress: PasteFetchProgress | null = null;
    try {
      const page = await bridge.transfers();
      if (stopped) return;
      const rows: Transfer[] = [...(page?.active || []), ...(page?.history || [])];
      for (const row of rows) {
        if (!row || !row.id) continue;
        if (row.paste_entry === entryId || known.has(row.id)) known.set(row.id, row);
      }
      progress = pasteProgressFrom(page, entryId);
      if (progress) {
        const paused = rows.some(
          (row) => row.paste_entry === entryId && row.status === "paused",
        );
        const key = `${progress.files}|${progress.filename}|${progress.progress}|${progress.speed}`;
        if (key !== lastProgressKey || paused) {
          lastProgressKey = key;
          armTimeout();
        }
        eventFraction = null;
        handlers?.onProgress(progress);
      }
      // The row's mapped status is one of completed/cancelled/failed (or a
      // live state).  A failed or cancelled row of this fetch means the paste
      // failed with the same reason, even if the event never reached us.
      const dead = [...known.values()].find((row) =>
        row.status === "failed" || row.status === "cancelled" || row.status === "rejected");
      if (dead) settleFailed(String(dead.reason || dead.status || ""));
    } catch {
      /* the events are still coming; a list read is the curve, not the verdict */
    } finally {
      polling = false;
    }
    // A list this window cannot read still has the forwarded progress events;
    // a bar that never moves because the read is refused is worse than none.
    if (stopped || progress || eventFraction === null) return;
    handlers?.onProgress({
      entryId, files: 0, filename: "", progress: eventFraction * 100,
      speed: 0, eta: "", size: 0,
    });
  };

  const subscribe = () => {
    try {
      const pending = bridge.onSidecarEvent(onEvent);
      void pending
        .then((off) => { if (stopped || !listening) off(); else unlisten = off; })
        .catch(() => { /* a window without the event channel keeps the poll */ })
        .finally(() => resolveReady());
    } catch {
      /* same: no listener, the poll and the timeout still run */
      resolveReady();
    }
  };
  subscribe();

  return {
    ready,
    stop,
    follow(next: PasteFetchHandlers): PasteFetchRun {
      // A watch is followed once.  A second call (a bug in a caller) gets a
      // no-op run rather than a second listener on the same entry.
      if (stopped || attached) return { stop: () => {}, cancel: async () => {} };
      attached = true;
      handlers = next;
      const queued = buffered;
      buffered = [];
      const outcome = bufferedOutcome;
      bufferedOutcome = null;
      for (const event of queued) {
        if (stopped) break;
        dispatch(event);
      }
      if (!stopped && outcome) {
        if ("ready" in outcome) settleReady(outcome.ready);
        else settleFailed(outcome.failed);
      }
      if (!stopped) {
        void poll();
        timer = setInterval(() => { void poll(); }, PASTE_POLL_MS);
        armTimeout();
      }
      return {
        stop,
        async cancel() {
          stop();
          try { await bridge.cancelPasteEntry(entryId); } catch { /* already gone */ }
        },
      };
    },
  };
}

/**
 * Watch a fetch that has already been prepared.
 *
 * The transfer list is polled for the curve, the sidecar's events decide the
 * end: a permission refusal on the list (or a window that cannot read it) leaves
 * the event stream, which is forwarded to the overlay on its own channel, as the
 * only source — so a paste is never stuck waiting on a read it cannot make.
 *
 * Prefer `watchPasteFetch` + `ready` before `prepare_paste_entry` for a new
 * caller; this convenience form keeps its old contract for callers that attach
 * after the fetch was started.
 */
export function followPasteFetch(entryId: string, handlers: PasteFetchHandlers): PasteFetchRun {
  return watchPasteFetch(entryId).follow(handlers);
}
