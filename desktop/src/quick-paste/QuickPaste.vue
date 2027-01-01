<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import {
  AlertCircle, ArrowDownUp, ClipboardList, CornerDownLeft, Download, FileText, Folder,
  FolderArchive, Image as ImageIcon, Link, ListFilter, LoaderCircle, Maximize2,
  Minimize2, Pin, RefreshCw, Search, SearchX, Star, X,
} from "@lucide/vue";
import { bridge } from "../api/bridge";
import type {
  FavoriteSummary, HistoryItem, HistoryPreview, QuickPasteChooseResult, SidecarEvent,
} from "../api/types";
import { setLocale, t } from "../i18n";
import { shortTime, size } from "../i18n/format";
import { previewLabel, typeLabel } from "../lib/history-label";
import {
  errorCode, errorMessage, isPasteConfirmRequired, isRemoteFileRow,
  isRemoteFolderRow,
  pasteFailureText, pastePrepareErrorText, watchPasteFetch,
  type PasteFetchProgress, type PasteFetchRun, type PasteFetchWatch,
} from "../lib/paste-transfer";
import {
  collapseAdjacentDuplicates, filterPasteRows, pasteDeviceChoices, type PasteDeviceChoice,
  type PasteDeviceFilter, type PasteSort, type PasteTimeFilter,
} from "../lib/quick-paste-filters";
import { applyAppearanceTheme } from "../lib/theme";

/**
 * The quick-paste overlay.
 *
 * A frameless window the host owns — label `quick-paste`, created once and
 * shown/hidden for each press — and the only thing on it is "take one of the
 * last clips and put it where the caret is".  That makes it a list with a
 * search box and a keyboard, not a second history page: it shows pages of rows,
 * never a row's own actions, and Enter is the whole of what it does.
 *
 * One kind of row can take longer than a keypress: a file that lives on another
 * device is not downloaded when its offer arrives, so pasting it starts a
 * transfer (1.3.1, see `lib/paste-transfer.ts`).  The overlay is where that has
 * to be visible — it is the surface the reader asked from — so Enter on such a
 * row turns the list into the fetch's progress panel and back: a large file asks
 * first, a running fetch can be cancelled, a failed one says why and offers to
 * try again.
 *
 * It is a window of its own for the same reason the history page is a component:
 * the overlay is filled and dismissed around a key press, and it must not share
 * a render scope (or the i18n bootstrap, or a page's in-flight reads) with the
 * main window.  That is also why it reads its own settings through
 * `quickPasteSettings` and applies the locale and the theme itself: the window
 * it runs in has no `App.vue` to have done that.  And because the host reuses
 * the window, the page has to put itself back to a fresh search on every
 * showing — see `onWindowFocus`.
 */

/** How many rows the overlay asks for at a time.  More than fits (the window is
 *  480–560 px high and a row is ~40 px), so ordinary scrolling reveals rows
 *  already read; reaching the end asks for the next page. */
const LIMIT = 50;
/** What it asks for while a time or device filter is on.  The panel narrows the
 *  loaded rows here, so the first page is wider; 100 is the host's own cap. */
const FILTER_LIMIT = 100;

/** How long the box waits after a keystroke.  The shell's search boxes wait
 *  180 ms (`SEARCH_DEBOUNCE_MS`); the overlay waits 120 ms because it is the
 *  surface a reader opens *while typing somewhere else* — the gesture is one
 *  word and a Return, and the list it asks for is the local sidecar's. */
const DEBOUNCE_MS = 120;
/** How long a forwarded `history.changed` / `favorites.changed` burst waits
 *  before the list is re-read.  One clipboard action can produce several
 *  history rows (Office's late rich formats) and a transfer writes progress
 *  rows; 140 ms coalesces them into one read without feeling stale. */
const EVENT_REFRESH_MS = 140;

/** A clipboard row on one line: whitespace collapsed and cut at a column count
 *  rather than a byte count, so a Chinese preview is not sliced mid-character. */
function oneLine(raw: string): string {
  const flat = String(raw || "").replace(/\s+/g, " ").trim();
  return flat.length > 120 ? `${flat.slice(0, 120)}…` : flat;
}

/** The name of the device a remote-file row came from, as the row marks it. */
function remoteSource(row: HistoryItem): string {
  return row.source_name || row.source_app || t("未知");
}

/** One on-demand paste, from the moment its row was chosen to the moment it is
 *  pasted or given up on.  It is one object rather than a handful of refs
 *  because every field belongs to the same attempt: a retry replaces it whole,
 *  and a poll that lands after a newer attempt is dropped by identity. */
interface PasteJob {
  entryId: string;
  item: HistoryItem;
  phase: "progress" | "failed";
  /** What the progress panel is doing: fetching bytes, or preparing a folder
   *  after they arrived.  The second phase has no transfer progress of its own,
   *  so the panel says what it is waiting for instead of showing a stale 100%. */
  stage: "fetching" | "extracting";
  progress: PasteFetchProgress | null;
  error: string;
  /** What 重试 retries: the fetch, or the paste itself when the files already
   *  arrived and only the final copy/paste failed. */
  retryKind: "fetch" | "choose";
}

const searchInput = ref<HTMLInputElement | null>(null);
const confirmAction = ref<HTMLButtonElement | null>(null);
const listEl = ref<HTMLElement | null>(null);
const query = ref("");
const kind = ref("all");
/** The host's order.  It is passed to `quick_paste_list` because sorting only
 *  the rows already loaded cannot show the oldest rows of the whole history. */
const sort = ref<PasteSort>("newest");
/** The two client-side filters: "today" is a calendar question and a device is
 *  a property of the rows, neither of which the history query takes. */
const timeFilter = ref<PasteTimeFilter>("all");
const deviceFilter = ref<PasteDeviceFilter>("all");
const rows = ref<HistoryItem[]>([]);
const loading = ref(false);
const nextOffset = ref(0);
const hasMore = ref(false);
const loadingMore = ref(false);
const moreFailed = ref("");
/** Why the list could not be read, in the host's words when it has any. */
const failed = ref("");
/** A silent background refresh failed while rows from the last good read are
 *  still on screen.  Non-destructive: the rows stay, this line says they may
 *  be out of date and offers a retry. */
const refreshFailed = ref("");
/** Image rows carry the same downscaled picture the history page shows: in the
 *  list as a thumbnail, and on the pointer as a larger hover card.  Keyed by
 *  entry id and fetched only for loaded rows; a failed read leaves the kind
 *  glyph in place. */
const rowPreviews = ref<Record<string, HistoryPreview>>({});
const thumbPending = new Set<string>();
const thumbFailed = new Set<string>();
function isImageItem(item: HistoryItem) {
  const kind = (item.content_type || "").toUpperCase();
  return kind === "IMAGE_PNG" || kind === "IMAGE" || kind === "IMAGE_EMF";
}
function thumbFor(item: HistoryItem): string {
  return rowPreviews.value[item.id]?.image || "";
}
async function loadRowThumb(item: HistoryItem) {
  if (rowPreviews.value[item.id] || thumbPending.has(item.id) || thumbFailed.has(item.id)) return;
  thumbPending.add(item.id);
  try {
    const card = await bridge.previewHistoryEntry(item.id);
    if (card.kind === "image" && card.image) {
      rowPreviews.value = { ...rowPreviews.value, [item.id]: card };
    } else {
      thumbFailed.add(item.id);
    }
  } catch {
    thumbFailed.add(item.id);
  } finally {
    thumbPending.delete(item.id);
  }
}
function loadRowThumbs(items: HistoryItem[]) {
  for (const item of items) {
    if (isImageItem(item)) void loadRowThumb(item);
  }
}
/** The enlarged picture the pointer is resting on.
 *
 *  The history page opens a card under the row for the same reason: a 40px
 *  thumbnail says "there is a picture" and nothing more, while the card says
 *  what it is before the reader pastes it.  The list is short and the pointer
 *  is already on the row, so the card follows the pointer instead of taking a
 *  column away from the list.  A short delay keeps a sweep down the list from
 *  flashing a card on every image it crosses. */
const HOVER_PREVIEW_DELAY_MS = 160;
const hoverItem = ref<HistoryItem | null>(null);
const hoverPoint = ref({ x: 0, y: 0 });
let hoverTimer: ReturnType<typeof setTimeout> | undefined;
const hoverCard = computed<HistoryPreview | null>(() => {
  const item = hoverItem.value;
  if (!item) return null;
  const card = rowPreviews.value[item.id];
  return card && card.kind === "image" && card.image ? card : null;
});
const hoverStyle = computed(() => {
  const card = hoverCard.value;
  if (!card) return {};
  const boxWidth = Math.min(card.width || 320, 340) + 24;
  const boxHeight = Math.min(card.height || 240, 240) + 42;
  const left = Math.min(hoverPoint.value.x + 16, window.innerWidth - boxWidth - 8);
  const top = Math.min(hoverPoint.value.y + 16, window.innerHeight - boxHeight - 8);
  return { left: `${Math.max(8, left)}px`, top: `${Math.max(8, top)}px` };
});
function cancelHover() {
  clearTimeout(hoverTimer);
  hoverItem.value = null;
}
function armRowHover(item: HistoryItem, event: MouseEvent) {
  clearTimeout(rowClickTimer);
  cancelHover();
  if (!isImageItem(item) || !thumbFor(item)) return;
  hoverPoint.value = { x: event.clientX, y: event.clientY };
  hoverTimer = setTimeout(() => {
    hoverItem.value = item;
  }, HOVER_PREVIEW_DELAY_MS);
}
function onRowEnter(item: HistoryItem, event: MouseEvent, index: number) {
  if (!pointerActive) return;
  selected.value = index;
  armRowHover(item, event);
}
function onRowMove(item: HistoryItem, event: MouseEvent, index: number) {
  const arrived = !pointerActive;
  pointerActive = true;
  if (selected.value !== index) selected.value = index;
  // The first real movement is also the arrival on this row: mouseenter fired
  // before it with the pointer still unarmed, so the hover starts here.
  if (arrived) {
    armRowHover(item, event);
    return;
  }
  if (!hoverItem.value) return;
  hoverPoint.value = { x: event.clientX, y: event.clientY };
}
function onRowLeave() {
  cancelHover();
}
/** Why the last pick did not land: the clipboard holds the clip, the paste into
 *  the focused application did not.  The overlay stays up to say so. */
const pasteError = ref("");
/** A pick is in flight.  Enter is the only way to make one, and holding it down
 *  is one clipboard write followed by nine more — so the flag is the lock, not
 *  just the spinner. */
const busy = ref(false);
/** Which row Enter would take, and which row the pointer last crossed. */
const selected = ref(0);
/** Whether the pointer has actually moved since the last keyboard cursor move.
 *  Rows scroll under a stationary pointer (the cursor's own scrollIntoView does
 *  it), and the mouseenter that fires then is not a hover: honouring it would
 *  hand the keyboard cursor to whatever row slid under the resting mouse. */
let pointerActive = false;
/** Whether the panel is pinned open.  A pinned panel survives the focus loss
 *  that is the overlay's normal dismissal, and the host-side handler stands down
 *  with it (the state is mirrored there, because the focus event may arrive with
 *  no JavaScript involved).  Per showing: opening the overlay again starts
 *  unpinned, so a forgotten pin cannot make the window refuse to go away. */
const pinned = ref(false);
/** The compact shape, remembered across openings: it is a preference about where
 *  the panel sits, not about this search. */
const COMPACT_PREFERENCE = "clipsync.quick-paste.compact";
const compact = ref(readCompactPreference());

function readCompactPreference(): boolean {
  try { return window.localStorage.getItem(COMPACT_PREFERENCE) === "1"; } catch { return false; }
}
async function togglePinned() {
  const next = !pinned.value;
  pinned.value = next;
  try { await bridge.quickPasteSetPinned(next); } catch { pinned.value = !next; }
  focusSearch();
}
async function toggleCompact() {
  const next = !compact.value;
  compact.value = next;
  try {
    await bridge.quickPasteResize(next);
    try { window.localStorage.setItem(COMPACT_PREFERENCE, next ? "1" : "0"); } catch { /* private mode */ }
  } catch {
    compact.value = !next;
  }
  focusSearch();
}
/** The fetch this overlay is watching, or null when the list is what is drawn. */
const job = ref<PasteJob | null>(null);
/** The remote-file row waiting for the reader's answer to "this is large". */
const confirmRow = ref<HistoryItem | null>(null);
/** The size behind that question, when the row's offer could be read: the
 *  host's refusal carries no byte count (`PASTE_CONFIRM_REQUIRED` drops the
 *  sidecar's `details` on the way through Tauri), so the preview read is the
 *  only source.  A folder or an unreadable preview leaves it 0 and the panel
 *  asks without a number. */
const confirmSize = ref(0);
let fetchRun: PasteFetchRun | undefined;
/** Whether the first read has landed.  Until it has, the window's opening focus
 *  is not a re-opening: `initialise` is already loading the list. */
let initialised = false;
/** When the last pick was refused, for the reason `onWindowFocus` skips it. */
let pasteFailedAt = 0;
/** A slow answer that lands after a newer one must not paint over it; the same
 *  counter drops the answer a reset invalidated. */
let generation = 0;
let timer: ReturnType<typeof setTimeout> | undefined;
/** The delayed action of a row click, cleared by a keyboard choice or a close. */
let rowClickTimer: ReturnType<typeof setTimeout> | undefined;
/** Re-read timer for forwarded sidecar events (history/favorites/data/…). */
let eventRefreshTimer: ReturnType<typeof setTimeout> | undefined;
/** An event arrived while the panel was busy/typing/transferring; the list is
 *  re-read as soon as that settles.  A coalesced boolean, not a queue: one read
 *  covers every change that happened before it. */
let pendingEventRefresh = false;
/** The listeners owned by this overlay: sidecar events, host re-open signal and
 *  sidecar lifecycle (the transfer watchers register their own listeners). */
let unlistenEvents: Array<() => void> = [];
let disposed = false;
/** One in-place background reload at a time; events arriving meanwhile coalesce. */
let eventReloadInFlight = false;
/** Suppress the selected-row scrollIntoView while a scroll anchor is restored. */
let suppressSelectionScroll = false;

/** The five kinds, in the history page's chip order and with its ids: the host
 *  filters `quick_paste_list` by the same words `list_history` takes, and a
 *  palette that spelled them differently would be a second vocabulary. */
const kindChips = computed<Array<{ id: string; label: string }>>(() => [
  { id: "all", label: t("全部") },
  { id: "text", label: t("文本") },
  { id: "image", label: t("图片") },
  { id: "file", label: t("文件") },
  { id: "link", label: t("链接") },
]);

const term = computed(() => query.value.trim());

/** 收藏 mode: the saved library instead of the newest clips.  The rows are
 *  mapped onto the same shape the list already draws — a favourite has a title
 *  where a history row has its preview, and an image favourite carries the
 *  picture the library already downscaled — so the cursor, Enter, the hover card
 *  and the empty state all keep working without a second list. */
const favoritesMode = ref(false);
let favoriteIds = new Map<string, string>();
function favoriteToRow(favorite: FavoriteSummary, ids: Map<string, string> = favoriteIds): HistoryItem {
  const id = `fav:${favorite.id}`;
  ids.set(id, favorite.id);
  if (favorite.image) {
    rowPreviews.value = {
      ...rowPreviews.value,
      [id]: { kind: "image", image: favorite.image, width: 0, height: 0, files: [], total: 0 },
    };
  }
  return {
    id,
    timestamp: Math.round(favorite.updated || favorite.created || 0),
    preview: favorite.title || favorite.preview,
    content_type: favorite.image ? "IMAGE_PNG" : "TEXT",
    pinned: false,
    source_name: favorite.group || "",
    source_app: "",
    source_title: "",
    paste_count: 0,
  };
}

function toggleFavorites() {
  if (busy.value || job.value) return;
  favoritesMode.value = !favoritesMode.value;
  if (favoritesMode.value) {
    // The history filters mean nothing to a library that has its own groups.
    kind.value = "all";
    timeFilter.value = "all";
    deviceFilter.value = "all";
    sort.value = "newest";
  }
  cancelHover();
  focusSearch();
  void searchNow();
}

/** Which filter chip a favourite row belongs under.  Favourites carry an image
 *  or text, so the four history kinds collapse to those two. */
function favoriteKind(row: HistoryItem): string {
  return String(row.content_type || "").toUpperCase().startsWith("IMAGE") ? "image" : "text";
}

/** The rows on screen: the host's loaded rows, narrowed by the client filters,
 *  then adjacent copies of one clip shown once.  Everything below (cursor,
 *  Enter, double click, empty state) reads this and not `rows`, so the row under
 *  the cursor is always the row that is drawn.  Pagination still counts the raw
 *  host rows, including the duplicates hidden here.
 *
 *  The filters stay available in 收藏 mode too — the buttons disappearing was
 *  a jarring mode switch and left a reader unable to narrow the library.  A
 *  favourite has no source device, so that one filter is the only thing the
 *  template hides there.  Favourites keep intentional duplicate saves. */
const visibleRows = computed(() => {
  if (favoritesMode.value) {
    let list = rows.value;
    if (kind.value !== "all") list = list.filter((row) => favoriteKind(row) === kind.value);
    list = filterPasteRows(list, { time: timeFilter.value, device: "all" });
    return sort.value === "oldest" ? [...list].reverse() : list;
  }
  return collapseAdjacentDuplicates(filterPasteRows(rows.value, {
    time: timeFilter.value,
    device: deviceFilter.value,
  }));
});

/** The host page the search asks for.  A filter gets a wider first page because
 *  it narrows the loaded rows here; no filter gets the palette's usual fifty. */
const fetchLimit = computed(() => (
  timeFilter.value !== "all" || deviceFilter.value !== "all" ? FILTER_LIMIT : LIMIT
));

/** The four time windows, in widening order.  Ids and labels only; the clock
 *  comparison lives in `lib/quick-paste-filters.ts` so it can be tested. */
const timeChips = computed<Array<{ id: PasteTimeFilter; label: string }>>(() => [
  { id: "all", label: t("全部") },
  { id: "hour", label: t("最近 1 小时") },
  { id: "today", label: t("今天") },
  { id: "week", label: t("最近 7 天") },
]);

/** The device options the filter can offer.  A union of everything seen in this
 *  window's session, not just the rows on screen: the first page may or may not
 *  contain a row from the phone's Web push, and rebuilding the list from
 *  each page made the option appear and disappear between searches. */
const deviceChoices = ref<PasteDeviceChoice[]>([{ id: "all", name: "", local: false }]);

/** Add the devices a freshly loaded page knows about, keeping the ones already
 *  seen.  Page order puts 全部 first; the rest keep their first-seen order. */
function mergeDeviceChoices(items: HistoryItem[]) {
  const merged = new Map(deviceChoices.value.map((choice) => [choice.id, choice]));
  for (const choice of pasteDeviceChoices(items)) {
    if (!merged.has(choice.id)) merged.set(choice.id, choice);
  }
  deviceChoices.value = [...merged.values()];
}

/** The device filter's one-word form for its option. */
function deviceChoiceLabel(choice: PasteDeviceChoice): string {
  if (choice.id === "all") return t("全部设备");
  if (choice.local) return t("本机");
  return choice.name;
}

/** Flip newest/oldest.  A re-read rather than a reversal of the rows already
 *  here: the oldest rows of the whole history are the point of the choice. */
function toggleSort() {
  if (busy.value || job.value) return;
  sort.value = sort.value === "newest" ? "oldest" : "newest";
  focusSearch();
  void searchNow();
}

/** The row's kind as the same line icon everywhere in the shell. */
function rowIcon(row: HistoryItem) {
  if (isRemoteFolderRow(row)) return Folder;
  const kindName = String(row.content_type || "").toUpperCase();
  if (kindName === "URL" || kindName === "LINK") return Link;
  if (kindName === "FILE" || kindName === "FILE_REMOTE") return FileText;
  if (kindName.startsWith("IMAGE")) return ImageIcon;
  return FileText;
}

function rowTypeLabel(row: HistoryItem): string {
  return isRemoteFolderRow(row) ? t("文件夹") : typeLabel(row);
}

/** Nothing to show, said in the reader's own terms: a query that missed is not
 *  an empty history, and a type, time or device filter that emptied the list is
 *  neither — the sentence names which of them did it. */
const filtersActive = computed(() => timeFilter.value !== "all" || deviceFilter.value !== "all");
const emptyTitle = computed(() => {
  if (term.value) return t("没有找到“{query}”", { query: term.value });
  if (favoritesMode.value) return t("收藏里还没有内容");
  if (filtersActive.value) return t("没有符合当前筛选条件的记录");
  if (kind.value !== "all") {
    const label = kindChips.value.find((chip) => chip.id === kind.value)?.label || kind.value;
    return t("还没有{type}", { type: label });
  }
  return t("还没有可粘贴的记录");
});
const emptyHint = computed(() => (
  favoritesMode.value
    ? t("在收藏库中添加内容后，它会出现在这里。")
    : (term.value || kind.value !== "all" || filtersActive.value)
      ? t("换个关键词或筛选条件试试。")
      : t("复制内容后，它会出现在这里。")
));
const emptyIcon = computed(() => {
  if (term.value) return SearchX;
  if (favoritesMode.value) return Star;
  if (kind.value !== "all" || filtersActive.value) return ListFilter;
  return ClipboardList;
});

/* ── The transfer panel ───────────────────────────────────────────────── */

const selectedRow = computed(() => visibleRows.value[selected.value] || null);
const selectedIsFolder = computed(() => !!selectedRow.value && isRemoteFolderRow(selectedRow.value));
/** A folder paste is no longer moving bytes: the panel says what it is waiting
 *  for instead of drawing a progress bar that has nowhere left to go. */
const transferExtracting = computed(() => job.value?.stage === "extracting" && !transferFailed.value);
const transferTitle = computed(() => (job.value?.phase === "failed"
  ? t("没能取回文件")
  : transferExtracting.value
    ? t("正在准备文件夹…")
    : t("正在从另一台设备取回文件…")));
const transferIcon = computed(() => (
  transferFailed.value ? AlertCircle : transferExtracting.value ? FolderArchive : Download
));
/** The row's name while the list has not answered yet, the transfer's own name
 *  once it has.  A paste of several files names the first and says how many. */
const transferName = computed(() => {
  const current = job.value;
  if (!current) return "";
  const progress = current.progress;
  if (progress?.filename) {
    return progress.files > 1
      ? t("{name} 等 {count} 个文件", { name: progress.filename, count: progress.files })
      : progress.filename;
  }
  return oneLine(previewLabel(current.item));
});
const transferPercent = computed(() => Math.min(100, Math.max(0, job.value?.progress?.progress || 0)));
const transferSpeed = computed(() => {
  if (transferExtracting.value) return "";
  const speed = job.value?.progress?.speed || 0;
  return speed > 0 ? t("{rate}/秒", { rate: size(speed) }) : "";
});
const transferEta = computed(() => (transferExtracting.value ? "" : job.value?.progress?.eta || ""));
const transferFiles = computed(() => job.value?.progress?.files || 0);
const transferFailed = computed(() => job.value?.phase === "failed");

/* ── The reads ────────────────────────────────────────────────────────── */

interface SearchOptions {
  /** Keep the highlighted clip (by id) when it is still in the answer. */
  preserveSelection?: boolean;
  /** Do not let a background read wipe a paste-failure sentence. */
  preservePasteError?: boolean;
  /** Keep the current rows visible while reading (no spinner, no blank list). */
  silent?: boolean;
  /** Re-read at least the rows already loaded instead of collapsing to page 1. */
  preserveLoadedRows?: boolean;
  /** Restore the first visible row and its offset after the read. */
  preserveScroll?: boolean;
  /** Keep the newest row at the top of the viewport.  Used when the reader is
   *  already at the top of a newest-first list (or the panel just opened):
   *  preserving the old first row as a scroll anchor would push the new rows
   *  above the viewport and make the reader scroll to see the clip they just
   *  copied. */
  revealNewest?: boolean;
  /** Select the newest row even if a different row was selected before (a
   *  fresh opening starts at the latest clip, not at the last session's row). */
  selectNewest?: boolean;
  /** On failure leave the current rows/selection alone and show a small retry
   *  notice; only a read with nothing to show replaces the list with an error. */
  keepRowsOnError?: boolean;
}

/** The first visible row and its pixel offset from the top of the scroller.
 *  A re-read while the reader is scrolled into the list keeps them looking at
 *  the same clip instead of jumping because a new row arrived above it.  At the
 *  top, the newest row stays in view instead (see `revealNewest`). */
interface RowAnchor {
  id: string;
  offset: number;
}

function captureScrollAnchor(): RowAnchor | null {
  const list = listEl.value;
  if (!list || !list.children.length) return null;
  const top = list.scrollTop;
  const children = Array.from(list.children) as HTMLElement[];
  for (let index = 0; index < children.length; index += 1) {
    const element = children[index];
    if (element.offsetTop + element.offsetHeight > top) {
      const row = visibleRows.value[index];
      if (row) return { id: row.id, offset: element.offsetTop - top };
      break;
    }
  }
  return null;
}

function restoreScrollAnchor(anchor: RowAnchor | null) {
  if (!anchor) return;
  const list = listEl.value;
  if (!list) return;
  const index = visibleRows.value.findIndex(row => row.id === anchor.id);
  if (index < 0) return;
  const element = list.children[index] as HTMLElement | undefined;
  if (element) list.scrollTop = Math.max(0, element.offsetTop - anchor.offset);
}

/** A silent in-place reload reads up to this many rows so a long "load more"
 *  history does not shrink to one page (or turn into an unbounded walk) when a
 *  new clip arrives. */
const MAX_RELOAD_ROWS = 500;

/** Read the rows for the current query/sort/mode.  A normal search asks for one
 *  page; an in-place reload keeps asking until it has the rows that were on
 *  screen (and has seen the selected/anchored row if it still exists). */
async function fetchCurrentRows(
  targetCount: number,
  anchorId?: string,
): Promise<{
  items: HistoryItem[];
  nextOffset: number;
  hasMore: boolean;
  favoriteMap: Map<string, string> | null;
}> {
  if (favoritesMode.value) {
    const page = await bridge.quickPasteFavorites(term.value, fetchLimit.value);
    // Build the id mapping beside the rows and swap it in only on success: a
    // failed reload must not empty the map while the old favorite rows are
    // still on screen and clickable.
    const nextFavoriteIds = new Map<string, string>();
    const items = page.items.map(favorite => favoriteToRow(favorite, nextFavoriteIds));
    return { items, nextOffset: items.length, hasMore: false, favoriteMap: nextFavoriteIds };
  }
  const limit = fetchLimit.value;
  const reloading = targetCount > 0;
  const wanted = Math.max(1, Math.min(targetCount || limit, MAX_RELOAD_ROWS));
  // A normal search is exactly one page; only an in-place reload continues
  // until it has re-read the rows that were already on screen.
  const pageCount = reloading ? Math.ceil(wanted / limit) + 2 : 1;
  const items: HistoryItem[] = [];
  const seen = new Set<string>();
  let offset = 0;
  let total = 0;
  for (let pages = 0; pages < pageCount; pages += 1) {
    // Keep the first-page call shape (`quickPasteList(query, kind, limit,
    // sort)`) used by existing callers/tests; the offset is only added for
    // continuation pages.
    const page = offset > 0
      ? await bridge.quickPasteList(term.value, kind.value, limit, sort.value, offset)
      : await bridge.quickPasteList(term.value, kind.value, limit, sort.value);
    total = page.total;
    for (const item of page.items) {
      if (seen.has(item.id)) continue;
      seen.add(item.id);
      items.push(item);
    }
    offset += page.items.length;
    const anchorSeen = !anchorId || seen.has(anchorId);
    if (!page.items.length || offset >= total) break;
    if (!reloading) break;
    if (items.length >= wanted && anchorSeen) break;
  }
  return {
    items,
    nextOffset: offset,
    hasMore: offset < total && items.length > 0,
    favoriteMap: null,
  };
}

/** Read the list for the current query and filter.  Every answer carries its
 *  generation: a word typed while the previous read was in flight must win, and
 *  an empty box is a read too (the newest rows), not "no query". */
async function searchNow(options: SearchOptions = {}) {
  clearTimeout(timer);
  timer = undefined;
  // A pending single-click pick belongs to the list that was on screen when
  // the click landed; a re-read replaces that list, so the pick goes with it.
  clearTimeout(rowClickTimer);
  rowClickTimer = undefined;
  const silent = options.silent === true;
  const revealNewest = options.revealNewest === true;
  // At the top with the first row selected, follow the new first row.  If the
  // reader had deliberately moved the cursor to another row (still visible at
  // the top), keep that row selected -- only the viewport moves to the newest.
  const selectNewest = options.selectNewest === true || (revealNewest && selected.value === 0);
  const previousSelectedId = options.preserveSelection && !selectNewest
    ? visibleRows.value[selected.value]?.id
    : undefined;
  const keptPasteError = options.preservePasteError ? pasteError.value : "";
  const anchor = options.preserveScroll && !revealNewest ? captureScrollAnchor() : null;
  const wanted = options.preserveLoadedRows ? rows.value.length : 0;
  const mine = ++generation;
  if (!silent) {
    loading.value = true;
    loadingMore.value = false;
    nextOffset.value = 0;
    hasMore.value = false;
    moreFailed.value = "";
    failed.value = "";
    refreshFailed.value = "";
  }
  if (!options.preservePasteError) pasteError.value = "";
  try {
    const result = await fetchCurrentRows(wanted, previousSelectedId);
    if (mine !== generation) return;
    if (result.favoriteMap) favoriteIds = result.favoriteMap;
    suppressSelectionScroll = !!(options.preserveSelection || options.preserveScroll || revealNewest);
    rows.value = result.items;
    nextOffset.value = result.nextOffset;
    hasMore.value = result.hasMore;
    loadRowThumbs(result.items);
    mergeDeviceChoices(result.items);
    if (selectNewest) {
      // Put the cursor on the newest row even when it was already at index 0:
      // setting the same value does not fire the watcher, and the list may
      // still be scrolled down from a previous opening.
      selected.value = 0;
    } else if (previousSelectedId) {
      const at = visibleRows.value.findIndex(row => row.id === previousSelectedId);
      selected.value = at >= 0 ? at : 0;
    } else if (!options.preserveSelection) {
      selected.value = 0;
    }
    if (options.preservePasteError) pasteError.value = keptPasteError;
    refreshFailed.value = "";
    failed.value = "";
    if (anchor) {
      await nextTick();
      restoreScrollAnchor(anchor);
    } else if (revealNewest || !options.preserveSelection) {
      await nextTick();
      const list = listEl.value;
      if (list) list.scrollTop = 0;
    }
  } catch (error) {
    if (mine !== generation) return;
    if (options.keepRowsOnError && rows.value.length) {
      refreshFailed.value = errorMessage(error) || t("读取剪贴板历史失败");
      return;
    }
    rows.value = [];
    nextOffset.value = 0;
    hasMore.value = false;
    failed.value = errorMessage(error) || t("读取剪贴板历史失败");
  } finally {
    suppressSelectionScroll = false;
    if (mine === generation && !silent) loading.value = false;
  }
}

/** Append the next history page without letting an older search paint over it. */
async function loadMore() {
  if (favoritesMode.value || loading.value || loadingMore.value || !hasMore.value || busy.value || job.value || eventReloadInFlight) return;
  if (timer) {
    void searchNow();
    return;
  }
  const mine = generation;
  const offset = nextOffset.value;
  loadingMore.value = true;
  moreFailed.value = "";
  try {
    const page = await bridge.quickPasteList(term.value, kind.value, fetchLimit.value, sort.value, offset);
    if (mine !== generation) return;
    const seen = new Set(rows.value.map(row => row.id));
    const added: HistoryItem[] = [];
    for (const item of page.items) {
      if (seen.has(item.id)) continue;
      seen.add(item.id);
      added.push(item);
    }
    rows.value = [...rows.value, ...added];
    nextOffset.value = offset + page.items.length;
    hasMore.value = page.items.length > 0 && nextOffset.value < page.total;
    loadRowThumbs(added);
    mergeDeviceChoices(added);
  } catch (error) {
    if (mine !== generation) return;
    moreFailed.value = errorMessage(error) || t("读取剪贴板历史失败");
  } finally {
    if (mine === generation) loadingMore.value = false;
  }
}

function onListScroll() {
  const list = listEl.value;
  if (!list || list.scrollTop + list.clientHeight < list.scrollHeight - 48) return;
  void loadMore();
}

/** A word, not a keystroke: the box is typed into with an IME, and each
 *  composition event is not a query anyone asked for.  A filter chip is a
 *  decision rather than typing, so it searches at once. */
function scheduleSearch() {
  clearTimeout(timer);
  timer = setTimeout(() => {
    timer = undefined;
    void searchNow();
  }, DEBOUNCE_MS);
}

/* ── Forwarded sidecar events ─────────────────────────────────────────── */

/** Forget row-derived caches after a data reset/restore or a sidecar restart.
 *  `favoriteIds` is deliberately not cleared here: rows using it stay on screen
 *  until the re-read succeeds, so clearing it first made Enter/click in
 *  favorites mode call the history command with a `fav:` id.  A successful
 *  favorites read swaps in a fresh map; `resetForOpen` clears it only when the
 *  panel resets to history mode (and input is blocked while that read runs). */
function resetListCaches() {
  cancelHover();
  deviceChoices.value = [{ id: "all", name: "", local: false }];
  rowPreviews.value = {};
  thumbPending.clear();
  thumbFailed.clear();
}

/** Re-read the language/theme the main window may have changed since this
 *  page was first built.  The overlay is a separate document and never
 *  inherits settings changes from the main window. */
async function reloadOverlaySettings() {
  try {
    const settings = await bridge.quickPasteSettings();
    if (disposed) return;
    setLocale(settings?.language);
    applyAppearanceTheme(settings?.appearance_mode);
  } catch { /* keep the language and theme already on screen */ }
}

/** Run a pending event refresh once the panel is free to redraw. */
function flushPendingEventRefresh() {
  if (!pendingEventRefresh || disposed || !initialised) return;
  if (
    busy.value || job.value || confirmRow.value || loading.value || timer
    || eventRefreshTimer || eventReloadInFlight
  ) return;
  pendingEventRefresh = false;
  scheduleEventRefresh("active");
}

/** Coalesce forwarded sidecar events into one in-place list read.
 *
 * The host forwards only a few event names to this window; the overlay used to
 * ignore even those and only re-read on an unpinned focus, so a pinned panel (or
 * a copy arriving while the panel was already open) showed a stale list.  A
 * change to history/favorites/data or a sidecar restart now re-reads the list
 * the panel is actually showing, preserving the query, filters, sort, selected
 * row and any paste-error sentence. */
function scheduleEventRefresh(reason: "history" | "favorites" | "all" | "active") {
  if (disposed) return;
  if (!initialised) {
    pendingEventRefresh = true;
    return;
  }
  if (reason === "history" && favoritesMode.value) return;
  if (reason === "favorites" && !favoritesMode.value) return;
  // A search being typed, a pick in flight, a transfer being watched or the
  // large-file confirmation must not have the list swapped underneath it.
  if (
    busy.value || job.value || confirmRow.value || loading.value || timer
    || eventRefreshTimer || eventReloadInFlight
  ) {
    pendingEventRefresh = true;
    return;
  }
  eventRefreshTimer = setTimeout(() => {
    eventRefreshTimer = undefined;
    void runEventRefresh();
  }, EVENT_REFRESH_MS);
}

async function runEventRefresh() {
  if (disposed || !initialised) return;
  if (busy.value || job.value || confirmRow.value || loading.value || timer || eventReloadInFlight) {
    pendingEventRefresh = true;
    return;
  }
  pendingEventRefresh = false;
  eventReloadInFlight = true;
  // Reload in place: the search box, filters, sort, loaded pages, highlighted
  // row, scroll position and a paste failure sentence all stay; a background
  // failure keeps the rows and only adds a retry notice.  When the reader was at
  // the top of a newest-first list, the read puts the new first row there and
  // selects it instead: a scroll anchor on the old first row would leave the
  // newly copied clip above the viewport.
  const list = listEl.value;
  const followNewest = !favoritesMode.value
    && sort.value === "newest"
    && (!list || list.scrollTop <= 1);
  try {
    await searchNow({
      preserveSelection: true,
      preservePasteError: true,
      silent: true,
      preserveLoadedRows: true,
      preserveScroll: true,
      revealNewest: followNewest,
      keepRowsOnError: true,
    });
  } finally {
    eventReloadInFlight = false;
    flushPendingEventRefresh();
  }
}

function onOverlayEvent(event: SidecarEvent | null | undefined) {
  if (disposed || !event) return;
  if (event.type === "resync") {
    // A restarted sidecar has a fresh session and fresh data: previews, device
    // choices and favorite ids from the previous process must not outlive it.
    resetListCaches();
    void reloadOverlaySettings();
    scheduleEventRefresh("all");
    return;
  }
  if (event.type !== "event") return;
  switch (event.name) {
    case "history.changed":
      scheduleEventRefresh("history");
      break;
    case "favorites.changed":
      scheduleEventRefresh("favorites");
      break;
    case "data.changed":
      resetListCaches();
      // A restore can change language/appearance too; that event carries no
      // settings.changed of its own.
      void reloadOverlaySettings();
      scheduleEventRefresh("all");
      break;
    case "settings.changed":
    case "settings.live_applied":
      void reloadOverlaySettings();
      break;
    default:
      break;
  }
}

/** The sidecar lifecycle (the main window gets the same channel).  `resync`
 *  only covers an event-journal gap; an ordinary restart reports `ready` here
 *  and does not emit resync, so this is the reliable refresh trigger. */
function onOverlayState(state: { state?: string; attempt?: number } | null | undefined) {
  if (disposed || !state) return;
  if (state.state === "ready") {
    failed.value = "";
    refreshFailed.value = "";
    resetListCaches();
    void reloadOverlaySettings();
    scheduleEventRefresh("active");
    return;
  }
  if (state.state === "restarting") {
    // Keep the rows on screen; say they may be out of date and let the
    // upcoming `ready` replace them.
    refreshFailed.value = t("后台进程已退出，正在重新启动（第 {attempt} 次）…", {
      attempt: state.attempt || 1,
    });
    return;
  }
  if (state.state === "failed") {
    refreshFailed.value = t("后台进程不可用，请重试");
  }
}

/** The host says this is a new opening of the overlay, even if the window was
 *  already focused or pinned (in which case no DOM `focus` event arrives).
 *  Cancel a fetch left over from the previous opening and reset fully, so the
 *  pin icon, query and filters match the host's own pin reset. */
function onQuickPasteOpened() {
  if (disposed) return;
  void (async () => {
    const running = fetchRun;
    fetchRun = undefined;
    if (running) { try { await running.cancel(); } catch { /* already stopped */ } }
    clearTimeout(eventRefreshTimer);
    eventRefreshTimer = undefined;
    pendingEventRefresh = false;
    suppressSelectionScroll = false;
    eventReloadInFlight = false;
    await resetForOpen();
  })();
}

function retryEventRefresh() {
  if (busy.value || job.value || confirmRow.value || loading.value || eventReloadInFlight) return;
  refreshFailed.value = "";
  scheduleEventRefresh("active");
}

async function subscribeOverlayEvents() {
  const register = async (pending: Promise<() => void>) => {
    try {
      const off = await pending;
      if (disposed) { off?.(); return; }
      if (typeof off === "function") unlistenEvents.push(off);
    } catch {
      // One unavailable channel must not stop the others; focus re-reads and
      // the transfer watchers still keep the panel usable.
    }
  };
  await Promise.all([
    register(bridge.onSidecarEvent((event) => onOverlayEvent(event))),
    register(bridge.onQuickPasteOpen(() => onQuickPasteOpened())),
    register(bridge.onSidecarState((state) => onOverlayState(state))),
  ]);
}

function pickKind(id: string) {
  if (kind.value === id || busy.value || job.value) return;
  kind.value = id;
  focusSearch();
  void searchNow();
}

/** The time chip a pointer picked.  Client-side, but the first page may have to
 *  be re-read wider (see `fetchLimit`), and the caret belongs back in the
 *  box either way. */
function pickTime(id: PasteTimeFilter) {
  if (busy.value || job.value) return;
  timeFilter.value = id;
  focusSearch();
}

/** The device picker changed.  Same caret rule as the chips. */
function pickDevice() {
  focusSearch();
}

function clearQuery() {
  query.value = "";
  void nextTick(() => searchInput.value?.focus());
}

/** Keep the search box the window's keyboard focus while the pointer and the
 *  controls move under the reader.  The box is focused when the overlay opens
 *  and the gesture is "type a word, press Enter"; a filter chip that took the
 *  focus would end the word at the first click.  The chip still takes its click
 *  — this only puts the caret back where the next keystroke belongs. */
function focusSearch() {
  void nextTick(() => searchInput.value?.focus());
}

/** Move the keyboard cursor, wrapping at both ends.  The palette is a list you
 *  cycle rather than a form you tab through. */
function move(delta: number) {
  const count = visibleRows.value.length;
  if (!count) return;
  pointerActive = false;
  selected.value = (selected.value + delta + count) % count;
}

/* ── Choosing a row ───────────────────────────────────────────────────── */

/** A click is a choice, not only a cursor move.
 *
 *  The action waits one double-click interval: a reader whose hand still
 *  double-clicks would otherwise paste on the first click and land the second
 *  one in whatever application the closed overlay revealed.  A single click
 *  pays the same short pause, and both gestures end as exactly one paste.
 */
function pickOnClick(index: number, event?: MouseEvent) {
  if (busy.value || job.value || confirmRow.value || loading.value) return;
  const clicked = visibleRows.value[index];
  if (!clicked) return;
  selected.value = index;
  cancelHover();
  clearTimeout(rowClickTimer);
  const archive = !!event?.shiftKey;
  rowClickTimer = setTimeout(() => {
    rowClickTimer = undefined;
    // The pause is long enough for a filter chip or a re-read to replace the
    // list.  Paste only if the row clicked is still the row at that position;
    // pasting whatever slid into the slot would paste a clip nobody chose.
    if (visibleRows.value[index]?.id !== clicked.id) return;
    void pick(index, false, archive);
  }, 180);
}

/** Take the row at `index`.  A local clip is one host call — copy, hide, paste.
 *  A remote file is a fetch first: its bytes are still on the other machine, so
 *  the list becomes that fetch's progress panel.  A remote *folder* is fetched
 *  as an archive and unpacked unless `asArchive` asks for the zip itself. */
function pick(index: number, plain: boolean, asArchive = false) {
  if (busy.value || job.value || confirmRow.value || loading.value) return;
  const item = visibleRows.value[index];
  if (!item) return;
  if (plain || !isRemoteFileRow(item)) {
    void choose(item, plain);
    return;
  }
  void startFetch(item, false, asArchive);
}

/** The one host call for a clip that is already here: copy it, hide this window,
 *  hand the focus back and type the paste chord.  The overlay is opened to paste,
 *  so that is unconditional — the direct `paste_N` shortcuts are the ones the
 *  自动粘贴 switch governs.  On failure the clipboard write already happened, so
 *  the sentence says so and the overlay stays up to show it. */
async function choose(item: HistoryItem, plain: boolean) {
  if (busy.value) return;
  busy.value = true;
  pasteError.value = "";
  try {
    await pasteChosen(item.id, plain);
  } finally {
    busy.value = false;
  }
}

/** Ask the host to copy one entry and paste it; report what it said. */
async function pasteChosen(entryId: string, plain: boolean) {
  try {
    const favoriteId = favoritesMode.value ? favoriteIds.get(entryId) : undefined;
    const result: QuickPasteChooseResult = favoriteId
      ? await bridge.quickPasteChooseFavorite(favoriteId)
      : await bridge.quickPasteChoose(entryId, plain);
    if (result && result.ok === false) {
      pasteError.value = result.message || t("已复制，但没能粘贴到当前应用");
      // The host re-shows this window to say that, and the focus it gives back
      // is not the reader re-opening the overlay — see `onWindowFocus`.
      pasteFailedAt = Date.now();
    }
  } catch (error) {
    pasteError.value = errorMessage(error) || t("粘贴失败，请重试");
  }
}

/** Start the fetch behind a remote-file row, then follow it.
 *
 * The sidecar's `PASTE_CONFIRM_REQUIRED` is its "this is large, ask first"
 * question rather than a failure, so it opens the confirmation panel and the
 * answer calls this again with `confirmed: true`; the other refusals all happen
 * before anything moves and are said where the list is, so the reader can pick
 * another row. */
async function startFetch(item: HistoryItem, confirmed = false, asArchive = false) {
  if (busy.value || job.value) return;
  busy.value = true;
  pasteError.value = "";
  // Listen first, prepare second: a small file or an immediate refusal can
  // publish `paste_ready` / `paste_failed` before `prepare_paste_entry` answers,
  // and an event with no listener registered yet is not replayed by Tauri.  The
  // watch keeps whatever arrived during the prepare and `followJob` replays it.
  const watch = watchPasteFetch(item.id);
  try {
    await watch.ready;
    await bridge.preparePasteEntry(item.id, confirmed, asArchive);
  } catch (error) {
    watch.stop();
    busy.value = false;
    if (isPasteConfirmRequired(error)) {
      await askConfirm(item);
      return;
    }
    pasteError.value = pastePrepareErrorText(errorCode(error), errorMessage(error));
    return;
  }
  busy.value = false;
  beginJob(item, watch);
}

/** Ask the large-file question, with the offer's size when it can be read.
 *  `preview_history_entry` is a main-window command on some hosts; a refused or
 *  empty preview simply leaves the question general. */
async function askConfirm(item: HistoryItem) {
  confirmRow.value = item;
  confirmSize.value = 0;
  await nextTick(() => confirmAction.value?.focus());
  try {
    const preview = await bridge.previewHistoryEntry(item.id);
    if (confirmRow.value !== item) return;
    const files = preview?.files || [];
    const total = files.reduce((sum, file) => sum + (Number(file.size) || 0), 0);
    if (!files.some((file) => file.kind === "dir") && total > 0) confirmSize.value = total;
  } catch { /* the general wording is enough */ }
}

function beginJob(item: HistoryItem, watch: PasteFetchWatch) {
  // The reactive object is the one job identity: the callbacks below compare
  // `job.value` with it to drop a poll or an event belonging to a newer attempt,
  // and a `ref` hands back the same proxy on every read.
  job.value = {
    entryId: item.id, item, phase: "progress", stage: "fetching", progress: null,
    error: "", retryKind: "fetch",
  };
  followJob(job.value, watch);
}

/** Watch one job's fetch.  Both the 400 ms transfer poll and the forwarded sidecar
 *  events run; the events are the terminal signal, with a failed transfer row
 *  and a hard timeout as fallbacks.  An event that arrived during the prepare
 *  is replayed synchronously from `follow`, so a job can finish inside this
 *  call and must not then be kept as the running fetch. */
function followJob(current: PasteJob, watch: PasteFetchWatch) {
  fetchRun?.stop();
  let settled = false;
  const run = watch.follow({
    onProgress: (progress) => {
      if (job.value === current) current.progress = progress;
    },
    onStage: (stage) => {
      if (job.value === current) current.stage = stage;
    },
    onReady: (paths) => { settled = true; void finishJob(current, paths); },
    onFailed: (reason) => {
      settled = true;
      if (job.value !== current) return;
      fetchRun = undefined;
      current.phase = "failed";
      current.error = pasteFailureText(reason);
      current.retryKind = "fetch";
    },
  });
  if (!settled && job.value === current) fetchRun = run;
  else run.stop();
}

/** The files are here and the row is local: the same host call a local clip takes
 *  (copy, hide, paste).  A failure leaves the panel up with a retry of the paste
 *  itself — the bytes are on this machine now. */
async function finishJob(current: PasteJob, _paths: string[]) {
  if (job.value !== current) return;
  fetchRun = undefined;
  try {
    const result = await bridge.quickPasteChoose(current.entryId, false);
    if (result && result.ok === false) {
      current.phase = "failed";
      current.error = result.message || t("已复制，但没能粘贴到当前应用");
      current.retryKind = "choose";
      pasteFailedAt = Date.now();
      return;
    }
    // Success: the host hid this window on the way out.  The panel goes with it;
    // the next showing resets the list (see `onWindowFocus`).
    job.value = null;
  } catch (error) {
    current.phase = "failed";
    current.error = errorMessage(error) || t("粘贴失败，请重试");
    current.retryKind = "choose";
  }
}

/** Try the whole pick again.  A failed fetch starts a new one; a failed final
 *  paste only repeats that call. */
function retryJob() {
  const current = job.value;
  if (!current) return;
  job.value = null;
  if (current.retryKind === "choose") {
    void choose(current.item, false);
    return;
  }
  void startFetch(current.item, true);
}

/** Abandon the running fetch and go back to the list. */
async function cancelJob() {
  const current = job.value;
  if (!current) return;
  const running = fetchRun;
  job.value = null;
  fetchRun = undefined;
  if (running) await running.cancel();
}

/** The confirmation panel's two answers. */
async function confirmLarge() {
  const item = confirmRow.value;
  if (!item) return;
  confirmRow.value = null;
  await startFetch(item, true);
}
function cancelConfirm() {
  confirmRow.value = null;
  focusSearch();
}

/** Hide the overlay, and abandon any fetch it was following.
 *
 * The host answers with the hidden window; a host that has already hidden it (a
 * second Esc, the blur of a successful pick) is not an error to report.  The
 * cancel is awaited before the close: the sidecar deletes the files a
 * half-finished paste already landed, and doing that after the window is gone
 * would leave a fetch nobody is watching.  A close during a fetch is therefore
 * both a dismissal and a cancel — the reader looking at a progress panel and
 * pressing Esc is saying "stop this", not "hide it and keep downloading". */
async function close(restoreMain = false) {
  pinned.value = false;
  clearTimeout(timer);
  clearTimeout(eventRefreshTimer);
  eventRefreshTimer = undefined;
  pendingEventRefresh = false;
  clearTimeout(rowClickTimer);
  cancelHover();
  const running = fetchRun;
  job.value = null;
  confirmRow.value = null;
  fetchRun = undefined;
  if (running) { try { await running.cancel(); } catch { /* already stopped */ } }
  try { await bridge.quickPasteClose(restoreMain); } catch { /* the window is already gone */ }
}

/** Esc, ↑ ↓ and Enter, listened for on the window rather than on the box: the
 *  pointer can have moved the focus to a row, and the next key still belongs to
 *  the overlay. */
function onKeydown(event: KeyboardEvent) {
  // An IME's Enter confirms a candidate and its arrows walk that candidate
  // list; none of those presses is meant for the overlay.
  if (event.isComposing || event.keyCode === 229) return;
  // Esc hides the window in every state.  A close button that works but an Esc
  // that only half-works is the stuck-window report the overlay opened with.
  if (event.key === "Escape") {
    // A folder being unpacked cannot be aborted halfway without leaving the
    // panel and the sidecar disagreeing about what happened; it is a short
    // local step, so Esc waits for it and the hint says so.
    if (job.value?.stage === "extracting") return;
    event.preventDefault();
    void close(true);
    return;
  }
  if (confirmRow.value) {
    if (event.target instanceof Element && event.target.closest("button")) return;
    if (event.key === "Enter") { event.preventDefault(); void confirmLarge(); }
    return;
  }
  // A list read is replacing the rows (a fresh open, a chip, a typed word):
  // Enter/arrows aimed at the old rows would pick a clip that is no longer the
  // one under the cursor (and in favorites mode before the id map is rebuilt).
  if (loading.value) return;
  // A fetch owns the keyboard: every key but Esc is ignored, and holding Enter
  // must not start a second paste over the panel.
  if (job.value || busy.value) return;
  if (event.key === "ArrowDown") { clearTimeout(rowClickTimer); event.preventDefault(); move(1); return; }
  if (event.key === "ArrowUp") { clearTimeout(rowClickTimer); event.preventDefault(); move(-1); return; }
  if (event.key === "Enter") {
    clearTimeout(rowClickTimer);
    event.preventDefault();
    const item = visibleRows.value[selected.value];
    const folder = item ? isRemoteFolderRow(item) : false;
    // Shift+Enter keeps its old meaning (plain-text paste) for clips; on a
    // remote folder it means "paste the archive instead of unpacking it".
    pick(selected.value, folder ? false : event.shiftKey, folder && event.shiftKey);
  }
}

/** Losing the focus is the other way out — the reader clicked back into the
 *  application behind the overlay — and it hides the window from every state,
 *  the progress panel included: a panel that refuses to go away is the bug, and
 *  a fetch the reader turned away from is cancelled on the way out (see
 *  `close`). */
function onWindowBlur() {
  // A pinned panel is the reader asking it to stay: the click that ends focus is
  // exactly the click the pin was pressed against.
  if (pinned.value) return;
  // The same reason Esc waits: unpacking is a local step that will finish on
  // its own, and hiding the panel mid-step would make the paste appear from a
  // window the reader thought they had dismissed.
  if (job.value?.stage === "extracting") return;
  void close();
}

/** Put the overlay back to a fresh search.
 *
 * The host creates this window once and shows/hides it for every press, so the
 * page inside outlives each opening.  Without a reset the second opening would
 * draw the last query and the last list — and the reader who just copied
 * something and reached for Ctrl+Shift+V would have to clear the old word
 * before the new clip could be found.
 */
async function resetForOpen() {
  pinned.value = false;
  clearTimeout(eventRefreshTimer);
  eventRefreshTimer = undefined;
  pendingEventRefresh = false;
  clearTimeout(rowClickTimer);
  cancelHover();
  favoritesMode.value = false;
  favoriteIds.clear();
  query.value = "";
  kind.value = "all";
  sort.value = "newest";
  timeFilter.value = "all";
  deviceFilter.value = "all";
  pasteError.value = "";
  refreshFailed.value = "";
  job.value = null;
  confirmRow.value = null;
  clearTimeout(timer);
  // A pinned panel may have been sitting open across a language/theme change;
  // re-read the host settings for every fresh opening too.
  await reloadOverlaySettings();
  // A fresh opening always starts at the newest row, even when the previous
  // opening left the list scrolled down with the cursor already at index 0.
  await searchNow({ revealNewest: true, selectNewest: true });
  await nextTick();
  searchInput.value?.focus();
}

/** The window was given the focus.
 *
 * Two cases wear the same event: the host re-showing the overlay for a new
 * press, which is a reset, and the host re-showing it because a paste failed,
 * where the error sentence *is* the news and a reset would wipe it.  The failed
 * pick's own focus arrives within a moment of the answer — that is what
 * `pasteFailedAt` marks — and a reader pressing the shortcut again that fast is
 * better served by the list still being there than by a lost sentence.
 */
function onWindowFocus() {
  if (!initialised || busy.value || job.value || confirmRow.value) return;
  // Coming back to a pinned panel is not a new opening: the reader clicked back
  // into the list they kept, and wiping the search would defeat the pin.  It is
  // still a good moment to re-read in place: a forwarded event may have been
  // missed while the panel sat open, and a copy made in another window must be
  // visible when the reader clicks back into a pinned panel.
  if (pinned.value) {
    void reloadOverlaySettings();
    scheduleEventRefresh("active");
    return;
  }
  if (Date.now() - pasteFailedAt < 1500) return;
  void resetForOpen();
}

/** Read the settings the host answers the overlay with, then the list.
 *
 * The language and the theme are applied before anything but the defaults is
 * painted, which is why this runs before `searchNow`: a window that listed rows
 * in Chinese for a beat and only then switched to English was a flash of the
 * wrong language, and a light window on a reader who chose a dark theme is the
 * same flash in another form.
 *
 * `quick_paste_settings` also carries `auto_paste_enabled`, which is not
 * consumed: that switch governs the hotkey path, not this window — opening the
 * overlay *is* asking for a paste, so Enter keeps its one meaning and the footer
 * does not read a switch the overlay cannot set.
 *
 * A host that cannot answer the settings call is not an error worth an overlay:
 * the list is still readable, and the failure of the list read itself is what
 * gets said if that is the sidecar being down. */
async function initialise() {
  try {
    const settings = await bridge.quickPasteSettings();
    setLocale(settings?.language);
    // The overlay is a second document, so it does not inherit the main
    // window's `data-theme`; the shared helper applies the stored choice —
    // `system` included — to this one.
    applyAppearanceTheme(settings?.appearance_mode);
  } catch { /* the default language and the OS theme are readable fallbacks */ }
  // The window is built at its full size; a remembered compact shape is applied
  // once, before the first list read can be looked at.
  if (compact.value) {
    try { await bridge.quickPasteResize(true); } catch { compact.value = false; }
  }
  await searchNow({ revealNewest: true, selectNewest: true });
  await nextTick();
  searchInput.value?.focus();
  initialised = true;
  if (pendingEventRefresh) flushPendingEventRefresh();
}

watch(query, scheduleSearch);
// A filter change re-arms the cursor at the top; crossing into/out of the
// filtered mode also re-reads, because the first page it narrows grows from 50
// to 100 rows (see `fetchLimit`).  Between two filtered devices there is nothing
// to re-read: the loaded pages are already the wider ones.
watch([timeFilter, deviceFilter], () => { selected.value = 0; });
watch(fetchLimit, () => { if (!busy.value && !job.value) void searchNow(); });
// The rows decide which devices the filter can offer; a selected device that the
// new page does not contain (it was cleared from history, or the query now
// matches nothing from it) falls back to 全部设备 rather than showing an empty
// list with no way back.
watch(deviceChoices, (choices) => {
  if (!choices.some((choice) => choice.id === deviceFilter.value)) deviceFilter.value = "all";
});
watch(selected, () => {
  if (suppressSelectionScroll) return;
  void nextTick(() => {
    const row = listEl.value?.children?.[selected.value] as HTMLElement | undefined;
    // jsdom has no scrollIntoView; the browser the window really runs in does.
    row?.scrollIntoView?.({ block: "nearest" });
  });
});
// A refresh that was deferred (typing, pick, transfer, confirmation) runs as
// soon as the panel is free again.  `loading` is included so an event that
// arrived while a query read was in flight is not dropped.
watch([busy, job, confirmRow, loading], () => { flushPendingEventRefresh(); });

onMounted(async () => {
  window.addEventListener("keydown", onKeydown);
  window.addEventListener("blur", onWindowBlur);
  window.addEventListener("focus", onWindowFocus);
  // Subscribe before the first read: a change landing between the first list
  // answer and a listener registered afterwards would otherwise be lost until
  // the next event/focus.  This is the same order watchPasteFetch uses.
  await subscribeOverlayEvents();
  if (!disposed) await initialise();
});
onUnmounted(() => {
  disposed = true;
  clearTimeout(eventRefreshTimer);
  eventRefreshTimer = undefined;
  pendingEventRefresh = false;
  clearTimeout(timer);
  clearTimeout(rowClickTimer);
  // The hover preview is a 160 ms timer too.  Leaving it armed lets it fire
  // after unmount and repopulate hoverItem on a component that is gone.
  clearTimeout(hoverTimer);
  fetchRun?.stop();
  for (const off of unlistenEvents) { try { off(); } catch { /* already gone */ } }
  unlistenEvents = [];
  window.removeEventListener("keydown", onKeydown);
  window.removeEventListener("blur", onWindowBlur);
  window.removeEventListener("focus", onWindowFocus);
});
</script>

<template>
  <div class="quick-paste" :class="{ 'quick-paste--busy': busy, 'quick-paste--transfer': !!job, 'quick-paste--compact': compact }"
    role="dialog" :aria-label="t('粘贴面板')" :aria-busy="busy || loading || loadingMore || !!job">
    <!-- The panel's own strip: pin it open, or switch to the compact shape.
         It doubles as the drag handle — the window is frameless, and a pinned
         panel is the one a reader may want to move out of the way. -->
    <div class="quick-paste-bar" data-tauri-drag-region>
      <span class="quick-paste-bar__title" data-tauri-drag-region>{{ t("粘贴面板") }}</span>
      <span class="quick-paste-bar__spacer" data-tauri-drag-region></span>
      <button type="button" class="quick-paste-bar__button" :class="{ 'quick-paste-bar__button--on': pinned }"
        :aria-pressed="pinned"
        :aria-label="pinned ? t('取消固定面板') : t('固定面板（点击其他位置不关闭）')"
        :title="pinned ? t('取消固定') : t('固定（点击其他位置不关闭）')"
        @mousedown.prevent @click="togglePinned"><Pin :size="15" /></button>
      <button type="button" class="quick-paste-bar__button"
        :aria-label="compact ? t('标准窗口') : t('小窗模式')"
        :title="compact ? t('标准窗口') : t('小窗模式')"
        @mousedown.prevent @click="toggleCompact">
        <Maximize2 v-if="compact" :size="15" /><Minimize2 v-else :size="15" />
      </button>
    </div>
    <!-- A remote file's paste is a fetch: the list becomes the panel that shows
         it, and the only ways out are cancel and, once it has failed, retry or
         close. -->
    <div v-if="job" class="quick-paste-transfer">
      <span class="quick-paste-transfer-icon" :class="{ 'quick-paste-transfer-icon--error': transferFailed }" aria-hidden="true">
        <component :is="transferIcon" :size="25" />
      </span>
      <h2 class="quick-paste-transfer-title" role="status">
        <RefreshCw v-if="!transferFailed" class="spinning" :size="15" aria-hidden="true" />
        {{ transferTitle }}
      </h2>
      <p class="quick-paste-transfer-name">{{ transferName }}</p>
      <progress v-if="!transferExtracting" class="quick-paste-progress" :value="transferPercent"
        max="100" aria-hidden="true"></progress>
      <p v-if="transferExtracting" class="quick-paste-transfer-stats">
        <span>{{ t("正在解压文件夹，请稍候…") }}</span>
      </p>
      <p v-else class="quick-paste-transfer-stats">
        <span class="quick-paste-transfer-percent">{{ Math.round(transferPercent) }}%</span>
        <span v-if="transferFiles > 1">{{ t("{count} 个文件", { count: transferFiles }) }}</span>
        <span v-if="transferSpeed">{{ transferSpeed }}</span>
        <span v-if="transferEta">{{ t("剩余 {eta}", { eta: transferEta }) }}</span>
      </p>
      <p v-if="transferFailed" class="quick-paste-note quick-paste-error" role="alert">{{ job.error }}</p>
      <div class="quick-paste-transfer-actions">
        <template v-if="transferFailed">
          <button class="primary" type="button" @click="retryJob">{{ t("重试") }}</button>
          <button type="button" @click="close(false)">{{ t("关闭") }}</button>
        </template>
        <button v-else-if="transferExtracting" type="button" disabled>{{ t("正在准备…") }}</button>
        <button v-else type="button" :disabled="busy" @click="cancelJob">{{ t("取消取回") }}</button>
      </div>
      <p class="quick-paste-transfer-hint note">
        {{ transferFailed ? t("Esc 关闭") : transferExtracting ? t("正在准备文件夹 · 请稍候") : t("Esc 取消取回并关闭") }}
      </p>
    </div>

    <!-- The sidecar's "this is large, ask first" question.  It is shown instead
         of the list because the row is already chosen; Esc steps back. -->
    <div v-else-if="confirmRow" class="quick-paste-transfer quick-paste-confirm">
      <span class="quick-paste-transfer-icon" aria-hidden="true"><Download :size="25" /></span>
      <h2 class="quick-paste-transfer-title">{{ t("这个文件较大") }}</h2>
      <p class="quick-paste-transfer-name">{{ oneLine(previewLabel(confirmRow)) }}</p>
      <p v-if="confirmSize > 0" class="quick-paste-note">
        {{ t("文件约 {size}，粘贴前需先从另一台设备传输。继续？", { size: size(confirmSize) }) }}
      </p>
      <p v-else class="quick-paste-note">{{ t("粘贴前需要先从另一台设备传输，可能要用上一会儿。继续？") }}</p>
      <div class="quick-paste-transfer-actions">
        <button ref="confirmAction" class="primary" type="button" @click="confirmLarge">{{ t("继续取回") }}</button>
        <button type="button" @click="cancelConfirm">{{ t("取消") }}</button>
      </div>
      <p class="quick-paste-transfer-hint note">{{ t("Enter 继续 · Esc 关闭") }}</p>
    </div>

    <template v-else>
      <label class="search quick-paste-search">
        <Search :size="17" />
        <input ref="searchInput" v-model="query" type="search" autofocus
          :aria-label="t('搜索剪贴板历史')" :placeholder="t('搜索剪贴板历史…')"
          aria-controls="quick-paste-list"
          :aria-activedescendant="visibleRows.length ? `quick-paste-row-${selected}` : undefined" :disabled="busy" />
        <button v-if="query" type="button" class="search-clear" :aria-label="t('清除搜索')"
          :title="t('清除搜索')" @click.prevent="clearQuery"><X :size="14" /></button>
      </label>
      <!-- The chips keep the pointer from taking the caret out of the search
           box: the gesture this window serves is one word and Return, and a chip
           that stole the focus ended the word at the first click.
           `mousedown.prevent` is what stops the focus moving (the click still
           fires); `focusSearch` puts it back for the keyboard path. -->
      <div class="quick-paste-kinds" role="group" :aria-label="t('按类型筛选')" @mousedown.prevent>
        <button v-for="chip in kindChips" :key="chip.id" type="button" class="chip quick-paste-chip"
          :class="{ 'chip--active': kind === chip.id }" :aria-pressed="kind === chip.id"
          :disabled="busy" @click="pickKind(chip.id)">{{ chip.label }}</button>
        <!-- 收藏 switches the list to the saved library, the same rows and the
             same Enter.  The type/time/sort controls stay usable there (they
             narrow the library on this side); only the source-device select is
             hidden, because a favourite has no source device. -->
        <button type="button" class="chip quick-paste-chip quick-paste-favorites"
          :class="{ 'chip--active': favoritesMode }" :aria-pressed="favoritesMode"
          :disabled="busy" @click="toggleFavorites">
          <Star :size="13" aria-hidden="true" />{{ t("收藏") }}
        </button>
      </div>
      <!-- The second row of controls: order, then how far back, then which
           machine.  Sort is the host's (see `quickPasteList`); the other two
           narrow the loaded rows here, so their labels stay one word each and
           the device list is a select rather than a row of chips that would grow
           with every paired machine. -->
      <div class="quick-paste-filters">
        <button type="button" class="chip quick-paste-chip quick-paste-sort"
          :class="{ 'chip--active': sort === 'oldest' }" :aria-label="t('排序')"
          :aria-pressed="sort === 'oldest'" :disabled="busy" @mousedown.prevent @click="toggleSort">
          <ArrowDownUp :size="13" aria-hidden="true" />
          {{ sort === "newest" ? t("最新优先") : t("最旧优先") }}
        </button>
        <div class="quick-paste-times" role="group" :aria-label="t('按时间筛选')">
          <button v-for="chip in timeChips" :key="chip.id" type="button"
            class="chip quick-paste-chip quick-paste-time" :class="{ 'chip--active': timeFilter === chip.id }"
            :aria-pressed="timeFilter === chip.id" :disabled="busy"
            @mousedown.prevent @click="pickTime(chip.id)">{{ chip.label }}</button>
        </div>
        <!-- The select is not `mousedown.prevent`ed: opening a native picker is
             the pointer's job.  The caret comes back with `pickDevice` once the
             choice is made, which is the moment the reader wants to type again. -->
        <select v-if="!favoritesMode" v-model="deviceFilter" class="quick-paste-device" :aria-label="t('按来源设备筛选')"
          :disabled="busy" @change="pickDevice">
          <option v-for="choice in deviceChoices" :key="choice.id" :value="choice.id">
            {{ deviceChoiceLabel(choice) }}
          </option>
        </select>
        <span v-else class="note quick-paste-favorite-note">{{ t("收藏按保存时间筛选") }}</span>
      </div>
      <!-- A read failure replaces the list (there is nothing to show); a pick
           failure sits above it, because the clipboard already holds the clip and
           the row the reader chose is still there to try again.  The retry is a
           new read, which is the only thing that can fix the first kind. -->
      <div v-if="failed" class="quick-paste-empty quick-paste-empty--error" role="alert">
        <span class="quick-paste-empty-icon" aria-hidden="true"><AlertCircle :size="27" /></span>
        <p class="quick-paste-empty-title">{{ t("读取剪贴板历史失败") }}</p>
        <p class="quick-paste-note quick-paste-error">{{ failed }}</p>
          <button type="button" @click="searchNow()"><RefreshCw :size="14" aria-hidden="true" />{{ t("重试") }}</button>
      </div>
      <!-- A background read failed while the last good rows are still shown:
           never blank the list for that.  The rows stay, this line says they
           may be stale and offers a retry; a paste error stays visible too. -->
      <div v-if="!failed && refreshFailed" class="quick-paste-note quick-paste-refresh-error"
        role="alert" data-refresh-error>
        <span>{{ refreshFailed }}</span>
        <button type="button" @click="retryEventRefresh">
          <RefreshCw :size="13" aria-hidden="true" />{{ t("重试") }}
        </button>
      </div>
      <p v-if="!failed && pasteError" class="quick-paste-note quick-paste-error" role="alert">{{ pasteError }}</p>
      <p v-if="busy" class="quick-paste-note quick-paste-pasting" role="status">
        <LoaderCircle class="spinning" :size="15" aria-hidden="true" />{{ t("正在粘贴…") }}
      </p>
      <p v-else-if="loading" class="quick-paste-loading" role="status">
        <LoaderCircle class="spinning" :size="22" aria-hidden="true" />{{ t("正在搜索…") }}
      </p>
      <ul v-if="!failed && visibleRows.length" id="quick-paste-list" ref="listEl" class="quick-paste-list"
        role="listbox" :aria-label="t('剪贴板历史')" @scroll="onListScroll">
        <li v-for="(row, index) in visibleRows" :id="`quick-paste-row-${index}`" :key="row.id"
          class="quick-paste-row" :class="{ 'quick-paste-row--selected': index === selected, 'quick-paste-row--folder': isRemoteFolderRow(row) }"
          role="option" :aria-selected="index === selected"
          @mouseenter="onRowEnter(row, $event, index)" @mousemove="onRowMove(row, $event, index)"
          @mouseleave="onRowLeave" @click="pickOnClick(index, $event)">
          <span v-if="thumbFor(row)" class="quick-paste-glyph quick-paste-glyph--image">
            <img :src="thumbFor(row)" alt="" draggable="false" loading="lazy" />
          </span>
          <span v-else class="quick-paste-glyph" aria-hidden="true">
            <component :is="rowIcon(row)" :size="17" :stroke-width="1.8" />
          </span>
          <span class="quick-paste-body">
            <span class="quick-paste-text">{{ oneLine(previewLabel(row)) }}</span>
            <span class="quick-paste-meta">
              <span class="quick-paste-type">{{ rowTypeLabel(row) }}</span>
              <span v-if="row.pinned" class="quick-paste-pin" :title="t('已置顶')" role="img" :aria-label="t('已置顶')"><Pin :size="11" /></span>
              <span v-if="row.source_name" class="quick-paste-source">{{ row.source_name }}</span>
              <time class="quick-paste-time">{{ shortTime(row.timestamp) }}</time>
            </span>
            <!-- A file still on the other machine: pasting it starts the fetch,
                 and the row says so before the key is pressed. -->
            <span v-if="isRemoteFileRow(row)" class="quick-paste-remote">
              {{ isRemoteFolderRow(row)
                ? t("来自 {name} · 粘贴时取回并解压", { name: remoteSource(row) })
                : t("来自 {name} · 粘贴时取回", { name: remoteSource(row) }) }}
            </span>
          </span>
          <span class="quick-paste-row__action" aria-hidden="true"><CornerDownLeft :size="15" /></span>
        </li>
      </ul>
      <div v-if="!failed && hasMore" class="quick-paste-more">
        <button type="button" :disabled="loadingMore || busy" @mousedown.prevent @click="loadMore">
          {{ loadingMore ? t("正在加载…") : moreFailed ? t("重试") : t("加载更多历史记录") }}
        </button>
        <span v-if="moreFailed" class="quick-paste-note quick-paste-error" role="alert">{{ moreFailed }}</span>
      </div>
      <div v-if="!failed && !loading && !hasMore && !visibleRows.length" class="quick-paste-empty" role="status">
        <span class="quick-paste-empty-icon" aria-hidden="true"><component :is="emptyIcon" :size="27" /></span>
        <p class="quick-paste-empty-title">{{ emptyTitle }}</p>
        <p class="quick-paste-note">{{ emptyHint }}</p>
      </div>
      <footer class="quick-paste-footer">
        <span class="quick-paste-footer__item">{{ t("↑↓ 选择") }}</span>
        <span class="quick-paste-footer__item quick-paste-footer__item--primary">
          {{ selectedIsFolder ? t("Enter 粘贴文件夹") : t("Enter 粘贴") }}
        </span>
        <span class="quick-paste-footer__item">
          {{ selectedIsFolder ? t("Shift+Enter 压缩包") : t("Shift+Enter 纯文本粘贴") }}
        </span>
        <span class="quick-paste-footer__item">{{ t("Esc 关闭") }}</span>
        <span class="quick-paste-footer__item quick-paste-footer__item--pointer">{{ t("单击粘贴") }}</span>
      </footer>
      <!-- The pointer's own card: follows it over an image row, so the row can
           be recognised without leaving the keyboard's list.  Pointer-events
           none because the card is a glance, not a target. -->
      <div v-if="hoverCard" class="quick-paste-preview" :style="hoverStyle" aria-hidden="true">
        <img :src="hoverCard.image" alt="" />
        <p v-if="hoverCard.width && hoverCard.height" class="quick-paste-preview__size">
          {{ hoverCard.width }} × {{ hoverCard.height }}
        </p>
      </div>
    </template>
  </div>
</template>
