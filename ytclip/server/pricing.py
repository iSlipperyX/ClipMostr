"""What a video costs to make, and what it's sold for.

Before a job starts, `estimate()` works out each part's cost from the order and the server's settings:

    script      the AI's tokens to write it (and to look the facts up and check them), at the model's list price
                (intelligence/usage.py's table). Your own script costs nothing here.
    voice       Kokoro, Piper and eSpeak run on the server's CPU (in its time below); ElevenLabs by the character
    pictures    stock footage and drawn textures are free; AI pictures cost GPU seconds
    making      the server's time: the job's share of what the machine costs an hour, for as long as it takes

The price in credits is that cost times `markup`, rounded up, never under `min_credits`. When the job ends,
`actual()` works the same sum from what really happened (the AI's reported tokens, the seconds it took) and the
person pays the smaller of the two: an estimate is a ceiling, never a surprise.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field

from ..intelligence import usage
from .orders import Order

WORDS_PER_MINUTE = 150
SCENE_SECONDS = 5.0
TOKENS_PER_WORD = 1.4
SAFETY = 1.35  # retries, longer answers than asked for
VOICE_SPEED = {"kokoro": 0.25, "piper": 0.08, "espeak": 0.02, "auto": 0.25, "elevenlabs": 0.0}  # s per s of speech
OVERHEAD_SECONDS = 25.0  # starting up, looking things up, checking the finished file
GPU_PICTURES = ("comfyui", "sdxl_turbo", "flux_schnell")


@dataclass
class Line:
    what: str
    usd: float
    note: str = ""


@dataclass
class Estimate:
    lines: list[Line] = field(default_factory=list)
    usd: float = 0.0
    credits: int = 0
    seconds: float = 0.0  # how long it should take once started
    reused: str = ""  # "video" | "script": an earlier job's work is reused

    def to_json(self) -> dict:
        return {"lines": [asdict(x) for x in self.lines], "usd": round(self.usd, 5), "credits": self.credits,
                "seconds": round(self.seconds), "reused": self.reused}


def ai_model(cfg) -> tuple[str, str]:
    """(provider, model) a script is written with, as the server is set up."""
    if cfg.ai_priority == "local_only":
        return "local", "local"
    order = [cfg.ai_provider, "claude" if cfg.ai_provider == "gemini" else "gemini"]
    for p in order:
        if p == "gemini" and cfg.gemini_api_key:
            return "gemini", cfg.gemini_model
        if p == "claude" and cfg.anthropic_api_key:
            return "claude", cfg.claude_model
    return "local", "local"


def ai_usd(provider: str, model: str, tokens_in: float, tokens_out: float) -> float:
    if provider in usage.FREE:
        return 0.0
    usd, _ = usage.cost(provider, model, int(tokens_in), int(tokens_out))
    return usd


def credits_for(usd: float, cfg) -> int:
    return max(int(cfg.min_credits), int(math.ceil(usd * cfg.markup / max(cfg.credit_usd, 1e-6) - 1e-9)))


def make_seconds(order: Order, cfg) -> float:
    """How long the job should take on one worker, start to finish."""
    speech = order.seconds
    voice = speech * VOICE_SPEED.get(order.tts, 0.25)
    render = order.seconds * cfg.render_speed
    pictures = 0.0
    if order.pictures in GPU_PICTURES:
        pictures = math.ceil(order.seconds / SCENE_SECONDS) * cfg.gpu_seconds_per_picture
    elif order.pictures == "stock":
        pictures = math.ceil(order.seconds / SCENE_SECONDS) * 1.5  # downloads
    writing = 0.0 if order.mode in ("script", "storyboard") else 20.0 + order.seconds * 0.15
    return OVERHEAD_SECONDS + writing + voice + pictures + render


def estimate(order: Order, cfg, *, reuse_script: bool = False, reuse_video: bool = False) -> Estimate:
    est = Estimate()
    if reuse_video:
        est.lines.append(Line("Already made", 0.0, "the same order was made recently: it's handed over at once"))
        est.reused, est.credits, est.seconds = "video", int(cfg.min_credits), 1.0
        return est
    provider, model = ai_model(cfg)
    words = order.seconds * WORDS_PER_MINUTE / 60
    scenes = max(3, math.ceil(order.seconds / SCENE_SECONDS))
    script_usd = 0.0
    if order.mode in ("prompt", "url") and not reuse_script:
        tokens_in = 3500.0
        if order.mode == "url":
            tokens_in += 3500  # the article, cut to fit
        elif cfg.web_lookup:
            tokens_in += 1500  # what was found online
        tokens_out = words * TOKENS_PER_WORD + scenes * 70
        if order.format == "long" or order.seconds >= 150:  # an outline, then a chapter at a time
            chapters = max(2, math.ceil(order.seconds / 60))
            tokens_in += chapters * 2500
            tokens_out += 400 + chapters * 150
        if cfg.fact_check != "off" and (order.mode == "url" or cfg.web_lookup):
            tokens_in += 2500 + words * TOKENS_PER_WORD
            tokens_out += 900
        script_usd = ai_usd(provider, model, tokens_in * SAFETY, tokens_out * SAFETY)
        who = "the server's own AI" if provider == "local" else model
        est.lines.append(Line("Script", script_usd, f"written by {who}"))
    elif order.critique:
        tokens_in, tokens_out = 2500 + words * TOKENS_PER_WORD * 2, words * TOKENS_PER_WORD + scenes * 70
        script_usd = ai_usd(provider, model, tokens_in * SAFETY, tokens_out * SAFETY)
        est.lines.append(Line("Script", script_usd, "rewritten from what you asked to change"))
    elif reuse_script:
        est.lines.append(Line("Script", 0.0, "the same script as a recent order: reused"))
        est.reused = "script"
    else:
        est.lines.append(Line("Script", 0.0, "your own"))
    if cfg.moderation == "ai" and order.mode != "storyboard" and provider != "local":
        script_usd += ai_usd(provider, model, 600, 60)
    voice_usd = 0.0
    if order.tts == "elevenlabs":
        voice_usd = words * 6 / 1000 * cfg.elevenlabs_usd_per_1k_chars * 1.1
        est.lines.append(Line("Voice", voice_usd, "ElevenLabs"))
    else:
        est.lines.append(Line("Voice", 0.0, "made on the server"))
    picture_usd = 0.0
    if order.pictures in GPU_PICTURES:
        picture_usd = scenes * cfg.gpu_seconds_per_picture * cfg.gpu_usd_per_hour / 3600
        est.lines.append(Line("Pictures", picture_usd, f"{scenes} AI pictures on a GPU"))
    elif order.pictures == "stock":
        est.lines.append(Line("Pictures", 0.0, "licensed stock footage (Pexels, Pixabay), drawn where none fits"))
    else:
        est.lines.append(Line("Pictures", 0.0, "drawn on the server"))
    est.seconds = make_seconds(order, cfg)
    machine_usd = est.seconds * cfg.server_usd_per_hour / 3600 / max(1, cfg.worker_count())
    est.lines.append(Line("Making it", machine_usd, f"about {_mins(est.seconds)} of server time"))
    est.usd = script_usd + voice_usd + picture_usd + machine_usd
    est.credits = credits_for(est.usd, cfg)
    return est


def actual(cfg, *, ai_calls: list, wall_seconds: float, tts_chars: int = 0, tts_engine: str = "",
           gpu_pictures: int = 0) -> dict:
    """What a finished job really cost: {"usd", "ai_usd", "voice_usd", "pictures_usd", "machine_usd", ...}."""
    ai = sum(float(getattr(c, "usd", 0.0) or 0.0) for c in ai_calls)
    tokens_in = sum(int(getattr(c, "tokens_in", 0) or 0) for c in ai_calls)
    tokens_out = sum(int(getattr(c, "tokens_out", 0) or 0) for c in ai_calls)
    voice = tts_chars / 1000 * cfg.elevenlabs_usd_per_1k_chars if tts_engine == "elevenlabs" else 0.0
    pictures = gpu_pictures * cfg.gpu_seconds_per_picture * cfg.gpu_usd_per_hour / 3600
    machine = wall_seconds * cfg.server_usd_per_hour / 3600 / max(1, cfg.worker_count())
    usd = ai + voice + pictures + machine
    return {"usd": round(usd, 6), "ai_usd": round(ai, 6), "voice_usd": round(voice, 6),
            "pictures_usd": round(pictures, 6), "machine_usd": round(machine, 6), "ai_calls": len(ai_calls),
            "tokens_in": tokens_in, "tokens_out": tokens_out, "seconds": round(wall_seconds, 1),
            "models": sorted({f"{c.provider}:{c.model}" for c in ai_calls})}


def final_credits(cost: dict, charged: int, cfg) -> int:
    return min(int(charged), credits_for(float(cost.get("usd", 0.0)), cfg))


def _mins(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f} seconds"
    return f"{seconds / 60:.0f} minutes"


def estimate_script(order: Order, cfg, *, reuse_script: bool = False) -> Estimate:
    """A script to read and change before the video is made: only the writing is paid for now (the video,
    ordered from the edited script, then costs no writing)."""
    full = estimate(order, cfg, reuse_script=reuse_script)
    est = Estimate(reused=full.reused)
    est.lines = [x for x in full.lines if x.what == "Script"]
    est.seconds = 20.0 + (0.0 if order.mode in ("script", "storyboard") else 20.0 + order.seconds * 0.15)
    machine = est.seconds * cfg.server_usd_per_hour / 3600 / max(1, cfg.worker_count())
    est.lines.append(Line("Writing it", machine, f"about {_mins(est.seconds)} of server time"))
    est.usd = sum(x.usd for x in est.lines)
    est.credits = max(1, int(math.ceil(est.usd * cfg.markup / max(cfg.credit_usd, 1e-6) - 1e-9)))
    return est
