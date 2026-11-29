import base64
import json
import zlib
from types import SimpleNamespace

import pytest

from internal.clipboard.format import ClipboardContent, ContentType, SyncMessage
from internal.config import config as config_module
from internal.config.config import Config
from internal.data.backup import _apply_config, backup_config_dict
from internal.protocol import codec
from internal.protocol.clipboard_limits import (
    DEFAULT_MAX_CLIPBOARD_SYNC_MB,
    LEGACY_MAX_CLIPBOARD_BYTES,
    MAX_CLIPBOARD_BYTES,
    MAX_CLIPBOARD_SYNC_MB,
    MIB,
    clipboard_limit_bytes,
    configured_clipboard_limit,
    encoded_clipboard_limit,
    non_file_content_bytes,
    peer_clipboard_limit,
)
from internal.transport.relay_chunks import (
    MAX_CHUNKS,
    ClipChunkAssembler,
    mint_clip_transfer_id,
    split_frame,
)
from internal.web.api import settings as settings_api


def text_message(size: int, msg_id: str = "limits") -> SyncMessage:
    return SyncMessage(
        ClipboardContent({ContentType.TEXT: b"x" * size}),
        msg_id,
        "aaaaaaaaaaaa",
    )


@pytest.mark.parametrize("value", [1, 1.5, 10, MAX_CLIPBOARD_SYNC_MB])
def test_clipboard_limit_accepts_the_supported_range(value):
    assert clipboard_limit_bytes(value) == int(value * MIB)


@pytest.mark.parametrize("value", [True, False, 0, 0.99, 64.01, float("nan"), float("inf")])
def test_clipboard_limit_rejects_values_outside_the_supported_range(value):
    with pytest.raises(ValueError):
        clipboard_limit_bytes(value)


def test_unknown_or_invalid_peer_capabilities_fall_back_to_the_legacy_limit():
    for value in (
        None,
        True,
        False,
        0,
        -1,
        1,
        MIB - 1,
        "",
        "nan",
        "1.5",
        1.5,
        object(),
    ):
        assert peer_clipboard_limit(value) == LEGACY_MAX_CLIPBOARD_BYTES
    assert peer_clipboard_limit(MIB) == MIB
    assert peer_clipboard_limit(str(12 * MIB)) == 12 * MIB
    assert peer_clipboard_limit(MAX_CLIPBOARD_BYTES * 2) == MAX_CLIPBOARD_BYTES


def test_invalid_live_config_falls_back_without_disabling_sync():
    assert configured_clipboard_limit(SimpleNamespace(max_clipboard_sync_mb=0)) == 10 * MIB
    assert configured_clipboard_limit(SimpleNamespace(max_clipboard_sync_mb=True)) == 10 * MIB
    assert configured_clipboard_limit(SimpleNamespace()) == 10 * MIB


def test_non_file_limit_counts_all_formats_but_not_file_paths_or_offers():
    content = ClipboardContent(
        {
            ContentType.TEXT: b"text",
            ContentType.HTML: b"<b>html</b>",
            ContentType.FILE: b"/a/very/long/local/path",
            ContentType.FILE_REMOTE: b'{"entry_id":"not-clipboard-bytes"}',
        }
    )
    assert non_file_content_bytes(content) == len(b"text<b>html</b>")


def test_encoded_limit_covers_base64_growth_and_metadata():
    assert encoded_clipboard_limit(0) == 64 * 1024
    assert encoded_clipboard_limit(3 * MIB) == 4 * MIB + 64 * 1024
    assert encoded_clipboard_limit(MAX_CLIPBOARD_BYTES) < 128 * MIB


def test_config_defaults_and_round_trip_preserve_the_logical_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("CLIPSYNC_CONFIG_DIR", str(tmp_path))
    assert Config().max_clipboard_sync_mb == DEFAULT_MAX_CLIPBOARD_SYNC_MB
    cfg = Config(device_id="local", encryption_enabled=False)
    cfg.max_clipboard_sync_mb = 24.5
    config_module.save(cfg)

    loaded = config_module.load()
    assert loaded.max_clipboard_sync_mb == 24.5
    assert loaded.max_non_file_paste_mb == 8.0


@pytest.mark.parametrize(
    ("stored", "expected"),
    [(0, 1.0), (100, 64.0), ("24", 10.0), (True, 10.0), (float("nan"), 10.0)],
)
def test_config_load_validates_the_logical_limit(tmp_path, monkeypatch, stored, expected):
    monkeypatch.setenv("CLIPSYNC_CONFIG_DIR", str(tmp_path))
    config_module._config_path().write_text(
        json.dumps({"device_id": "local", "max_clipboard_sync_mb": stored}),
        encoding="utf-8",
    )
    assert config_module.load().max_clipboard_sync_mb == expected


def test_backup_export_and_restore_keep_the_logical_limit():
    cfg = Config(max_clipboard_sync_mb=32)
    exported = backup_config_dict(cfg)
    assert exported["max_clipboard_sync_mb"] == 32

    restored = Config(max_clipboard_sync_mb=10)
    _apply_config(exported, restored)
    assert restored.max_clipboard_sync_mb == 32


def test_http_settings_expose_and_update_the_logical_limit(monkeypatch):
    monkeypatch.setattr(settings_api, "_persist_preserving_at_rest_private_key", lambda _cfg: None)
    cfg = Config(max_clipboard_sync_mb=10.0)
    data, status = settings_api.get_settings(cfg)
    assert status == 200
    assert data["settings"]["max_clipboard_sync_mb"] == 10

    body = json.dumps({"max_clipboard_sync_mb": 24}).encode()
    assert settings_api.update_settings(body, cfg)[1] == 200
    assert cfg.max_clipboard_sync_mb == 24.0
    assert isinstance(cfg.max_clipboard_sync_mb, float)

    body = json.dumps({"max_clipboard_sync_mb": 24.5}).encode()
    assert settings_api.update_settings(body, cfg)[1] == 200
    assert cfg.max_clipboard_sync_mb == 24.5

    for rejected in (0.9, 64.1, True, "24"):
        body = json.dumps({"max_clipboard_sync_mb": rejected}).encode()
        assert settings_api.update_settings(body, cfg)[1] == 400
        assert cfg.max_clipboard_sync_mb == 24.5


def test_codec_default_still_refuses_content_over_ten_mib():
    frame = codec.encode_message(text_message(LEGACY_MAX_CLIPBOARD_BYTES + 1))
    assert codec.decode_message(frame) is None
    assert codec.MAX_FRAME_SIZE == LEGACY_MAX_CLIPBOARD_BYTES


def test_codec_can_decode_a_larger_frame_when_the_local_policy_allows_it():
    message = text_message(12 * MIB)
    frame = codec.encode_message(message)
    assert len(frame) > codec.MAX_FRAME_SIZE

    decoded = codec.decode_message(frame, max_content_bytes=12 * MIB)
    assert decoded is not None
    assert decoded.content.types[ContentType.TEXT] == b"x" * (12 * MIB)


def test_codec_limit_applies_to_the_sum_of_all_non_file_formats():
    message = SyncMessage(
        ClipboardContent(
            {
                ContentType.TEXT: b"x" * (6 * MIB),
                ContentType.HTML: b"y" * (6 * MIB),
            }
        ),
        "combined",
        "aaaaaaaaaaaa",
    )
    frame = codec.encode_message(message)
    assert codec.decode_message(frame, max_content_bytes=10 * MIB) is None
    assert codec.decode_message(frame, max_content_bytes=12 * MIB) is not None


def test_file_paths_and_offers_do_not_consume_the_clipboard_content_budget():
    message = SyncMessage(
        ClipboardContent(
            {
                ContentType.TEXT: b"small",
                ContentType.FILE_REMOTE: b"z" * (11 * MIB),
            }
        ),
        "file-offer",
        "aaaaaaaaaaaa",
    )
    decoded = codec.decode_message(codec.encode_message(message))
    assert decoded is not None
    assert decoded.content.types[ContentType.TEXT] == b"small"


@pytest.mark.parametrize("limit", [True, 0, -1, MAX_CLIPBOARD_BYTES + 1, 1.5])
def test_codec_refuses_an_invalid_explicit_decode_limit(limit):
    assert (
        codec.decode_message(codec.encode_message(text_message(1)), max_content_bytes=limit) is None
    )


def test_zlib_expansion_uses_the_requested_content_limit():
    raw = b"x" * MIB
    payload = {
        "msg_type": "clipboard",
        "image_fmt": "bmp",
        "types": {"IMAGE_PNG": base64.b64encode(zlib.compress(raw)).decode("ascii")},
    }
    frame = codec.encode_frame(payload, "compressed")

    small = codec.decode_message(frame, max_content_bytes=MIB // 2)
    assert small is not None
    assert ContentType.IMAGE_PNG not in small.content.types
    allowed = codec.decode_message(frame, max_content_bytes=MIB)
    assert allowed is not None
    assert allowed.content.types[ContentType.IMAGE_PNG] == raw


def test_assembler_rejects_a_frame_over_its_current_encoded_limit():
    frame = b"abcdefgh"
    pieces = split_frame(frame, 4, mint_clip_transfer_id())
    assembler = ClipChunkAssembler(max_bytes=7)
    for piece in pieces:
        payload = codec.decode_message(piece)._raw_payload
        assert (
            assembler.add(
                payload["transfer_id"],
                payload["chunk_index"],
                payload["total_chunks"],
                payload["_raw_data"],
                "peer",
            )
            is None
        )
    assert assembler.pending_count() == 0


def test_assembler_limit_can_be_raised_and_lowered_without_restarting():
    frame = b"abcdefgh"
    pieces = split_frame(frame, 4, mint_clip_transfer_id())

    def add(assembler, piece):
        payload = codec.decode_message(piece)._raw_payload
        return assembler.add(
            payload["transfer_id"],
            payload["chunk_index"],
            payload["total_chunks"],
            payload["_raw_data"],
            "peer",
        )

    assembler = ClipChunkAssembler(max_bytes=7)
    assert assembler.set_max_bytes(8) == 0
    assert add(assembler, pieces[0]) is None
    assert add(assembler, pieces[1]) == frame

    assert assembler.add("cl" + "1" * 30, 0, 2, b"12345678", "peer") is None
    assert assembler.set_max_bytes(7) == 1
    assert assembler.pending_count() == 0
    with pytest.raises(ValueError):
        assembler.set_max_bytes(True)


def test_split_refuses_a_frame_that_would_need_too_many_chunks():
    with pytest.raises(ValueError, match="too many chunks"):
        split_frame(b"x" * (MAX_CHUNKS + 1), 1, mint_clip_transfer_id())
