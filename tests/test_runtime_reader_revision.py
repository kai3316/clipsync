"""The runtime's reader wrapper must expose the clipboard revision probe.

`LanRuntime` hands `SyncManager` a small `_Reader` wrapper (for read-error
reporting), not the platform reader.  The 0 ms capture fast path in
`capture_with_retry` looks for `reader.revision()`: if the wrapper did not
delegate it, every real capture silently stayed on the old read-twice / 40 ms
path while unit tests with bare readers saw the fast path.  Pin the delegation
and the resulting single-read capture through the wrapper.
"""

from __future__ import annotations

from internal.clipboard.format import ClipboardContent, ContentType
from internal.clipboard.retry import capture_with_retry
from internal.infrastructure.runtime.lan import _Reader


class _Owner:
    def __init__(self):
        self.errors = []

    def _error(self, code, *_args):
        self.errors.append(code)


class _ProbedReader:
    def __init__(self):
        self.reads = 0
        self.token = 7

    def revision(self):
        return self.token

    def read(self):
        self.reads += 1
        return ClipboardContent(types={ContentType.TEXT: b"hello"})


class _NoProbeReader:
    def read(self):
        return ClipboardContent(types={ContentType.TEXT: b"hello"})


class _BrokenProbeReader(_NoProbeReader):
    def revision(self):
        raise OSError("probe unavailable")


def test_runtime_reader_wrapper_delegates_revision_and_keeps_text_fast_path():
    reader = _ProbedReader()
    wrapped = _Reader(_Owner(), reader)

    assert wrapped.revision() == 7
    content = capture_with_retry(wrapped)

    assert content.types[ContentType.TEXT] == b"hello"
    # The token did not move during the read, so the text is settled and the
    # wrapper must not fall back to the second read / 40 ms sleep.
    assert reader.reads == 1


def test_runtime_reader_wrapper_reports_no_probe_for_plain_or_broken_readers():
    assert _Reader(_Owner(), _NoProbeReader()).revision() is None
    assert _Reader(_Owner(), _BrokenProbeReader()).revision() is None


def test_a_broken_probe_keeps_the_safe_read_compare_retry_path():
    reader = _BrokenProbeReader()
    wrapped = _Reader(_Owner(), reader)
    content = capture_with_retry(wrapped)
    assert content.types[ContentType.TEXT] == b"hello"
