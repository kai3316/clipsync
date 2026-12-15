<script setup lang="ts">
import { computed, nextTick, onUnmounted, ref, watch } from "vue";
import { Star, Search, Plus, RefreshCw, Copy, Check, Pencil, Trash2, Save, X, ChevronLeft, ChevronRight, ChevronUp, ChevronDown, Download, Upload, GripVertical, FolderPlus, MoreHorizontal, ListChecks, SendHorizontal } from "@lucide/vue";
import { t } from "../i18n";
import { bridge } from "../api/bridge";
import type { Device, FavoriteSummary } from "../api/types";
import type { createFavoritesStore } from "../stores/favorites";
import { openContextMenu } from "../lib/context-menu";
import { deviceLabel } from "../lib/device-row";
import { useDialog } from "../lib/use-dialog";
import ErrorDetail from "./ErrorDetail.vue";
import EmptyState from "./EmptyState.vue";
import AppDialog from "./AppDialog.vue";
import { SEARCH_DEBOUNCE_MS } from "../lib/search-box";
import { previewText, shortTime } from "../i18n/format";

const props = defineProps<{
  store: ReturnType<typeof createFavoritesStore>;
  enabled: boolean;
  /** Say that a click did something, for the clicks this pane cannot show.
   * The window owns the notice stack and hands one down. */
  notify?: (message: string) => void;
  /** The machine's device rows, for the library's own sync-to-a-peer action.
   *  The window already holds the list; a page that read its own copy would be
   *  a second answer to which devices exist. */
  devices?: Device[];
}>();
const state = props.store.state;
/** Favourites written before pictures were stored kept the history placeholder
 *  ("[Image]") as both title and body.  Treat that as a picture row so the
 *  placeholder is never read as content; the thumbnail is drawn when the store
 *  has one. */
const IMAGE_WORD = t("图片");
const IMAGE_PLACEHOLDERS = new Set(["[Image]", "Image", `[${IMAGE_WORD}]`, IMAGE_WORD]);
function isImageFavorite(item: FavoriteSummary) {
  return !!item.image || IMAGE_PLACEHOLDERS.has(item.title || "") || IMAGE_PLACEHOLDERS.has(item.preview || "");
}
/** A picture's stored title came from the history placeholder; the thumbnail
 *  is the content itself, so the placeholder must not be read aloud as the
 *  row's name. */
function favoriteTitle(item: FavoriteSummary) {
  if (isImageFavorite(item) && (!item.title || IMAGE_PLACEHOLDERS.has(item.title))) {
    return t("图片");
  }
  return item.title || t("未命名");
}
const busy = computed(() => !props.enabled || state.pending);

/* ── Sending the library to a paired device ──────────────────────────── */

/** Whether a device's link is up.
 *
 * The same reading the device list makes: a pairing is what allows a sync, and
 * an offline peer is the one case the picker explains rather than hides. */
function syncOnline(device: Device) {
  // A dual-paired device can be offline on the LAN while its relay channel is
  // up; favourites sync now has a relay route, so that device is reachable too.
  return device.connection_state === "online" || device.relay_online === true;
}
/** The peers this page can push to: a completed pairing, connected first.
 *
 * Ordered rather than filtered by connection, because the reader may well open
 * the picker while the phone is still coming up — the note says so and the row
 * is still named, which is a better answer than a list that looks empty. */
const syncTargets = computed(() => (props.devices || [])
  .filter((device) => device.paired && !device.archived)
  .slice()
  .sort((left, right) => Number(syncOnline(right)) - Number(syncOnline(left))
    || deviceLabel(left).localeCompare(deviceLabel(right), undefined, { numeric: true, sensitivity: "base" })));
const onlineSyncTargets = computed(() => syncTargets.value.filter(syncOnline));
const syncOpen = ref(false);
const syncBusy = ref(false);
const syncMessage = ref("");
const syncDialog = useDialog(syncOpen, () => { syncMessage.value = ""; });
function openSyncPicker() {
  syncMessage.value = "";
  // A paired device is already trusted, so with exactly one online target
  // there is nothing left to ask: the Sync to device button syncs straight to
  // it.  With zero or several online targets the picker still names the choice
  // (and explains why an offline device cannot be picked).
  const online = onlineSyncTargets.value;
  if (online.length === 1) {
    void syncTo(online[0]);
    return;
  }
  syncOpen.value = true;
}
/** Push the library to one device and report what moved.
 *
 * The counts, not "done": a sync that sent nothing because the peer had it all
 * already is a different outcome from one that applied nothing.  The list is
 * re-read only when something was applied — a pure send changes nothing here —
 * and the dialog closes on success because the toast in the window already
 * says the counts and the rows under it are still the reader's. */
async function syncTo(device: Device) {
  if (syncBusy.value || !syncOnline(device)) return;
  syncBusy.value = true;
  syncMessage.value = "";
  try {
    const result = await bridge.syncFavorites(device.id);
    const message = t("已同步到 {name}：发送 {sent} 条，应用 {applied} 条，跳过 {skipped} 条", {
      name: deviceLabel(device), sent: result.sent, applied: result.applied, skipped: result.skipped,
    });
    syncMessage.value = message;
    say(message);
    syncOpen.value = false;
    if (result.applied > 0) await props.store.refresh();
  } catch (error) {
    const detail = String((error as { message?: unknown } | null)?.message || "");
    syncMessage.value = detail ? t("同步失败：{message}", { message: detail }) : t("同步失败");
    say(syncMessage.value);
  } finally {
    syncBusy.value = false;
  }
}

/* ── The editor ──────────────────────────────────────────────────────── */

/** The editor is a dialog opened out of the toolbar or a row's pencil, not a
 * tab of the page.  It is a place of its own, and as a tab it cost the library
 * its whole width whenever it was open; as a dialog the list stays behind it. */
const editorDialog = ref<HTMLDialogElement | null>(null);
const deleting = ref<FavoriteSummary | null>(null);
const deleteDialog = ref<HTMLDialogElement | null>(null);
const discardDialog = ref<HTMLDialogElement | null>(null);
const nextEditor = ref<(() => void) | null>(null);
function navigateEditor(action: () => void) {
  if (busy.value) return;
  if (state.dirty) { nextEditor.value = action; discardDialog.value?.showModal(); }
  else action();
}
/** Open, create or close the editor dialog. */
function editHere(action: () => void) {
  navigateEditor(() => {
    action();
    nextTick(() => {
      if (state.editorOpen && !editorDialog.value?.open) editorDialog.value?.showModal();
    });
  });
}
function closeEditor() {
  navigateEditor(() => {
    props.store.close();
    editorDialog.value?.close();
  });
}
function discard() {
  const action = nextEditor.value;
  nextEditor.value = null;
  discardDialog.value?.close();
  action?.();
}
// A row deleted elsewhere (or a group removed) closes the editor in the store;
// the dialog has to follow, or it would stay open on nothing.
watch(() => state.editorOpen, (open) => {
  if (!open && editorDialog.value?.open) editorDialog.value.close();
});

/* ── The duplicate question ──────────────────────────────────────────── */

/** Say "yes, a second copy": the save runs again with `force`, which tells the
 *  host to write the row the first attempt held back.
 *
 * The body is unchanged — any edit to it would have put this question away —
 * so this is the same favourite the reader was already saving, twice. */
async function saveAnyway() {
  await props.store.save(true);
}
/** Say "no" by going to read the one that is already there.
 *
 * `open` puts the question away itself, and it may put a discard dialog in
 * between: the draft on screen is about to be replaced, and losing it silently
 * is the worse of the two answers. */
function openDuplicate() {
  const other = state.duplicate;
  if (!other || busy.value) return;
  editHere(() => void props.store.open(other.id));
}
watch(deleting, async (item) => {
  await nextTick();
  if (item) deleteDialog.value?.showModal();
  else deleteDialog.value?.close();
});
async function confirmDelete() {
  if (deleting.value && await props.store.delete(deleting.value.id)) deleting.value = null;
}
const exported = ref<{ filepath: string; count: number } | null>(null);
/** How long the copy button keeps saying 已复制路径.  Long enough to read, short
 *  enough that it is an offer again by the time the reader wants it twice. */
const COPIED_HOLD_MS = 2000;
/** Whether the last copy still reads as "just copied".
 *
 * The path is long and the only other sign it went somewhere is a toast that
 * says nothing about *what* was copied, so the button says so itself for a
 * moment and goes back to offering. */
const exportCopied = ref(false);
let exportCopiedTimer: ReturnType<typeof setTimeout> | undefined;
async function copyExportPath() {
  if (!exported.value) return;
  try {
    await navigator.clipboard.writeText(exported.value.filepath);
    exportCopied.value = true;
    clearTimeout(exportCopiedTimer);
    exportCopiedTimer = setTimeout(() => { exportCopied.value = false; }, COPIED_HOLD_MS);
  } catch {
    say(t("无法复制到剪贴板"));
  }
}
onUnmounted(() => clearTimeout(exportCopiedTimer));
async function exportAll(format: "markdown" | "json") {
  exported.value = null;
  exportCopied.value = false;
  const result = await props.store.exportAll(format);
  if (result) exported.value = { filepath: result.filepath, count: result.count };
}
/** The export button opens a menu rather than writing one format.
 *
 * Markdown is for reading and for handing to something else; JSON is the one
 * that can come back, which is what makes 导入 possible at all.  Picking the
 * format is a two-choice question, so it is a menu rather than a second
 * button — the toolbar has four controls and a fifth would make the row read
 * as a launcher. */
function exportMenu(event: MouseEvent) {
  const box = (event.currentTarget as HTMLElement).getBoundingClientRect();
  // Anchored to the button, not to the pointer: a menu opened with the
  // keyboard carries no coordinates, and one at (0, 0) would appear over the
  // sidebar instead of under the control that asked for it.
  openContextMenu({ clientX: Math.round(box.left), clientY: Math.round(box.bottom + 4) }, [
    { id: "markdown", label: t("导出为 Markdown"), disabled: busy.value || !state.libraryTotal,
      run: () => exportAll("markdown") },
    { id: "json", label: t("导出为 JSON（可再导入）"), disabled: busy.value || !state.libraryTotal,
      run: () => exportAll("json") },
  ]);
}

/* ── Importing a library ─────────────────────────────────────────────── */

/** What the last import did, or `null` before one has run.
 *
 * A toast cannot carry this: the interesting half is the count that was
 * *skipped*, and a sentence that disappears after four seconds is the wrong
 * place for a number a reader may want to check against the file they picked.
 */
const imported = ref<{ added: number; skipped: number; total: number } | null>(null);
/** The one sentence an import earns, which is different for each of four
 *  outcomes: nothing was in the file, everything was already here, some of it
 *  was, or all of it was. */
const importReport = computed(() => {
  const result = imported.value;
  if (!result) return "";
  if (!result.total) return t("这个文件里没有收藏");
  if (!result.added) return t("没有新增：{count} 条收藏都已经在库里", { count: result.skipped });
  if (!result.skipped) return t("已导入 {count} 条收藏", { count: result.added });
  return t("已导入 {added} 条收藏，跳过 {skipped} 条已在库中的", {
    added: result.added, skipped: result.skipped,
  });
});
async function importNow() {
  imported.value = null;
  // A picker closed with nothing chosen answers `null` and says nothing: the
  // cancel button is not a failure, and an error band for it would be a lie.
  const result = await props.store.importAll();
  if (result) imported.value = result;
}

/* ── Selecting several rows ──────────────────────────────────────────── */

/** Whether every row on this page is ticked — what turns the all-rows button
 *  into its opposite half. */
const allPicked = computed(() => state.items.length > 0
  && state.items.every((item) => state.selected.includes(item.id)));
const batchDeleteDialog = ref<HTMLDialogElement | null>(null);

/** Ask before deleting a selection.
 *
 * The row's own delete asks; a selection is the same act N times over, and the
 * one thing a reader cannot do is see what they ticked a moment after the bar
 * that said how many. */
function askDeleteSelected() {
  if (busy.value || !state.selected.length) return;
  batchDeleteDialog.value?.showModal();
}
async function confirmDeleteSelected() {
  batchDeleteDialog.value?.close();
  await props.store.deleteSelected();
}

/* ── Groups ──────────────────────────────────────────────────────────── */

const renaming = ref("");
const renameValue = ref("");
const renameInput = ref<HTMLInputElement | null>(null);
const creating = ref(false);
const newGroupName = ref("");
const newGroupInput = ref<HTMLInputElement | null>(null);
const groupToDelete = ref("");
const groupDeleteDialog = ref<HTMLDialogElement | null>(null);
/** Whether the group's favourites go with it.  Reset every time the dialog
 *  opens: a tick left over from the last group deleted would take rows with it
 *  that this reader never chose. */
const purgeGroup = ref(false);

/** Only one group renames at a time, but its input sits inside a `v-for`, so
 * the element arrives through a function ref rather than a string one, which
 * Vue would collect into an array. */
function setRenameInput(element: unknown) {
  renameInput.value = (element as HTMLInputElement | null) ?? null;
}
async function renameInputShown() {
  await nextTick();
  renameInput.value?.focus();
  renameInput.value?.select();
}
async function newGroupInputShown() {
  await nextTick();
  newGroupInput.value?.focus();
}

function selectGroup(group: string) {
  if (busy.value) return;
  props.store.search(state.query, group);
}

/** Empty the search box from the field itself, keeping the caret where the
 *  reader already was: clearing is the start of the next search, not the end
 *  of the last one. */
const searchInput = ref<HTMLInputElement | null>(null);
/** What the box holds, which is not quite what the list was asked about: the
 * words land in the box on the keypress and in `state.query` a moment later,
 * and keeping both is what puts the × beside the first letter. */
const searchText = ref(state.query);
let searchTimer: ReturnType<typeof setTimeout> | undefined;
/** Ask once the typing stops, and keep asking if a write is still open.
 *
 * `store.search` answers nothing while a write is in flight — the rows a new
 * query would filter are the ones that write is about to replace — so a search
 * typed during one would otherwise be dropped, leaving the box holding words
 * the list was never asked about.  The wait re-arms instead of giving up. */
function queueSearch(value: string) {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    if (state.pending) { queueSearch(value); return; }
    props.store.search(value, state.group);
  }, SEARCH_DEBOUNCE_MS);
}
function typeSearch(value: string) {
  searchText.value = value;
  queueSearch(value);
}
function clearSearch() {
  clearTimeout(searchTimer);
  searchText.value = "";
  props.store.search("", state.group);
  // A write in flight answers nothing, and a cleared box over a list that is
  // still filtered is worse than waiting: ask again once it is done.
  if (state.query) queueSearch("");
  searchInput.value?.focus();
}
function clearFilters() {
  clearTimeout(searchTimer);
  searchText.value = "";
  props.store.search("", "");
  searchInput.value?.focus();
}
onUnmounted(() => clearTimeout(searchTimer));
/** The window's Ctrl/Cmd+F lands here, the way it lands on the settings
 * search when the reader is on that page: a page that has a box of its own
 * should not send the chord to another page's. */
function focusSearch() {
  searchInput.value?.focus();
  searchInput.value?.select();
}
defineExpose({ focusSearch });

function startRename(group: string) {
  renaming.value = group;
  renameValue.value = group;
  void renameInputShown();
}
/** The library's own refresh.
 *
 * The list usually comes back as it was and the spinner is gone before the eye
 * reaches it, so the click would otherwise have nothing to show for itself. */
async function refreshNow() {
  await props.store.refresh();
  props.notify?.(state.libraryTotal
    ? t("已刷新 · {count} 条收藏", { count: state.libraryTotal })
    : t("已刷新 · 收藏库是空的"));
}
/** Report a write the pane cannot show on its own.
 *
 * Every one of these is a menu entry or a dialog that closes, and the thing it
 * changed is somewhere the reader is not looking — a group name in the rail, an
 * order among rows.  The window turns them into notices; without a window to
 * report to there is nothing to say them to. */
function say(message: string) {
  props.notify?.(message);
}
async function saveRename() {
  const from = renaming.value;
  const to = renameValue.value.trim();
  renaming.value = "";
  if (!from || !to || from === to) return;
  if (await props.store.renameGroup(from, to)) say(t("分组已重命名为 {name}", { name: to }));
}
function cancelRename() {
  renaming.value = "";
}

async function createGroup() {
  const name = newGroupName.value.trim();
  creating.value = false;
  newGroupName.value = "";
  if (!name) return;
  if (await props.store.createGroup(name)) say(t("已新建分组 {name}", { name }));
}

watch(groupToDelete, async (name) => {
  await nextTick();
  if (name) {
    purgeGroup.value = false;
    groupDeleteDialog.value?.showModal();
  } else groupDeleteDialog.value?.close();
});
async function confirmDeleteGroup() {
  const name = groupToDelete.value;
  const purge = purgeGroup.value;
  const count = state.groupCounts[name] ?? 0;
  groupToDelete.value = "";
  if (!name) return;
  if (!await props.store.deleteGroup(name, purge)) return;
  say(purge
    ? t("已删除分组 {name} 及其中 {count} 条收藏", { name, count })
    : t("已删除分组 {name}", { name }));
}

function groupMenu(event: MouseEvent, group: string) {
  openContextMenu(event, [
    { id: "rename", label: t("重命名"), icon: Pencil, disabled: busy.value,
      run: () => startRename(group) },
    null,
    { id: "delete", label: t("删除分组"), icon: Trash2, danger: true, divider: true,
      disabled: busy.value, run: () => { groupToDelete.value = group; } },
  ]);
}

function favoriteMenu(event: MouseEvent, item: FavoriteSummary) {
  if (state.selecting) return;
  openContextMenu(event, [
    { id: "edit", label: t("编辑收藏"), icon: Pencil, disabled: busy.value,
      run: () => editHere(() => props.store.open(item.id)) },
    { id: "copy", label: t("复制收藏"), icon: Copy, disabled: busy.value,
      run: () => props.store.copy(item.id) },
    null,
    { id: "delete", label: t("删除收藏"), icon: Trash2, danger: true, divider: true,
      disabled: busy.value, run: () => { deleting.value = item; } },
  ]);
}

/* ── Reordering ──────────────────────────────────────────────────────── */

const dragging = ref("");
const dragOver = ref("");
const dragOverGroup = ref("");
let pointerDrag: { id: string; x: number; y: number; started: boolean } | null = null;

/** Start a pointer-driven reorder from the grip.
 *
 * Tauri's window keeps the OS drop target enabled, which means the webview does
 * not deliver HTML5 drag events on Windows: the grip looked draggable and did
 * nothing.  A pointer drag is the same gesture without that dependency. */
function pointerDragStart(event: PointerEvent, item: FavoriteSummary) {
  if (busy.value || event.button !== 0 || state.selecting) return;
  pointerDrag = { id: item.id, x: event.clientX, y: event.clientY, started: false };
  event.preventDefault();
  window.addEventListener("pointermove", pointerDragMove);
  window.addEventListener("pointerup", pointerDragEnd);
  window.addEventListener("pointercancel", pointerDragCancel);
}
function pointerDragMove(event: PointerEvent) {
  const drag = pointerDrag;
  if (!drag) return;
  if (!drag.started) {
    if (Math.hypot(event.clientX - drag.x, event.clientY - drag.y) < 5) return;
    drag.started = true;
    dragging.value = drag.id;
  }
  event.preventDefault();
  const under = document.elementFromPoint(event.clientX, event.clientY);
  const groupEl = under?.closest<HTMLElement>("[data-favorite-group]");
  if (groupEl) {
    dragOver.value = "";
    dragOverGroup.value = groupEl.dataset.favoriteGroup || "";
    return;
  }
  dragOverGroup.value = "";
  const row = under?.closest<HTMLElement>(".favorite-row");
  const id = row?.dataset.favoriteId || "";
  dragOver.value = id && id !== drag.id ? id : "";
}
async function pointerDragEnd(event: PointerEvent) {
  const drag = pointerDrag;
  const under = document.elementFromPoint(event.clientX, event.clientY);
  const groupEl = under?.closest<HTMLElement>("[data-favorite-group]");
  const target = under?.closest<HTMLElement>(".favorite-row");
  const targetId = target?.dataset.favoriteId || "";
  pointerDragCleanup();
  if (!drag?.started) return;
  if (groupEl) {
    await report(await props.store.moveToGroup(drag.id, groupEl.dataset.favoriteGroup || ""));
    return;
  }
  if (targetId && targetId !== drag.id) {
    await report(await props.store.reorder(drag.id, targetId));
  }
}
function pointerDragCancel() {
  pointerDragCleanup();
}
function pointerDragCleanup() {
  pointerDrag = null;
  dragging.value = "";
  dragOver.value = "";
  dragOverGroup.value = "";
  window.removeEventListener("pointermove", pointerDragMove);
  window.removeEventListener("pointerup", pointerDragEnd);
  window.removeEventListener("pointercancel", pointerDragCancel);
}
async function step(index: number, direction: number) {
  await report(await props.store.step(index, direction));
}
/** Say whether the new order was kept.
 *
 * The row is already in its new place by the time the answer arrives — the
 * store paints the move first and puts it back if the write is refused — so
 * silence would leave the reader believing a dropped drag was saved. */
function report(saved: boolean) {
  say(saved ? t("顺序已保存") : t("保存顺序失败"));
}
</script>

<template>
  <section class="favorites-view" :aria-label="t('收藏库')">
    <div v-if="!enabled" class="empty empty--page"><Star :size="36" /><h2>{{ t("收藏库暂不可用") }}</h2></div>
    <template v-else>
      <!-- Outside the library and the dialog: an error can come from either. -->
      <div v-if="state.error" class="error-band" role="alert">
        <div>
          <strong>{{ state.error.message }}</strong>
          <ErrorDetail :code="state.error.code" :message="state.error.message" />
        </div>
      </div>

      <div class="page-col">
        <div class="favorites-topbar">
        <div class="toolbar toolbar--inset favorites-toolbar">
          <label class="search"><Search :size="17" /><input ref="searchInput" :aria-label="t('搜索收藏')" :placeholder="t('搜索收藏')"
            :value="searchText" maxlength="512" :disabled="!props.enabled"
            @input="typeSearch(($event.target as HTMLInputElement).value)"
            @keydown.esc.prevent="clearSearch"
          /><button v-if="searchText" type="button" class="search-clear" :aria-label="t('清除搜索')" :title="t('清除搜索')" @click.prevent="clearSearch"><X :size="14" /></button></label>
          <!-- The buttons are one cluster: wrapping the row must never drop a
               single icon onto a line of its own, which is what happened once the
               sync button joined the row (search grew to its 420px cap and the
               import button fell to a second line). -->
          <div class="favorites-toolbar-actions">
            <button class="icon-button" :aria-label="t('刷新收藏')" :title="t('刷新收藏')" :disabled="busy || state.loading" @click="refreshNow"><RefreshCw :size="18" :class="{ spinning: state.loading }" /></button>
            <!-- Only shown when there is somewhere to sync to: a button that can
                 only open a picker with nothing in it is a control that reports
                 the absence of a pairing, which the devices page already does. -->
            <button v-if="syncTargets.length" :aria-label="t('同步到设备')" :title="t('同步到设备')" :disabled="busy || syncBusy" @click="openSyncPicker"><SendHorizontal :size="18" />{{ t("同步到设备") }}</button>
            <button v-if="!state.selecting" class="icon-button" :aria-label="t('批量选择收藏')" :title="t('批量选择收藏')" :disabled="busy || !state.items.length" @click="props.store.selectMode(true)"><ListChecks :size="18" /></button>
            <button :aria-label="t('新建收藏')" :disabled="busy" @click="editHere(store.create)"><Plus :size="18" />{{ t("新建") }}</button>
            <button class="icon-button" :aria-label="t('导出全部收藏')" :title="t('选择导出格式')" :disabled="busy || !state.libraryTotal" @click="exportMenu"><Download :size="18" /></button>
            <!-- Import has no disabled-on-empty-list logic: an empty library is
                 exactly when a reader reaches for it. -->
            <button class="icon-button" :aria-label="t('导入收藏')" :title="t('从 ClipSync 导出的 JSON 文件导入收藏')" :disabled="busy" @click="importNow"><Upload :size="18" /></button>
          </div>
        </div>
        <!-- The groups are a filter row now, not a column beside the list: the
             list gets the card's full width, and the group the list is filtered
             to is one click away on the same surface as its search. -->
        <div class="favorites-groupbar" role="group" :aria-label="t('收藏分组')">
          <span class="favorites-groupbar-label">{{ t("收藏分组") }}</span>
          <div class="group-line" :class="{ active: !state.group }">
            <button class="group-row" :class="{ active: !state.group }" :disabled="busy" @click="selectGroup('')">
              <span class="group-name">{{ t("全部分组") }}</span><span class="group-count">{{ state.libraryTotal }}</span>
            </button>
          </div>
          <!-- 重命名 and 删除 were on this row's right-click menu and nowhere
               else, which is to say nowhere a reader would look for them.  The
               menu keeps both — the row is still the thing they act on — and
               the button beside it is the way in that can be seen. -->
          <div v-for="group in state.groups" :key="group" class="group-line"
            :class="{ active: state.group === group, 'group-drop': dragOverGroup === group }"
            :data-favorite-group="group">
            <button v-if="renaming !== group" class="group-row" :class="{ active: state.group === group }" :disabled="busy"
              @click="selectGroup(group)" @contextmenu.prevent="groupMenu($event, group)">
              <span class="group-name">{{ group }}</span>
              <span class="group-count">{{ state.groupCounts[group] ?? 0 }}</span>
            </button>
            <input v-else :ref="setRenameInput" class="group-input" :aria-label="t('重命名分组 {name}', { name: group })"
              :value="renameValue" maxlength="128" @input="renameValue = ($event.target as HTMLInputElement).value"
              @keydown.enter="saveRename" @keydown.escape="cancelRename" @blur="saveRename" />
            <button v-if="renaming !== group" class="group-more" type="button"
              :aria-label="t('分组操作 {name}', { name: group })" :title="t('重命名或删除分组')"
              :disabled="busy" @click="groupMenu($event, group)"><MoreHorizontal :size="15" /></button>
          </div>
          <input v-if="creating" ref="newGroupInput" class="group-input" :aria-label="t('新分组名称')"
            :placeholder="t('分组名称')" :value="newGroupName" maxlength="128"
            @input="newGroupName = ($event.target as HTMLInputElement).value"
            @keydown.enter="createGroup" @keydown.escape="creating = false" @blur="createGroup" />
          <button class="icon-button" :aria-label="t('新建分组')" :title="t('新建分组')" :disabled="busy || creating" @click="creating = true; newGroupInputShown()"><FolderPlus :size="16" /></button>
        </div>
        </div>
        <div v-if="exported" class="note export-line" role="status">
          <span>{{ t("已导出 {count} 条收藏 → {path}", { count: exported.count, path: exported.filepath }) }}</span>
          <button type="button" class="export-line__copy" :aria-label="exportCopied ? t('已复制路径') : t('复制导出路径')" @click="copyExportPath">
            <component :is="exportCopied ? Check : Copy" :size="14" />{{ exportCopied ? t("已复制路径") : t("复制路径") }}
          </button>
        </div>
        <!-- The selection bar.  A line of its own rather than a replaced
             toolbar: the search box stays usable, which matters because the
             reason to select twenty rows is usually a search that found them. -->
        <div v-if="state.selecting" class="note selection-bar" role="status">
          <span>{{ state.selected.length
            ? t("已选 {count} 条", { count: state.selected.length })
            : t("勾选要处理的收藏") }}</span>
          <button type="button" class="selection-bar__pick" @click="props.store.selectPage()">
            {{ allPicked ? t("取消全选") : t("全选本页") }}</button>
          <button type="button" class="selection-bar__delete danger" :disabled="busy || !state.selected.length"
            @click="askDeleteSelected">{{ t("删除所选") }}</button>
          <button type="button" class="selection-bar__exit" @click="props.store.selectMode(false)">{{ t("退出选择") }}</button>
        </div>
        <!-- The import's own line, for the same reason: what it did is a count
             of rows that are now in a list the reader is not looking at. -->
        <div v-if="imported" class="note export-line" role="status">
          <span>{{ importReport }}</span>
        </div>
        <div class="favorites-workspace card card--flush">
          <section class="favorites-list" :aria-label="t('收藏条目')" :aria-busy="state.loading">
            <!-- Loading and empty are different states that used to share this
                 one box; the loading half gets a sentence and no button, and
                 the empty half says what a favourite is and how to make one. -->
            <EmptyState v-if="state.loading && !state.items.length" size="inset" loading
              :title="t('正在读取收藏…')" />
            <EmptyState v-else-if="!state.items.length" :icon="Star" size="inset"
              :title="state.libraryTotal ? t('没有符合当前筛选条件的收藏') : t('暂无收藏')"
              :description="state.libraryTotal
                ? (state.query ? t('没有找到“{query}”', { query: state.query }) : t('换个分组或清除筛选条件试试。'))
                : t('收藏是长期保存的片段：在历史记录里点星标存一条，或者在这里直接写一条。')"
              :action="state.libraryTotal ? t('清除筛选') : t('新建收藏')" :disabled="busy"
              @action="state.libraryTotal ? clearFilters() : editHere(store.create)" />
            <article v-for="(item, index) in state.items" :key="item.id" class="favorite-row"
              :data-favorite-id="item.id"
              :class="{ selected: state.selectedId === item.id, dragging: dragging === item.id, 'drag-over': dragOver === item.id,
                picking: state.selecting, picked: state.selected.includes(item.id) }"
              @contextmenu.prevent="favoriteMenu($event, item)"
              @click="state.selecting && props.store.toggleSelect(item.id)">
              <!-- In selection mode the handle gives its place to the tick, and
                   the row's own buttons go: a row that is being collected is not
                   a row being edited, copied or deleted one at a time, and three
                   disabled buttons would be three things to read for nothing. -->
              <label v-if="state.selecting" class="favorite-pick">
                <input type="checkbox" :checked="state.selected.includes(item.id)"
                  :aria-label="t('选择 {title}', { title: favoriteTitle(item) })"
                  @click.stop @change="props.store.toggleSelect(item.id)" />
              </label>
              <span v-else class="drag-handle" :draggable="false" :aria-hidden="true"
                @pointerdown="pointerDragStart($event, item)"><GripVertical :size="15" /></span>
              <img v-if="item.image" class="favorite-thumb" :src="item.image" alt="" loading="lazy" />
              <span v-else-if="isImageFavorite(item)" class="favorite-thumb favorite-thumb--empty" aria-hidden="true">🖼</span>
              <div class="favorite-summary"><span class="favorite-row-title">{{ favoriteTitle(item) }}</span><p v-if="!isImageFavorite(item)">{{ previewText(item.preview) }}</p>
                <!-- The group, and only the group.  A zero-based position used to
                     follow it — the editor's own 位置 field, spelled out in the
                     middle of a list that already shows the order by being in it,
                     and reading as a mystery to anyone who had not opened the
                     editor.  Placement is what the handle and the arrow buttons are for. -->
                <span class="note">{{ item.group || t('未分组') }}<template v-if="item.created"> · {{ shortTime(item.created) }}</template></span></div>
              <div v-if="!state.selecting" class="row-step">
                <button type="button" class="icon-button" :aria-label="t('上移')" :title="t('上移')" :disabled="busy || index === 0" @click="step(index, -1)"><ChevronUp :size="16" /></button>
                <button type="button" class="icon-button" :aria-label="t('下移')" :title="t('下移')" :disabled="busy || index === state.items.length - 1" @click="step(index, 1)"><ChevronDown :size="16" /></button>
              </div>
              <div v-if="!state.selecting" class="row-actions">
                <button class="icon-button" :aria-label="t('编辑收藏 {title}', { title: favoriteTitle(item) })" :title="t('编辑收藏')" :disabled="busy" @click="editHere(() => props.store.open(item.id))"><Pencil :size="17" /></button>
                <button class="icon-button" :aria-label="t('复制收藏 {title}', { title: favoriteTitle(item) })" :title="t('复制收藏')" :disabled="busy" @click="props.store.copy(item.id)"><Check v-if="state.copiedId === item.id" :size="17" /><Copy v-else :size="17" /></button>
                <button class="icon-button" :aria-label="t('删除收藏 {title}', { title: favoriteTitle(item) })" :title="t('删除收藏')" :disabled="busy" @click="deleting = item"><Trash2 :size="17" /></button>
              </div>
            </article>
          </section>
        </div>
        <!-- A footer of the page, not the last row of the list.  Inside the
             scroller it sat after thirty rows (and after five, on a default
             library): a reader with a second page had to scroll the whole list
             to learn there was one.  It also showed "0 / 0" under an empty
             library.  Same shape as history's footer, and only drawn when
             there is a page to turn to. -->
        <footer v-if="state.total > state.limit" class="pagination">
          <span>{{ state.offset + 1 }}–{{ Math.min(state.offset + state.limit, state.total) }} / {{ state.total }}</span>
          <button class="icon-button" :aria-label="t('收藏上一页')" :title="t('上一页')" :disabled="busy || state.loading || !state.offset" @click="store.page(-1)"><ChevronLeft :size="18" /></button>
          <button class="icon-button" :aria-label="t('收藏下一页')" :title="t('下一页')" :disabled="busy || state.loading || state.offset + state.limit >= state.total" @click="store.page(1)"><ChevronRight :size="18" /></button>
        </footer>
      </div>

      <dialog ref="editorDialog" class="modal favorite-editor-dialog"
        aria-labelledby="favorite-editor-title" @cancel.prevent="closeEditor">
        <form v-if="state.editorOpen" class="favorite-editor" :aria-label="t('收藏编辑器')" :aria-busy="state.detailLoading || state.pending" @submit.prevent="store.save()">
          <div class="editor-heading card-head"><h2 id="favorite-editor-title">{{ state.selectedId ? t('编辑收藏') : t('新建收藏') }}{{ state.dirty ? ' *' : '' }}</h2>
            <button class="icon-button" type="button" :aria-label="t('关闭收藏编辑器')" :title="t('关闭编辑器')" :disabled="busy" @click="closeEditor"><X :size="18" /></button></div>
          <p v-if="state.detailLoading" role="status">{{ t("正在读取完整内容") }}</p>
          <p v-if="state.stale" role="status">{{ t("收藏已在其他位置更新。") }}</p>
          <!-- The save that matched a body already in the library comes back as
               a question rather than as a second copy or a refusal: the same
               snippet under two titles is a thing readers do on purpose, and a
               silent merge would take the second title away from them.  The
               title of the row it matched is in the sentence because "there is
               already one" is not something anyone can act on without knowing
               which. -->
          <div v-if="state.duplicate" class="note duplicate-line" role="status">
            <p>{{ t("收藏库里已有一条内容完全相同的收藏：{title}", { title: state.duplicate.title || t('未命名') }) }}</p>
            <p>{{ t("已存在相似条目，仍要新建？") }}</p>
            <div class="duplicate-line__actions">
              <button type="button" :disabled="busy" @click="openDuplicate">{{ t("打开那一条") }}</button>
              <button type="button" class="primary" :disabled="busy" @click="saveAnyway">{{ t("仍然新建") }}</button>
              <button type="button" :disabled="busy" @click="store.dismissDuplicate()">{{ t("再改改") }}</button>
            </div>
          </div>
          <button v-if="state.selectedId && (!state.loaded || state.stale)" type="button" :disabled="busy || state.detailLoading"
            @click="navigateEditor(() => store.open(state.selectedId!))"><RefreshCw :size="17" />{{ t("重新读取") }}</button>
          <fieldset :disabled="busy || state.detailLoading || !state.loaded">
            <label for="favorite-title">{{ t("标题") }}</label>
            <input id="favorite-title" :value="state.draft.title" maxlength="256" @input="store.edit({ title: ($event.target as HTMLInputElement).value })" />
            <label for="favorite-group">{{ t("分组") }}</label>
            <input id="favorite-group" :value="state.draft.group" maxlength="128" list="favorite-groups" @input="store.edit({ group: ($event.target as HTMLInputElement).value })" />
            <datalist id="favorite-groups"><option v-for="group in state.groups" :key="group" :value="group" /></datalist>
            <!-- The sort number, folded away.  It is a real field — the backend
                 orders by it and the drag handle writes it — but it is not one of
                 the three things a favourite is (title, group, content), and a
                 zero-based counter sitting between 分组 and 内容 read as a fourth
                 fact the reader had to decide about.  Placement is what the
                 handle and arrow buttons write.  See U62. -->
            <details v-if="state.selectedId" class="editor-advanced">
              <summary>{{ t("高级") }}</summary>
              <p class="note">{{ t("位置是从 0 开始的排序号：数字小的排在前面。拖动列表里的手柄会改写它。") }}</p>
              <label for="favorite-position">{{ t("位置") }}</label>
              <input id="favorite-position" type="number" min="0" step="1" :value="state.draft.position" @input="store.edit({ position: ($event.target as HTMLInputElement).valueAsNumber })" />
            </details>
            <label for="favorite-content">{{ t("内容") }}</label>
            <textarea id="favorite-content" :value="state.draft.content" maxlength="65536" rows="14" @input="store.edit({ content: ($event.target as HTMLTextAreaElement).value })" />
            <button class="primary" type="submit" :disabled="!state.dirty"><Save :size="17" />{{ state.pending ? t('正在保存') : t('保存') }}</button>
          </fieldset>
        </form>
      </dialog>
    </template>
    <!-- Where the library goes.  A paired device is named here rather than
         assumed, and an offline one is kept on the list with its state so the
         page can say why it cannot be picked instead of showing an empty
         picker. -->
    <AppDialog ref="syncDialog" heading-id="favorites-sync-title" :title="t('同步到设备')" @close="syncOpen = false" @cancel="syncOpen = false">
      <template v-if="syncOpen">
        <p class="note">{{ t("把收藏发送到另一台已配对的设备；对方需要在线。") }}</p>
        <p class="note">{{ t("已配对的设备会直接合并收藏，不需要对方再确认；通过互联网配对的设备同样可以同步。") }}</p>
        <ul class="sync-target-list" :aria-label="t('已配对的设备')">
          <li v-for="device in syncTargets" :key="device.id">
            <button type="button" class="sync-target" :disabled="syncBusy || !syncOnline(device)" @click="syncTo(device)">
              <span class="sync-target__name">{{ deviceLabel(device) }}</span>
              <span class="sync-target__state" :class="{ 'sync-target__state--online': syncOnline(device) }">{{ syncOnline(device) ? t("在线") : t("离线") }}</span>
            </button>
          </li>
        </ul>
        <p v-if="!onlineSyncTargets.length" class="note" role="status">{{ t("设备需要在线才能同步，请先连接或等待它上线。") }}</p>
        <p v-if="syncMessage" role="status" class="note">{{ syncMessage }}</p>
      </template>
      <template #actions>
        <button autofocus @click="syncOpen = false">{{ t("关闭") }}</button>
      </template>
    </AppDialog>
    <dialog ref="deleteDialog" class="modal" aria-labelledby="favorite-delete-title" @close="deleting = null" @cancel="deleting = null">
      <h2 id="favorite-delete-title">{{ t("删除收藏？") }}</h2><p>{{ t("{title} 将被永久删除。", { title: deleting?.title || t('未命名') }) }}</p>
      <p v-if="state.error" class="modal-error small" role="alert" :title="state.error.code">{{ state.error.message }}</p>
      <div class="modal-actions"><button autofocus @click="deleting = null">{{ t("取消") }}</button><button class="danger" :disabled="busy || !deleting" @click="confirmDelete">{{ t("删除收藏") }}</button></div>
    </dialog>
    <dialog ref="groupDeleteDialog" class="modal" aria-labelledby="favorite-group-delete-title" @close="groupToDelete = ''" @cancel="groupToDelete = ''">
      <h2 id="favorite-group-delete-title">{{ t("删除分组？") }}</h2>
      <!-- Two sentences, not one with a checkbox under it: what the dialog is
           about to do is the thing that changes when the tick goes on, and a
           promise that the favourites are kept cannot stay on screen while
           they are being deleted. -->
      <p v-if="!purgeGroup">{{ t("分组 {group} 中的 {count} 条收藏会移到未分组，收藏本身不会被删除。", { group: groupToDelete, count: state.groupCounts[groupToDelete] ?? 0 }) }}</p>
      <p v-else class="danger-text">{{ t("分组 {group} 和其中的 {count} 条收藏都会被删除，此操作不可撤销。", { group: groupToDelete, count: state.groupCounts[groupToDelete] ?? 0 }) }}</p>
      <label class="modal-check">
        <input type="checkbox" v-model="purgeGroup" :disabled="busy || !(state.groupCounts[groupToDelete] ?? 0)">
        <span>{{ t("连同其中的 {count} 条收藏一起删除", { count: state.groupCounts[groupToDelete] ?? 0 }) }}</span>
      </label>
      <div class="modal-actions"><button autofocus @click="groupToDelete = ''">{{ t("取消") }}</button><button class="danger" :disabled="busy" @click="confirmDeleteGroup">{{ purgeGroup ? t("删除分组和收藏") : t("删除分组") }}</button></div>
    </dialog>
    <dialog ref="batchDeleteDialog" class="modal" aria-labelledby="favorite-batch-delete-title">
      <h2 id="favorite-batch-delete-title">{{ t("删除所选的 {count} 条收藏？", { count: state.selected.length }) }}</h2>
      <p>{{ t("这 {count} 条收藏将被永久删除。", { count: state.selected.length }) }}</p>
      <div class="modal-actions"><button autofocus @click="batchDeleteDialog?.close()">{{ t("取消") }}</button><button class="danger" :disabled="busy" @click="confirmDeleteSelected">{{ t("删除收藏") }}</button></div>
    </dialog>
    <dialog ref="discardDialog" class="modal" aria-labelledby="favorite-discard-title" @close="nextEditor = null" @cancel="nextEditor = null">
      <h2 id="favorite-discard-title">{{ t("放弃未保存的修改？") }}</h2><p>{{ t("当前收藏的修改尚未保存。") }}</p>
      <div class="modal-actions"><button autofocus @click="discardDialog?.close()">{{ t("继续编辑") }}</button><button class="danger" :disabled="busy" @click="discard">{{ t("放弃修改") }}</button></div>
    </dialog>
  </section>
</template>
