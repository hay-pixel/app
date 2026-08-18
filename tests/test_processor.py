import json
import zipfile
from pathlib import Path

from drive_sorter.inspector import discover_zip_paths, member_query, scan_zips
from drive_sorter.processor import archive_preflight, process_one_archive


def write_zip(path: Path, members: dict[str, bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", allowZip64=True) as bundle:
        for name, content in members.items():
            bundle.writestr(name, content)


def test_discover_zip_paths_is_recursive_case_insensitive_and_unique(tmp_path):
    first = tmp_path / "first.zip"
    second = tmp_path / "nested/SECOND.ZIP"
    write_zip(first, {"a": b"a"})
    write_zip(second, {"b": b"b"})
    (tmp_path / "not.txt").write_text("ignore")

    found = list(discover_zip_paths([tmp_path, first]))

    assert [path for path, _ in found] == [first, second]


def test_scan_zips_preserves_notebook_summary_and_member_search(tmp_path):
    archive = tmp_path / "photos.zip"
    write_zip(archive, {"photos/one.jpg": b"image", "notes.txt": b"notes"})
    index = tmp_path / "members.sqlite"

    records = scan_zips([tmp_path], index, workers=2)

    assert len(records) == 1
    assert records[0]["ZIP File"] == "photos.zip"
    assert records[0]["Entries Count"] == 2
    assert records[0]["Unsafe Members"] == 0
    assert records[0]["Encrypted Members"] == 0
    rows = member_query(index, "internal_path LIKE ? COLLATE NOCASE", ("%jpg%",))
    assert rows[0]["Internal Path"] == "photos/one.jpg"


def test_archive_preflight_uses_configured_sorter_filesystem(tmp_path):
    archive = tmp_path / "source.zip"
    write_zip(archive, {"hello.txt": b"hello"})

    result = archive_preflight(archive, tmp_path)

    assert result["archive_bytes"] == archive.stat().st_size
    assert result["uncompressed_bytes"] == 5
    assert result["entries"] == 1
    assert result["free_runtime_bytes"] > 0


def test_process_one_archive_preserves_source_and_writes_reports(tmp_path):
    source = tmp_path / "intake/source.zip"
    write_zip(source, {"folder/hello.txt": b"hello"})
    original = source.read_bytes()
    output = tmp_path / "output"
    runtime = tmp_path / "work"

    report = process_one_archive(source, output, runtime)

    assert source.read_bytes() == original
    destination = Path(report["destination"])
    assert (destination / "folder/hello.txt").read_bytes() == b"hello"
    assert report["status"] == "completed"
    assert report["extraction"]["files"] == 1
    state = json.loads((output / "_manual_zip_reports/extraction_state.json").read_text())
    assert state["archives"][report["archive_key"]]["status"] == "completed"
    assert not list(runtime.iterdir())


def test_process_one_archive_retains_existing_match_and_renames_conflict(tmp_path):
    source = tmp_path / "intake/source.zip"
    write_zip(source, {"same.txt": b"same", "conflict.txt": b"new"})
    output = tmp_path / "output"
    runtime = tmp_path / "work"

    first = process_one_archive(source, output, runtime)
    destination = Path(first["destination"])
    (destination / "conflict.txt").write_bytes(b"old")
    second = process_one_archive(source, output, runtime)

    assert second["drive_write"]["existing"] == 1
    assert (destination / "conflict.txt").read_bytes() == b"old"
    assert (destination / "conflict__from_source.txt").read_bytes() == b"new"

