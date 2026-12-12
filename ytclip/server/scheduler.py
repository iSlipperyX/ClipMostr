"""The queue: a thread in the web server that runs waiting jobs, each in its own process.

* At most `workers` jobs run at once. The next one is the oldest waiting job of whoever has the fewest running,
  so one person ordering twenty videos doesn't hold everyone else up.
* A job's process is `python -m ytclip.server.worker`; its output goes to <data>/logs/<job>.log.
* Cancelling sets the job's flag; the worker stops at its next check. One that doesn't stop within
  CANCEL_GRACE seconds is killed. One running past `job_timeout_minutes` is killed and its credits given back.
* A process that ends without settling its job (a crash, out of memory, killed) has its job settled as failed,
  credits back. At start-up, jobs left "running" by a server that stopped are put back in the queue once.
* Once an hour, videos older than `keep_days` are deleted from the disk (the job stays listed, marked deleted).
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .config import ServerConfig
from .store import Store
from .worker import point_home, remove_video

TICK = 1.0
CANCEL_GRACE = 30.0
SWEEP_EVERY = 3600.0
MAX_ATTEMPTS = 2


@dataclass
class Running:
    job_id: str
    user_id: str
    proc: subprocess.Popen
    started: float
    cancel_seen: float = 0.0


class Scheduler:
    def __init__(self, cfg: ServerConfig, store: Store | None = None, *, command=None, log=print):
        self.cfg = cfg
        self.store = store or Store(cfg.db_path)
        self.command = command or (lambda jid: [sys.executable, "-m", "ytclip.server.worker", "--data",
                                                str(cfg.data), jid])
        self.log = log
        self.running: dict[str, Running] = {}
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._swept = 0.0
        (cfg.data / "logs").mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ life
    def start(self) -> None:
        self.recover()
        self._thread = threading.Thread(target=self._loop, name="clipmonster-scheduler", daemon=True)
        self._thread.start()

    def stop(self, kill: bool = True) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=10)
        if kill:
            for r in list(self.running.values()):
                self._kill(r)

    def poke(self) -> None:
        """A job was ordered or cancelled: look now rather than at the next tick."""
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - the queue must keep going
                self.log(f"[scheduler] {type(exc).__name__}: {exc}")
            self._wake.wait(TICK)
            self._wake.clear()

    # ------------------------------------------------------------ one look
    def tick(self) -> None:
        self.reap()
        self.police()
        while len(self.running) < self.cfg.worker_count():
            by_user: dict[str, int] = {}
            for r in self.running.values():
                by_user[r.user_id] = by_user.get(r.user_id, 0) + 1
            job = self.store.claim_next(by_user, max_per_user_running=max(1, self.cfg.worker_count() // 2))
            if job is None:
                break
            self.launch(job)
        if time.time() - self._swept > SWEEP_EVERY:
            self._swept = time.time()
            self.sweep()

    def launch(self, job: dict) -> None:
        env = {**os.environ, **point_home(self.cfg)}
        out = open(self.cfg.data / "logs" / f"{job['id']}.log", "ab")
        try:
            proc = subprocess.Popen(self.command(job["id"]), stdout=out, stderr=subprocess.STDOUT, env=env,
                                    stdin=subprocess.DEVNULL, start_new_session=os.name != "nt")
        except OSError as exc:
            out.close()
            self.store.settle(job["id"], "failed", error=f"The server couldn't start the job ({exc}).")
            return
        out.close()
        self.store.update_job(job["id"], pid=proc.pid)
        self.running[job["id"]] = Running(job["id"], job["user_id"], proc, time.monotonic())
        self.log(f"[scheduler] started {job['id']} for {job['user_id']} (pid {proc.pid})")

    def reap(self) -> None:
        for jid, r in list(self.running.items()):
            code = r.proc.poll()
            if code is None:
                continue
            del self.running[jid]
            job = self.store.job(jid)
            if job and job["status"] == "running":  # it ended without settling
                cancelled = bool(job["cancel"])
                self.store.settle(jid, "cancelled" if cancelled else "failed",
                                  error="" if cancelled else
                                  "The video couldn't be made (the job stopped unexpectedly). Your credits were "
                                  "given back.")
            self.log(f"[scheduler] {jid} ended ({code})")

    def police(self) -> None:
        now = time.monotonic()
        limit = max(60.0, self.cfg.job_timeout_minutes * 60.0)
        for jid, r in list(self.running.items()):
            if now - r.started > limit:
                self.log(f"[scheduler] {jid} ran past {limit / 60:.0f} minutes: stopped")
                self._kill(r)
                self.store.settle(jid, "failed", error=f"The video took longer than {limit / 60:.0f} minutes and "
                                                        "was stopped. Your credits were given back.")
                continue
            row = self.store.one("SELECT cancel FROM jobs WHERE id = ?", (jid,))
            if row and row["cancel"]:
                if not r.cancel_seen:
                    r.cancel_seen = now
                elif now - r.cancel_seen > CANCEL_GRACE:
                    self._kill(r)

    def _kill(self, r: Running) -> None:
        try:
            r.proc.terminate()
            r.proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                r.proc.kill()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ start-up and tidying
    def recover(self) -> None:
        """Jobs a stopped server left "running": back in the queue once, then failed."""
        for job in self.store.jobs(status="running", limit=1000, include_deleted=True):
            if job["pid"] and _alive(job["pid"], job["id"]):
                continue
            if job["cancel"]:
                self.store.settle(job["id"], "cancelled")
            elif job["attempts"] < MAX_ATTEMPTS:
                self.store.update_job(job["id"], status="queued", pid=0, stage="Waiting its turn (restarted)",
                                      progress=0.0)
            else:
                self.store.settle(job["id"], "failed", error="The server restarted while this video was being "
                                                             "made. Your credits were given back.")

    def sweep(self, now: float | None = None) -> int:
        """Delete videos past `keep_days`; returns how many."""
        if self.cfg.keep_days <= 0:
            return 0
        cutoff = (now or time.time()) - self.cfg.keep_days * 86400
        old = self.store.all("SELECT id FROM jobs WHERE status = 'done' AND deleted = 0 AND finished < ?", (cutoff,))
        for row in old:
            delete_job(self.cfg, self.store, self.store.job(row["id"]))
        with self.store.tx() as db:  # rate-limit counters and links nobody can use any more
            db.execute("DELETE FROM rate WHERE since < ?", (time.time() - 86400,))
            db.execute("DELETE FROM tokens WHERE expires < ?", (time.time() - 86400,))
        return len(old)


def delete_job(cfg: ServerConfig, store: Store, job: dict | None) -> None:
    """Mark a job deleted and remove its files, unless another job still shows the same video (a cached copy)."""
    if not job:
        return
    store.update_job(job["id"], deleted=1)
    owner = job["cached_from"] or job["id"]
    others = store.one("SELECT COUNT(*) AS n FROM jobs WHERE deleted = 0 AND (id = ? OR cached_from = ?)",
                       (owner, owner))
    if others and others["n"]:
        return
    remove_video(cfg, store.job(owner) or job)


def _alive(pid: int, job_id: str) -> bool:
    """Is a worker for `job_id` still running as `pid`? (A restarted container reuses process numbers, so the
    process's command line has to name the job.)"""
    if pid <= 0:
        return False
    cmdline = Path(f"/proc/{pid}/cmdline")
    if Path("/proc").is_dir():
        try:
            return job_id.encode() in cmdline.read_bytes()
        except OSError:
            return False
    if os.name == "nt":  # os.kill(pid, 0) would send Ctrl+C there; a job left behind is run again instead
        return False
    try:
        os.kill(pid, 0)
    except (OSError, SystemError):
        return False
    return True
