"""One job, in its own process: python -m ytclip.server.worker --data <data folder> <job id>

The scheduler starts it and watches it. It runs the Studio with the server's settings, writes progress, the log
and the result into the database as it goes, and settles the job's credits when it ends. A crash, a kill or a
timeout leaves the job "running" with no process; the scheduler settles those (all credits back).

The Studio keeps its own files (its settings, the AI usage count, the originality record, downloaded models)
where %APPDATA% and %LOCALAPPDATA% point. They're pointed into the server's data folder before anything of the
Studio's is loaded, so the server never reads or writes the desktop app's files.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from .config import ServerConfig

# Overall progress (0-1) at the start of each of the Studio's steps.
STEP_AT = {"input": 0.0, "script": 0.02, "voice": 0.25, "visuals": 0.35, "timeline": 0.52, "render": 0.56,
           "check": 0.95, "deliver": 0.98, "done": 1.0}
STEP_ORDER = list(STEP_AT)
WRITE_EVERY = 0.8  # seconds between progress writes
GPU_PICTURES = ("comfyui", "sdxl_turbo", "flux_schnell")


def point_home(cfg: ServerConfig) -> dict:
    """The environment that keeps the Studio's files in the server's data folder."""
    cfg.app_home.mkdir(parents=True, exist_ok=True)
    cfg.local_home.mkdir(parents=True, exist_ok=True)
    return {"APPDATA": str(cfg.app_home), "LOCALAPPDATA": str(cfg.local_home), "PYTHONIOENCODING": "utf-8"}


def studio_settings(cfg: ServerConfig, order, out_dir: Path):
    """ClipMonster Settings for one order, from the server's configuration."""
    from ..settings import Settings

    values = {
        "output_dir": str(out_dir), "auto_output_dir": str(out_dir / "Automation"),
        "cache_dir": str(cfg.local_home / "downloads"),
        "ai_provider": cfg.ai_provider if cfg.ai_provider in ("gemini", "claude") else "gemini",
        "ai_fallback": True, "ai_api_key": cfg.anthropic_api_key, "ai_model": cfg.claude_model,
        "ai_polish_model": cfg.claude_model, "gemini_api_key": cfg.gemini_api_key,
        "gemini_model": cfg.gemini_model, "gemini_polish_model": cfg.gemini_model,
        "ai_budget_month": float(cfg.monthly_ai_budget_usd or 0), "creator_ai": "any",
        "creator_web": bool(cfg.web_lookup), "creator_factcheck": cfg.fact_check,
        "creator_word_timing": "sound", "creator_review": "off", "creator_rewards_length": False,
        "creator_visuals": order.pictures, "studio_stock": order.pictures in ("stock", "auto"),
        "studio_captions": order.captions, "studio_keep_timeline": True, "creator_downloads": True,
        "creator_tts": order.tts, "pexels_api_key": cfg.pexels_api_key, "pixabay_api_key": cfg.pixabay_api_key,
        "elevenlabs_api_key": cfg.elevenlabs_api_key, "creator_engine": "studio", "broll_folder": "",
    }
    if cfg.comfy_url:
        values["creator_comfy_url"] = cfg.comfy_url
    values.update(cfg.studio_settings or {})
    return Settings().apply(values)


class Progress:
    """The Studio's progress turned into one number and a sentence, written at most every WRITE_EVERY s."""

    def __init__(self, store, jid: str):
        self.store, self.jid = store, jid
        self.state, self.frac, self.stage = "input", 0.0, "Starting"
        self._written = 0.0
        self._last = (-1.0, "")
        self._lock = threading.Lock()

    def overall(self) -> float:
        """0-1 for the whole job, never going back (a step's own count can restart: a second read of the voice)."""
        i = STEP_ORDER.index(self.state) if self.state in STEP_ORDER else 0
        at = STEP_AT[STEP_ORDER[i]]
        nxt = STEP_AT[STEP_ORDER[min(i + 1, len(STEP_ORDER) - 1)]]
        now = round(min(0.995, at + (nxt - at) * max(0.0, min(1.0, self.frac))), 4)
        self._high = max(getattr(self, "_high", 0.0), now)
        return self._high

    def on_state(self, state: str) -> None:
        from ..studio.orchestrator import STATE_WORDS

        with self._lock:
            if state in STEP_AT:
                self.state, self.frac = state, 0.0
                self.stage = STATE_WORDS.get(state, self.stage)
        self.write(state=state, force=True)

    def on_progress(self, msg: str, frac: float | None) -> None:
        with self._lock:
            if frac is not None:
                self.frac = float(frac)
            if msg:
                self.stage = msg[:160]
        self.write()

    def write(self, state: str | None = None, force: bool = False) -> None:
        now = time.monotonic()
        value = (self.overall(), self.stage)
        if not force and (now - self._written < WRITE_EVERY or value == self._last):
            return
        self._written, self._last = now, value
        values = {"progress": value[0], "stage": value[1]}
        if state:
            values["state"] = state
        try:
            self.store.update_job(self.jid, **values)
        except Exception:  # noqa: BLE001 - progress is never worth a failed video
            pass


class CancelFlag:
    """`()` is True once the job's cancel flag is set (read from the database at most once a second)."""

    def __init__(self, store, jid: str):
        self.store, self.jid = store, jid
        self._at, self._value = 0.0, False

    def __call__(self) -> bool:
        if self._value:
            return True
        now = time.monotonic()
        if now - self._at >= 1.0:
            self._at = now
            row = self.store.one("SELECT cancel FROM jobs WHERE id = ?", (self.jid,))
            self._value = bool(row and row["cancel"])
        return self._value


def run(cfg: ServerConfig, jid: str, store=None, *, orchestrator_factory=None) -> dict:
    """Make job `jid`. Returns the settled job. `orchestrator_factory(**kw)` stands in for the Studio (tests)."""
    from ..creator.director import Storyboard
    from ..creator.orchestrator import CreatorError
    from ..ffmpeg import Cancelled
    from ..intelligence import usage
    from . import moderation, pricing
    from .orders import Order
    from .store import Store

    store = store or Store(cfg.db_path)
    job = store.job(jid)
    if job is None:
        raise SystemExit(f"no job {jid}")
    if job["status"] != "running":
        return job
    store.update_job(jid, pid=os.getpid())
    started = time.monotonic()
    order = Order.from_json({k: v for k, v in job["request"].items() if k in Order.__dataclass_fields__})
    reuse = (order.extra or {}).get("reuse_storyboard")
    out_dir = cfg.videos_dir / job["user_id"]
    out_dir.mkdir(parents=True, exist_ok=True)
    s = studio_settings(cfg, order, out_dir)
    progress = Progress(store, jid)
    cancelled = CancelFlag(store, jid)

    hide = sorted({str(out_dir), str(out_dir.resolve()), str(cfg.data), str(cfg.local_home)}, key=len, reverse=True)

    def log(line: str) -> None:
        for path in hide:  # the server's own folders aren't the customer's business
            line = line.replace(path + os.sep, "").replace(path, "")
        line = line.replace(" → Created" + os.sep, " → ")
        try:
            store.append_log(jid, line)
        except Exception:  # noqa: BLE001
            pass

    factory = orchestrator_factory
    if factory is None:
        from ..studio.orchestrator import StudioOrchestrator as factory  # noqa: N813
    studio = factory(settings=s, log=log, progress=progress.on_progress, cancelled=cancelled, register=False,
                     on_state=progress.on_state)
    status, error, result = "failed", "", None
    with usage.watch() as calls:
        try:
            moderation.ai_check(order, s, cfg.moderation, log=log)  # an edited script or a change asked for too
            req = order.to_studio(cfg)
            if job["kind"] == "script":
                board = studio.storyboard(studio.accept(req))
                result = {"storyboard": board.to_json(), "title": board.title, "words": board.word_count,
                          "scenes": len(board.scenes)}
            else:
                board = Storyboard.from_json(reuse) if isinstance(reuse, dict) else None
                if board is not None:
                    log("The script is the same as a recent order's: it's reused, not written again.")
                made = studio.create(req, board=board)
                label(Path(made.video), cfg.site_name, log)
                result = describe(cfg, made, studio)
            status = "done"
        except Cancelled:
            status, error = "cancelled", ""
        except moderation.Refused as exc:
            error = str(exc)
        except CreatorError as exc:
            error = str(exc)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            error = f"Something went wrong making this video ({type(exc).__name__}). Your credits were given back."
    wall = time.monotonic() - started
    tts_chars = 0
    gpu_pictures = 0
    if result and job["kind"] == "video":
        sb = result.get("storyboard") or {}
        tts_chars = sum(len(str(sc.get("speech_text") or "")) for sc in sb.get("scenes") or [])
        if order.pictures in GPU_PICTURES:
            gpu_pictures = int(result.get("scene_pictures") or 0)
    cost = pricing.actual(cfg, ai_calls=list(calls), wall_seconds=wall, tts_chars=tts_chars,
                          tts_engine=(result or {}).get("voice_engine", order.tts), gpu_pictures=gpu_pictures)
    final = pricing.final_credits(cost, job["charged"], cfg) if status == "done" else 0
    if status == "done" and job["kind"] == "script":
        final = min(job["charged"], final)
    if status != "done" and error:
        log(f"Stopped: {error}")
    return store.settle(jid, status, final_credits=final, error=error, result=result, cost=cost)


def label(video: Path, site: str, log=print) -> bool:
    """Write an AI-generated label into the file's own metadata and move its index to the front, so browsers start
    playing before the whole file arrives. A copy, not a re-encode: it takes a moment. Kept as is if it fails."""
    from ..ffmpeg import ffmpeg_exe

    if not video.is_file():
        return False
    tmp = video.with_name(video.stem + ".label" + video.suffix)
    note = f"AI-generated with {site or 'Agora'}"
    cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(video), "-map", "0", "-c", "copy",
           "-metadata", f"comment={note}", "-metadata", f"description={note}", "-metadata", "ai_generated=true",
           "-movflags", "+faststart+use_metadata_tags", str(tmp)]
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=300)
        if done.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
            os.replace(tmp, video)
            return True
        log("The AI-generated label couldn't be written into the file; the video is fine without it.")
    except (OSError, subprocess.SubprocessError):
        log("The AI-generated label couldn't be written into the file; the video is fine without it.")
    tmp.unlink(missing_ok=True)
    return False


def describe(cfg: ServerConfig, made, studio) -> dict:
    """What the web page shows of a finished video (paths relative to the data folder)."""
    folder = Path(made.folder)
    video = Path(made.video)
    thumb = folder / "thumbnails" / "01.jpg"
    rel = lambda p: p.resolve().relative_to(cfg.data).as_posix()  # noqa: E731
    checks = dict(made.checks or {})
    board = made.storyboard
    scenes_dir = folder / "scenes"
    pictures = sum(1 for p in scenes_dir.glob("*") if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")) \
        if scenes_dir.is_dir() else 0
    voice_engine = ""
    try:
        import json

        meta = json.loads((folder / "clips.json").read_text("utf-8"))
        voice_engine = str((meta.get("creator") or {}).get("voice_engine") or "")
    except (OSError, ValueError, AttributeError):
        pass
    return {
        "file": rel(video), "folder": rel(folder), "thumbnail": rel(thumb) if thumb.is_file() else "",
        "name": video.name, "title": board.title, "duration": round(float(made.duration), 2),
        "size_bytes": video.stat().st_size if video.is_file() else 0,
        "width": checks.get("width"), "height": checks.get("height"), "lufs": checks.get("lufs"),
        "caption": board.caption, "hashtags": board.hashtags, "warnings": list(made.warnings or []),
        "credits": list(getattr(studio, "visual_credits", []) or []), "sources": board.sources,
        "storyboard": board.to_json(), "voice_engine": voice_engine, "scene_pictures": pictures,
        "timings": dict(made.timings or {}),
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m ytclip.server.worker")
    p.add_argument("--data", required=True)
    p.add_argument("job")
    args = p.parse_args(argv)
    cfg = ServerConfig.load(args.data)
    os.environ.update(point_home(cfg))
    job = run(cfg, args.job)
    return 0 if job and job["status"] in ("done", "cancelled") else 1


def remove_video(cfg: ServerConfig, job: dict) -> None:
    """Delete a job's files (its whole folder) from the disk."""
    folder = (job.get("result") or {}).get("folder")
    if not folder:
        return
    path = (cfg.data / folder).resolve()
    if cfg.videos_dir.resolve() in path.parents and path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
