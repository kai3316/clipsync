"""The unpacking half of pasting a folder from another device.

The sender still ships one zip; the receiver is the side that has to survive it.
These pin the happy path and the three refusals that keep a hostile archive from
writing outside the folder it claims to be.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from internal.system.archive import (
    MAX_FOLDER_BYTES,
    MAX_FOLDER_FILES,
    create_archive,
    extract_folder_archive,
)


def _folder(tmp_path: Path) -> Path:
    folder = tmp_path / "Documents"
    (folder / "nested").mkdir(parents=True)
    (folder / "readme.txt").write_text("hello", encoding="utf-8")
    (folder / "nested" / "data.bin").write_bytes(b"\x00\x01")
    return folder


def test_a_folder_archive_unpacks_to_one_folder(tmp_path):
    source = _folder(tmp_path)
    archive, _ = create_archive(source, dest_dir=tmp_path / "archives")
    target = extract_folder_archive(archive, tmp_path / "received", "Documents")

    assert target == tmp_path / "received" / "Documents"
    assert (target / "readme.txt").read_text(encoding="utf-8") == "hello"
    assert (target / "nested" / "data.bin").read_bytes() == b"\x00\x01"
    assert archive.exists(), "the caller decides when the transport archive goes"


def test_a_name_collision_becomes_a_numbered_folder(tmp_path):
    source = _folder(tmp_path)
    archive, _ = create_archive(source, dest_dir=tmp_path / "archives")
    received = tmp_path / "received"
    (received / "Documents").mkdir(parents=True)

    target = extract_folder_archive(archive, received, "Documents")

    assert target == received / "Documents (1)"
    assert (target / "readme.txt").exists()


def test_an_archive_that_would_escape_is_refused(tmp_path):
    archive = tmp_path / "evil.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../outside.txt", "no")

    with pytest.raises(ValueError):
        extract_folder_archive(archive, tmp_path / "received", "evil")
    assert not (tmp_path / "outside.txt").exists()


def test_an_archive_with_two_roots_is_refused(tmp_path):
    archive = tmp_path / "two.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("one/a.txt", "a")
        bundle.writestr("two/b.txt", "b")

    with pytest.raises(ValueError):
        extract_folder_archive(archive, tmp_path / "received", "two")


def test_an_archive_with_a_symbolic_link_is_refused(tmp_path):
    archive = tmp_path / "link.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        info = zipfile.ZipInfo("link/target")
        info.create_system = 3
        info.external_attr = (0o120777 << 16)
        bundle.writestr(info, "/etc/passwd")

    with pytest.raises(ValueError):
        extract_folder_archive(archive, tmp_path / "received", "link")


# ── 1.4.7: a folder may carry as much as the 15 GiB single-file default ──


def test_the_folder_byte_ceiling_matches_the_fifteen_gib_file_default():
    """A folder travels as one zip, so its unpack bound follows the file limit.

    The old 8 GiB ceiling was below the new 15 GiB single-file default: a
    10 GiB folder would pack, pass the sender's size check, transfer, and then
    be refused at unpack.  The entry cap (20,000) stays far below the classic
    65,535-entry ZIP limit, so the byte bound is the only one that needed to
    move; ZIP64 itself is Python's default for both reading and writing.
    """
    assert MAX_FOLDER_BYTES == 15 * 1024**3
    assert MAX_FOLDER_BYTES > 8 * 1024**3
    assert MAX_FOLDER_FILES == 20_000
    assert MAX_FOLDER_FILES < 65_535


def test_a_zip64_members_archive_round_trips(tmp_path):
    """ZIP64 is exercised for real without writing a >4 GiB file.

    ``force_zip64=True`` writes the Zip64 extra fields even though this member
    is small; extracting it proves the reader on this build accepts them.
    """
    archive = tmp_path / "Documents.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        with bundle.open("Documents/big.bin", "w", force_zip64=True) as member:
            member.write(b"x" * 4096)

    target = extract_folder_archive(archive, tmp_path / "received", "Documents")

    assert target == tmp_path / "received" / "Documents"
    assert (target / "big.bin").read_bytes() == b"x" * 4096


def test_an_archive_declaring_more_than_fifteen_gib_is_refused_before_writing(
    tmp_path, monkeypatch
):
    """The declared total is checked first, so a forged header writes nothing."""
    archive = tmp_path / "Documents.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("Documents/small.txt", "ok")

    _declare_size(monkeypatch, "Documents/small.txt", MAX_FOLDER_BYTES + 1)
    with pytest.raises(ValueError, match="unpacks too large"):
        extract_folder_archive(archive, tmp_path / "received", "Documents")
    assert not (tmp_path / "received" / "Documents").exists()


def test_an_archive_declaring_exactly_the_fifteen_gib_limit_is_not_refused_by_size(
    tmp_path, monkeypatch
):
    """The bound is inclusive: exactly 15 GiB declared passes the size check.

    The member itself is tiny (its real bytes are all that is written), so the
    check at the declared limit can be observed without 15 GiB of disk: the
    extraction fails later on the real byte count being short, never on the
    size bound.  What matters here is that ``> MAX_FOLDER_BYTES`` is not
    ``>=``.
    """
    archive = tmp_path / "Documents.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("Documents/exact.txt", "tiny")

    _declare_size(monkeypatch, "Documents/exact.txt", MAX_FOLDER_BYTES)
    target = extract_folder_archive(archive, tmp_path / "received", "Documents")
    # The declared size is a header only; the few real bytes were written and
    # the folder landed, which is only possible if the size bound let it in.
    assert (target / "exact.txt").read_bytes() == b"tiny"


def _declare_size(monkeypatch, member_name: str, size: int) -> None:
    """Inflate one member's *declared* uncompressed size in the central directory.

    The real ZipInfo object is kept (``bundle.open`` needs its offsets and
    compress size); only ``file_size`` is forged, which is exactly what the
    declared-total guard reads before writing anything.
    """
    real_infolist = zipfile.ZipFile.infolist

    def inflated(self):
        infos = real_infolist(self)
        for info in infos:
            if info.filename == member_name:
                info.file_size = size
        return infos

    monkeypatch.setattr(zipfile.ZipFile, "infolist", inflated)
