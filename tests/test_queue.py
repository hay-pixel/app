from drive_sorter.queue import QueueStore


def test_queue_add_is_idempotent_and_preserves_order(tmp_path):
    store = QueueStore(tmp_path / "state.sqlite")
    first = store.add_job("/intake/first.zip", "/output")
    second = store.add_job("/intake/second.zip", "/output")

    assert store.add_job("/intake/first.zip", "/output") == first
    assert [job["id"] for job in store.list_jobs(state="queued")] == [first, second]


def test_remove_and_clear_only_affect_queued_jobs(tmp_path):
    store = QueueStore(tmp_path / "state.sqlite")
    first = store.add_job("/intake/first.zip", "/output")
    second = store.add_job("/intake/second.zip", "/output")
    claimed = store.claim_next("worker-1")

    assert claimed["id"] == first
    assert not store.remove_queued(first)
    assert store.remove_queued(second)
    third = store.add_job("/intake/third.zip", "/output")
    assert store.clear_queued() == 1
    assert store.get_job(third)["state"] == "cancelled"


def test_claim_next_is_single_worker_and_completion_advances_queue(tmp_path):
    store = QueueStore(tmp_path / "state.sqlite")
    first = store.add_job("/intake/first.zip", "/output")
    second = store.add_job("/intake/second.zip", "/output")

    assert store.claim_next("worker-1")["id"] == first
    assert store.claim_next("worker-2") is None
    store.complete(first, {"files": 2})
    assert store.claim_next("worker-2")["id"] == second


def test_failure_keeps_job_for_review_instead_of_advancing_silently(tmp_path):
    store = QueueStore(tmp_path / "state.sqlite")
    job_id = store.add_job("/intake/bad.zip", "/output")
    store.claim_next("worker-1")

    store.fail_for_review(job_id, "BadZipFile: corrupt")

    job = store.get_job(job_id)
    assert job["state"] == "review"
    assert job["error"] == "BadZipFile: corrupt"
    assert store.list_review()[0]["id"] == job_id


def test_pause_blocks_new_claims_and_resume_restores_them(tmp_path):
    store = QueueStore(tmp_path / "state.sqlite")
    job_id = store.add_job("/intake/first.zip", "/output")

    store.pause()
    assert store.is_paused()
    assert store.claim_next("worker-1") is None
    store.resume()
    assert not store.is_paused()
    assert store.claim_next("worker-1")["id"] == job_id


def test_progress_and_logs_are_persistent(tmp_path):
    database = tmp_path / "state.sqlite"
    store = QueueStore(database)
    job_id = store.add_job("/intake/first.zip", "/output")
    store.set_progress(job_id, 35, "downloading")
    store.append_log(job_id, "Copied 10 bytes")

    reopened = QueueStore(database)
    assert reopened.get_job(job_id)["progress"] == 35
    assert reopened.get_job(job_id)["stage"] == "downloading"
    assert reopened.logs(job_id)[0]["message"] == "Copied 10 bytes"


def test_recover_interrupted_returns_running_job_to_queue(tmp_path):
    store = QueueStore(tmp_path / "state.sqlite")
    job_id = store.add_job("/intake/first.zip", "/output")
    store.claim_next("worker-1")

    assert store.recover_interrupted() == 1
    job = store.get_job(job_id)
    assert job["state"] == "queued"
    assert job["worker_id"] is None

