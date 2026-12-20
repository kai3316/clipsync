"""Source application tracking for clipboard content.

Determines which application was active when clipboard content was
captured, using platform-specific APIs.  Results are cached for 500ms
to avoid expensive OS queries on every clipboard poll.

Platform support:
  - Windows: ctypes + Win32 API (GetForegroundWindow, GetWindowTextW,
             GetWindowThreadProcessId, QueryFullProcessImageNameW)
  - macOS:   in-process NSWorkspace.frontmostApplication via the ctypes ObjC
             bridge in clipboard_darwin; subprocess + osascript (System
             Events) only as a fallback when that bridge is unavailable
  - Linux:   subprocess + xdotool + /proc/PID/comm
"""

import fnmatch
import logging
import platform
import subprocess
import threading
import time

logger = logging.getLogger(__name__)

_SYSTEM = platform.system()

# ---- cache ---------------------------------------------------------

_cache_lock = threading.Lock()
_cache_expires: float = 0.0
_cache_value: dict | None = None
# Whether the cached entry is an answer at all.  "There is no foreground
# application" is a real answer -- Windows hands back a null window handle,
# macOS's osascript exits non-zero, Linux has no xdotool -- and it has to be
# cached like any other.  Keyed on ``_cache_value is not None`` it never was, so
# the 500 ms window expired in exactly the case it was written for: the
# multi-format writes one copy produces (TEXT, HTML, RTF) arrive within a few
# hundred milliseconds of each other, and each one re-ran the OS query instead of
# the cached miss.
_cache_valid = False
_CACHE_TTL = 0.5  # 500 ms


def get_active_app_info() -> dict | None:
    """Return info about the currently-active (foreground) application.

    Returns a dict with keys ``name``, ``process``, and ``title``, or
    ``None`` when the active application cannot be determined.

    The result — a miss included — is cached for 500 ms so that rapid successive
    calls (e.g., from the clipboard monitor polling loop) do not hammer the OS
    with repeated queries.
    """
    global _cache_expires, _cache_value, _cache_valid
    with _cache_lock:
        if _cache_valid and time.time() < _cache_expires:
            return _cache_value

    info = _get_active_app_info_impl()
    with _cache_lock:
        _cache_value = info
        # Stamped after the query, not before: the query can take up to its own
        # timeout (macOS and Linux shell out), and a lifetime measured from
        # before it would leave a cache entry that is already half expired when
        # it is written.
        _cache_expires = time.time() + _CACHE_TTL
        _cache_valid = True

    return info


def is_app_allowed(app_info: dict | None, cfg) -> bool:
    """Check whether clipboard content from *app_info* should be
    captured, based on the app-filter configuration in *cfg*.

    Returns ``True`` when the content is allowed, ``False`` when it
    should be filtered out.

    *cfg* must have these attributes (matches ``Config``):
      - ``app_filter_enabled`` (bool)
      - ``app_filter_mode`` ("blacklist" | "whitelist")
      - ``app_filter_list`` (list[str] of process-name patterns)
      - ``source_exclusion_patterns`` (list[str] of substrings; optional)

    The two rules are separate on purpose and both run: the app filter is a
    blacklist/whitelist over process names, while the source-exclusion list is
    a quick "never record anything from an application whose name/title says
    this" rule.  An application named by an exclusion substring is refused even
    when the whitelist would admit it — the exclusion is the stricter of the
    two, and a defense that a second switch can turn back off is not one.

    The exclusion matches anywhere in the process name, display name or window
    title, case-insensitively: a password manager's window title is often the
    only place its name appears (the process may be a generic helper), which is
    why the whole label is searched and not just the executable name.
    """
    if app_info:
        patterns = [
            pattern.lower()
            for pattern in (getattr(cfg, "source_exclusion_patterns", None) or [])
            if isinstance(pattern, str) and pattern
        ]
        if patterns:
            labels = [
                str(app_info.get(key) or "").lower()
                for key in ("process", "name", "title")
            ]
            if any(pattern in label for pattern in patterns for label in labels):
                return False

    if not cfg.app_filter_enabled:
        return True

    if not app_info:
        # Can't determine the app — allow by default (don't block user)
        return True

    process = (app_info.get("process") or "").lower()
    if not process:
        # Process name unknown (e.g. OpenProcess failed on Windows) — allow by
        # default, matching the "can't determine the app" policy above. Without
        # this, whitelist mode would block the capture since "" matches nothing.
        return True
    app_filter_list = [p.lower() for p in cfg.app_filter_list]

    def _matches(pattern: str) -> bool:
        # fnmatch supports glob patterns (*, ?) in addition to exact names.
        return fnmatch.fnmatch(process, pattern)

    if cfg.app_filter_mode == "whitelist":
        # An empty whitelist would match nothing and silently block every
        # capture — treat it as "not configured yet" and allow, consistent
        # with the unknown-app policy above.
        if not app_filter_list:
            return True
        return any(_matches(p) for p in app_filter_list)

    # blacklist mode (default)
    return not any(_matches(p) for p in app_filter_list)


# ---- platform implementations --------------------------------------


def _get_active_app_info_impl() -> dict | None:
    if _SYSTEM == "Windows":
        return _get_active_app_info_windows()
    elif _SYSTEM == "Darwin":
        return _get_active_app_info_darwin()
    else:
        return _get_active_app_info_linux()


# -- Windows ---------------------------------------------------------


def _get_active_app_info_windows() -> dict | None:
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        # GetForegroundWindow
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None

        # GetWindowTextW — window title
        buf_title = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf_title, 512)
        title = buf_title.value

        # GetWindowThreadProcessId
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

        # OpenProcess + QueryFullProcessImageNameW
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000  # noqa: N806
        h_process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not h_process:
            return {"name": title or "", "process": "", "title": title or ""}

        buf_path = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        success = kernel32.QueryFullProcessImageNameW(
            h_process,
            0,
            buf_path,
            ctypes.byref(size),
        )
        kernel32.CloseHandle(h_process)

        exe_path = buf_path.value if success else ""
        process = exe_path.split("\\")[-1] if exe_path else ""

        # Derive a friendly name from the process
        name = _friendly_name(process, title)
        return {"name": name, "process": process, "title": title or ""}
    except Exception:
        logger.debug("Failed to get active app info on Windows", exc_info=True)
        return None


# -- macOS -----------------------------------------------------------


# Worst case the AppleScript fallback may add to a capture.  On the normal
# macOS path this is never reached (NSWorkspace answers in-process, below);
# it bounds the damage when the ctypes bridge is broken and osascript has to
# be started.  It used to be 2 s, which sat *before* the capture debounce and
# could stall every copy by that much.
_OSASCRIPT_TIMEOUT = 0.75


def _frontmost_app_via_nsworkspace() -> dict | None:
    """Active application from AppKit's NSWorkspace, or None.

    A single in-process ObjC call (``clipboard_darwin.get_frontmost_app_info``)
    with no subprocess: on macOS it returns the localized application name in
    well under a millisecond, where the old ``osascript`` route paid
    100-500 ms -- and up to its 2 s timeout -- on every Mac copy, before the
    capture had even started.  The result keeps the ``{"name", "process",
    "title"}`` shape; ``title`` is "" because NSWorkspace does not expose the
    window title (the AppleScript fallback can still supply one).

    Never raises.  Any import/bridge problem returns None so the caller falls
    back to the AppleScript query.
    """
    try:
        from internal.clipboard.clipboard_darwin import get_frontmost_app_info

        info = get_frontmost_app_info()
    except Exception:
        logger.debug("NSWorkspace frontmost-app lookup unavailable", exc_info=True)
        return None
    if not isinstance(info, dict):
        return None
    name = str(info.get("name") or "").strip()
    if not name:
        return None
    process = str(info.get("process") or "").strip() or name
    title = str(info.get("title") or "")
    return {"name": name, "process": process, "title": title}


def _get_active_app_info_darwin() -> dict | None:
    """Active app on macOS: fast NSWorkspace path first, AppleScript fallback.

    The fast path is the one that runs in practice; the osascript fallback is
    kept for the machines whose ctypes ObjC bridge cannot be built, with a
    bounded timeout so capture is never stalled for seconds.
    """
    try:
        fast = _frontmost_app_via_nsworkspace()
    except Exception:
        # The helper catches its own failures, but the source-tracking lookup
        # runs on the clipboard poll thread before every capture: nothing here
        # may escape and kill that thread.
        logger.debug("NSWorkspace frontmost-app lookup failed", exc_info=True)
        fast = None
    if fast is not None:
        return fast
    return _get_active_app_info_darwin_osascript()


def _get_active_app_info_darwin_osascript() -> dict | None:
    """Active app via System Events AppleScript (slow fallback; never raises)."""
    try:
        script = (
            'tell application "System Events" to '
            "get {name, unix id, title} of "
            "first application process whose frontmost is true"
        )
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            timeout=_OSASCRIPT_TIMEOUT,
        )
        if result.returncode != 0:
            return None

        # Output is like "Finder, 123, " (name, pid, title separated by
        # comma-space).  Split at most twice so a window TITLE containing
        # ", " stays intact in parts[2] instead of being truncated.
        parts = result.stdout.decode("utf-8").strip().split(", ", 2)
        if len(parts) < 2:
            return None

        app_name = parts[0]
        # pid = parts[1] (unused for now)
        title = parts[2] if len(parts) > 2 else ""
        process = app_name

        return {"name": app_name, "process": process, "title": title}
    except Exception:
        logger.debug("Failed to get active app info on macOS", exc_info=True)
        return None


# -- Linux -----------------------------------------------------------


def _get_active_app_info_linux() -> dict | None:
    try:
        # Get active window PID
        pid_result = subprocess.run(
            ["xdotool", "getactivewindow", "getwindowpid"],
            capture_output=True,
            timeout=2,
        )
        if pid_result.returncode != 0:
            return None

        pid = pid_result.stdout.decode("utf-8").strip()

        # Read process name from /proc/PID/comm
        try:
            with open(f"/proc/{pid}/comm") as f:
                proc_comm = f.read().strip()
        except (OSError, FileNotFoundError):
            return None

        # Try to get window title
        title_result = subprocess.run(
            ["xdotool", "getactivewindow", "getwindowname"],
            capture_output=True,
            timeout=2,
        )
        title = title_result.stdout.decode("utf-8").strip() if title_result.returncode == 0 else ""

        name = _friendly_name(proc_comm, title)
        return {"name": name, "process": proc_comm, "title": title}
    except Exception:
        logger.debug("Failed to get active app info on Linux", exc_info=True)
        return None


# ---- helpers --------------------------------------------------------


def _friendly_name(process: str, title: str = "") -> str:
    """Derive a human-friendly app name from the process name."""
    if not process:
        return title or ""
    # Strip common extensions
    for ext in (".exe", ".app", ".App"):
        if process.lower().endswith(ext):
            process = process[: -len(ext)]
    # Title-case
    if "_" in process or "-" in process:
        parts = process.replace("_", " ").replace("-", " ").split()
        process = " ".join(p.capitalize() for p in parts)
    elif process.islower() or process.isupper():
        process = process[0].upper() + process[1:] if process else ""
    return process
