"""Windows clipboard implementation using ctypes + Win32 API.

Event-driven monitoring via AddClipboardFormatListener — zero CPU when idle.
"""

import ctypes
import ctypes.wintypes
import logging
import re
import struct
import threading
import time
from io import BytesIO

from internal.clipboard.clipboard import ClipboardMonitor, ClipboardReader, ClipboardWriter
from internal.clipboard.dib import (
    as_bitmapinfoheader,
    bitmapv5_header,
    carries_alpha,
    header_size,
)
from internal.clipboard.format import (
    ClipboardContent,
    ContentType,
    decode_text,
    png_payload,
)

logger = logging.getLogger(__name__)

# Largest image `_ClipboardWriter._set_image` will decode and convert.  A peer
# supplies the payload, and each conversion allocates width*height*4 more than
# once before the BMP buffer; unbounded, one large image was enough to take the
# process down.  4096x4096 matches the cap `emf.render_emf_to_png` already uses.
_MAX_IMAGE_PIXELS = 4096 * 4096

# How many times a refused `AddClipboardFormatListener` is retried, and how long
# to wait between two of them.  Short and few on purpose: this runs on the
# monitor's own thread before its message pump, and `stop()` waits for that
# pump — so the whole retry has to stay well inside the 5 s `stop()` allows.
_LISTENER_ATTEMPTS = 3
_LISTENER_RETRY_DELAY = 0.5

# Win32 API bindings
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
gdi32 = ctypes.windll.gdi32

# The Win32 clipboard can be opened by only one thread at a time.  The reader
# (debounce/timer thread) and the writer (transport recv thread) run on
# different threads, so without this lock a read and a write that overlap drop
# the incoming remote content (OpenClipboard fails while the other thread
# holds it open).
_CLIPBOARD_LOCK = threading.Lock()
_OPEN_CLIPBOARD_RETRIES = 5
_OPEN_CLIPBOARD_RETRY_DELAY = 0.05  # 50 ms

# GDI32 EMF functions
gdi32.SetEnhMetaFileBits.argtypes = [ctypes.c_uint, ctypes.c_char_p]
gdi32.SetEnhMetaFileBits.restype = ctypes.c_void_p
gdi32.DeleteEnhMetaFile.argtypes = [ctypes.c_void_p]
gdi32.DeleteEnhMetaFile.restype = ctypes.c_int
gdi32.GetEnhMetaFileBits.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_char_p]
gdi32.GetEnhMetaFileBits.restype = ctypes.c_uint

# GDI32 bitmap functions (CF_BITMAP is an HBITMAP; pixel data is pulled out
# via GetObjectW + GetDIBits).
gdi32.GetObjectW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
gdi32.GetObjectW.restype = ctypes.c_int
gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
gdi32.DeleteDC.restype = ctypes.c_int
gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
gdi32.SelectObject.restype = ctypes.c_void_p
gdi32.GetDIBits.argtypes = [
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_uint,
    ctypes.c_uint,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_uint,
]
gdi32.GetDIBits.restype = ctypes.c_int

# Set up function signatures
kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.restype = ctypes.c_int
kernel32.GlobalSize.argtypes = [ctypes.c_void_p]
kernel32.GlobalSize.restype = ctypes.c_size_t
kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
kernel32.GlobalFree.restype = ctypes.c_void_p
kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
kernel32.GetModuleHandleW.restype = ctypes.c_void_p

user32.OpenClipboard.argtypes = [ctypes.c_void_p]
user32.OpenClipboard.restype = ctypes.c_int
user32.GetClipboardSequenceNumber.argtypes = []
user32.GetClipboardSequenceNumber.restype = ctypes.c_uint
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = ctypes.c_int
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = ctypes.c_int
user32.GetClipboardData.argtypes = [ctypes.c_uint]
user32.GetClipboardData.restype = ctypes.c_void_p
user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
user32.SetClipboardData.restype = ctypes.c_void_p
user32.EnumClipboardFormats.argtypes = [ctypes.c_uint]
user32.EnumClipboardFormats.restype = ctypes.c_uint
user32.RegisterClipboardFormatW.argtypes = [ctypes.c_wchar_p]
user32.RegisterClipboardFormatW.restype = ctypes.c_uint
user32.AddClipboardFormatListener.argtypes = [ctypes.c_void_p]
user32.AddClipboardFormatListener.restype = ctypes.c_int
user32.RemoveClipboardFormatListener.argtypes = [ctypes.c_void_p]
user32.RemoveClipboardFormatListener.restype = ctypes.c_int
user32.CreateWindowExW.argtypes = [
    ctypes.c_uint,
    ctypes.c_wchar_p,
    ctypes.c_wchar_p,
    ctypes.c_uint,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_void_p,
]
user32.CreateWindowExW.restype = ctypes.c_void_p
user32.DestroyWindow.argtypes = [ctypes.c_void_p]
user32.DestroyWindow.restype = ctypes.c_int
user32.DefWindowProcW.argtypes = [
    ctypes.c_void_p,
    ctypes.c_uint,
    ctypes.c_ulonglong,
    ctypes.c_longlong,
]
user32.DefWindowProcW.restype = ctypes.c_longlong
user32.GetMessageW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
user32.GetMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.c_void_p]
user32.TranslateMessage.restype = ctypes.c_int
user32.DispatchMessageW.argtypes = [ctypes.c_void_p]
user32.DispatchMessageW.restype = ctypes.c_longlong
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None
user32.PostMessageW.argtypes = [
    ctypes.c_void_p,
    ctypes.c_uint,
    ctypes.c_ulonglong,
    ctypes.c_longlong,
]
user32.PostMessageW.restype = ctypes.c_int
user32.RegisterClassW.argtypes = [ctypes.c_void_p]
user32.RegisterClassW.restype = ctypes.c_uint

# Clipboard format constants
CF_TEXT = 1
CF_BITMAP = 2
CF_DIB = 8
CF_UNICODETEXT = 13
CF_HDROP = 15
CF_ENHMETAFILE = 14
CF_DIBV5 = 17  # BITMAPV5HEADER — same layout as DIB, just longer header

# Which of the three bitmap formats says the most about the image it carries.
#
# Windows synthesizes companion formats: putting CF_DIB on the clipboard makes
# CF_BITMAP available, and wide text brings CF_OEMTEXT and CF_LOCALE with it.
# The copies are enumerated *after* the format they were derived from, so a
# reader that simply keeps the last format it maps throws away the best
# capture it was offered — a CF_DIBV5 whose header declares the alpha channel
# loses to the CF_BITMAP Windows made out of it, whose pixels are pulled back
# through GetDIBits with no alpha at all.
_IMAGE_FORMAT_RANK = {CF_BITMAP: 1, CF_DIB: 2, CF_DIBV5: 3}

# Registered formats.  Each name is the whole contract: registering it returns
# the same id that an application which registered the same name publishes
# under, so a name spelled differently from the way the rest of Windows spells
# it would be a format this process writes and nobody else ever reads.
CF_HTML = user32.RegisterClipboardFormatW("HTML Format")
CF_RTF = user32.RegisterClipboardFormatW("Rich Text Format")
# A link.  Browsers publish it as a wide (UTF-16LE) string under the "W" name;
# there is no plain-text copy inside it, which is why `_set_url` offers
# CF_UNICODETEXT alongside when the clip carries no text of its own.
CF_URL = user32.RegisterClipboardFormatW("UniformResourceLocatorW")
# A picture, as the image file the sender had.  This is the format CF_DIB
# cannot cover: an image already encoded as PNG goes out under its own name,
# byte for byte, for the applications that ask for PNG first.
CF_PNG = user32.RegisterClipboardFormatW("PNG")

# The three formats Windows applications publish to ask clipboard monitors not
# to record a copy.  There is no single marker: password managers and the
# "sensitive clipboard" APIs of password vaults use one or another, and the
# convention is that *presence* of the first two means "leave this alone",
# while the third carries a DWORD whose value 0 says the same thing.
#
# Names are registered as written, not invented: the id a name gets is the id
# the publishing application's own registration returns, so a name spelled
# differently would be a format this process alone ever sees — which looks
# exactly like "no application marks its copies".
CF_EXCLUDE_FROM_MONITOR = user32.RegisterClipboardFormatW(
    "ExcludeClipboardContentFromMonitorProcessing"
)
CF_CLIPBOARD_VIEWER_IGNORE = user32.RegisterClipboardFormatW("Clipboard Viewer Ignore")
CF_CAN_INCLUDE_IN_HISTORY = user32.RegisterClipboardFormatW("CanIncludeInClipboardHistory")

# Message constants
WM_CLIPBOARDUPDATE = 0x031D
WM_DESTROY = 0x0002

WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_longlong, ctypes.c_void_p, ctypes.c_uint, ctypes.c_ulonglong, ctypes.c_longlong
)


def _clipboard_dword(fmt: int) -> int | None:
    """The first DWORD of a global-memory clipboard format, or None.

    The clipboard must already be open.  Shared by the concealed-marker check
    below; any failure answers None, which callers treat as "no marker".
    """
    handle = user32.GetClipboardData(fmt)
    if not handle:
        return None
    ptr = kernel32.GlobalLock(handle)
    if not ptr:
        return None
    try:
        if kernel32.GlobalSize(handle) < 4:
            return None
        return struct.unpack("<I", ctypes.string_at(ptr, 4))[0]
    finally:
        kernel32.GlobalUnlock(handle)


def _clipboard_concealed() -> bool:
    """Whether the current clipboard asks monitors not to record its content.

    Read on the monitor's own thread, once per clipboard event, right before
    the callback fires — the same moment the source-app info is captured, so
    both describe that one event.  The marker can be transient (1Password
    clears it, and its own "clear clipboard after N seconds" timer rewrites the
    clipboard), so reading it any later would be reading a different clipboard.

    The clipboard lock is taken because this process's own writer may be
    publishing a remote clip at the same moment and Win32 lets one thread hold
    the clipboard at a time; without it, this check would make a concurrent
    remote write fail for no reason.  A clipboard this process cannot open *is*
    momentary, and "not concealed" is the answer that never silently drops
    content — the capture that follows would fail its own read anyway.
    """
    marker_formats = {fmt for fmt in (CF_EXCLUDE_FROM_MONITOR, CF_CLIPBOARD_VIEWER_IGNORE) if fmt}
    if not marker_formats and not CF_CAN_INCLUDE_IN_HISTORY:
        return False  # registration refused; there is no marker to look for
    with _CLIPBOARD_LOCK:
        if not user32.OpenClipboard(None):
            return False
        try:
            present = set()
            fmt = 0
            while True:
                fmt = user32.EnumClipboardFormats(fmt)
                if fmt == 0:
                    break
                present.add(fmt)
            if marker_formats & present:
                return True
            # "CanIncludeInClipboardHistory" is presence *and* value: the
            # publishing application writes a DWORD, and only 0 means "do not
            # include".
            if CF_CAN_INCLUDE_IN_HISTORY and CF_CAN_INCLUDE_IN_HISTORY in present:
                return _clipboard_dword(CF_CAN_INCLUDE_IN_HISTORY) == 0
            return False
        except Exception:
            logger.debug("Could not inspect the clipboard for concealed markers", exc_info=True)
            return False
        finally:
            user32.CloseClipboard()


class _BITMAP(ctypes.Structure):
    """GDI BITMAP structure (filled by GetObjectW on an HBITMAP)."""

    _fields_ = [
        ("bmType", ctypes.c_long),
        ("bmWidth", ctypes.c_long),
        ("bmHeight", ctypes.c_long),
        ("bmWidthBytes", ctypes.c_long),
        ("bmPlanes", ctypes.c_ushort),
        ("bmBitsPixel", ctypes.c_ushort),
        ("bmBits", ctypes.c_void_p),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    """GDI BITMAPINFOHEADER (40 bytes)."""

    _fields_ = [
        ("biSize", ctypes.c_uint),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", ctypes.c_ushort),
        ("biBitCount", ctypes.c_ushort),
        ("biCompression", ctypes.c_uint),
        ("biSizeImage", ctypes.c_uint),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", ctypes.c_uint),
        ("biClrImportant", ctypes.c_uint),
    ]


class _BITMAPINFO(ctypes.Structure):
    """GDI BITMAPINFO: header plus a scratch color-table slot."""

    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", ctypes.c_uint * 1),
    ]


class _ClipboardReader(ClipboardReader):
    def revision(self):
        """Win32 clipboard sequence number — a no-copy "has it changed?" token.

        Incremented by the system on every clipboard write, so an unchanged
        value between two retry rounds proves the payload is identical without
        reading (copying) it again.  ``None`` on any failure, which sends the
        retry loop back to read+compare.
        """
        try:
            return int(user32.GetClipboardSequenceNumber())
        except Exception:
            logger.debug("GetClipboardSequenceNumber failed", exc_info=True)
            return None

    def read(self) -> ClipboardContent:
        content = ClipboardContent(timestamp=time.time())
        self._image_fmt = ""
        # Serialize with the writer so OpenClipboard never races another
        # thread that holds the clipboard open (see _CLIPBOARD_LOCK).
        with _CLIPBOARD_LOCK:
            if not user32.OpenClipboard(None):
                # Another app may be holding the clipboard open — retry with
                # the same budget as the writer side (_OPEN_CLIPBOARD_RETRIES
                # attempts × _OPEN_CLIPBOARD_RETRY_DELAY).  A shorter reader
                # window silently missed captures whenever a busy app kept
                # the clipboard open a little longer than usual.
                for _ in range(_OPEN_CLIPBOARD_RETRIES - 1):
                    time.sleep(_OPEN_CLIPBOARD_RETRY_DELAY)
                    if user32.OpenClipboard(None):
                        break
                else:
                    return content

            try:
                image_rank = 0
                fmt = 0
                while True:
                    fmt = user32.EnumClipboardFormats(fmt)
                    if fmt == 0:
                        break
                    data = self._get_format_data(fmt)
                    if data:
                        content_type = self._map_format(fmt)
                        if content_type:
                            if (
                                content_type == ContentType.TEXT
                                and fmt == CF_TEXT
                                and ContentType.TEXT in content.types
                            ):
                                continue  # prefer CF_UNICODETEXT already read, skip ANSI
                            if content_type == ContentType.IMAGE_PNG:
                                # Keep the richest of the three, not the last
                                # one enumerated — see _IMAGE_FORMAT_RANK.
                                rank = _IMAGE_FORMAT_RANK.get(fmt, 0)
                                if rank <= image_rank:
                                    continue
                                image_rank = rank
                            content.types[content_type] = data
                            if content_type == ContentType.IMAGE_PNG:
                                content.image_fmt = self._image_fmt
            finally:
                user32.CloseClipboard()

        fmt_count = len(content.types)
        # A vector clip carries no bitmap of its own; browsers (the phone page
        # included) cannot draw EMF.  Render a PNG preview beside the vector so
        # the history has something to show, without changing what a paste
        # puts back on the clipboard.
        emf = content.types.get(ContentType.IMAGE_EMF)
        if emf and ContentType.IMAGE_PNG not in content.types:
            from internal.clipboard.emf import render_emf_to_png

            rendered = render_emf_to_png(emf)
            if rendered:
                content.types[ContentType.IMAGE_PNG] = rendered
                content.image_fmt = "png"
                fmt_count = len(content.types)
        if fmt_count > 0:
            logger.debug("Read %d format(s) from clipboard", fmt_count)
        return content

    def _get_format_data(self, fmt: int) -> bytes | None:
        handle = user32.GetClipboardData(fmt)
        if not handle:
            return None

        if fmt in (CF_TEXT, CF_UNICODETEXT):
            return self._read_text_handle(handle, fmt == CF_UNICODETEXT)
        elif fmt in (CF_HTML, CF_RTF):
            # CF_HTML is UTF-8 per spec (Version 0.9+); CF_RTF is
            # self-describing ASCII or contains \'xx escapes.  Read raw
            # bytes — do NOT round-trip through the system ANSI code page.
            data = self._read_raw_handle(handle)
            if fmt == CF_HTML and data:
                # Strip the CF_HTML envelope so peers store clean HTML
                # instead of our (or another app's) one-time inflation.
                data = self._strip_cf_html(data)
            return data
        elif fmt == CF_URL:
            # A wide string, read through the wide text path: that is what
            # decodes UTF-16LE and drops the terminator.  Read as raw bytes it
            # would be UTF-16 stored as though it were UTF-8 — a link with a
            # NUL between every character.
            return self._read_text_handle(handle, True)
        elif fmt in (CF_DIB, CF_DIBV5):
            return self._read_dib_handle(handle)
        elif fmt == CF_BITMAP:
            return self._read_bitmap_handle(handle)
        elif fmt == CF_ENHMETAFILE:
            return self._read_emf_handle(handle)
        elif fmt == CF_HDROP:
            return self._read_hdrop_handle(handle)
        return None

    @staticmethod
    def _read_raw_handle(handle) -> bytes:
        """Read raw bytes from a global memory handle (no encoding conversion)."""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return b""
        size = kernel32.GlobalSize(handle)
        try:
            return ctypes.string_at(ptr, size).rstrip(b"\x00")
        finally:
            kernel32.GlobalUnlock(handle)

    @staticmethod
    def _strip_cf_html(raw: bytes) -> bytes:
        """Extract clean HTML from a Windows CF_HTML clipboard envelope.

        CF_HTML wraps HTML in a header describing byte offsets plus an
        optional ``<html><body>`` wrapper and ``<!--StartFragment-->`` /
        ``<!--EndFragment-->`` markers.  Strip those so the HTML stored
        locally and broadcast to peers matches what other platforms
        produce, instead of a Windows-specific one-time inflation.
        """
        html = raw.decode("utf-8", errors="replace")

        # Prefer the fragment body when the markers are present (the
        # standard CF_HTML layout, and what _build_cf_html emits).
        start_marker = "<!--StartFragment-->"
        end_marker = "<!--EndFragment-->"
        start = html.find(start_marker)
        end = html.find(end_marker)
        if start != -1 and end != -1 and end > start:
            return html[start + len(start_marker) : end].encode("utf-8")

        # No fragment markers — drop the header (up to the first line that
        # begins with '<') and any <html>/<body> wrapper.
        body_lines = []
        started = False
        for line in html.split("\r\n"):
            if not started:
                if line.lstrip().startswith("<"):
                    started = True
                else:
                    continue
            body_lines.append(line)
        body = "\r\n".join(body_lines)
        body = re.sub(r"</body>\s*</html>\s*$", "", body, flags=re.IGNORECASE)
        body = re.sub(r"^<html[^>]*>\s*<body[^>]*>", "", body, flags=re.IGNORECASE)
        return body.encode("utf-8")

    def _read_text_handle(self, handle, wide: bool) -> bytes:
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return b""
        size = kernel32.GlobalSize(handle)
        try:
            if wide:
                text = ctypes.string_at(ptr, size).decode("utf-16-le")
                return text.rstrip("\x00").encode("utf-8")
            else:
                # CF_TEXT is in the system ANSI code page; decode to Unicode
                # and encode as UTF-8 for cross-platform consistency.
                raw = ctypes.string_at(ptr, size).rstrip(b"\x00")
                try:
                    acp = kernel32.GetACP()
                    codepage = f"cp{acp}"
                except Exception:
                    codepage = "utf-8"
                return raw.decode(codepage, errors="replace").encode("utf-8")
        finally:
            kernel32.GlobalUnlock(handle)

    def _read_dib_handle(self, handle) -> bytes:
        """Read DIB from global memory handle and return raw BMP bytes.

        Builds a complete BMP file (14-byte header + DIB) so the bytes
        form a valid standalone image.  No PIL re-encoding — the raw
        BMP is passed through for zero-loss same-platform transfer.
        """
        try:
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return b""
            try:
                size = kernel32.GlobalSize(handle)
                if size < 40:
                    return b""
                dib = ctypes.string_at(ptr, size)
            finally:
                kernel32.GlobalUnlock(handle)

            # Read BITMAPINFOHEADER to calculate the BMP file header
            bi_size = struct.unpack_from("<I", dib, 0)[0]
            bi_bit_count = struct.unpack_from("<H", dib, 14)[0]
            bi_clr_used = struct.unpack_from("<I", dib, 32)[0]

            # Color table size
            if bi_clr_used != 0:
                color_table_size = bi_clr_used * 4
            elif bi_bit_count <= 8:
                color_table_size = (1 << bi_bit_count) * 4
            else:
                color_table_size = 0

            bf_off_bits = 14 + bi_size + color_table_size
            bf_size = 14 + size

            buf = BytesIO()
            buf.write(struct.pack("<HIHHI", 0x4D42, bf_size, 0, 0, bf_off_bits))
            buf.write(dib)

            self._image_fmt = "bmp"
            return buf.getvalue()
        except Exception:
            logger.debug("Failed to read DIB from clipboard", exc_info=True)
            return b""

    def _read_bitmap_handle(self, handle) -> bytes:
        """Read a CF_BITMAP (an HBITMAP GDI object) into BMP file bytes.

        CF_BITMAP predates CF_DIB: ``GetClipboardData(CF_BITMAP)`` returns a
        GDI bitmap handle whose pixels are not directly readable, so the DIB
        reader above cannot touch it.  Render the bitmap into a 32bpp BI_RGB
        DIB with ``GetDIBits`` and wrap it in a BMP file header (same output
        shape as ``_read_dib_handle``) so CF_BITMAP-only clips are captured
        instead of silently lost.  Any GDI failure returns b"" — the clip is
        skipped exactly as it was before this branch existed.
        """
        try:
            bitmap = _BITMAP()
            if not gdi32.GetObjectW(handle, ctypes.sizeof(bitmap), ctypes.byref(bitmap)):
                return b""
            width = bitmap.bmWidth
            height = bitmap.bmHeight
            if width <= 0 or height <= 0:
                return b""

            hdc = gdi32.CreateCompatibleDC(None)
            if not hdc:
                return b""
            try:
                old = gdi32.SelectObject(hdc, handle)
                # Ask for 32bpp BI_RGB regardless of the source depth so the
                # DIB has a predictable layout (no palette, no compression).
                bmi = _BITMAPINFO()
                bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
                bmi.bmiHeader.biWidth = width
                bmi.bmiHeader.biHeight = height
                bmi.bmiHeader.biPlanes = 1
                bmi.bmiHeader.biBitCount = 32
                bmi.bmiHeader.biCompression = 0  # BI_RGB
                stride = ((width * 32 + 31) // 32) * 4
                pixel_size = stride * height
                pixel_buf = ctypes.create_string_buffer(pixel_size)
                lines = gdi32.GetDIBits(
                    hdc,
                    handle,
                    0,
                    height,
                    pixel_buf,
                    ctypes.byref(bmi),
                    0,  # DIB_RGB_COLORS
                )
                if lines == 0:
                    return b""

                bf_off_bits = 14 + ctypes.sizeof(_BITMAPINFOHEADER)
                bf_size = bf_off_bits + pixel_size
                buf = BytesIO()
                buf.write(struct.pack("<HIHHI", 0x4D42, bf_size, 0, 0, bf_off_bits))
                buf.write(
                    ctypes.string_at(
                        ctypes.byref(bmi.bmiHeader),
                        ctypes.sizeof(_BITMAPINFOHEADER),
                    )
                )
                buf.write(pixel_buf.raw[:pixel_size])

                self._image_fmt = "bmp"
                return buf.getvalue()
            finally:
                gdi32.SelectObject(hdc, old)
                gdi32.DeleteDC(hdc)
        except Exception:
            logger.debug("Failed to read CF_BITMAP from clipboard", exc_info=True)
            return b""

    def _read_emf_handle(self, handle) -> bytes:
        """Read EMF from global memory handle (HENHMETAFILE cast to HGLOBAL)."""
        try:
            size = gdi32.GetEnhMetaFileBits(handle, 0, None)
            if size == 0:
                return b""
            buf = ctypes.create_string_buffer(size)
            written = gdi32.GetEnhMetaFileBits(handle, size, buf)
            if written == 0:
                return b""
            return buf.raw[:written]
        except Exception:
            logger.debug("Failed to read EMF from clipboard", exc_info=True)
            return b""

    def _read_hdrop_handle(self, handle) -> bytes:
        """Read CF_HDROP: extract file paths as newline-separated UTF-8.

        The DROPFILES structure layout:
          pFiles: DWORD  (offset from start to file list, typically 20)
          pt:     POINT  (x, y — 8 bytes)
          fNC:    BOOL   (4 bytes)
          fWide:  BOOL   (4 bytes)
        Total header = 20 bytes, then the double-null-terminated file list.
        """
        try:
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return b""
            size = kernel32.GlobalSize(handle)
            try:
                raw = ctypes.string_at(ptr, size)
            finally:
                kernel32.GlobalUnlock(handle)

            if len(raw) < 24:
                return b""

            # Parse DROPFILES header
            p_files = struct.unpack_from("<I", raw, 0)[0]  # offset to file list
            f_wide = struct.unpack_from("<I", raw, 16)[0]  # non-zero = Unicode

            if p_files >= len(raw):
                return b""

            file_list_start = p_files
            if f_wide:
                # Unicode (UTF-16 LE) — read until double null
                end = file_list_start
                while end < len(raw) - 1:
                    if raw[end] == 0 and raw[end + 1] == 0:
                        break
                    end += 2
                file_data = raw[file_list_start:end]
                paths_text = file_data.decode("utf-16-le", errors="replace")
                paths = [p for p in paths_text.split("\x00") if p]
            else:
                # ANSI — read until double null
                end = file_list_start
                while end + 1 < len(raw):
                    if raw[end] == 0 and raw[end + 1] == 0:
                        break
                    end += 1
                file_data = raw[file_list_start:end]
                paths_text = file_data.decode("mbcs", errors="replace")
                paths = [p for p in paths_text.split("\x00") if p]

            if not paths:
                return b""
            return "\n".join(paths).encode("utf-8")
        except Exception:
            logger.debug("Failed to read CF_HDROP from clipboard", exc_info=True)
            return b""

    def _map_format(self, fmt: int) -> ContentType | None:
        if fmt in (CF_UNICODETEXT, CF_TEXT):
            return ContentType.TEXT
        elif fmt == CF_HTML:
            return ContentType.HTML
        elif fmt == CF_RTF:
            return ContentType.RTF
        elif fmt in (CF_DIB, CF_DIBV5) or fmt == CF_BITMAP:
            return ContentType.IMAGE_PNG
        elif fmt == CF_ENHMETAFILE:
            return ContentType.IMAGE_EMF
        elif fmt == CF_HDROP:
            return ContentType.FILE
        elif fmt == CF_URL:
            return ContentType.URL
        return None


class _ClipboardWriter(ClipboardWriter):
    def write(self, content: ClipboardContent) -> bool:
        # Serialize with the reader (see _CLIPBOARD_LOCK) and retry briefly:
        # the Win32 clipboard can only be opened by one thread at a time, and
        # another app may hold it momentarily.  Silently dropping a remote
        # copy because OpenClipboard failed would lose the synced content.
        with _CLIPBOARD_LOCK:
            opened = False
            for _attempt in range(_OPEN_CLIPBOARD_RETRIES):
                if user32.OpenClipboard(None):
                    opened = True
                    break
                time.sleep(_OPEN_CLIPBOARD_RETRY_DELAY)
            if not opened:
                logger.warning("OpenClipboard failed after retries — dropping remote write")
                return False
            try:
                if not user32.EmptyClipboard():
                    logger.warning("EmptyClipboard failed — refusing remote write")
                    return False

                written = True
                for fmt_type, data in content.types.items():
                    logger.debug("Writing %s to clipboard (%d bytes)", fmt_type.name, len(data))
                    if fmt_type == ContentType.TEXT:
                        landed = self._set_text(data)
                    elif fmt_type == ContentType.HTML:
                        landed = self._set_html(data)
                    elif fmt_type == ContentType.RTF:
                        landed = self._set_custom_format(CF_RTF, data)
                    elif fmt_type == ContentType.IMAGE_PNG:
                        landed = self._set_image(data, content.image_fmt)
                    elif fmt_type == ContentType.IMAGE_EMF:
                        landed = self._set_emf(data)
                    elif fmt_type == ContentType.FILE:
                        landed = self._set_hdrop(data)
                    elif fmt_type == ContentType.URL:
                        landed = self._set_url(
                            data, text_fallback=ContentType.TEXT not in content.types
                        )
                    else:
                        landed = False
                    written = landed and written
                return written and bool(content.types)
            finally:
                user32.CloseClipboard()

    def _set_text(self, data: bytes) -> bool:
        # A peer's TEXT bytes are not guaranteed to be UTF-8 — a zh_CN macOS
        # sends GBK, and a Windows legacy app writes the ANSI code page — so
        # they are decoded by the clipboard's own rules rather than as strict
        # UTF-8.
        #
        # ``errors="replace"`` here is not a fallback, it is data loss.  The
        # U+FFFD it produces is written to the clipboard as a real character,
        # and this machine then polls its own clipboard: the mangled text comes
        # back as a new history row, is synced to the other device, and the
        # original bytes are gone everywhere.  That is the "history shows
        # ���֤������.pdf" report, whose file name arrived as GBK.  A strict
        # decode would at least raise, but it would raise *after*
        # EmptyClipboard() had already wiped what the user was holding.
        text = decode_text(data)
        wide_text = text.encode("utf-16-le") + b"\x00\x00"
        unicode_written = self._set_global_format(CF_UNICODETEXT, wide_text)

        # Also offer CF_TEXT (ANSI, system code page).  Legacy 16-bit apps
        # enumerate only CF_TEXT and paste empty text when the clipboard
        # carries nothing but CF_UNICODETEXT.
        try:
            acp = kernel32.GetACP()
            ansi_text = text.encode(f"cp{acp}", errors="replace") + b"\x00"
        except Exception:
            ansi_text = text.encode("latin-1", errors="replace") + b"\x00"
        self._set_global_format(CF_TEXT, ansi_text)
        return unicode_written

    def _set_html(self, data: bytes) -> bool:
        cf_html = self._build_cf_html(data)
        return self._set_custom_format(CF_HTML, cf_html)

    @staticmethod
    def _build_cf_html(html_bytes: bytes) -> bytes:
        """Wrap raw HTML in the CF_HTML envelope Windows expects."""
        html = html_bytes.decode("utf-8", errors="replace")
        MARKER = "<!--StartFragment-->"  # noqa: N806
        END_MARKER = "<!--EndFragment-->"  # noqa: N806
        frag_start_idx = html.find(MARKER)
        frag_end_idx = html.find(END_MARKER)
        if (
            html.count(MARKER) != 1
            or html.count(END_MARKER) != 1
            or not 0 <= frag_start_idx < frag_end_idx
        ):
            html = f"{MARKER}{html}{END_MARKER}"
            frag_start_idx = 0
            frag_end_idx = len(html) - len(END_MARKER)
        header_tmpl = (
            "Version:0.9\r\n"
            "StartHTML:{start_html:010d}\r\n"
            "EndHTML:{end_html:010d}\r\n"
            "StartFragment:{start_frag:010d}\r\n"
            "EndFragment:{end_frag:010d}\r\n"
        )
        dummy_header = header_tmpl.format(
            start_html=0,
            end_html=0,
            start_frag=0,
            end_frag=0,
        )
        prefix = "<html><body>\r\n"
        suffix = "\r\n</body></html>"
        header_len = len(dummy_header.encode("utf-8"))
        start_html = header_len
        html_encoded = html.encode("utf-8")
        prefix_encoded = prefix.encode("utf-8")
        suffix_encoded = suffix.encode("utf-8")
        start_frag = (
            header_len
            + len(prefix_encoded)
            + len(html[:frag_start_idx].encode("utf-8"))
            + len(MARKER.encode("utf-8"))
        )
        end_frag = header_len + len(prefix_encoded) + len(html[:frag_end_idx].encode("utf-8"))
        end_html = header_len + len(prefix_encoded) + len(html_encoded) + len(suffix_encoded)
        header = header_tmpl.format(
            start_html=start_html,
            end_html=end_html,
            start_frag=start_frag,
            end_frag=end_frag,
        )
        return (header + prefix + html + suffix).encode("utf-8")

    def _set_image(self, data: bytes, image_fmt: str = "") -> bool:
        """Publish a picture, keeping as much of what the sender meant as the
        clipboard can carry.

        Three shapes arrive and each is handled the way that costs it nothing:

        * the payload is already a PNG file — published under the registered
          ``PNG`` format, because that is the file the sender had and a copy of
          it beats any conversion of it,
        * the payload is a BMP file built by this module's own reader — the
          14-byte file header comes off and the DIB goes out, converting
          nothing at all,
        * anything else — the PNG or TIFF a macOS or Linux peer sent — is
          decoded here and built into a DIB.

        An image that declares an alpha channel is published twice: once as
        ``CF_DIBV5``, whose header says the fourth byte of each pixel is alpha,
        and once as the flattened ``CF_DIB`` that a consumer ignoring alpha
        still shows correctly.  Only the first of those existed before, in
        neither form — the alpha was flattened onto white for everybody, so a
        transparent PNG pasted on a white block.
        """
        png = png_payload(data)
        png_written = self._set_global_format(CF_PNG, png) if png is not None else False

        if image_fmt == "bmp" and data[:2] == b"BM":
            # BMP passthrough: strip the 14-byte file header → DIB.  The DIB
            # may still be one that declares alpha — a capture from a V5
            # clipboard came through this same reader — so it is offered both
            # ways rather than flattened here.
            dib = data[14:]
            if carries_alpha(dib):
                dib_written = self._set_dibs(as_bitmapinfoheader(dib), dib)
            else:
                dib_written = self._set_dibs(dib)
            return png_written or dib_written

        try:
            from PIL import Image
        except ImportError:
            return png_written
        try:
            img = Image.open(BytesIO(data))
            width, height = img.size
            # Bounded before anything is allocated.  A peer controls this
            # payload, and the conversions below ask for width*height*4 bytes
            # twice over (RGBA plus the flattened copy) before the BMP buffer
            # and the clipboard copy: a 20000x20000 image is 1.6 GB per pass.
            # `emf.render_emf_to_png` already caps its own renders at the same
            # order of magnitude; this path had no cap at all.
            if width * height > _MAX_IMAGE_PIXELS:
                logger.warning(
                    "Refusing a %dx%d image (over %d pixels) on the clipboard",
                    width,
                    height,
                    _MAX_IMAGE_PIXELS,
                )
                return png_written
            alpha_dib = None
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                # Keep the alpha it came with: a V5 DIB states it in the
                # header, which is the only way any consumer will believe it.
                rgba = img.convert("RGBA")
                alpha_dib = bitmapv5_header(*rgba.size) + rgba.tobytes("raw", "BGRA")
                # …and flatten the copy that goes out as plain CF_DIB, so a
                # consumer which ignores alpha shows white under it rather
                # than the raw colour of a pixel with zero alpha.
                flat = Image.new("RGB", rgba.size, (255, 255, 255))
                flat.paste(rgba, mask=rgba.split()[3])
                img = flat
            elif img.mode != "RGB":
                img = img.convert("RGB")

            buffer = BytesIO()
            img.save(buffer, format="BMP")
            dib_written = self._set_dibs(buffer.getvalue()[14:], alpha_dib)
            return png_written or dib_written
        except Exception:
            logger.debug("Failed to write image to clipboard", exc_info=True)
            return png_written

    def _set_dibs(self, plain: bytes, alpha: bytes | None = None) -> bool:
        """Publish an image as a DIB, and as the alpha-carrying one behind it.

        ``plain`` is what a consumer reading CF_DIB gets: 32 bits without a
        claim, or the flattened copy of an image that had transparency.
        ``alpha`` is the same pixels under a V5 header that says the fourth
        byte is alpha, and it is published second **on purpose**.

        Order is the whole difference between the two for this program's own
        clipboard.  ``EnumClipboardFormats`` walks formats in the order they
        were put on the clipboard, not ascending by id, and this file's reader
        keeps the richest of the three bitmap formats — so the rich one has to
        be the one already there when the walk ends.  Written the other way
        round, a transparent image copied out of a ClipSync window was captured
        back flattened, and a transparent PNG synced between two machines
        arrived opaque.  An application asking for a format by id is unaffected
        either way, and one that walks the list and takes the first gets the
        safest of the two.
        """
        plain_written = self._set_global_format(CF_DIB, plain)
        alpha_written = False
        if alpha is not None:
            alpha_written = self._set_global_format(CF_DIBV5, alpha)
            if alpha_written:
                logger.debug(
                    "Wrote image as CF_DIBV5 (header %d) behind a flattened CF_DIB",
                    header_size(alpha),
                )
        return plain_written or alpha_written

    def _set_url(self, data: bytes, text_fallback: bool = True) -> bool:
        """Publish a link as a link, and as text when there is no text.

        ``UniformResourceLocatorW`` is a wide string ending in a NUL — the form
        browsers publish it in, and the one an application asking for a URL
        expects.  On its own it is a link that only URL-aware applications can
        paste: dropping a link into Notepad would do nothing, so a clip that
        carries no text of its own also gets CF_UNICODETEXT, which is exactly
        the pair a browser puts on the clipboard for the same reason.
        """
        url = data.decode("utf-8", errors="replace").strip()
        if not url:
            return False
        url_written = self._set_global_format(CF_URL, url.encode("utf-16-le") + b"\x00\x00")
        if text_fallback:
            text_written = self._set_text(url.encode("utf-8"))
            return url_written or text_written
        return url_written

    def _set_emf(self, data: bytes) -> bool:
        """Write EMF (Enhanced Metafile) to clipboard. Preserves editable
        vector shapes for PowerPoint, Visio, etc. (Windows only)."""
        enh_meta_file = gdi32.SetEnhMetaFileBits(len(data), data)
        if enh_meta_file:
            if user32.SetClipboardData(CF_ENHMETAFILE, enh_meta_file):
                return True
            logger.warning("SetClipboardData(CF_ENHMETAFILE) failed")
            gdi32.DeleteEnhMetaFile(enh_meta_file)
        else:
            logger.warning("SetEnhMetaFileBits failed — EMF data may be corrupt")
        return False

    def _set_hdrop(self, data: bytes) -> bool:
        """Write file paths (newline-separated UTF-8) as CF_HDROP.

        Builds a DROPFILES structure followed by a double-null-terminated
        wide-char file list so Explorer and other apps can paste as files.
        """
        try:
            paths_text = data.decode("utf-8")
            paths = [p.strip() for p in paths_text.split("\n") if p.strip()]
        except Exception:
            logger.debug("Failed to decode file paths for CF_HDROP")
            return False

        if not paths:
            return False

        wide_paths = "\x00".join(paths) + "\x00\x00"
        wide_bytes = wide_paths.encode("utf-16-le")

        # DROPFILES header: 20 bytes (pFiles offset, pt, fNC, fWide)
        header = struct.pack("<IiiII", 20, 0, 0, 0, 1)  # pFiles=20, fWide=TRUE
        return self._set_global_format(CF_HDROP, header + wide_bytes)

    def _set_global_format(self, fmt: int, data: bytes) -> bool:
        """Hand ``data`` to the clipboard in a movable global block.

        Every format this writer publishes goes through here, because the
        ownership rule is the part that is easy to get wrong: SetClipboardData
        takes the block over on success *only*, so a refused format has to be
        freed here and a successful one must not be.  Freeing a block the
        clipboard now owns corrupts the clip; leaking a refused one is a slow
        leak in the process that copies all day.
        """
        if not data:
            return False
        handle = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
        if not handle:
            logger.warning("GlobalAlloc failed for clipboard format %d", fmt)
            return False
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            logger.warning("GlobalLock failed for clipboard format %d", fmt)
            kernel32.GlobalFree(handle)
            return False
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(fmt, handle):
            logger.warning("SetClipboardData(%d) failed", fmt)
            kernel32.GlobalFree(handle)
            return False
        return True

    def _set_custom_format(self, fmt: int, data: bytes) -> bool:
        """A registered text format, which Windows expects NUL-terminated."""
        return self._set_global_format(fmt, data + b"\x00")


class WindowsClipboardMonitor(ClipboardMonitor):
    """Event-driven clipboard monitor using AddClipboardFormatListener."""

    # WM_CLIPBOARDUPDATE arrives on every change, so there is no poll and no
    # gap to cover: 0.0 is this adapter's real value for the interface, not a
    # placeholder for a number that was never filled in.
    max_poll_interval = 0.0

    def _register_listener(self) -> bool:
        """Ask for WM_CLIPBOARDUPDATE, and try again a bounded number of times.

        A refusal is usually transient — a desktop that has only just come back
        is the common one, which is exactly what an update's own relaunch is —
        but the wait is bounded and short, because this runs on the thread that
        `stop()` is waiting to reach its pump.
        """
        for attempt in range(1, _LISTENER_ATTEMPTS + 1):
            if user32.AddClipboardFormatListener(self._hwnd):
                return True
            logger.warning(
                "AddClipboardFormatListener failed (attempt %d/%d)",
                attempt,
                _LISTENER_ATTEMPTS,
            )
            if attempt < _LISTENER_ATTEMPTS:
                time.sleep(_LISTENER_RETRY_DELAY)
        self._failure = f"AddClipboardFormatListener failed after {_LISTENER_ATTEMPTS} attempts"
        return False

    def __init__(self):
        self._running = False
        self._thread = None
        self._callback = None
        self._hwnd = None
        # Set once _message_loop has reached the pump (or given up), so stop()
        # can tell "no window yet" from "no window ever".  A stop that lands
        # in between used to find _hwnd still None and post nothing, leaving
        # the thread parked in GetMessageW for the life of the process.
        self._ready = threading.Event()
        # Why local capture will not happen, set from the monitor thread. Read
        # through `monitor_error()`; see `ClipboardMonitor.last_error`.
        self._failure: str | None = None

    def start(self, callback):
        logger.info("WindowsClipboardMonitor starting")
        self._callback = callback
        self._running = True
        self._failure = None
        self._ready.clear()
        self._thread = threading.Thread(target=self._message_loop, daemon=True)
        self._thread.start()

    def monitor_error(self) -> str | None:
        """Why no clipboard change will arrive, or None while capture is live.

        A monitor that has not reached its pump yet answers None: it is
        starting, not broken, and the window exists by the time `stop()` can be
        called.  A monitor that gave up names the step that was refused.
        """
        return self._failure

    def stop(self):
        logger.info("WindowsClipboardMonitor stopping")
        self._running = False
        # Wait for the window: it is created on the thread this call is
        # stopping, so a stop issued right after start() saw _hwnd as None and
        # posted no WM_DESTY — and a message-only window with no message to
        # pump never returns from GetMessageW.
        self._ready.wait(timeout=5.0)
        if self._hwnd:
            user32.PostMessageW(self._hwnd, WM_DESTROY, 0, 0)
        elif not self._ready.is_set():
            # Still no window after the wait and no signal it gave up either:
            # there is nothing to post to and no way to make the pump return.
            # The thread is a daemon, so the process can still exit; say so
            # rather than leaving a silent non-stop.
            logger.warning("Clipboard monitor never reached its message pump; it cannot be stopped")
        # Joining is what makes "stopped" true rather than merely requested:
        # without it the listener stays registered and callbacks keep firing
        # after the owner has moved on.
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)
            if thread.is_alive():
                logger.warning("Clipboard monitor thread did not exit on stop")

    def _message_loop(self):
        hinstance = kernel32.GetModuleHandleW(None)

        # Register window class
        class_name = "ClipSyncClipWatcher"
        wndproc = WNDPROC(self._window_proc)

        wndclass = _WNDCLASSW()
        wndclass.lpfnWndProc = wndproc
        wndclass.hInstance = hinstance
        wndclass.lpszClassName = class_name

        atom = user32.RegisterClassW(ctypes.byref(wndclass))
        if not atom:
            # Not fatal on its own, and not decided here: a class this process
            # registered on an earlier run of this thread is already there —
            # the monitor is restarted by the capture-repair path, and Windows
            # refuses the second registration — and every other refusal leaves
            # no usable class at all.  `CreateWindowExW` below settles both:
            # it succeeds when a usable class exists under this name and fails
            # when none does, so no error code is needed to tell them apart.
            logger.warning(
                "RegisterClassW refused the window class; letting CreateWindowExW decide"
            )

        # Create message-only window
        HWND_MESSAGE = -3  # noqa: N806
        self._hwnd = user32.CreateWindowExW(
            0,
            class_name,
            class_name,
            0,
            0,
            0,
            0,
            0,
            HWND_MESSAGE,
            None,
            hinstance,
            None,
        )

        if not self._hwnd:
            # No window class under this name, or one that cannot be used:
            # without a window there is nothing to post a clipboard update to
            # and nothing for `stop()` to destroy, so capture is over.
            self._failure = "CreateWindowExW failed (no message-only window)"
            logger.error("Failed to create message-only window")
            self._ready.set()
            return

        logger.info("Message-only window created successfully")
        # Register for clipboard updates.  Retried, because this is the one
        # step that can be refused transiently — most often on a desktop that
        # has only just come back (an update's relaunch, a session reconnect) —
        # and the old code kept going into the pump on a failure, which left a
        # process that looked healthy and never captured anything.
        if self._register_listener():
            logger.info("Clipboard format listener registered")
        else:
            # The pump still runs: writes to the clipboard are unaffected, and
            # a window that can still be destroyed is what lets `stop()` end
            # the thread.  What is lost is only capture, and it is recorded so
            # the app can say so.
            logger.error(
                "Clipboard format listener was not registered after %d attempts — "
                "local clipboard changes will not be captured",
                _LISTENER_ATTEMPTS,
            )

        # Published before the pump starts: a stop() that arrives from here on
        # has a window to post to, and one that arrived earlier stops waiting.
        self._ready.set()

        # Message pump
        msg = _MSG()
        while self._running:
            result = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if result <= 0:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        user32.RemoveClipboardFormatListener(self._hwnd)
        user32.DestroyWindow(self._hwnd)
        # The class is this process's own, and a monitor that is restarted —
        # the repair path in `LanRuntime` — registers it again from a fresh
        # thread.  Left registered, that second `RegisterClassW` fails with
        # "class already exists", so repairing a broken monitor would replace
        # one failure with another and report it as a new fault.
        user32.UnregisterClassW(class_name, hinstance)

    def _window_proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_CLIPBOARDUPDATE:
            if time.time() < self.suppress_until:
                return 0
            if self._callback:
                try:
                    # Capture source app info and the "do not record" marker
                    # before the callback fires, so we know which app produced
                    # the clipboard content and whether it asked to be left
                    # out of history.  Both describe this event and are read
                    # while it is still the current clipboard.
                    self.last_source_app = self.get_active_app()
                    self.last_concealed = _clipboard_concealed()
                    self._callback()
                except Exception:
                    logger.warning("Clipboard change callback failed", exc_info=True)
            return 0
        elif msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", ctypes.c_uint),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", ctypes.c_void_p),
        ("hIcon", ctypes.c_void_p),
        ("hCursor", ctypes.c_void_p),
        ("hbrBackground", ctypes.c_void_p),
        ("lpszMenuName", ctypes.c_wchar_p),
        ("lpszClassName", ctypes.c_wchar_p),
    ]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint),
        ("wParam", ctypes.c_ulonglong),
        ("lParam", ctypes.c_longlong),
        ("time", ctypes.c_uint),
        ("pt_x", ctypes.c_long),
        ("pt_y", ctypes.c_long),
    ]


def create_monitor(poll_interval: float = 0.4) -> ClipboardMonitor:
    return WindowsClipboardMonitor()


def create_reader() -> ClipboardReader:
    return _ClipboardReader()


def create_writer() -> ClipboardWriter:
    return _ClipboardWriter()
