"""ZIP discovery and member indexing ported from the notebook."""

import concurrent.futures
import datetime
import os
import sqlite3
import zipfile
from pathlib import Path

from .archive import GIB, UnsafeArchiveError, is_symlink, safe_member_path


def discover_zip_paths(source_roots):
    seen = set()
    for source_root in source_roots:
        source_root = Path(source_root)
        if source_root.is_file() and source_root.suffix.lower() == ".zip":
            candidate_path = str(source_root)
            candidate_key = candidate_path.casefold()
            if candidate_key not in seen:
                seen.add(candidate_key)
                yield source_root, source_root.parent
            continue

        for root, _, files in os.walk(source_root):
            for filename in sorted(files, key=str.casefold):
                if filename.lower().endswith(".zip"):
                    candidate_path = Path(root) / filename
                    candidate = str(candidate_path)
                    if candidate.casefold() not in seen:
                        seen.add(candidate.casefold())
                        yield candidate_path, source_root


def modified_string(info):
    try:
        return datetime.datetime(*info.date_time).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return "N/A"


def reset_member_index(index_db):
    index_db = Path(index_db)
    index_db.parent.mkdir(parents=True, exist_ok=True)
    index_db.unlink(missing_ok=True)
    connection = sqlite3.connect(index_db)
    connection.execute(
        """
        CREATE TABLE members (
          zip_path TEXT NOT NULL,
          zip_file TEXT NOT NULL,
          internal_path TEXT NOT NULL,
          member_type TEXT NOT NULL,
          size_bytes INTEGER NOT NULL,
          compressed_bytes INTEGER NOT NULL,
          modified TEXT NOT NULL,
          issue TEXT NOT NULL
        )
        """
    )
    connection.execute("CREATE INDEX members_zip_path ON members(zip_path)")
    connection.execute(
        "CREATE INDEX members_internal_path ON members(internal_path)"
    )
    connection.commit()
    return connection


def _scan_single_zip(full_path, source_root):
    record = {
        "ZIP File": full_path.name,
        "Relative Path": str(full_path.relative_to(source_root)),
        "Scan Root": str(source_root),
        "Full Path": str(full_path),
        "ZIP Size (GiB)": 0.0,
        "Entries Count": 0,
        "Compressed Members (GiB)": 0.0,
        "Uncompressed (GiB)": 0.0,
        "Unsafe Members": 0,
        "Encrypted Members": 0,
        "Error": "",
    }
    member_data = []
    try:
        stat_result = full_path.stat()
        record["ZIP Size (GiB)"] = round(stat_result.st_size / GIB, 4)
        with zipfile.ZipFile(full_path, "r", allowZip64=True) as bundle:
            infos = bundle.infolist()
            record["Entries Count"] = len(infos)
            record["Compressed Members (GiB)"] = round(
                sum(info.compress_size for info in infos) / GIB, 4
            )
            record["Uncompressed (GiB)"] = round(
                sum(info.file_size for info in infos) / GIB, 4
            )
            for info in infos:
                issue = ""
                try:
                    safe_member_path(info.filename)
                    if is_symlink(info):
                        issue = "symlink"
                        record["Unsafe Members"] += 1
                except UnsafeArchiveError:
                    issue = "unsafe path"
                    record["Unsafe Members"] += 1
                if info.flag_bits & 0x1:
                    issue = f"{issue}; encrypted".strip("; ")
                    record["Encrypted Members"] += 1
                member_data.append(
                    (
                        str(full_path),
                        full_path.name,
                        info.filename,
                        "Folder" if info.is_dir() else "File",
                        int(info.file_size),
                        int(info.compress_size),
                        modified_string(info),
                        issue,
                    )
                )
    except Exception as error:
        record["Error"] = f"{type(error).__name__}: {error}"
    return record, member_data


def scan_zips(source_roots, index_db, status_callback=None, workers=8):
    zip_records = []
    all_member_data = []
    connection = reset_member_index(index_db)
    try:
        candidates = list(discover_zip_paths(source_roots))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_zip = {
                executor.submit(_scan_single_zip, full_path, source_root): (
                    full_path,
                    source_root,
                )
                for full_path, source_root in candidates
            }
            total = len(candidates)
            for number, future in enumerate(
                concurrent.futures.as_completed(future_to_zip), start=1
            ):
                full_path, _ = future_to_zip[future]
                if status_callback:
                    status_callback(number, total, full_path)
                record, member_data = future.result()
                zip_records.append(record)
                all_member_data.extend(member_data)
        zip_records.sort(key=lambda row: row["Full Path"].casefold())
        if all_member_data:
            connection.executemany(
                "INSERT INTO members VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                all_member_data,
            )
            connection.commit()
    finally:
        connection.close()
    return zip_records


def member_query(index_db, where_clause="", parameters=(), limit=2000):
    index_db = Path(index_db)
    if not index_db.exists():
        return []
    query = """
        SELECT zip_file AS 'ZIP File', internal_path AS 'Internal Path',
               member_type AS 'Type', ROUND(size_bytes / 1024.0, 2) AS 'Size (KiB)',
               ROUND(compressed_bytes / 1024.0, 2) AS 'Compressed (KiB)',
               modified AS 'Modified Date', issue AS 'Issue',
               zip_path AS 'Full ZIP Path'
        FROM members
    """
    if where_clause:
        query += f" WHERE {where_clause}"
    query += " ORDER BY internal_path COLLATE NOCASE LIMIT ?"
    with sqlite3.connect(index_db) as connection:
        connection.row_factory = sqlite3.Row
        return [
            dict(row)
            for row in connection.execute(query, (*parameters, int(limit))).fetchall()
        ]

