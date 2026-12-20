"""First history row id 0 is a real id, not "no id" for a FILE offer.

A fresh SQLite history numbers its first row ``0``.  The capture path used
``add(...) or ""``, so that first FILE clip lost its offer id and encoded to
nothing (FILE_UNSERVABLE): the file silently never left this machine until
some earlier row existed.  Only ``None`` means "no row".
"""

from __future__ import annotations

from internal.clipboard import file_ref
from internal.clipboard.format import ClipboardContent, ContentType, SyncMessage
from internal.clipboard.history_db import ClipboardHistoryDB
from internal.protocol.codec import ENCODE_REASON_OK, decode_message, encode_message_ex
from internal.sync.manager import SyncManager


class _Monitor:
    max_poll_interval = 0.0
    last_source_app = None
    last_concealed = False

    def start(self, callback):
        self.callback = callback

    def stop(self):
        pass

    def suppress_for(self, _seconds):
        pass


class _Reader:
    def read(self):
        return ClipboardContent()


class _Writer:
    def write(self, _content):
        return True


def test_the_first_file_copy_gets_its_zero_entry_id_and_a_valid_offer(tmp_path):
    path = tmp_path / "first.txt"
    path.write_text("first file", encoding="utf-8")
    history = ClipboardHistoryDB(storage_path=str(tmp_path / "history.db"))
    try:
        manager = SyncManager(
            "local",
            "Local",
            reader=_Reader(),
            writer=_Writer(),
            monitor=_Monitor(),
            history=history,
            retry_enabled=False,
            sync_debounce=0.0,
        )
        content = ClipboardContent(types={ContentType.FILE: str(path).encode("utf-8")})
        manager._record_local_history(content, None)

        # The row is row 0 and its decimal string is what an offer names.
        assert content.entry_id == "0"
        data, reason = encode_message_ex(SyncMessage(content, "m-first", "local"))
        assert reason == ENCODE_REASON_OK, "first FILE clip was reported unservable"
        assert data, "first FILE clip encoded to an empty frame"
        wire = decode_message(data)
        offer = wire.content.types.get(ContentType.FILE_REMOTE)
        assert offer is not None, "first FILE clip carried no remote offer"
        assert file_ref.entry_id_of(offer) == "0"
    finally:
        history.close()
