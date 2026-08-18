"""Persistent one-job background worker."""

import os
import signal
import threading
import time
import uuid
from pathlib import Path

from .config import load_settings
from .processor import process_one_archive
from .queue import QueueStore


class SorterWorker:
    def __init__(self, store, runtime_root, worker_id=None):
        self.store = store
        self.runtime_root = Path(runtime_root)
        self.worker_id = worker_id or f"{os.uname().nodename}-{uuid.uuid4().hex[:8]}"

    def run_once(self):
        job = self.store.claim_next(self.worker_id)
        if job is None:
            return False
        job_id = job["id"]

        def log(message):
            self.store.append_log(job_id, message)
            if "preflight" in message.lower():
                self.store.set_progress(job_id, 5, "preflight")
            elif "copying" in message.lower():
                self.store.set_progress(job_id, 10, "staging")
            elif "crc-testing" in message.lower():
                self.store.set_progress(job_id, 40, "extracting")
            elif "writing and verifying" in message.lower():
                self.store.set_progress(job_id, 75, "verifying")

        def progress(copied, total):
            fraction = copied / total if total else 1
            self.store.set_progress(job_id, min(35, int(fraction * 35)), "staging")

        try:
            report = process_one_archive(
                job["source_path"],
                job["output_path"],
                self.runtime_root,
                log_callback=log,
                progress_callback=progress,
            )
            self.store.complete(job_id, report)
        except Exception as error:
            message = f"{type(error).__name__}: {error}"
            self.store.append_log(job_id, message, level="error")
            self.store.fail_for_review(job_id, message)
        return True

    def run_forever(self, stop_event=None, poll_seconds=2.0):
        stop_event = stop_event or threading.Event()
        while not stop_event.is_set():
            if not self.run_once():
                stop_event.wait(poll_seconds)


def main():
    settings = load_settings()
    store = QueueStore(settings.database)
    store.recover_interrupted()
    stop = threading.Event()

    def request_stop(_signum, _frame):
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    SorterWorker(store, settings.work_dir).run_forever(stop)


if __name__ == "__main__":
    main()

