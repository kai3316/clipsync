<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import type { SidecarEvent } from "../api/types";
import { setLocale, t } from "../i18n";
import { size as formatSize, speed as formatSpeed } from "../i18n/format";
import { applyAppearanceTheme } from "../lib/theme";
import { transferProgressApi } from "./api";
import {
  TRANSFER_PROGRESS_HIDE_GRACE_MS,
  TRANSFER_PROGRESS_POLL_MS,
  applyChatEvent,
  applyChatFeed,
  buildRows,
  directionLabel,
  statusLabel,
  type ChatProgress,
  type ProgressRow,
  type TransferProgressSnapshot,
} from "./progress";

/**
 * The always-on-top transfer progress panel.
 *
 * A third window of the shell (`transfer-progress`), frameless, out of the
 * taskbar and never focusable.  It is shown by the host when a file transfer,
 * chat attachment or folder preparation starts, and hides itself after a short
 * grace once nothing is in flight — it is the report, not a place to act: no
 * cancel button, no toasts, no other notification.  Everything it knows comes
 * from `transfer_progress_state` (polled while showing) and the narrow slice of
 * sidecar events the host forwards; the state model lives in `progress.ts`.
 */

const DEFAULT_RETENTION_DAYS = 7;

/** What the last poll drew.  Empty while nothing is in flight. */
const rows = ref<ProgressRow[]>([]);
/**
 * The previous non-empty frame.  Shown only during the hide grace, so a row at
 * 100% stays readable for a moment instead of the window vanishing the instant
 * its transfer leaves the active list.
 */
const lastRows = ref<ProgressRow[]>([]);
const displayRows = computed<ProgressRow[]>(() => (rows.value.length ? rows.value : lastRows.value));
const retentionDays = ref(DEFAULT_RETENTION_DAYS);
const retentionNote = computed(() =>
  retentionDays.value > 0
    ? t("局域网直传，完成后可直接在目标位置粘贴；下载文件默认保留 {days} 天，可在设置调整。", {
      days: retentionDays.value,
    })
    : t("局域网直传，完成后可直接在目标位置粘贴；下载文件不会自动清理，可在设置调整。"),
);

/** Chat file transfers followed between polls; the host's feed keeps only the latest. */
const chatTracker = new Map<string, ChatProgress>();
let pollTimer: number | undefined;
let graceTimer: number | undefined;
let unlisten: (() => void) | undefined;
let disposed = false;
let polling = false;
let pollAgain = false;
/** Wall-clock ms of the last activity this page observed; passed to `hide`. */
let lastActiveAt = 0;

function clearGrace() {
  if (graceTimer === undefined) return;
  window.clearTimeout(graceTimer);
  graceTimer = undefined;
}

function stopPolling() {
  if (pollTimer === undefined) return;
  window.clearInterval(pollTimer);
  pollTimer = undefined;
}

async function loadSettings() {
  try {
    const settings = await transferProgressApi.settings();
    if (disposed) return;
    // The panel is its own document: it never inherits the main window's
    // locale or theme, so it applies the stored ones itself, exactly like the
    // quick-paste overlay does.
    setLocale(settings?.language);
    applyAppearanceTheme(settings?.appearance_mode);
    const days = Number(settings?.file_retention_days);
    retentionDays.value =
      Number.isFinite(days) && days >= 0 ? Math.floor(days) : DEFAULT_RETENTION_DAYS;
  } catch {
    // Keep the defaults already on screen: a panel whose sidecar is still
    // starting should not turn into an error box.
  }
}

async function hidePanel(since: number) {
  try {
    const result = await transferProgressApi.hide(since);
    // The host refused because a transfer event re-showed the panel while the
    // hide was in flight.  Go back to polling; the next poll paints the new row
    // instead of leaving a hidden window holding a live one.
    if (!disposed && result?.hidden === false) startPolling(false);
  } catch {
    // The host is going away; there is nothing left to hide.
  }
}

function armHide() {
  if (graceTimer !== undefined || disposed) return;
  graceTimer = window.setTimeout(() => {
    graceTimer = undefined;
    stopPolling();
    const idleSince = lastActiveAt;
    rows.value = [];
    lastRows.value = [];
    chatTracker.clear();
    void hidePanel(idleSince);
  }, TRANSFER_PROGRESS_HIDE_GRACE_MS);
}

async function pollOnce() {
  if (disposed) return;
  if (polling) {
    // A poll is in flight; this request came from an event.  Run once more when
    // it lands, because its snapshot may predate that event.
    pollAgain = true;
    return;
  }
  polling = true;
  try {
    const snapshot = (await transferProgressApi.state()) as TransferProgressSnapshot;
    if (disposed) return;
    const now = Number(snapshot?.now) > 0 ? Number(snapshot.now) : Date.now();
    applyChatFeed(chatTracker, snapshot?.feed?.chat, now);
    const next = buildRows(snapshot, chatTracker, now);
    rows.value = next;
    if (next.length) {
      clearGrace();
      lastRows.value = next;
      lastActiveAt = Math.max(lastActiveAt, Date.now());
    } else {
      // Keep a finished percentage readable through the grace, but drop a
      // "preparing folder…" row the moment the host says the prep is over: that
      // row is only ever true while it is extracting.
      lastRows.value = lastRows.value.filter(row => row.kind !== "prepare");
      armHide();
    }
  } catch {
    if (disposed) return;
    // The sidecar is restarting or gone: whatever was moving has ended as far
    // as this panel can see it.  Keep the last frame through the grace, then
    // hide — never show an error here.
    chatTracker.clear();
    rows.value = [];
    armHide();
  } finally {
    polling = false;
    if (pollAgain && !disposed) {
      pollAgain = false;
      void pollOnce();
    }
  }
}

function startPolling(refreshSettings = false) {
  if (disposed) return;
  if (refreshSettings) void loadSettings();
  if (pollTimer === undefined) {
    pollTimer = window.setInterval(() => {
      void pollOnce();
    }, TRANSFER_PROGRESS_POLL_MS);
  }
  void pollOnce();
}

function onSidecarEvent(event: SidecarEvent) {
  if (disposed || !event) return;
  // Any forwarded event says the host just showed the panel (or that a row it
  // is drawing ended): drop a pending hide and look again now.
  lastActiveAt = Date.now();
  clearGrace();
  if (event.name === "chat.file.progress" || event.name === "chat.file.done") {
    applyChatEvent(chatTracker, event, Date.now());
  }
  if (pollTimer === undefined) startPolling(true);
  else void pollOnce();
}

onMounted(async () => {
  lastActiveAt = Date.now();
  try {
    unlisten = await transferProgressApi.onEvent(onSidecarEvent);
  } catch {
    unlisten = undefined;
  }
  if (disposed) {
    try { unlisten?.(); } catch { /* nothing left to release */ }
    unlisten = undefined;
    return;
  }
  // Language/theme first, so the first painted frame is already in the right
  // one; the poll starts regardless in case the settings read is slow.
  await loadSettings();
  if (disposed) return;
  startPolling(false);
});

onBeforeUnmount(() => {
  disposed = true;
  stopPolling();
  clearGrace();
  try {
    unlisten?.();
  } catch {
    // Already unlistened by the host.
  }
  unlisten = undefined;
  chatTracker.clear();
});
</script>

<template>
  <main class="transfer-progress" role="region" :aria-label="t('文件传输进度')">
    <header class="tp-head">
      <span class="tp-dot" aria-hidden="true"></span>
      <span class="tp-title">{{ t("文件正在设备间直接传输…") }}</span>
    </header>
    <div class="tp-rows" role="list">
      <div v-for="row in displayRows" :key="row.key" class="tp-row" role="listitem">
        <div class="tp-row-head">
          <span class="tp-name" :title="row.filename">{{ row.filename }}</span>
          <span v-if="statusLabel(row)" class="tp-status">{{ statusLabel(row) }}</span>
          <span class="tp-percent">{{ row.percent === null ? "" : `${Math.round(row.percent)}%` }}</span>
        </div>
        <div
          v-if="row.percent !== null"
          class="tp-bar"
          role="progressbar"
          :aria-label="row.filename"
          aria-valuemin="0"
          aria-valuemax="100"
          :aria-valuenow="Math.round(row.percent)"
        >
          <span class="tp-bar-fill" :style="{ width: `${row.percent}%` }"></span>
        </div>
        <div v-else class="tp-bar tp-bar--indeterminate" role="progressbar" :aria-label="row.filename">
          <span class="tp-bar-fill"></span>
        </div>
        <div
          v-if="directionLabel(row) || row.size > 0 || formatSpeed(row.speed) || row.eta"
          class="tp-meta"
        >
          <span v-if="directionLabel(row)" class="tp-direction">{{ directionLabel(row) }}</span>
          <span v-if="row.size > 0">{{ formatSize(row.transferred) }} / {{ formatSize(row.size) }}</span>
          <span v-if="formatSpeed(row.speed)">{{ formatSpeed(row.speed) }}</span>
          <span v-if="row.eta">{{ t("剩余 {eta}", { eta: row.eta }) }}</span>
        </div>
      </div>
    </div>
    <p class="tp-note">{{ retentionNote }}</p>
  </main>
</template>
