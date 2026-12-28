<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import { Bell, BellOff, Check, ChevronDown, ChevronUp, Clock, Copy, MessageCircle, Paperclip, Plus, RefreshCw, Send, Smartphone, Trash2, X } from "@lucide/vue";
import { bridge, type PhoneChatMessage } from "../api/bridge";
import { currentLocale, t } from "../i18n";
import { systemText } from "../i18n/chat";
import { dayLabel, shortTime, size } from "../i18n/format";
import { isMenuKey, keyboardMenuPoint, openContextMenu } from "../lib/context-menu";
import { chatReachable, deviceLabel } from "../lib/device-row";
import { chatDraft, setChatDraft } from "../lib/chat-drafts";
import { announce } from "../lib/status";
import { copyText } from "../lib/clipboard";
import EmptyState from "./EmptyState.vue";
import { chatReceipt, deliveryIcon, deliveryLabel, type DeliveryStatus } from "../stores/delivery";
import type { ChatEntry, ChatSession, Device } from "../api/types";

/** Relay receipts by msg_id, owned by the application store.
 *
 * Optional so the view still renders on its own (a test mount, or a host that
 * never reports delivery): with no map every bubble simply has no pill.
 */
const props = withDefaults(defineProps<{
  /** Say that a click did something, for the clicks this page cannot show.
   * The window owns the notice stack and hands one down; a page mounted
   * without it — a unit test — simply has nothing to report to. */
  notify?: (message: string) => void;
  receipts?: Record<string, DeliveryStatus>;
  /** A conversation to open on arrival, handed over by the device row's
   * 打开聊天.  The page keeps owning which session is selected — it is the one
   * polling the list — so this is a request it answers, not a selection. */
  openSession?: string;
  /** Files dropped on the window while this page is open, for this page to
   *  send to the selected conversation.  The window owns the drop target (the
   * native host is the only side that knows the paths), so it stages them here
   * instead of opening the transfers page: a drop on a conversation is an
   * attachment, and yanking the reader to another page over it was the reported
   * bug.  Answers with `dropped` once taken, or `fallback` when there is no
   * conversation that could take them. */
  dropped?: string[];
}>(), {
  receipts: () => ({}),
  openSession: "",
  dropped: () => [],
});
const emit = defineEmits<{
  opened: [];
  selected: [sessionId: string];
  /** An invitation was answered here, so the notice that announced it — if one
   *  is still up — is over: the same question must not be asked twice. */
  answered: [sessionId: string];
  /** The staged files have been taken (sent, or refused with a visible error). */
  dropped: [];
  /** Nothing here can take the files; the window should hand them to the
   *  transfers page instead, which is where a drop went everywhere before this
   *  page could take one. */
  fallback: [paths: string[]];
  /** An empty conversation list asked where conversations come from.  The page
   *  cannot answer — the devices that can start one live on the devices page —
   *  so the window opens it. */
  devices: [];
}>();
/** The receipt to stamp on a bubble, or null when there is nothing to say. */
function receipt(entry: ChatEntry) {
  return chatReceipt(entry, props.receipts);
}
const receiptGlyphs = { check: Check, x: X, clock: Clock };
function receiptGlyph(entry: ChatEntry) {
  const status = receipt(entry);
  return status ? deliveryIcon(status) : null;
}
function receiptText(entry: ChatEntry) {
  const status = receipt(entry);
  return status ? deliveryLabel(status) : "";
}

const devices = ref<Device[]>([]);
const sessions = ref<ChatSession[]>([]);
const messages = ref<ChatEntry[]>([]);
const muted = ref<string[]>([]);
/** The local phone conversation, merged into this page as a fixed contact. */
const PHONE_CHAT_ID = "__phone__";
const phoneMessages = ref<PhoneChatMessage[]>([]);
const phoneSending = ref(false);
let lastPhoneMessageId = 0;
let phoneChatInitialized = false;
/** Remote access is what makes the phone conversation reachable at all. */
const remoteEnabled = ref(false);
const remoteTokenSet = ref(false);
const remoteAvailable = computed(() => remoteEnabled.value && remoteTokenSet.value);
/** The phone conversation is served by the local companion's HTTP store; the
 *  relay only carries it over the internet.  With the service running on the
 *  same Wi-Fi the chat works with remote access off, so that is what decides
 *  whether the fixed phone contact exists. */
const companionRunning = ref(false);
const phoneChatAvailable = computed(() => companionRunning.value || remoteAvailable.value);
/** Whether nearby devices may send without asking — see `ChatSessionsPage`. */
const openToAll = ref(true);
const selectedId = ref("");
/** Once the reader closes the pane, the poll must not open the same conversation
 *  again on its next tick: it used to reappear a second and a half later.  Only
 *  an explicit selection clears this. */
let suppressAutoOpen = false;
/** What is being typed, per conversation.
 *
 * One box for every conversation meant that a half-written message followed
 * the reader into whichever conversation they opened next — and being sent
 * from there is the worst thing a draft can do.  Each keeps its own, so
 * switching away and back comes back to what was being written.
 *
 * Kept outside the page (`lib/chat-drafts.ts`) because this one is unmounted
 * the moment its tab is left: a draft held here went with it, so stepping to
 * the history to check a clip and coming back found the box empty. */
const draft = computed({
  get: () => chatDraft(selectedId.value),
  set: (value: string) => setChatDraft(selectedId.value, value),
});
/** The phone conversation's own box, kept the same way and for the same reason. */
const phoneDraft = computed({
  get: () => chatDraft(PHONE_CHAT_ID),
  set: (value: string) => setChatDraft(PHONE_CHAT_ID, value),
});
const busy = ref(false);
const initialLoading = ref(true);
/** A read of the page's own data failed.  Cleared by a later successful poll:
 *  the page is live again and the failure is no longer true. */
const loadError = ref("");
/** An action the reader took failed.  Kept apart from `loadError` because the
 *  1.5 s poll used to clear it a moment after it appeared — a failed send read
 *  as a blink rather than a reason.  Only the next action that succeeds (or
 *  starts) replaces it; a poll never does. */
const actionError = ref("");
const attachmentError = ref("");
const fileInput = ref<HTMLInputElement | null>(null);
let timer: ReturnType<typeof setInterval> | undefined;
let typingTimer: ReturnType<typeof setTimeout> | undefined;
const selected = computed(() => sessions.value.find((s) => s.session_id === selectedId.value));
const phoneSelected = computed(() => selectedId.value === PHONE_CHAT_ID);
const phoneUnread = computed(() =>
  phoneMessages.value.filter((m) => m.sender === "phone" && !m.read).length);
const phonePreview = computed(() => {
  const last = phoneMessages.value[phoneMessages.value.length - 1];
  return last ? last.text : t("暂无消息");
});
/** The phone row's clock, from the same last message the preview names. */
const phoneLastTime = computed(() => {
  const last = phoneMessages.value[phoneMessages.value.length - 1];
  return last?.ts ? shortTime(last.ts) : "";
});

/** How many of the phone conversation's messages this page holds.
 *
 * The store keeps its own ceiling and the page has no reason to keep more;
 * both trim from the same end, so what the reader can scroll back through is
 * the same stretch either way. */
const PHONE_MESSAGES_KEPT = 500;

/** Put the list on its last row, once the rows are drawn.
 *
 * `scrollTop` rather than `scrollTo`: the same move, and the one the rest of
 * this file makes — a scroll container that is scrolled by two different
 * mechanisms is two behaviours to keep in step. */
async function scrollToEnd() {
  await nextTick();
  const list = messageList.value;
  if (list) list.scrollTop = list.scrollHeight;
}

/** A phone poll is in flight.  The timer fires every 1.5s without waiting for
 *  the previous read; a slow RPC would otherwise let two polls ask after the
 *  same id and both append the same batch — duplicate bubbles, duplicate keys. */
let phonePollBusy = false;
async function loadPhoneChat(notifyNew = false) {
  if (!phoneChatAvailable.value || phonePollBusy) return;
  phonePollBusy = true;
  try {
    const firstLoad = !phoneChatInitialized;
    // Only what is new, once the conversation has been read once.  The store
    // answers `after_id` with the messages past it, and this read runs every
    // second and a half for as long as the page is open — asking for the whole
    // conversation each time meant an idle poll carried every message the phone
    // and this machine had ever exchanged.
    const result = await bridge.phoneChatList(firstLoad ? 0 : lastPhoneMessageId);
    const fresh = result?.messages ?? [];
    const incoming = fresh.filter((m) => m.sender === "phone");
    lastPhoneMessageId = result?.last_id ?? lastPhoneMessageId;
    phoneMessages.value = firstLoad
      ? fresh
      : fresh.length
        ? [...phoneMessages.value, ...fresh].slice(-PHONE_MESSAGES_KEPT)
        : phoneMessages.value;
    phoneChatInitialized = true;
    if (phoneSelected.value) {
      await bridge.phoneChatRead();
      // The store has marked them on its side; the badge counts *this* copy, and
      // a poll that now asks only for what is new would never bring the flag
      // back — so the page settles its own list rather than waiting for a read
      // that is no longer coming.
      phoneMessages.value = phoneMessages.value.map((message) =>
        message.sender === "phone" ? { ...message, read: true } : message);
      // A phone conversation that is being watched follows what comes in, the
      // way a peer's does: this one is read by the same poll and was the one
      // transcript that never moved, so a message arriving on a phone the reader
      // is holding a conversation with landed under the fold.  When they are not
      // at the end, it is counted instead — the same silence, and the same way
      // out of it, as a peer's conversation.
      if (!firstLoad) {
        if (following) await scrollToEnd();
        else unseen.value += incoming.length;
      }
    }
    if (notifyNew && !firstLoad && incoming.length && !phoneSelected.value) {
      props.notify?.(t("手机：{text}", { text: incoming[incoming.length - 1].text }));
    }
  } finally {
    phonePollBusy = false;
  }
}

async function openPhoneConversation() {
  if (!phoneChatAvailable.value || busy.value || phoneSending.value) return;
  attachmentError.value = "";
  selectedId.value = PHONE_CHAT_ID;
  // A conversation opens at its end, whichever one was left behind — and the
  // count the other one was keeping is not about this one.
  following = true;
  unseen.value = 0;
  await loadPhoneChat();
  await scrollToEnd();
}

async function sendPhoneConversation() {
  const raw = phoneDraft.value;
  const text = raw.trim();
  if (!text || phoneSending.value) return;
  phoneSending.value = true;
  actionError.value = "";
  try {
    await bridge.phoneChatSend(text);
    if (selectedId.value === PHONE_CHAT_ID && phoneDraft.value === raw) phoneDraft.value = "";
    // Sending is the reader joining the conversation at its end, so the list
    // follows from here even if they had scrolled away from it.
    following = true;
    await loadPhoneChat();
    await scrollToEnd();
  } catch (reason: any) {
    actionError.value = reason?.message || t("无法发送消息");
  } finally { phoneSending.value = false; }
}

/** The statuses a conversation is still live in — see `nearby`. */
const LIVE_STATUS = ["active", "inviting", "invited"];
/**
 * The devices this machine could start a conversation with.
 *
 * A device the reader is already talking to is left out: it is in the
 * conversation list below, where its row opens the same session this one would
 * hand back, and two rows for one device is how a list stops being readable.
 * A *closed* conversation does not count — that device is free to talk to
 * again, and dropping it from this list would leave no way to say so.
 */
const nearby = computed(() => devices.value.filter((device) =>
  !sessions.value.some((s) => s.peer_id === device.id && LIVE_STATUS.includes(s.status))));
const messageList = ref<HTMLElement | null>(null);

/** Whether a row in 附近设备 can be reached right now, over either of its
 *  routes — the devices page's own rule, which offers the conversation from a
 *  device's row on the same answer; see `lib/device-row.ts`, where it is spelled
 *  once so the two pages cannot disagree about a device they both list. */
const reachable = chatReachable;

/** The route in the row's own small print — the device list's two chips in one
 *  word, because this list gives that slot one word.  A device holding an
 *  internet pairing is named as one whether or not the relay currently sees it:
 *  未配对 is a claim about pairing, and it is the one answer that would be
 *  false about such a device, whose reachability the device list already
 *  reports as 互联网·离线. */
function nearbyRoute(device: Device) {
  if (device.relay || device.relay_paired) return reachable(device) ? t("互联网") : t("离线");
  if (device.connection_state === "offline") return t("离线");
  return device.paired ? t("已配对") : t("未配对");
}

/** Whether the list is sitting at the newest message — see `trackScroll`. */
let following = true;
/** The rows that arrived below the reader while they were up in the history.
 *
 * The list deliberately does not move under a reader who has scrolled back, so
 * a message that lands meanwhile is one they cannot see and were not told
 * about: the transcript grows quietly under a viewport that is looking at
 * yesterday.  This is the count the way back down is labelled with, and it goes
 * to zero the moment they are at the end again, by any route.
 *
 * Whichever conversation is open keeps it — the peer's from its page reads and
 * the phone's from its own — and opening either one clears it, because the
 * count a reader left behind in one is not about the other. */
const unseen = ref(0);

function label(s: ChatSession) {
  return ({ active: s.online ? t("聊天中") : t("离线"), inviting: t("邀请中"), invited: t("待确认"),
    declined_remote: t("已拒绝"), closed: t("已关闭") } as Record<string, string>)[s.status] || s.status;
}
function text(entry: ChatEntry) {
  return entry.kind === "text" ? entry.text : entry.kind === "file"
    ? t("{who}：{name}", { who: entry.outgoing ? t("发送") : t("接收"), name: entry.file_name })
    // A system row carries a dotted key, not a sentence — the session on
    // screen supplies the peer's name, which the payload leaves out.
    : systemText(entry, selected.value?.peer_name || "");
}
/**
 * The word for a file transfer's state, as the other two fronts word it.
 *
 * The wire values are the ones `ChatEntry.status` documents, plus the failure
 * reasons the transfer layer can end on — all of which the reader should see as
 * a failure rather than as a blank.  Mirrors `chatFileStatus` in
 * `internal/web/static/mobile.html`, so one transfer reads the same on the
 * phone, the web panel and here.
 */
function fileStatus(entry: ChatEntry) {
  const failed = ["failed", "peer_offline", "error_timeout", "error_size_mismatch",
    "error_security", "error_disk"];
  if (entry.status === "done" || entry.status === "completed" || entry.status === "success") {
    return entry.outgoing ? t("已发送") : t("已接收");
  }
  if (entry.status === "sending") return entry.outgoing ? t("发送中…") : t("接收中…");
  if (entry.status === "pending") return t("准备中…");
  if (entry.status === "await_accept") return t("等待接受");
  if (entry.status === "declined" || entry.status === "rejected") return t("已拒绝");
  if (entry.status === "cancelled" || entry.status === "cancelled_by_peer") return t("已取消");
  if (failed.includes(entry.status)) return t("失败");
  return "";
}

/** The size and state line under a file bubble. */
function fileMeta(entry: ChatEntry) {
  return [size(entry.file_size), fileStatus(entry)].filter(Boolean).join(" · ");
}

/** How full the in-flight progress bar is, clamped to the bar. */
function filePercent(entry: ChatEntry) {
  const fraction = Math.max(0, Math.min(1, Number(entry.fraction) || 0));
  return `${Math.round(fraction * 100)}%`;
}
/** How many refreshes have started.  A poll and a click can overlap, and the
 *  older, slower answer must not write its stale snapshot over the newer one —
 *  or drop a `selectedId` the newer answer still lists. */
let refreshRun = 0;
async function refresh(): Promise<boolean> {
  const mine = ++refreshRun;
  let ok = true;
  try {
    const companionCall = typeof bridge.companionStatus === "function"
      ? bridge.companionStatus().catch(() => null)
      : Promise.resolve(null);
    const [deviceResult, result, remote, companion] = await Promise.all([
      bridge.chatDevices(), bridge.chatSessions(), bridge.companionRemoteStatus(), companionCall,
    ]);
    // A newer refresh (the poll's next tick, or the reader's click) has already
    // taken over: this answer describes an older moment and must write nothing.
    if (mine !== refreshRun) return false;
    devices.value = deviceResult.devices || [];
    sessions.value = result.sessions || [];
    muted.value = result.muted || [];
    openToAll.value = result.open_to_all !== false;
    // A conversation the runtime has dropped — an invitation nobody answered, a
    // closed one reaped an hour after its last message — takes its row out of
    // the list, and the transcript beside it was left open on nothing: no name
    // in the header, no messages, and no row anywhere saying why.  Letting go
    // of it is what lets the open below land on a conversation that is still
    // there, or on the page's own empty state when none is.
    if (selectedId.value && selectedId.value !== PHONE_CHAT_ID
      && !sessions.value.some((s) => s.session_id === selectedId.value)) {
      selectedId.value = "";
    }
    remoteEnabled.value = !!remote?.enabled;
    remoteTokenSet.value = !!remote?.token_set;
    companionRunning.value = !!companion?.running;
    if (!phoneChatAvailable.value && selectedId.value === PHONE_CHAT_ID) selectedId.value = "";
    await loadPhoneChat(true);
    if (mine !== refreshRun) return false;
    // A conversation opened by this read has just been read; the line below
    // would ask for the same page a second time, on the one poll the page is
    // least likely to have anything cached for — the cold start.
    const opened = !selectedId.value && sessions.value.length > 0 && !suppressAutoOpen;
    if (opened && !(await select(sessions.value[0]))) ok = false;
    if (mine !== refreshRun) return false;
    if (selectedId.value === PHONE_CHAT_ID) {
      if (ok) loadError.value = "";
      return ok;
    }
    if (selectedId.value && !opened && !(await load(selectedId.value))) ok = false;
    if (mine !== refreshRun) return false;
    // Only the load failure is the poll's to clear.  An action's error stays
    // until another action replaces it: the tick that follows a failed send is
    // not evidence that the send worked.
    if (ok) loadError.value = "";
    return ok;
  } catch (reason: any) {
    if (mine === refreshRun) loadError.value = reason?.message || t("无法读取聊天会话");
    return false;
  }
  finally { if (mine === refreshRun) initialLoading.value = false; }
}
/** The refresh button, which says what it found.
 *
 * The same read runs every 1.5s to keep the page live, and that one has to stay
 * silent — a toast twice a second would be the loudest thing in the window — so
 * the report belongs to the button rather than to the read.
 */
async function refreshNow() {
  if (!(await refresh())) return;
  props.notify?.(sessions.value.length
    ? t("已刷新 · {count} 个会话", { count: sessions.value.length })
    : t("已刷新 · 暂无会话"));
}
async function toggleMute(session: ChatSession) {
  const next = !muted.value.includes(session.peer_id);
  actionError.value = "";
  try {
    const result = await bridge.setChatMuted(session.peer_id, next);
    muted.value = result.muted || muted.value;
    // The row's bell says the same thing by its own shape, but the menu is
    // where the legacy panel reported it in words, and a click on a menu entry
    // that only flips a distant icon reads as having done nothing.
    announce(next ? t("已静音此设备的消息通知") : t("已恢复此设备的消息通知"));
  } catch (reason: any) { actionError.value = reason?.message || t("设置静音失败"); }
}
/** The right-click menu on a conversation, in the legacy menu's own order.
 *
 * The bell on the row and the X on the conversation header are the same two
 * actions; 标记为已读 is offered only when there is something to mark, because
 * a conversation with no unread count has nothing for it to do.
 *
 * It is opened by position rather than by an event, because the keyboard opens
 * it too — a *menu key* has no pointer coordinates to hand over.
 */
function sessionMenu(at: { clientX: number; clientY: number }, session: ChatSession) {
  const isMuted = muted.value.includes(session.peer_id);
  openContextMenu(at, [
    {
      id: "mute", label: isMuted ? t("取消静音") : t("静音"),
      icon: isMuted ? Bell : BellOff,
      run: () => toggleMute(session),
    },
    (session.unread || 0) > 0
      ? { id: "read", label: t("标记为已读"), icon: Check, run: () => markRead(session) }
      : null,
    {
      id: "close", label: t("关闭会话"), icon: X, divider: true, danger: true,
      run: () => close(session),
    },
  ]);
}
/** A conversation row's own keys.
 *
 * The row is a `role="button"`, which is a promise to answer both keys a button
 * answers — it only answered Enter, so Space did nothing on a focused row.  The
 * menu had no keyboard way in at all: 静音 and 关闭会话 were reachable with a
 * mouse and by nothing else, which is the same wall as a button that is dimmed
 * with no reason given.  `Shift+F10` and the menu key are the two spellings of
 * "the menu for this", and both open it on the row's own corner.
 */
/** The row's menu key.  Enter and Space are not handled here any more: opening
 * a conversation is a real button now (see U80), so the browser already answers
 * both keys with a click and doing it here as well would open it twice.
 *
 * No `target !== currentTarget` guard either.  It was there because the row held
 * the bell inside its own button, and a key pressed on the bell had to stay on
 * the bell; the bell is a sibling now, and the menu belongs to the row it sits
 * on — a right-click anywhere in the row already offers it, so the menu key on
 * the bell should too rather than doing nothing at all. */
function sessionKeydown(event: KeyboardEvent, session: ChatSession) {
  if (isMenuKey(event)) {
    event.preventDefault();
    sessionMenu(keyboardMenuPoint(event), session);
  }
}

/** The right-click menu on a message.
 *
 * One entry, which is the whole of what a message can offer: the text on this
 * machine's clipboard.  A file message copies the name it arrived under,
 * because there is no text to copy and the name is what the reader would have
 * selected by hand.  A system line has neither, so it gets no menu at all —
 * the same silence the legacy menu kept for a target it could not copy.
 */
function messageCopyValue(entry: ChatEntry) {
  return entry.kind === "text" ? entry.text : (entry.file_name || "");
}
function messageMenu(event: MouseEvent, entry: ChatEntry) {
  const value = messageCopyValue(entry);
  openContextMenu(event, [
    // Copy needs something to copy; delete only needs a row, which is why one
    // of the two can be absent and the other never is.
    value?.trim() ? { id: "copy", label: t("复制"), icon: Copy, run: () => copyText(value) } : null,
    { id: "delete", label: t("从本机删除"), icon: Trash2, danger: true, divider: !!value?.trim(),
      disabled: busy.value, run: () => askDeleteMessage(entry) },
  ]);
}

/** The row a delete is being confirmed for. */
const deletingMessage = ref<ChatEntry | null>(null);
const deleteMessageDialog = ref<HTMLDialogElement | null>(null);

function askDeleteMessage(entry: ChatEntry) {
  if (busy.value) return;
  deletingMessage.value = entry;
  deleteMessageDialog.value?.showModal();
}
/** Take one row out of this machine's copy of the conversation.
 *
 * The sidecar answers `ok` for a row it found and removed; the transcript is
 * re-read afterwards rather than having the row spliced out here, because the
 * page is a page — the row that moves up into its place may be one it does not
 * hold, and a list that closed the gap itself would be showing the reader a
 * conversation with a hole it invented.
 */
async function confirmDeleteMessage() {
  const entry = deletingMessage.value;
  const id = selectedId.value;
  deleteMessageDialog.value?.close();
  if (!entry || !id) return;
  busy.value = true;
  actionError.value = "";
  try {
    const result = await bridge.deleteChatMessage(id, entry.entry_id);
    if (!result.ok) throw new Error(t("这条消息没有删除"));
    await load(id);
  } catch (reason: any) {
    actionError.value = reason?.message || t("删除消息失败");
  } finally { busy.value = false; }
}

/** How much of a conversation the page holds at a time.
 *
 * The poll behind this page reads the open conversation once every second and a
 * half, and it used to ask for the whole transcript every time — so a
 * conversation that had been going for a month made a poll that had nothing new
 * to say more expensive the longer it went on, and did it in a loop nobody
 * could see.  What the reader is looking at is the end of the conversation, so
 * that is what the poll carries; the rest is one click away and arrives only
 * when it is asked for. */
const CHAT_PAGE_SIZE = 200;
const messageLimit = ref(CHAT_PAGE_SIZE);
/** Whether there is more of the conversation above the page.
 *
 * The sidecar answers a page, not a total, so the question has to be framed to
 * have a yes in it: the page asks for one row more than it will show, and a
 * read that comes back with that row is a read that came back full.  Counting
 * the ceiling alone got a conversation of exactly one page wrong — it claimed
 * history it did not have, and the click that would find out changed nothing
 * on screen. */
const hasEarlier = ref(false);

/** How many rows of the new page were not on the old one, and only while the
 *  reader is above the end — those are the ones that arrived without being
 *  seen.  A page is always the tail of the conversation (`limit` only ever
 *  grows upwards), so where the previous page's last row now sits is where the
 *  new rows begin.  A last row that is gone from the page is a page this
 *  cannot speak about, and saying nothing beats counting wrong. */
function arrived(previous: ChatEntry[], next: ChatEntry[]) {
  if (following || !previous.length) return 0;
  const at = next.findIndex((entry) => entry.entry_id === previous[previous.length - 1].entry_id);
  return at < 0 ? 0 : next.length - at - 1;
}

/** The newest message read.  A slow poll answer must not land after a newer
 *  one: `loadEarlier` grows the page and reads again, and the older, shorter
 *  answer arriving last would put the short page back under a scroll position
 *  measured against the long one. */
let loadRun = 0;
async function load(id: string): Promise<boolean> {
  const mine = ++loadRun;
  const limit = messageLimit.value;
  try {
    const result = await bridge.chatMessages(id, limit + 1);
    if (mine !== loadRun || selectedId.value !== id) return true;
    const all = result.messages || [];
    // The row that answers the question is not part of the page it proves.
    const next = all.length > limit ? all.slice(-limit) : all;
    unseen.value += arrived(messages.value, next);
    messages.value = next;
    hasEarlier.value = all.length > limit;
    return true;
  }
  catch (reason: any) {
    // A transcript read that failed is the page's own data, not an action's:
    // the next successful poll may clear it.  Only the newest read may write
    // it, so a slow older page cannot report a failure the newer one disproved.
    if (mine === loadRun) loadError.value = reason?.message || t("无法读取聊天消息");
    return false;
  }
}
/** Whether a stretch is being fetched right now.
 *
 * The button is the way in and the click is cheap, so it is clicked twice: two
 * reads then run with two different ceilings, and the smaller one can answer
 * last — which would put the shorter page back on screen after the longer one
 * had already been drawn, with the reader's place measured against neither.
 * One read at a time, and the button says it is working. */
const paging = ref(false);

/** Ask for the stretch of the conversation above the one on screen.
 *
 * The page grows rather than being replaced: a reader who wanted yesterday's
 * messages is reading upwards, and a second click keeps going the same way.
 *
 * The scroll anchor is the whole of the work.  Rows going in above the ones
 * being read make a taller list under the same `scrollTop`, which lands the
 * reader somewhere else in the conversation than where they asked for more of
 * it — the opposite of what the click is for.  Adding back the height that
 * arrived leaves them on the row they were reading. */
async function loadEarlier() {
  if (busy.value || paging.value || !selectedId.value || !hasEarlier.value) return;
  const list = messageList.value;
  const heightBefore = list ? list.scrollHeight : 0;
  paging.value = true;
  try {
    // Asking for what is above is the reader saying they are reading upwards,
    // and the list follows only while it is following: without this, the same
    // read that adds rows above them would also pin them to the newest message.
    following = false;
    messageLimit.value += CHAT_PAGE_SIZE;
    await load(selectedId.value);
  } finally { paging.value = false; }
  if (!list) return;
  await nextTick();
  list.scrollTop += list.scrollHeight - heightBefore;
}
async function select(session: ChatSession, manual = false): Promise<boolean> {
  if (busy.value || phoneSending.value) return false;
  if (manual) suppressAutoOpen = false;
  messages.value = [];
  // A conversation opens at its end, whichever one was left behind: the page
  // it starts on is a fresh one, not the one the last conversation had grown
  // to by being scrolled through.
  messageLimit.value = CHAT_PAGE_SIZE;
  hasEarlier.value = false;
  unseen.value = 0;
  attachmentError.value = "";
  // Taken before `markRead` below clears it: the line is drawn from this, and
  // the count it describes is gone a moment after the conversation opens.
  unreadCount.value = session.unread || 0;
  jumpedToUnread.value = false;
  selectedId.value = session.session_id;
  // A conversation opens at its newest message, whichever one was left behind.
  following = true;
  const loaded = await load(session.session_id);
  if (session.unread) await markRead(session);
  return loaded;
}
/** The message list is a scroll container with a poll behind it, so it can move
 *  for two reasons that want opposite things: a message arriving should carry
 *  the view down to it, and a reader who has scrolled back through the
 *  conversation must not be yanked away from what they are reading.  A scroll
 *  listener is what tells the two apart — anything within a bubble's height of
 *  the end counts as following along, which is also where jumping to the bottom
 *  leaves it — and the list follows only while it is following.
 *
 *  The legacy panel jumped to the newest on every poll, unconditionally, and
 *  that was the only thing it could do: it destroyed and rebuilt the transcript
 *  each time, so a reader who had scrolled back lost their place either way.
 *  Landing on the newest message is the part that has to match; not moving under
 *  someone's hand is what rebuilding was costing. */
const STICK_SLACK = 40;
function trackScroll() {
  const list = messageList.value;
  if (!list) return;
  following = list.scrollHeight - list.scrollTop - list.clientHeight <= STICK_SLACK;
  // Scrolling back down to the end is the reader having read what was below,
  // whatever brought them there — including the wheel, not just the button.
  if (following) unseen.value = 0;
}
function toNewest() {
  const list = messageList.value;
  if (!list || !following) return;
  list.scrollTop = list.scrollHeight;
  unseen.value = 0;
}
/** Take the offer under the transcript: the end of the conversation, and the
 *  list following it again from here on. */
function jumpToNewest() {
  const list = messageList.value;
  following = true;
  unseen.value = 0;
  if (list) list.scrollTop = list.scrollHeight;
}
/* ── Where the unread messages begin ─────────────────────────────────── */

/** How many messages this conversation had waiting when it was opened.
 *
 * The sidecar answers a count and no marker, so the place the reader left off
 * is arithmetic: `unread` counts the incoming entries at the end of the
 * transcript, and the first of those is that many from the end.  It has to be
 * a snapshot taken *before* `markRead` clears it — read from the live count,
 * the line would be computed from a zero and land at the top of everything.
 */
const unreadCount = ref(0);
/** Whether the reader has been taken to that line already, so the way there
 *  stops offering itself.  Reset per conversation. */
const jumpedToUnread = ref(false);

/** The entry the unread run starts at, or "" when this conversation had none. */
const firstUnreadId = computed(() => {
  if (unreadCount.value <= 0) return "";
  const incoming = messages.value.filter((entry) => !entry.outgoing && entry.kind !== "system");
  const at = incoming.length - unreadCount.value;
  return at >= 0 && at < incoming.length ? incoming[at].entry_id : "";
});

/** The transcript as it is drawn: the same entries, a break between two days,
 *  and a line where the unread run starts.
 *
 * The rows are a list of their own rather than separators spliced into
 * `messages`, because `messages` is what paging, the arrival count and the
 * scroll anchor all measure — a computed that grew rows in the middle of it
 * would make every one of those numbers wrong.
 */
type StreamRow =
  | { key: string; kind: "day"; label: string }
  | { key: string; kind: "unread" }
  | { key: string; kind: "entry"; entry: ChatEntry };

const stream = computed<StreamRow[]>(() => {
  const rows: StreamRow[] = [];
  const unreadAt = firstUnreadId.value;
  let day = "";
  for (const entry of messages.value) {
    if (unreadAt && entry.entry_id === unreadAt) {
      rows.push({ key: `unread-${entry.entry_id}`, kind: "unread" });
    }
    const label = dayLabel(entry.ts);
    if (label && label !== day) {
      day = label;
      rows.push({ key: `day-${entry.entry_id}`, kind: "day", label });
    }
    rows.push({ key: entry.entry_id, kind: "entry", entry });
  }
  return rows;
});

/** Whether an incoming message starts a run and should carry the avatar.
 *
 * A run is one sender talking without a break: the same peer, no day or unread
 * rule between the messages, and less than five minutes apart.  Every bubble in
 * a run repeating the same letter was a column of avatars saying one thing. */
function showsMessageAvatar(index: number) {
  const rows = stream.value;
  const row = rows[index];
  if (row?.kind !== "entry" || row.entry.outgoing || row.entry.kind === "system") return false;
  const previous = rows[index - 1];
  if (previous?.kind !== "entry") return true;
  return previous.entry.outgoing !== row.entry.outgoing
    || previous.entry.kind === "system"
    || row.entry.ts - previous.entry.ts > 300;
}

/** Take the reader to the first message they had not seen.
 *
 * A button and not an automatic landing: opening a conversation at its newest
 * message is what makes catching up quick, and a page that scrolled itself
 * into the middle of a backlog every time would make that slow instead.
 */
async function jumpToUnread() {
  const list = messageList.value;
  jumpedToUnread.value = true;
  if (!list) return;
  // After the pill is gone, not before: the click is what removes it, and the
  // target's place in the list is measured in the layout that has it gone.
  await nextTick();
  const target = [...list.querySelectorAll<HTMLElement>("[data-entry-id]")]
    .find((node) => node.dataset.entryId === firstUnreadId.value);
  if (!target) return;
  // Above the end is not following the end: the next message to arrive must
  // not pull the page away from what the reader just asked to look at.
  following = false;
  // Offset arithmetic in the list's own coordinates rather than `scrollIntoView`:
  // the list is the scroll container this jump is for, but `scrollIntoView` walks
  // every ancestor and scrolls the page-level `.content` too on a short window —
  // which moved the whole chat pane, not just the transcript.  The target is put
  // in the middle of the list's viewport, the place `block: "center"` meant, and
  // clamped by the browser when it is near either end.
  const listTop = list.getBoundingClientRect().top;
  const targetTop = target.getBoundingClientRect().top - listTop + list.scrollTop;
  list.scrollTop = Math.max(0, targetTop - (list.clientHeight - target.offsetHeight) / 2);
}

/** Clear one conversation's unread count, without opening it.
 *
 * The row's own badge disappears on selection; the menu's 标记为已读 has to do
 * the same for a conversation the reader is not looking at, which is the whole
 * point of it — a session that was noisy overnight is marked off from the list.
 * The count is cleared locally first so the badge goes at once, and the request
 * is fire-and-forget: a mark that fails is corrected by the next poll, which
 * carries the real count back.
 */
async function markRead(session: ChatSession) {
  session.unread = 0;
  await bridge.markChatRead(session.session_id).catch(() => {});
}
async function invite(session: ChatSession) {
  busy.value = true;
  actionError.value = "";
  try {
    const result = await bridge.inviteChat(session.peer_id, session.peer_name);
    // A session id means the link was already up and the conversation is open;
    // otherwise the invite is dialing, and the row appears on its own when it
    // answers — the poll is what puts it in the list, so there is nothing to
    // select yet.  That has to be said on the window's status line rather than
    // in a band this page owns: the refresh below is what the 1.5s poll runs
    // too, and it clears the page's own bands, so a sentence held there was
    // gone before the click's effect could be seen.
    if (result.chat_session_id) selectedId.value = result.chat_session_id;
    else announce(t("正在连接对方，连接上以后会话会出现在列表里。"));
    await refresh();
  }
  catch (reason: any) { actionError.value = reason?.message || t("发送邀请失败"); }
  finally { busy.value = false; }
}
/** Answer an invitation this user was asked to decide on. */
async function answer(session: ChatSession, accepted: boolean) {
  busy.value = true;
  actionError.value = "";
  try {
    const result = await (accepted ? bridge.acceptChatInvite(session.session_id) : bridge.declineChatInvite(session.session_id));
    if (!result.ok) throw new Error(t("操作未完成"));
    // Answered here, so the notice that may still be offering these two
    // buttons is answered too — whichever surface the reader reached for.
    emit("answered", session.session_id);
    await refresh();
  } catch (reason: any) { actionError.value = reason?.message || t("处理邀请失败"); }
  finally { busy.value = false; }
}
async function send() {
  const session = selected.value;
  const raw = draft.value;
  const value = raw.trim();
  if (!session || session.status !== "active" || !value || busy.value) return;
  busy.value = true;
  actionError.value = "";
  try {
    if (!(await bridge.sendChatText(session.session_id, value)).ok) throw new Error(t("消息未送达"));
    // A reader who had scrolled back through the conversation before typing
    // was left looking at the old messages after sending: the list only
    // follows while it is following, and sending is the one thing that is
    // always about the newest message.
    following = true;
    if (selectedId.value === session.session_id && draft.value === raw) draft.value = "";
    // The refresh is the read: it carries the transcript as well as the rail
    // and the route the message took, so asking for the transcript here as
    // well was the same page fetched twice on every message sent.
    await refresh();
  } catch (reason: any) { actionError.value = reason?.message || t("发送消息失败"); }
  finally { busy.value = false; }
}
async function resend(entry: ChatEntry) {
  if (!selected.value || busy.value) return;
  busy.value = true;
  actionError.value = "";
  try { await bridge.resendChatText(selected.value.session_id, entry.entry_id); await load(selected.value.session_id); }
  catch (reason: any) { actionError.value = reason?.message || t("重发消息失败"); }
  finally { busy.value = false; }
}
async function fileAction(entry: ChatEntry, action: "accept" | "decline" | "cancel") {
  if (!selected.value || busy.value) return;
  busy.value = true;
  actionError.value = "";
  try {
    const result = await bridge.chatFileAction(action, selected.value.session_id, entry.transfer_id);
    if (!result.ok) throw new Error(t("附件操作未完成"));
    await load(selected.value.session_id);
  } catch (reason: any) { actionError.value = reason?.message || t("附件操作失败"); }
  finally { busy.value = false; }
}
async function openFile(entry: ChatEntry) {
  const sessionId = selectedId.value;
  if (!selected.value || busy.value || entry.kind !== "file" || entry.outgoing
    || !entry.transfer_id || !entry.saved_path
    || !["done", "completed", "success"].includes(entry.status)) return;
  busy.value = true;
  attachmentError.value = "";
  try {
    const result = await bridge.openChatFile(sessionId, entry.transfer_id);
    if (!result.ok) throw new Error(t("无法打开附件"));
  } catch (reason: any) {
    if (selectedId.value === sessionId) attachmentError.value = reason?.message || t("无法打开附件");
  } finally { busy.value = false; }
}
/**
 * Show a received attachment in this machine's file manager.
 *
 * The legacy chat panel had this beside 打开 (`chat-panel.js`, its
 * 打开所在文件夹 button calling `revealFile(m.saved_path)`), and it is the
 * gentler of the two: opening hands the file to whatever app owns its type,
 * while revealing only points at where it landed — which is what someone
 * wants when they are about to move or rename it.
 */
async function revealFile(entry: ChatEntry) {
  const sessionId = selectedId.value;
  if (!selected.value || busy.value || entry.kind !== "file" || entry.outgoing
    || !entry.transfer_id || !entry.saved_path
    || !["done", "completed", "success"].includes(entry.status)) return;
  busy.value = true;
  attachmentError.value = "";
  try {
    const result = await bridge.revealChatFile(sessionId, entry.transfer_id);
    if (!result.ok) throw new Error(t("无法打开附件所在文件夹"));
  } catch (reason: any) {
    if (selectedId.value === sessionId) attachmentError.value = reason?.message || t("无法打开附件所在文件夹");
  } finally { busy.value = false; }
}
/** Close a conversation — the header's X names the selected one, the menu's
 * entry names whichever row was right-clicked, and both land here. */
async function close(session: ChatSession) {
  if (!session || busy.value) return;
  // A session that already ended has nothing left to close on the host — the
  // X is only dismissing the pane.  Calling close on it came back false and
  // surfaced an "unclosed" error for a conversation that had already said so.
  if (!["active", "inviting", "invited"].includes(session.status)) {
    suppressAutoOpen = true;
    selectedId.value = "";
    return;
  }
  busy.value = true;
  actionError.value = "";
  try {
    // The conversation is over, so what was being written to it is too: a
    // draft kept for a closed session would still be there if the peer is
    // ever talked to again, under a new session id, and would then come back
    // as text typed minutes or days ago.
    if (!(await bridge.closeChat(session.session_id)).ok) {
      // A close can lose a race with the peer closing first.  Read the list
      // before complaining: a session that is gone or already closed means
      // the click did what it looked like it would, and the row is the answer.
      await refresh();
      const still = sessions.value.find((row) => row.session_id === session.session_id);
      if (still && ["active", "inviting", "invited"].includes(still.status)) {
        throw new Error(t("会话未关闭"));
      }
    } else {
      setChatDraft(session.session_id, "");
      await refresh();
    }
    if (selectedId.value === session.session_id) selectedId.value = "";
    suppressAutoOpen = true;
  }
  catch (reason: any) { actionError.value = reason?.message || t("关闭会话失败"); }
  finally { busy.value = false; }
}
function dismissPhoneConversation() {
  suppressAutoOpen = true;
  selectedId.value = "";
}
function inviteDevice(device: Device) {
  closeNewChatMenus();
  void invite({ peer_id: device.id, peer_name: deviceLabel(device) } as ChatSession);
}
/** Close any open "start a chat" menu.  The native `<details>` stays open until
 *  it is clicked again, so a menu opened over the transcript kept covering it. */
function closeNewChatMenus(event?: Event) {
  const target = event?.target;
  document.querySelectorAll<HTMLDetailsElement>(".chat-new-chat[open]").forEach((details) => {
    if (!(target instanceof Node) || !details.contains(target)) details.open = false;
  });
}
function closeOtherNewChatMenus(event: MouseEvent) {
  const own = (event.currentTarget as HTMLElement).closest("details");
  document.querySelectorAll<HTMLDetailsElement>(".chat-new-chat[open]").forEach((details) => {
    if (details !== own) details.open = false;
  });
}
function closeAllNewChatMenus() {
  document.querySelectorAll<HTMLDetailsElement>(".chat-new-chat[open]").forEach((details) => {
    details.open = false;
  });
}
function onNewChatKeydown(event: KeyboardEvent) {
  if (event.key === "Escape") closeAllNewChatMenus();
}

/** Why an attachment did not go, in words that say what to do about it.
 *
 * The one attachment refusal a reader can act on is a file past the app's cap,
 * and it arrived here as "LAN operation failed" — the sidecar folded it into the
 * sentence it uses for every failure, so the window had nothing to translate and
 * a size problem read as a network one.  The code is raised for it now (see
 * `chat_file` in the runtime) and this is the sentence it becomes.  See U146.
 */
function attachmentFailure(reason: any): string {
  if (reason?.code === "CHAT_FILE_TOO_LARGE") {
    return t("文件超过 15 GiB：聊天一次只能发这么大的单个文件，更大的内容请拆开或压缩后再发。");
  }
  return reason?.message || t("附件发送失败");
}
async function sendFile() {
  const session = selected.value;
  const path = await bridge.chooseFile();
  if (!session || !path) return;
  busy.value = true;
  actionError.value = "";
  try { following = true; await bridge.sendChatFile(session.session_id, path); await load(session.session_id); }
  catch (reason: any) { actionError.value = attachmentFailure(reason); }
  finally { busy.value = false; }
}

/** Files handed over by the window's drop target, waiting to be sent. */
const dropQueue = ref<string[]>([]);
/** Whether a drop is being drained right now (the queue may outlive one await). */
let drainingDrops = false;

/** The last path segment, for naming a file in an error band. */
function baseName(path: string) {
  return path.split(/[\\/]/).pop() || path;
}
/** One character for a conversation's avatar: the first letter or character of
 *  the name the row already shows.  Not a picture — this window has no avatar
 *  source — but a stable mark that separates two conversations at a glance. */
function avatarText(name: string) {
  const first = Array.from((name || "").trim())[0];
  return first ? first.toUpperCase() : "?";
}
/**
 * Send dropped files to the conversation on screen, one after another.
 *
 * A drop on a conversation is the same act as the composer's 发送附件, only
 * without the picker: the files go to the selected session and the reader stays
 * on the page.  The window used to open the transfers page for every drop, so
 * dropping a file onto a chat moved the reader away from the conversation they
 * were having.
 *
 * The queue is drained rather than iterated in place because a second drop can
 * land while the first is still being sent: the files are kept in order, and a
 * failure stops the drain with the reason on screen — the remaining files stay
 * queued, which is better than sending a conversation that silently skipped
 * the one before them.
 */
async function drainDropped() {
  if (drainingDrops) return;
  drainingDrops = true;
  busy.value = true;
  try {
    while (dropQueue.value.length) {
      const path = dropQueue.value[0];
      const session = selected.value;
      // A conversation can close under a slow send; drop the rest to the page
      // that can still take them rather than sending into a closed session.
      if (!session || !LIVE_STATUS.includes(session.status)) {
        const rest = [...dropQueue.value];
        dropQueue.value = [];
        attachmentError.value = "";
        emit("fallback", rest);
        return;
      }
      try {
        const result = await bridge.sendChatFile(session.session_id, path);
        if (!result || result.ok === false) throw new Error(t("附件发送失败"));
      } catch (reason: any) {
        attachmentError.value = t("{file} 发送失败：{reason}", {
          file: baseName(path),
          reason: attachmentFailure(reason),
        });
        return;
      }
      dropQueue.value = dropQueue.value.slice(1);
      await load(session.session_id);
    }
    await refresh();
  } finally {
    drainingDrops = false;
    busy.value = false;
  }
}
/** Take what the window staged, and tell it either way.
 *
 * `dropped` is the acknowledgement: the window clears its staged paths so a
 * later visit to the chat page does not send them a second time.  `fallback`
 * carries the same array back, so the window can hand it to the transfers page
 * without a second allocation (and without re-triggering this watcher). */
watch(() => props.dropped, (paths) => {
  if (!paths || !paths.length) return;
  emit("dropped");
  dropQueue.value = [...dropQueue.value, ...paths];
  void drainDropped();
});
function keydown(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229) return;
  if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); void send(); }
}
function phoneKeydown(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229) return;
  if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); void sendPhoneConversation(); }
}
/** How often a reader who is still typing is reported as still typing.
 *
 * One keystroke is not a change of state, and the sidecar answers a second
 * "still typing" inside two seconds by suppressing it — so every letter was a
 * round trip whose answer was known before it was asked for.  The peer's
 * indicator is a flag with a four-second life, refreshed by any one of these;
 * a second is well inside both numbers. */
const TYPING_PING_MS = 1200;
let typingPingedAt = 0;

function typing() {
  const session = selected.value;
  if (!session || session.status !== "active") return;
  const now = Date.now();
  if (now - typingPingedAt >= TYPING_PING_MS) {
    typingPingedAt = now;
    void bridge.sendChatTyping(session.session_id, true).catch(() => {});
  }
  if (typingTimer) clearTimeout(typingTimer);
  // Stopping is the one that always has to get through, whatever the clock
  // above decided: it is what takes the word off the peer's screen.
  typingTimer = setTimeout(() => {
    typingPingedAt = 0;
    void bridge.sendChatTyping(session.session_id, false).catch(() => {});
  }, 1800);
}
/** Open the conversation another page asked for, once it exists.
 *
 * The request arrives before the first poll has answered, so it is held until
 * the session shows up in the list — a session id that the relay has not
 * reported yet is one that cannot be opened, and dropping the request on the
 * first empty list would lose it.  `immediate` because a device row on the
 * devices page can be right-clicked before this page has ever been drawn.
 */
watch([() => props.openSession, sessions], ([wanted]) => {
  if (!wanted) return;
  const match = sessions.value.find((session) => session.session_id === wanted);
  if (!match) return;
  void select(match);
  emit("opened");
}, { immediate: true });

// `post`, because the height that matters is the one the new messages give the
// list — the poll replaces the array on every tick, so this is also what keeps
// a conversation pinned to its newest message while it is arriving.
watch(messages, toNewest, { flush: "post" });

// Which conversation is on screen, told to the window.  The message event uses
// it to stay quiet for a message that arrives in the conversation the reader is
// already looking at — the bubble appearing in front of them is the
// notification — and this page is the only thing that knows.  Reported on the
// way out too (`""`), because the page is unmounted the moment its tab is left
// and a session kept from there would silence the notice for a conversation
// nobody is looking at any more.
watch(selectedId, (id) => emit("selected", id), { immediate: true });
onUnmounted(() => emit("selected", ""));

/** Whether this window is on screen to be read at all.
 *
 * The poll below is a read of the whole conversation — every message, every
 * session, the device list — once every second and a half, and a window that
 * is minimized or behind another one has nobody looking at any of it.  Focus
 * is not consulted, for the same reason the overview's own two timers are not:
 * a window kept open beside the work is usually not the focused one, and that
 * is exactly when it is being watched.
 */
let awake = true;
function wake() {
  awake = !document.hidden;
  // Coming back is the moment the list is looked at again, so it is read then
  // rather than at the end of the next interval — a conversation that moved
  // while the window was away shows that at once.
  if (awake) void refresh();
}
/** The session strip shows two rows; the rest is behind an explicit control.
 *
 * The bar is fixed height on purpose — it sits above the conversation and must
 * not push the transcript down as conversations accumulate.  But a clipped
 * third row was a silent loss: nothing on screen said there were more
 * conversations, and reaching them meant scrolling inside an 84px box.  The
 * strip now counts the rows it hides and offers 还有 N 个会话 to unfold them.
 * The count is read from the laid-out rows rather than from the data, because
 * how many fit depends on name length and window width; a headless or jsdom
 * mount has no layout, and there the count stays zero. */
const sessionStripEl = ref<HTMLElement | null>(null);
const sessionsExpanded = ref(false);
const hiddenSessions = ref(0);
function measureSessionOverflow() {
  const strip = sessionStripEl.value;
  if (!strip || sessionsExpanded.value) { hiddenSessions.value = 0; return; }
  const bottom = strip.getBoundingClientRect().bottom;
  if (!bottom) { hiddenSessions.value = 0; return; }
  hiddenSessions.value = [...strip.querySelectorAll<HTMLElement>(".chat-session")]
    .filter((row) => row.getBoundingClientRect().bottom > bottom + 1).length;
}
watch(
  [
    () => sessions.value.length,
    () => sessions.value.map((session) => session.peer_name).join("\u0001"),
    phoneChatAvailable,
    sessionsExpanded,
    currentLocale,
  ],
  () => { void nextTick(measureSessionOverflow); },
  { immediate: true, flush: "post" },
);
onMounted(() => {
  document.addEventListener("visibilitychange", wake);
  document.addEventListener("pointerdown", closeNewChatMenus);
  document.addEventListener("keydown", onNewChatKeydown);
  window.addEventListener("resize", measureSessionOverflow);
  void refresh();
  void nextTick(measureSessionOverflow);
  timer = setInterval(() => { if (awake) void refresh(); }, 1500);
});
onUnmounted(() => {
  document.removeEventListener("visibilitychange", wake);
  document.removeEventListener("pointerdown", closeNewChatMenus);
  document.removeEventListener("keydown", onNewChatKeydown);
  window.removeEventListener("resize", measureSessionOverflow);
  if (timer) clearInterval(timer);
  if (typingTimer) clearTimeout(typingTimer);
});
</script>

<template>
  <section class="chat-view">
    <p v-if="loadError" class="error-band" role="alert">{{ loadError }}</p>
    <p v-if="actionError" class="error-band" role="alert">{{ actionError }}</p>
    <p v-if="attachmentError" class="error-band" role="alert">{{ attachmentError }}</p>

    <!-- The conversations are what this page is for, so they come first; the
         devices that can start a new one are a compact section underneath, not
         the first thing between the reader and the messages. -->
    <div class="chat-layout">
      <aside class="chat-sessions" v-if="sessions.length || phoneChatAvailable">
        <div class="chat-heading card-head">
          <h2>{{ t("会话") }}</h2>
          <button class="icon-button" :aria-label="t('刷新聊天')" :title="t('刷新聊天')" @click="refreshNow"><RefreshCw :size="17" /></button>
        </div>
        <div ref="sessionStripEl" class="chat-session-strip"
          :class="{ 'chat-session-strip--expanded': sessionsExpanded }">
        <div v-if="phoneChatAvailable" class="chat-session phone-chat-row"
          :class="{ active: phoneSelected }" data-session-id="__phone__">
          <button type="button" class="chat-session__open"
            :aria-current="phoneSelected ? 'true' : undefined" :disabled="busy || phoneSending" @click="openPhoneConversation">
            <span class="chat-avatar chat-avatar--phone" aria-hidden="true"><Smartphone :size="15" /></span>
            <span><strong>{{ t("手机对话") }}</strong><small>{{ t("手机") }} · {{ phonePreview }}<template v-if="phoneLastTime"> · {{ phoneLastTime }}</template></small></span>
          </button>
          <b v-if="phoneUnread" class="badge badge--count">{{ phoneUnread }}</b>
        </div>
        <!-- A button inside a `role="button"` is invalid ARIA, and the inner one
             is the one a reader loses: 静音 sat inside the row's own button, so
             some screen readers announced the row and never the control.  The
             row is a container now, and opening it is a real button covering
             the part the row's click covered.  See U80. -->
        <div v-for="session in sessions" :key="session.session_id" class="chat-session"
          :data-session-id="session.session_id"
          :class="{ active: selectedId === session.session_id, 'chat-session--muted': muted.includes(session.peer_id) }"
          @keydown="sessionKeydown($event, session)" @contextmenu.prevent="sessionMenu($event, session)">
          <button type="button" class="chat-session__open" :aria-current="selectedId === session.session_id ? 'true' : undefined" :disabled="busy || phoneSending" @click="select(session)">
            <span class="chat-avatar" aria-hidden="true">{{ avatarText(session.peer_name) }}</span>
            <span><strong>{{ session.peer_name }}</strong><small>{{ label(session) }} · {{ session.last_preview || t("暂无消息") }}<template v-if="session.last_activity_ts"> · {{ shortTime(session.last_activity_ts) }}</template></small></span>
          </button>
          <button class="icon-button" :aria-label="muted.includes(session.peer_id) ? t('取消静音') : t('静音')" :title="muted.includes(session.peer_id) ? t('取消静音') : t('静音')" @click.stop="toggleMute(session)"><BellOff v-if="muted.includes(session.peer_id)" :size="14" /><Bell v-else :size="14" /></button>
          <b v-if="session.unread" class="badge badge--count">{{ session.unread }}</b>
        </div>
        <!-- A conversation starts from a device; the toolbar's menu holds
             those, and the empty state belongs in the pane below, not as a
             placeholder wedged into the session strip. -->
        </div>
        <!-- The new-chat menu and the overflow control sit in one column at
             the bar's right edge, aligned with the first row of pills.  The
             overflow control is the strip's own disclosure: the bar keeps its
             two-row height, but the conversations it hides are counted and
             unfoldable instead of being reachable only by scrolling inside an
             84px window. -->
        <div class="chat-bar-actions">
          <details class="chat-new-chat">
            <summary @click="closeOtherNewChatMenus"><Plus :size="15" />{{ t("发起新对话") }}</summary>
            <div class="chat-new-menu">
              <button class="chat-device" v-for="device in nearby" :key="`chat-${device.id}`"
                :disabled="busy || phoneSending || !reachable(device)"
                :title="reachable(device) ? undefined : t('{name} 当前不在线', { name: deviceLabel(device) })"
                @click="inviteDevice(device)">
                <MessageCircle :size="16" /><span>{{ deviceLabel(device) }}</span>
                <small>{{ reachable(device) ? nearbyRoute(device) : t("离线") }}</small>
              </button>
              <p v-if="!nearby.length" class="note chat-nearby-empty">{{ t("附近没有可聊天的设备。") }}</p>
            </div>
          </details>
          <button v-if="sessionsExpanded || hiddenSessions > 0" type="button" class="chat-session-toggle"
            :aria-expanded="sessionsExpanded"
            :title="sessionsExpanded ? t('收起会话') : t('还有 {count} 个会话', { count: hiddenSessions })"
            @click="sessionsExpanded = !sessionsExpanded">
            <component :is="sessionsExpanded ? ChevronUp : ChevronDown" :size="14" />
            {{ sessionsExpanded ? t("收起会话") : t("还有 {count} 个会话", { count: hiddenSessions }) }}
          </button>
        </div>
      </aside>

      <div class="chat-conversation" v-if="selected">
        <header class="chat-heading card-head chat-peer-head">
          <div class="chat-peer">
            <span class="chat-avatar chat-avatar--lg" aria-hidden="true">{{ avatarText(selected.peer_name) }}</span>
            <span class="chat-peer-copy">
              <h2>{{ selected.peer_name }}</h2>
              <small class="muted" :title="t('安全码是这台设备的身份摘要：两台设备上的码一致，才说明对面确实是它。')">
                <span class="chat-presence" :class="{ 'chat-presence--online': selected.online }" aria-hidden="true"></span>
                {{ t("{label} · 安全码 {code}", { label: selected.peer_typing ? t('对方正在输入…') : label(selected), code: selected.fingerprint_short || t('该设备不支持核对') }) }}
              </small>
            </span>
          </div>
          <div class="chat-head-actions">
            <!-- The way up to the unread line.  It used to float over the top of
                 the transcript and cover the bubble underneath it; the header is
                 the one place the offer can live without sitting on a message. -->
            <button v-if="firstUnreadId && !jumpedToUnread" type="button" class="chat-unread-jump icon-button"
              :aria-label="t('跳到最早未读')" :title="t('跳到最早未读')" @click="jumpToUnread"><ChevronUp :size="16" /></button>
            <button class="icon-button" :aria-label="t('关闭会话')" :title="t('关闭会话')" :disabled="busy" @click="close(selected)"><X :size="18" /></button>
          </div>
        </header>

        <!-- A conversation that ended.  The composer is gone for these two and
             nothing said why: the reader is left looking at a transcript with
             no way to answer it and no word about what happened.  Both are the
             last state of a session the peer's row can reopen, so the way out
             is offered here, next to the transcript it would continue. -->
        <div v-if="selected.status === 'closed'" class="chat-invite strip strip--band">
          <strong>{{ t("会话已关闭") }}</strong><span class="note">{{ t("消息记录还在，可以重新发起。") }}</span>
          <button :disabled="busy" @click="invite(selected)"><MessageCircle :size="16" />{{ t("重新发起") }}</button>
        </div>
        <div v-else-if="selected.status === 'declined_remote'" class="chat-invite strip strip--band">
          <strong>{{ t("{name} 拒绝了邀请", { name: selected.peer_name }) }}</strong><span class="note">{{ t("可以再发一次。") }}</span>
          <button :disabled="busy" @click="invite(selected)"><MessageCircle :size="16" />{{ t("重新发起") }}</button>
        </div>
        <div v-else-if="selected.status === 'invited'" class="chat-invite strip strip--band">
          <strong>{{ t("{name} 邀请你聊天", { name: selected.peer_name }) }}</strong><span class="note">{{ t("请核对指纹后决定。") }}</span>
          <button class="primary" @click="answer(selected, true)" :disabled="busy"><Check :size="16" />{{ t("接受") }}</button>
          <button @click="answer(selected, false)" :disabled="busy">{{ t("拒绝") }}</button>
        </div>
        <div v-else-if="selected.status === 'inviting'" class="chat-invite strip strip--band note">{{ t("正在等待对方接受邀请…") }}</div>

        <div ref="messageList" class="chat-messages" aria-live="polite" @scroll.passive="trackScroll">
          <EmptyState v-if="initialLoading" size="inset" loading :title="t('正在读取消息…')" />
          <div v-else-if="!messages.length" class="empty"><MessageCircle :size="28" /><p class="note">{{ t("还没有消息") }}</p></div>
          <!-- The part of the conversation the page is not carrying, said
               rather than left out: a reader who walked back up a long
               transcript and met the top of it would otherwise be entitled to
               read what is on screen as the whole conversation. -->
          <p v-if="hasEarlier" class="chat-earlier" role="status">
            <span class="note">{{ t("只显示最近 {count} 条消息", { count: messages.length }) }}</span>
            <button type="button" :disabled="busy || paging" @click="loadEarlier">{{ t("加载更早的 {count} 条", { count: CHAT_PAGE_SIZE }) }}</button>
          </p>
          <!-- The transcript is drawn from `stream`, not from `messages`:
               the same rows, with a break between two days and a line where
               this reader's unread messages begin.  Both are rows of the
               list rather than anything spliced into the data, because
               `messages` is what paging, the arrival count and the scroll
               anchor all measure. -->
          <template v-for="(row, streamIndex) in stream" :key="row.key">
            <div v-if="row.kind === 'day'" class="chat-day" role="separator">{{ row.label }}</div>
            <div v-else-if="row.kind === 'unread'" class="chat-unread-line" role="separator"><span>{{ t("未读消息") }}</span></div>
            <article v-else class="chat-message" :data-entry-id="row.entry.entry_id"
              :class="{
                outgoing: row.entry.outgoing,
                system: row.entry.kind === 'system',
                grouped: row.kind === 'entry' && !row.entry.outgoing && row.entry.kind !== 'system' && !showsMessageAvatar(streamIndex),
              }"
              @contextmenu.prevent="messageMenu($event, row.entry)">
              <span v-if="showsMessageAvatar(streamIndex)" class="chat-avatar chat-message-avatar" aria-hidden="true">{{ avatarText(selected.peer_name) }}</span>
              <div class="chat-bubble">
                <span class="chat-text">{{ text(row.entry) }}</span>
                <small v-if="row.entry.kind === 'file'" class="chat-file-meta">{{ fileMeta(row.entry) }}</small>
                <!-- How far along a file is: the status word above says it is moving,
                     the bar says how fast it is getting there.  Decorative — the
                     word is the accessible form. -->
                <div v-if="row.entry.kind === 'file' && row.entry.status === 'sending'" class="chat-file-progress" aria-hidden="true">
                  <i :style="{ width: filePercent(row.entry) }"></i>
                </div>
                <!-- The bubble's own foot: the time, how a relayed message ended,
                     and the actions on this message.  The copy button used to be
                     a grid row of its own under the text, which made every bubble
                     one icon taller and left the icon at the bubble's left edge;
                     here it belongs to the line the eye already reads. -->
                <div class="chat-meta">
                  <!-- How a relayed message ended, stamped on the bubble it belongs
                       to: the same delivered/failed/queued wording as the device's
                       send list, so one message reads the same in both places. -->
                  <span v-if="receiptGlyph(row.entry)" class="chat-delivery" :class="`chat-delivery--${receipt(row.entry)}`">
                    <component :is="receiptGlyphs[receiptGlyph(row.entry)!]" :size="12" />{{ receiptText(row.entry) }}
                  </span>
                  <span v-if="row.entry.kind === 'text' && row.entry.outgoing && row.entry.status === 'failed'" class="chat-undelivered">{{ t("未送达") }}</span>
                  <span class="chat-time">{{ shortTime(row.entry.ts) }}</span>
                  <button v-if="messageCopyValue(row.entry).trim()" type="button" class="icon-button chat-copy"
                    :aria-label="row.entry.kind === 'file' ? t('复制文件名') : t('复制消息')" :title="t('复制')"
                    @click="copyText(messageCopyValue(row.entry))"><Copy :size="13" /></button>
                  <button v-if="row.entry.kind === 'text' && row.entry.outgoing && row.entry.status === 'failed'" class="icon-button chat-resend" :aria-label="t('重发消息')" :title="t('重发消息')" @click="resend(row.entry)"><RefreshCw :size="13" /></button>
                </div>
                <div v-if="row.entry.kind === 'file' && row.entry.transfer_id" class="file-actions">
                  <button v-if="!row.entry.outgoing && ['done','completed','success'].includes(row.entry.status) && row.entry.saved_path" :disabled="busy" @click="openFile(row.entry)">{{ t("打开") }}</button>
                  <button v-if="!row.entry.outgoing && ['done','completed','success'].includes(row.entry.status) && row.entry.saved_path" :disabled="busy" @click="revealFile(row.entry)">{{ t("打开所在文件夹") }}</button>
                  <button v-if="!openToAll && !row.entry.outgoing && ['pending','await_accept'].includes(row.entry.status)" :disabled="busy" @click="fileAction(row.entry, 'accept')"><Check :size="14" />{{ t("接受") }}</button>
                  <button v-if="!openToAll && !row.entry.outgoing && ['pending','await_accept'].includes(row.entry.status)" :disabled="busy" @click="fileAction(row.entry, 'decline')"><X :size="14" />{{ t("拒绝") }}</button>
                  <button v-if="row.entry.outgoing && ['pending','sending','await_accept'].includes(row.entry.status)" :disabled="busy" @click="fileAction(row.entry, 'cancel')"><X :size="14" />{{ t("取消") }}</button>
                </div>
              </div>
            </article>
          </template>
        </div>

        <!-- The way to the backlog, offered rather than taken: a conversation
             that opens at its newest message keeps catching up quick, and one
             that scrolled itself into the middle of sixty unread would make it
             slow.  Above the composer, in its own grid row, where it cannot
             cover the last bubble. -->
        <button v-if="unseen" type="button" class="chat-unseen" @click="jumpToNewest">
          <ChevronDown :size="14" />{{ t("{count} 条新消息", { count: unseen }) }}
        </button>

        <!-- Said before the reader types, not after.  The composer stays open
             for an offline peer because a box closing under a half-written
             message is worse, but the runtime refuses a text sent to one — so
             what used to be a failure reported after Enter is here instead. -->
        <p v-if="selected.status === 'active' && !selected.online" class="chat-offline note" role="status">{{ t("对方当前离线，消息暂时发不出去。") }}</p>
        <form v-if="selected.status === 'active'" class="chat-composer" @submit.prevent="send">
          <textarea v-model="draft" :aria-label="t('聊天消息')" maxlength="16000" :disabled="busy"
            :placeholder="selected.online ? t('输入消息，按 Enter 发送') : t('对方离线，暂时发不出去')" @keydown="keydown" @input="typing" />
          <button type="button" class="icon-button" :aria-label="t('发送附件')" :title="t('发送附件')" :disabled="busy" @click="sendFile"><Paperclip :size="18" /></button>
          <button class="primary icon-button" :aria-label="t('发送消息')"
            :title="!selected.online ? t('对方当前离线') : t('发送消息')"
            :disabled="!draft.trim() || busy || !selected.online"><Send :size="18" /></button>
        </form>
      </div>
      <div class="chat-conversation" v-else-if="phoneSelected">
        <header class="chat-heading card-head chat-peer-head">
          <div class="chat-peer">
            <span class="chat-avatar chat-avatar--lg chat-avatar--phone" aria-hidden="true"><Smartphone :size="18" /></span>
            <span class="chat-peer-copy"><h2>{{ t("手机 Companion") }}</h2><small class="muted">{{ t("远程访问 · 与手机直接聊天") }}</small></span>
          </div>
          <div class="chat-head-actions">
            <!-- The peer header closes its conversation; the phone one is a fixed
                 contact, so this only steps back to the empty pane instead of
                 ending anything.  Same place, same control, no surprise. -->
            <button class="icon-button" :aria-label="t('关闭会话')" :title="t('关闭会话')" :disabled="busy || phoneSending"
              @click="dismissPhoneConversation"><X :size="18" /></button>
          </div>
        </header>
        <div ref="messageList" class="chat-messages" aria-live="polite" @scroll.passive="trackScroll">
          <EmptyState v-if="initialLoading" size="inset" loading :title="t('正在读取消息…')" />
          <div v-else-if="!phoneMessages.length" class="empty"><MessageCircle :size="28" /><p class="note">{{ t("暂无消息") }}</p></div>
          <article v-for="message in phoneMessages" :key="message.id" class="chat-message"
            :class="{ outgoing: message.sender === 'desktop' }">
            <div class="chat-bubble">
              <span class="chat-text">{{ message.text }}</span>
              <div class="chat-meta"><span class="chat-time">{{ shortTime(message.ts) }}</span></div>
            </div>
          </article>
        </div>
        <button v-if="unseen" type="button" class="chat-unseen" @click="jumpToNewest">
          <ChevronDown :size="14" />{{ t("{count} 条新消息", { count: unseen }) }}
        </button>
        <form class="chat-composer" @submit.prevent="sendPhoneConversation">
          <textarea v-model="phoneDraft" :aria-label="t('聊天消息')" maxlength="4000" :disabled="phoneSending" :placeholder="t('输入消息…')" @keydown="phoneKeydown" />
          <button class="primary icon-button" :aria-label="t('发送消息')" :title="t('发送消息')" :disabled="!phoneDraft.trim() || phoneSending"><Send :size="18" /></button>
        </form>
      </div>
      <!-- Nothing selected, which on a machine that has never chatted is the
           page's first sight.  It names the device list rather than assuming
           the reader has found it. -->
      <EmptyState v-else-if="initialLoading" size="page" loading :title="t('正在读取聊天…')" />
      <div v-else-if="!sessions.length && !phoneChatAvailable" class="empty chat-empty chat-welcome">
        <MessageCircle :size="42" />
        <h2>{{ t("暂无聊天会话") }}</h2>
        <p class="note">{{ t("会话在设备之间建立：挑一台在线的机器，或在手机伴侣上发起。") }}</p>
        <div class="chat-welcome-actions">
          <details class="chat-new-chat chat-new-chat--welcome">
            <summary @click="closeOtherNewChatMenus"><Plus :size="16" />{{ t("发起新对话") }}</summary>
            <div class="chat-new-menu">
              <button class="chat-device" v-for="device in nearby" :key="`welcome-chat-${device.id}`"
                :disabled="busy || phoneSending || !reachable(device)"
                :title="reachable(device) ? undefined : t('{name} 当前不在线', { name: deviceLabel(device) })"
                @click="inviteDevice(device)">
                <MessageCircle :size="16" /><span>{{ deviceLabel(device) }}</span>
                <small>{{ reachable(device) ? nearbyRoute(device) : t("离线") }}</small>
              </button>
              <p v-if="!nearby.length" class="note chat-nearby-empty">{{ t("附近没有可聊天的设备。") }}</p>
            </div>
          </details>
          <button type="button" @click="emit('devices')">{{ t("去设备页") }}</button>
        </div>
      </div>
      <div v-else class="empty chat-empty">
        <MessageCircle :size="42" />
        <h2>{{ t("选择一个会话") }}</h2>
        <p class="note">{{ t("点上面的会话切换，或点「发起新对话」找一台设备。") }}</p>
      </div>
    </div>
    <!-- Deleting a message is deleting *this machine's copy* of it, and the
         dialog says so before it does it: a reader who expects a recall would
         otherwise learn the difference from the peer's screen. -->
    <dialog ref="deleteMessageDialog" class="modal" aria-labelledby="chat-delete-title"
      @close="deletingMessage = null" @cancel="deletingMessage = null">
      <h2 id="chat-delete-title">{{ t("从本机删除这条消息？") }}</h2>
      <p>{{ t("它只会从这台设备上消失，对方仍然能看到它。") }}</p>
      <div class="modal-actions">
        <button autofocus @click="deleteMessageDialog?.close()">{{ t("取消") }}</button>
        <button class="danger" :disabled="busy" @click="confirmDeleteMessage">{{ t("删除") }}</button>
      </div>
    </dialog>
  </section>
</template>

<style scoped>
/* The chat page is a page like any other inside `.content`: it takes the height
   it is given and scrolls its own message list.

   What is left here is only what the chat page has and no other page does — the
   height handed down the whole way, the bubbles, the two file bars, the rail's
   own indent inside the card.  Everything the page shares with the rest of the
   window is worn as a class in the template: the two panes are the window's
   `.card--flush` (a card that holds panes, so it pads none of them), both heads
   are `.card-head`, the second section's label is `.card-sub`, the invite band
   is a `.strip--band`, and the three sentences are `.note`.

   Each part of the height is a rule of its own, because it has to be handed down
   the whole way.  `.chat-view` carries no floor of its own, so as a flex item it
   refused to shrink below its content and the pane grew past the window instead
   of the list scrolling inside it — a conversation of any real length ran off
   the bottom of the page and took the composer with it.  `.chat-layout`'s single
   row was implicit (`auto`), so the conversation was sized by its messages
   rather than by the window, and the `1fr` inside it had no height left to
   divide.  Both are the same mistake one level apart: a height taken from the
   content it was meant to bound. */
.chat-view { flex: 1; min-height: 0; min-width: 0; display: flex; flex-direction: column; }
.chat-layout { display: grid; grid-template-columns: minmax(220px, 280px) minmax(0, 1fr); grid-template-rows: minmax(0, 1fr); flex: 1; min-height: 560px; margin: var(--card-gap) var(--page-gutter) 28px; }
.chat-conversation { display: grid; grid-template-rows: auto auto minmax(0, 1fr) auto auto; min-width: 0; min-height: 0; }
/* The four bands, pinned to their tracks rather than placed by document order.
   The invite band is optional — a session that is already active renders none —
   and under auto-placement its absence moved every band below it up one row: the
   message list took the second `auto` row and grew to its full content height
   instead of scrolling in the `1fr`, and the composer landed in the `1fr`, where
   a textarea that stretches to fill its row drew 125px of empty box under a
   44px field with the two send buttons stranded at its top.

   The bands also name their column (`grid-column: 1` on the transcript and the
   two overlay pills): this grid has rows and no `grid-template-columns`, so a
   child given only a row is auto-placed into a column of its own.  The two pills
   were the children that showed it — they sat beside the transcript in an
   implicit second column, and removing one on click collapsed that column and
   widened the transcript and composer under the reader. */
.chat-conversation > .chat-heading { grid-row: 1; }
.chat-conversation > .chat-invite { grid-row: 2; }
.chat-conversation > .chat-messages { grid-row: 3; }
/* Why there is nothing to send with, when there isn't: one quiet line between
   the transcript and the composer it is about, in its own row so its coming
   and going moves nothing else. */
.chat-conversation > .chat-offline { grid-row: 4; padding: 8px 16px 0; text-align: right; }
.chat-conversation > .chat-composer { grid-row: 5; }
/* Both heads are the window's `.card-head`; what is theirs is only how far in
   from the card's edge they start.  The rail's is inset by the rail's own 8px so
   that its title, the rules under it and the rows' names all share one left
   edge; the conversation's takes the messages' 16px. */
.chat-sessions > .chat-heading { padding: 14px 8px 11px; }
.chat-conversation > .chat-heading { padding: 14px 16px 11px; }
.chat-heading > div { min-width: 0; }
.chat-heading small { font-size: 12px; }
/* The rail: the devices this machine could talk to, then the conversations it
   has.  One scrolling list rather than two, with the devices on top — reaching
   them was the whole complaint, and putting them under every conversation is
   what made reaching them cost a scroll through the chats.

   It pads itself because the card around it pads nothing: the rows' names and
   the rules between them come from here, not from the card. */
.chat-sessions { border-right: 1px solid var(--line); padding: 8px; overflow: auto; }
/* The heading of the second section, on the rail's own indent: it labels what is
   under it rather than opening the page, so it is the card's part-heading with
   the rail's 8px rather than the card's 22px. */
.chat-section { padding: 14px 8px 2px; }
.chat-nearby-empty { padding: 4px 8px 8px; }
/* A row is a button, and a button with no hover is a row a reader cannot tell is
   one.  Selected is the window's selected: the accent's own wash, and the
   accent's own text so the name reads as chosen rather than merely filled.

   The row itself is a plain container now, not a button: 静音 lived inside the
   row's own `role="button"`, which is invalid ARIA and cost a screen reader the
   control entirely.  The padding moved onto the inner 打开 button, so the whole
   area that used to open the row still opens it, and the bell keeps its own
   strip at the right that only it answers.  See U80. */
.chat-session { width: 100%; display: flex; align-items: center; padding: 0 8px 0 0; border-bottom: 1px solid var(--line); }
/* The phone conversation is a row like any other now: the same inner open
   button and grid, with the phone glyph standing in for the bell strip it does
   not have.  It used to be a single shorter button of its own, which is why the
   phone row and the peer rows did not line up. */
.phone-chat-row { padding: 0 8px 0 0; }
.phone-chat-row .chat-session__open { padding-left: 8px; }
.chat-session:hover:not(.active) { background: var(--surface); }
.chat-session.active { background: var(--accent-soft); color: var(--accent-text); }
/* The part that opens the conversation: everything left of the bell.  It is a
   real button, so Enter and Space are the browser's to answer and the row's
   keydown handler no longer has to guess.  `font: inherit` keeps the name and
   the preview on the window's own type rather than the browser's default. */
.chat-session__open { flex: 1; min-width: 0; display: flex; align-items: center; gap: 9px; padding: 11px 8px; border: 0; background: transparent; color: inherit; font: inherit; text-align: left; cursor: pointer; }
.chat-session__open:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; border-radius: 6px; }
/* Muted, which the bell on the row already says by its own shape — a reader
   glancing down the list has to be able to see which conversations are quiet
   without reading one icon on each row.  The name keeps its contrast; it is
   the preview under it that goes quiet, because that is the part that would
   otherwise tug at them. */
.chat-session--muted span strong { color: var(--muted); font-weight: 500; }
.chat-session span { min-width: 0; flex: 1; display: grid; gap: 3px; }
.chat-session small { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted); }
.chat-device { width: 100%; display: flex; align-items: center; gap: 8px; padding: 9px 8px; border: 0; border-bottom: 1px solid var(--line); background: transparent; text-align: left; }
.chat-device:hover:not(:disabled) { background: var(--surface); }
.chat-device span { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chat-device small { color: var(--muted); }
.chat-device:disabled { opacity: .5; cursor: not-allowed; }
/* The band above the messages that offers the pairing, when there is one.  Its
   shape is the window's `.strip--band`; all that is the invite's is the note
   under the sentence taking a line of its own, so the two buttons sit together
   rather than trailing the sentence. */
.chat-invite span { flex: 1 1 100%; }
.chat-messages { grid-column: 1; padding: 16px; overflow: auto; display: flex; flex-direction: column; gap: 9px; }
/* The line at the top of a paged transcript: what the page is holding, and the
   way to ask for the rest.  It is the only row in the list that is not a
   message, so it takes no bubble and no width of its own — it reads as one
   sentence and one button the reader walks past on the way up. */
.chat-earlier { align-self: center; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; justify-content: center; font-size: 12px; }
.chat-earlier button { padding: 4px 10px; font-size: 12px; }
/* A day, once, over the run of messages that belongs to it.  The rows carry
   only a clock, so a transcript that crossed midnight read as one continuous
   afternoon; the rule on either side makes the break something the eye lands
   on while scrolling rather than a line of small text it reads past. */
.chat-day { align-self: stretch; display: flex; align-items: center; gap: 10px; color: var(--muted); font-size: 12px; }
.chat-day::before, .chat-day::after { content: ""; flex: 1; height: 1px; background: var(--line); }
/* Where this reader left off: the same rule, in the accent, and only over the
   first message they had not seen. */
.chat-unread-line { align-self: stretch; display: flex; align-items: center; gap: 10px; color: var(--accent-text); font-size: 12px; font-weight: 600; }
.chat-unread-line::before, .chat-unread-line::after { content: ""; flex: 1; height: 1px; background: var(--accent-line); }
/* The way up to that line, over the head of the transcript — the mirror of the
   pill over its foot, and in the same grid cell as it: the transcript's row and
   the conversation's one explicit column, so neither pill takes a column of its
   own. */
.chat-unread-jump { grid-row: 3; grid-column: 1; align-self: start; justify-self: center; margin-top: 8px; z-index: 1;
  display: inline-flex; align-items: center; gap: 4px; padding: 5px 12px; font-size: 12px;
  border: 1px solid var(--accent-line); border-radius: 999px;
  background: var(--accent-soft); color: var(--accent-text); box-shadow: var(--shadow-soft); }
/* The way back down to a message the reader did not see arrive: a pill over the
   foot of the transcript.  It shares the transcript's grid cell — its row and
   the one explicit column — and is only ever as tall as itself, so nothing
   above it moves.  The column is named on the three children that share this
   row rather than left to auto-placement: a child with only a row was put in an
   implicit second column, and the pill going away collapsed that column and
   widened the transcript and composer under the reader. */
.chat-unseen { grid-row: 3; grid-column: 1; align-self: end; justify-self: center; margin-bottom: 12px; z-index: 1;
  display: inline-flex; align-items: center; gap: 4px; padding: 5px 12px; font-size: 12px;
  border: 1px solid var(--accent-solid); border-radius: 999px;
  background: var(--accent-solid); color: var(--on-accent); box-shadow: var(--shadow-soft); }
/* A bubble: three lines of text and the time under them. */
.chat-message { align-self: flex-start; max-width: 75%; padding: 9px 12px; border: 1px solid var(--line); border-radius: var(--radius-lg); display: grid; gap: 3px; overflow-wrap: anywhere; }
.chat-message.outgoing { align-self: flex-end; background: var(--accent-soft); border-color: var(--accent-line); }
/* A system line is not a message from either side, so it carries no bubble. */
.chat-message.system { align-self: center; border-color: transparent; background: transparent; color: var(--muted); font-size: 12px; }
.chat-message small { text-align: right; color: var(--muted); }
/* The size and state line belongs with the name, not with the clock. */
.chat-file-meta { text-align: left; }
.chat-file-progress { height: 4px; border-radius: 2px; background: var(--line); overflow: hidden; }
.chat-file-progress i { display: block; height: 100%; background: var(--accent-solid); transition: width 0.2s linear; }
.chat-undelivered { justify-self: end; font-size: 11px; color: var(--danger-text); }
/* The relay receipt on an outgoing message: right-aligned under the time, the
   way the legacy bubble carried its pill, and in the muted scale because it is
   a footnote on the message rather than part of it — except for the two states
   worth noticing, which take the accent and the danger colour. */
.chat-delivery { justify-self: end; display: inline-flex; align-items: center; gap: 4px; font-size: 11px; color: var(--muted); }
.chat-delivery--delivered { color: var(--accent-text); }
.chat-delivery--failed { color: var(--danger-text); }
/* The accept/decline/open buttons under a file message. */
.file-actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 3px; }
.chat-composer { display: flex; gap: 10px; padding: 14px 16px; border-top: 1px solid var(--line); }
/* The composer is not inside a card and not inside a dialog, so it carried none
   of the chrome the rest of the window gives a field: it was a bare area of the
   page's own surface with a caret in it, and nothing on screen said where a
   message could be typed or how long a box it had. */
.chat-composer textarea { flex: 1; min-height: 44px; max-height: 40vh; resize: none; border: 1px solid var(--line); border-radius: var(--radius); background: var(--surface); padding: 10px 12px; line-height: 1.55; }
.chat-composer textarea::placeholder { color: var(--muted); }
.chat-empty { min-height: 100%; }
/* Narrow: the session list goes above the conversation rather than beside it.
   The rows are spelled out for the same reason the bands inside the conversation
   are: stacked, the conversation is the row that has to take what is left, and
   left to `auto` it would take its content's height instead. */
@media (max-width: 700px) {
  .chat-layout { grid-template-columns: minmax(0, 1fr); grid-template-rows: auto minmax(0, 1fr); }
  /* The rail on top, and taller than it was: it carries the device list too,
     and a 220px window onto both sections shows the devices and nothing of the
     conversations they were meant to introduce. */
  .chat-sessions { border-right: 0; border-bottom: 1px solid var(--line); max-height: 46vh; }
}

/* ---- The chat surface, redrawn as a modern conversation --------------------
   The transcript is the page's own surface; each message is a rounded bubble
   with a quiet foot line carrying its time, its delivery word and the actions
   on it.  The copy button used to be a grid row of its own under the text, which
   made the bubble taller and left the icon at its left edge. */
.chat-sessions { padding: 10px 8px; }
.chat-session { border-bottom: 0; border-radius: 10px; margin: 1px 0; padding: 0 6px 0 0; transition: background 0.12s ease; }
.chat-session:hover:not(.active) { background: var(--surface); }
.chat-session.active { background: var(--accent-soft); }
.chat-session__open { padding: 9px 8px; gap: 10px; border-radius: 10px; }
.chat-avatar {
  flex: 0 0 28px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border-radius: 50%;
  border: 1px solid var(--line);
  background: var(--surface);
  color: var(--accent-text);
  font-size: 12px;
  font-weight: 650;
  line-height: 1;
  user-select: none;
}
.chat-session .chat-avatar { flex: 0 0 28px; }
.chat-avatar--phone { color: var(--muted); }
.chat-avatar--lg { flex-basis: 36px; width: 36px; height: 36px; font-size: 15px; border-color: var(--accent-line); background: var(--accent-soft); }
.chat-peer { display: flex; align-items: center; gap: 10px; min-width: 0; }
.chat-peer-copy { display: grid; gap: 2px; min-width: 0; }
.chat-peer-copy h2 { margin: 0; }
.chat-presence { display: inline-block; width: 7px; height: 7px; margin-right: 3px; border-radius: 50%; background: var(--muted); vertical-align: 1px; }
.chat-presence--online { background: var(--accent-solid); box-shadow: 0 0 0 2px var(--accent-soft); }
.chat-conversation > .chat-heading.chat-peer-head { padding: 12px 16px; }
.chat-messages { padding: 18px 20px; gap: 5px; background: var(--page); }
.chat-message {
  align-self: flex-start;
  display: flex;
  align-items: flex-end;
  gap: 8px;
  max-width: min(86%, 620px);
  padding: 0;
  border: 0;
  border-radius: 0;
  background: none;
  overflow-wrap: anywhere;
}
.chat-message.outgoing { align-self: flex-end; flex-direction: row-reverse; }
.chat-message.system { align-self: center; max-width: 100%; }
.chat-message-avatar { width: 26px; height: 26px; flex-basis: 26px; margin-bottom: 2px; font-size: 11px; }
.chat-bubble {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 9px 12px 6px;
  border: 1px solid var(--line);
  border-radius: 16px 16px 16px 6px;
  background: var(--surface);
}
.chat-message.outgoing .chat-bubble { background: var(--accent-soft); border-color: var(--accent-line); border-radius: 16px 16px 6px 16px; }
.chat-message.system .chat-bubble { padding: 3px 8px; border: 0; border-radius: 999px; background: none; }
.chat-text { margin: 0; white-space: pre-wrap; line-height: 1.55; font-size: 13px; }
.chat-file-meta { text-align: left; color: var(--muted); font-size: 11px; }
.chat-meta { display: flex; align-items: center; justify-content: flex-end; gap: 6px; min-height: 16px; }
.chat-time { font-size: 10.5px; line-height: 1; color: var(--muted); white-space: nowrap; font-variant-numeric: tabular-nums; }
.chat-delivery { justify-self: auto; font-size: 10.5px; line-height: 1; }
.chat-copy, .chat-resend {
  width: 20px;
  height: 20px;
  min-width: 20px;
  min-height: 20px;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--muted);
  opacity: 0.35;
  transition: opacity 0.12s ease, color 0.12s ease;
}
.chat-message:hover .chat-copy, .chat-message:hover .chat-resend,
.chat-message:focus-within .chat-copy, .chat-message:focus-within .chat-resend { opacity: 1; }
.chat-copy:hover, .chat-resend:hover { color: var(--accent-text); background: var(--page); }
@media (hover: none) { .chat-copy, .chat-resend { opacity: 1; } }
.chat-undelivered { font-size: 10.5px; line-height: 1; }
.file-actions { margin-top: 2px; }
.chat-composer { padding: 12px 16px; gap: 8px; align-items: flex-end; }
.chat-composer textarea { border-radius: 12px; background: var(--surface); min-height: 42px; padding: 10px 12px; }
.chat-composer button.primary, .chat-composer .icon-button {
  width: 40px;
  height: 40px;
  min-width: 40px;
  min-height: 40px;
  padding: 0;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.chat-composer .icon-button { border: 1px solid var(--line); background: var(--surface); }
.chat-layout { min-height: 0; }
.chat-message.grouped { margin-left: 34px; }
.chat-session strong { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
/* The unread jump lives in the conversation header now, as a chip button: over
   the transcript it covered the top bubble's corner. */
.chat-conversation > .chat-heading .chat-unread-jump {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 5px 10px;
  border: 1px solid var(--accent-line);
  border-radius: 999px;
  background: var(--accent-soft);
  color: var(--accent-text);
}
.chat-conversation > .chat-heading .chat-unread-jump:hover:not(:disabled) { background: var(--accent-soft); color: var(--accent-text); }
/* The new-messages pill is a row above the composer, not an overlay on the last
   bubble: it takes its own grid track. */
.chat-conversation { grid-template-rows: auto auto minmax(0, 1fr) auto auto auto; }
.chat-conversation > .chat-unseen { grid-row: 4; grid-column: 1; align-self: center; justify-self: center; margin: 6px 0 0; }
.chat-conversation > .chat-offline { grid-row: 5; }
.chat-conversation > .chat-composer { grid-row: 6; }
/* The chat page is a top toolbar over one full-width conversation, not a
   session rail beside it.  The sessions are pills in the bar; the conversation
   card below takes the rest of the page. */
.chat-layout {
  display: flex;
  flex-direction: column;
  gap: 12px;
  flex: 1 1 auto;
  min-height: 0;
  margin: 14px var(--page-gutter) 16px;
}
.chat-sessions {
  flex: 0 0 auto;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  padding: 10px 12px;
  max-height: none;
  overflow: visible;
  background: var(--card-bg);
  border: 1px solid var(--line);
  border-radius: var(--radius-lg);
}
.chat-sessions > .chat-heading { flex: 0 0 auto; padding: 0 6px 0 0; border: 0; display: flex; align-items: center; gap: 6px; }
.chat-sessions > .chat-heading h2 { margin: 0; padding: 0; border: 0; font-size: 12px; font-weight: 600; color: var(--muted); }
.chat-sessions > .chat-heading .icon-button { width: 28px; min-width: 28px; height: 28px; min-height: 28px; }
.chat-session {
  width: auto;
  flex: 0 0 auto;
  padding: 0 4px 0 0;
  border: 1px solid var(--line);
  border-radius: 999px;
  background: var(--surface);
}
.chat-session:hover:not(.active) { background: var(--card-bg); }
.chat-session.active { background: var(--accent-soft); border-color: var(--accent-line); }
.chat-session__open { padding: 5px 8px; gap: 7px; border-radius: 999px; }
.chat-session__open .chat-avatar { flex-basis: 24px; width: 24px; height: 24px; font-size: 11px; }
.chat-session__open small { display: none; }
.chat-session > .icon-button { width: 24px; min-width: 24px; height: 24px; min-height: 24px; }
.chat-section { flex: 0 0 100%; margin: 2px 0 0; padding: 8px 0 0; border-top: 1px dashed var(--line); font-size: 12px; }
.chat-device {
  display: inline-flex;
  width: auto;
  gap: 6px;
  margin: 0 6px 4px 0;
  padding: 4px 9px;
  border: 1px solid var(--line);
  border-radius: 999px;
  background: var(--surface);
}
.chat-device small { color: var(--muted); }
.chat-nearby-empty { flex: 0 0 100%; padding: 2px 0 0; }
.chat-sessions > .empty { flex: 0 0 100%; }
.chat-conversation {
  flex: 1 1 auto;
  min-height: 0;
  background: var(--card-bg);
  border: 1px solid var(--line);
  border-radius: var(--radius-lg);
  overflow: hidden;
}
.chat-empty { flex: 1 1 auto; }
/* The reading and its verdict are two tokens, not one: the badge sat flush
   against "42.5 MB/s". */
.speed-test .speed-quality { margin-left: 6px; }
/* The companion page's toolbar: service state and power on one line, then the
   switch between the same-network page and the relay page. */
.companion-page { display: flex; flex-direction: column; gap: 12px; }
.companion-toolbar {
  flex: 0 0 auto;
  display: grid;
  gap: 10px;
  margin: 14px 0 0;
  padding: 10px 12px;
  background: var(--card-bg);
  border: 1px solid var(--line);
  border-radius: var(--radius-lg);
}
.companion-toolbar-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 12px; }
.companion-toolbar-title { display: grid; gap: 2px; min-width: 0; }
.companion-toolbar-title strong { font-size: 14px; }
.companion-toolbar-title .note { margin: 0; }
.companion-toolbar-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.companion-tabs { display: flex; flex-wrap: wrap; gap: 4px; padding-top: 9px; border-top: 1px dashed var(--line); }
.companion-tabs button {
  border: 0;
  border-radius: 999px;
  padding: 6px 12px;
  background: none;
  color: var(--muted);
  font: inherit;
  font-size: 13px;
  cursor: pointer;
}
.companion-tabs button:hover:not(:disabled) { background: var(--surface); color: inherit; }
.companion-tabs button.active { background: var(--accent-soft); color: var(--accent-text); }
.companion-tab-mark { display: inline-block; width: 6px; height: 6px; margin-left: 6px; border-radius: 50%; background: var(--accent-solid); vertical-align: 1px; }
.companion-grid { padding-top: 0; }
.companion-grid > .companion-card--local, .companion-grid > .companion-card--remote { order: 0; }
/* The discovery diagnostics are a dialog now: a summary strip, then one row per
   check with its own verdict, instead of a card wedged into the device page. */
.discovery-dialog { display: grid; gap: 10px; }
.discovery-dialog-summary { display: flex; flex-wrap: wrap; gap: 6px; margin: 2px 0 2px; }
.discovery-dialog-chip { padding: 2px 9px; border: 1px solid var(--line); border-radius: 999px; font-size: 12px; }
.discovery-dialog-chip--ok { color: var(--accent-text); background: var(--accent-soft); border-color: var(--accent-line); }
.discovery-dialog-chip--warn { color: var(--warn-text); background: var(--warn-soft); border-color: var(--warn-line); }
.discovery-dialog-chip--fail { color: var(--danger-text); background: var(--danger-soft); border-color: var(--danger-line); }
.discovery-dialog-list { list-style: none; display: grid; gap: 8px; margin: 0; padding: 0; }
.discovery-dialog-list li { display: grid; grid-template-columns: 22px minmax(0, 1fr) auto; gap: 10px; align-items: start; padding: 12px; border: 1px solid var(--line); border-radius: 10px; background: var(--surface); }
.discovery-dialog-mark { font-weight: 700; line-height: 1.4; }
.discovery-dialog-copy { display: grid; gap: 3px; min-width: 0; }
.discovery-dialog-copy strong { font-size: 13px; }
.discovery-dialog-copy p { margin: 0; overflow-wrap: anywhere; line-height: 1.55; }
.discovery-dialog-verdict { font-size: 11px; padding: 2px 8px; border: 1px solid var(--line); border-radius: 999px; white-space: nowrap; color: var(--muted); }
.discovery-dialog-row--ok .discovery-dialog-mark { color: var(--accent-text); }
.discovery-dialog-row--warn .discovery-dialog-mark { color: var(--warn-text); }
.discovery-dialog-row--fail .discovery-dialog-mark { color: var(--danger-text); }
.discovery-dialog-row--ok .discovery-dialog-verdict { color: var(--accent-text); border-color: var(--accent-line); background: var(--accent-soft); }
.discovery-dialog-row--warn .discovery-dialog-verdict { color: var(--warn-text); border-color: var(--warn-line); background: var(--warn-soft); }
.discovery-dialog-row--fail .discovery-dialog-verdict { color: var(--danger-text); border-color: var(--danger-line); background: var(--danger-soft); }
/* The favourites editor is a dialog with the page's form in it, not a tab that
   took the library's width away. */
.favorite-editor-dialog { width: min(760px, calc(100vw - 36px)); max-height: calc(100vh - 32px); padding: 24px 26px; }
.favorite-editor-dialog .favorite-editor { max-width: none; margin: 0; }
.chat-session-strip { display: flex; flex-wrap: nowrap; align-items: center; gap: 6px; flex: 1 1 auto; min-width: 0; overflow-x: auto; }
.chat-session-strip .chat-heading { flex: 0 0 auto; }
.chat-session-strip .chat-session { flex: 0 0 auto; }
.chat-session-strip > .empty { flex: 1 0 260px; }
.chat-new-chat { position: relative; flex: 0 0 auto; }
.chat-new-chat summary { list-style: none; display: inline-flex; align-items: center; gap: 5px; padding: 5px 10px; border: 1px dashed var(--accent-line); border-radius: 999px; color: var(--accent-text); font-size: 12px; cursor: pointer; }
.chat-new-chat summary::-webkit-details-marker { display: none; }
.chat-new-chat[open] summary { background: var(--accent-soft); }
.chat-new-menu { position: absolute; right: 0; top: calc(100% + 6px); z-index: 20; width: 250px; display: grid; gap: 2px; padding: 6px; background: var(--card-bg); border: 1px solid var(--line); border-radius: 10px; box-shadow: var(--shadow-soft); }
.chat-new-menu .chat-device { width: 100%; display: flex; gap: 7px; margin: 0; padding: 7px 8px; border: 0; border-radius: 8px; background: none; text-align: left; }
.chat-new-menu .chat-device:hover:not(:disabled) { background: var(--surface); }
.chat-new-menu .chat-nearby-empty { padding: 6px 8px; }
.chat-sessions { flex-wrap: nowrap; align-items: center; }
.chat-session-strip { padding-bottom: 1px; }
.chat-session-strip { flex-wrap: wrap; overflow: visible; }
.chat-session__open > span { min-width: 0; }
.chat-session__open strong { display: block; max-width: 190px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chat-head-actions { display: flex; align-items: center; gap: 6px; flex: 0 0 auto; margin-left: auto; }
.chat-peer-head { flex-wrap: wrap; row-gap: 6px; }
.chat-welcome-actions { display: flex; align-items: center; justify-content: center; flex-wrap: wrap; gap: 8px; }
.chat-new-chat--welcome summary { border: 1px solid var(--accent-solid); background: var(--accent-solid); color: var(--on-accent); border-radius: var(--radius); padding: 7px 13px; font-size: 13px; }
.chat-new-chat--welcome .chat-new-menu { left: 50%; right: auto; transform: translateX(-50%); }
.chat-session-strip { flex-wrap: wrap; align-content: flex-start; overflow: visible; overflow-y: auto; max-height: 84px; padding-right: 2px; scrollbar-width: thin; }
.chat-sessions > .chat-heading { flex: 0 0 auto; }
.chat-new-menu { max-height: min(55vh, 360px); overflow-y: auto; }
.chat-new-chat--welcome .chat-new-menu { position: fixed; left: 50%; top: 50%; right: auto; transform: translate(-50%, -50%); width: min(320px, calc(100vw - 32px)); max-height: min(60vh, 420px); z-index: 60; }
/* The old message card had its own outgoing background.  It sits on the row,
   not on the bubble, so once the bubble became rounded the row's square fill
   showed around it at every corner. */
.chat-message.outgoing { background: none; border: 0; border-radius: 0; padding: 0; }
/* ── Session bar: full-enough names, top-aligned actions, counted overflow ──
   The strip stays two rows tall so the bar's height does not jump as
   conversations accumulate.  A third row was hidden by `overflow: auto` with
   no visible affordance; the count and the 还有 N 个会话 control beside the
   new-chat button are that affordance now.  The bar's own children align to
   the first row rather than centre across both, so 发起新对话 no longer
   floats in the gap between two rows. */
.chat-sessions { align-items: flex-start; }
.chat-sessions > .chat-heading { margin-top: 5px; }
.chat-bar-actions { flex: 0 0 auto; display: flex; flex-direction: column; align-items: flex-end; gap: 4px; margin-top: 5px; }
.chat-session-strip { gap: 6px; max-height: 84px; overflow: hidden; scrollbar-width: thin; scrollbar-color: var(--line-strong) transparent; }
.chat-session-strip--expanded { max-height: min(46vh, 320px); overflow-y: auto; }
.chat-session-strip .chat-session { margin: 0; }
.chat-session__open strong { max-width: 320px; }
.chat-session-toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 9px;
  min-height: 0;
  border: 1px solid var(--line);
  border-radius: 999px;
  background: var(--surface);
  color: var(--muted);
  font-size: 11px;
  line-height: 1.4;
  cursor: pointer;
}
.chat-session-toggle:hover { color: var(--accent-text); border-color: var(--accent-line); }
</style>
