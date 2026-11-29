from dataclasses import dataclass
from threading import Event, Thread
import time
from uuid import uuid4


class JobError(Exception):
    """画面に表示してよい、日本語のエラーメッセージ。"""


@dataclass(frozen=True)
class JobHandler:
    kind: str
    label: str
    run: object


STATES = {"queued": "待機中", "running": "処理中", "done": "完了", "failed": "エラー"}


class Queue:
    def __init__(self, db, handlers, enabled=None):
        self.db = db
        self.handlers = handlers
        self.wake = Event()
        self.stopping = Event()
        self.enabled = enabled or (lambda conn, module: True)
        self.logger = None

    def available(self, conn, row):
        return (row["module"], row["kind"]) in self.handlers and self.enabled(conn, row["module"])

    def enqueue(self, conn, module, kind, uid, target, *, priority):
        if (module, kind) not in self.handlers:
            raise ValueError("未登録の処理です。")
        count = conn.execute(
            "SELECT count(*) FROM core_jobs WHERE uid=? AND status IN ('queued', 'running')", (uid,)
        ).fetchone()[0]
        if count >= 10:
            raise JobError("処理待ちが上限に達しました。処理が終わってからやり直してください。")
        job_id = uuid4().hex
        conn.execute(
            "INSERT INTO core_jobs(id,module,kind,uid,target,priority,created) VALUES(?,?,?,?,?,?,?)",
            (job_id, module, kind, uid, target, priority, time.time()),
        )
        return job_id

    def recover(self):
        with self.db.connect() as conn:
            # 途中で終了した処理は、登録時の状態からやり直す。
            conn.execute("UPDATE core_jobs SET status='queued' WHERE status='running'")

    def progress(self, job_id, completed, total, phase):
        with self.db.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO core_job_progress VALUES(?,?,?,?)", (job_id, completed, total, phase))

    def positions(self, conn):
        rows = conn.execute("SELECT id,module,kind FROM core_jobs WHERE status='queued' ORDER BY priority, created, id")
        return {job["id"]: rank for rank, job in enumerate(row for row in rows if self.available(conn, row))}

    def start(self):
        self.recover()
        self.thread = Thread(target=self._loop, name="hospital-ai-worker")
        self.thread.start()

    def stop(self):
        self.stopping.set()
        self.wake.set()
        self.thread.join()

    def _loop(self):
        while not self.stopping.is_set():
            if not self.step():
                self.wake.wait(0.4)
                self.wake.clear()

    def step(self):
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT * FROM core_jobs WHERE status='queued' ORDER BY priority, created, id")
            job = next((row for row in rows if self.available(conn, row)), None)
            if job is None:
                return False
            conn.execute("UPDATE core_jobs SET status='running' WHERE id=?", (job["id"],))
            conn.execute("DELETE FROM core_job_progress WHERE job_id=?", (job["id"],))

        started = time.perf_counter()
        status, error = "done", None
        try:
            self.handlers[job["module"], job["kind"]].run(job)
        except JobError as exc:
            status, error = "failed", str(exc)
        except Exception:
            status, error = "failed", "処理できませんでした。管理担当者に連絡してください。"
        with self.db.connect() as conn:
            conn.execute("UPDATE core_jobs SET status=?,error=?,finished=? WHERE id=?",
                         (status, error, time.time(), job["id"]))
        if self.logger:
            self.logger.info("job module=%s kind=%s status=%s elapsed_ms=%d", job["module"], job["kind"], status,
                             (time.perf_counter() - started) * 1000)
        return True
