import json
import stat
import zipfile
from pathlib import Path

import pytest

from drive_sorter.archive import (
    UnsafeArchiveError,
    archive_key,
    conflict_target,
    copy_tree_verified,
    extract_zip_safely,
    matching_file,
    required_runtime_bytes,
    safe_member_path,
    unique_archive_folder_name,
)
from drive_sorter.inspector import discover_zip_paths


def write_zip(path: Path, members: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", allowZip64=True) as bundle:
        for name, content in members.items():
            bundle.writestr(name, content)


@pytest.mark.parametrize(
    "unsafe",
    [
        "../escape.txt",
        "/absolute.txt",
        "C:/Windows/file.txt",
        "C:folder/file.txt",
        "bad\x00name",
        "",
        ".",
    ],
)
def test_safe_member_path_rejects_notebook_unsafe_paths(unsafe):
    with pytest.raises(UnsafeArchiveError):
        safe_member_path(unsafe)


def test_safe_member_path_normalizes_backslashes_and_dots():
    assert safe_member_path(r"folder\.\file.txt") == Path("folder/file.txt")


def test_discover_zip_paths_is_case_insensitive_for_duplicates(tmp_path):
    first = tmp_path / "nested" / "first.zip"
    second = tmp_path / "nested" / "FIRST.ZIP"
    first.parent.mkdir(parents=True)
    first.write_bytes(b"one")
    second.write_bytes(b"two")

    found = list(discover_zip_paths([tmp_path]))

    assert len(found) == 1
    assert found[0][0].name.lower() == "first.zip"


def test_extract_zip_safely_preserves_members_and_counts(tmp_path):
    archive = tmp_path / "source.zip"
    write_zip(archive, {"folder/hello.txt": b"hello", "world.bin": b"world"})

    report = extract_zip_safely(archive, tmp_path / "out")

    assert report == {"files": 2, "directories": 0, "bytes": 10}
    assert (tmp_path / "out/folder/hello.txt").read_bytes() == b"hello"
    assert (tmp_path / "out/world.bin").read_bytes() == b"world"


def test_extract_zip_safely_rejects_symlink_member(tmp_path):
    archive = tmp_path / "symlink.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        info = zipfile.ZipInfo("link")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        bundle.writestr(info, "target")

    with pytest.raises(UnsafeArchiveError, match="Symlink"):
        extract_zip_safely(archive, tmp_path / "out")


def test_extract_zip_safely_crc_tests_before_creating_files(tmp_path, monkeypatch):
    archive = tmp_path / "bad.zip"
    write_zip(archive, {"file.txt": b"content"})
    monkeypatch.setattr(zipfile.ZipFile, "testzip", lambda self: "file.txt")

    with pytest.raises(zipfile.BadZipFile, match="CRC failed"):
        extract_zip_safely(archive, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_matching_file_uses_size_and_crc(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.write_bytes(b"same")
    second.write_bytes(b"same")
    assert matching_file(first, second)
    second.write_bytes(b"diff")
    assert not matching_file(first, second)


def test_copy_tree_verified_retains_match_and_suffixes_conflict(tmp_path):
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    (source / "same.txt").write_text("same")
    (destination / "same.txt").write_text("same")
    (source / "conflict.txt").write_text("new")
    (destination / "conflict.txt").write_text("old")

    report = copy_tree_verified(source, destination, "archive-name")

    assert report["existing"] == 1
    assert report["copied"] == 1
    assert (destination / "same.txt").read_text() == "same"
    assert (destination / "conflict.txt").read_text() == "old"
    assert (destination / "conflict__from_archive-name.txt").read_text() == "new"


def test_conflict_target_reuses_existing_matching_suffix(tmp_path):
    source = tmp_path / "source.txt"
    target = tmp_path / "name.txt"
    existing = tmp_path / "name__from_archive.txt"
    source.write_bytes(b"same")
    target.write_bytes(b"different")
    existing.write_bytes(b"same")
    assert conflict_target(target, "archive", source) == existing


def test_archive_identity_and_destination_names_are_deterministic():
    assert archive_key("/a.zip", 10, 20) == archive_key("/a.zip", 10, 20)
    name = unique_archive_folder_name("My Archive.zip", "/folder/My Archive.zip")
    assert name.startswith("My Archive__")
    assert len(name.rsplit("__", 1)[1]) == 10


def test_required_runtime_bytes_preserves_notebook_reserve_rule():
    gib = 1024**3
    assert required_runtime_bytes(10 * gib, 30 * gib) == 46 * gib

