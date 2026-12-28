#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod bridge;
#[cfg(windows)]
mod confine;
mod error;
mod i18n;
mod paste;
mod protocol;
mod tray;

use base64::Engine as _;
use bridge::Bridge;
use error::BridgeError;
use minisign_verify::{PublicKey, Signature};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;
use tauri::{Emitter, Manager, State, WebviewWindow, WindowEvent};
use tokio::sync::Mutex;
use tauri_plugin_autostart::ManagerExt;
use tauri_plugin_global_shortcut::{GlobalShortcutExt, Shortcut, ShortcutState};
use tauri_plugin_updater::UpdaterExt;

/// How many times the host brings a ready-then-dead sidecar back before it
/// stops trying and leaves the retry to the user. The wait before attempt `n`
/// is `n * SIDECAR_RESTART_BACKOFF`, so a sidecar that dies instantly cannot
/// be respawned in a tight loop.
const SIDECAR_RESTART_ATTEMPTS: u32 = 3;
const SIDECAR_RESTART_BACKOFF: Duration = Duration::from_secs(2);

/// How long the updater plugin may spend fetching the release manifest. The
/// plugin sets no timeout of its own, and this lookup sits behind a settings
/// card the user is watching with a spinner on it — the same ~8s the sidecar
/// puts on its own release lookup.
const UPDATE_LOOKUP_TIMEOUT: Duration = Duration::from_secs(8);

/// Attempts per update-download source before moving to the next one.
const UPDATE_DOWNLOAD_ATTEMPTS: usize = 3;
/// A single download attempt gets this long before it is retried.  The lookup
/// timeout above is deliberately tiny because it sits behind a spinner; an
/// installer is tens of megabytes, so it gets its own generous ceiling (and
/// the plugin's `Update::download` otherwise inherits none at all).
const UPDATE_DOWNLOAD_TIMEOUT: Duration = Duration::from_secs(600);
/// Where a release asset can be fetched when the manifest's mirror URL fails.
/// The manifest on the mirror points every asset at the mirror; the same file
/// exists on the GitHub release, and GitHub is the fallback when one Cloudflare
/// edge address (or one reset connection) takes the mirror out for a moment.
const UPDATE_GITHUB_RELEASE_BASE: &str = "https://github.com/kai3316/clipsync/releases/download";

/// The global hotkeys the OS has been asked for, and what each one does.
///
/// The bindings live in the sidecar's config — see ``DEFAULT_HOTKEYS`` there —
/// which is where every other setting is saved and restored from.  This is
/// only the map the host needs to turn a key press back into an action: the
/// plugin hands the handler a [`Shortcut`], and an action name is what the
/// window can actually act on.
#[derive(Default)]
struct Hotkeys {
    actions: std::sync::Mutex<HashMap<Shortcut, String>>,
}

/// Lock the hotkey map, recovering from a poisoned one.
///
/// The map is a name→action lookup no panic can leave half-written, and
/// `.unwrap()` here would turn one unrelated panic into shortcuts that never
/// work again (see `lock_or_recover` in bridge.rs for the same reasoning).
fn hotkey_map(state: &Hotkeys) -> std::sync::MutexGuard<'_, HashMap<Shortcut, String>> {
    state
        .actions
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

/// The application that had the focus when the quick-paste window opened.
///
/// Stored by the host, never read by the window: choosing a clip hides the
/// overlay, hands the focus back here, and only then injects the keystroke.
/// `None` when the platform cannot say who was in front (Wayland), in which
/// case hiding the overlay is expected to re-activate the previous application
/// on its own.
struct PasteOrigin(std::sync::Mutex<Option<paste::Foreground>>);

/// Whether the last overlay opening hid the main window, so cancelling with Esc
/// can put it back instead of leaving the user with nothing but the tray icon.
/// Set on every open, consumed by `quick_paste_close`; a close caused by the
/// focus leaving the overlay does not restore it (the user turned to another
/// application on purpose).
#[derive(Default)]
struct QuickPasteOpenedFromMain(std::sync::Mutex<bool>);

/// Whether the reader pinned the overlay open.
///
/// The overlay is a transient surface: the host hides it the moment it loses
/// focus (see `ensure_quick_paste_window`).  A pinned panel is the reader saying
/// "keep this here" -- usually to read a clip while working in another window --
/// so the focus-loss hide stands down until the pin is released or the panel is
/// closed and opened again.  Shared with the window's focus handler through an
/// `Arc` because that handler outlives the state lookup made when it was built.
#[derive(Default)]
struct QuickPastePinned(std::sync::Arc<std::sync::atomic::AtomicBool>);

/// Shared flags for the always-on-top transfer progress panel.
///
/// `wanted` is set by every transfer/chat-file event and cleared when the panel
/// hides itself; `loaded` is set once its page has finished loading.  The pair
/// is what lets the first event build the window hidden and show it only after
/// its page is painted, while later events show an already-loaded window
/// immediately — never the other way round, which either flashed an empty frame
/// or left a live transfer with nothing on screen.
#[derive(Default)]
pub(crate) struct TransferProgressState {
    wanted: std::sync::atomic::AtomicBool,
    loaded: std::sync::atomic::AtomicBool,
    /// Wall-clock ms of the last event that asked the panel to appear.  The
    /// page sends the time of the last activity it saw with its hide request;
    /// an event newer than that has already re-shown the panel, so the hide is
    /// refused rather than racing the show and leaving a live row in a hidden
    /// window.
    last_show_ms: std::sync::atomic::AtomicU64,
}

/// What the progress panel needs to know that `transfers.list` does not carry:
/// the latest chat-file progress/outcome and a folder being unpacked for a
/// paste.  Kept on the host because a sidecar event can arrive before the
/// window's page has loaded (or while it is hidden); without this buffer that
/// event would be emitted into nothing and the row would never appear.
#[derive(Default)]
pub(crate) struct TransferProgressFeed {
    chat: std::sync::Mutex<Option<Value>>,
    paste: std::sync::Mutex<Option<Value>>,
}

/// Take the recorded foreground application, leaving the slot empty for the
/// next open.
fn take_paste_origin(app: &tauri::AppHandle) -> Option<paste::Foreground> {
    app.try_state::<PasteOrigin>().and_then(|state| {
        state
            .0
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .take()
    })
}

/// Whether the window itself owns the key the shortcut was bound to.
///
/// The window's own chords take the same digits: `Ctrl+1`…`Ctrl+6` switch
/// pages while it has focus, and the default bindings are `Ctrl+1`…`Ctrl+9`
/// for "copy the Nth clip".  Both would fire on one press -- a page change and
/// a clipboard write -- so while the window is focused the shortcut stands
/// down and the key means what it has always meant there.  `paste_plain` is
/// covered by the same rule: inside the window `Ctrl+Shift+V` is the field's
/// own paste, and quietly replacing the clipboard under it would paste
/// yesterday's clip.
fn hotkey_owned_by_window(action: &str, window_focused: bool) -> bool {
    window_focused && action.starts_with("paste_")
}

/// The single sidecar this process owns.
enum Slot {
    /// Never launched, or cleared by the user's manual retry.
    Idle,
    Live(Arc<Bridge>),
    /// The last launch or relaunch failed. Cached deliberately: a sidecar that
    /// cannot start must not be respawned by every command that arrives, so a
    /// fresh attempt takes either a manual retry or a new app run.
    Failed(BridgeError),
}

struct Host {
    bridge: Arc<Mutex<Slot>>,
    app: tauri::AppHandle,
    settings_update: Mutex<()>,
}

impl Host {
    async fn bridge(&self) -> Result<Arc<Bridge>, BridgeError> {
        let mut slot = self.bridge.lock().await;
        match &*slot {
            // A bridge `stop()` has finished with is over, and nothing inside
            // the process brings it back: every later call fails on the
            // `stopping` flag, and `supervise` deliberately leaves a stopping
            // bridge alone because a quit, a restart and a factory reset all
            // stop one on purpose.  An update whose installer then failed to
            // launch therefore used to leave a running app answering every
            // command with "unavailable" until it was quit and reopened.
            //
            // Replacing it here means no later path has to remember to.  The
            // check is `is_stopped`, not `is_stopping`: a stop still in flight
            // still owns the data directory, and starting beside it is exactly
            // the collision `stop()` exists to avoid.
            Slot::Live(bridge) if bridge.is_stopped() => {}
            Slot::Live(bridge) => return Ok(bridge.clone()),
            Slot::Failed(error) => return Err(error.clone()),
            Slot::Idle => {}
        }
        // The lock spans the launch so concurrent commands join one sidecar and
        // a failure is recorded once. `Bridge::start` only spawns; readiness is
        // awaited per call, so this never blocks on the sidecar coming up.
        match Bridge::start(self.app.clone()).await {
            Ok(bridge) => {
                *slot = Slot::Live(bridge.clone());
                drop(slot);
                supervise(self.bridge.clone(), self.app.clone(), bridge.clone());
                Ok(bridge)
            }
            Err(error) => {
                *slot = Slot::Failed(error.clone());
                Err(error)
            }
        }
    }

    /// Drop the cached failure and start over, for the user's manual retry.
    ///
    /// A retry while a bridge is already live has to stop the old one first:
    /// clearing the slot alone loses the only handle to that process, and the
    /// replacement launch then shares the data directory with a sidecar nobody
    /// can reach to stop.
    async fn restart_bridge(&self) -> Result<(), BridgeError> {
        let previous = {
            let mut slot = self.bridge.lock().await;
            std::mem::replace(&mut *slot, Slot::Idle)
        };
        if let Slot::Live(bridge) = previous {
            bridge.stop().await;
        }
        self.bridge().await.map(|_| ())
    }

    /// Stop whatever bridge is live, ignoring a cached failure. Exit only.
    async fn stop_bridge(&self) {
        let bridge = {
            let slot = self.bridge.lock().await;
            match &*slot {
                Slot::Live(bridge) => Some(bridge.clone()),
                _ => None,
            }
        };
        if let Some(bridge) = bridge {
            bridge.stop().await;
        }
    }
}

/// Bring the sidecar back after an update that stopped it and then failed.
///
/// Every Windows update route stops the sidecar first — the installer cannot
/// overwrite files a live process holds open — and `Bridge::stop` is one-way:
/// it marks the bridge stopping, which makes every later call fail
/// (`bridge.rs`), and `supervise` deliberately does not relaunch a bridge that
/// is stopping, because a quit, a restart and a factory reset all stop one on
/// purpose.  So an update whose installer never launched left a running app
/// that answered every command with "unavailable", with nothing in the process
/// able to bring the sidecar back: the failure was only ever cleared by
/// quitting the app and starting it again.
///
/// Recovering here is what makes a failed update cost the retry the card
/// already offers, rather than a restart of the whole application.
async fn recover_after_failed_update(app: &tauri::AppHandle) {
    let host = app.state::<Host>();
    if let Err(error) = host.restart_bridge().await {
        // Nothing to draw this on: the update card is the one on screen and it
        // is already showing its own failure.  The window's next command
        // reports the sidecar as unavailable with a retry of its own.
        eprintln!(
            "sidecar did not come back after a failed update: {}",
            error.code
        );
    }
}

fn emit_sidecar_state(app: &tauri::AppHandle, state: Value) {
    use tauri::Emitter;
    let _ = app.emit_to("main", "sidecar:state", state.clone());
    // The overlay outlives each opening and may be pinned while the sidecar is
    // restarted; give it the same state channel as the main window so it can
    // keep its list fresh without relying on `resync` (which only fills an
    // event-journal gap and is not sent on an ordinary restart).
    let _ = app.emit_to("quick-paste", "sidecar:state", state);
}

/// The wait before relaunch attempt `attempt` (1-based). The wait grows with
/// each attempt so a sidecar that dies the instant it starts cannot be
/// respawned in a tight loop.
fn restart_delay(attempt: u32) -> Duration {
    SIDECAR_RESTART_BACKOFF * attempt
}

/// Watch a live bridge and bring it back if it dies on its own.
///
/// Only a sidecar that *became ready* and then died is relaunched. A bridge
/// that never reports ready failed to launch — a missing binary, a Python that
/// is not installed — and relaunching that would fail the same way, so the
/// cached error stands, exactly as it did before supervision existed.
fn supervise(slot: Arc<Mutex<Slot>>, app: tauri::AppHandle, bridge: Arc<Bridge>) {
    tauri::async_runtime::spawn(async move {
        if bridge.wait_ready().await.is_err() {
            return;
        }
        let error = bridge.wait_failure().await;
        // Quit, restart and factory reset all stop the bridge on purpose.
        if bridge.is_stopping() {
            return;
        }
        relaunch(slot, app, bridge, error).await;
    });
}

async fn relaunch(
    slot: Arc<Mutex<Slot>>,
    app: tauri::AppHandle,
    dead: Arc<Bridge>,
    first: BridgeError,
) {
    let mut last = first;
    for attempt in 1..=SIDECAR_RESTART_ATTEMPTS {
        emit_sidecar_state(
            &app,
            json!({"state": "restarting", "attempt": attempt, "error": last.code}),
        );
        tokio::time::sleep(restart_delay(attempt)).await;
        // The lock spans the launch, so a command asking for the bridge during
        // an attempt either waits for this one or takes the next.
        let mut guard = slot.lock().await;
        // A manual retry may have installed a different bridge while this one
        // waited. Its own supervisor is already armed, so this one stands down.
        if let Slot::Live(bridge) = &*guard {
            if !Arc::ptr_eq(bridge, &dead) {
                return;
            }
        }
        match Bridge::start(app.clone()).await {
            Ok(bridge) => {
                *guard = Slot::Live(bridge.clone());
                drop(guard);
                emit_sidecar_state(&app, json!({"state": "ready", "attempt": attempt}));
                supervise(slot, app, bridge);
                return;
            }
            Err(error) => {
                last = error;
                *guard = Slot::Failed(last.clone());
            }
        }
    }
    // Out of attempts: leave the failure cached and let the window offer a
    // manual retry instead of hammering a sidecar that will not start.
    emit_sidecar_state(&app, json!({"state": "failed", "error": last.code}));
}

fn authorize(window: &WebviewWindow) -> Result<(), BridgeError> {
    if window.label() != "main" {
        return Err(BridgeError::new(
            "PERMISSION_DENIED",
            "Command is restricted to the main window",
        ));
    }
    Ok(())
}

/// Whether the caller is the quick-paste overlay.
///
/// The overlay gets a command family of its own rather than a broader
/// `authorize`: it may search history and paste one row, and nothing else, so
/// the capability file and this check agree instead of the overlay inheriting
/// the main window's full surface.
fn authorize_quick_paste(window: &WebviewWindow) -> Result<(), BridgeError> {
    if window.label() != "quick-paste" {
        return Err(BridgeError::new(
            "PERMISSION_DENIED",
            "Command is restricted to the quick-paste window",
        ));
    }
    Ok(())
}

#[tauri::command]
async fn get_app_status(
    window: WebviewWindow,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("app.status", json!({})).await
}

#[tauri::command]
async fn companion_status(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("companion.status", json!({})).await
}

#[tauri::command]
async fn configure_companion(window: WebviewWindow, host: State<'_, Host>, enabled: bool, port: u16, rotate_token: bool, clear_token: bool) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if port == 0 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid companion port"));
    }
    host.bridge().await?.call("companion.configure", json!({
        "enabled": enabled, "port": port, "rotate_token": rotate_token,
        "clear_token": clear_token,
    })).await
}

#[tauri::command]
async fn companion_remote_status(
    window: WebviewWindow,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("companion.remote_status", json!({})).await
}

#[tauri::command]
async fn companion_remote_configure(
    window: WebviewWindow,
    host: State<'_, Host>,
    enabled: Option<bool>,
    brokers: Option<Vec<String>>,
    rotate_token: Option<bool>,
    clear_token: Option<bool>,
    page_url: Option<String>,
    mode: Option<String>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    let mut params = serde_json::Map::new();
    if let Some(value) = enabled {
        params.insert("enabled".into(), json!(value));
    }
    if let Some(value) = brokers {
        params.insert("brokers".into(), json!(value));
    }
    if let Some(value) = rotate_token {
        params.insert("rotate_token".into(), json!(value));
    }
    if let Some(value) = clear_token {
        params.insert("clear_token".into(), json!(value));
    }
    if let Some(value) = page_url {
        params.insert("page_url".into(), json!(value));
    }
    if let Some(value) = mode {
        params.insert("mode".into(), json!(value));
    }
    host.bridge()
        .await?
        .call("companion.remote_configure", Value::Object(params))
        .await
}

#[tauri::command]
async fn companion_remote_qr(
    window: WebviewWindow,
    host: State<'_, Host>,
    page_url: Option<String>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    let mut params = serde_json::Map::new();
    if let Some(value) = page_url {
        params.insert("page_url".into(), json!(value));
    }
    host.bridge()
        .await?
        .call("companion.remote_qr", Value::Object(params))
        .await
}

#[tauri::command]
async fn phone_chat_list(
    window: WebviewWindow,
    host: State<'_, Host>,
    after_id: Option<u64>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    let mut params = serde_json::Map::new();
    if let Some(value) = after_id {
        params.insert("after_id".into(), json!(value));
    }
    host.bridge()
        .await?
        .call("phone_chat.list", Value::Object(params))
        .await
}

#[tauri::command]
async fn phone_chat_send(
    window: WebviewWindow,
    host: State<'_, Host>,
    text: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge()
        .await?
        .call("phone_chat.send", json!({ "text": text }))
        .await
}

#[tauri::command]
async fn phone_chat_read(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("phone_chat.read", json!({})).await
}

#[tauri::command]
async fn list_devices(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("devices.list", json!({})).await
}

/// The refresh button: asks the LAN who is here before answering, so the list
/// the window reads next is one that was just asked for rather than whatever
/// the last background round left behind.
#[tauri::command]
async fn scan_devices(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("devices.scan", json!({})).await
}

#[tauri::command]
async fn get_settings(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("settings.get", json!({})).await
}

/// Hand the OS the window's global hotkeys, replacing whatever was registered
/// before.
///
/// *bindings* maps an action name to an accelerator, the way the sidecar's
/// ``DEFAULT_HOTKEYS`` does — `{"paste_1": "Ctrl+1"}`.  A binding the OS
/// refuses, or one that cannot be parsed, is skipped and named in the result
/// rather than failing the call: registering seven of twelve silently and
/// leaving the user to find out which is worse than a list of the five that
/// did not take.  An empty map with *enabled* set clears everything.
#[tauri::command]
fn set_hotkeys(
    window: WebviewWindow,
    enabled: bool,
    bindings: HashMap<String, String>,
) -> Result<Vec<String>, BridgeError> {
    authorize(&window)?;
    let app = window.app_handle().clone();
    let manager = app.global_shortcut();
    manager
        .unregister_all()
        .map_err(|error| BridgeError::new("HOTKEY_ERROR", &error.to_string()))?;
    let state = app.state::<Hotkeys>();
    hotkey_map(&state).clear();
    if !enabled {
        return Ok(Vec::new());
    }
    let mut refused = Vec::new();
    let mut map = hotkey_map(&state);
    for (action, binding) in bindings {
        let Ok(shortcut) = Shortcut::try_from(binding.as_str()) else {
            refused.push(action);
            continue;
        };
        match manager.register(shortcut) {
            Ok(()) => {
                map.insert(shortcut, action);
            }
            Err(error) => {
                // Almost always another application owning the combination,
                // which is the one case the user can do something about.
                eprintln!("hotkey {} ({}) refused: {}", action, binding, error);
                refused.push(action);
            }
        }
    }
    Ok(refused)
}

#[tauri::command]
async fn update_settings(
    window: WebviewWindow,
    host: State<'_, Host>,
    values: Value,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    let object = values.as_object().ok_or_else(|| {
        BridgeError::new("VALIDATION_ERROR", "Settings must be an object")
    })?;
    // The settings form submits every control it shows in one call; the cap is
    // a sanity bound on that payload, not a field list (the sidecar validates
    // names and values).
    if object.len() > 64 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Too many settings"));
    }
    // Keep the preference snapshot and any rollback in the same transaction.
    let _settings_guard = host.settings_update.lock().await;
    let previous_autostart = if values.get("auto_start").is_some() {
        Some(saved_autostart(&host.bridge().await?.call("settings.get", json!({})).await?)?)
    } else {
        None
    };
    let result = host.bridge().await?.call("settings.update", values.clone()).await?;
    if let Some(auto_start) = values.get("auto_start").and_then(Value::as_bool) {
        if let Err(error) = configure_autostart(&host.app, auto_start) {
            let rollback = json!({"auto_start": previous_autostart});
            if host.bridge().await?.call("settings.update", rollback).await.is_err() {
                return Err(BridgeError::new("AUTOSTART_ROLLBACK_FAILED",
                    "Auto-start failed and the previous preference could not be restored"));
            }
            return Err(error);
        }
    }
    Ok(result)
}

fn saved_autostart(settings: &Value) -> Result<bool, BridgeError> {
    settings.get("settings").and_then(|value| value.get("auto_start"))
        .and_then(Value::as_bool)
        .ok_or_else(|| BridgeError::new("AUTOSTART_FAILED", "Could not read previous auto-start preference"))
}

fn configure_autostart(app: &tauri::AppHandle, enabled: bool) -> Result<(), BridgeError> {
    if enabled && cfg!(debug_assertions) {
        return Err(BridgeError::new("AUTOSTART_UNAVAILABLE",
            "Auto-start requires an installed release build"));
    }
    #[cfg(target_os = "windows")]
    if !enabled && !windows_autostart_entry_exists()? {
        return Ok(());
    }
    let manager = app.autolaunch();
    let result = if enabled { manager.enable() } else { manager.disable() };
    result.map_err(|_| BridgeError::new("AUTOSTART_FAILED", "Could not update auto-start"))
}

#[cfg(target_os = "windows")]
fn windows_autostart_entry_exists() -> Result<bool, BridgeError> {
    use winreg::{enums::HKEY_CURRENT_USER, RegKey};
    let result = RegKey::predef(HKEY_CURRENT_USER)
        .open_subkey(r"Software\Microsoft\Windows\CurrentVersion\Run")
        .and_then(|key| key.get_raw_value("ClipSync"));
    autostart_entry_exists(result)
}

// Only the Windows path above calls this, so the dead-code lint is correct
// about every other target -- but the mapping it holds is platform-independent,
// and the case worth guarding is a permission failure being read as "not
// registered", which would silently drop a user's auto-start setting.  That is
// worth testing wherever it compiles, so this is annotated rather than cfg'd
// out of the non-Windows builds, which would take the test with it.
#[cfg_attr(not(target_os = "windows"), allow(dead_code))]
fn autostart_entry_exists<T>(result: std::io::Result<T>) -> Result<bool, BridgeError> {
    match result {
        Ok(_) => Ok(true),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(false),
        Err(_) => Err(BridgeError::new("AUTOSTART_FAILED", "Could not inspect auto-start entry")),
    }
}

#[tauri::command]
async fn autostart_status(window: WebviewWindow, app: tauri::AppHandle) -> Result<bool, BridgeError> {
    authorize(&window)?;
    app.autolaunch().is_enabled()
        .map_err(|_| BridgeError::new("AUTOSTART_FAILED", "Could not query auto-start"))
}

/// The macOS privacy panes the diagnostics card can point at.
///
/// macOS 27 Golden Gate renamed the Accessibility pane to "Device Control and
/// Data Access"; the settings URL is kept in one place so the card and the
/// sidecar's repair action cannot disagree about it.
const MACOS_ACCESSIBILITY_PANE: &str =
    "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility";
const MACOS_FULL_DISK_ACCESS_PANE: &str =
    "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles";

/// Probe Full Disk Access without reading the protected database.
///
/// macOS exposes no "is Full Disk Access granted" API.  Opening the user's TCC
/// database is the standard probe: it is unreadable without that grant, and
/// opening the handle without reading a byte is enough to distinguish granted
/// from denied.  Anything unexpected (missing file, moved database in a future
/// macOS) is reported as unknown rather than as a denial.
#[cfg(target_os = "macos")]
fn macos_full_disk_access_status() -> &'static str {
    let Ok(home) = std::env::var("HOME") else {
        return "unknown";
    };
    let path = std::path::Path::new(&home)
        .join("Library/Application Support/com.apple.TCC/TCC.db");
    match std::fs::File::open(path) {
        Ok(_) => "granted",
        Err(error) if error.kind() == std::io::ErrorKind::PermissionDenied => "denied",
        Err(_) => "unknown",
    }
}

#[cfg(not(target_os = "macos"))]
fn macos_full_disk_access_status() -> &'static str {
    "unknown"
}

/// What macOS currently thinks about this exact build's privacy grants.
///
/// A pure read: opening diagnostics must never show an authorization prompt.
/// `os_major` lets the window choose the pane name macOS 27 renamed.
///
/// Off the main thread twice over.  A synchronous Tauri command runs on the
/// main thread, and an async one still runs its body on an async worker: all
/// three probes here are synchronous OS calls (a cached `sw_vers` spawn, an
/// AX API call and a file open), so they go to the blocking pool.  The invoke
/// contract is unchanged -- the WebView already awaits every command.
#[tauri::command]
async fn macos_permission_status() -> Value {
    let (os_major, granted, full_disk) = tauri::async_runtime::spawn_blocking(|| {
        (
            paste::macos_major_version(),
            paste::accessibility_granted(),
            macos_full_disk_access_status(),
        )
    })
    .await
    .unwrap_or((0, false, "unknown"));
    json!({
        "supported": cfg!(target_os = "macos"),
        "os_major": os_major,
        "accessibility": {
            "granted": granted,
            "pane": MACOS_ACCESSIBILITY_PANE,
        },
        "full_disk_access": {
            "status": full_disk,
            "pane": MACOS_FULL_DISK_ACCESS_PANE,
        },
    })
}

#[tauri::command]
async fn translate_text(window: WebviewWindow, host: State<'_, Host>, text: String, target_lang: Option<String>, source_lang: Option<String>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if text.trim().is_empty() || text.chars().count() > 5000 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid text"));
    }
    host.bridge().await?.call("translate.text", json!({"text": text, "target_lang": target_lang.unwrap_or_else(|| "en".into()), "source_lang": source_lang.unwrap_or_else(|| "auto".into())})).await
}

#[tauri::command]
async fn ai_profiles(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("ai.profiles", json!({})).await
}

#[tauri::command]
async fn update_ai_profiles(window: WebviewWindow, host: State<'_, Host>, tools: Vec<String>, custom_paths: Vec<String>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("ai.profiles.update", json!({"tools": tools, "custom_paths": custom_paths})).await
}

#[tauri::command]
async fn ai_inventory(window: WebviewWindow, host: State<'_, Host>, refresh: bool, peer_id: String) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if peer_id.chars().count() > 128 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid peer id"));
    }
    host.bridge().await?.call("ai.inventory", json!({"refresh": refresh, "peer_id": peer_id})).await
}

#[tauri::command]
async fn ai_preview(window: WebviewWindow, host: State<'_, Host>, peer_id: String, tool: String, root: String, rel_path: String) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if peer_id.is_empty() || tool.is_empty() || rel_path.is_empty() || root.chars().count() > 256 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid AI config item"));
    }
    host.bridge().await?.call("ai.preview", json!({"peer_id": peer_id, "tool": tool, "root": root, "rel_path": rel_path})).await
}

#[tauri::command]
async fn ai_pull(window: WebviewWindow, host: State<'_, Host>, peer_id: String, items: Vec<Value>, mode: String, batch_id: String) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if peer_id.is_empty() || items.is_empty() || items.len() > 100
        || !matches!(mode.as_str(), "copy" | "overwrite" | "append")
        || batch_id.chars().count() > 128
    {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid AI pull request"));
    }
    host.bridge().await?.call("ai.pull", json!({"peer_id": peer_id, "items": items, "mode": mode, "batch_id": batch_id})).await
}

#[tauri::command]
async fn ai_local(window: WebviewWindow, host: State<'_, Host>, action: String, tool: String, root: String, rel_path: String, content: Option<String>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    let params = ai_local_params(&action, tool, root, rel_path, content)?;
    host.bridge().await?.call(&format!("ai.local.{}", action), params).await
}

fn ai_local_params(action: &str, tool: String, root: String, rel_path: String, content: Option<String>) -> Result<Value, BridgeError> {
    if !matches!(action, "listing" | "read" | "save" | "trash" | "open") {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid AI config action"));
    }
    if action == "listing" {
        return Ok(json!({}));
    }
    if tool.is_empty() || tool.chars().count() > 128
        || rel_path.is_empty() || rel_path.chars().count() > 4096
        || root.chars().count() > 256
        || (action == "save" && content.is_none())
        || (action != "save" && content.is_some())
        || content.as_ref().is_some_and(|text| text.len() > 262144 || text.contains('\0'))
    {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid AI config parameters"));
    }
    let mut params = json!({"tool": tool, "root": root, "rel_path": rel_path});
    if let Some(content) = content {
        params["content"] = Value::String(content);
    }
    Ok(params)
}

#[tauri::command]
async fn list_transfers(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    // The quick-paste overlay reads the live transfers while it fetches a
    // remote file for a paste; it starts that fetch itself (see
    // `prepare_paste_entry`), so it may read the progress of its own transfer.
    authorize_main_or_quick_paste(&window)?;
    host.bridge().await?.call("transfers.list", json!({})).await
}

#[tauri::command]
async fn send_files(
    window: WebviewWindow,
    host: State<'_, Host>,
    paths: Vec<String>,
    device_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    // One picked file is still a list of one: the picker is multi-select, and
    // the sidecar archives several picks into a single transfer.  The bounds
    // mirror the sidecar's own so a frame it would reject never leaves here.
    if paths.is_empty() || paths.len() > 64 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid file paths"));
    }
    if paths
        .iter()
        .any(|path| path.is_empty() || path.chars().count() > 4096)
    {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid file path"));
    }
    // An empty target is the all-peers broadcast; whether a named one is
    // actually connected is the runtime's call, not this layer's.
    if device_id.chars().count() > 128 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid identifier"));
    }
    host.bridge()
        .await?
        .call(
            "transfers.send",
            json!({"paths": paths, "device_id": device_id}),
        )
        .await
}

/// The strings for the locale the native surfaces are showing.
fn native_strings(window: &WebviewWindow) -> &'static i18n::Strings {
    window
        .app_handle()
        .state::<i18n::CurrentLocale>()
        .strings()
}

#[tauri::command]
async fn choose_file(window: WebviewWindow, kind: Option<String>) -> Result<Option<String>, BridgeError> {
    authorize(&window)?;
    let strings = native_strings(&window);
    let dialog = rfd::FileDialog::new();
    let dialog = match kind.as_deref() {
        Some("history") => dialog.add_filter(strings.filter_history, &["json", "csv"]),
        Some("backup") => dialog.add_filter(strings.filter_backup, &["zip", "csbak"]),
        // Only this project's own JSON: the importer reads that shape and
        // refuses everything else, so offering .md here would be an open door
        // onto a refusal.
        Some("favorites") => dialog.add_filter(strings.filter_favorites, &["json"]),
        _ => dialog,
    };
    Ok(dialog.pick_file().map(|path| path.to_string_lossy().into_owned()))
}

/// Pick several files to send at once, the way the legacy picker did.
///
/// The legacy 发送文件 button opened a multi-select dialog and zipped whatever
/// came back into one archive; this answers the same question with the same
/// multiplicity, and cancelling is an empty list rather than an error.
#[tauri::command]
async fn choose_files(window: WebviewWindow) -> Result<Vec<String>, BridgeError> {
    authorize(&window)?;
    Ok(rfd::FileDialog::new()
        .pick_files()
        .map(|paths| {
            paths
                .into_iter()
                .map(|path| path.to_string_lossy().into_owned())
                .collect()
        })
        .unwrap_or_default())
}

/// Pick a folder to send, the way `choose_file` picks a file.
///
/// A folder is sent as one archive, so what the sidecar needs from here is the
/// path and nothing else — the archiving happens on the sidecar's side, where
/// the transfer machinery already lives.
#[tauri::command]
async fn choose_folder(window: WebviewWindow) -> Result<Option<String>, BridgeError> {
    authorize(&window)?;
    Ok(rfd::FileDialog::new()
        .pick_folder()
        .map(|path| path.to_string_lossy().into_owned()))
}

fn validate_transfer_action(action: &str, transfer_id: &str) -> Result<(), BridgeError> {
    if !matches!(
        action,
        "cancel" | "pause" | "resume" | "accept" | "reject" | "delete" | "retry"
            | "open" | "reveal"
    ) || transfer_id.is_empty()
        || transfer_id.chars().count() > 128
    {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid transfer action"));
    }
    Ok(())
}

#[tauri::command]
async fn transfer_action(
    window: WebviewWindow,
    host: State<'_, Host>,
    action: String,
    transfer_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_transfer_action(&action, &transfer_id)?;
    host.bridge()
        .await?
        .call("transfers.action", json!({"action": action, "transfer_id": transfer_id}))
        .await
}

/// Ask a paired device for the files behind one of its history entries.
///
/// The 下载 button on a row whose file lives on another machine.  What travels
/// is the entry id: the peer resolves the paths against its own history, which
/// is what keeps a request to files that peer published rather than to whatever
/// path the caller could name.  The bounds mirror the sidecar's own so a frame
/// it would reject never leaves here.
#[tauri::command]
async fn request_entry_files(
    window: WebviewWindow,
    host: State<'_, Host>,
    entry_id: String,
    device_id: Option<String>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if entry_id.is_empty() || entry_id.chars().count() > 128 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid entry id"));
    }
    let device_id = device_id.unwrap_or_default();
    if device_id.chars().count() > 128 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid identifier"));
    }
    host.bridge()
        .await?
        .call(
            "transfers.request_entry_files",
            json!({"entry_id": entry_id, "device_id": device_id}),
        )
        .await
}

/// Cancel every active transfer in one call.
///
/// The sidecar reads the live list itself, so a transfer that arrived since the
/// window last refreshed is cancelled too rather than left running behind a
/// "cancel all" the user has already confirmed. It takes no id, so there is
/// nothing here to validate.
#[tauri::command]
async fn cancel_all_transfers(
    window: WebviewWindow,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("transfers.cancel_all", json!({})).await
}

/// Delete every finished transfer's record.
///
/// Records only: a running transfer is not a record, so nothing in flight is
/// disturbed. The sidecar counts what it deleted and this returns that count —
/// the page reports what happened, not the length of the list it last read,
/// which a transfer finishing since then would have made wrong.
#[tauri::command]
async fn clear_transfer_history(
    window: WebviewWindow,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("transfers.clear_history", json!({})).await
}

#[tauri::command]
async fn start_speed_test(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("transfers.speed_test", json!({})).await
}

#[tauri::command]
async fn send_chat_file(window: WebviewWindow, host: State<'_, Host>, session_id: String, path: String) -> Result<Value, BridgeError> {
    validate_id(&session_id)?;
    chat_call(window, host, "chat.file", json!({"action":"send","session_id":session_id,"path":path,"transfer_id":""})).await
}

#[tauri::command]
async fn chat_file_action(window: WebviewWindow, host: State<'_, Host>, action: String, session_id: String, transfer_id: String) -> Result<Value, BridgeError> {
    validate_id(&session_id)?;
    if !matches!(action.as_str(), "cancel") {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid chat file action"));
    }
    chat_call(window, host, "chat.file", json!({"action":action,"session_id":session_id,"transfer_id":transfer_id,"path":""})).await
}

#[tauri::command]
async fn list_backups(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("backups.list", json!({})).await
}
#[tauri::command]
async fn create_backup(
    window: WebviewWindow,
    host: State<'_, Host>,
    password: Option<String>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    let password = password.unwrap_or_default();
    if password.chars().count() > 1024 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid backup password"));
    }
    host.bridge()
        .await?
        .call("backups.create", json!({"password": password}))
        .await
}
#[tauri::command]
async fn restore_backup(
    window: WebviewWindow,
    host: State<'_, Host>,
    path: String,
    password: Option<String>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if path.is_empty() || path.chars().count() > 4096 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid backup path"));
    }
    let password = password.unwrap_or_default();
    if password.chars().count() > 1024 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid backup password"));
    }
    host.bridge()
        .await?
        .call("backups.restore", json!({"path": path, "password": password}))
        .await
}

#[tauri::command]
async fn choose_save_file(
    window: WebviewWindow,
    format: String,
) -> Result<Option<String>, BridgeError> {
    authorize(&window)?;
    let extension = match format.as_str() {
        "json" => "json",
        "csv" => "csv",
        "markdown" => "md",
        _ => {
            return Err(BridgeError::new(
                "VALIDATION_ERROR",
                "Invalid export format",
            ))
        }
    };
    let strings = native_strings(&window);
    // A default name in Downloads is the one place a reader would have looked
    // anyway, so the dialog opens on a usable file instead of an empty box; the
    // chosen path is what the sidecar then writes, rather than a second guess.
    Ok(rfd::FileDialog::new()
        .add_filter(strings.filter_history, &[extension])
        .set_file_name(format!("clipsync-history.{extension}"))
        .save_file()
        .map(|path| path.to_string_lossy().into_owned()))
}

#[tauri::command]
async fn export_history(
    window: WebviewWindow,
    host: State<'_, Host>,
    format: String,
    path: Option<String>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if !matches!(format.as_str(), "json" | "csv" | "markdown") {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid export format"));
    }
    if let Some(path) = path.as_deref() {
        if path.is_empty() || path.chars().count() > 4096 {
            return Err(BridgeError::new("VALIDATION_ERROR", "Invalid export path"));
        }
    }
    host.bridge()
        .await?
        .call("history.export", json!({"format": format, "path": path}))
        .await
}
#[tauri::command]
async fn import_history(window: WebviewWindow, host: State<'_, Host>, path: String) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if path.is_empty() || path.chars().count() > 4096 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid import path"));
    }
    host.bridge().await?.call("history.import", json!({"path": path})).await
}

async fn chat_call(
    window: WebviewWindow,
    host: State<'_, Host>,
    method: &str,
    params: Value,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call(method, params).await
}

#[tauri::command]
async fn list_chat_devices(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    chat_call(window, host, "chat.devices", json!({})).await
}
#[tauri::command]
async fn list_chat_sessions(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    chat_call(window, host, "chat.sessions", json!({})).await
}

#[tauri::command]
async fn set_chat_muted(window: WebviewWindow, host: State<'_, Host>, peer_id: String, muted: bool) -> Result<Value, BridgeError> {
    validate_id(&peer_id)?;
    chat_call(window, host, "chat.mute", json!({"peer_id": peer_id, "muted": muted})).await
}
/// Whether this machine sends what it copies to that device.
///
/// Named `set_device_sync` rather than `set_sync_enabled`, which already exists
/// on the host and means the machine-wide switch: one device's share of the
/// clipboard is a different question from whether sync runs at all.
#[tauri::command]
async fn set_device_sync(window: WebviewWindow, host: State<'_, Host>, peer_id: String, enabled: bool) -> Result<Value, BridgeError> {
    validate_id(&peer_id)?;
    chat_call(window, host, "devices.set_sync", json!({"peer_id": peer_id, "enabled": enabled})).await
}
#[tauri::command]
async fn set_device_receive_sync(window: WebviewWindow, host: State<'_, Host>, peer_id: String, enabled: bool) -> Result<Value, BridgeError> {
    validate_id(&peer_id)?;
    chat_call(window, host, "devices.set_receive_sync", json!({"peer_id": peer_id, "enabled": enabled})).await
}

/// The conversation's newest `limit` entries, or all of them when it is 0.
///
/// The window reads the conversation it has open once every second and a half,
/// and the page is what keeps that poll from carrying the whole transcript back
/// every time.  It is a ceiling a caller asks for, never a change to what a
/// conversation holds.
#[tauri::command]
async fn list_chat_messages(window: WebviewWindow, host: State<'_, Host>, session_id: String, limit: u32) -> Result<Value, BridgeError> {
    validate_id(&session_id)?;
    chat_call(window, host, "chat.messages", json!({"session_id": session_id, "limit": limit})).await
}

#[tauri::command]
async fn open_chat_file(window: WebviewWindow, host: State<'_, Host>, session_id: String, transfer_id: String) -> Result<Value, BridgeError> {
    validate_id(&session_id)?;
    validate_id(&transfer_id)?;
    let value = chat_call(window, host, "chat.open_file", json!({"session_id": session_id, "transfer_id": transfer_id})).await?;
    let path = value.get("path").and_then(Value::as_str)
        .ok_or_else(|| BridgeError::new("NOT_FOUND", "Received file is not available"))?;
    #[cfg(target_os = "windows")]
    let mut command = std::process::Command::new("explorer");
    #[cfg(target_os = "macos")]
    let mut command = std::process::Command::new("open");
    #[cfg(all(unix, not(target_os = "macos")))]
    let mut command = std::process::Command::new("xdg-open");
    command.arg(path).spawn().map_err(|_| BridgeError::new("OPEN_FAILED", "Could not open received file"))?;
    Ok(json!({"ok": true}))
}
#[tauri::command]
async fn reveal_chat_file(window: WebviewWindow, host: State<'_, Host>, session_id: String, transfer_id: String) -> Result<Value, BridgeError> {
    validate_id(&session_id)?;
    validate_id(&transfer_id)?;
    // Unlike `open_chat_file`, which resolves a path and launches it from here,
    // the sidecar reveals the folder itself: `chat.reveal_file` goes through the
    // same `reveal_folder` the transfer list's 打开所在文件夹 already uses, so
    // one implementation decides how each platform's file manager is asked and
    // this command only carries the answer — a failure included — back up.
    chat_call(window, host, "chat.reveal_file", json!({"session_id": session_id, "transfer_id": transfer_id})).await
}

#[tauri::command]
async fn invite_chat(window: WebviewWindow, host: State<'_, Host>, peer_id: String, peer_name: String) -> Result<Value, BridgeError> {
    validate_id(&peer_id)?;
    chat_call(window, host, "chat.invite", json!({"peer_id": peer_id, "peer_name": peer_name})).await
}
#[tauri::command]
async fn chat_action(window: WebviewWindow, host: State<'_, Host>, action: String, session_id: String, text: Option<String>) -> Result<Value, BridgeError> {
    validate_id(&session_id)?;
    if !matches!(action.as_str(), "send" | "accept" | "decline" | "read" | "close" | "resend" | "delete") {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid chat action"));
    }
    chat_call(window, host, "chat.action", json!({"action": action, "session_id": session_id, "text": text.unwrap_or_default()})).await
}

macro_rules! chat_action_command {
    ($name:ident, $action:literal) => {
        #[tauri::command]
        async fn $name(window: WebviewWindow, host: State<'_, Host>, session_id: String) -> Result<Value, BridgeError> {
            chat_action(window, host, $action.into(), session_id, None).await
        }
    };
}
chat_action_command!(accept_chat_invite, "accept");
chat_action_command!(decline_chat_invite, "decline");
chat_action_command!(mark_chat_read, "read");
chat_action_command!(close_chat, "close");

#[tauri::command]
async fn send_chat_text(window: WebviewWindow, host: State<'_, Host>, session_id: String, text: String) -> Result<Value, BridgeError> {
    chat_action(window, host, "send".into(), session_id, Some(text)).await
}

#[tauri::command]
async fn resend_chat_text(window: WebviewWindow, host: State<'_, Host>, session_id: String, entry_id: String) -> Result<Value, BridgeError> {
    validate_id(&session_id)?;
    validate_id(&entry_id)?;
    chat_action(window, host, "resend".into(), session_id, Some(entry_id)).await
}

#[tauri::command]
async fn delete_chat_message(window: WebviewWindow, host: State<'_, Host>, session_id: String, entry_id: String) -> Result<Value, BridgeError> {
    validate_id(&session_id)?;
    validate_id(&entry_id)?;
    // Local only: the row leaves this machine's copy and nothing goes on the
    // wire.  A recall would need the peer's agreement, which is a protocol
    // feature and not what this command claims to do.
    chat_action(window, host, "delete".into(), session_id, Some(entry_id)).await
}

#[tauri::command]
async fn chat_typing(window: WebviewWindow, host: State<'_, Host>, session_id: String, typing: bool) -> Result<Value, BridgeError> {
    validate_id(&session_id)?;
    chat_call(window, host, "chat.typing", json!({"session_id": session_id, "typing": typing})).await
}

#[tauri::command]
async fn list_history(
    window: WebviewWindow,
    host: State<'_, Host>,
    query: String,
    offset: u32,
    limit: u32,
    kind: String,
    sort: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if query.chars().count() > 512
        || offset > 1_000_000
        || !(1..=100).contains(&limit)
        // The sidecar validates these against its own sets too; they are checked
        // here as well so a window bug is answered locally, and because the two
        // halves of a filter must agree — a chip and a sort the sidecar does not
        // know would otherwise come back as an unreadable protocol error.
        || !["all", "text", "image", "file", "link"].contains(&kind.as_str())
        || !["newest", "oldest"].contains(&sort.as_str())
    {
        return Err(BridgeError::new(
            "VALIDATION_ERROR",
            "Invalid history query",
        ));
    }
    host.bridge()
        .await?
        .call(
            "history.list",
            json!({"query": query, "offset": offset, "limit": limit, "kind": kind, "sort": sort}),
        )
        .await
}

#[tauri::command]
async fn unlock_app(
    window: WebviewWindow,
    host: State<'_, Host>,
    password: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if password.is_empty() || password.chars().count() > 1024 {
        return Err(BridgeError::new(
            "VALIDATION_ERROR",
            "Invalid password length",
        ));
    }
    host.bridge()
        .await?
        .call("app.unlock", json!({"password": password}))
        .await
}

#[tauri::command]
async fn delete_history(
    window: WebviewWindow,
    host: State<'_, Host>,
    entry_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&entry_id)?;
    host.bridge()
        .await?
        .call("history.delete", json!({"entry_id": entry_id}))
        .await
}

#[tauri::command]
async fn set_history_pinned(
    window: WebviewWindow,
    host: State<'_, Host>,
    entry_id: String,
    pinned: bool,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&entry_id)?;
    host.bridge()
        .await?
        .call(
            "history.set_pinned",
            json!({"entry_id": entry_id, "pinned": pinned}),
        )
        .await
}

fn validate_log_lines(lines: u32) -> Result<(), BridgeError> {
    if !(1..=1000).contains(&lines) {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid line count"));
    }
    Ok(())
}

/// The OS repairs the diagnostics report's hints point at. Anything else is
/// refused here rather than forwarded to the sidecar.
///
/// Kept as one list rather than a chain of `!=`: the window's `DiagnosticAction`
/// union, the sidecar's `diagnostics.request` validator and the repair actions
/// themselves all name the same four values, and a chain that forgets one is
/// only found by a user clicking a dead button.
const DIAGNOSTIC_ACTIONS: [&str; 4] = [
    "firewall",
    "local_network",
    "accessibility",
    "full_disk_access",
];

fn validate_diagnostic_action(action: &str) -> Result<(), BridgeError> {
    if !DIAGNOSTIC_ACTIONS.contains(&action) {
        return Err(BridgeError::new(
            "VALIDATION_ERROR",
            "Invalid diagnostics action",
        ));
    }
    Ok(())
}

fn validate_id(id: &str) -> Result<(), BridgeError> {
    if id.is_empty() || id.chars().count() > 64 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid identifier"));
    }
    Ok(())
}

fn validate_batch_ids(entry_ids: &[String]) -> Result<(), BridgeError> {
    if !(1..=100).contains(&entry_ids.len()) {
        return Err(BridgeError::new(
            "VALIDATION_ERROR",
            "Expected between 1 and 100 identifiers",
        ));
    }
    let mut seen = std::collections::HashSet::with_capacity(entry_ids.len());
    for id in entry_ids {
        validate_id(id)?;
        if !seen.insert(id.as_str()) {
            return Err(BridgeError::new("VALIDATION_ERROR", "Duplicate identifier"));
        }
    }
    Ok(())
}

#[tauri::command]
async fn batch_pin_history(
    window: WebviewWindow,
    host: State<'_, Host>,
    entry_ids: Vec<String>,
    pinned: bool,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_batch_ids(&entry_ids)?;
    host.bridge()
        .await?
        .call(
            "history.batch_set_pinned",
            json!({"entry_ids": entry_ids, "pinned": pinned}),
        )
        .await
}

#[tauri::command]
async fn clear_history(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("history.clear", json!({})).await
}

#[tauri::command]
async fn batch_favorite_history(
    window: WebviewWindow,
    host: State<'_, Host>,
    entry_ids: Vec<String>,
    group: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_batch_ids(&entry_ids)?;
    if group.chars().count() > 128 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid favorite group"));
    }
    host.bridge()
        .await?
        .call(
            "favorites.batch_add",
            json!({"entry_ids": entry_ids, "group": group}),
        )
        .await
}

#[tauri::command]
async fn export_favorites(
    window: WebviewWindow,
    host: State<'_, Host>,
    format: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if !matches!(format.as_str(), "markdown" | "text" | "json") {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid export format"));
    }
    host.bridge()
        .await?
        .call("favorites.export", json!({"format": format}))
        .await
}

/// Add the favourites in a file the reader picked, keeping the ones already here.
///
/// The path comes back from this host's own open dialog, so it is a file the
/// reader chose rather than one a page named — the same rule `import_history`
/// follows.  Everything else about the file is the sidecar's business: it is
/// the side that knows what a favourites document looks like, and the one that
/// must refuse a damaged file before it writes a single row.
#[tauri::command]
async fn import_favorites(
    window: WebviewWindow,
    host: State<'_, Host>,
    path: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if path.is_empty() || path.chars().count() > 4096 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid import path"));
    }
    host.bridge()
        .await?
        .call("favorites.import", json!({"path": path}))
        .await
}

#[tauri::command]
async fn batch_delete_history(
    window: WebviewWindow,
    host: State<'_, Host>,
    entry_ids: Vec<String>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_batch_ids(&entry_ids)?;
    host.bridge()
        .await?
        .call("history.batch_delete", json!({"entry_ids": entry_ids}))
        .await
}

#[tauri::command]
async fn start_pairing(
    window: WebviewWindow,
    host: State<'_, Host>,
    device_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&device_id)?;
    host.bridge()
        .await?
        .call("pairing.start", json!({"device_id": device_id}))
        .await
}

#[tauri::command]
async fn confirm_pairing(
    window: WebviewWindow,
    host: State<'_, Host>,
    device_id: String,
    code: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&device_id)?;
    if code.len() != 8 || !code.bytes().all(|b| b.is_ascii_digit()) {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid pairing code"));
    }
    host.bridge()
        .await?
        .call(
            "pairing.confirm",
            json!({"device_id": device_id, "code": code}),
        )
        .await
}

#[tauri::command]
async fn reject_pairing(
    window: WebviewWindow,
    host: State<'_, Host>,
    device_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&device_id)?;
    host.bridge()
        .await?
        .call("pairing.reject", json!({"device_id": device_id}))
        .await
}

#[tauri::command]
async fn unpair_device(
    window: WebviewWindow,
    host: State<'_, Host>,
    device_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&device_id)?;
    host.bridge()
        .await?
        .call("pairing.unpair", json!({"device_id": device_id}))
        .await
}

#[tauri::command]
async fn internet_pairing_status(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("internet_pairing.status", json!({})).await
}

#[tauri::command]
async fn internet_pairing_generate(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("internet_pairing.generate", json!({})).await
}

/// Probe the relay brokers the settings card has staged, or the saved ones.
///
/// The list is a parameter rather than read from the settings because a reader
/// tests what they are about to save, and because a broker that will not answer
/// is worth knowing about before it is written into the config the relay runs
/// on.  Empty means the saved list, which is what the older panel's button did
/// with an empty body.
#[tauri::command]
async fn internet_pairing_test(window: WebviewWindow, host: State<'_, Host>, brokers: Vec<String>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    // Bounded here as well as in the sidecar: the probe opens a socket per
    // entry, so a malformed frame must not become a thousand connections.
    if brokers.len() > 16 || brokers.iter().any(|b| b.chars().count() > 2048) {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid relay broker list"));
    }
    host.bridge().await?.call("internet_pairing.test", json!({ "brokers": brokers })).await
}

#[tauri::command]
async fn internet_pairing_enter(window: WebviewWindow, host: State<'_, Host>, code: String) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if code.trim().is_empty() || code.len() > 64 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid internet pairing code"));
    }
    host.bridge().await?.call("internet_pairing.enter", json!({"code": code})).await
}

#[tauri::command]
async fn internet_pairing_rename(window: WebviewWindow, host: State<'_, Host>, peer_id: String, name: String) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&peer_id)?;
    if name.chars().count() > 120 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid peer name"));
    }
    host.bridge().await?.call("internet_pairing.rename", json!({"peer_id": peer_id, "name": name})).await
}

#[tauri::command]
async fn internet_pairing_unpair(window: WebviewWindow, host: State<'_, Host>, peer_id: String) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&peer_id)?;
    host.bridge().await?.call("internet_pairing.unpair", json!({"peer_id": peer_id})).await
}

#[tauri::command]
async fn relay_delivery_status(window: WebviewWindow, host: State<'_, Host>, peer_id: String) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if !peer_id.is_empty() {
        validate_id(&peer_id)?;
    }
    host.bridge().await?.call("relay.delivery_status", json!({"peer_id": peer_id})).await
}

#[tauri::command]
async fn set_device_note(window: WebviewWindow, host: State<'_, Host>, device_id: String, note: String) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&device_id)?;
    if note.chars().count() > 512 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid device note"));
    }
    host.bridge().await?.call("devices.note", json!({"device_id": device_id, "note": note})).await
}

#[tauri::command]
async fn connect_device(
    window: WebviewWindow,
    host: State<'_, Host>,
    device_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&device_id)?;
    host.bridge()
        .await?
        .call("devices.connect", json!({"device_id": device_id}))
        .await
}

#[tauri::command]
async fn manual_connect(
    window: WebviewWindow,
    host: State<'_, Host>,
    address: String,
    port: u16,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    let address = address.trim().to_string();
    if address.is_empty() || address.chars().count() > 253 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid address"));
    }
    if port == 0 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid port"));
    }
    host.bridge()
        .await?
        .call("devices.manual_connect", json!({"address": address, "port": port}))
        .await
}

#[tauri::command]
async fn disconnect_device(
    window: WebviewWindow,
    host: State<'_, Host>,
    device_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&device_id)?;
    host.bridge()
        .await?
        .call("devices.disconnect", json!({"device_id": device_id}))
        .await
}

#[tauri::command]
async fn offer_device_update(
    window: WebviewWindow,
    host: State<'_, Host>,
    device_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&device_id)?;
    host.bridge()
        .await?
        .call("devices.offer_update", json!({"device_id": device_id}))
        .await
}

#[tauri::command]
async fn fetch_device_update(
    window: WebviewWindow,
    host: State<'_, Host>,
    device_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&device_id)?;
    host.bridge()
        .await?
        .call("devices.fetch_update", json!({"device_id": device_id}))
        .await
}

#[tauri::command]
async fn forget_device(
    window: WebviewWindow,
    host: State<'_, Host>,
    device_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&device_id)?;
    host.bridge()
        .await?
        .call("devices.forget", json!({"device_id": device_id}))
        .await
}

/// Ask one device for its log, for debugging.
///
/// The peer answers with its own log as an ordinary transfer; what comes back
/// is filed by the sidecar under the device's name, so no path crosses this
/// boundary in either direction.
#[tauri::command]
async fn collect_device_log(
    window: WebviewWindow,
    host: State<'_, Host>,
    device_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&device_id)?;
    host.bridge()
        .await?
        .call("logs.collect", json!({"device_id": device_id}))
        .await
}

/// Ask every device on the network for its log.
///
/// Returns once the requests are away: each log arrives afterwards and is
/// announced on its own, so the click reports how many devices were asked
/// rather than waiting on the slowest one.
#[tauri::command]
async fn collect_all_logs(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("logs.collect_all", json!({})).await
}

/// Reveal the folder collected logs are filed in.
#[tauri::command]
async fn open_logs_folder(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    // The folder is owned by the sidecar; no path crosses the boundary.
    host.bridge().await?.call("logs.open_folder", json!({})).await
}

#[tauri::command]
async fn restore_device(
    window: WebviewWindow,
    host: State<'_, Host>,
    device_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&device_id)?;
    host.bridge()
        .await?
        .call("devices.restore", json!({"device_id": device_id}))
        .await
}

#[tauri::command]
async fn purge_device(
    window: WebviewWindow,
    host: State<'_, Host>,
    device_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&device_id)?;
    host.bridge()
        .await?
        .call("devices.purge", json!({"device_id": device_id}))
        .await
}

#[tauri::command]
async fn test_device(
    window: WebviewWindow,
    host: State<'_, Host>,
    device_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&device_id)?;
    host.bridge()
        .await?
        .call("devices.test", json!({"device_id": device_id}))
        .await
}

#[tauri::command]
async fn device_certs(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("devices.certs", json!({})).await
}

#[tauri::command]
async fn device_retrust(
    window: WebviewWindow,
    host: State<'_, Host>,
    device_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&device_id)?;
    host.bridge()
        .await?
        .call("devices.retrust", json!({"device_id": device_id}))
        .await
}

#[tauri::command]
async fn send_url(
    window: WebviewWindow,
    host: State<'_, Host>,
    device_id: String,
    url: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&device_id)?;
    if url.is_empty() || url.chars().count() > 2048 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid URL"));
    }
    host.bridge()
        .await?
        .call("url.send", json!({"device_id": device_id, "url": url}))
        .await
}

#[tauri::command]
async fn push_text(
    window: WebviewWindow,
    host: State<'_, Host>,
    text: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if text.trim().is_empty() || text.chars().count() > 100000 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid text"));
    }
    host.bridge()
        .await?
        .call("clipboard.push", json!({"text": text}))
        .await
}

#[tauri::command]
async fn discovery_status(
    window: WebviewWindow,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("discovery.status", json!({})).await
}

#[tauri::command]
async fn set_discovery_enabled(
    window: WebviewWindow,
    host: State<'_, Host>,
    enabled: bool,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge()
        .await?
        .call("discovery.set_enabled", json!({"enabled": enabled}))
        .await
}

#[tauri::command]
async fn set_discovery_visible(
    window: WebviewWindow,
    host: State<'_, Host>,
    enabled: bool,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge()
        .await?
        .call("discovery.set_visible", json!({"enabled": enabled}))
        .await
}

#[tauri::command]
async fn set_sync_enabled(
    window: WebviewWindow,
    host: State<'_, Host>,
    enabled: bool,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge()
        .await?
        .call("sync.set_enabled", json!({"enabled": enabled}))
        .await
}

#[tauri::command]
async fn pause_sync(window: WebviewWindow, host: State<'_, Host>, minutes: i64) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if !(1..=1440).contains(&minutes) {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid pause duration"));
    }
    host.bridge().await?.call("sync.pause", json!({"minutes": minutes})).await
}

#[tauri::command]
async fn resume_sync(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("sync.resume", json!({})).await
}

#[tauri::command]
async fn copy_history(
    window: WebviewWindow,
    host: State<'_, Host>,
    entry_id: String,
    plain_text: Option<bool>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&entry_id)?;
    host.bridge()
        .await?
        .call(
            "history.copy",
            json!({"entry_id": entry_id, "plain_text": plain_text.unwrap_or(false)}),
        )
        .await
}

#[tauri::command]
async fn copy_text(
    window: WebviewWindow,
    host: State<'_, Host>,
    text: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    // Bounded exactly like push_text above, and for the same reason: the frame
    // that carries this is read into memory whole.
    if text.trim().is_empty() || text.chars().count() > 100000 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid text"));
    }
    host.bridge()
        .await?
        .call("clipboard.copy", json!({"text": text}))
        .await
}

#[tauri::command]
async fn get_overview(
    window: WebviewWindow,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("overview.get", json!({})).await
}

#[tauri::command]
async fn read_history_text(
    window: WebviewWindow,
    host: State<'_, Host>,
    entry_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&entry_id)?;
    host.bridge()
        .await?
        .call("history.text", json!({"entry_id": entry_id}))
        .await
}

/// The picture and file list behind a row's hover card.
///
/// A read like `read_history_text`, and the only one the window makes without
/// the user asking for it: the card follows the pointer, so this rides the same
/// `validate_id` guard and nothing more — the sidecar decides what a card may
/// show, and answers with an empty one rather than an error for a row there is
/// nothing to show about.
#[tauri::command]
async fn preview_history_entry(
    window: WebviewWindow,
    host: State<'_, Host>,
    entry_id: String,
) -> Result<Value, BridgeError> {
    // The quick-paste overlay reads the same card to size a large-file confirm
    // prompt for a remote-file row it is about to fetch; the payload is the
    // one the main window already gets.
    authorize_main_or_quick_paste(&window)?;
    validate_id(&entry_id)?;
    host.bridge()
        .await?
        .call("history.preview", json!({"entry_id": entry_id}))
        .await
}

#[tauri::command]
async fn open_history_link(
    window: WebviewWindow,
    host: State<'_, Host>,
    entry_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&entry_id)?;
    host.bridge()
        .await?
        .call("history.open_link", json!({"entry_id": entry_id}))
        .await
}

#[tauri::command]
async fn list_favorites(
    window: WebviewWindow,
    host: State<'_, Host>,
    query: String,
    group: String,
    offset: u32,
    limit: u32,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_favorite_query(&query, &group, offset, limit)?;
    host.bridge()
        .await?
        .call(
            "favorites.list",
            json!({"query": query, "group": group, "offset": offset, "limit": limit}),
        )
        .await
}

fn validate_favorite_query(
    query: &str,
    group: &str,
    offset: u32,
    limit: u32,
) -> Result<(), BridgeError> {
    if query.chars().count() > 512
        || group.chars().count() > 128
        || offset > 1_000_000
        || !(1..=100).contains(&limit)
    {
        return Err(BridgeError::new(
            "VALIDATION_ERROR",
            "Invalid favorites query",
        ));
    }
    Ok(())
}

fn validate_favorite_fields(title: &str, content: &str, group: &str) -> Result<(), BridgeError> {
    if title.chars().count() > 256
        || content.chars().count() > 65_536
        || group.chars().count() > 128
    {
        return Err(BridgeError::new(
            "VALIDATION_ERROR",
            "Invalid favorite fields",
        ));
    }
    Ok(())
}

fn validate_favorite_position(position: i64) -> Result<(), BridgeError> {
    if !(0..=1_000_000).contains(&position) {
        return Err(BridgeError::new(
            "VALIDATION_ERROR",
            "Invalid favorite position",
        ));
    }
    Ok(())
}

#[tauri::command]
async fn get_favorite(
    window: WebviewWindow,
    host: State<'_, Host>,
    favorite_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&favorite_id)?;
    host.bridge()
        .await?
        .call("favorites.get", json!({"favorite_id": favorite_id}))
        .await
}

#[tauri::command]
async fn add_favorite(
    window: WebviewWindow,
    host: State<'_, Host>,
    title: String,
    content: String,
    group: String,
    force: bool,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_favorite_fields(&title, &content, &group)?;
    // `force` says "yes, a second copy of that body" — the answer to the
    // duplicate question the sidecar raises when it is absent.  Always sent, so
    // a missing argument cannot deserialise into it.
    host.bridge()
        .await?
        .call(
            "favorites.add",
            json!({"title": title, "content": content, "group": group, "force": force}),
        )
        .await
}

#[tauri::command]
async fn update_favorite(
    window: WebviewWindow,
    host: State<'_, Host>,
    favorite_id: String,
    title: String,
    content: String,
    group: String,
    position: i64,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&favorite_id)?;
    validate_favorite_fields(&title, &content, &group)?;
    validate_favorite_position(position)?;
    host.bridge()
        .await?
        .call(
            "favorites.update",
            json!({"favorite_id": favorite_id, "title": title, "content": content, "group": group, "position": position}),
        )
        .await
}

#[tauri::command]
async fn reorder_favorites(
    window: WebviewWindow,
    host: State<'_, Host>,
    favorite_ids: Vec<String>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_batch_ids(&favorite_ids)?;
    host.bridge()
        .await?
        .call("favorites.reorder", json!({"favorite_ids": favorite_ids}))
        .await
}

#[tauri::command]
async fn create_favorite_group(
    window: WebviewWindow,
    host: State<'_, Host>,
    name: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_group_name(&name)?;
    host.bridge()
        .await?
        .call("favorites.group_create", json!({"name": name}))
        .await
}

#[tauri::command]
async fn rename_favorite_group(
    window: WebviewWindow,
    host: State<'_, Host>,
    name: String,
    rename_to: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_group_name(&name)?;
    validate_group_name(&rename_to)?;
    host.bridge()
        .await?
        .call(
            "favorites.group_rename",
            json!({"name": name, "rename_to": rename_to}),
        )
        .await
}

#[tauri::command]
async fn delete_favorite_group(
    window: WebviewWindow,
    host: State<'_, Host>,
    name: String,
    purge: bool,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_group_name(&name)?;
    // `purge` is sent on every call rather than left optional: a missing Tauri
    // argument deserialises to a default nobody chose, and the default here
    // keeps every row — the opposite of what a reader who ticked the box in the
    // dialog asked for.  The sidecar treats an absent flag as "keep", which is
    // the safe reading for any older host.
    host.bridge()
        .await?
        .call("favorites.group_delete", json!({"name": name, "purge": purge}))
        .await
}

/// A group name the registry will accept: the same 128-character bound a
/// favourite's `group` field carries, and not blank — a blank name is the
/// absence of a group, not a group called nothing.
fn validate_group_name(name: &str) -> Result<(), BridgeError> {
    if name.chars().count() > 128 || name.trim().is_empty() {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid favorite group"));
    }
    Ok(())
}

#[tauri::command]
async fn delete_favorite(
    window: WebviewWindow,
    host: State<'_, Host>,
    favorite_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&favorite_id)?;
    host.bridge()
        .await?
        .call("favorites.delete", json!({"favorite_id": favorite_id}))
        .await
}

#[tauri::command]
async fn batch_delete_favorites(
    window: WebviewWindow,
    host: State<'_, Host>,
    favorite_ids: Vec<String>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    // The same bounds the sidecar holds it to, checked here so a malformed
    // selection never crosses the pipe: 1..100 distinct ids of 1..64 chars.
    let mut seen = std::collections::HashSet::new();
    if favorite_ids.is_empty()
        || favorite_ids.len() > 100
        || favorite_ids
            .iter()
            .any(|id| id.is_empty() || id.chars().count() > 64 || !seen.insert(id.as_str()))
    {
        return Err(BridgeError::new(
            "VALIDATION_ERROR",
            "Invalid favorites selection",
        ));
    }
    host.bridge()
        .await?
        .call(
            "favorites.batch_delete",
            json!({"favorite_ids": favorite_ids}),
        )
        .await
}

#[tauri::command]
async fn copy_favorite(
    window: WebviewWindow,
    host: State<'_, Host>,
    favorite_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_id(&favorite_id)?;
    host.bridge()
        .await?
        .call("favorites.copy", json!({"favorite_id": favorite_id}))
        .await
}

/// Send this machine's library to one device and apply what that device sends
/// back.
///
/// The exchange is the sidecar's: it owns both libraries and the peer link, and
/// it answers with what each direction moved.  The host only names the device
/// the reader picked — a sync is not a broadcast, and a peer id that is missing
/// or unknown is the sidecar's refusal to word.
#[tauri::command]
async fn sync_favorites(
    window: WebviewWindow,
    host: State<'_, Host>,
    peer_id: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge()
        .await?
        .call("favorites.sync", json!({"peer_id": peer_id}))
        .await
}

#[tauri::command]
async fn read_logs(
    window: WebviewWindow,
    host: State<'_, Host>,
    lines: u32,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_log_lines(lines)?;
    host.bridge()
        .await?
        .call("logs.tail", json!({"lines": lines}))
        .await
}

#[tauri::command]
async fn restart_app(
    window: WebviewWindow,
    app: tauri::AppHandle,
    host: State<'_, Host>,
) -> Result<(), BridgeError> {
    authorize(&window)?;
    // Stop the sidecar before relaunching: `restart` replaces the process, so
    // an unreleased data lock or orphaned child would block the new instance.
    if let Ok(bridge) = host.bridge().await {
        bridge.stop().await;
    }
    app.restart();
}

/// Start the sidecar again after the automatic relaunches ran out, or after a
/// launch failure that was cached deliberately. Unlike `restart_app` this
/// replaces only the background process: the window and its state survive, so
/// a transient sidecar problem costs no more than a click.
#[tauri::command]
async fn restart_sidecar(window: WebviewWindow, host: State<'_, Host>) -> Result<(), BridgeError> {
    authorize(&window)?;
    host.restart_bridge().await
}

/// Move damaged configuration, identity or history aside so the app can start.
///
/// The sidecar cannot be asked to do this: it refuses to start on exactly the
/// damage being repaired, which is what left a damaged install with no way out
/// — `factory_reset` is an RPC call and needs the process that will not start.
/// The host therefore stops the sidecar, runs the repair pass as a one-shot
/// child, and brings a fresh sidecar up on the repaired directory.
#[tauri::command]
async fn recover_data_dir(
    window: WebviewWindow,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    // Hold the slot for the whole pass so no command can launch a sidecar that
    // reopens the very files the repair is about to move.
    let mut slot = host.bridge.lock().await;
    let live = match &*slot {
        Slot::Live(bridge) => Some(bridge.clone()),
        _ => None,
    };
    *slot = Slot::Idle;
    if let Some(bridge) = live {
        bridge.stop().await;
    }
    let items = bridge::recover().await;
    drop(slot);
    // The sidecar was stopped for the pass, so bring one back whatever happened:
    // a failed repair must not leave the window with no background process. The
    // repair's own failure is reported first — it is the actionable one, and a
    // sidecar that will not come back already has the window's retry.
    //
    // That order is why this is not `items?`: the early return skipped the
    // restart the comment above promises, leaving the window with no background
    // process for as long as the repair took to fail.
    let items = match items {
        Ok(items) => items,
        Err(error) => {
            if let Err(restart) = host.restart_bridge().await {
                log_restart_failure(&error, &restart);
            }
            return Err(error);
        }
    };
    host.restart_bridge().await?;
    Ok(items)
}

/// Record a failure to bring the sidecar back after a repair pass.
///
/// The repair's own error is what the caller reports — it is the actionable one
/// — so a second failure to restart must not replace it. It still has to be
/// visible somewhere: a window with no background process and no account of why
/// is the state this whole path exists to avoid.
fn log_restart_failure(repair: &BridgeError, restart: &BridgeError) {
    eprintln!(
        "clipsync: data repair failed ({}: {}) and the sidecar did not restart ({}: {})",
        repair.code, repair.message, restart.code, restart.message
    );
}

#[tauri::command]
async fn factory_reset(
    window: WebviewWindow,
    app: tauri::AppHandle,
    host: State<'_, Host>,
) -> Result<(), BridgeError> {
    authorize(&window)?;
    // The sidecar stops its own services and clears the data directory; it
    // cannot restart itself, and the webview's own storage (theme, onboarding,
    // layout) lives outside the sidecar's reach — clear both here, then hand
    // the relaunch to the same path restart_app uses.
    let report = host
        .bridge()
        .await?
        .call("app.factory_reset", json!({}))
        .await?;
    // The reset answers with what it could *not* remove.  The relaunch happens
    // regardless — the data is gone either way, and a window talking to a
    // sidecar whose services are stopped is worse than one that restarts — but
    // a surviving file must not disappear into a discarded JSON value: it goes
    // to the host's log, and the response's own `ok` is false rather than the
    // unconditional success this used to report.
    if report.get("ok").and_then(Value::as_bool) == Some(false) {
        let names: Vec<String> = report
            .get("failed")
            .and_then(Value::as_array)
            .map(|rows| {
                rows.iter()
                    .filter_map(|row| row.get("name").and_then(Value::as_str))
                    .map(str::to_owned)
                    .collect()
            })
            .unwrap_or_default();
        eprintln!(
            "clipsync: factory reset could not delete {} — the app is restarting with those files still on disk",
            names.join(", ")
        );
    }
    let _ = window.eval("try { localStorage.clear(); sessionStorage.clear(); } catch (e) {}");
    if let Ok(bridge) = host.bridge().await {
        bridge.stop().await;
    }
    app.restart();
}

#[tauri::command]
async fn diagnostics_report(
    window: WebviewWindow,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge()
        .await?
        .call("diagnostics.report", json!({}))
        .await
}

#[tauri::command]
async fn diagnostics_request(
    window: WebviewWindow,
    host: State<'_, Host>,
    action: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_diagnostic_action(&action)?;
    host.bridge()
        .await?
        .call("diagnostics.request", json!({"action": action}))
        .await
}

/// The updater plugin, with this app's timeout applied.
///
/// `pub(crate)` because the bridge asks it the same question when it forwards the
/// sidecar's silent "an update exists" notice — see `bridge.rs`.
pub(crate) fn updater(app: &tauri::AppHandle) -> Result<tauri_plugin_updater::Updater, BridgeError> {
    Ok(app
        .updater_builder()
        .timeout(UPDATE_LOOKUP_TIMEOUT)
        .build()?)
}

/// Push one update-state frame down the same pipe the sidecar uses. The store
/// matches on `name` and merges `data.state` in place, so progress that
/// originated in Rust renders without the front end knowing who sent it.
fn emit_update_state(app: &tauri::AppHandle, state: Value) {
    let _ = app.emit_to(
        "main",
        "sidecar:event",
        json!({"name": "update.state", "data": {"state": state}}),
    );
}

#[tauri::command]
async fn update_check(
    app: tauri::AppHandle,
    window: WebviewWindow,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    // The sidecar bounds the release lookup itself (~8s) so a blocked GitHub
    // cannot pin this call; it answers "no update" instead of failing.
    let mut result = host.bridge().await?.call("update.check", json!({})).await?;
    // Whether this build can install what it finds is a different question with
    // a different answer, and only the updater plugin knows it: `check` is what
    // matches this machine's bundle against the release manifest.  It has three
    // answers, and the field carries the plugin's own, never a failure dressed
    // as one:
    //
    // * `Ok(Some(_))` — there is a payload for this platform: true.
    // * `Ok(None)` — a real refusal, this build has nothing it could install:
    //   false, and the card keeps the manual path, which is then the truth.
    // * anything else — the manifest could not be read (GitHub unreachable, or
    //   the release not carrying one yet): no field at all, which the window
    //   reads as "could not ask" and answers by offering the install it would
    //   otherwise have performed.  Reported as `false`, this turned a transient
    //   failure into a sentence telling the reader to replace the application
    //   by hand, on a machine that would have installed it without help a
    //   minute later.
    let installable = match updater(&app) {
        Ok(updater) => match updater.check().await {
            Ok(Some(_)) => Some(true),
            Ok(None) => Some(false),
            Err(_) => None,
        },
        Err(_) => None,
    };
    if let (Some(object), Some(installable)) = (result.as_object_mut(), installable) {
        object.insert("installable".into(), json!(installable));
    }
    Ok(result)
}

#[tauri::command]
async fn update_status(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    host.bridge().await?.call("update.status", json!({})).await
}

#[tauri::command]
async fn update_download(
    window: WebviewWindow,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    // Fire-and-forget: progress arrives as `update.state` events, the result
    // only says whether a run started.
    host.bridge().await?.call("update.download", json!({})).await
}

#[tauri::command]
async fn update_open_folder(
    window: WebviewWindow,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    // The archive path is owned by the sidecar; no path crosses the boundary.
    host.bridge().await?.call("update.open_folder", json!({})).await
}

/// Leave the installer this upgrade downloaded behind, for other devices.
///
/// A newer machine is the one that can bring an older one up to date, and until
/// now the only way it could send the file was to fetch a second copy of it —
/// the same bytes, from the same release, on a machine that had just downloaded
/// them.  The download here is already verified by the updater plugin's own
/// signature check, so what it leaves in the cache is a file a peer can be given
/// as it stands; the peer checks it against the published digest either way.
///
/// Best effort, and silent about failing: this is a courtesy to the *next*
/// exchange, while the install it runs beside is the thing the user asked for.
/// A name the sidecar will not recognise, a temp directory that cannot be
/// written, a sidecar that has already stopped answering — each costs one more
/// download later and nothing now.  The bytes cannot cross the pipe themselves
/// (the frame cap
/// is a megabyte), so they are written to a file of the asset's own name and the
/// *name* travels with the path.
async fn keep_downloaded_installer(
    bridge: &Arc<Bridge>,
    url: &tauri::Url,
    signature: &str,
    bytes: &[u8],
) {
    // The asset's filename, which is the last segment of its download URL.  It
    // is the only name this file has: the plugin streams into memory, so the
    // name is what lets the sidecar file the bytes under the release's own
    // name.  The sidecar keeps the macOS updater payload
    // (`ClipSync.app.tar.gz`) too since 1.0.55, so a refusal here is no longer
    // the expected macOS answer -- it means the name did not match this shell's
    // own asset patterns.  The manifest signature travels beside the bytes: the
    // sidecar caches it so a peer with no route to the manifest can be served
    // the pair and verify it offline.
    let Some(name) = url
        .path_segments()
        .and_then(|segments| segments.last())
        .filter(|name| !name.is_empty())
    else {
        return;
    };
    // A fresh private directory per download, not one fixed name in the shared
    // temp directory: on macOS/Linux another local user could pre-create that
    // name (or a symlink to it) and receive — or swap — the installer bytes
    // before the sidecar copies them.  `tempdir` creates with owner-only
    // permissions and a name nobody can guess in advance.
    let Ok(dir) = tempfile::Builder::new()
        .prefix("clipsync-update-cache-")
        .tempdir()
    else {
        return;
    };
    let path = dir.path().join(name);
    if tokio::fs::write(&path, bytes).await.is_ok() {
        let _ = bridge
            .call(
                "update.cache_asset",
                json!({
                    "path": path.to_string_lossy(),
                    "name": name,
                    "signature": signature,
                }),
            )
            .await;
    }
    // Removed whatever happened: the sidecar copies what it keeps, and a copy
    // that did not happen leaves an installer in a temp directory that nothing
    // will ever clean up.  Whether it was kept is the sidecar's to say, and it
    // does -- its own log carries the refusal, with the name it refused.
    let _ = dir.close();
}

/// Download the pending update and replace this installation with it.
///
/// The sidecar owns checking and fetching, but it cannot do this half: a
/// process cannot replace the bundle it is running from.  Two easier paths were
/// both worse.  Handing the WebView the updater plugin's own JavaScript API
/// would give this window the ability to start a download and end the process,
/// which is the one thing the capability file says it does not have.  Calling
/// `download_and_install` would leave no seam to stop the sidecar in — and on
/// Windows `install` launches the NSIS installer and then calls
/// `process::exit(0)`, so `RunEvent::Exit` never fires and the shutdown hook
/// that normally stops the sidecar never runs.  It would survive the update as
/// an orphan holding the very data directory the new version is about to open.
#[tauri::command]
async fn update_install(
    app: tauri::AppHandle,
    window: WebviewWindow,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    let bridge = host.bridge().await?;
    let update = match updater(&app)?.check().await {
        Ok(Some(update)) => update,
        Ok(None) => return Ok(json!({"ok": true, "installed": false, "reason": "up_to_date"})),
        // A manifest that could not be read is not "nothing to install", and the
        // card offers this command for exactly that case (see `update_check`).
        // The failing phase is published before the error travels up, so the
        // card can say what went wrong instead of the click appearing to do
        // nothing at all.
        Err(err) => {
            emit_update_state(&app, json!({"phase": "failed", "error": err.to_string()}));
            return Err(BridgeError::new("UPDATE_INSTALL_ERROR", &err.to_string()));
        }
    };
    fetch_and_install(&app, &bridge, update).await
}

/// Install the update the sidecar has verified and staged on this disk.
///
/// The second route to an install, and the one the peer exchange needs.  The
/// file is one this process neither fetched nor can: the sidecar staged it from
/// its own download or from a blob a peer sent.  What makes either one
/// installable here is a minisign signature over *these* bytes from the release
/// signing key -- the manifest's while that manifest is reachable, or the one
/// the peer transfer carried when it is not.  A peer's own sha256
/// (`verified == "peer_verified"`) settles integrity, not origin, so by itself
/// it never reaches `run_staged_installer`.
///
/// The online check is also what keeps the platform's own artifact shape: its
/// download URL and signature are for this target, so a blob for another system
/// cannot verify.  Its three answers:
///
/// * `Ok(Some(update))` -- the staged bytes are checked against this update's
///   signature; only a match is installed (the NSIS installer from a private
///   copy on Windows, the payload through the plugin elsewhere).
/// * `Ok(None)` -- this build is already at the released version.  A staged
///   archive that names the running version is `up_to_date`; anything else is
///   revealed for the reader rather than run.
/// * `Err(_)` -- the manifest could not be read (offline, rate-limited).  That
///   is exactly the condition a peer-sent blob exists for: a blob that matched
///   the released digest (`verified == "release"`) or the sender's digest
///   (`verified == "peer_verified"`), whose transferred signature verifies
///   against the embedded key and whose signed version is newer, may install.
///   Anything else -- no signature, a failing one, an older version -- is
///   revealed, never run.
#[tauri::command]
async fn update_install_ready(
    app: tauri::AppHandle,
    window: WebviewWindow,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    let bridge = host.bridge().await?;
    install_staged_update(&app, &bridge).await
}

/// Install the rejected candidate the reader has explicitly accepted.
///
/// The sidecar keeps a candidate whose bytes matched a digest this machine could
/// check but whose authenticity could not be settled, publishes it as
/// `rejected`, and never installs it on its own.  This is the one route that may:
/// the reader was shown why it was refused and chose to run it anyway.  Nothing
/// here pretends that choice made the file verified -- the install runs the same
/// platform code the verified path uses, on the bytes already on disk, with no
/// signature check and with `verified` never set.
///
/// The host re-checks what it was handed rather than trusting the state: the
/// phase must still be `rejected`, the path must still be a regular file whose
/// SHA-256 is the digest the sidecar published, it must be an installer shape
/// this platform can run, and the version it names must be newer than the
/// running build.  The retained file is never removed here; a failure returns a
/// `BridgeError` and leaves the candidate for the card to offer again.
#[tauri::command]
async fn update_install_unverified(
    app: tauri::AppHandle,
    window: WebviewWindow,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    let bridge = host.bridge().await?;
    install_unverified_update(&app, &bridge).await
}

/// Write installer bytes to a private per-process temp path.
///
/// The staged path itself is never executed: a second transfer could replace
/// it between the check that admitted it and the spawn, and the copy holds
/// exactly the bytes that were checked.  The verified path hands it
/// signature-checked bytes; [`install_unverified_bytes`] hands it the
/// digest-checked bytes of a retained candidate -- the copy is the same either
/// way, and the file name it carries is a temp detail, never a claim.
#[cfg(target_os = "windows")]
fn private_installer_copy(bytes: &[u8]) -> Result<std::path::PathBuf, BridgeError> {
    use std::time::{SystemTime, UNIX_EPOCH};
    let stamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|elapsed| elapsed.as_nanos())
        .unwrap_or(0);
    let dir = std::env::temp_dir().join(format!(
        "clipsync-verified-{}-{}",
        std::process::id(),
        stamp
    ));
    std::fs::create_dir_all(&dir)
        .map_err(|err| BridgeError::new("UPDATE_ERROR", &err.to_string()))?;
    let path = dir.join("ClipSync_verified_x64-setup.exe");
    std::fs::write(&path, bytes)
        .map_err(|err| BridgeError::new("UPDATE_ERROR", &err.to_string()))?;
    Ok(path)
}

/// Escape one argument for the command-line tail the NSIS installer receives.
///
/// Adapted from `tauri-plugin-updater`'s NSIS updater path, so a staged install
/// relaunches the application with the same arguments the plugin's own install
/// would pass.  Compared to `std`'s Windows quoting this additionally quotes
/// arguments containing `/`, because NSIS would otherwise read them as one of
/// its own switches; backslashes before an embedded quote are doubled the usual
/// way.
#[cfg(target_os = "windows")]
fn escape_nsis_arg(arg: &std::ffi::OsStr) -> std::ffi::OsString {
    use std::os::windows::ffi::{OsStrExt, OsStringExt};

    let mut out: Vec<u16> = Vec::new();
    let quote = arg
        .as_encoded_bytes()
        .iter()
        .any(|byte| *byte == b' ' || *byte == b'\t' || *byte == b'/')
        || arg.is_empty();
    if quote {
        out.push('"' as u16);
    }
    let mut backslashes: usize = 0;
    for unit in arg.encode_wide() {
        if unit == '\\' as u16 {
            backslashes += 1;
        } else {
            if unit == '"' as u16 {
                // n+1 backslashes here plus the loop's own push make 2n+1.
                out.extend((0..=backslashes).map(|_| '\\' as u16));
            }
            backslashes = 0;
        }
        out.push(unit);
    }
    if quote {
        // n backslashes here plus the loop's own pushes make 2n before the quote.
        out.extend((0..backslashes).map(|_| '\\' as u16));
        out.push('"' as u16);
    }
    std::ffi::OsString::from_wide(&out)
}

/// The `/ARGS ...` tail for the staged NSIS installer, or `None` for a launch
/// with no arguments of its own.
///
/// NSIS reads `/ARGS` as "everything after it on the command line" and passes
/// that string to the relaunched app.  The joined, pre-escaped arguments are
/// exactly what the updater plugin hands its installer; keeping the same shape
/// is what makes `--from-autostart` survive an update.
#[cfg(target_os = "windows")]
fn nsis_forwarded_args(current: &[std::ffi::OsString]) -> Option<std::ffi::OsString> {
    if current.is_empty() {
        return None;
    }
    let mut tail = std::ffi::OsString::from("/ARGS");
    for arg in current {
        tail.push(" ");
        tail.push(escape_nsis_arg(arg));
    }
    Some(tail)
}

/// Remove private installer copies that earlier successful updates left behind.
///
/// [`run_verified_installer`] runs the installer from a private copy of the
/// checked bytes and spawns it after this process exits, so the success path
/// cannot remove the copy: the installer may still be reading it.  A failed
/// run already removes its own directory.  What is left over is swept here, on
/// a later launch, and only once it is old enough that no installer can still
/// be running from it.
#[cfg(target_os = "windows")]
fn cleanup_stale_installer_copies() {
    prune_installer_copies(
        &std::env::temp_dir(),
        std::time::SystemTime::now(),
        std::time::Duration::from_secs(24 * 60 * 60),
    );
}

/// Sweep `clipsync-verified-*` directories in `root` older than `max_age`.
///
/// Split from [`cleanup_stale_installer_copies`] so the age rule can be tested
/// without creating a directory really old enough to be swept.  Only entries
/// directly under `root` are considered, matching what [`private_installer_copy`]
/// creates; symlinks and anything not named like a private copy are left alone.
#[cfg(target_os = "windows")]
fn prune_installer_copies(
    root: &std::path::Path,
    now: std::time::SystemTime,
    max_age: std::time::Duration,
) {
    let Ok(entries) = std::fs::read_dir(root) else {
        return;
    };
    for entry in entries.flatten() {
        let name = entry.file_name();
        let Some(name) = name.to_str() else {
            continue;
        };
        if !name.starts_with("clipsync-verified-") {
            continue;
        }
        if !entry.file_type().map(|kind| kind.is_dir()).unwrap_or(false) {
            continue;
        }
        let Ok(modified) = entry.metadata().and_then(|meta| meta.modified()) else {
            continue;
        };
        if now
            .duration_since(modified)
            .is_ok_and(|age| age >= max_age)
        {
            let _ = std::fs::remove_dir_all(entry.path());
        }
    }
}

/// The updater plugin's signing key, as configured in `tauri.conf.json`.
///
/// `tauri_plugin_updater::Config` is public, but the plugin keeps its parsed
/// copy in private state; the same JSON is still in the app config under
/// `plugins.updater`, so it is deserialized from there rather than duplicated
/// here. `None` means this build has no verifiable key, which is a refusal, not
/// a fallback to trusting the file.
fn updater_pubkey(app: &tauri::AppHandle) -> Option<String> {
    let value = app.config().plugins.0.get("updater")?.clone();
    let config: tauri_plugin_updater::Config = serde_json::from_value(value).ok()?;
    (!config.pubkey.is_empty()).then_some(config.pubkey)
}

/// Decode the two base64-wrapped minisign texts, check *bytes* against the
/// release key, and return the signed file name and the version it carries.
///
/// The trusted comment is covered by minisign's global signature, so the
/// `file:` name -- and the version read out of it -- is as protected as the
/// payload.  That is what lets an offline host say "this is a newer release"
/// without a manifest.
/// The offline path keeps this stricter variant: only the signature is
/// available there, so the signed filename has to name a version itself.
#[allow(dead_code)]
fn verify_signed_release(
    bytes: &[u8],
    release_signature: &str,
    pubkey_b64: &str,
) -> Option<(String, String)> {
    let file_name = verify_signed_payload(bytes, release_signature, pubkey_b64)?;
    let version = version_in_name(&file_name)?;
    Some((file_name, version))
}

/// Verify *bytes* against a release signature and return the signed file name.
///
/// The name need not carry a version.  On macOS the updater payload is named
/// `ClipSync.app.tar.gz` and its signed trusted comment holds no dotted version
/// at all; the release it belongs to is named by the manifest (`update.version`)
/// or by the peer transfer, never by that filename.  Requiring a version here
/// is what made a peer-sent macOS update fall through to "open the folder"
/// instead of installing: the signature verified, then this function returned
/// None because it could not name a version, and the caller read that as a
/// mismatch.  The offline path, which has only the signature to go on, still
/// uses [`verify_signed_release`] and still requires the version.
fn verify_signed_payload(
    bytes: &[u8],
    release_signature: &str,
    pubkey_b64: &str,
) -> Option<String> {
    fn decoded(value: &str) -> Option<String> {
        base64::engine::general_purpose::STANDARD
            .decode(value)
            .ok()
            .and_then(|raw| String::from_utf8(raw).ok())
    }
    let public_key_text = decoded(pubkey_b64)?;
    let signature_text = decoded(release_signature)?;
    let public_key = PublicKey::decode(&public_key_text).ok()?;
    let signature = Signature::decode(&signature_text).ok()?;
    public_key.verify(bytes, &signature, true).ok()?;
    signed_file_name(signature.trusted_comment())
}

/// The basename minisign's signed trusted comment names (`...\tfile:<name>`).
fn signed_file_name(trusted_comment: &str) -> Option<String> {
    let after = trusted_comment.split("file:").nth(1)?;
    let raw = after.split_whitespace().next().unwrap_or(after).trim();
    let base = raw.rsplit(['/', '\\']).next().unwrap_or(raw).trim();
    (!base.is_empty()).then(|| base.to_string())
}

/// The first dotted version run in *name*, the way the sidecar reads its asset
/// names (`ClipSync_1.0.55_x64-setup.exe`).
fn version_in_name(name: &str) -> Option<String> {
    let bytes = name.as_bytes();
    let mut index = 0;
    while index < bytes.len() {
        if !bytes[index].is_ascii_digit() {
            index += 1;
            continue;
        }
        let start = index;
        let mut has_dot = false;
        while index < bytes.len() && (bytes[index].is_ascii_digit() || bytes[index] == b'.') {
            has_dot |= bytes[index] == b'.';
            index += 1;
        }
        let candidate = name[start..index].trim_end_matches('.');
        if has_dot && !candidate.is_empty() {
            return Some(candidate.to_string());
        }
    }
    None
}

/// The version an offline peer blob may install as.
///
/// Windows and Linux installers carry the version in the signed file name.
/// macOS's payload is named ``ClipSync.app.tar.gz`` and carries none — and the
/// sending peer's claim is not evidence: a paired peer could stage an old,
/// legitimately signed release (every past signature is public) and claim any
/// version for it, walking the reader silently back onto a build with known
/// holes.  The version must come from inside the signed bytes instead, so the
/// bundle's own Info.plist is read (see [`macos_payload_version`]).  A payload
/// whose version cannot be established is a manual install, never an automatic
/// downgrade.
fn offline_update_version(signed_name: &str, bytes: &[u8]) -> Option<semver::Version> {
    if let Some(signed) = version_in_name(signed_name) {
        return semver::Version::parse(&signed).ok();
    }
    #[cfg(unix)]
    {
        macos_payload_version(bytes)
    }
    #[cfg(not(unix))]
    {
        // Only macOS ships a version-less payload, and this build cannot
        // install one; nothing here may vouch for a version.
        let _ = bytes;
        None
    }
}

/// The version inside a macOS `.app.tar.gz`, from the bundle's Info.plist.
///
/// The plist is inside the signed bytes, so it is the one version statement
/// the release signature actually covers.  Tauri writes XML plists; a binary
/// plist (or any archive this cannot read) answers None and the install stays
/// manual — the same refusal a bad signature gets.
#[cfg(unix)]
fn macos_payload_version(bytes: &[u8]) -> Option<semver::Version> {
    use std::io::Read;
    let mut archive = tar::Archive::new(flate2::read::GzDecoder::new(bytes));
    for entry in archive.entries().ok()? {
        let mut entry = entry.ok()?;
        if entry.size() > 1_000_000 {
            continue;
        }
        let path = entry.path().ok()?.into_owned();
        let parts: Vec<_> = path.components().collect();
        if parts.len() != 3
            || !parts[0].as_os_str().to_str()?.ends_with(".app")
            || parts[1].as_os_str() != "Contents"
            || parts[2].as_os_str() != "Info.plist"
        {
            continue;
        }
        let mut text = String::new();
        entry.read_to_string(&mut text).ok()?;
        let key = "<key>CFBundleShortVersionString</key>";
        let rest = &text[text.find(key)? + key.len()..];
        let open = rest.find("<string>")? + "<string>".len();
        let close = open + rest[open..].find("</string>")?;
        return semver::Version::parse(rest[open..close].trim()).ok();
    }
    None
}

fn offline_signed_update(
    bytes: &[u8],
    release_signature: &str,
    pubkey_b64: &str,
    current: &semver::Version,
) -> Option<(String, String)> {
    let file_name = verify_signed_payload(bytes, release_signature, pubkey_b64)?;
    let version = offline_update_version(&file_name, bytes)?;
    (&version > current).then(|| (file_name, version.to_string()))
}

/// Whether a staged archive's transferred signature may authorise an offline install.
///
/// The sidecar publishes `verified = "release"` when the bytes matched the
/// published release digest, and `"peer_verified"` when they matched only the
/// sending device's digest.  Both are stronger than "unverified": the signature
/// is still checked against the embedded key below, so the release-digest case
/// must not be thrown away just because GitHub's manifest has become
/// unreachable between the download and the install.  That was the macOS
/// report: the peer transfer carried 408 signature bytes, the bytes had matched
/// the release digest, and this branch nevertheless opened Finder on every
/// attempt.
fn offline_install_is_authorised(verified: &str, signature: &str) -> bool {
    matches!(verified, "release" | "peer_verified") && !signature.is_empty()
}

/// The answer for a staged file this build will not install on its own: leave
/// it where the card can point at it and let the reader decide.
/// Tell the sidecar what this host decided about a staged update, so it reaches the log.
///
/// Every refusal below ends in `reveal_staged_update`, which opens the folder and explains nothing
/// afterwards: the reason exists only on a card the reader has already dismissed.  A real report --
/// "可以收到更新的压缩包，但只会弹出访达目录" -- therefore could not be diagnosed from the logs at all,
/// because the sidecar's log said only that the asset and the signature had been cached.
///
/// Best effort by design: a report that fails must never turn a working install into a reported
/// failure, and this runs on the path that is about to stop the sidecar anyway.
async fn note_install_decision(bridge: &Arc<Bridge>, stage: &str, detail: &str, version: &str) {
    let _ = bridge
        .call(
            "update.note_install",
            json!({"stage": stage, "detail": detail, "version": version}),
        )
        .await;
}

async fn reveal_staged_update(bridge: &Arc<Bridge>) -> Result<Value, BridgeError> {
    bridge.call("update.open_folder", json!({})).await?;
    Ok(json!({"ok": true, "installed": false, "reason": "manual"}))
}

/// Install bytes that have passed a release-signature check.
///
/// Windows runs a private copy instead of the staged path: the signature is
/// checked on the bytes in memory, and a peer that can stage another update
/// with the same name must not be able to swap the file between that check and
/// the spawn.  macOS and Linux use the plugin's own `install` while the online
/// manifest named the payload; offline (`online == None`) they install from
/// these bytes themselves, because the plugin exposes no install-from-bytes.
/// Only a signature-verified payload reaches that branch -- see
/// `offline_signed_update` -- and a payload this build cannot install is
/// revealed for the reader instead of being run.
async fn install_verified_update(
    app: &tauri::AppHandle,
    bridge: &Arc<Bridge>,
    bytes: &[u8],
    signed_name: &str,
    version: &str,
    online: Option<tauri_plugin_updater::Update>,
) -> Result<Value, BridgeError> {
    #[cfg(target_os = "windows")]
    {
        let _ = online;
        run_verified_installer(app, bridge, bytes, signed_name, version).await
    }
    #[cfg(not(target_os = "windows"))]
    {
        let Some(update) = online else {
            // Offline peer update: the caller has already checked the
            // transferred minisign signature and the version inside its trusted
            // comment, so these are the bytes to install.  There is no
            // unsigned/old-sender path -- the signature check is the only way
            // in -- and a payload this build cannot install is revealed, never
            // executed.
            return match offline_update::install_offline_from_bytes(bytes, signed_name) {
                Ok(()) => {
                    note_install_decision(
                        bridge,
                        "installing_offline",
                        &format!("swapped the bundle for {signed_name}; restarting"),
                        version,
                    )
                    .await;
                    bridge.stop().await;
                    emit_update_state(app, json!({"phase": "installing", "version": version}));
                    app.restart();
                }
                Err(err) => {
                    // The one that matters for "只会弹出访达目录": the swap itself failed, and this
                    // line says which way -- an archive that would not extract, a bundle that would
                    // not move, or a privileged swap that exited non-zero.
                    note_install_decision(
                        bridge,
                        "bundle_swap_failed",
                        &err.localized_message(),
                        version,
                    )
                    .await;
                    emit_update_state(
                        app,
                        json!({"phase": "failed", "error": err.localized_message()}),
                    );
                    reveal_staged_update(bridge).await
                }
            };
        };
        bridge.stop().await;
        emit_update_state(app, json!({"phase": "installing", "version": version}));
        if let Err(err) = update.install(bytes) {
            emit_update_state(app, json!({"phase": "failed", "error": err.to_string()}));
            recover_after_failed_update(app).await;
            return Err(BridgeError::new("UPDATE_INSTALL_ERROR", &err.to_string()));
        }
        // macOS/Linux only swap files here; bringing the new build up is ours.
        app.restart();
    }
}

/// Run the release installer from a private copy of the verified bytes.
#[cfg(target_os = "windows")]
async fn run_verified_installer(
    app: &tauri::AppHandle,
    bridge: &Arc<Bridge>,
    bytes: &[u8],
    signed_name: &str,
    version: &str,
) -> Result<Value, BridgeError> {
    if !is_runnable_installer(signed_name) {
        return reveal_staged_update(bridge).await;
    }
    // The private copy holds exactly the bytes that were checked (see
    // `private_installer_copy`), so a second staged transfer cannot swap the
    // file out from under the installer.
    let Ok(path) = private_installer_copy(bytes) else {
        return reveal_staged_update(bridge).await;
    };
    let result = run_staged_installer(app, bridge, &path.to_string_lossy(), version).await;
    if result.is_err() {
        if let Some(directory) = path.parent() {
            let _ = std::fs::remove_dir_all(directory);
        }
    }
    result
}

/// [`update_install_ready`]'s body: the one place a staged archive is installed.
///
/// Only the reader's click reaches this (`update_install_ready`), for an
/// archive they downloaded themselves or one a paired device sent; the bridge
/// forwards `ready` states and never installs them (see `bridge.rs`).
///
/// A staged archive is installed from the bytes already on this disk only after
/// it is tied to the release signing key.  With the manifest in reach that tie
/// is `update.signature`; with the manifest unreachable it is the signature the
/// peer transfer carried (`state.signature`), and a `release` or `peer_verified`
/// blob whose signed version is newer than this build may use it.  Everything else
/// -- no signature, a failing one, an older version, an old sender -- is only
/// revealed, never run.
async fn install_staged_update(
    app: &tauri::AppHandle,
    bridge: &Arc<Bridge>,
) -> Result<Value, BridgeError> {
    let status = bridge.call("update.status", json!({})).await?;
    let state = status.get("state").cloned().unwrap_or(Value::Null);
    let path = state
        .get("path")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_owned();
    let version = state
        .get("version")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_owned();
    let verified = state
        .get("verified")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_owned();
    let peer_signature = state
        .get("signature")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_owned();
    // The sidecar's own answer to "may this be installed", read rather than
    // inferred: that side is the one that checked the bytes, and a path that
    // has gone since it said so is the same refusal.
    if state.get("phase").and_then(Value::as_str) != Some("ready")
        || path.is_empty()
        || !std::path::Path::new(&path).is_file()
    {
        note_install_decision(
            bridge,
            "no_staged_update",
            &format!(
                "phase={:?} path={:?} exists={}",
                state.get("phase"),
                path,
                std::path::Path::new(&path).is_file()
            ),
            &version,
        )
        .await;
        return Err(BridgeError::new(
            "NOT_FOUND",
            "No verified update is staged",
        ));
    }
    let Some(pubkey) = updater_pubkey(app) else {
        note_install_decision(bridge, "no_embedded_key", "no updater public key in the bundle", &version).await;
        return reveal_staged_update(bridge).await;
    };
    match updater(app)?.check().await {
        Ok(Some(update)) => {
            let Ok(bytes) = tokio::fs::read(&path).await else {
                return reveal_staged_update(bridge).await;
            };
            let Some(signed_name) =
                verify_signed_payload(&bytes, &update.signature, &pubkey)
            else {
                note_install_decision(
                    bridge,
                    "manifest_signature_mismatch",
                    &format!(
                        "the staged bytes do not verify against the published {} signature ({} bytes staged)",
                        update.version,
                        bytes.len()
                    ),
                    &version,
                )
                .await;
                return reveal_staged_update(bridge).await;
            };
            let display_version = update.version.clone();
            install_verified_update(
                app,
                bridge,
                &bytes,
                &signed_name,
                &display_version,
                Some(update),
            )
            .await
        }
        Ok(None) => {
            if version == app.package_info().version.to_string() {
                Ok(json!({"ok": true, "installed": false, "reason": "up_to_date"}))
            } else {
                note_install_decision(
                    bridge,
                    "no_manifest_entry",
                    &format!(
                        "the manifest names no update, and the staged build {} is not the running {}",
                        version,
                        app.package_info().version
                    ),
                    &version,
                )
                .await;
                reveal_staged_update(bridge).await
            }
        }
        // Offline: the manifest is unreachable, which is exactly the case a
        // peer-sent blob exists for.  A blob that matched the release digest or
        // the sender's digest, and whose transferred signature verifies against
        // the embedded key with a newer version, may install; all else is manual.
        Err(err) => {
            if !offline_install_is_authorised(&verified, &peer_signature) {
                note_install_decision(
                    bridge,
                    "no_usable_signature",
                    &format!(
                        "manifest unreachable ({err}); verified={verified:?} signature_bytes={}",
                        peer_signature.len()
                    ),
                    &version,
                )
                .await;
                return reveal_staged_update(bridge).await;
            }
            let Ok(bytes) = tokio::fs::read(&path).await else {
                note_install_decision(bridge, "staged_file_unreadable", &path, &version).await;
                return reveal_staged_update(bridge).await;
            };
            let current = app.package_info().version.clone();
            let Some((signed_name, signed_version)) =
                offline_signed_update(&bytes, &peer_signature, &pubkey, &current)
            else {
                note_install_decision(
                    bridge,
                    "signature_or_version_refused",
                    &format!(
                        "the transferred signature did not verify against the embedded key, or its \
                         signed version is not newer than the running {current} ({} bytes staged)",
                        bytes.len()
                    ),
                    &version,
                )
                .await;
                return reveal_staged_update(bridge).await;
            };
            install_verified_update(app, bridge, &bytes, &signed_name, &signed_version, None).await
        }
    }
}

/// Whether a staged archive is one this process may run for the reader.
///
/// The shape test `run_staged_installer` makes, hoisted so the choice between
/// it and the plugin can be made before either runs.  Only the release's own
/// NSIS installer is that kind of file — the sidecar's asset matcher picked it,
/// and this is what re-checks that it still is one.
#[cfg_attr(not(target_os = "windows"), allow(dead_code))]
fn is_runnable_installer(path: &str) -> bool {
    cfg!(target_os = "windows") && path.to_ascii_lowercase().ends_with("-setup.exe")
}

#[cfg_attr(not(target_os = "windows"), allow(dead_code, unused_variables))]
/// Run the installer the sidecar staged, on the one platform where that is a
/// thing this process may do on the reader's behalf.
///
/// A Tauri NSIS payload is an installer a person would otherwise double-click,
/// so the same file can be run for them and the update finishes where the click
/// that started it, on the *other* machine, said it would.  A macOS `.dmg`, a
/// Linux `.deb` and an AppImage are not that: they are files a person opens and
/// acts on, and replacing a running bundle with one of them is what the plugin's
/// `.app.tar.gz` route does — a file the sidecar deliberately does not keep,
/// because it is not a file a person installs.  So everywhere else the folder is
/// revealed and the answer says the rest of the install is the reader's, which
/// is the card's existing manual wording rather than a spinner over nothing.
async fn run_staged_installer(
    app: &tauri::AppHandle,
    bridge: &Arc<Bridge>,
    path: &str,
    version: &str,
) -> Result<Value, BridgeError> {
    #[cfg(target_os = "windows")]
    {
        // Only the release's own installer, by shape: the sidecar's asset
        // matcher is what picked this file, and the one thing worth re-checking
        // before running something is that it is still that kind of file.
        if !path.to_ascii_lowercase().ends_with("-setup.exe") {
            let _ = bridge.call("update.open_folder", json!({})).await;
            return Ok(json!({"ok": true, "installed": false, "reason": "manual"}));
        }
        // The arguments the plugin passes for the install mode this app sets
        // (`passive`, in tauri.conf.json): a progress bar rather than the
        // installer's own pages, an upgrade rather than a fresh install, and the
        // relaunch at the end — which is the restart the user is promised, and
        // it comes from the installer rather than from here.
        //
        // **The sidecar is stopped first, and that order is the fix for "error
        // opening file for writing".**  It runs from the install directory in the
        // directory shape, and Windows locks a running process's image and every
        // DLL it loaded — 191 files inside `sidecar/`.  NSIS starts writing that
        // directory the moment it is spawned, so spawning it first meant writing
        // over files a live process held open for as long as `stop` took: up to
        // two seconds asking, twelve waiting, then a kill.
        //
        // The reason the old order existed still holds — a file that cannot be run
        // at all should be an error the card can show rather than the last thing a
        // half-torn-down app did — and it is still satisfied, because the process
        // that draws the card is this one.  What has been stopped is the sidecar,
        // and the card's message is about the installer.
        bridge.stop().await;
        emit_update_state(app, json!({"phase": "installing", "version": version}));
        let mut installer = std::process::Command::new(path);
        installer.args(["/P", "/UPDATE", "/R"]);
        // Hand this launch's arguments to the build the installer starts, the
        // way the updater plugin does for the installs it runs itself.  The
        // installer treats `/ARGS` as "the rest of the command line" and starts
        // the new app with it; without this an autostart launch
        // (`--from-autostart`) came back as an ordinary one and opened the main
        // window after the update.  `raw_arg` because the tail has to be one
        // pre-escaped string for NSIS, not args Rust would quote its own way.
        let current_args: Vec<std::ffi::OsString> = std::env::args_os().skip(1).collect();
        if let Some(tail) = nsis_forwarded_args(&current_args) {
            use std::os::windows::process::CommandExt;
            installer.raw_arg(tail);
        }
        let child = installer.spawn();
        let child = match child {
            Ok(child) => child,
            Err(err) => {
                emit_update_state(app, json!({"phase": "failed", "error": err.to_string()}));
                // The sidecar is already stopped (see above), and nothing else
                // will bring it back on its own.
                recover_after_failed_update(app).await;
                return Err(BridgeError::new("UPDATE_ERROR", &err.to_string()));
            }
        };
        drop(child);
        // Unreachable in practice, and for the reason the plugin exits here too:
        // the installer replaces the running executable and brings the new
        // version back up itself, and the file it is replacing is this one.
        std::process::exit(0);
    }
    #[cfg(not(target_os = "windows"))]
    {
        let _ = (app, version);
        let _ = bridge.call("update.open_folder", json!({})).await;
        Ok(json!({"ok": true, "installed": false, "reason": "manual"}))
    }
}

/// The SHA-256 digest of *bytes*, lowercase hex.
///
/// The unverified install re-checks the retained file against the digest the
/// sidecar published, so the bytes that are hashed are the bytes that get
/// installed — there is no second read a swap could land between.  Written out
/// here rather than pulled in as a crate: this is the only digest this host
/// computes, and a dependency for one comparison would make an update path wait
/// on a crate the updater plugin carries but does not lend.
fn sha256_hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(64);
    for byte in sha256_digest(bytes) {
        out.push_str(&format!("{byte:02x}"));
    }
    out
}

fn sha256_digest(bytes: &[u8]) -> [u8; 32] {
    let mut state: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];
    let mut blocks = bytes.chunks_exact(64);
    for block in &mut blocks {
        sha256_compress(&mut state, block);
    }
    // The final one or two blocks: the remainder, one set high bit, zero pad to
    // 56 bytes mod 64, then the message length in bits, big-endian.
    let tail = blocks.remainder();
    let mut padding = [0u8; 128];
    padding[..tail.len()].copy_from_slice(tail);
    padding[tail.len()] = 0x80;
    let filled = if tail.len() < 56 { 64 } else { 128 };
    padding[filled - 8..filled].copy_from_slice(&((bytes.len() as u64).wrapping_mul(8)).to_be_bytes());
    for block in padding[..filled].chunks_exact(64) {
        sha256_compress(&mut state, block);
    }
    let mut digest = [0u8; 32];
    for (index, word) in state.iter().enumerate() {
        digest[index * 4..index * 4 + 4].copy_from_slice(&word.to_be_bytes());
    }
    digest
}

fn sha256_compress(state: &mut [u32; 8], block: &[u8]) {
    // FIPS 180-4's constants: the first 32 bits of the fractional parts of the
    // cube roots of the first 64 primes, and the square-root ones in the state
    // initialisation above.
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
        0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
        0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
        0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
        0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
        0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
        0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];
    let mut words = [0u32; 64];
    for (index, word) in block.chunks_exact(4).enumerate() {
        words[index] = u32::from_be_bytes([word[0], word[1], word[2], word[3]]);
    }
    for index in 16..64 {
        let s0 = words[index - 15].rotate_right(7)
            ^ words[index - 15].rotate_right(18)
            ^ (words[index - 15] >> 3);
        let s1 = words[index - 2].rotate_right(17)
            ^ words[index - 2].rotate_right(19)
            ^ (words[index - 2] >> 10);
        words[index] = words[index - 16]
            .wrapping_add(s0)
            .wrapping_add(words[index - 7])
            .wrapping_add(s1);
    }
    let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h] = *state;
    for index in 0..64 {
        let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
        let ch = (e & f) ^ ((!e) & g);
        let temp1 = h
            .wrapping_add(s1)
            .wrapping_add(ch)
            .wrapping_add(K[index])
            .wrapping_add(words[index]);
        let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
        let maj = (a & b) ^ (a & c) ^ (b & c);
        let temp2 = s0.wrapping_add(maj);
        h = g;
        g = f;
        f = e;
        e = d.wrapping_add(temp1);
        d = c;
        c = b;
        b = a;
        a = temp1.wrapping_add(temp2);
    }
    state[0] = state[0].wrapping_add(a);
    state[1] = state[1].wrapping_add(b);
    state[2] = state[2].wrapping_add(c);
    state[3] = state[3].wrapping_add(d);
    state[4] = state[4].wrapping_add(e);
    state[5] = state[5].wrapping_add(f);
    state[6] = state[6].wrapping_add(g);
    state[7] = state[7].wrapping_add(h);
}

/// Whether a rejected candidate is an installer shape this platform can run.
///
/// The verified path answers this with a signature check, which is exactly what
/// a rejected candidate does not have, so the shape is the only thing left to
/// require: this platform's own artifact kind, by name and magic.  A `.dmg`, a
/// `.deb` on macOS or a macOS payload on Linux is revealed to the reader by the
/// verified path and is refused here for the same reason -- this build has no
/// way to install it.
#[cfg(target_os = "windows")]
fn unverified_installer_shape(name: &str, _bytes: &[u8]) -> bool {
    is_runnable_installer(name)
}

#[cfg(target_os = "macos")]
fn unverified_installer_shape(name: &str, bytes: &[u8]) -> bool {
    matches!(
        offline_update::classify_installer(bytes, name),
        offline_update::InstallerKind::MacAppTarGz
    )
}

#[cfg(target_os = "linux")]
fn unverified_installer_shape(name: &str, bytes: &[u8]) -> bool {
    matches!(
        offline_update::classify_installer(bytes, name),
        offline_update::InstallerKind::Deb
            | offline_update::InstallerKind::Rpm
            | offline_update::InstallerKind::AppImage
    )
}

#[cfg(not(any(target_os = "windows", target_os = "macos", target_os = "linux")))]
fn unverified_installer_shape(_name: &str, _bytes: &[u8]) -> bool {
    false
}

/// [`update_install_unverified`]'s body, so its refusals share one decision log.
///
/// Every check below is a refusal the card would otherwise have no account of,
/// and each records itself with [`note_install_decision`] before answering — the
/// same reason the verified installer logs its decisions: the reader's card is
/// dismissed, and the log is the only place left that says what happened.
async fn install_unverified_update(
    app: &tauri::AppHandle,
    bridge: &Arc<Bridge>,
) -> Result<Value, BridgeError> {
    let status = bridge.call("update.status", json!({})).await?;
    let state = status.get("state").cloned().unwrap_or(Value::Null);
    let phase = state.get("phase").and_then(Value::as_str).unwrap_or_default();
    let path = state.get("path").and_then(Value::as_str).unwrap_or_default().to_owned();
    let published_sha = state.get("sha256").and_then(Value::as_str).unwrap_or_default().to_owned();
    let rejection = state.get("rejection").and_then(Value::as_str).unwrap_or_default().to_owned();
    let peer = state.get("peer_id").and_then(Value::as_str).unwrap_or_default().to_owned();
    let version = state.get("version").and_then(Value::as_str).unwrap_or_default().to_owned();
    // The sidecar keeps `rejected` for a candidate that cannot be installed
    // automatically.  `ready` is the verified path's phase and is deliberately
    // not accepted here: the ordinary install commands are what it is for.
    if phase != "rejected" {
        note_install_decision(
            bridge,
            "unverified_no_candidate",
            &format!("phase={phase:?} path={path:?}"),
            &version,
        )
        .await;
        return Err(BridgeError::new(
            "NOT_FOUND",
            "No rejected update candidate is staged",
        ));
    }
    // The digest is the only reason this file may still be run: the sidecar
    // checked the bytes and kept them, so the host has to be looking at the same
    // bytes before it runs them.  A missing digest is the absence of a check,
    // not a pass.
    let exists = !path.is_empty() && std::path::Path::new(&path).is_file();
    if !exists || published_sha.is_empty() {
        note_install_decision(
            bridge,
            "unverified_candidate_gone",
            &format!(
                "phase={phase:?} path={path:?} exists={exists} digest_bytes={}",
                published_sha.len()
            ),
            &version,
        )
        .await;
        return Err(BridgeError::new(
            "NOT_FOUND",
            "The rejected update candidate is no longer on disk",
        ));
    }
    // Read once and hash what was read: the bytes the installer is handed are
    // the bytes the digest covered, so a swap between a check and a read has no
    // window here.
    let bytes = match tokio::fs::read(&path).await {
        Ok(bytes) => bytes,
        Err(err) => {
            note_install_decision(
                bridge,
                "unverified_candidate_unreadable",
                &format!("{path}: {err}"),
                &version,
            )
            .await;
            return Err(BridgeError::new(
                "UPDATE_INSTALL_ERROR",
                &format!("The retained update file could not be read: {err}"),
            ));
        }
    };
    let actual_sha = sha256_hex(&bytes);
    if !actual_sha.eq_ignore_ascii_case(&published_sha) {
        note_install_decision(
            bridge,
            "unverified_candidate_changed",
            &format!(
                "the retained file's digest is {actual_sha}, the sidecar published {published_sha}"
            ),
            &version,
        )
        .await;
        return Err(BridgeError::new(
            "UPDATE_INSTALL_ERROR",
            "The retained update file no longer matches the digest the sidecar checked it against",
        ));
    }
    let name = std::path::Path::new(&path)
        .file_name()
        .and_then(|name| name.to_str())
        .unwrap_or_default()
        .to_owned();
    if !unverified_installer_shape(&name, &bytes) {
        note_install_decision(
            bridge,
            "unverified_installer_shape_refused",
            &format!("{name:?} is not an installer this build can run"),
            &version,
        )
        .await;
        return Err(BridgeError::new(
            "UPDATE_INSTALL_ERROR",
            "The retained update is not an installer this build can run",
        ));
    }
    // The version has to come from the file itself, through the same helpers the
    // offline verified path uses.  The state's `version` is only what the sender
    // claimed -- an unauthenticated file must at least be shown not to be a
    // downgrade, and the sender's word is not evidence.
    let Some(candidate) = offline_update_version(&name, &bytes) else {
        note_install_decision(
            bridge,
            "unverified_version_unknown",
            &format!("{name:?} names no version this build can read"),
            &version,
        )
        .await;
        return Err(BridgeError::new(
            "UPDATE_INSTALL_ERROR",
            "The retained update does not name a version that can be checked against the running build",
        ));
    };
    let current = app.package_info().version.clone();
    if candidate <= current {
        note_install_decision(
            bridge,
            "unverified_version_refused",
            &format!("the retained update names {candidate}, the running build is {current}"),
            &version,
        )
        .await;
        return Err(BridgeError::new(
            "UPDATE_INSTALL_ERROR",
            "The retained update is not newer than the running build",
        ));
    }
    // The one line that says what is being done on purpose: a person accepted an
    // unverified file, and no signature check stands behind this install.
    note_install_decision(
        bridge,
        "unverified_user_approved",
        &format!(
            "the reader accepted the rejected candidate from {peer:?} \
             (rejection={rejection:?}, sha256={}...); installing {name} unverified",
            &actual_sha[..actual_sha.len().min(12)],
        ),
        &candidate.to_string(),
    )
    .await;
    install_unverified_bytes(app, bridge, &bytes, &name, &candidate.to_string()).await
}

/// Run the retained installer unverified, on the same platform code the verified
/// path uses.
///
/// Windows gets the private copy and the NSIS installer the verified path runs,
/// with the same `/P /UPDATE /R` arguments; the installer's relaunch is the
/// automatic restart, and this process exits.  macOS and Linux install from the
/// bytes already checked here, through the offline installer the verified peer
/// path uses (pkexec for deb/rpm, the AppImage swap, the .app bundle swap), and
/// restart on success.  A failure publishes `failed` and answers with an error;
/// the retained file stays where it is.
async fn install_unverified_bytes(
    app: &tauri::AppHandle,
    bridge: &Arc<Bridge>,
    bytes: &[u8],
    signed_name: &str,
    version: &str,
) -> Result<Value, BridgeError> {
    #[cfg(target_os = "windows")]
    {
        let _ = signed_name;
        // The private copy holds exactly the digest-checked bytes, so nothing can
        // swap the retained file between that check and the installer.
        let copy = private_installer_copy(bytes)
            .map_err(|err| BridgeError::new("UPDATE_INSTALL_ERROR", &err.message))?;
        let result = run_staged_installer(app, bridge, &copy.to_string_lossy(), version).await;
        if result.is_err() {
            if let Some(directory) = copy.parent() {
                let _ = std::fs::remove_dir_all(directory);
            }
        }
        // `run_staged_installer` has already published `failed` and brought the
        // sidecar back; the code the window sees names the step this command took.
        result.map_err(|err| BridgeError::new("UPDATE_INSTALL_ERROR", &err.message))
    }
    #[cfg(not(target_os = "windows"))]
    {
        if let Err(err) = offline_update::install_offline_from_bytes(bytes, signed_name) {
            note_install_decision(bridge, "unverified_bundle_swap_failed", &err.message, version)
                .await;
            emit_update_state(app, json!({"phase": "failed", "error": err.message}));
            return Err(BridgeError::new(
                "UPDATE_INSTALL_ERROR",
                &format!("The retained update could not be installed: {}", err.message),
            ));
        }
        note_install_decision(
            bridge,
            "unverified_installing_offline",
            &format!("swapped the bundle for {signed_name}; restarting"),
            version,
        )
        .await;
        bridge.stop().await;
        emit_update_state(app, json!({"phase": "installing", "version": version}));
        app.restart();
    }
}

/// The sources one update's installer may be fetched from, in order.
///
/// The manifest's URL comes first (the mirror, when the primary endpoint served
/// the manifest).  The same release asset on GitHub is the fallback for the
/// common "one Cloudflare edge IP is unreachable" failure: fetching the manifest
/// can succeed while the large download from the mirror does not.
fn update_download_urls(primary: &tauri::Url, version: &str) -> Vec<tauri::Url> {
    let mut urls = vec![primary.clone()];
    let Some(name) = primary
        .path_segments()
        .and_then(|segments| segments.last())
        .filter(|name| !name.is_empty())
    else {
        return urls;
    };
    // A version is interpolated into a path: accept only the semver-shaped
    // string the updater announced, so a malformed manifest cannot point at
    // another path on GitHub.
    if version.is_empty()
        || !version
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | '+'))
    {
        return urls;
    }
    if let Ok(fallback) = tauri::Url::parse(&format!(
        "{UPDATE_GITHUB_RELEASE_BASE}/v{version}/{}",
        update_github_asset_name(name, version)
    )) {
        if !urls.contains(&fallback) {
            urls.push(fallback);
        }
    }
    urls
}

/// The GitHub release asset's name for a mirror-manifest asset name.
///
/// The mirror renames macOS updater payloads to carry the version
/// (`ClipSync_1.4.2_x86_64.app.tar.gz`) so an immutable edge cache cannot serve
/// the previous build's bytes under a reused name.  GitHub keeps the original
/// versionless asset name (`ClipSync_x86_64.app.tar.gz`); every other asset the
/// manifest names already matches its GitHub name.
fn update_github_asset_name(name: &str, version: &str) -> String {
    let prefix = format!("ClipSync_{version}_");
    if name.starts_with(&prefix) && name.ends_with(".app.tar.gz") {
        return format!("ClipSync_{}", &name[prefix.len()..]);
    }
    name.to_string()
}

/// Run one download attempt against each source, retrying transient failures.
///
/// The returned tuple is `(bytes, last_error, attempts)`.  A signature failure
/// ends attempts at that source immediately: fetching the same stale or corrupt
/// bytes again cannot help, so the next source (GitHub) gets its chance.
async fn download_update_with_retries<F, Fut>(
    urls: &[tauri::Url],
    mut attempt: F,
) -> (Option<Vec<u8>>, String, usize)
where
    F: FnMut(tauri::Url) -> Fut,
    Fut: std::future::Future<Output = Result<Vec<u8>, String>>,
{
    let mut last_error = String::new();
    let mut attempts = 0usize;
    for url in urls {
        for attempt_no in 1..=UPDATE_DOWNLOAD_ATTEMPTS {
            attempts += 1;
            match attempt(url.clone()).await {
                Ok(bytes) => return (Some(bytes), String::new(), attempts),
                Err(err) => {
                    last_error = err;
                    // A signature failure is not a transport hiccup: another
                    // attempt at the same source would fetch the same bytes.
                    // Move on to the next source instead (a stale mirror can be
                    // fixed by the release asset on GitHub).
                    let terminal = last_error.to_ascii_lowercase().contains("signature");
                    if terminal || attempt_no == UPDATE_DOWNLOAD_ATTEMPTS {
                        break;
                    }
                    // Short backoff: a dropped connection or a refused edge IP
                    // is often gone a second later; long enough not to hammer
                    // the broker, short enough to stay inside the click.
                    tokio::time::sleep(Duration::from_millis(350 * attempt_no as u64)).await;
                }
            }
        }
    }
    (None, last_error, attempts)
}

/// Fetch *update*, keep the installer for the next device that needs it, and
/// replace this installation with it.
///
/// Split out of `update_install` because `update_install_ready` reaches an
/// install by a second route, and the order of the steps below is the whole of
/// the Windows caveat in that command's own note.
async fn fetch_and_install(
    app: &tauri::AppHandle,
    bridge: &Arc<Bridge>,
    update: tauri_plugin_updater::Update,
) -> Result<Value, BridgeError> {
    let version = update.version.clone();
    let asset_url = update.download_url.clone();

    // Fetch before anything is torn down, so a download that fails — the usual
    // cause being a signature that does not verify — leaves a running app.  The
    // callback reports each chunk's length and the response's Content-Length,
    // not progress and not a running total, so the total is ours to keep.
    //
    // The plugin's download is one attempt against the URL the manifest named,
    // and that URL is the mirror.  A single connection reset or an unreachable
    // Cloudflare edge IP therefore surfaced as "error decoding response body"
    // with no retry and no second source.  Retry the mirror, then fall back to
    // the same asset on the GitHub release; each attempt emits its own progress
    // from zero, so the card never sits at a percentage from a dead connection.
    let download_urls = update_download_urls(&asset_url, &version);
    let (downloaded_bytes, last_error, attempts) =
        download_update_with_retries(&download_urls, |url| {
            let mut candidate = update.clone();
            candidate.download_url = url;
            // Do not let a future plugin version copy the short manifest-lookup
            // timeout onto the download request.
            candidate.timeout = Some(UPDATE_DOWNLOAD_TIMEOUT);
            let progress_app = app.clone();
            let progress_version = version.clone();
            async move {
                let mut downloaded: u64 = 0;
                candidate
                    .download(
                        move |chunk, total| {
                            downloaded += chunk as u64;
                            let fraction = match total {
                                Some(total) if total > 0 => {
                                    (downloaded as f64 / total as f64).min(1.0)
                                }
                                _ => 0.0,
                            };
                            emit_update_state(
                                &progress_app,
                                json!({
                                    "phase": "downloading",
                                    "fraction": fraction,
                                    "downloaded": downloaded,
                                    "total": total.unwrap_or(0),
                                    "error": "",
                                    "version": progress_version,
                                    "path": "",
                                }),
                            );
                        },
                        || {},
                    )
                    .await
                    .map_err(|err| err.to_string())
            }
        })
        .await;
    let bytes = match downloaded_bytes {
        Some(bytes) => bytes,
        // Every exit path has to leave a terminal phase behind: the card draws
        // a progress bar for `downloading` and an error line for `failed`, and
        // nothing at all for a phase that never arrives.
        None => {
            let detail = format!(
                "{last_error} (after {attempts} attempt(s) across {} source(s))",
                download_urls.len()
            );
            emit_update_state(app, json!({"phase": "failed", "error": detail}));
            return Err(BridgeError::new("UPDATE_DOWNLOAD_ERROR", &detail));
        }
    };

    // Keep the installer and its manifest signature for the next device that
    // needs them, before the sidecar goes: this is the only moment the file
    // exists, and the only process that can read it is the one that is about to
    // be replaced.
    let asset_signature = update.signature.clone();
    keep_downloaded_installer(bridge, &asset_url, &asset_signature, &bytes).await;

    // The bytes are in hand and verified, so the sidecar's work is done and its
    // lock has to go before the installer takes over — the same order
    // `restart_app` uses, and on Windows the last moment it is possible.
    bridge.stop().await;
    emit_update_state(app, json!({"phase": "installing", "version": version}));

    if let Err(err) = update.install(&bytes) {
        emit_update_state(app, json!({"phase": "failed", "error": err.to_string()}));
        // Reached only where the install did not hand the process to the
        // installer: on Windows a successful one never returns.  The sidecar is
        // already stopped, so it has to be brought back here.
        recover_after_failed_update(app).await;
        return Err(BridgeError::new("UPDATE_INSTALL_ERROR", &err.to_string()));
    }
    // Unreachable on Windows: a successful install hands the process to the
    // installer, which brings the new version back up itself.  On macOS and
    // Linux the swap happened inside this process, so the restart is ours.
    app.restart();
}

#[tauri::command]
async fn open_data_folder(
    window: WebviewWindow,
    host: State<'_, Host>,
    which: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if !matches!(which.as_str(), "data" | "backups") {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid data folder"));
    }
    // The folder is chosen by the sidecar; no path crosses the boundary.
    host.bridge()
        .await?
        .call("data.open_folder", json!({"which": which}))
        .await
}

#[tauri::command]
async fn share_file_to_phone(
    window: WebviewWindow,
    host: State<'_, Host>,
    path: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    // A path the user picked in the host's own file dialog, so unlike the two
    // commands above it does cross the boundary.  The bound mirrors the
    // sidecar's own; whether the path is a regular file rather than a directory
    // or a device is decided there, next to the copy that needs it.
    if path.is_empty() || path.chars().count() > 4096 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid file path"));
    }
    host.bridge()
        .await?
        .call("companion.share_file", json!({"path": path}))
        .await
}

fn log_export_name(name: Option<&str>) -> Option<&str> {
    // Only a suggested file name for the save dialog — the destination itself
    // is whatever the user picks there. Separators and NUL are refused so a
    // crafted value cannot steer the dialog out of its directory.
    let name = name?;
    if name.is_empty()
        || name.chars().count() > 128
        || name.contains('/')
        || name.contains('\\')
        || name.contains('\0')
    {
        return None;
    }
    Some(name)
}

#[tauri::command]
async fn export_logs(
    window: WebviewWindow,
    host: State<'_, Host>,
    default_name: Option<String>,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    // The user picks the destination in a native save dialog; only then does
    // the sidecar copy its log there, so no WebView-supplied path is written to.
    let mut dialog = rfd::FileDialog::new()
        .add_filter(native_strings(&window).filter_log, &["log", "txt"]);
    if let Some(name) = log_export_name(default_name.as_deref()) {
        dialog = dialog.set_file_name(name);
    }
    let Some(path) = dialog.save_file() else {
        return Ok(json!({"cancelled": true}));
    };
    host.bridge()
        .await?
        .call("logs.export", json!({"dest": path.to_string_lossy()}))
        .await
}

#[tauri::command]
async fn companion_qr(window: WebviewWindow, host: State<'_, Host>) -> Result<Value, BridgeError> {
    authorize(&window)?;
    // The address (and its token) is built by the sidecar; the WebView only
    // renders what comes back.
    host.bridge().await?.call("companion.qr", json!({})).await
}

fn validate_about_target(target: &str) -> Result<(), BridgeError> {
    // Closed target list: the WebView names a target, never a URL.
    if !matches!(target, "homepage" | "releases" | "sponsor") {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid link target"));
    }
    Ok(())
}

#[tauri::command]
async fn open_about_link(
    window: WebviewWindow,
    host: State<'_, Host>,
    target: String,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    validate_about_target(&target)?;
    host.bridge()
        .await?
        .call("app.open_link", json!({"target": target}))
        .await
}

/// Put the window away, leaving the session running.
///
/// The window's own footer offers this rather than quitting: closing the window
/// already hides it to the tray and the tray carries 退出 ClipSync, so a
/// minimize is the one window action that was not reachable from inside the
/// window itself.
#[tauri::command]
async fn minimize_app(window: WebviewWindow) -> Result<(), BridgeError> {
    authorize(&window)?;
    window
        .minimize()
        .map_err(|_| BridgeError::new("WINDOW_ERROR", "Could not minimize the window"))
}

#[tauri::command]
async fn quit_app(
    window: WebviewWindow,
    app: tauri::AppHandle,
    host: State<'_, Host>,
) -> Result<(), BridgeError> {
    authorize(&window)?;
    if let Ok(bridge) = host.bridge().await {
        bridge.stop().await;
    }
    app.exit(0);
    Ok(())
}

/// Inject Ctrl/Cmd+V into the application that currently has the focus.
///
/// The caller has already put the clip on the clipboard through the sidecar
/// (`history.copy`); this command only performs the keystroke, so a failure
/// leaves the clip on the clipboard and the window can say "press it
/// yourself" instead of losing the content.
#[tauri::command]
async fn inject_paste(window: WebviewWindow) -> Result<Value, BridgeError> {
    authorize(&window)?;
    // Long enough for the sidecar's clipboard write to settle before the
    // keystroke asks the target application to read it; the window is not
    // painting during this call.
    let delay = Duration::from_millis(90);
    tauri::async_runtime::spawn_blocking(move || paste::inject_paste(delay))
        .await
        .map_err(|error| BridgeError::new("PASTE_FAILED", &error.to_string()))?
        .map_err(|error| BridgeError::new("PASTE_FAILED", &error))?;
    Ok(json!({"ok": true}))
}

/// Hide the main window and paste into the application the window manager
/// activates next.
///
/// The main window's "paste to the current app" menu entry: the clip is on the
/// clipboard already, the window hides itself, and the keystroke goes to
/// whatever was behind it.  A failure shows the window again — a toast about a
/// paste nobody saw would be worse than the clip staying on the clipboard.
#[tauri::command]
async fn hide_main_and_paste(
    window: WebviewWindow,
    app: tauri::AppHandle,
) -> Result<Value, BridgeError> {
    authorize(&window)?;
    if let Some(main) = app.get_webview_window("main") {
        let _ = main.hide();
    }
    let pasted = tauri::async_runtime::spawn_blocking(|| {
        std::thread::sleep(Duration::from_millis(120));
        paste::inject_paste(Duration::from_millis(0))
    })
    .await
    .map_err(|error| BridgeError::new("PASTE_FAILED", &error.to_string()))?;
    match pasted {
        Ok(()) => Ok(json!({"ok": true})),
        Err(message) => {
            if let Some(main) = app.get_webview_window("main") {
                let _ = main.show();
                let _ = main.set_focus();
            }
            Err(BridgeError::new("PASTE_FAILED", &message))
        }
    }
}

/// Show the quick-paste overlay from the main window (button, tray entry).
#[tauri::command]
fn open_quick_paste(window: WebviewWindow, app: tauri::AppHandle) -> Result<Value, BridgeError> {
    authorize(&window)?;
    open_quick_paste_for(app);
    Ok(json!({"ok": true}))
}

/// The settings the overlay needs to draw itself in the user's language.
#[tauri::command]
async fn quick_paste_settings(
    window: WebviewWindow,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize_quick_paste(&window)?;
    let settings = host.bridge().await?.call("settings.get", json!({})).await?;
    Ok(json!({
        "language": settings.get("language").and_then(Value::as_str).unwrap_or("zh-CN"),
        // The overlay is its own window and owns its own `data-theme`: without
        // this it could only follow the OS, so a user on the sepia/contrast
        // theme would get a differently coloured overlay.  `system` is the
        // fallback, which is what the shell itself uses for an unknown value.
        "appearance_mode": settings
            .get("appearance_mode")
            .and_then(Value::as_str)
            .unwrap_or("system"),
        "auto_paste_enabled": settings
            .get("auto_paste_enabled")
            .and_then(Value::as_bool)
            .unwrap_or(true),
    }))
}

/// Search history for the overlay through the same `history.list` the main
/// window uses, so the two result sets cannot drift.
#[tauri::command]
async fn quick_paste_list(
    window: WebviewWindow,
    host: State<'_, Host>,
    query: String,
    kind: String,
    limit: u32,
    sort: Option<String>,
    offset: u32,
) -> Result<Value, BridgeError> {
    authorize_quick_paste(&window)?;
    if offset > 1_000_000 {
        return Err(BridgeError::new(
            "VALIDATION_ERROR",
            "Invalid history offset",
        ));
    }
    let query: String = query.chars().take(512).collect();
    let kind = match kind.as_str() {
        "text" | "image" | "file" | "link" | "all" => kind,
        _ => "all".to_string(),
    };
    let sort = match sort.as_deref() {
        Some("oldest") => "oldest",
        _ => "newest",
    };
    let limit = limit.clamp(1, 100);
    host.bridge()
        .await?
        .call(
            "history.list",
            json!({"query": query, "offset": offset, "limit": limit, "kind": kind, "sort": sort}),
        )
        .await
}

/// Search the favourites library for the overlay.
///
/// The panel has a 收藏 mode for the same reason the history page has a
/// favourites page: the reader saved those clips to reach them quickly, and a
/// palette that only knows history makes them go back to the window.  It is a
/// separate command rather than a widened `list_favorites` because the overlay
/// gets its own narrow ACL (see `capabilities/quick-paste.json`).
#[tauri::command]
async fn quick_paste_favorites(
    window: WebviewWindow,
    host: State<'_, Host>,
    query: String,
    limit: u32,
) -> Result<Value, BridgeError> {
    authorize_quick_paste(&window)?;
    let query: String = query.chars().take(512).collect();
    let limit = limit.clamp(1, 100);
    host.bridge()
        .await?
        .call(
            "favorites.list",
            json!({"query": query, "group": "", "offset": 0, "limit": limit}),
        )
        .await
}

/// Copy the chosen favourite, hide the overlay, hand the focus back and paste.
/// Same contract as `quick_paste_choose`: a paste failure comes back as a
/// value with `copied: true`, because the clip is already on the clipboard.
#[tauri::command]
async fn quick_paste_choose_favorite(
    window: WebviewWindow,
    app: tauri::AppHandle,
    host: State<'_, Host>,
    favorite_id: String,
) -> Result<Value, BridgeError> {
    authorize_quick_paste(&window)?;
    if favorite_id.is_empty() || favorite_id.len() > 64 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid favourite"));
    }
    host.bridge()
        .await?
        .call("favorites.copy", json!({"favorite_id": favorite_id}))
        .await?;
    let origin = take_paste_origin(&app);
    let _ = window.hide();
    let pasted = tauri::async_runtime::spawn_blocking(move || {
        paste::restore_and_paste(origin, Duration::from_millis(0))
    })
    .await;
    match pasted {
        Ok(Ok(())) => Ok(json!({"ok": true})),
        Ok(Err(message)) => {
            let _ = window.show();
            let _ = window.set_focus();
            Ok(json!({"ok": false, "copied": true, "code": "PASTE_FAILED", "message": message}))
        }
        Err(error) => {
            let _ = window.show();
            let _ = window.set_focus();
            Ok(json!({
                "ok": false,
                "copied": true,
                "code": "PASTE_FAILED",
                "message": error.to_string(),
            }))
        }
    }
}

/// Copy the chosen clip, hide the overlay, hand the focus back and paste.
///
/// The overlay is an explicit paste surface: it is opened to paste, so the
/// `auto_paste_enabled` preference (which gates the direct `paste_N` shortcuts)
/// does not turn this into a "just copy" window.  When the keystroke fails the
/// overlay is shown again and the answer carries `copied: true`, which is the
/// signal that the clip is on the clipboard and the user should paste manually.
#[tauri::command]
async fn quick_paste_choose(
    window: WebviewWindow,
    app: tauri::AppHandle,
    host: State<'_, Host>,
    entry_id: String,
    plain: bool,
) -> Result<Value, BridgeError> {
    authorize_quick_paste(&window)?;
    if entry_id.is_empty() || entry_id.len() > 64 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid history entry"));
    }
    host.bridge()
        .await?
        .call(
            "history.copy",
            json!({"entry_id": entry_id, "plain_text": plain}),
        )
        .await?;
    let origin = take_paste_origin(&app);
    let _ = window.hide();
    let pasted = tauri::async_runtime::spawn_blocking(move || {
        paste::restore_and_paste(origin, Duration::from_millis(0))
    })
    .await;
    match pasted {
        Ok(Ok(())) => Ok(json!({"ok": true})),
        Ok(Err(message)) => {
            let _ = window.show();
            let _ = window.set_focus();
            Ok(json!({"ok": false, "copied": true, "code": "PASTE_FAILED", "message": message}))
        }
        Err(error) => {
            let _ = window.show();
            let _ = window.set_focus();
            Ok(json!({
                "ok": false,
                "copied": true,
                "code": "PASTE_FAILED",
                "message": error.to_string(),
            }))
        }
    }
}

/// Hide the overlay (Esc, or the window asked to close).
#[tauri::command]
fn quick_paste_close(
    window: WebviewWindow,
    app: tauri::AppHandle,
    restore_main: Option<bool>,
) -> Result<Value, BridgeError> {
    authorize_quick_paste(&window)?;
    let _ = window.hide();
    if let Some(state) = app.try_state::<QuickPastePinned>() {
        state.0.store(false, std::sync::atomic::Ordering::SeqCst);
    }
    let restore = restore_main.unwrap_or(false);
    let opened_from_main = app
        .try_state::<QuickPasteOpenedFromMain>()
        .map(|state| {
            let mut opened = state
                .0
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            let was = *opened;
            *opened = false;
            was
        })
        .unwrap_or(false);
    if restore && opened_from_main {
        if let Some(main) = app.get_webview_window("main") {
            let _ = main.show();
            let _ = main.set_focus();
        }
    }
    Ok(json!({"ok": true}))
}

/// The overlay's two window sizes: the full list, and a compact panel meant to
/// sit pinned in a corner while the reader works elsewhere.
const QUICK_PASTE_SIZES: [(f64, f64); 2] = [(760.0, 520.0), (480.0, 340.0)];

/// Width and height for the overlay in either shape, in logical pixels.
fn quick_paste_size(compact: bool) -> (f64, f64) {
    QUICK_PASTE_SIZES[usize::from(compact)]
}

/// The overlay's normal dismissal: losing focus hides it.  A pinned panel is
/// the one exception, and it is a property of this predicate rather than of the
/// event handler so the rule can be read (and tested) on its own.
fn overlay_hides_on_blur(pinned: bool) -> bool {
    !pinned
}

/// Pin the overlay open, or let it go back to dismissing itself on blur.
///
/// The pin is per showing: `open_quick_paste_for` clears it, and a close clears
/// it too, so a reader who pinned a panel once cannot find the overlay refusing
/// to go away on the next press of the shortcut.
#[tauri::command]
fn quick_paste_set_pinned(
    window: WebviewWindow,
    app: tauri::AppHandle,
    pinned: bool,
) -> Result<Value, BridgeError> {
    authorize_quick_paste(&window)?;
    if let Some(state) = app.try_state::<QuickPastePinned>() {
        state.0.store(pinned, std::sync::atomic::Ordering::SeqCst);
    }
    Ok(json!({"pinned": pinned}))
}

/// Switch the overlay between its two shapes, keeping it centred so a compact
/// panel never grows or shrinks off the edge of the screen.
#[tauri::command]
fn quick_paste_resize(window: WebviewWindow, compact: bool) -> Result<Value, BridgeError> {
    authorize_quick_paste(&window)?;
    let (width, height) = quick_paste_size(compact);
    window
        .set_size(tauri::LogicalSize::new(width, height))
        .map_err(|error| BridgeError::new("WINDOW_FAILED", &error.to_string()))?;
    let _ = window.center();
    Ok(json!({"compact": compact, "width": width, "height": height}))
}

/// Whether the caller may use the paste-fetch family.
///
/// Both windows may: the main window's history row starts a fetch and draws its
/// progress, and the quick-paste overlay starts one when the chosen row is a
/// file that lives on another device (and polls `list_transfers` for the
/// progress panel).  This is a two-window exception for three commands, not a
/// second main window: everything else still calls [`authorize`].
fn authorize_main_or_quick_paste(window: &WebviewWindow) -> Result<(), BridgeError> {
    if window.label() == "main" || window.label() == "quick-paste" {
        return Ok(());
    }
    Err(BridgeError::new(
        "PERMISSION_DENIED",
        "Command is restricted to the ClipSync windows",
    ))
}

/// Start fetching the files behind a remote-file history row.
///
/// The sidecar owns the transfer and the history rewrite; this command only
/// starts it and returns.  Progress, completion and failure arrive as
/// `transfer.progress` / `clip_files.paste_ready` / `clip_files.paste_failed`,
/// and the window injects the paste itself once the row is local again
/// (`quick_paste_choose` in the overlay, `hide_main_and_paste` from the main
/// window) — the sidecar deliberately does not press keys.
///
/// `confirmed` says the user already accepted the large-file prompt; the
/// sidecar answers `PASTE_CONFIRM_REQUIRED` when the size crossed the threshold
/// and the flag was absent.
#[tauri::command]
async fn prepare_paste_entry(
    window: WebviewWindow,
    host: State<'_, Host>,
    entry_id: String,
    confirmed: Option<bool>,
    as_archive: Option<bool>,
) -> Result<Value, BridgeError> {
    authorize_main_or_quick_paste(&window)?;
    if entry_id.is_empty() || entry_id.len() > 128 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid history entry"));
    }
    host.bridge()
        .await?
        .call(
            "transfers.prepare_paste",
            json!({
                "entry_id": entry_id,
                "confirmed": confirmed.unwrap_or(false),
                "as_archive": as_archive.unwrap_or(false),
            }),
        )
        .await
}

/// Abandon a prepared paste and clean up its transfer.
#[tauri::command]
async fn cancel_paste_entry(
    window: WebviewWindow,
    host: State<'_, Host>,
    entry_id: String,
) -> Result<Value, BridgeError> {
    authorize_main_or_quick_paste(&window)?;
    if entry_id.is_empty() || entry_id.len() > 128 {
        return Err(BridgeError::new("VALIDATION_ERROR", "Invalid history entry"));
    }
    host.bridge()
        .await?
        .call("transfers.cancel_paste", json!({"entry_id": entry_id}))
        .await
}

/// Whether this process was started by the login item rather than by the user.
///
/// The login item passes `--from-autostart`; the first launch keeps the window
/// hidden and only the tray is visible.  A manual launch (including a second
/// instance of an already-running background app) has no such argument and
/// shows the window as before.
fn is_autostart_launch<I, S>(args: I) -> bool
where
    I: IntoIterator<Item = S>,
    S: AsRef<std::ffi::OsStr>,
{
    args.into_iter().any(|arg| arg.as_ref() == "--from-autostart")
}

fn launched_from_autostart() -> bool {
    is_autostart_launch(std::env::args_os().skip(1))
}

fn show_main_window(app: &tauri::AppHandle) {
    // macOS: the Dock tile is put away while the window is (see the close
    // handler), and it has to come back before the window does — a window with
    // no Dock tile is one the user cannot get back to except from the tray.
    #[cfg(target_os = "macos")]
    let _ = app.set_dock_visibility(true);
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.show();
        let _ = window.unminimize();
        let _ = window.set_focus();
    }
}

/// Show the window and ask it to open one of its own surfaces.
///
/// The tray's window actions are the window's actions — sending a URL, settings,
/// exporting logs, checking for updates are the same four buttons.  A second
/// implementation in a second toolkit would be a second thing to keep in step,
/// so the tray asks the window to do it.
fn show_main_window_and(app: &tauri::AppHandle, event: &str) {
    use tauri::Emitter;
    show_main_window(app);
    let _ = app.emit_to("main", event, json!({}));
}

/// Open the quick-paste overlay, remembering who had the focus.
///
/// Two entry points share this: the `show_quick_paste` global shortcut (no
/// window of ours is in front, so the foreground recorded here is the target)
/// and the main window's own button/tray entry (the main window is in front,
/// so it is put away first — that is what makes the focus go back to the
/// application the user came from).
fn open_quick_paste_for(app: tauri::AppHandle) {
    tauri::async_runtime::spawn(async move {
        let mut opened_from_main = false;
        if let Some(main) = app.get_webview_window("main") {
            opened_from_main = main.is_focused().unwrap_or(false);
            if opened_from_main {
                let _ = main.hide();
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
        }
        if let Some(state) = app.try_state::<QuickPasteOpenedFromMain>() {
            *state
                .0
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner()) = opened_from_main;
        }
        let origin = paste::record_foreground();
        if let Some(state) = app.try_state::<PasteOrigin>() {
            *state
                .0
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner()) = origin;
        }
        // A previous paste hid ClipSync on macOS so the target could become
        // frontmost; bring the app back before showing this next overlay.
        paste::activate_app();
        // Each showing starts unpinned: the pin is about this look at the list,
        // not a property of the window that survives the shortcut press.
        if let Some(state) = app.try_state::<QuickPastePinned>() {
            state.0.store(false, std::sync::atomic::Ordering::SeqCst);
        }
        let existing = app.get_webview_window("quick-paste").is_some();
        match ensure_quick_paste_window(&app) {
            Ok(window) => {
                // A window that has already loaded is shown directly.  A
                // freshly built one shows itself from its page-load handler
                // instead, so the reader never sees an empty frameless frame
                // while the overlay's bundle is still parsing.
                if existing {
                    let _ = window.show();
                    let _ = window.set_focus();
                    // Showing an already-focused window (a pinned overlay, or
                    // a second press of the shortcut) emits no DOM `focus`
                    // event.  Tell the page this is a new opening: it resets
                    // the query/filters and the pin, matching the host's own
                    // pin reset above.
                    use tauri::Emitter;
                    let _ = app.emit_to("quick-paste", "quick-paste:open", json!({}));
                }
            }
            Err(error) => eprintln!("quick-paste window unavailable: {error}"),
        }
    });
}

/// Build the overlay the first time it is asked for, then reuse it.
///
/// Frameless, always on top and out of the taskbar: a transient search surface,
/// not a second main window.  It is built hidden and shows itself once the page
/// has finished loading — `open_quick_paste_for` only shows an already-loaded
/// window directly — so the first open cannot flash an empty frame.
fn ensure_quick_paste_window(app: &tauri::AppHandle) -> tauri::Result<WebviewWindow> {
    if let Some(window) = app.get_webview_window("quick-paste") {
        return Ok(window);
    }
    let window = tauri::WebviewWindowBuilder::new(
        app,
        "quick-paste",
        tauri::WebviewUrl::App("quick-paste.html".into()),
    )
    .title("ClipSync")
    .inner_size(760.0, 520.0)
    .decorations(false)
    .resizable(false)
    .always_on_top(true)
    .skip_taskbar(true)
    .shadow(true)
    .visible(false)
    .center()
    .on_page_load(|window, payload| {
        if payload.event() == tauri::webview::PageLoadEvent::Finished {
            let _ = window.show();
            let _ = window.set_focus();
        }
    })
    .build()?;
    // A transient overlay goes away when the user turns to another window.
    // The webview's own blur handler asks for the same thing, but a window
    // that lost focus can be denied that event (or lose it while the page is
    // rebuilding), and the reader is then left with a frameless panel they
    // cannot click away.  This is the host-side guarantee; it only hides a
    // window that really had the focus first, so the initial unfocused state
    // of a freshly created window cannot dismiss it.
    let had_focus = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let pinned = app
        .try_state::<QuickPastePinned>()
        .map(|state| state.0.clone())
        .unwrap_or_default();
    let hide_target = window.clone();
    window.on_window_event(move |event| {
        if let WindowEvent::Focused(focused) = event {
            if *focused {
                had_focus.store(true, std::sync::atomic::Ordering::SeqCst);
            } else if had_focus.swap(false, std::sync::atomic::Ordering::SeqCst)
                && overlay_hides_on_blur(pinned.load(std::sync::atomic::Ordering::SeqCst))
            {
                let _ = hide_target.hide();
            }
        }
    });
    Ok(window)
}

/// Whether the caller is the transfer progress panel.
///
/// A third window rather than a broader `authorize`: it may read the live
/// transfer list, read the few settings it draws and hide itself, and nothing
/// else.  Its capability file grants exactly those three commands.
fn authorize_transfer_progress(window: &WebviewWindow) -> Result<(), BridgeError> {
    if window.label() != "transfer-progress" {
        return Err(BridgeError::new(
            "PERMISSION_DENIED",
            "Command is restricted to the transfer-progress window",
        ));
    }
    Ok(())
}

/// The progress panel's shape, in logical pixels.  Compact: a title, a few
/// rows and the two-line note; more rows scroll rather than grow the window.
const TRANSFER_PROGRESS_SIZE: (f64, f64) = (400.0, 260.0);
/// Gap from the top/right screen edges, so a maximized window's close button
/// and scrollbar stay reachable behind the panel.
const TRANSFER_PROGRESS_MARGIN: f64 = 24.0;

/// Where the panel sits: the top-right corner of the monitor, inside the
/// margin.  Split from the builder so a unit test can pin the arithmetic —
/// physical monitor metrics are divided by the scale factor (the builder's
/// `position` takes logical pixels), a second monitor's origin is honoured,
/// and a monitor narrower than the panel clamps rather than landing off-screen.
fn transfer_progress_position(
    origin: (i32, i32),
    size: (u32, u32),
    scale: f64,
    width: f64,
) -> (f64, f64) {
    let scale = if scale.is_finite() && scale > 0.0 {
        scale
    } else {
        1.0
    };
    let left = origin.0 as f64 / scale;
    let top = origin.1 as f64 / scale;
    let screen_width = size.0 as f64 / scale;
    let x = (left + screen_width - width - TRANSFER_PROGRESS_MARGIN).max(left);
    (x, top + TRANSFER_PROGRESS_MARGIN)
}

/// Wall-clock milliseconds, for the age stamps on the progress feed.  A clock
/// before the epoch (or a broken one) reads as zero rather than panicking.
fn transfer_progress_now_ms() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|elapsed| elapsed.as_millis() as u64)
        .unwrap_or(0)
}

/// Lock a feed slot, recovering from a poisoned mutex (see `bridge.rs`).
fn lock_feed<T>(mutex: &std::sync::Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
}

/// Remember the part of a forwarded event that the panel's poll cannot rebuild
/// from `transfers.list`.
///
/// `chat.file.progress`/`chat.file.done` belong to the chat manager's own file
/// transfers, which never enter the file-transfer list; the
/// `clip_files.paste_progress` extracting phase covers unpacking a folder
/// after its download has already left the active list.  The event's own `at`
/// stamp lets a page that loads late — or one holding a stale row — tell how
/// old it is.  The two paste outcomes clear the extracting slot, so a panel
/// that is already showing drops the row at once instead of waiting out the
/// stale timeout.
pub(crate) fn note_transfer_progress_event(app: &tauri::AppHandle, value: &Value) {
    let Some(feed) = app.try_state::<TransferProgressFeed>() else {
        return;
    };
    record_transfer_progress_feed(&feed, value, transfer_progress_now_ms());
}

/// Fold one forwarded event into the panel's buffer.  Split from the state
/// lookup so a unit test can drive it without a running Tauri app.
fn record_transfer_progress_feed(feed: &TransferProgressFeed, value: &Value, now: u64) {
    let stamped = |mut data: Value| -> Value {
        if let Some(object) = data.as_object_mut() {
            object.insert("at".into(), json!(now));
            data
        } else {
            json!({"at": now})
        }
    };
    match value["name"].as_str() {
        Some("chat.file.progress") | Some("chat.file.done") => {
            *lock_feed(&feed.chat) = Some(stamped(value["data"].clone()));
        }
        Some("clip_files.paste_progress") => {
            let mut paste = lock_feed(&feed.paste);
            if value["data"]["phase"] == "extracting" {
                *paste = Some(stamped(value["data"].clone()));
            } else {
                *paste = None;
            }
        }
        Some("clip_files.paste_ready") | Some("clip_files.paste_failed") => {
            *lock_feed(&feed.paste) = None;
        }
        _ => {}
    }
}

/// The feed as the panel's poll reads it: one object per category, null when
/// there is nothing buffered.
fn transfer_progress_feed_snapshot(app: &tauri::AppHandle) -> Value {
    let Some(feed) = app.try_state::<TransferProgressFeed>() else {
        return json!({"chat": null, "paste": null});
    };
    json!({
        "chat": lock_feed(&feed.chat).clone(),
        "paste": lock_feed(&feed.paste).clone(),
    })
}

/// Drop everything buffered for the panel.  Called when the sidecar can no
/// longer answer `transfers.list`: a restarted or dead sidecar is not still
/// moving a file for us, and a stale chat row must not outlive it.
fn clear_transfer_progress_feed(app: &tauri::AppHandle) {
    if let Some(feed) = app.try_state::<TransferProgressFeed>() {
        *lock_feed(&feed.chat) = None;
        *lock_feed(&feed.paste) = None;
    }
}

/// Build the progress panel the first time a transfer event needs it, then
/// reuse it.
///
/// Frameless, always on top, out of the taskbar and never focusable: a
/// read-only progress surface, not a second main window.  Built hidden and
/// shown from its page-load hook when an event is already waiting, so the first
/// event cannot flash an empty frame.  `focusable(false)` is what keeps
/// `show()` from activating the panel on Windows (`WS_EX_NOACTIVATE`) and from
/// taking key focus on macOS/Linux — the reader's typing is never interrupted.
fn ensure_transfer_progress_window(app: &tauri::AppHandle) -> tauri::Result<WebviewWindow> {
    if let Some(window) = app.get_webview_window("transfer-progress") {
        return Ok(window);
    }
    let (width, height) = TRANSFER_PROGRESS_SIZE;
    let (x, y) = app
        .primary_monitor()
        .ok()
        .flatten()
        .map(|monitor| {
            let origin = monitor.position();
            let size = monitor.size();
            transfer_progress_position(
                (origin.x, origin.y),
                (size.width, size.height),
                monitor.scale_factor(),
                width,
            )
        })
        .unwrap_or((TRANSFER_PROGRESS_MARGIN, TRANSFER_PROGRESS_MARGIN));
    let window = tauri::WebviewWindowBuilder::new(
        app,
        "transfer-progress",
        tauri::WebviewUrl::App("transfer-progress.html".into()),
    )
    .title("ClipSync")
    .inner_size(width, height)
    .position(x, y)
    .decorations(false)
    .resizable(false)
    .always_on_top(true)
    .skip_taskbar(true)
    .shadow(true)
    .visible(false)
    .focusable(false)
    .focused(false)
    .on_page_load(|window, payload| {
        if payload.event() == tauri::webview::PageLoadEvent::Finished {
            match window.app_handle().try_state::<TransferProgressState>() {
                Some(state) => {
                    state.loaded.store(true, std::sync::atomic::Ordering::SeqCst);
                    if state.wanted.load(std::sync::atomic::Ordering::SeqCst) {
                        // show(), never set_focus(): the panel reports and gets
                        // out of the way.
                        let _ = window.show();
                    }
                }
                // The state is managed before the sidecar starts; showing here
                // is the safe fallback for a host whose setup changed.
                None => {
                    let _ = window.show();
                }
            }
        }
    })
    .build()?;
    Ok(window)
}

/// Ask the progress panel to appear for one forwarded event.
///
/// `wanted` is raised first so a page still loading shows itself from its
/// page-load hook; an already-loaded window is shown directly.  Neither path
/// calls `set_focus`, so showing the panel never moves focus away from the
/// application the reader is working in.
pub(crate) fn show_transfer_progress_for(app: &tauri::AppHandle) {
    let state = app.try_state::<TransferProgressState>();
    if let Some(state) = &state {
        state.wanted.store(true, std::sync::atomic::Ordering::SeqCst);
        state
            .last_show_ms
            .store(transfer_progress_now_ms(), std::sync::atomic::Ordering::SeqCst);
    }
    if let Some(window) = app.get_webview_window("transfer-progress") {
        let loaded = state
            .as_ref()
            .map(|state| state.loaded.load(std::sync::atomic::Ordering::SeqCst))
            .unwrap_or(false);
        if loaded {
            let _ = window.show();
        }
        return;
    }
    if let Err(error) = ensure_transfer_progress_window(app) {
        eprintln!("transfer-progress window unavailable: {error}");
    }
}

/// What the progress panel draws, and when to poll again.
///
/// One round trip: the live transfers (`transfers.list`, the same call the
/// Transfers page makes) plus the chat-file / folder-prep events that list
/// cannot carry.  The panel polls this while it is showing; the host pushes
/// only the forwarded events that wake it, so an idle panel is silent.
#[tauri::command]
async fn transfer_progress_state(
    window: WebviewWindow,
    app: tauri::AppHandle,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize_transfer_progress(&window)?;
    let feed = transfer_progress_feed_snapshot(&app);
    let transfers = match host.bridge().await {
        Ok(bridge) => bridge.call("transfers.list", json!({})).await,
        Err(error) => Err(error),
    };
    match transfers {
        Ok(transfers) => Ok(json!({
            "transfers": transfers,
            "feed": feed,
            "now": transfer_progress_now_ms(),
        })),
        Err(error) => {
            clear_transfer_progress_feed(&app);
            Err(error)
        }
    }
}

/// The few settings the panel draws in: its language, theme, and the retention
/// promise in its footer note.  Read once per showing.
#[tauri::command]
async fn transfer_progress_settings(
    window: WebviewWindow,
    host: State<'_, Host>,
) -> Result<Value, BridgeError> {
    authorize_transfer_progress(&window)?;
    let payload = host.bridge().await?.call("settings.get", json!({})).await?;
    // `settings.get` wraps the snapshot in `settings`; it is the same RPC the
    // main window reads, so the panel cannot show a different policy.
    let settings = payload.get("settings").unwrap_or(&payload);
    Ok(json!({
        "language": settings
            .get("language")
            .and_then(Value::as_str)
            .unwrap_or("zh-CN"),
        "appearance_mode": settings
            .get("appearance_mode")
            .and_then(Value::as_str)
            .unwrap_or("system"),
        "file_retention_days": settings
            .get("file_retention_days")
            .and_then(Value::as_u64)
            .unwrap_or(7),
        "clipboard_auto_fetch": settings
            .get("clipboard_auto_fetch")
            .and_then(Value::as_bool)
            .unwrap_or(true),
    }))
}

/// Hide the panel once it has nothing left to show.  Called by the panel
/// itself after a short grace, never by the user: the window has no controls.
/// Clearing `wanted` means the next event has to ask for it again.
///
/// `since` is the wall-clock ms of the last activity the page observed.  When
/// a newer event has already asked for the panel again (the host records that
/// in `last_show_ms`), the hide is refused and reports `hidden: false`: the
/// show and this hide were racing, and hiding here would leave a transfer
/// running behind a hidden window until its next event happened to show it.
#[tauri::command]
fn transfer_progress_hide(
    window: WebviewWindow,
    app: tauri::AppHandle,
    since: Option<u64>,
) -> Result<Value, BridgeError> {
    authorize_transfer_progress(&window)?;
    let state = app.try_state::<TransferProgressState>();
    let last_show_ms = state
        .as_ref()
        .map(|state| state.last_show_ms.load(std::sync::atomic::Ordering::SeqCst))
        .unwrap_or(0);
    if !may_hide_transfer_progress(last_show_ms, since) {
        return Ok(json!({"hidden": false, "stale": true}));
    }
    let _ = window.hide();
    if let Some(state) = &state {
        state.wanted.store(false, std::sync::atomic::Ordering::SeqCst);
    }
    Ok(json!({"hidden": true}))
}

/// Whether a hide request may proceed.
///
/// `since` is the page's last observed activity, `last_show_ms` the host's
/// time of the newest event that asked for the panel.  A show after that
/// activity means the two crossed in flight: the panel must stay up for the
/// transfer that just re-summoned it.  No `since` (an older page, or a
/// deliberate hide) is always allowed.
fn may_hide_transfer_progress(last_show_ms: u64, since: Option<u64>) -> bool {
    match since {
        Some(since) => last_show_ms <= since,
        None => true,
    }
}

/// Make a sound for an incoming chat message the reader asked to hear.
///
/// The sidecar owns the decision *whether* (sounds enabled in settings, the
/// peer not muted, an incoming text — see `LanRuntime._announce_chat`); this is
/// the other half, whether it would be heard.  A message that arrives while the
/// window is visible and focused is already on screen, so only a background
/// arrival rings.  The sound is spawned rather than played inline: the event
/// reader must not wait on `afplay`/`powershell` before it can read the next
/// frame.
pub(crate) fn alert_chat_notification(app: &tauri::AppHandle) {
    let (visible, focused) = app
        .get_webview_window("main")
        .map(|window| {
            (
                window.is_visible().unwrap_or(false),
                window.is_focused().unwrap_or(false),
            )
        })
        .unwrap_or((false, false));
    if should_play_chat_alert(visible, focused) {
        play_chat_alert();
    }
}

/// Whether an arriving message should make a sound.
fn should_play_chat_alert(window_visible: bool, window_focused: bool) -> bool {
    !(window_visible && window_focused)
}

/// The chime the app rings for a message.
///
/// Bundled rather than borrowed from the OS: the Windows system alert is the
/// two-tone "error" beep and macOS's Glass is an attention sound, neither of
/// which reads as "a message arrived".  This is a soft two-note bell, the same
/// on every platform.
static CHAT_CHIME: &[u8] = include_bytes!("../assets/notify.wav");

/// Where the chime is written for the platform players.
///
/// `afplay`, `SoundPlayer` and `paplay` all take a path, and an installed app
/// has no writable resource directory.  One fixed file is enough: the bytes
/// are checked before reuse, so a rebuild with a different chime replaces it,
/// and a normal launch does not rewrite it.  On macOS/Linux it lives in the
/// user's own cache directory, not the shared temp directory: a fixed name
/// there could be pre-created or symlinked by another local user, and the
/// write would follow the link onto a file of their choosing.  Windows'
/// %TEMP% is already per-user.
fn chat_chime_path() -> Option<std::path::PathBuf> {
    #[cfg(unix)]
    let dir = {
        let base = std::env::var_os("XDG_CACHE_HOME")
            .map(std::path::PathBuf::from)
            .or_else(|| {
                std::env::var_os("HOME").map(|home| std::path::PathBuf::from(home).join(".cache"))
            })?;
        base.join("clipsync")
    };
    #[cfg(not(unix))]
    let dir = std::env::temp_dir();
    std::fs::create_dir_all(&dir).ok()?;
    let path = dir.join("clipsync-notify.wav");
    let current = std::fs::read(&path).ok();
    if current.as_deref() == Some(CHAT_CHIME) {
        return Some(path);
    }
    std::fs::write(&path, CHAT_CHIME).ok()?;
    Some(path)
}

/// The system's own notification sound, for the rare case the bundled chime
/// could not be written to the temp directory.
fn play_system_alert() {
    #[cfg(target_os = "macos")]
    {
        let _ = std::process::Command::new("/usr/bin/afplay")
            .arg("/System/Library/Sounds/Glass.aiff")
            .spawn();
    }
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        let _ = std::process::Command::new("powershell")
            .args([
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "[System.Media.SystemSounds]::Asterisk.Play()",
            ])
            .creation_flags(CREATE_NO_WINDOW)
            .spawn();
    }
    #[cfg(target_os = "linux")]
    {
        let _ = std::process::Command::new("canberra-gtk-play")
            .args(["-i", "message"])
            .spawn();
    }
}

/// Play the chat chime with the platform's own audio player.
fn play_chat_alert() {
    let Some(chime) = chat_chime_path() else {
        play_system_alert();
        return;
    };
    #[cfg(target_os = "macos")]
    {
        let _ = std::process::Command::new("/usr/bin/afplay")
            .arg(&chime)
            .spawn();
    }
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        // CREATE_NO_WINDOW: no console flashes behind a tray app.
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        let script = format!(
            "(New-Object System.Media.SoundPlayer '{}').Play()",
            chime.to_string_lossy().replace('\'', "''")
        );
        let _ = std::process::Command::new("powershell")
            .args(["-NoProfile", "-NonInteractive", "-Command", &script])
            .creation_flags(CREATE_NO_WINDOW)
            .spawn();
    }
    #[cfg(target_os = "linux")]
    {
        let played = std::process::Command::new("paplay")
            .arg(&chime)
            .spawn()
            .is_ok();
        if !played {
            let _ = std::process::Command::new("aplay")
                .args(["-q"])
                .arg(&chime)
                .spawn();
        }
    }
}

#[cfg(test)]
mod alert_tests {
    use super::{hotkey_owned_by_window, should_play_chat_alert, CHAT_CHIME};

    /// A background arrival rings; the message the reader is looking at does
    /// not.  Both halves matter: ringing over a focused window is noise, and
    /// staying silent for a hidden one is the reported bug.
    #[test]
    fn a_chat_alert_rings_only_when_the_window_is_not_in_front() {
        assert!(should_play_chat_alert(false, false));
        assert!(should_play_chat_alert(false, true));
        assert!(should_play_chat_alert(true, false));
        assert!(!should_play_chat_alert(true, true));
    }

    /// `Ctrl+1` is the window's own page chord and the default binding for
    /// "copy the first clip".  While the window has focus only one of them can
    /// be true, and it is the one the key has always meant there.
    #[test]
    fn a_paste_shortcut_stands_down_while_the_window_has_focus() {
        assert!(hotkey_owned_by_window("paste_1", true));
        assert!(hotkey_owned_by_window("paste_9", true));
        assert!(hotkey_owned_by_window("paste_plain", true));
        // Everything else the window has no chord for, and a window in front
        // is not a reason to refuse it.
        assert!(!hotkey_owned_by_window("toggle_monitor", true));
        assert!(!hotkey_owned_by_window("show_window", true));
        // The point of a global hotkey: another application in front.
        assert!(!hotkey_owned_by_window("paste_1", false));
    }

    /// The bundled sound is a real WAV the platform players can open: a typo in
    /// the include path or a truncated asset would otherwise only surface as
    /// silence on a user's machine.
    #[test]
    fn the_chat_chime_is_a_wav_file() {
        assert!(CHAT_CHIME.len() > 10_000);
        assert_eq!(&CHAT_CHIME[0..4], b"RIFF");
        assert_eq!(&CHAT_CHIME[8..12], b"WAVE");
    }
}

/// Run one sidecar call from the tray.
///
/// The tray is not a window: there is no `invoke` to carry a rejection back to,
/// so a failure has no dialog of its own.  What it has instead is the state
/// refresh that follows every attempt — a rejected toggle leaves the checkbox
/// where the sidecar says it is, and a rejected pause leaves the submenu on its
/// presets.  The control snapping back is the report, which is also how the
/// legacy tray showed it.
fn tray_call(app: &tauri::AppHandle, method: &str, params: Value) {
    let app = app.clone();
    let method = method.to_owned();
    tauri::async_runtime::spawn(async move {
        let Some(host) = app.try_state::<Host>() else {
            return;
        };
        if let Ok(bridge) = host.bridge().await {
            let _ = bridge.call(&method, params).await;
        }
        // On success this races the event the sidecar already published, and
        // the gate collapses the two into one refresh; on failure it is the only
        // refresh there will be, which is the point.
        tray::refresh(&app).await;
    });
}

fn main() {
    let app = tauri::Builder::default()
        // The main window is created hidden (tauri.conf.json) so the first
        // pixels the user sees are the page's own boot frame rather than a
        // blank WebView surface.  Show it once the page has finished painting;
        // the setup fallback shows it anyway after a few seconds if the page
        // never gets there.
        .on_page_load(|webview, payload| {
            if webview.label() == "main"
                && payload.event() == tauri::webview::PageLoadEvent::Finished
                && !launched_from_autostart()
            {
                let window = webview.window();
                let _ = window.show();
                let _ = window.set_focus();
            }
        })
        .plugin(
            tauri_plugin_autostart::Builder::new()
                .app_name("ClipSync")
                .args(["--from-autostart"])
                .build(),
        )
        // Registered for the Rust side only: this window is given no updater
        // permission, so the plugin's own commands stay unreachable from the
        // WebView and every update goes through `update_install` below.
        .plugin(tauri_plugin_updater::Builder::new().build())
        // Global hotkeys.  Registered empty: the bindings live in the sidecar's
        // config and reach the host only once the window has read them (see
        // `set_hotkeys`), so a press before that is mapped to nothing rather
        // than to a default the user never chose.
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, shortcut, event| {
                    // A release fires too: acting on both would paste twice
                    // for every key held longer than an instant.
                    if event.state() != ShortcutState::Pressed {
                        return;
                    }
                    let action = match app.try_state::<Hotkeys>() {
                        Some(state) => hotkey_map(&state).get(shortcut).cloned(),
                        None => None,
                    };
                    match action.as_deref() {
                        // Raised here rather than in the webview: the binding
                        // exists to reach a window that is hidden or a page
                        // that is busy, and neither can answer a round trip
                        // through JS.
                        Some("show_window") => show_main_window(app),
                        // The overlay's window is created in Rust, so the
                        // shortcut has to be answered there as well: a hidden
                        // webview cannot open a window it does not own.
                        Some("show_quick_paste") => open_quick_paste_for(app.clone()),
                        Some(other) => {
                            let focused = app
                                .get_webview_window("main")
                                .and_then(|window| window.is_focused().ok())
                                .unwrap_or(false);
                            if !hotkey_owned_by_window(other, focused) {
                                let _ = app.emit("hotkey", other.to_string());
                            }
                        }
                        None => {}
                    }
                })
                .build(),
        )
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            show_main_window(app);
        }))
        .plugin(
            // The window opens where it was left, at the size it was left, the
            // way the legacy dashboard did — it wrote its own geometry to
            // `dashboard_geometry.json` and put it back when that geometry was
            // still on a screen.  Position and size only: visibility is
            // deliberately not remembered, because closing this window hides it
            // rather than destroying it, and a shell that restored "hidden"
            // would start with no way in but the tray.
            tauri_plugin_window_state::Builder::default()
                .with_state_flags(
                    tauri_plugin_window_state::StateFlags::POSITION
                        | tauri_plugin_window_state::StateFlags::SIZE,
                )
                .build(),
        )
        .setup(|app| {
            // A successful update runs its installer from a private copy in
            // `%TEMP%` that it cannot delete before exiting (the installer is
            // still reading it).  Sweep copies old enough that no installer can
            // still be running from them.
            #[cfg(target_os = "windows")]
            cleanup_stale_installer_copies();
            // Managed before the sidecar starts: the bridge's reader task
            // raises `wanted` and buffers chat/prep events the moment the first
            // transfer frame arrives, which can race the rest of setup.
            app.manage(TransferProgressState::default());
            app.manage(TransferProgressFeed::default());
            let host = Host {
                bridge: Arc::new(Mutex::new(Slot::Idle)),
                app: app.handle().clone(),
                settings_update: Mutex::new(()),
            };
            // Spawn only, without waiting for readiness. Record the result before
            // exit handling can run, including a launch failure, which is cached
            // so no command respawns it until the window asks for a retry.
            if let Err(error) = tauri::async_runtime::block_on(host.bridge()) {
                // The message travels with the code. Emitting the code alone
                // left the renderer to fall back to a generic "background
                // process is unavailable", throwing away the one part that
                // says *what* failed -- the file that could not be launched
                // being the case worth knowing.
                emit_sidecar_state(
                    app.handle(),
                    json!({
                        "state":"failed",
                        "error": error.code,
                        "message": error.message,
                        "retryable": error.retryable,
                    }),
                );
            }
            app.manage(host);
            app.manage(Hotkeys::default());
            app.manage(PasteOrigin(std::sync::Mutex::new(None)));
    app.manage(QuickPasteOpenedFromMain::default());
    app.manage(QuickPastePinned::default());
            // Built in the source language; `tray::refresh` below relabels it
            // from the saved setting as soon as the sidecar can answer.
            let tray_menu = tray::TrayMenu::build(app.handle(), i18n::DEFAULT_LOCALE)?;
            // The tray icon owns a handle to the same menu this host keeps
            // mutating; nothing rebuilds or swaps it.
            let menu = tray_menu.menu().clone();
            app.manage(tray_menu);
            app.manage(tray::RefreshGate::default());
            app.manage(i18n::CurrentLocale::default());
            // The main window is created hidden (tauri.conf.json) so the first
            // pixels the user sees are the page's own boot frame, not a blank
            // WebView surface.  Show it once the page has finished loading; the
            // timeout is a safety net for a page that never gets there, because
            // the tray is then the only way back in.
            if let Some(main) = app.get_webview_window("main") {
                // A login item is a background start: no window, no Dock tile.
                // The tray and the single-instance callback are the way back in.
                if launched_from_autostart() {
                    #[cfg(target_os = "macos")]
                    let _ = app.handle().set_dock_visibility(false);
                } else {
                    // Safety net only: the app-level page-load hook shows the window
                    // as soon as its page has painted; a page that never finishes
                    // would otherwise leave the process running with nothing but a
                    // tray, and no window to ask about it.
                    tauri::async_runtime::spawn(async move {
                        tokio::time::sleep(Duration::from_secs(4)).await;
                        if !main.is_visible().unwrap_or(true) {
                            let _ = main.show();
                        }
                    });
                }
            }
            let icon = app.default_window_icon().cloned()
                .ok_or_else(|| std::io::Error::other("Missing ClipSync tray icon"))?;
            let _tray = tauri::tray::TrayIconBuilder::with_id("clipsync")
                .icon(icon)
                .tooltip("ClipSync")
                .menu(&menu)
                .show_menu_on_left_click(false)
                .on_tray_icon_event(|tray, event| {
                    if matches!(event, tauri::tray::TrayIconEvent::Click {
                        button: tauri::tray::MouseButton::Left,
                        button_state: tauri::tray::MouseButtonState::Up,
                        ..
                    }) {
                        show_main_window(tray.app_handle());
                    }
                })
                .on_menu_event(|app, event| match event.id().as_ref() {
                    // The sync switch: the OS has already flipped the checkbox,
                    // so the sidecar is told what the user now sees rather than
                    // the other way round.
                    tray::ID_SYNC_TOGGLE => {
                        let enabled = app
                            .try_state::<tray::TrayMenu>()
                            .map(|menu| menu.sync_checked())
                            .unwrap_or(false);
                        tray_call(app, "sync.set_enabled", json!({"enabled": enabled}));
                    }
                    tray::ID_PAUSE_15 => tray_call(app, "sync.pause", json!({"minutes": 15})),
                    tray::ID_PAUSE_30 => tray_call(app, "sync.pause", json!({"minutes": 30})),
                    tray::ID_PAUSE_60 => tray_call(app, "sync.pause", json!({"minutes": 60})),
                    tray::ID_RESUME => tray_call(app, "sync.resume", json!({})),
                    tray::ID_SHOW => show_main_window(app),
                    tray::ID_QUICK_PASTE => open_quick_paste_for(app.clone()),
                    tray::ID_SEND_URL => show_main_window_and(app, "ui:send-url"),
                    tray::ID_QR => show_main_window_and(app, "ui:qr"),
                    tray::ID_SETTINGS => show_main_window_and(app, "ui:settings"),
                    tray::ID_EXPORT_LOGS => show_main_window_and(app, "ui:export-logs"),
                    tray::ID_CHECK_UPDATE => show_main_window_and(app, "ui:check-update"),
                    tray::ID_ABOUT => show_main_window_and(app, "ui:about"),
                    tray::ID_QUIT => app.exit(0),
                    // A recent clip: put it back on the clipboard without
                    // opening the window, which is the whole point of the
                    // submenu.  The row carries the entry id and nothing else —
                    // the payload never leaves the sidecar to reach the menu, so
                    // the click names a row rather than carrying its text.
                    other if other.starts_with(tray::ID_RECENT_PREFIX) => {
                        let entry_id = other[tray::ID_RECENT_PREFIX.len()..].to_owned();
                        tray_call(app, "history.copy", json!({"entry_id": entry_id}));
                    }
                    _ => {}
                })
                .build(app)?;
            // The saved language lives in the sidecar, so the tray catches up
            // once the bridge is reachable instead of blocking startup.
            let handle = app.handle().clone();
            tauri::async_runtime::spawn(async move { tray::refresh(&handle).await });
            // The pause countdown is the one label no event can announce.
            tray::spawn_ticker(app.handle().clone());
            // Apply the saved launch-at-login preference on every start, not
            // only when the settings page is saved.  It is on by default (v6),
            // so a fresh install is there after a reboot without a visit to
            // settings; a failure (a dev build, a policy-managed machine) only
            // means this session does not register it, never that startup fails.
            let autostart_handle = app.handle().clone();
            tauri::async_runtime::spawn(async move {
                let bridge = match autostart_handle.state::<Host>().bridge().await {
                    Ok(bridge) => bridge,
                    Err(_) => return,
                };
                let settings = match bridge.call("settings.get", json!({})).await {
                    Ok(settings) => settings,
                    Err(_) => return,
                };
                let enabled = settings
                    .get("settings")
                    .and_then(|value| value.get("auto_start"))
                    .and_then(Value::as_bool)
                    .unwrap_or(true);
                let _ = configure_autostart(&autostart_handle, enabled);
            });
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            get_app_status,
            list_devices,
            scan_devices,
            companion_status,
            configure_companion,
            companion_remote_status,
            companion_remote_configure,
            companion_remote_qr,
            phone_chat_list,
            phone_chat_send,
            phone_chat_read,
            get_settings,
            set_hotkeys,
            update_settings,
            translate_text,
            ai_profiles,
            update_ai_profiles,
            ai_inventory,
            ai_preview,
            ai_pull,
            ai_local,
            autostart_status,
            list_transfers,
            send_files,
            choose_file,
            choose_files,
            choose_folder,
            choose_save_file,
            transfer_action,
            cancel_all_transfers,
            clear_transfer_history,
            start_speed_test,
            request_entry_files,
            list_chat_devices,
            list_chat_sessions,
            set_chat_muted,
            set_device_sync,
    set_device_receive_sync,
            list_chat_messages,
            open_chat_file,
            reveal_chat_file,
            invite_chat,
            chat_action,
            accept_chat_invite,
            decline_chat_invite,
            mark_chat_read,
            close_chat,
            send_chat_text,
            resend_chat_text,
            delete_chat_message,
            chat_typing,
            send_chat_file,
            chat_file_action,
            list_backups,
            create_backup,
            restore_backup,
            export_history,
            import_history,
            list_history,
            unlock_app,
            delete_history,
            set_history_pinned,
            batch_pin_history,
            batch_delete_history,
            batch_delete_favorites,
            clear_history,
            batch_favorite_history,
            export_favorites,
            import_favorites,
            start_pairing,
            confirm_pairing,
            reject_pairing,
            unpair_device,
            internet_pairing_status,
            internet_pairing_generate,
            internet_pairing_test,
            internet_pairing_enter,
            internet_pairing_rename,
            internet_pairing_unpair,
            relay_delivery_status,
            set_device_note,
            connect_device,
            disconnect_device,
            manual_connect,
            offer_device_update,
            fetch_device_update,
            collect_device_log,
            collect_all_logs,
            open_logs_folder,
            forget_device,
            restore_device,
            purge_device,
            test_device,
            device_certs,
            device_retrust,
            send_url,
            push_text,
            discovery_status,
            set_discovery_enabled,
            set_discovery_visible,
            set_sync_enabled,
            pause_sync,
            resume_sync,
            copy_history,
            copy_text,
            get_overview,
            read_history_text,
            preview_history_entry,
            open_history_link,
            list_favorites,
            get_favorite,
            add_favorite,
            update_favorite,
            reorder_favorites,
            delete_favorite,
            copy_favorite,
            sync_favorites,
            create_favorite_group,
            rename_favorite_group,
            delete_favorite_group,
            read_logs,
            restart_app,
            restart_sidecar,
            recover_data_dir,
            factory_reset,
            diagnostics_report,
            diagnostics_request,
            macos_permission_status,
            update_check,
            update_status,
            update_download,
            update_open_folder,
            update_install,
            update_install_ready,
            update_install_unverified,
            open_data_folder,
            share_file_to_phone,
            export_logs,
            open_about_link,
            companion_qr,
            minimize_app,
            inject_paste,
            hide_main_and_paste,
            open_quick_paste,
            quick_paste_list,
            quick_paste_choose,
            quick_paste_favorites,
            quick_paste_choose_favorite,
            quick_paste_close,
            quick_paste_set_pinned,
            quick_paste_resize,
            quick_paste_settings,
            prepare_paste_entry,
            cancel_paste_entry,
            transfer_progress_state,
            transfer_progress_settings,
            transfer_progress_hide,
            quit_app,
        ])
        .build(tauri::generate_context!())
        .expect("Could not initialize ClipSync desktop");
    app.run(|handle, event| {
        match event {
            tauri::RunEvent::WindowEvent { label, event, .. } if label == "main" => match event {
                WindowEvent::CloseRequested { api, .. } => {
                    if let Some(window) = handle.get_webview_window("main") {
                        api.prevent_close();
                        let _ = window.hide();
                        // macOS: a hidden window under the default (Regular)
                        // activation policy leaves its Dock tile behind, so the
                        // app looks open but clicking the tile brings nothing.
                        // The tray is the one way back in; access them from the
                        // menu bar and the tile disappears with the window.
                        #[cfg(target_os = "macos")]
                        let _ = handle.set_dock_visibility(false);
                    }
                }
                _ => {}
            },
            // macOS asks the running application to reopen when its Dock icon is
            // clicked (or the system re-activates it).  The window was hidden,
            // not destroyed, so that request becomes "show it again".
            #[cfg(target_os = "macos")]
            tauri::RunEvent::Reopen { .. } => show_main_window(handle),
            tauri::RunEvent::Exit => {
                tauri::async_runtime::block_on(handle.state::<Host>().stop_bridge());
            }
            _ => {}
        }
    });
}

/// Install a signature-verified update from bytes on the platforms whose
/// updater plugin has no public install-from-bytes.
///
/// The online path (`install_verified_update` with `Some(update)`) keeps using
/// the plugin's own `install`; this module is reached only with `None`, after
/// `offline_signed_update` has checked the transferred minisign signature and
/// the version inside its trusted comment.  There is deliberately no unsigned
/// fallback: an old sender's file is revealed, never run.
///
/// The archive handling itself is target-split on purpose.  `tar` is a
/// unix-only dependency (see `Cargo.toml`), because that is where the plugin
/// already needs it and Windows has no .app/AppImage payload to unpack; the
/// classification, bundle lookup and path-safety checks below are plain
/// functions so the Windows tests can still exercise them.
mod offline_update {
    #![allow(dead_code)]

    use std::path::{Component, Path, PathBuf};

    use super::BridgeError;

    const GZIP_MAGIC: [u8; 2] = [0x1f, 0x8b];
    const DEB_MAGIC: &[u8] = b"!<arch>\n";
    const RPM_MAGIC: [u8; 4] = [0xed, 0xab, 0xee, 0xdb];
    const ELF_MAGIC: [u8; 4] = [0x7f, b'E', b'L', b'F'];

    #[derive(Clone, Copy, Debug, PartialEq, Eq)]
    pub(super) enum InstallerKind {
        MacAppTarGz,
        Deb,
        Rpm,
        AppImage,
        Unknown,
    }

    fn offline_error(error: impl std::fmt::Display) -> BridgeError {
        BridgeError::new("UPDATE_INSTALL_ERROR", &error.to_string())
    }

    /// What the signed payload is, from its name and its first bytes.
    pub(super) fn classify_installer(bytes: &[u8], signed_name: &str) -> InstallerKind {
        let name = signed_name.to_ascii_lowercase();
        if name.ends_with(".app.tar.gz") {
            return InstallerKind::MacAppTarGz;
        }
        if bytes.starts_with(DEB_MAGIC) {
            return InstallerKind::Deb;
        }
        if bytes.starts_with(&RPM_MAGIC) {
            return InstallerKind::Rpm;
        }
        if name.ends_with(".deb") {
            return InstallerKind::Deb;
        }
        if name.ends_with(".rpm") {
            return InstallerKind::Rpm;
        }
        if is_gzip(bytes) || looks_like_elf(bytes) {
            return InstallerKind::AppImage;
        }
        InstallerKind::Unknown
    }

    pub(super) fn is_gzip(bytes: &[u8]) -> bool {
        bytes.starts_with(&GZIP_MAGIC)
    }

    pub(super) fn looks_like_elf(bytes: &[u8]) -> bool {
        bytes.starts_with(&ELF_MAGIC)
    }

    /// A tar entry path that cannot write outside its extraction root.
    ///
    /// `tar::Entry::unpack_in` guards this as well; the check is here so the
    /// refusal is this side's decision and can be tested without an archive.
    pub(super) fn tar_path_is_safe(path: &Path) -> bool {
        path.components()
            .all(|part| matches!(part, Component::Normal(_) | Component::CurDir))
    }

    /// The running `.app` bundle, found by walking up from the executable.
    pub(super) fn app_bundle_for_exe(exe: &Path) -> Option<PathBuf> {
        exe.ancestors()
            .find(|path| path.extension().and_then(|ext| ext.to_str()) == Some("app"))
            .map(Path::to_path_buf)
    }

    /// The top-level `*.app` bundle under an extraction root.
    pub(super) fn find_app_bundle(root: &Path) -> Option<PathBuf> {
        for entry in std::fs::read_dir(root).ok()?.flatten() {
            let path = entry.path();
            let is_bundle = path.is_dir()
                && path.extension().and_then(|ext| ext.to_str()) == Some("app")
                && path.join("Contents").is_dir();
            if is_bundle {
                return Some(path);
            }
        }
        None
    }

    /// Unpack a gzip'd `.app.tar.gz` into a private directory and return that
    /// directory (kept alive) with the top-level `*.app` bundle inside it.
    #[cfg(unix)]
    pub(super) fn extract_app_bundle(
        bytes: &[u8],
    ) -> Result<(tempfile::TempDir, PathBuf), BridgeError> {
        let directory = tempfile::Builder::new()
            .prefix("clipsync-update-")
            .tempdir()
            .map_err(offline_error)?;
        let root = directory.path().to_path_buf();
        let decoder = flate2::read::GzDecoder::new(bytes);
        let mut archive = tar::Archive::new(decoder);
        for entry in archive.entries().map_err(offline_error)? {
            let mut entry = entry.map_err(offline_error)?;
            let path = entry.path().map_err(offline_error)?.into_owned();
            if !tar_path_is_safe(&path) || !entry.unpack_in(&root).map_err(offline_error)? {
                return Err(offline_error(format!(
                    "archive entry {path:?} would escape the extraction root"
                )));
            }
        }
        let bundle = find_app_bundle(&root)
            .ok_or_else(|| offline_error("the archive holds no .app bundle"))?;
        Ok((directory, bundle))
    }

    /// The bytes of an AppImage: the archive member of a gzip'd tar, or the
    /// bytes themselves when they are already an ELF.
    #[cfg(unix)]
    pub(super) fn appimage_bytes(bytes: &[u8]) -> Result<Vec<u8>, BridgeError> {
        use std::io::Read;

        if is_gzip(bytes) {
            let decoder = flate2::read::GzDecoder::new(bytes);
            let mut archive = tar::Archive::new(decoder);
            for entry in archive.entries().map_err(offline_error)? {
                let mut entry = entry.map_err(offline_error)?;
                let path = entry.path().map_err(offline_error)?.into_owned();
                if !tar_path_is_safe(&path) {
                    return Err(offline_error(format!(
                        "archive entry {path:?} would escape the extraction root"
                    )));
                }
                let is_image = path
                    .file_name()
                    .and_then(|name| name.to_str())
                    .is_some_and(|name| name.ends_with(".AppImage"));
                if !is_image {
                    continue;
                }
                let mut data = Vec::new();
                entry.read_to_end(&mut data).map_err(offline_error)?;
                if !looks_like_elf(&data) {
                    return Err(offline_error("the archive's .AppImage member is not an ELF"));
                }
                return Ok(data);
            }
            return Err(offline_error("the archive holds no .AppImage member"));
        }
        if looks_like_elf(bytes) {
            return Ok(bytes.to_vec());
        }
        Err(offline_error("the payload is not an AppImage"))
    }

    #[cfg(target_os = "macos")]
    pub(super) fn install_macos_from_bytes(
        bytes: &[u8],
        signed_name: &str,
    ) -> Result<(), BridgeError> {
        if !signed_name.to_ascii_lowercase().ends_with(".app.tar.gz") {
            return Err(offline_error("the signed update is not a macOS .app.tar.gz"));
        }
        let (directory, new_bundle) = extract_app_bundle(bytes)?;
        let current = current_app_bundle()?;
        let result = replace_app_bundle(&current, &new_bundle);
        drop(directory);
        result
    }

    #[cfg(target_os = "macos")]
    fn current_app_bundle() -> Result<PathBuf, BridgeError> {
        let exe = std::env::current_exe().map_err(offline_error)?;
        app_bundle_for_exe(&exe)
            .ok_or_else(|| offline_error("could not locate the running .app bundle"))
    }

    #[cfg(target_os = "macos")]
    fn replace_app_bundle(current: &Path, new_bundle: &Path) -> Result<(), BridgeError> {
        let parent = current
            .parent()
            .ok_or_else(|| offline_error("the .app bundle has no parent directory"))?;
        let backup = unique_sibling(parent, current, "backup");
        match std::fs::rename(current, &backup) {
            Ok(()) => match std::fs::rename(new_bundle, current) {
                Ok(()) => {
                    let _ = std::fs::remove_dir_all(&backup);
                    Ok(())
                }
                Err(err) => {
                    // Put the old bundle back, so a failed install is not a
                    // missing application.
                    let _ = std::fs::rename(&backup, current);
                    Err(offline_error(err))
                }
            },
            Err(err) if err.kind() == std::io::ErrorKind::PermissionDenied => {
                privileged_app_replace(current, &backup, new_bundle)
            }
            Err(err) => Err(offline_error(err)),
        }
    }

    /// The `/Applications` swap as one privileged command: `mv current backup
    /// && mv new current`.  A failure leaves the backup in place for the
    /// rollback below; success cleans it up best-effort.
    #[cfg(target_os = "macos")]
    fn privileged_app_replace(
        current: &Path,
        backup: &Path,
        new_bundle: &Path,
    ) -> Result<(), BridgeError> {
        let current = path_text(current)?;
        let backup = path_text(backup)?;
        let new_bundle = path_text(new_bundle)?;
        let swap = format!(
            "mv {} {} && mv {} {}",
            shell_quote(&current),
            shell_quote(&backup),
            shell_quote(&new_bundle),
            shell_quote(&current),
        );
        let status = std::process::Command::new("osascript")
            .arg("-e")
            .arg(applescript_script(&swap))
            .status()
            .map_err(offline_error)?;
        if status.success() {
            let cleanup = format!("rm -rf {}", shell_quote(&backup));
            let _ = std::process::Command::new("osascript")
                .arg("-e")
                .arg(applescript_script(&cleanup))
                .status();
            return Ok(());
        }
        // If the swap's first half had already moved the bundle, put it back
        // before reporting the failure.
        if Path::new(&backup).exists() {
            let rollback = format!("mv {} {}", shell_quote(&backup), shell_quote(&current));
            let _ = std::process::Command::new("osascript")
                .arg("-e")
                .arg(applescript_script(&rollback))
                .status();
        }
        Err(offline_error(format!("the privileged swap exited with {status}")))
    }

    #[cfg(target_os = "macos")]
    pub(super) fn applescript_script(shell_command: &str) -> String {
        let escaped = shell_command.replace('\\', "\\\\").replace('"', "\\\"");
        format!("do shell script \"{escaped}\" with administrator privileges")
    }

    #[cfg(target_os = "macos")]
    pub(super) fn shell_quote(text: &str) -> String {
        format!("'{}'", text.replace('\'', "'\\''"))
    }

    #[cfg(target_os = "macos")]
    fn path_text(path: &Path) -> Result<String, BridgeError> {
        let text = path
            .to_str()
            .ok_or_else(|| offline_error("the bundle path is not valid UTF-8"))?;
        if text.chars().any(|ch| ch.is_control()) {
            return Err(offline_error("the bundle path contains a control character"));
        }
        Ok(text.to_string())
    }

    /// A sibling path that does not exist yet: the same directory is the same
    /// filesystem, so the renames above are atomic.
    #[cfg(target_os = "macos")]
    fn unique_sibling(parent: &Path, current: &Path, tag: &str) -> PathBuf {
        let name = current
            .file_name()
            .and_then(|name| name.to_str())
            .unwrap_or("ClipSync");
        let stamp = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|elapsed| elapsed.as_nanos())
            .unwrap_or(0);
        parent.join(format!(
            ".{name}.clipsync-{tag}-{}-{stamp}",
            std::process::id()
        ))
    }

    #[cfg(target_os = "linux")]
    pub(super) fn install_linux_from_bytes(
        bytes: &[u8],
        signed_name: &str,
    ) -> Result<(), BridgeError> {
        match classify_installer(bytes, signed_name) {
            InstallerKind::Deb => install_package(bytes, ".deb", "dpkg", &["-i"]),
            InstallerKind::Rpm => install_package(bytes, ".rpm", "rpm", &["-U"]),
            InstallerKind::AppImage => install_appimage(bytes),
            InstallerKind::MacAppTarGz | InstallerKind::Unknown => {
                Err(offline_error("the signed update is not a Linux package or AppImage"))
            }
        }
    }

    /// A deb/rpm install through pkexec's usual authentication prompt.  The
    /// package is written to a temporary file that is removed on every exit.
    #[cfg(target_os = "linux")]
    fn install_package(
        bytes: &[u8],
        suffix: &str,
        program: &str,
        arguments: &[&str],
    ) -> Result<(), BridgeError> {
        use std::io::Write;

        let mut file = tempfile::Builder::new()
            .prefix("clipsync-update-")
            .suffix(suffix)
            .tempfile()
            .map_err(offline_error)?;
        file.write_all(bytes).map_err(offline_error)?;
        file.flush().map_err(offline_error)?;
        match std::process::Command::new("pkexec")
            .arg(program)
            .args(arguments)
            .arg(file.path())
            .status()
        {
            Ok(status) if status.success() => Ok(()),
            Ok(status) => Err(offline_error(format!("{program} exited with {status}"))),
            Err(err) => Err(offline_error(format!("could not run pkexec: {err}"))),
        }
    }

    /// Replace the running AppImage with the verified bytes: a same-directory
    /// temporary file keeps the rename atomic, and the old file is renamed to a
    /// backup first so a failure can roll it back.
    #[cfg(target_os = "linux")]
    fn install_appimage(bytes: &[u8]) -> Result<(), BridgeError> {
        use std::io::Write;

        let image = appimage_bytes(bytes)?;
        let current = current_appimage()
            .ok_or_else(|| offline_error("could not locate the running AppImage"))?;
        let parent = current
            .parent()
            .ok_or_else(|| offline_error("the AppImage has no parent directory"))?;
        let name = current
            .file_name()
            .and_then(|name| name.to_str())
            .unwrap_or("ClipSync.AppImage");
        let temp = parent.join(format!(".{name}.clipsync-new-{}", std::process::id()));
        let backup = parent.join(format!(".{name}.clipsync-backup-{}", std::process::id()));

        let write_result = std::fs::File::create(&temp).and_then(|mut handle| {
            handle.write_all(&image)?;
            handle.sync_all()
        });
        if let Err(err) = write_result {
            let _ = std::fs::remove_file(&temp);
            return Err(offline_error(err));
        }
        if let Ok(metadata) = std::fs::metadata(&current) {
            let _ = std::fs::set_permissions(&temp, metadata.permissions());
        }
        if backup.exists() {
            let _ = std::fs::remove_file(&backup);
        }
        if let Err(err) = std::fs::rename(&current, &backup) {
            let _ = std::fs::remove_file(&temp);
            return Err(offline_error(err));
        }
        if let Err(err) = std::fs::rename(&temp, &current) {
            // Roll the old AppImage back before reporting the failure.
            let _ = std::fs::rename(&backup, &current);
            let _ = std::fs::remove_file(&temp);
            return Err(offline_error(err));
        }
        let _ = std::fs::remove_file(&backup);
        Ok(())
    }

    #[cfg(target_os = "linux")]
    fn current_appimage() -> Option<PathBuf> {
        if let Some(value) = std::env::var_os("APPIMAGE") {
            let path = PathBuf::from(value);
            if path.is_file() {
                return Some(path);
            }
        }
        let exe = std::env::current_exe().ok()?;
        let is_appimage = exe
            .file_name()
            .and_then(|name| name.to_str())
            .is_some_and(|name| name.ends_with(".AppImage"));
        (is_appimage && exe.is_file()).then_some(exe)
    }

    #[cfg(not(target_os = "windows"))]
    pub(super) fn install_offline_from_bytes(
        bytes: &[u8],
        signed_name: &str,
    ) -> Result<(), BridgeError> {
        #[cfg(target_os = "macos")]
        {
            install_macos_from_bytes(bytes, signed_name)
        }
        #[cfg(target_os = "linux")]
        {
            install_linux_from_bytes(bytes, signed_name)
        }
        #[cfg(not(any(target_os = "macos", target_os = "linux")))]
        {
            let _ = (bytes, signed_name);
            Err(offline_error("offline install is unsupported on this platform"))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_progress_panel_sits_in_the_monitors_top_right_corner() {
        // 1920x1080 at 100%: 24px in from the right edge, 24px from the top.
        // The right edge is where a file transfer's progress belongs: it does
        // not cover the centre of the screen the reader is working in.
        assert_eq!(
            transfer_progress_position((0, 0), (1920, 1080), 1.0, 400.0),
            (1496.0, 24.0)
        );
        // A 200% display reports physical pixels: the same logical position,
        // not one pushed off the right edge by the scale factor.
        assert_eq!(
            transfer_progress_position((0, 0), (3840, 2160), 2.0, 400.0),
            (1496.0, 24.0)
        );
        // A second monitor's origin is honoured, so the panel appears on the
        // same screen as the main window rather than the first one.
        assert_eq!(
            transfer_progress_position((1920, 0), (2560, 1440), 1.0, 400.0),
            (4056.0, 24.0)
        );
        // A monitor narrower than the panel clamps to its left edge instead of
        // computing negative coordinates.
        assert_eq!(
            transfer_progress_position((0, 0), (320, 200), 1.0, 400.0),
            (0.0, 24.0)
        );
        // A scale factor that is zero or not a number falls back to 1: a bad
        // monitor answer must not put the panel at infinity.
        assert_eq!(
            transfer_progress_position((0, 0), (1920, 1080), 0.0, 400.0),
            (1496.0, 24.0)
        );
        assert_eq!(
            transfer_progress_position((0, 0), (1920, 1080), f64::NAN, 400.0),
            (1496.0, 24.0)
        );
    }

    #[test]
    fn the_progress_feed_keeps_chat_and_folder_prep_apart() {
        let feed = TransferProgressFeed::default();
        let event = |name: &str, data: Value| json!({"type": "event", "name": name, "data": data});

        // A chat file's progress is stamped so a page that loads late can tell
        // whether it is still current, and it never touches the paste slot.
        record_transfer_progress_feed(
            &feed,
            &event(
                "chat.file.progress",
                json!({"session_id": "s1", "transfer_id": "c1", "fraction": 0.25}),
            ),
            1_000,
        );
        let chat = lock_feed(&feed.chat).clone().expect("chat progress buffered");
        assert_eq!(chat["transfer_id"], "c1");
        assert_eq!(chat["fraction"], 0.25);
        assert_eq!(chat["at"], 1_000);
        assert!(lock_feed(&feed.paste).is_none());

        // Extracting a folder is the only paste_progress phase the panel draws.
        record_transfer_progress_feed(
            &feed,
            &event(
                "clip_files.paste_progress",
                json!({"entry_id": "e1", "phase": "extracting"}),
            ),
            2_000,
        );
        let paste = lock_feed(&feed.paste).clone().expect("folder prep buffered");
        assert_eq!(paste["entry_id"], "e1");
        assert_eq!(paste["phase"], "extracting");
        assert_eq!(paste["at"], 2_000);
        // Buffering the paste phase did not disturb the chat row.
        assert_eq!(lock_feed(&feed.chat).as_ref().unwrap()["transfer_id"], "c1");

        // A paste outcome ends the extracting row at once, and only that row:
        // the chat file has its own done event.
        record_transfer_progress_feed(
            &feed,
            &event("clip_files.paste_ready", json!({"entry_id": "e1", "paths": []})),
            2_500,
        );
        assert!(lock_feed(&feed.paste).is_none());
        assert!(lock_feed(&feed.chat).is_some());

        // The failure outcome clears it the same way.
        record_transfer_progress_feed(
            &feed,
            &event(
                "clip_files.paste_progress",
                json!({"entry_id": "e2", "phase": "extracting"}),
            ),
            3_000,
        );
        assert!(lock_feed(&feed.paste).is_some());
        record_transfer_progress_feed(
            &feed,
            &event("clip_files.paste_failed", json!({"entry_id": "e2", "reason": "x"})),
            3_100,
        );
        assert!(lock_feed(&feed.paste).is_none());

        // A progress phase that is not the folder prep is not drawn, and its
        // arrival clears anything that was.
        record_transfer_progress_feed(
            &feed,
            &event(
                "clip_files.paste_progress",
                json!({"entry_id": "e3", "phase": "extracting"}),
            ),
            4_000,
        );
        record_transfer_progress_feed(
            &feed,
            &event(
                "clip_files.paste_progress",
                json!({"entry_id": "e3", "phase": "ready"}),
            ),
            4_100,
        );
        assert!(lock_feed(&feed.paste).is_none());

        // Chat completion replaces the progress row, with its own stamp.
        record_transfer_progress_feed(
            &feed,
            &event(
                "chat.file.done",
                json!({"session_id": "s1", "transfer_id": "c1", "success": true,
                       "saved_path": "C:/x", "status": "success"}),
            ),
            5_000,
        );
        let chat = lock_feed(&feed.chat).clone().expect("chat outcome buffered");
        assert_eq!(chat["success"], true);
        assert_eq!(chat["at"], 5_000);

        // Unrelated events are not this feed's business.
        record_transfer_progress_feed(&feed, &event("transfer.progress", json!({})), 6_000);
        assert_eq!(lock_feed(&feed.chat).as_ref().unwrap()["at"], 5_000);
    }

    #[test]
    fn a_hide_cannot_race_a_newer_transfer_event() {
        // No activity since the panel was last shown: the panel is idle and may
        // hide.  `since` is the page's last observed activity time; equal means
        // the event the page last saw is the one that showed the panel.
        assert!(may_hide_transfer_progress(1_000, Some(1_000)));
        assert!(may_hide_transfer_progress(900, Some(1_000)));
        // A show after the page's last activity: an event re-summoned the
        // panel while the hide was in flight.  Hiding now would leave that
        // transfer running behind a hidden window, so the hide is refused and
        // the page is told to keep polling.
        assert!(!may_hide_transfer_progress(1_001, Some(1_000)));
        // A request with no `since` (older page) hides as asked.
        assert!(may_hide_transfer_progress(1_001, None));
    }

    #[test]
    fn an_update_download_adds_the_github_release_asset_as_a_fallback() {
        let primary = tauri::Url::parse(
            "https://dl.kai3316.dpdns.org/latest/ClipSync_1.4.2_x64-setup.exe?rev=49474463974",
        )
        .unwrap();
        let urls = update_download_urls(&primary, "1.4.2");
        assert_eq!(urls.len(), 2);
        assert_eq!(urls[0], primary);
        assert_eq!(
            urls[1].as_str(),
            "https://github.com/kai3316/clipsync/releases/download/v1.4.2/ClipSync_1.4.2_x64-setup.exe"
        );
    }

    #[test]
    fn an_update_download_does_not_duplicate_a_github_primary() {
        let primary = tauri::Url::parse(
            "https://github.com/kai3316/clipsync/releases/download/v1.4.2/ClipSync_1.4.2_x64-setup.exe",
        )
        .unwrap();
        let urls = update_download_urls(&primary, "1.4.2");
        assert_eq!(urls, vec![primary]);
    }

    #[test]
    fn a_macos_mirror_payload_falls_back_to_its_versionless_github_asset() {
        let primary = tauri::Url::parse(
            "https://dl.kai3316.dpdns.org/latest/ClipSync_1.4.2_x86_64.app.tar.gz?rev=49474463974",
        )
        .unwrap();
        let urls = update_download_urls(&primary, "1.4.2");
        assert_eq!(urls.len(), 2);
        assert_eq!(
            urls[1].as_str(),
            "https://github.com/kai3316/clipsync/releases/download/v1.4.2/ClipSync_x86_64.app.tar.gz"
        );
        assert_eq!(
            update_github_asset_name("ClipSync_1.4.2_aarch64.app.tar.gz", "1.4.2"),
            "ClipSync_aarch64.app.tar.gz"
        );
        // Windows/Linux asset names are not renamed by the mirror.
        assert_eq!(
            update_github_asset_name("ClipSync_1.4.2_x64-setup.exe", "1.4.2"),
            "ClipSync_1.4.2_x64-setup.exe"
        );
    }

    #[test]
    fn an_update_download_ignores_a_manifest_that_cannot_name_a_release_path() {
        let directory = tauri::Url::parse("https://dl.kai3316.dpdns.org/latest/").unwrap();
        assert_eq!(update_download_urls(&directory, "1.4.2"), vec![directory]);

        let primary =
            tauri::Url::parse("https://dl.kai3316.dpdns.org/latest/ClipSync_1.4.2_x64-setup.exe")
                .unwrap();
        assert_eq!(update_download_urls(&primary, "../evil"), vec![primary]);
    }

    #[tokio::test]
    async fn a_dropped_update_download_is_retried_on_the_same_source() {
        let url = tauri::Url::parse("https://dl.kai3316.dpdns.org/latest/ClipSync.exe").unwrap();
        let mut seen = Vec::new();
        let (bytes, error, attempts) = download_update_with_retries(&[url.clone()], |url| {
            seen.push(url.as_str().to_string());
            let attempt = seen.len();
            async move {
                if attempt == 1 {
                    Err("error decoding response body".to_string())
                } else {
                    Ok(vec![1, 2, 3])
                }
            }
        })
        .await;
        assert_eq!(bytes, Some(vec![1, 2, 3]));
        assert_eq!(error, "");
        assert_eq!(attempts, 2);
        assert_eq!(seen, vec![url.as_str(), url.as_str()]);
    }

    #[tokio::test]
    async fn a_dead_update_source_falls_back_to_github() {
        let mirror = tauri::Url::parse("https://dl.kai3316.dpdns.org/latest/ClipSync.exe").unwrap();
        let github =
            tauri::Url::parse("https://github.com/kai3316/clipsync/releases/download/v1.4.2/ClipSync.exe")
                .unwrap();
        let mut seen = Vec::new();
        let (bytes, error, attempts) =
            download_update_with_retries(&[mirror.clone(), github.clone()], |url| {
                seen.push(url.as_str().to_string());
                let is_github = url == github;
                async move {
                    if is_github {
                        Ok(vec![9])
                    } else {
                        Err("error decoding response body".to_string())
                    }
                }
            })
            .await;
        assert_eq!(bytes, Some(vec![9]));
        assert_eq!(error, "");
        assert_eq!(attempts, UPDATE_DOWNLOAD_ATTEMPTS + 1);
        assert_eq!(seen[..UPDATE_DOWNLOAD_ATTEMPTS], vec![mirror.as_str(); UPDATE_DOWNLOAD_ATTEMPTS]);
        assert_eq!(seen[UPDATE_DOWNLOAD_ATTEMPTS], github.as_str());
    }

    #[tokio::test]
    async fn an_update_signature_failure_moves_on_without_retrying_the_source() {
        let first = tauri::Url::parse("https://dl.kai3316.dpdns.org/latest/ClipSync.exe").unwrap();
        let second =
            tauri::Url::parse("https://github.com/kai3316/clipsync/releases/download/v1.4.2/ClipSync.exe")
                .unwrap();
        let mut seen = Vec::new();
        let (bytes, _error, attempts) =
            download_update_with_retries(&[first.clone(), second.clone()], |url| {
                seen.push(url.as_str().to_string());
                let is_first = url == first;
                async move {
                    if is_first {
                        Err("signature verification failed".to_string())
                    } else {
                        Ok(vec![7])
                    }
                }
            })
            .await;
        assert_eq!(bytes, Some(vec![7]));
        assert_eq!(attempts, 2);
        assert_eq!(seen, vec![first.as_str(), second.as_str()]);
    }

    #[test]
    fn a_pinned_overlay_does_not_dismiss_itself_on_blur() {
        assert!(overlay_hides_on_blur(false), "an unpinned panel still hides");
        assert!(!overlay_hides_on_blur(true), "a pinned panel stays");
    }

    #[test]
    fn autostart_flag_is_the_login_item_worth_hiding_for() {
        assert!(is_autostart_launch(["--from-autostart"]));
        assert!(is_autostart_launch(["--other", "--from-autostart"]));
        assert!(!is_autostart_launch(Vec::<&str>::new()));
        assert!(!is_autostart_launch(["--from-autostart-typo"]));
    }

    #[test]
    fn autostart_entry_distinguishes_absence_from_access_failure() {
        assert!(autostart_entry_exists(Ok(())).unwrap());
        assert!(!autostart_entry_exists::<()>(Err(std::io::ErrorKind::NotFound.into())).unwrap());
        assert!(autostart_entry_exists::<()>(Err(std::io::ErrorKind::PermissionDenied.into())).is_err());
    }

    #[test]
    fn autostart_rollback_uses_saved_value_and_rejects_unknown_state() {
        for enabled in [false, true] {
            assert_eq!(saved_autostart(&json!({"settings":{"auto_start":enabled}})).unwrap(), enabled);
        }
        for value in [json!({}), json!({"settings":{}}), json!({"settings":{"auto_start":"true"}})] {
            assert!(saved_autostart(&value).is_err());
        }
    }

    #[test]
    fn ai_listing_sends_empty_params_and_save_preserves_empty_content() {
        assert_eq!(ai_local_params("listing", "".into(), "".into(), "".into(), None).unwrap(), json!({}));
        assert_eq!(ai_local_params("save", "codex".into(), "config".into(),
            "config.toml".into(), Some("".into())).unwrap(),
            json!({"tool":"codex", "root":"config", "rel_path":"config.toml", "content":""}));
    }

    #[test]
    fn ai_local_rejects_missing_content_invalid_paths_and_unexpected_content() {
        for (action, path, content) in [
            ("save", "config.toml", None),
            ("read", "", None),
            ("read", "config.toml", Some("unexpected".into())),
            ("save", "config.toml", Some("\0".into())),
            ("delete", "config.toml", None),
        ] {
            assert!(ai_local_params(action, "codex".into(), "".into(), path.into(), content).is_err());
        }
    }

    #[test]
    fn favorite_query_boundaries() {
        assert!(validate_favorite_query("", "", 0, 1).is_ok());
        assert!(validate_favorite_query(
            &"\u{1f600}".repeat(512),
            &"\u{1f600}".repeat(128),
            1_000_000,
            100
        )
        .is_ok());
        for (query, group, offset, limit) in [
            ("a".repeat(513), String::new(), 0, 1),
            (String::new(), "a".repeat(129), 0, 1),
            (String::new(), String::new(), 1_000_001, 1),
            (String::new(), String::new(), 0, 0),
            (String::new(), String::new(), 0, 101),
        ] {
            assert_eq!(
                validate_favorite_query(&query, &group, offset, limit)
                    .unwrap_err()
                    .code,
                "VALIDATION_ERROR"
            );
        }
    }

    #[test]
    fn favorite_field_character_boundaries() {
        assert!(validate_favorite_fields("", "", "").is_ok());
        assert!(validate_favorite_fields(
            &"\u{1f600}".repeat(256),
            &"\u{1f600}".repeat(65_536),
            &"\u{1f600}".repeat(128)
        )
        .is_ok());
        for (title, content, group) in [
            ("a".repeat(257), String::new(), String::new()),
            (String::new(), "a".repeat(65_537), String::new()),
            (String::new(), String::new(), "a".repeat(129)),
        ] {
            assert_eq!(
                validate_favorite_fields(&title, &content, &group)
                    .unwrap_err()
                    .code,
                "VALIDATION_ERROR"
            );
        }
    }

    #[test]
    fn a_group_name_is_a_name_and_not_the_absence_of_one() {
        // The bound is the one a favourite's own `group` field carries, and a
        // blank name is refused here rather than stored as a group called
        // nothing — the empty string means "no group", so it cannot also mean
        // a group.
        assert!(validate_group_name("Work").is_ok());
        assert!(validate_group_name(&"\u{1f600}".repeat(128)).is_ok());
        for name in ["", " ", "\t\n", &"a".repeat(129)] {
            assert_eq!(
                validate_group_name(name).unwrap_err().code,
                "VALIDATION_ERROR",
                "{name:?} should be refused"
            );
        }
    }

    #[test]
    fn favorite_id_and_position_boundaries() {
        assert!(validate_id("a").is_ok());
        assert!(validate_id(&"\u{1f600}".repeat(64)).is_ok());
        assert!(validate_id("").is_err());
        assert!(validate_id(&"\u{1f600}".repeat(65)).is_err());
        for position in [0, 1_000_000] {
            assert!(validate_favorite_position(position).is_ok());
        }
        for position in [i64::MIN, -1, 1_000_001, i64::MAX] {
            assert_eq!(
                validate_favorite_position(position).unwrap_err().code,
                "VALIDATION_ERROR"
            );
        }
    }

    #[test]
    fn batch_ids_accept_count_and_character_boundaries() {
        assert!(validate_batch_ids(&["a".repeat(64)]).is_ok());
        assert!(validate_batch_ids(&["\u{1f600}".repeat(64)]).is_ok());
        let ids: Vec<String> = (0..100).map(|i| i.to_string()).collect();
        assert!(validate_batch_ids(&ids).is_ok());
        // IDs are compared exactly; neither normalization nor trimming is applied.
        assert!(validate_batch_ids(&["A".into(), "a".into(), " ".into()]).is_ok());
    }

    #[test]
    fn log_line_counts_stay_within_the_backend_range() {
        assert!(validate_log_lines(1).is_ok());
        assert!(validate_log_lines(1000).is_ok());
        for lines in [0, 1001, u32::MAX] {
            assert_eq!(
                validate_log_lines(lines).unwrap_err().code,
                "VALIDATION_ERROR"
            );
        }
    }

    #[test]
    fn diagnostic_actions_match_the_window_and_the_sidecar() {
        // The window can only send what types.ts declares, and the sidecar
        // only accepts what rpc.py validates.  Both are parsed here so adding
        // a repair on one side without the other fails this test instead of
        // leaving a button that answers VALIDATION_ERROR.
        for action in DIAGNOSTIC_ACTIONS {
            assert!(validate_diagnostic_action(action).is_ok());
            let contract = include_str!("../../src/api/types.ts");
            assert!(
                contract.contains(&format!("\"{action}\"")),
                "{action} is missing from the window's DiagnosticAction union"
            );
            let sidecar = include_str!("../../../internal/diagnostics/actions.py");
            assert!(
                sidecar.contains(&format!("\"{action}\"")),
                "{action} is missing from the sidecar's repair actions"
            );
        }
        for action in ["", "Firewall", "permissions", "quit", "../firewall"] {
            assert_eq!(
                validate_diagnostic_action(action).unwrap_err().code,
                "VALIDATION_ERROR"
            );
        }
    }

    /// The handler block's command names, read out of this file's own source.
    fn handler_commands() -> Vec<&'static str> {
        let source = include_str!("main.rs");
        let start =
            source.find("generate_handler![").expect("handler list") + "generate_handler![".len();
        let end = source[start..].find("])").expect("handler list end") + start;
        source[start..end]
            .split(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
            .filter(|token| !token.is_empty())
            .collect()
    }

    #[test]
    fn the_handler_registers_each_command_once() {
        // generate_handler! expands into a match on the command name.  A name
        // listed twice is an unreachable arm at best, and the second copy is
        // easy to read as a second command when the list changes.  The build
        // stays green either way, so this has to be asserted here.
        let commands = handler_commands();
        let mut seen = std::collections::HashSet::new();
        for command in &commands {
            assert!(seen.insert(command), "{command} is registered more than once");
        }
    }

    #[test]
    fn every_handler_command_is_registered_in_build_and_acl() {
        // A command is only reachable when all three sites agree: the handler
        // list, the manifest's closed command list, and a window ACL. Checked
        // against each other rather than from a hand-kept list, so a new command
        // that forgets either site fails here instead of at runtime.
        //
        // The ACL is per window since 1.3.0: the quick-paste overlay has its own
        // capability file with only the four commands it may call. A command
        // therefore has to appear in *some* capability file, not necessarily the
        // main window's — which window may actually call it is enforced by the
        // command's own `authorize`/`authorize_quick_paste` and by each file's
        // `windows` list.
        let commands = handler_commands();
        assert!(commands.len() > 80, "parsed only {} commands", commands.len());
        let manifest = include_str!("../build.rs");
        let acls = [
            include_str!("../capabilities/main.json"),
            include_str!("../capabilities/quick-paste.json"),
            include_str!("../capabilities/transfer-progress.json"),
        ];
        for command in commands {
            assert!(
                manifest.contains(&format!("\"{command}\"")),
                "{command} is missing from build.rs"
            );
            let permission = format!("\"allow-{}\"", command.replace('_', "-"));
            assert!(
                acls.iter().any(|acl| acl.contains(&permission)),
                "{permission} is missing from every capabilities/*.json"
            );
        }
    }

    #[test]
    fn every_capability_file_is_enabled_in_the_bundle_config() {
        // Tauri reads capability files from `capabilities/` at build time, but
        // only the identifiers listed in `app.security.capabilities` are
        // *enabled*.  A file outside that list compiles and ships, and its
        // window then runs with no ACL at all: every command from it comes back
        // "not allowed", and the quick-paste overlay showed exactly that (its
        // history read failed and its Esc/blur close could not run) while the
        // build looked healthy.  This is the guard that would have caught it.
        let conf = include_str!("../tauri.conf.json");
        let dir = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("capabilities");
        let mut seen = Vec::new();
        for entry in std::fs::read_dir(&dir).expect("capabilities directory") {
            let path = entry.expect("capability entry").path();
            if path.extension().and_then(|extension| extension.to_str()) != Some("json") {
                continue;
            }
            let source = std::fs::read_to_string(&path).expect("capability file");
            let value: serde_json::Value =
                serde_json::from_str(&source).expect("capability JSON");
            let identifier = value["identifier"]
                .as_str()
                .expect("capability identifier");
            assert!(
                conf.contains(&format!("\"{identifier}\"")),
                "capability {identifier:?} exists in capabilities/ but is not listed in tauri.conf.json app.security.capabilities"
            );
            seen.push(identifier.to_owned());
        }
        assert!(
            seen.len() >= 2,
            "expected the main and quick-paste capabilities, found {seen:?}"
        );
    }

    #[test]
    fn about_link_targets_are_the_closed_keys() {
        for target in ["homepage", "releases", "sponsor"] {
            assert!(validate_about_target(target).is_ok(), "{target} should be valid");
        }
        for target in ["", "HOME", "https://github.com/kai3316/clipsync", "../homepage"] {
            assert_eq!(
                validate_about_target(target).unwrap_err().code,
                "VALIDATION_ERROR",
                "{target} should be refused",
            );
        }
    }

    #[test]
    fn the_retained_install_digest_matches_sha256() {
        // The unverified install refuses a retained file whose bytes no longer
        // hash to what the sidecar published, so the host's own digest has to be
        // the real one.  The vectors are FIPS 180-4's examples plus the lengths
        // where the padding block boundary moves (55/56 and 63/64/65) and a
        // two-block input.
        assert_eq!(
            sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            sha256_hex(b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );
        for (length, expected) in [
            (55, "9f4390f8d30c2dd92ec9f095b65e2b9ae9b0a925a5258e241c9f1e910f734318"),
            (56, "b35439a4ac6f0948b6d6f9e3c6af0f5f590ce20f1bde7090ef7970686ec6738a"),
            (63, "7d3e74a05d7db15bce4ad9ec0658ea98e3f06eeecf16b4c6fff2da457ddc2f34"),
            (64, "ffe054fe7ae0cb6dc65c3af9b61d5209f439851db43d0ba5997337df154668eb"),
            (65, "635361c48bb9eab14198e76ea8ab7f1a41685d6ad62aa9146d301d4f17eb0ae0"),
        ] {
            assert_eq!(sha256_hex(&vec![b'a'; length]), expected, "{length} bytes");
        }
    }

    #[test]
    fn sidecar_relaunch_is_bounded_and_backs_off_further_each_time() {
        // Bounded: a sidecar that cannot start is retried a handful of times and
        // then left to the user, never indefinitely.
        assert!((1..=5).contains(&SIDECAR_RESTART_ATTEMPTS));
        let delays: Vec<Duration> = (1..=SIDECAR_RESTART_ATTEMPTS).map(restart_delay).collect();
        assert!(delays.windows(2).all(|pair| pair[0] < pair[1]), "{delays:?}");
        // The last attempt alone still fits inside a conversation-sized pause.
        assert!(*delays.last().unwrap() <= Duration::from_secs(10));
    }

    #[test]
    fn log_export_name_rejects_paths_and_oversized_names() {
        assert_eq!(log_export_name(Some("clipsync_20260909_101500.log")), Some("clipsync_20260909_101500.log"));
        assert_eq!(log_export_name(None), None);
        for name in ["", "../escape.log", "sub/dir.log", "sub\\dir.log", "a\0b"] {
            assert_eq!(log_export_name(Some(name)), None, "{name:?} should be refused");
        }
        assert_eq!(log_export_name(Some(&"a".repeat(129))), None);
    }

    #[test]
    fn transfer_action_validation_accepts_open_and_reveal_only() {
        for action in ["cancel", "pause", "resume", "accept", "reject", "delete", "retry", "open", "reveal"] {
            assert!(validate_transfer_action(action, "t1").is_ok(), "{action} should be valid");
        }
        for action in ["", "launch", "Open", "open_file", "../open"] {
            assert_eq!(
                validate_transfer_action(action, "t1").unwrap_err().code,
                "VALIDATION_ERROR"
            );
        }
        for transfer_id in ["", &"x".repeat(129)] {
            assert_eq!(
                validate_transfer_action("open", transfer_id).unwrap_err().code,
                "VALIDATION_ERROR"
            );
        }
    }

    #[test]
    fn batch_ids_reject_invalid_counts_ids_and_duplicates() {
        let cases = [
            Vec::new(),
            (0..101).map(|i| i.to_string()).collect(),
            vec![String::new()],
            vec!["valid".into(), String::new()],
            vec!["a".repeat(65)],
            vec!["\u{1f600}".repeat(65)],
            vec!["same".into(), "other".into(), "same".into()],
        ];
        for ids in cases {
            assert_eq!(
                validate_batch_ids(&ids).unwrap_err().code,
                "VALIDATION_ERROR"
            );
        }
    }

    /// A real minisign vector: the payload, and the release key that signs it.
    ///
    /// Generated once for this test (legacy `Ed` algorithm, the mode the Tauri
    /// signer uses) so the verification path is exercised with bytes that
    /// actually satisfy minisign, not with a mock.
    const TEST_PUBKEY: &str =
        "dW50cnVzdGVkIGNvbW1lbnQ6IG1pbmlzaWduIHB1YmxpYyBrZXkKUldRQkFnTUVCUVlIQ1BxaDdPZ1lESGliVUNMMGVaMHJ2djVGWFpwMDkrYXFXbm54c1V6cnh1R1UK";
    const TEST_SIGNATURE: &str =
        "dW50cnVzdGVkIGNvbW1lbnQ6IHNpZ25hdHVyZSBmcm9tIHRhdXJpIHNlY3JldCBrZXkKUldRQkFnTUVCUVlIQ0VqSm9VTGMxK09FL2h3S2xFdk1rUWJ4ZzRXTzgwcDJ2QnhEWmx4SS9GdjlKT2JUVHRQWmFhc1B6d1AwOUs1RitVM3YwazBSNk9OZmR3OUVKaEd2eXc0PQp0cnVzdGVkIGNvbW1lbnQ6IHRpbWVzdGFtcDoxNzUwMDAwMDAwCWZpbGU6Q2xpcFN5bmNfOS45LjlfeDY0LXNldHVwLmV4ZQpCbkI4TE96d0RjUkVacWsyWWFXN1RDcTVkZDMrZWZOcXNsRSt3RHRySC9kY2xUOVc2K0l3V0JaQ2Y3R3JxVFVIZG1KMDIwYnNXVm1GMWpwMjZRS0xCUT09Cg==";
    const TEST_BYTES: &[u8] = b"OFFLINE-PEER-UPDATE-BYTES";

    #[test]
    fn a_signed_release_names_its_file_and_version() {
        assert_eq!(
            verify_signed_release(TEST_BYTES, TEST_SIGNATURE, TEST_PUBKEY),
            Some((
                "ClipSync_9.9.9_x64-setup.exe".to_string(),
                "9.9.9".to_string()
            ))
        );
    }

    #[test]
    fn a_manifest_signature_check_does_not_require_a_version_in_the_name() {
        // macOS names its updater payload `ClipSync.app.tar.gz`; the trusted
        // comment therefore carries no dotted version, and the release version
        // comes from the manifest.  The manifest path must verify the bytes
        // without one -- requiring a version here is what sent a peer-sent
        // macOS update to "open the folder" instead of installing it.
        assert_eq!(version_in_name("ClipSync.app.tar.gz"), None);
        assert_eq!(
            verify_signed_payload(TEST_BYTES, TEST_SIGNATURE, TEST_PUBKEY),
            Some("ClipSync_9.9.9_x64-setup.exe".to_string())
        );
        let mut changed = TEST_BYTES.to_vec();
        changed[0] ^= 0xff;
        assert_eq!(
            verify_signed_payload(&changed, TEST_SIGNATURE, TEST_PUBKEY),
            None,
            "the name-only path must still reject bytes the signature does not cover"
        );
    }

    #[test]
    fn a_modified_payload_or_a_bad_key_does_not_verify() {
        let mut changed = TEST_BYTES.to_vec();
        changed[0] ^= 0xff;
        assert_eq!(
            verify_signed_release(&changed, TEST_SIGNATURE, TEST_PUBKEY),
            None
        );
        assert_eq!(
            verify_signed_release(TEST_BYTES, "not base64 at all", TEST_PUBKEY),
            None
        );
        assert_eq!(verify_signed_release(TEST_BYTES, TEST_SIGNATURE, ""), None);
    }

    #[test]
    fn an_offline_version_comes_from_the_signed_name_or_the_signed_bytes() {
        assert_eq!(
            offline_update_version("ClipSync_9.9.9_x64-setup.exe", b"anything"),
            Some(semver::Version::parse("9.9.9").unwrap()),
            "a version in the signed name wins"
        );
        // A name with no version and bytes that carry no readable bundle is no
        // version statement at all: the sending peer's claim never stands in
        // for one, or an old signed release could be installed as "new".
        assert_eq!(
            offline_update_version("ClipSync.app.tar.gz", b"not an archive"),
            None
        );
    }

    #[cfg(unix)]
    #[test]
    fn a_macos_offline_update_takes_its_version_from_the_signed_bundle() {
        fn payload_with_version(version: &str) -> Vec<u8> {
            let plist = format!(
                "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<plist version=\"1.0\"><dict>\
                 <key>CFBundleShortVersionString</key><string>{version}</string>\
                 </dict></plist>"
            );
            let mut tar = tar::Builder::new(Vec::new());
            let bytes = plist.as_bytes();
            let mut header = tar::Header::new_gnu();
            header.set_size(bytes.len() as u64);
            header.set_mode(0o644);
            header.set_cksum();
            tar.append_data(&mut header, "ClipSync.app/Contents/Info.plist", bytes)
                .unwrap();
            let raw = tar.into_inner().unwrap();
            let mut gz = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
            std::io::Write::write_all(&mut gz, &raw).unwrap();
            gz.finish().unwrap()
        }
        assert_eq!(
            offline_update_version("ClipSync.app.tar.gz", &payload_with_version("1.2.0")),
            Some(semver::Version::parse("1.2.0").unwrap())
        );
        // The bundle's own version is the answer even when it is older than
        // the running build: the caller's newer-than check then refuses it,
        // which is exactly the anti-downgrade guarantee.
        assert_eq!(
            offline_update_version("ClipSync.app.tar.gz", &payload_with_version("0.9.0")),
            Some(semver::Version::parse("0.9.0").unwrap())
        );
        assert_eq!(
            offline_update_version("ClipSync.app.tar.gz", &payload_with_version("not-a-version")),
            None
        );
    }

    #[test]
    fn an_offline_peer_update_must_be_signed_and_newer() {
        let current = semver::Version::parse("1.0.55").unwrap();
        assert_eq!(
            offline_signed_update(TEST_BYTES, TEST_SIGNATURE, TEST_PUBKEY, &current),
            Some((
                "ClipSync_9.9.9_x64-setup.exe".to_string(),
                "9.9.9".to_string()
            ))
        );

        let ahead = semver::Version::parse("99.0.0").unwrap();
        assert_eq!(
            offline_signed_update(TEST_BYTES, TEST_SIGNATURE, TEST_PUBKEY, &ahead),
            None,
            "a signed release older than this build is not an upgrade"
        );

        let mut changed = TEST_BYTES.to_vec();
        changed[1] ^= 0x01;
        assert_eq!(
            offline_signed_update(&changed, TEST_SIGNATURE, TEST_PUBKEY, &current),
            None
        );
        assert_eq!(
            offline_signed_update(TEST_BYTES, "", TEST_PUBKEY, &current),
            None,
            "no transferred signature is a manual install"
        );
    }

    #[test]
    fn a_release_verified_peer_update_may_install_offline() {
        assert!(offline_install_is_authorised("release", "signature"));
        assert!(offline_install_is_authorised("peer_verified", "signature"));
        assert!(!offline_install_is_authorised("release", ""));
        assert!(!offline_install_is_authorised("peer_verified", ""));
        assert!(!offline_install_is_authorised("no_release_info", "signature"));
        assert!(!offline_install_is_authorised("hash_mismatch", "signature"));
    }

    #[test]
    fn the_signed_name_is_a_basename_and_the_version_is_the_dotted_run() {
        assert_eq!(
            signed_file_name("timestamp:1\tfile:/tmp/dir/ClipSync_1.2.3_x64-setup.exe"),
            Some("ClipSync_1.2.3_x64-setup.exe".to_string())
        );
        assert_eq!(
            signed_file_name("timestamp:1\tfile:..\\..\\evil.exe"),
            Some("evil.exe".to_string())
        );
        assert_eq!(
            version_in_name("ClipSync_1.0.55_x64-setup.exe"),
            Some("1.0.55".to_string())
        );
        assert_eq!(version_in_name("evil-setup.exe"), None);
    }

    #[test]
    fn installer_kinds_come_from_the_signed_name_and_the_magic() {
        use offline_update::InstallerKind::*;
        assert_eq!(
            offline_update::classify_installer(b"junk", "ClipSync_1.0.0_aarch64.app.tar.gz"),
            MacAppTarGz
        );
        assert_eq!(
            offline_update::classify_installer(b"!<arch>\ndeb", "ClipSync_1.0.0_amd64.deb"),
            Deb
        );
        assert_eq!(
            offline_update::classify_installer(b"\xed\xab\xee\xdbrpm", "ClipSync_1.0.0_x86_64.rpm"),
            Rpm
        );
        assert_eq!(
            offline_update::classify_installer(
                &[0x1f, 0x8b, 0x08, 0x00],
                "ClipSync_1.0.0_amd64.AppImage"
            ),
            AppImage
        );
        assert_eq!(
            offline_update::classify_installer(
                b"\x7fELF\x02\x01\x01",
                "ClipSync_1.0.0_amd64.AppImage"
            ),
            AppImage
        );
        assert_eq!(
            offline_update::classify_installer(b"random", "ClipSync_1.0.0_x64-setup.exe"),
            Unknown
        );
        assert_eq!(
            offline_update::classify_installer(b"\x7fELF\x02", "clipboard-note.txt"),
            AppImage,
            "magic wins over a name that says nothing"
        );
    }

    #[test]
    fn tar_paths_that_escape_the_extraction_root_are_unsafe() {
        use std::path::Path;
        assert!(offline_update::tar_path_is_safe(Path::new(
            "ClipSync.app/Contents/Info.plist"
        )));
        assert!(offline_update::tar_path_is_safe(Path::new(
            "./ClipSync.app/Contents/Info.plist"
        )));
        assert!(!offline_update::tar_path_is_safe(Path::new("../evil.txt")));
        assert!(!offline_update::tar_path_is_safe(Path::new(
            "a/../../evil.txt"
        )));
        assert!(!offline_update::tar_path_is_safe(Path::new("/tmp/evil.txt")));
    }

    #[test]
    fn the_app_bundle_is_found_by_walking_up_from_the_executable() {
        let exe = std::path::Path::new("/Applications/ClipSync.app/Contents/MacOS/ClipSync");
        assert_eq!(
            offline_update::app_bundle_for_exe(exe),
            Some(std::path::PathBuf::from("/Applications/ClipSync.app"))
        );
        assert_eq!(
            offline_update::app_bundle_for_exe(std::path::Path::new("/usr/bin/clipsync")),
            None
        );
    }

    #[test]
    fn the_top_level_app_bundle_is_found_under_the_extraction_root() {
        let root = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(root.path().join("ClipSync.app/Contents")).unwrap();
        std::fs::create_dir_all(root.path().join("other")).unwrap();
        assert_eq!(
            offline_update::find_app_bundle(root.path()),
            Some(root.path().join("ClipSync.app"))
        );
        std::fs::remove_dir_all(root.path().join("ClipSync.app")).unwrap();
        assert_eq!(offline_update::find_app_bundle(root.path()), None);
    }

    // ── archive-level tests: compiled and run on the unix CI legs ────────

    #[cfg(unix)]
    fn app_tar_gz() -> Vec<u8> {
        let source = tempfile::tempdir().unwrap();
        let app = source.path().join("ClipSync.app");
        std::fs::create_dir_all(app.join("Contents/MacOS")).unwrap();
        std::fs::create_dir_all(app.join("Contents/Resources")).unwrap();
        std::fs::write(app.join("Contents/Info.plist"), b"<plist/>").unwrap();
        std::fs::write(app.join("Contents/MacOS/ClipSync"), b"binary").unwrap();
        std::fs::write(
            app.join("Contents/Resources")
                .join(format!("{}.dat", "L".repeat(120))),
            b"long data",
        )
        .unwrap();

        let encoder =
            flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
        let mut builder = tar::Builder::new(encoder);
        builder.append_dir_all("ClipSync.app", &app).unwrap();
        builder.into_inner().unwrap().finish().unwrap()
    }

    #[cfg(unix)]
    #[test]
    fn an_app_tar_gz_is_extracted_and_its_bundle_found() {
        let (directory, bundle) = offline_update::extract_app_bundle(&app_tar_gz()).unwrap();
        assert_eq!(bundle.file_name().unwrap(), "ClipSync.app");
        assert_eq!(
            std::fs::read(bundle.join("Contents/Info.plist")).unwrap(),
            b"<plist/>"
        );
        let long = bundle
            .join("Contents/Resources")
            .join(format!("{}.dat", "L".repeat(120)));
        assert_eq!(std::fs::read(long).unwrap(), b"long data");

        // The directory owns the extracted tree until it is dropped.
        drop(directory);
        assert!(!bundle.exists());
    }

    #[cfg(unix)]
    fn tar_gz_raw_name(name: &str, data: &[u8]) -> Vec<u8> {
        let encoder =
            flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
        let mut builder = tar::Builder::new(encoder);
        let mut header = tar::Header::new_gnu();
        header.set_size(data.len() as u64);
        header.set_mode(0o644);
        header.set_entry_type(tar::EntryType::Regular);
        let raw = name.as_bytes();
        assert!(raw.len() < 100, "test entry name is too long");
        header.as_gnu_mut().unwrap().name[..raw.len()].copy_from_slice(raw);
        header.set_cksum();
        builder.append(&header, data).unwrap();
        builder.into_inner().unwrap().finish().unwrap()
    }

    #[cfg(unix)]
    #[test]
    fn a_tar_entry_that_escapes_the_root_is_refused() {
        assert!(offline_update::extract_app_bundle(&tar_gz_raw_name("../evil.txt", b"x")).is_err());
        assert!(
            offline_update::extract_app_bundle(&tar_gz_raw_name("/tmp/evil.txt", b"x")).is_err()
        );
        assert!(
            offline_update::appimage_bytes(&tar_gz_raw_name("../evil.AppImage", b"\x7fELF"))
                .is_err()
        );
    }

    #[cfg(unix)]
    #[test]
    fn an_appimage_is_taken_from_a_gzip_tar_or_from_the_raw_bytes() {
        let payload: &[u8] = b"\x7fELF-appimage-payload";
        let encoder =
            flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
        let mut builder = tar::Builder::new(encoder);
        let mut header = tar::Header::new_gnu();
        header.set_size(payload.len() as u64);
        header.set_mode(0o755);
        header.set_entry_type(tar::EntryType::Regular);
        header.set_path("ClipSync_9.9.9_amd64.AppImage").unwrap();
        header.set_cksum();
        builder.append(&header, payload).unwrap();
        let archive = builder.into_inner().unwrap().finish().unwrap();

        assert_eq!(offline_update::appimage_bytes(&archive).unwrap(), payload);
        assert_eq!(offline_update::appimage_bytes(payload).unwrap(), payload);
        assert!(offline_update::appimage_bytes(b"not an image").is_err());
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn applescript_script_escapes_the_shell_command_it_embeds() {
        let script = offline_update::applescript_script(r#"rm -rf '/tmp/a"b\c'"#);
        assert!(script.starts_with("do shell script \""));
        assert!(script.ends_with("\" with administrator privileges"));
        assert!(script.contains("\\\\"), "backslash must be escaped");
        assert!(script.contains("\\\""), "double quote must be escaped");
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn a_macos_offline_install_refuses_a_payload_that_is_not_an_app_tar_gz() {
        assert!(offline_update::install_macos_from_bytes(
            b"not a tar",
            "ClipSync_1.0.0_x64-setup.exe"
        )
        .is_err());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn a_linux_offline_install_refuses_a_payload_it_cannot_classify() {
        assert!(offline_update::install_linux_from_bytes(
            b"not an installer",
            "ClipSync_1.0.0_x64-setup.exe"
        )
        .is_err());
    }

    /// The staged NSIS install keeps the arguments this launch had, so an
    /// autostart update comes back as an autostart launch instead of opening
    /// the main window.  `/ARGS` is the installer's own switch for that; the
    /// escaping cases are the updater plugin's, which is the behaviour this
    /// mirrors.
    #[cfg(target_os = "windows")]
    #[test]
    fn staged_installer_forwards_this_launch_arguments_to_the_new_build() {
        use std::ffi::OsString;

        let none: Vec<OsString> = Vec::new();
        assert_eq!(nsis_forwarded_args(&none), None);
        assert_eq!(
            nsis_forwarded_args(&[OsString::from("--from-autostart")]),
            Some(OsString::from("/ARGS --from-autostart"))
        );
        assert_eq!(
            nsis_forwarded_args(&[OsString::from("--label"), OsString::from("two words")]),
            Some(OsString::from("/ARGS --label \"two words\""))
        );
    }

    #[cfg(target_os = "windows")]
    #[test]
    fn nsis_argument_escaping_matches_the_updater_plugin() {
        use std::ffi::OsStr;

        let cases = [
            ("something", "something"),
            ("--flag", "--flag"),
            ("--empty=", "--empty="),
            ("--arg=value", "--arg=value"),
            ("some space", "\"some space\""),
            ("--arg value", "\"--arg value\""),
            ("--arg=unwrapped space", "\"--arg=unwrapped space\""),
            ("--arg=\"wrapped\"", "--arg=\\\"wrapped\\\""),
            ("--arg=\"wrapped space\"", "\"--arg=\\\"wrapped space\\\"\""),
            (
                "--arg=midword\"wrapped space\"",
                "\"--arg=midword\\\"wrapped space\\\"\"",
            ),
            ("", "\"\""),
            // NSIS would read a slash as the start of its own option.
            ("--path=/tmp/a", "\"--path=/tmp/a\""),
        ];
        for (original, escaped) in cases {
            assert_eq!(escape_nsis_arg(OsStr::new(original)), OsStr::new(escaped));
        }
    }

    /// A copy a successful update left in `%TEMP%` is swept on a later launch,
    /// but only once it is old enough; fresh copies, directories that are not
    /// private installer copies, and files are left alone.
    #[cfg(target_os = "windows")]
    #[test]
    fn stale_private_installer_copies_are_swept_but_fresh_ones_are_kept() {
        use std::time::{Duration, SystemTime, UNIX_EPOCH};

        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|elapsed| elapsed.as_nanos())
            .unwrap_or(0);
        let root = std::env::temp_dir().join(format!(
            "clipsync-sweep-test-{}-{}",
            std::process::id(),
            stamp
        ));
        std::fs::create_dir_all(&root).unwrap();
        let old = root.join("clipsync-verified-old");
        let other = root.join("not-an-installer-copy");
        let file = root.join("clipsync-verified-file");
        for dir in [&old, &other] {
            std::fs::create_dir_all(dir).unwrap();
            std::fs::write(dir.join("ClipSync_verified_x64-setup.exe"), b"x").unwrap();
        }
        std::fs::write(&file, b"x").unwrap();

        // A day and a second from now: the copy just made is old enough to go,
        // while a directory with another name and a plain file stay.
        prune_installer_copies(
            &root,
            SystemTime::now() + Duration::from_secs(24 * 60 * 60 + 1),
            Duration::from_secs(24 * 60 * 60),
        );
        assert!(!old.exists(), "an old private installer copy is removed");
        assert!(other.exists(), "unrelated directories are not touched");
        assert!(file.exists(), "files are not touched");

        // A copy made now is kept by a sweep at the same moment.
        let fresh = root.join("clipsync-verified-fresh");
        std::fs::create_dir_all(&fresh).unwrap();
        std::fs::write(fresh.join("ClipSync_verified_x64-setup.exe"), b"x").unwrap();
        prune_installer_copies(
            &root,
            SystemTime::now(),
            Duration::from_secs(24 * 60 * 60),
        );
        assert!(fresh.exists(), "a fresh private installer copy is kept");

        let _ = std::fs::remove_dir_all(&root);
    }
}
