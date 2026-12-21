"""Path/URL safety helpers for the web API.

The web API is reachable from any LAN client holding the bearer token, so
filesystem paths supplied by clients must be confined to ClipSync-owned
directories.  Without this, a token holder could point an import/send
handler at any file on the host (e.g. ``~/.ssh/id_rsa``) and read it back.
"""

import ipaddress
import os
import socket
import stat
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

# URL schemes the /api/nav endpoint is allowed to open locally.  Everything
# else (file://, javascript:, data:, …) is rejected to prevent a token holder
# from driving local desktop behaviour beyond the app's intent.
_ALLOWED_NAV_SCHEMES = {"http", "https"}

# Network ranges an outbound request must never resolve into.  The user names
# the translation endpoint explicitly and a self-hosted LibreTranslate lives on
# a home network or on the machine itself, so private space and loopback are
# legitimate destinations and are allowed.
#
# What is not: link-local, which is where every cloud metadata service sits
# (169.254.169.254), and the multicast/reserved/unspecified blocks that are
# never a service address.  The other half of this defence is refusing
# redirects — see ``_NoRedirect`` — because a redirect names a second
# destination this check never saw.
_BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "0.0.0.0/8",
        "169.254.0.0/16",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "::/128",
        "::ffff:169.254.0.0/112",  # IPv4-mapped link-local (cloud metadata)
        "64:ff9b::/96",  # NAT64
        "ff00::/8",
    )
)

# Extensions whose default handler *runs* the file (or a macro inside it)
# instead of showing its contents.  The web "open" action asks the OS to hand
# the file to its default application, so a token holder could otherwise drop
# a program into the received-files directory and launch it on this computer.
# The list is deliberately about execution, not about what a phone may send:
# any of these still uploads, downloads and transfers normally; only opening
# it *on the host from the web* is refused.
_UNSAFE_OPEN_EXTENSIONS = frozenset({
    # Windows executables, scripts, launchers and installers.
    ".exe", ".com", ".bat", ".cmd", ".ps1", ".psm1", ".psd1", ".ps1xml",
    ".pssc", ".psrc", ".cdxml", ".vbs", ".vbe", ".js", ".jse", ".wsf",
    ".wsh", ".msi", ".msp", ".msc", ".scr", ".pif", ".cpl", ".hta",
    ".lnk", ".url", ".reg", ".inf", ".jar", ".chm", ".dll", ".gadget",
    ".application", ".appref-ms", ".settingcontent-ms",
    # Macro-enabled Office documents.
    ".docm", ".dotm", ".xlsm", ".xltm", ".xlam", ".xlsb", ".pptm",
    ".potm", ".ppam",
    # macOS application bundles, installers, scripts and launchd configuration.
    ".app", ".command", ".terminal", ".scpt", ".scptd", ".workflow",
    ".pkg", ".mpkg", ".dmg", ".action", ".applescript", ".mobileconfig",
    ".plist",
    # Linux desktop launchers, shells and other runnable formats.
    ".desktop", ".sh", ".bash", ".zsh", ".fish", ".csh", ".ksh", ".run",
    ".appimage", ".bin", ".py", ".pyw", ".pl", ".rb", ".lua", ".awk",
    ".php",
})

# File headers that identify an executable whatever the name says.  A PE
# renamed ``invoice.txt`` is still a program to the OS loader; refusing on the
# bytes means the extension list cannot be sidestepped by renaming.
_EXECUTABLE_MAGICS = (
    b"MZ",  # Windows PE/COFF
    b"\x7fELF",  # Linux/BSD ELF
)
_MACHO_MAGICS = (
    b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe",  # Mach-O 32-bit, both endian
    b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe",  # Mach-O 64-bit, both endian
    b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca",  # universal ("fat") binaries
    b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca",  # fat64
)


def confine_path(path: str, root: Path) -> Path | None:
    """Resolve *path* and return it only if it lies within *root*.

    Returns ``None`` (rejected) for empty input or any path outside *root*,
    including those that escape via ``..`` or symlinks.
    """
    if not path:
        return None
    try:
        resolved = Path(os.path.realpath(os.path.expanduser(path)))
        root_resolved = Path(os.path.realpath(root))
    except (OSError, ValueError):
        return None
    if resolved.is_relative_to(root_resolved):
        return resolved
    return None


def is_safe_nav_url(url: str) -> bool:
    """Return True only for http/https URLs."""
    if not url:
        return False
    scheme = url.split(":", 1)[0].lower() if ":" in url else ""
    return scheme in _ALLOWED_NAV_SCHEMES


def _real(path) -> Path:
    """realpath + expanduser, or something that compares unequal to anything."""
    try:
        return Path(os.path.realpath(os.path.expanduser(str(path))))
    except (OSError, ValueError):
        return Path(os.path.join(os.sep, "\0unresolvable"))


def _system_roots() -> list[Path]:
    """Places no user data directory should ever be.

    On Windows the environment variables are the authoritative location, but
    they can be absent — a service context, a stripped environment — and the
    blocklist would then be empty, which is the one outcome that must not
    happen.  The well-known defaults are therefore added alongside whatever
    the environment says.
    """
    out: list[Path] = []
    if os.name == "nt":
        for var in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
            value = os.environ.get(var)
            if value:
                out.append(_real(value))
        drive = os.path.splitdrive(os.path.expanduser("~"))[0] or os.path.splitdrive(
            os.environ.get("SYSTEMROOT", "")
        )[0]
        if not drive:
            drive = "C:"
        out.extend(_real(p) for p in (f"{drive}\\Windows", f"{drive}\\Program Files"))
    else:
        out.extend(
            _real(p)
            for p in (
                "/etc",
                "/usr",
                "/bin",
                "/sbin",
                "/lib",
                "/lib64",
                "/var",
                "/sys",
                "/proc",
                "/dev",
                "/boot",
                "/root",
                "/System",
                "/Library",
                "/private",
            )
        )
    return out


def _other_user_homes() -> list[Path]:
    """Home directories that are not this user's."""
    home = _real(os.path.expanduser("~"))
    bases = []
    if os.name == "nt":
        parent = home.parent
        if parent != home:
            bases.append(parent)
    else:
        bases.extend([Path("/home"), Path("/Users")])
    out: list[Path] = []
    for base in bases:
        try:
            entries = list(base.iterdir())
        except (OSError, ValueError):
            continue
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
            except OSError:
                continue
            resolved = _real(entry)
            if resolved != home:
                out.append(resolved)
    return out


# `_system_roots()` and `_other_user_homes()` walk the drive root / the users
# directory and resolve every entry, and `is_safe_receive_dir` runs on every
# request that touches the upload directory — including the file panel's
# polling.  Cached for a short window: the set changes when a user account is
# added or the drive layout changes, never inside a session.
_HOST_ROOTS_TTL = 60.0
_host_roots_cache: tuple[float, tuple[list[Path], list[Path]]] | None = None
_host_roots_lock = threading.Lock()


def _host_roots() -> tuple[list[Path], list[Path]]:
    with _host_roots_lock:
        now = time.monotonic()
        cached = _host_roots_cache
        if cached is not None and now - cached[0] < _HOST_ROOTS_TTL:
            return cached[1]
        roots = (_system_roots(), _other_user_homes())
        globals()["_host_roots_cache"] = (now, roots)
        return roots


def _autostart_roots() -> list[Path]:
    """Directories whose contents are run at login/boot.

    A receive directory at (or below) one of these would let the web upload
    endpoint plant a file that is executed at the next login — persistence
    rather than a one-off launch.  The set is assembled from every supported
    platform, not just the one running: an unusual path on the "wrong" OS is
    no loss, and the check then behaves the same wherever it is tested.

    Resolution goes through ``_real``, so case differences and symlinks are
    handled, and nothing here requires the directory to exist: a path that
    would be created under the Startup folder is refused before it exists.
    """
    home = os.path.expanduser("~")
    raw: list[str] = [
        # macOS: launch agents/daemons and legacy login items.
        os.path.join(home, "Library", "LaunchAgents"),
        "/Library/LaunchAgents",
        "/Library/LaunchDaemons",
        "/System/Library/LaunchDaemons",
        os.path.join(home, "Library", "StartupItems"),
        "/Library/StartupItems",
        # Linux: XDG autostart, systemd units and shell profile hooks.
        os.path.join(home, ".config", "autostart"),
        "/etc/xdg/autostart",
        os.path.join(home, ".config", "systemd"),
        "/etc/systemd",
        "/etc/init.d",
        "/etc/profile.d",
    ]
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    if xdg_config:
        raw.extend(
            [
                os.path.join(xdg_config, "autostart"),
                os.path.join(xdg_config, "systemd"),
            ]
        )
    # Windows: the environment is authoritative, but it can be absent in a
    # service context.  The well-known locations under the profile / drive are
    # added as fallbacks so a stripped environment cannot empty the blocklist.
    appdata = os.environ.get("APPDATA")
    if not appdata and home:
        appdata = os.path.join(home, "AppData", "Roaming")
    programdata = os.environ.get("PROGRAMDATA") or os.environ.get("ALLUSERSPROFILE")
    if not programdata and home:
        drive = os.path.splitdrive(home)[0]
        if drive:
            programdata = os.path.join(drive + os.sep, "ProgramData")
    for base in (appdata, programdata):
        if base:
            # The whole Start Menu root, not only Programs\Startup: every
            # shortcut dropped in either tree is one the user may be social
            # engineered into clicking.
            raw.append(os.path.join(base, "Microsoft", "Windows", "Start Menu"))
    return [_real(p) for p in raw]


def _open_suffixes(name: str) -> tuple[str, ...]:
    """Lower-cased suffixes worth checking for a file name.

    Windows drops trailing dots and spaces from a name and treats ``:`` as the
    start of an alternate data stream, so ``invoice.exe.`` and
    ``invoice.exe:preview.txt`` are both the program ``invoice.exe`` to it.
    Every colon-separated part is checked so those spellings cannot smuggle an
    extension past the list.  The resolved name is used, so a directory in the
    path named like a program is not mistaken for the file's own extension.
    """
    out: set[str] = set()
    for part in name.lower().split(":"):
        cleaned = part.strip(" .")
        if not cleaned:
            continue
        suffix = Path(cleaned).suffix
        if suffix:
            out.add(suffix)
    return tuple(sorted(out))


def _has_executable_header(head: bytes) -> bool:
    """Whether *head* starts with a program image or a script shebang."""
    if head.startswith(b"\xef\xbb\xbf"):  # UTF-8 BOM before a shebang
        head = head[3:]
    if head.startswith(b"#!"):
        return True
    if any(head.startswith(magic) for magic in _EXECUTABLE_MAGICS):
        return True
    return head[:4] in _MACHO_MAGICS


def web_open_refusal(path) -> str:
    """Why *path* must not be opened from the web, or ``""`` when it may be.

    ``/api/file/open`` asks the OS to launch a received file with its default
    application.  A bearer token is enough to reach that route and to upload
    into the same directory, so without this check a phone (or anything that
    obtained the token) could place an executable there and run it on this
    computer.  The refusal is by *type*, not by name alone: executable headers
    and the POSIX executable bit are checked because renaming a program to
    ``.txt`` does not make it one.

    Symlinks, directories, missing and unreadable paths are refused too: the
    route resolves through ``confine_path`` already, but this helper stays
    safe on its own and closes the gap between the two checks.  Returns a
    short reason code rather than a message so callers can answer in their
    own words.
    """
    text = str(path or "").strip()
    if not text:
        return "empty_path"
    expanded = os.path.expanduser(text)
    try:
        info = os.lstat(expanded)
    except FileNotFoundError:
        return "not_found"
    except (OSError, ValueError):
        return "unresolvable"
    if stat.S_ISLNK(info.st_mode):
        return "symlink"
    if stat.S_ISDIR(info.st_mode):
        return "directory"
    if not stat.S_ISREG(info.st_mode):
        return "not_regular_file"

    resolved = _real(expanded)
    if any(suffix in _UNSAFE_OPEN_EXTENSIONS for suffix in _open_suffixes(resolved.name)):
        return "unsafe_extension"
    # On POSIX an executable bit is how the shell/desktop decides a file can
    # be run, so an extensionless script marked executable is refused there.
    # Windows has no such bit, and the mode bits it reports are synthetic.
    if os.name != "nt" and info.st_mode & 0o111:
        return "executable_bit"

    try:
        with open(resolved, "rb") as handle:
            # Re-check what was actually opened: a file swapped between lstat
            # and open must not turn a plain name into another kind of target.
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode):
                return "not_regular_file"
            head = handle.read(512)
    except FileNotFoundError:
        return "not_found"
    except (OSError, ValueError):
        return "unreadable"
    if _has_executable_header(head):
        return "executable_header"
    return ""


def is_safe_receive_dir(path: str) -> tuple[bool, str]:
    """Whether *path* may become the directory received files land in.

    Empty means "not configured" and is accepted — the caller falls back to
    the default.  Anything non-empty is refused when it is a system
    directory, a drive/filesystem root, another user's home, a dotfile
    directory inside this user's home (``~/.ssh``, ``~/.aws``, ``~/.gnupg``),
    or an autostart/login-item directory (Windows Start Menu, macOS launch
    agents, Linux XDG autostart and systemd).

    This is the check ``file_receive_dir`` never had.  Every read and write
    handler confines itself to that directory, which is the right shape, but
    the directory itself was settable to anything — so the confinement marked
    the boundary of a directory the client chose, and a token holder could
    pick ``~/.ssh`` and then list, download, overwrite and delete it through
    the ordinary file endpoints.

    It is a blocklist rather than an allowlist on purpose: a receive
    directory on another drive or in a project folder is an ordinary thing
    for the user to want, and confining this to ``~`` would refuse it.
    """
    text = (path or "").strip()
    if not text:
        return True, ""
    resolved = _real(text)

    # A filesystem root ("C:\", "/") is refused: not a directory anyone keeps
    # uploads in, and it is what a too-short or too-clever value resolves to.
    try:
        if resolved == _real(resolved.anchor):
            return False, "filesystem_root"
    except (OSError, ValueError):
        return False, "unresolvable"

    # The home directory itself is refused.  ``~`` is not a place anyone keeps
    # uploads in, and every handler confines itself to *inside* the receive
    # directory — so a receive directory of ``~`` confines nothing and leaves
    # ``~/.ssh``, ``~/.aws`` and ``~/.gnupg`` listable, downloadable and
    # deletable through the ordinary file endpoints.  It also has to be refused
    # explicitly: the hidden-directory check below reads the path *relative* to
    # home, and for ``~`` itself that is empty, so nothing there could catch it.
    home = _real(os.path.expanduser("~"))
    if resolved == home:
        return False, "home_directory"

    # Checked before the system-directory list: several of these live under
    # /Library or ProgramData, and the specific reason is the useful one.  A
    # receive directory here (or below it) lets an upload be executed at the
    # next login, which is persistence — not just an unwanted file.
    for root in _autostart_roots():
        if resolved.is_relative_to(root):
            return False, "autostart_directory"

    system_roots, other_homes = _host_roots()
    for root in system_roots:
        if resolved.is_relative_to(root):
            return False, "system_directory"
    for root in other_homes:
        if resolved.is_relative_to(root):
            return False, "other_users_home"

    # Inside this home, dotfile directories hold credentials and keys; a
    # non-hidden directory is an ordinary place to put downloads.
    if resolved.is_relative_to(home):
        try:
            relative = resolved.relative_to(home)
        except ValueError:
            relative = None
        if relative is not None and any(part.startswith(".") for part in relative.parts):
            return False, "hidden_directory"

    return True, ""


#: Longest single AI-config custom watch path the settings surface accepts.
#: The profile table caps the *count* (``ai_profiles.MAX_CUSTOM_PATHS``); this
#: caps one entry so a malformed frame cannot ask the collector to stat a
#: megabyte-long path.
MAX_AI_CUSTOM_PATH_LEN = 4096

#: Longest ``ai_config_tools`` value accepted, mirroring the RPC frame bound.
MAX_AI_TOOL_KEYS = 32

#: POSIX system trees, checked against the *literal* spelling before
#: realpath resolution.  On Windows ``/etc`` resolves to ``<current drive>:\etc``
#: which is not a system directory there, so a cross-platform blocklist that
#: only looked at resolved paths let the exact value the audit named through.
#: The literal check only rejects values written in POSIX-root form; a real
#: Windows folder such as ``C:\dev`` is judged by the resolved Windows policy
#: and is not caught by the POSIX ``/dev`` entry.
_POSIX_SYSTEM_TREES = (
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/var",
    "/sys",
    "/proc",
    "/dev",
    "/boot",
    "/root",
    "/system",
    "/library",
    "/private",
)


def _posix_literal_system_tree(text: str) -> bool:
    raw = text.replace("\\", "/")
    if not raw.startswith("/"):
        return False
    import posixpath

    collapsed = "/" + posixpath.normpath(raw).lstrip("/")
    low = collapsed.lower()
    return any(low == tree or low.startswith(tree + "/") for tree in _POSIX_SYSTEM_TREES)


def _home_container_roots(home: Path) -> list[Path]:
    """Directories whose immediate children are users' home directories."""
    containers = {home.parent, _real("/home"), _real("/Users")}
    if os.name == "nt":
        drive = os.path.splitdrive(str(home))[0]
        if drive:
            containers.add(_real(os.path.join(drive + os.sep, "Users")))
    return [c for c in containers if c != home and c != Path(c.anchor)]


def is_safe_ai_custom_path(path) -> tuple[bool, str]:
    """Whether *path* may be saved as an AI-config custom watch root.

    A custom watch root is collected, hashed and served to paired peers, so it
    carries the same "not the whole home directory, not a credentials dotdir,
    not a system/autostart location" policy as the receive directory (see
    :func:`is_safe_receive_dir`).  The well-known AI tool dotdirs stay reachable
    through their built-in profiles; a *custom* root is an ordinary user
    folder, which is what the older validator (dedupe + truncate only) let a
    LAN token holder turn into ``~`` or ``~/.ssh``.

    Returns ``(True, "")`` or ``(False, reason)``.
    """
    if not isinstance(path, str):
        return False, "type"
    text = path.strip()
    if not text:
        return False, "empty"
    if len(text) > MAX_AI_CUSTOM_PATH_LEN:
        return False, "too_long"
    if "\x00" in text:
        return False, "unresolvable"
    if _posix_literal_system_tree(text):
        return False, "system_directory"
    ok, why = is_safe_receive_dir(text)
    if not ok:
        return False, why
    # Parent-of-home is the gap the resolved blocklist alone leaves open:
    # `~/..` is `/home` (or `C:\Users`), which is not itself "the home
    # directory" nor a listed other user's home, yet walking it recursively
    # reads every other account's files.  Any ancestor of home is refused, as
    # are the container directories themselves.
    resolved = _real(text)
    home = _real(os.path.expanduser("~"))
    if home == resolved or home.is_relative_to(resolved):
        return False, "home_directory"
    for container in _home_container_roots(home):
        # The container itself, or any directory under it that is not under
        # this user's own home, belongs to (or is reserved for) another
        # account — including a home that does not exist yet.
        if resolved == container or (
            resolved.is_relative_to(container) and not resolved.is_relative_to(home)
        ):
            return False, "other_users_home"
    return True, ""


def normalize_ai_custom_paths(paths) -> tuple[list[str] | None, str]:
    """Normalize + safety-check the ``ai_config_custom_paths`` list.

    Returns ``(cleaned, "")`` or ``(None, error)``.  Empties and duplicates are
    dropped the same way ``ai_profiles.validate_custom_paths`` always did, but
    an unsafe entry rejects the whole save instead of being silently kept.
    Shared by the HTTP settings surface, the RPC ``settings.update`` path and
    ``Application.update_ai_profiles`` (``ai.profiles.update``) so all three
    enforce one policy.
    """
    from internal.sync import ai_profiles

    if not isinstance(paths, list):
        return None, "ai_config_custom_paths_type"
    if len(paths) > ai_profiles.MAX_CUSTOM_PATHS:
        return None, "ai_config_custom_paths_too_many"
    cleaned: list[str] = []
    for raw in paths:
        if not isinstance(raw, str):
            return None, "ai_config_custom_paths_type"
        text = raw.strip()
        if not text or text in cleaned:
            continue
        ok, why = is_safe_ai_custom_path(text)
        if not ok:
            return None, "ai_config_custom_paths_" + why
        cleaned.append(text)
    return cleaned, ""


def normalize_ai_tool_keys(keys) -> tuple[list[str] | None, str]:
    """Normalize + bound the ``ai_config_tools`` list.

    Unknown keys are dropped (the profile table is the authority, as it always
    was), but a malformed value or an over-long list is refused explicitly
    rather than silently truncated.
    """
    from internal.sync import ai_profiles

    if not isinstance(keys, list):
        return None, "ai_config_tools_type"
    if len(keys) > MAX_AI_TOOL_KEYS:
        return None, "ai_config_tools_too_many"
    if any(not isinstance(item, str) or len(item) > 128 for item in keys):
        return None, "ai_config_tools_type"
    return ai_profiles.validate_tool_keys(keys), ""


def blocked_address_reason(ip_text: str) -> str:
    """Why a connection to *ip_text* is refused, or ``""`` when it is allowed.

    The one place the address policy lives, so the pre-flight check on a URL
    and the check on the socket that was actually connected cannot drift apart.
    """
    try:
        addr = ipaddress.ip_address(ip_text)
    except ValueError:
        return "unresolvable"
    # Normalised first: an IPv4-mapped IPv6 literal (::ffff:169.254.169.254)
    # is an IPv6Address, and comparing one against an IPv4 network is
    # silently False — so writing the metadata service in that form walked
    # straight past the blocklist.
    # ``ipv4_mapped`` exists only on an IPv6Address, which is exactly the
    # case that needs it.
    addr = getattr(addr, "ipv4_mapped", None) or addr
    if addr.is_multicast or addr.is_reserved or addr.is_unspecified:
        return "reserved_address"
    if any(addr in net for net in _BLOCKED_NETWORKS):
        return "private_address"
    return ""


def is_safe_outbound_url(url: str) -> tuple[bool, str]:
    """Whether the app may make an outbound request to *url*.

    Rejects anything but http/https, and any host whose DNS answers land in
    link-local (every cloud metadata service), multicast or reserved space.
    Every resolved address is checked, not just the first: a name that answers
    with both a public and a private address is still a way in.

    Private space and loopback are deliberately allowed — the endpoint is one
    the user typed, and a self-hosted translation service sits on exactly those
    addresses.  A redirect is not, which is why the caller must also refuse
    them (``_NoRedirect``).

    Returns ``(True, "")`` or ``(False, reason)``.
    """
    text = (url or "").strip()
    if not text:
        return False, "empty"
    parts = urlsplit(text)
    if parts.scheme.lower() not in _ALLOWED_NAV_SCHEMES:
        return False, "scheme"
    host = parts.hostname
    if not host:
        return False, "no_host"
    try:
        # ``.port`` raises ValueError on anything that is not a number in
        # 0..65535 — a value the config file can perfectly well hold, and one
        # that would otherwise escape as a 500 on every request that reads it.
        port = parts.port
    except ValueError:
        return False, "bad_port"
    if port is not None and not (0 < port < 65536):
        return False, "bad_port"
    try:
        answers = socket.getaddrinfo(host, port or 443, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, OSError, UnicodeError, ValueError):
        return False, "unresolvable"
    if not answers:
        return False, "unresolvable"
    for _family, _type, _proto, _canon, sockaddr in answers:
        reason = blocked_address_reason(sockaddr[0])
        if reason:
            return False, reason
    return True, ""
