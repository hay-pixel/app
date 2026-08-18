"""Archive safety and verified-copy behavior ported from the source notebook."""

import hashlib
import json
import os
import re
import shutil
import stat
import uuid
import zipfile
import zlib
from pathlib import Path, PurePosixPath

COPY_BUFFER = 8 * 1024 * 1024
GIB = 1024**3


class UnsafeArchiveError(ValueError):
    """Raised before extraction when an archive contains an unsafe member."""


def safe_member_path(member_name):
    if not isinstance(member_name, str):
        raise UnsafeArchiveError(f"ZIP member path is not a string: {member_name!r}")
    if "\x00" in member_name:
        raise UnsafeArchiveError("ZIP member contains a null byte")
    normalized = member_name.replace("\\", "/")
    if not normalized or normalized in {".", "./"}:
        raise UnsafeArchiveError(f"Empty ZIP member path: {member_name!r}")
    if normalized.startswith("/") or normalized.startswith("//"):
        raise UnsafeArchiveError(f"Absolute ZIP member path: {member_name!r}")
    if re.match(r"^[A-Za-z]:", normalized):
        raise UnsafeArchiveError(f"Windows drive ZIP member path: {member_name!r}")
    relative = PurePosixPath(normalized)
    if relative.is_absolute() or ".." in relative.parts:
        raise UnsafeArchiveError(f"Unsafe ZIP member path: {member_name!r}")
    parts = [part for part in relative.parts if part not in ("", ".")]
    if not parts:
        raise UnsafeArchiveError(f"Empty ZIP member path: {member_name!r}")
    return Path(*parts)


def is_symlink(info):
    return stat.S_ISLNK(info.external_attr >> 16)


def required_runtime_bytes(
    archive_bytes,
    uncompressed_bytes,
    reserve_ratio=0.15,
    minimum_reserve_bytes=2 * GIB,
):
    working_bytes = max(0, int(archive_bytes)) + max(0, int(uncompressed_bytes))
    reserve = max(minimum_reserve_bytes, int(working_bytes * reserve_ratio))
    return working_bytes + reserve


def archive_key(path, size, modified_ns):
    identity = f"{Path(path)}\n{int(size)}\n{int(modified_ns)}"
    return hashlib.sha256(identity.encode("utf-8", errors="surrogatepass")).hexdigest()


def clean_name(value, fallback="archive", maximum=90):
    cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "_", value).strip(" ._")
    return (cleaned or fallback)[:maximum].rstrip(" ._")


def unique_archive_folder_name(filename, full_path):
    stem = clean_name(Path(filename).stem)
    suffix = hashlib.sha256(
        str(Path(full_path)).encode("utf-8", errors="surrogatepass")
    ).hexdigest()[:10]
    return f"{stem}__{suffix}"


def crc32_file(path):
    checksum = 0
    with Path(path).open("rb") as handle:
        while True:
            block = handle.read(COPY_BUFFER)
            if not block:
                break
            checksum = zlib.crc32(block, checksum)
    return checksum & 0xFFFFFFFF


def validated_members(bundle):
    validated = []
    for info in bundle.infolist():
        relative = safe_member_path(info.filename)
        if is_symlink(info):
            raise UnsafeArchiveError(
                f"Symlink ZIP member is not allowed: {info.filename!r}"
            )
        if info.flag_bits & 0x1:
            raise UnsafeArchiveError(
                f"Encrypted ZIP member is not supported: {info.filename!r}"
            )
        validated.append((info, relative))
    return validated


def extract_zip_safely(archive, destination):
    archive = Path(archive)
    destination = Path(destination)
    with zipfile.ZipFile(archive, "r", allowZip64=True) as bundle:
        members = validated_members(bundle)
        bad_member = bundle.testzip()
        if bad_member is not None:
            raise zipfile.BadZipFile(f"CRC failed for ZIP member: {bad_member}")

        destination.mkdir(parents=True, exist_ok=True)
        files = directories = total_bytes = 0
        for info, relative in members:
            if relative is None:
                continue
            target = destination / relative
            if info.is_dir() or info.filename.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
                directories += 1
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise FileExistsError(f"Local extraction target already exists: {target}")
            temporary = target.with_name(f".{target.name}.partial-{uuid.uuid4().hex}")
            try:
                with bundle.open(info, "r") as source, temporary.open("xb") as sink:
                    shutil.copyfileobj(source, sink, length=COPY_BUFFER)
                if temporary.stat().st_size != info.file_size:
                    raise IOError(f"Extracted size mismatch for {info.filename!r}")
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
            files += 1
            total_bytes += info.file_size
    return {"files": files, "directories": directories, "bytes": total_bytes}


def matching_file(first, second):
    first = Path(first)
    second = Path(second)
    return (
        first.is_file()
        and second.is_file()
        and first.stat().st_size == second.stat().st_size
        and crc32_file(first) == crc32_file(second)
    )


def conflict_target(path, archive_tag, source=None):
    path = Path(path)
    tag = clean_name(archive_tag, fallback="archive", maximum=48)
    counter = 1
    while True:
        suffix = f"__from_{tag}" if counter == 1 else f"__from_{tag}_{counter}"
        candidate = path.with_name(f"{path.stem}{suffix}{path.suffix}")
        if not candidate.exists():
            return candidate
        if source is not None and matching_file(source, candidate):
            return candidate
        counter += 1


def copy_tree_verified(source_root, destination_root, archive_tag):
    source_root = Path(source_root)
    destination_root = Path(destination_root)
    destination_root.mkdir(parents=True, exist_ok=True)
    copied = existing = total_bytes = directories = 0

    source_directories = sorted(
        (path for path in source_root.rglob("*") if path.is_dir()),
        key=lambda path: (len(path.parts), str(path).casefold()),
    )
    for source_directory in source_directories:
        destination_directory = destination_root / source_directory.relative_to(
            source_root
        )
        destination_directory.mkdir(parents=True, exist_ok=True)
        directories += 1

    source_files = sorted(
        (path for path in source_root.rglob("*") if path.is_file()),
        key=lambda path: str(path).casefold(),
    )
    for source in source_files:
        relative = source.relative_to(source_root)
        target = destination_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if matching_file(source, target):
                existing += 1
                total_bytes += source.stat().st_size
                continue
            target = conflict_target(target, archive_tag, source)
            if target.exists() and matching_file(source, target):
                existing += 1
                total_bytes += source.stat().st_size
                continue

        temporary = target.with_name(f".{target.name}.partial-{uuid.uuid4().hex}")
        try:
            with source.open("rb") as input_handle, temporary.open(
                "xb"
            ) as output_handle:
                shutil.copyfileobj(input_handle, output_handle, length=COPY_BUFFER)
            if not matching_file(source, temporary):
                raise IOError(f"Drive write verification failed for {relative}")
            os.replace(temporary, target)
            if not matching_file(source, target):
                raise IOError(f"Drive read-back verification failed for {relative}")
        finally:
            temporary.unlink(missing_ok=True)
        copied += 1
        total_bytes += source.stat().st_size

    return {
        "copied": copied,
        "existing": existing,
        "directories": directories,
        "bytes": total_bytes,
    }


def format_bytes(value):
    value = float(value)
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    for unit in units:
        if abs(value) < 1024 or unit == units[-1]:
            return f"{value:.2f} {unit}"
        value /= 1024
    raise AssertionError("unreachable")


def atomic_json_write(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.partial-{uuid.uuid4().hex}")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def load_json(path, default):
    path = Path(path)
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default

