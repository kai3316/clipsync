"""Narrow regression checks for the mobile UI/UX polish pass."""

from __future__ import annotations

import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = ROOT / "internal" / "web" / "static" / "mobile.html"


def source() -> str:
    return PAGE.read_text(encoding="utf-8")


def function(name: str) -> str:
    text = source()
    start = text.index("function " + name + "(")
    end = text.index("\n  }", start) + len("\n  }")
    return text[start:end]


def test_modal_is_viewport_bounded_and_detail_nodes_are_wired():
    text = source()
    assert ".modal__box" not in text
    assert "max-height: calc(var(--app-height, 100dvh)" in text
    assert ".modal-mask { top: 0; bottom: auto; height: var(--app-height, 100dvh); }" in text
    for node in ("modalStatus", "modalStatusText", "modalDetailRetry"):
        assert "var " + node + " = document.getElementById('" + node + "');" in text
    detail = function("loadModalDetail")
    assert "var requestId = ++modalDetailRequestId;" in detail
    assert detail.count("requestId !== modalDetailRequestId") == 2
    assert "modalDetailRetry.addEventListener('click'" in text
    assert "T.histPreview" in function("setModalContent")
    assert "!modalContentComplete" in function("updateModalUtils")


def test_closed_dialogs_are_inert_and_open_focus_is_preserved():
    text = source()
    for dialog in ("modal", "rowSheet", "favEdit"):
        assert 'id="' + dialog + '"' in text
        start = text.index('id="' + dialog + '"')
        assert " inert>" in text[start:text.index(">", start) + 1]
    assert "modalEl.removeAttribute('inert');" in function("openModalEl")
    assert "modalEl.setAttribute('inert', '');" in function("closeModal")
    assert "rowSheetEl.removeAttribute('inert');" in function("openRowSheet")
    assert "rowSheetEl.setAttribute('inert', '');" in function("closeRowSheet")
    assert "favEditEl.removeAttribute('inert');" in function("favEditShow")
    assert "favEditEl.setAttribute('inert', '');" in function("favEditHide")
    assert "if (modalBox && modalBox.focus) modalBox.focus();" in function("openModalEl")


def test_tab_arrows_only_visit_visible_tabs():
    text = source()
    visible = function("visibleTabs")
    assert "tab.getClientRects().length > 0" in visible
    assert "tab.style.display !== 'none'" in visible
    keys = text[text.index("tab.addEventListener('keydown'"):text.index("/* ── Live polling")]
    assert "var visible = visibleTabs();" in keys
    assert "if (index < 0) return;" in keys
    for key in ("ArrowRight", "ArrowLeft", "Home", "End"):
        assert "event.key === '" + key + "'" in keys


def test_clear_history_filters_cancels_the_pending_query():
    render = function("renderHistory")
    clear = render[render.index("addEmptyAction(historyList, T.clearFilters"):]
    assert clear.index("clearTimeout(historySearchTimer)") < clear.index("historyQuery = '';")
    assert "historyKind = 'all';" in clear
    assert "historySort = 'newest';" in clear


def test_request_failures_are_visible_with_retries_and_unknown_settings_stay_unknown():
    text = source()
    inline = function("showInlineLoadError")
    assert "container.querySelector('[data-load-error]')" in inline
    assert "container.insertBefore(wrap, container.firstChild)" in inline
    for loader, container in (("loadHistory", "historyList"), ("loadFiles", "fileList"), ("loadTransfers", "transfersView")):
        body = function(loader)
        assert "if (silent) {" in body
        assert "showInlineLoadError(" + container in body
    assert "historyList.innerHTML = loadErrorHtml(err);" in function("loadHistory")
    assert "transfersView.innerHTML = loadErrorHtml(err);" in function("loadTransfers")
    assert "addEmptyAction(transfersView, T.retry," in function("loadTransfers")
    assert "var _lastSettingsObj = null;" in text
    assert "return _lastSettingsObj ? _lastSettingsObj.sync_enabled !== false : null;" in text
    assert "if (syncOn !== null) html +=" in function("renderSettings")
    assert "syncEnabledNow() === null" in function("toggleSync")
    assert "data-retry-settings" in function("renderSettings")
    assert ".catch(showSettingsError)" in function("loadSettings")


def test_chat_errors_keep_endpoint_provenance_and_never_look_pending_forever():
    text = source()
    assert "var chatLoadErrorSources = {};" in text
    assert "function chatSetLoadError(source, err)" in text
    assert "chatErrorHtml(['devices', 'sessions', 'phone'])" in function("renderChatList")
    assert "chatErrorHtml(['phone'])" in function("renderComputerConversation")
    assert "chatErrorHtml(['sessions', 'messages'])" in function("renderChatConversation")
    assert "chatLoadErrorSources.devices ? '' : T.loading" in function("renderChatList")
    assert "chatLoadErrorSources.phone ? '' : T.loading" in function("renderComputerConversation")
    assert "chatLoadErrorSources.messages ? '' : T.loading" in function("renderChatConversation")
    refresh = function("refreshChatLight")
    assert "chatSetLoadError('sessions', '');" in refresh
    assert "chatLoadError = '';" not in refresh
    load = function("loadChat")
    assert "return { ok: false, error:" in load
    assert "if (out[0].ok)" in load and "if (out[1].ok)" in load and "if (out[2].ok)" in load
    assert "chatSetLoadError('devices', out[0].ok ? '' : out[0].error);" in load
    assert "chatSetLoadError('sessions', out[1].ok ? '' : out[1].error);" in load
    assert "chatSetLoadError('phone', out[2].ok ? '' : out[2].error);" in load
    assert "var msgs = (d && d.messages) || [];" in refresh


def test_chat_async_responses_are_bound_to_the_open_conversation():
    text = source()
    assert "var chatGeneration = 0;" in text
    refresh = function("refreshChatLight")
    load = function("loadChat")
    for body in (refresh, load):
        assert "var generation = chatGeneration;" in body
        assert "var sessionId = chatOpenSession;" in body
        assert "generation === chatGeneration && sessionId === chatOpenSession" in body
        assert body.count("if (!current()) return;") >= 3
    # Marking the conversation read is a write: it goes through the
    # same-origin POST route, followed by a side-effect-free GET.
    assert "apiFetch('/api/phone-chat/read', { method: 'POST'" in load
    assert "getJson('/api/phone-chat/messages?after_id=0')" in load
    assert "mark_read=1" not in load
    assert load.index("apiFetch('/api/phone-chat/read'") < load.index(
        "getJson('/api/phone-chat/messages?after_id=0')"
    )
    assert "if (!current()) return;" in load
    opened = function("chatOpen")
    backed = function("chatBack")
    for body in (opened, backed):
        assert "chatGeneration += 1;" in body
        assert "chatLoading = false;" in body
    assert opened.index("chatLoading = false;") < opened.index("loadChat(false);")


def test_peer_rows_have_native_keyboard_actions_and_exit_only_on_success():
    text = source()
    assert "role=\"button\"" not in text and "role='button'" not in text
    assert 'class="chat-session__open" data-open-session=' in text
    assert 'aria-label="\' + esc(T.chatOpen' in text
    invite = function("chatInviteAction")
    assert invite.index("res.data.ok !== true") < invite.index("chatBack();")
    close = function("chatCloseSession")
    assert close.index("res.data.ok === true") < close.index("chatBack();")


def test_upload_validation_is_per_file_and_delete_errors_are_specific():
    text = source()
    handler = text[text.index("fileInput.addEventListener('change'"):text.index("uploadCancelBtn.addEventListener")]
    assert "files[i].size > MAX_UPLOAD_BYTES - 64 * 1024" in handler
    assert "else accepted.push(files[i]);" in handler
    assert "startUpload(accepted);" in handler
    assert "files.reduce" not in handler
    delete = function("deleteFile")
    assert "apiError(res.data, T.fileDeleteFail)" in delete
    assert "T.fileDeleteFail + ' · ' + failHint()" in delete
    assert "T.uploadFail" not in delete


def test_favorite_copy_button_has_a_real_bilingual_accessible_name():
    text = source()
    favorites = function("renderFavorites")
    assert "esc(T.copy + ': ' + title)" in favorites
    assert "T.favCopy +" not in favorites
    assert "copy: ZH ? '复制' : 'Copy'" in text


def test_send_preserves_raw_text_and_ignores_ime_composition():
    text = source()
    send = text[text.index("sendText.addEventListener('input'"):text.index("/* Tap to paste")]
    assert "sendText.removeAttribute('aria-invalid');" in send
    assert send.count("event.isComposing || event.keyCode === 229") == 1
    click = text[text.index("sendBtn.addEventListener('click'"):text.index("/* ── Files: upload")]
    assert "var raw = sendText.value;" in click
    assert "var text = raw.trim();" in click
    assert "body: JSON.stringify({ text: raw })" in click
    assert "if (res.status === 403)" in click and "notifyTokenExpired();" in click
    chat_key = text[text.index("chatView.addEventListener('keydown'"):text.index("// Typing reports")]
    assert "e.isComposing || e.keyCode === 229" in chat_key


def test_toast_and_install_lifecycle_preserve_unread_feedback():
    toast = function("showToast")
    assert "if (toastTimer && toastIsError) return;" in toast
    assert "clearTimeout(toastTimer);" in toast
    assert "toastEl.textContent = '';" in toast
    install = function("initInstallHint")
    assert "deferredInstall = pending;" in install
    assert install.count("showInstallBar(T.installAndroid);") >= 2
    assert "window.addEventListener('appinstalled'" in install


def test_redraws_preserve_focus_and_chat_selection_without_forcing_the_end():
    text = source()
    assert "function saveRenderedFocus(root)" in text
    assert "function restoreRenderedFocus(root, saved)" in text
    assert "target.setSelectionRange(saved.start, saved.end)" in function("restoreRenderedFocus")
    assert 'data-focus-key="active:' in text and 'data-focus-key="history:' in text
    assert 'el.setAttribute(\'data-focus-key\', String(f.name));' in text
    for renderer in ("renderChatConversation", "renderComputerConversation"):
        conversation = function(renderer)
        assert "saveRenderedFocus(chatView)" in conversation
        assert "restoreRenderedFocus(chatView, chatFocus)" in conversation
        assert "if (!chatFocus && !prevInput && input)" in conversation
        assert 'data-focus-key="chat-back"' in conversation
        assert 'data-focus-key="chat-input"' in conversation
        assert 'data-focus-key="chat-send"' in conversation
    messages = function("chatMsgHtml")
    assert "chat-resend:' + chatOpenSession" in messages
    assert "chat-copy:' + chatOpenSession" in messages
    assert "chat-file:' + chatOpenSession" in messages
    assert 'data-focus-key="chat-retry"' in function("chatErrorHtml")
    assert "modalReturnFocusState = saveRenderedFocus(historyList);" in text
    assert "restoreRenderedFocus(historyList, modalReturnFocusState)" in function("closeModal")
    assert "min-height: 44px" in text
    assert ".h-item__more, .search-field__clear, .install-bar__close { width: 44px; height: 44px; }" in text


def test_all_seven_tabs_fit_and_the_chat_conversation_fills_the_screen():
    """Phone layout regressions: clipped tabs, a floating composer and a stale title."""
    text = source()
    tabs = text[text.index(".tabs {"):text.index(".tab {")]
    assert "grid-template-columns: repeat(7, minmax(0, 1fr));" in tabs
    assert "overflow: visible;" in tabs
    assert "overflow-x: auto;" not in tabs
    assert "min-width: 76px;" not in text

    select = function("selectTab")
    assert "document.body.classList.toggle('chat-conv-open', name === 'chat' && !!chatOpenSession);" in select
    assert "document.title = (tabTitles[name] || T.title);" in select
    assert "document.getElementById('titleIcon')" in text
    assert "history: '\\uD83D\\uDCCB'" in select

    assert "document.body.classList.add('chat-conv-open');" in function("renderChatConversation")
    assert "document.body.classList.add('chat-conv-open');" in function("renderComputerConversation")
    assert "document.body.classList.remove('chat-conv-open');" in function("renderChatList")
    assert "body.chat-conv-open .content { overflow: hidden; display: flex; flex-direction: column;" in text
    assert "body.chat-conv-open .chat-conv__msgs { flex: 1 1 auto; min-height: 0; overflow-y: auto;" in text
    assert "body.chat-conv-open .chat-composer { flex: 0 0 auto; position: sticky; bottom: 0;" in text

    scroll = function("scrollChatToBottom")
    assert "chatView.querySelector('.chat-conv__msgs')" in scroll
    assert "chatSessions: ZH ? '附近会话' : 'Nearby sessions'," in text
    assert "chatEmptySessions: ZH ? '暂无附近会话' : 'No nearby sessions'," in text


# ── service worker: no token-bearing HTML in Cache Storage ────────────────

SW = ROOT / "internal" / "web" / "static" / "sw.js"


def test_service_worker_never_caches_token_bearing_html():
    """The HTML document has the auth token injected into its body and its URL.
    Caching it persisted a reusable credential across sessions and rotations,
    so navigations are network-only now; the cache version is bumped so old
    cache entries are purged on activate."""
    sw = SW.read_text(encoding="utf-8")
    assert "var CACHE = 'clipsync-shell-v3';" in sw
    assert "clipsync-shell-v2" not in sw.split("var CACHE")[0]

    nav_start = sw.index("if (request.mode === 'navigate')")
    nav_block = sw[nav_start:sw.index("// Static shell asset", nav_start)]
    assert "cache.put" not in nav_block
    assert "OFFLINE_PAGE" in nav_block
    # No token-bearing response is ever written by the navigation branch.
    assert "response.clone()" not in nav_block


def test_service_worker_offline_fallback_always_resolves_to_a_response():
    """The old `hit || caches.match(...) || caches.match('/')` chain resolved
    undefined when nothing was cached (respondWith then rejected).  Every
    fallback step now yields a Response, with a self-contained offline page as
    the last resort."""
    sw = SW.read_text(encoding="utf-8")
    assert "return hit || caches.match('/index.html') || caches.match('/');" not in sw
    assert "return hit || new Response(OFFLINE_PAGE, {" in sw
    assert "status: 503" in sw
    assert "Content-Type': 'text/html; charset=utf-8'" in sw
    # The offline page is inline and carries no credential or external asset.
    assert "var OFFLINE_PAGE = '<!doctype html>" in sw
    offline = sw[sw.index("var OFFLINE_PAGE"):sw.index("self.addEventListener('install'")]
    assert "token" not in offline.lower()
    assert "src=" not in offline and "href=" not in offline


def test_service_worker_caches_assets_under_token_less_keys():
    sw = SW.read_text(encoding="utf-8")
    shell_start = sw.index("if (isShellAsset(url.pathname))")
    shell_block = sw[shell_start:]
    assert "var assetKey = new Request(url.origin + url.pathname);" in shell_block
    assert "cache.put(assetKey, response.clone())" in shell_block
    assert "caches.match(assetKey)" in shell_block
    # Offline misses on an uncached asset still answer with a Response.
    assert "return hit || Response.error();" in shell_block
