import type {
  SidecarEvent,
  Transfer,
  TransferProgressFeed,
  TransferProgressSettings,
  TransferProgressSnapshot,
} from "../api/types";
import { t } from "../i18n";

export type { TransferProgressFeed, TransferProgressSettings, TransferProgressSnapshot };

/**
 * The transfer progress panel's model.
 *
 * The always-on-top window is a third document of the shell, not a page of the
 * main window, and it draws from two sources: the live file transfers
 * (`transfers.list`, the same snapshot the Transfers page reads) and a small
 * buffered feed the host keeps for the two things that list cannot carry —
 * the chat manager's own file sends (`chat.file.progress` / `chat.file.done`)
 * and the folder-unpacking phase of an on-demand paste.  All of the decisions
 * about what is "in flight", how long a chat row lives and what the panel draws
 * are pure functions here so the component is only timers and painting, and
 * the tests can exercise every rule without a Tauri window.
 */

/** How often the panel re-reads the live state while it is showing. */
export const TRANSFER_PROGRESS_POLL_MS = 400;
/**
 * How long the last frame lingers once nothing is in flight, before the window
 * hides itself.  Long enough to show a finished row at 100% and let the eye
 * register done, short enough that the panel vanishing on completion reads as
 * immediate.
 */
export const TRANSFER_PROGRESS_HIDE_GRACE_MS = 700;
/** A chat progress row with no newer event for this long is treated as dead. */
export const CHAT_PROGRESS_STALE_MS = 15_000;
/** A successful chat transfer's 100% row is held this long before it goes. */
export const CHAT_DONE_LINGER_MS = 400;
/**
 * Safety bound on a "preparing folder…" row.  The real end is the host
 * clearing the feed on `clip_files.paste_ready` / `paste_failed`; this only
 * keeps a lost outcome from holding the window up forever.
 */
export const PASTE_PREP_STALE_MS = 120_000;

export type ProgressRowKind = "transfer" | "chat" | "prepare";

export interface ProgressRow {
  key: string;
  kind: ProgressRowKind;
  filename: string;
  /** Which way the bytes move; empty when the source does not say (chat). */
  direction: "up" | "down" | "";
  /** 0..100, or null for an indeterminate row (preparing a folder). */
  percent: number | null;
  size: number;
  transferred: number;
  speed: number;
  eta: string;
  status: string;
}

/** The chat/prep half of a poll answer; see `TransferProgressFeed` in main.rs. */
export type ProgressFeed = TransferProgressFeed;

/** One chat file transfer the panel is following. */
export interface ChatProgress {
  transferId: string;
  /** 0..1, as the sidecar reports it. */
  fraction: number;
  /** Wall-clock ms of the last event that touched this row. */
  updatedAt: number;
  done: boolean;
  result: "success" | "failed" | "";
}

/**
 * The states that mean bytes are actually moving (or about to): the outgoing
 * side waiting for the peer's accept, a sending/receiving row, a retransmit,
 * and the short finalize phase after the last chunk.
 *
 * Deliberately absent: `pending` is an incoming offer waiting for the user's
 * answer, and `paused` is a transfer the user stopped — neither is in flight,
 * and showing either would keep a panel up for something that is not moving.
 * Terminal states are filtered for the same reason; a defensive filter because
 * `transfers.list` is the source and already drops them from `active`.
 */
const LIVE_TRANSFER_STATUSES = new Set([
  "awaiting_ack",
  "awaiting_retransmit",
  "sending",
  "receiving",
  "finalizing",
]);

export function isLiveTransfer(transfer: Pick<Transfer, "status"> | null | undefined): boolean {
  return !!transfer && LIVE_TRANSFER_STATUSES.has(String(transfer.status || ""));
}

function clampPercent(value: unknown): number {
  const number = Number(value);
  if (!Number.isFinite(number)) return 0;
  return Math.max(0, Math.min(100, number));
}

function transferRow(transfer: Transfer): ProgressRow {
  const percent = clampPercent(transfer.progress);
  const size = Math.max(0, Number(transfer.size) || 0);
  return {
    key: `transfer:${String(transfer.id || "")}:${String(transfer.filename || "")}`,
    kind: "transfer",
    filename: String(transfer.filename || "").trim() || t("未知文件"),
    direction: transfer.direction === "up" ? "up" : "down",
    percent,
    size,
    // The sidecar gives progress in percent and speed/eta for active rows; the
    // transferred byte count is derived, so the two lines can never disagree.
    transferred: size > 0 ? Math.round((size * percent) / 100) : 0,
    speed: Math.max(0, Number(transfer.speed) || 0),
    eta: String(transfer.eta || ""),
    status: String(transfer.status || ""),
  };
}

/** Fold one forwarded sidecar event into the chat tracker. */
export function applyChatEvent(
  tracker: Map<string, ChatProgress>,
  event: Pick<SidecarEvent, "name" | "data">,
  now: number,
): void {
  const name = event?.name;
  if (name !== "chat.file.progress" && name !== "chat.file.done") return;
  const data = (event.data || {}) as Record<string, unknown>;
  const transferId = String(data.transfer_id || data.session_id || "chat");
  const existing = tracker.get(transferId);
  if (name === "chat.file.progress") {
    const fraction = Math.max(0, Math.min(1, Number(data.fraction) || 0));
    // A progress frame that arrives after the outcome (clock skew, a reorder)
    // must not revive a finished row.
    if (existing?.done && existing.updatedAt >= now) return;
    tracker.set(transferId, {
      transferId,
      fraction,
      updatedAt: now,
      done: false,
      result: "",
    });
    return;
  }
  const success = data.success === true;
  tracker.set(transferId, {
    transferId,
    fraction: success ? 1 : existing?.fraction ?? 0,
    updatedAt: now,
    done: true,
    result: success ? "success" : "failed",
  });
}

/**
 * Apply the host's buffered chat event to the tracker.
 *
 * A poll can run before or after the forwarded event for the same change; the
 * buffered copy is older than anything that arrived live, so it only fills in
 * when the tracker has nothing newer.  That is what makes a first event whose
 * emit landed before the page finished loading still produce its row — the
 * page's first poll reads it back from the host — without a later poll
 * rewinding progress that was already received.
 */
export function applyChatFeed(
  tracker: Map<string, ChatProgress>,
  feed: Record<string, unknown> | null | undefined,
  now: number,
): void {
  if (!feed || typeof feed !== "object") return;
  const name = "success" in feed ? "chat.file.done" : "chat.file.progress";
  const at = Number(feed.at);
  const eventTime = Number.isFinite(at) && at > 0 ? at : now;
  const transferId = String(feed.transfer_id || feed.session_id || "chat");
  const existing = tracker.get(transferId);
  if (existing && existing.updatedAt >= eventTime) return;
  applyChatEvent(tracker, { name, data: feed }, eventTime);
}

/**
 * The chat rows for this poll, pruning rows that have ended or gone stale.
 *
 * The tracker is mutated on purpose: it is the panel's one long-lived map, and
 * dropping dead entries here keeps it from growing for the life of the window.
 * `now` can be a few milliseconds behind a live event's receipt time (a poll
 * already in flight when the event landed); a negative age is treated as fresh
 * rather than as stale.
 */
export function syncChatRows(tracker: Map<string, ChatProgress>, now: number): ProgressRow[] {
  const rows: ProgressRow[] = [];
  for (const [key, progress] of [...tracker]) {
    const age = now - progress.updatedAt;
    if (progress.done) {
      if (progress.result === "success" && age < CHAT_DONE_LINGER_MS) {
        rows.push({
          key: `chat:${key}`,
          kind: "chat",
          filename: t("聊天文件"),
          direction: "",
          percent: 100,
          size: 0,
          transferred: 0,
          speed: 0,
          eta: "",
          status: "completed",
        });
        continue;
      }
      tracker.delete(key);
      continue;
    }
    if (age > CHAT_PROGRESS_STALE_MS) {
      tracker.delete(key);
      continue;
    }
    rows.push({
      key: `chat:${key}`,
      kind: "chat",
      filename: t("聊天文件"),
      direction: "",
      // chat events carry no filename or direction — the row is named by hand
      // and the percentage is the whole report.
      percent: clampPercent(progress.fraction * 100),
      size: 0,
      transferred: 0,
      speed: 0,
      eta: "",
      status: "transferring",
    });
  }
  return rows;
}

/** The "preparing folder…" row for an extracting paste, if it is live. */
export function prepareRow(
  paste: Record<string, unknown> | null | undefined,
  now: number,
): ProgressRow | null {
  if (!paste || typeof paste !== "object" || paste.phase !== "extracting") return null;
  const at = Number(paste.at);
  if (Number.isFinite(at) && at > 0 && now - at > PASTE_PREP_STALE_MS) return null;
  return {
    key: `prepare:${String(paste.entry_id || "")}`,
    kind: "prepare",
    filename: t("正在准备文件夹…"),
    direction: "",
    percent: null,
    size: 0,
    transferred: 0,
    speed: 0,
    eta: "",
    status: "extracting",
  };
}

/**
 * Everything the panel draws for one poll: live file transfers first, then
 * chat file rows, then a folder being prepared.
 */
export function buildRows(
  snapshot: TransferProgressSnapshot | null | undefined,
  tracker: Map<string, ChatProgress>,
  now: number,
): ProgressRow[] {
  const rows: ProgressRow[] = [];
  const active = snapshot?.transfers?.active;
  if (Array.isArray(active)) {
    for (const transfer of active) {
      if (transfer && isLiveTransfer(transfer)) rows.push(transferRow(transfer));
    }
  }
  rows.push(...syncChatRows(tracker, now));
  const prepare = prepareRow(snapshot?.feed?.paste, now);
  if (prepare) rows.push(prepare);
  return rows;
}

/**
 * A short status line for a row whose percentage and direction do not already
 * say it.  Sending/receiving need none; the waiting and finalizing stages do.
 */
export function statusLabel(row: ProgressRow): string {
  if (row.kind !== "transfer") return "";
  if (row.status === "awaiting_ack") return t("等待对方接受…");
  if (row.status === "finalizing") return t("正在写入对方设备…");
  if (row.status === "awaiting_retransmit") return t("正在重传…");
  return "";
}

/** The direction word for a row, or empty for a row that carries none. */
export function directionLabel(row: ProgressRow): string {
  if (row.direction === "up") return t("发送");
  if (row.direction === "down") return t("接收");
  return "";
}
