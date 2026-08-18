import zipfile

from drive_sorter.queue import QueueStore
from drive_sorter.worker import SorterWorker


def write_zip(path, members):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as bundle:
        for name, content in members.items():
            bundle.writestr(name, content)


def test_worker_processes_one_local_job_and_persists_progress(tmp_path):
    source = tmp_path / "intake/source.zip"
    output = tmp_path / "output"
    write_zip(source, {"hello.txt": b"hello"})
    store = QueueStore(tmp_path / "state.sqlite")
    job_id = store.add_job(source, output)
    worker = SorterWorker(store, tmp_path / "work", worker_id="test-worker")

    assert worker.run_once()

    job = store.get_job(job_id)
    assert job["state"] == "completed"
    assert job["progress"] == 100
    assert job["result"]["extraction"]["files"] == 1
    assert any("CRC-testing" in row["message"] for row in store.logs(job_id))


def test_worker_sends_corrupt_archive_to_review_and_continues_safely(tmp_path):
    source = tmp_path / "intake/bad.zip"
    source.parent.mkdir()
    source.write_bytes(b"not a zip")
    store = QueueStore(tmp_path / "state.sqlite")
    job_id = store.add_job(source, tmp_path / "output")
    worker = SorterWorker(store, tmp_path / "work", worker_id="test-worker")

    assert worker.run_once()

    job = store.get_job(job_id)
    assert job["state"] == "review"
    assert "BadZipFile" in job["error"]
    assert store.current_job() is None


def test_worker_does_nothing_while_paused(tmp_path):
    source = tmp_path / "source.zip"
    write_zip(source, {"hello.txt": b"hello"})
    store = QueueStore(tmp_path / "state.sqlite")
    store.add_job(source, tmp_path / "output")
    store.pause()
    worker = SorterWorker(store, tmp_path / "work", worker_id="test-worker")

    assert not worker.run_once()

