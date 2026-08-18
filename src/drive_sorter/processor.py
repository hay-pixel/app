"""One-ZIP processing runner adapted from the notebook for /sorter paths."""

import datetime
import os
import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path

from .archive import (
    COPY_BUFFER,
    archive_key,
    atomic_json_write,
    clean_name,
    copy_tree_verified,
    extract_zip_safely,
    format_bytes,
    load_json,
    required_runtime_bytes,
    unique_archive_folder_name,
    validated_members,
)


def archive_preflight(source_path, runtime_root):
    source_path = Path(source_path)
    runtime_root = Path(runtime_root)
    stat_result = source_path.stat()
    with zipfile.ZipFile(source_path, "r", allowZip64=True) as bundle:
        infos = bundle.infolist()
        validated_members(bundle)
        uncompressed = sum(info.file_size for info in infos)
    required = required_runtime_bytes(stat_result.st_size, uncompressed)
    runtime_root.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(runtime_root).free
    return {
        "archive_bytes": stat_result.st_size,
        "uncompressed_bytes": uncompressed,
        "required_runtime_bytes": required,
        "free_runtime_bytes": free,
        "entries": len(infos),
    }


def copy_archive_to_runtime(source_path, local_path, progress_callback=None):
    source_path = Path(source_path)
    local_path = Path(local_path)
    total = source_path.stat().st_size
    copied = 0
    temporary = local_path.with_name(f".{local_path.name}.partial-{uuid.uuid4().hex}")
    try:
        with source_path.open("rb") as source, temporary.open("xb") as destination:
            while True:
                block = source.read(COPY_BUFFER)
                if not block:
                    break
                destination.write(block)
                copied += len(block)
                if progress_callback:
                    progress_callback(copied, total)
        if copied != total:
            raise IOError(f"ZIP copy size mismatch: expected {total}, copied {copied}")
        os.replace(temporary, local_path)
    finally:
        temporary.unlink(missing_ok=True)


def process_one_archive(
    source_path,
    output_root,
    runtime_root,
    log_callback=None,
    progress_callback=None,
):
    source_path = Path(source_path)
    output_root = Path(output_root)
    runtime_root = Path(runtime_root)
    runtime_root.mkdir(parents=True, exist_ok=True)
    reports_root = output_root / "_manual_zip_reports"
    state_path = reports_root / "extraction_state.json"
    state = load_json(state_path, {"archives": {}})
    stat_result = source_path.stat()
    key = archive_key(source_path, stat_result.st_size, stat_result.st_mtime_ns)
    destination = output_root / unique_archive_folder_name(source_path.name, source_path)
    started_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    state["archives"][key] = {
        "status": "running",
        "source": str(source_path),
        "destination": str(destination),
        "started_at": started_at,
    }
    atomic_json_write(state_path, state)

    work_directory = Path(
        tempfile.mkdtemp(
            prefix=f"{clean_name(source_path.stem, maximum=28)}-", dir=runtime_root
        )
    )
    try:
        if log_callback:
            log_callback("Running ZIP and disk preflight...")
        preflight = archive_preflight(source_path, runtime_root)
        if preflight["required_runtime_bytes"] > preflight["free_runtime_bytes"]:
            raise RuntimeError(
                "Insufficient /sorter temporary disk. "
                f"Required {format_bytes(preflight['required_runtime_bytes'])}; "
                f"available {format_bytes(preflight['free_runtime_bytes'])}"
            )

        local_zip = work_directory / source_path.name
        if log_callback:
            log_callback(
                f"Copying {format_bytes(preflight['archive_bytes'])} to local staging..."
            )
        copy_archive_to_runtime(source_path, local_zip, progress_callback)
        local_extracted = work_directory / "extracted"
        if log_callback:
            log_callback("CRC-testing and safely extracting...")
        extraction = extract_zip_safely(local_zip, local_extracted)
        if log_callback:
            log_callback(
                f"Writing and verifying {extraction['files']} extracted files "
                f"({format_bytes(extraction['bytes'])})..."
            )
        upload = copy_tree_verified(
            local_extracted, destination, clean_name(source_path.stem, maximum=48)
        )

        completed_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        report = {
            "status": "completed",
            "archive_key": key,
            "source": str(source_path),
            "source_size": stat_result.st_size,
            "source_modified_ns": stat_result.st_mtime_ns,
            "destination": str(destination),
            "started_at": started_at,
            "completed_at": completed_at,
            "preflight": preflight,
            "extraction": extraction,
            "drive_write": upload,
        }
        atomic_json_write(reports_root / f"{key}.json", report)
        state["archives"][key] = report
        state["updated_at"] = completed_at
        atomic_json_write(state_path, state)
        if log_callback:
            log_callback(f"Completed and verified: {destination}")
        return report
    except Exception as error:
        failed_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        failure = {
            "status": "failed",
            "archive_key": key,
            "source": str(source_path),
            "destination": str(destination),
            "started_at": started_at,
            "failed_at": failed_at,
            "error": f"{type(error).__name__}: {error}",
        }
        state["archives"][key] = failure
        state["updated_at"] = failed_at
        atomic_json_write(state_path, state)
        atomic_json_write(reports_root / f"{key}.json", failure)
        raise
    finally:
        shutil.rmtree(work_directory, ignore_errors=True)

