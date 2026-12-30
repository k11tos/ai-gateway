"""Run with the 3.11 and 3.14 executables to exercise one synthetic WAL DB."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

PAYLOAD = {"instruction": "보존", "opaque": [None, False, {"n": 7}]}


def create(store, command):
    return store.create_job(
        command=command,
        payload=PAYLOAD,
        telegram_chat_id=123,
        telegram_message_id=None,
        requested_by=None,
    )["job_id"]


def phase(action, path):
    from services.obsidian_jobs import ObsidianJobStore

    store = ObsidianJobStore(str(path))
    if action == "seed":
        # Seed a historical command using the store layer, bypassing new API validation.
        create(store, "capture")
        create(store, "draft")
    elif action == "migrate":
        job = store.claim_next_job()
        assert (job["command"], job["status"], job["payload"]) == ("capture", "running", PAYLOAD)
        store.complete_job(job["job_id"], status="succeeded", result_text="3.14", error_text=None)
        with ThreadPoolExecutor(max_workers=2) as pollers:
            claims = list(pollers.map(lambda _: store.claim_next_unnotified_job(), range(2)))
        assert [claim["job_id"] for claim in claims if claim is not None] == [job["job_id"]]
        assert store.claim_next_unnotified_job() is None
        create(store, "update")
    elif action == "rollback":
        with closing(sqlite3.connect(path)) as conn:
            (capture_id,) = conn.execute("SELECT id FROM obsidian_jobs WHERE command = 'capture'").fetchone()
        capture = store.get_job(capture_id)
        assert (capture["status"], capture["result_text"], capture["payload"]) == ("succeeded", "3.14", PAYLOAD)
        assert store.claim_next_unnotified_job() is None  # Prior runtime's lease is still active.
        assert store.mark_job_notified(capture_id) == store.mark_job_notified(capture_id)
        for command in ("draft", "update"):
            job = store.claim_next_job()
            assert (job["command"], job["status"], job["payload"]) == (command, "running", PAYLOAD)
            store.complete_job(job["job_id"], status="failed", result_text=None, error_text="3.11")
            assert store.get_job(job["job_id"])["error_text"] == "3.11"
        assert store.claim_next_job() is None
    else:
        raise ValueError(action)

    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    print(f"{action}: CPython {sys.version.split()[0]}, SQLite {sqlite3.sqlite_version}, WAL integrity ok")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--phase":
        phase(sys.argv[2], Path(sys.argv[3]))
    else:
        old, new = (str(Path(executable).absolute()) for executable in sys.argv[1:])
        with TemporaryDirectory() as home:
            path = Path(home) / "jobs.db"
            for interpreter, action in ((old, "seed"), (new, "migrate"), (old, "rollback")):
                subprocess.run(
                    [interpreter, __file__, "--phase", action, str(path)],
                    env={"HOME": home, "PATH": os.defpath, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
                    check=True,
                )
