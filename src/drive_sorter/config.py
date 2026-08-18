"""Environment-backed paths for the single-host Phase 1 service."""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    sorter_root: Path
    state_dir: Path
    work_dir: Path
    output_dir: Path
    database: Path
    member_index: Path
    rclone_remote: str
    rclone_intake: str


def load_settings():
    root = Path(os.environ.get("SORTER_ROOT", "/sorter"))
    state_dir = Path(os.environ.get("SORTER_STATE_DIR", root / "state"))
    work_dir = Path(os.environ.get("SORTER_WORK_DIR", root / "work"))
    output_dir = Path(os.environ.get("SORTER_OUTPUT_DIR", root / "output"))
    return Settings(
        sorter_root=root,
        state_dir=state_dir,
        work_dir=work_dir,
        output_dir=output_dir,
        database=Path(os.environ.get("SORTER_DATABASE", state_dir / "sorter.sqlite")),
        member_index=Path(
            os.environ.get("SORTER_MEMBER_INDEX", state_dir / "zip_members.sqlite")
        ),
        rclone_remote=os.environ.get("SORTER_RCLONE_REMOTE", "gdrive"),
        rclone_intake=os.environ.get("SORTER_RCLONE_INTAKE", "Colab Notebooks"),
    )

