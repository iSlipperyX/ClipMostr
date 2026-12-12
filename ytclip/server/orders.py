"""An order for a video, as the web page or the API sends it, checked against what this server offers.

    {"prompt": "How lighthouses worked before electricity",   # or "url": a public article, or "script": your words
     "format": "short",            # short (upright, about a minute) | long (wide, minutes)
     "seconds": 60,
     "voice": "en_documentary",    # a narrator (GET /api/options lists them)
     "tts": "auto",                # the voice engine, from those the server offers
     "pictures": "stock",          # stock footage | texture (drawn here) | comfyui / sdxl_turbo (a GPU)
     "captions": "pop",            # pop | karaoke | bounce | plain | off
     "style": "",                  # the look: cinematic | documentary | history | horror | bright | dreamy
     "title": "",                  # your own title ("" = the AI's)
     "review_script": false,       # write the script only, to read and change before the video is made
     "fresh": false}               # make it again even if the same order was made recently

`Order.check(cfg)` raises OrderError with a sentence for the person. `cache_key` is the same for two orders that
make the same video; `script_key` for two that would get the same script (a different voice or caption style
needs no new script, so it isn't paid for twice).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field

from ..creator import director, voice_engine
from ..studio import scriptwriter, timeline_builder

CAPTIONS = timeline_builder.CAPTION_PRESETS
FORMATS = ("short", "long")
MAX_PROMPT = 1500
MAX_SCRIPT = 20000
MAX_CRITIQUE = 1000
ENGINE_VERSION = "studio-1"  # bump when a change to the Studio makes old cached videos stale


class OrderError(ValueError):
    pass


@dataclass
class Order:
    prompt: str = ""
    url: str = ""
    script: str = ""
    title: str = ""
    format: str = "short"
    seconds: float = 0.0
    voice: str = ""
    tts: str = "auto"
    pictures: str = ""
    captions: str = "pop"
    style: str = ""
    review_script: bool = False
    fresh: bool = False
    storyboard: dict | None = None  # an edited script (from a "review the script first" job)
    critique: str = ""  # what to change, for a remake of an earlier video
    parent: str = ""  # that video's job id
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_json(cls, data: dict) -> "Order":
        if not isinstance(data, dict):
            raise OrderError("Send the order as a JSON object.")
        known = cls.__dataclass_fields__
        unknown = sorted(k for k in data if k not in known)
        if unknown:
            raise OrderError(f"Unknown field{'s' if len(unknown) > 1 else ''}: {', '.join(unknown)}.")
        try:
            o = cls(**{k: v for k, v in data.items() if k in known})
        except TypeError as exc:
            raise OrderError(str(exc)) from exc
        for name in ("prompt", "url", "script", "title", "format", "voice", "tts", "pictures", "captions", "style",
                     "critique", "parent"):
            v = getattr(o, name)
            if v is None:
                setattr(o, name, "")
            elif not isinstance(v, str):
                raise OrderError(f"\"{name}\" should be text.")
        try:
            o.seconds = float(o.seconds or 0)
        except (TypeError, ValueError) as exc:
            raise OrderError("\"seconds\" should be a number.") from exc
        o.review_script, o.fresh = bool(o.review_script), bool(o.fresh)
        return o

    @property
    def mode(self) -> str:
        if self.storyboard:
            return "storyboard"
        if self.script.strip():
            return "script"
        if self.url.strip():
            return "url"
        return "prompt"

    def check(self, cfg) -> "Order":
        """The order tidied and filled in from the server's defaults; OrderError when it can't be made here."""
        o = Order(**asdict(self))
        o.prompt, o.url, o.title = " ".join(o.prompt.split()), o.url.strip(), " ".join(o.title.split())[:100]
        o.script = o.script.strip()
        o.critique = " ".join(o.critique.split())
        if len(o.prompt) > MAX_PROMPT:
            raise OrderError(f"Keep the idea under {MAX_PROMPT} characters.")
        if len(o.script) > MAX_SCRIPT:
            raise OrderError(f"Keep your script under {MAX_SCRIPT:,} characters.")
        if len(o.critique) > MAX_CRITIQUE:
            raise OrderError(f"Keep what to change under {MAX_CRITIQUE} characters.")
        if not (o.prompt or o.url or o.script or o.storyboard):
            raise OrderError("Say what the video is about, give a public article's address, or paste a script.")
        if o.url and not cfg.allow_urls:
            raise OrderError("This server doesn't make videos from web addresses.")
        if o.url:
            from ..studio import scraper

            try:
                o.url = scraper.check_url(o.url, lookup=False)
            except scraper.ScrapeError as exc:
                raise OrderError(str(exc)) from exc
        o.format = (o.format or "short").lower()
        if o.format not in FORMATS:
            raise OrderError("The format is short (upright) or long (wide).")
        if o.format == "long" and not cfg.allow_long:
            raise OrderError("This server makes short videos only.")
        if not o.seconds:
            o.seconds = 60.0 if o.format == "short" else min(300.0, float(cfg.max_seconds))
        lo, hi = 15.0, float(min(cfg.max_seconds, scriptwriter.MAX_SECONDS))
        if not lo <= o.seconds <= hi:
            raise OrderError(f"A video can be {lo:.0f} to {hi:.0f} seconds long here.")
        o.seconds = round(o.seconds)
        o.voice = voice_engine.profile(o.voice or voice_engine.DEFAULT_VOICE).key
        o.tts = (o.tts or "auto").lower()
        if o.tts not in cfg.voices_allowed():
            raise OrderError(f"The voice engine \"{o.tts}\" isn't offered here: {', '.join(cfg.voices_allowed())}.")
        default = cfg.default_pictures if cfg.default_pictures in cfg.pictures_allowed() else cfg.pictures_allowed()[0]
        o.pictures = (o.pictures or default).lower()
        if o.pictures not in cfg.pictures_allowed():
            raise OrderError(f"Pictures from \"{o.pictures}\" aren't offered here: "
                             f"{', '.join(cfg.pictures_allowed())}.")
        o.captions = (o.captions or "pop").lower()
        if o.captions not in CAPTIONS:
            raise OrderError(f"The caption style is one of: {', '.join(CAPTIONS)}.")
        o.style = (o.style or "").lower()
        if o.style and o.style not in director.STYLES:
            raise OrderError(f"The look is one of: {', '.join(director.STYLES)}.")
        if o.storyboard is not None:
            o.storyboard = check_storyboard(o.storyboard)
            o.review_script = False
        if o.critique and not o.parent:
            raise OrderError("Say which video to change.")
        o.extra = {}
        return o

    # ------------------------------------------------------------ keys
    def script_key(self) -> str:
        """Orders with the same key get the same script."""
        if self.storyboard or self.critique:
            return ""
        what = {"prompt": self.prompt.lower(), "url": self.url, "script": self.script, "format": self.format,
                "seconds": self.seconds, "style": self.style, "title": self.title, "v": ENGINE_VERSION}
        return _hash(what)

    def cache_key(self) -> str:
        """Orders with the same key make the same video."""
        if self.critique:
            return ""
        what = asdict(self)
        for k in ("review_script", "fresh", "extra", "parent"):
            what.pop(k, None)
        what["prompt"] = what["prompt"].lower()
        what["v"] = ENGINE_VERSION
        return _hash(what)

    def label(self) -> str:
        if self.title:
            return self.title
        if self.prompt:
            return self.prompt[:100]
        if self.script:
            return self.script.split("\n", 1)[0][:100]
        if self.storyboard:
            return str(self.storyboard.get("title") or "Your script")[:100]
        return self.url[:100]

    def to_json(self) -> dict:
        return asdict(self)

    def to_studio(self, cfg):
        """The Studio's request for this order."""
        from ..studio.orchestrator import StudioRequest

        script = self.script
        return StudioRequest(
            prompt=self.prompt, url="" if (script or self.storyboard) else self.url, script=script,
            title=self.title, voice=self.voice, seconds=float(self.seconds), visuals=self.pictures,
            style=self.style, rewards=False, storyboard=self.storyboard, post=False, format=self.format,
            captions=self.captions, tts=self.tts, ai=cfg.ai_priority, critique=self.critique,
            revises=(self.storyboard or {}).get("title", "") if self.critique else "")


def check_storyboard(board) -> dict:
    """An edited storyboard, made safe to hand to the Studio: known fields only, sensible sizes."""
    if not isinstance(board, dict) or not isinstance(board.get("scenes"), list) or not board["scenes"]:
        raise OrderError("The script has no scenes.")
    if len(board["scenes"]) > 300:
        raise OrderError("The script has too many scenes (300 at most).")
    try:
        sb = director.Storyboard.from_json(board)
    except (TypeError, ValueError, KeyError) as exc:
        raise OrderError(f"The script couldn't be read: {exc}") from exc
    scenes = [sc for sc in sb.scenes if sc.speech_text.strip()]
    if not scenes:
        raise OrderError("Every scene of the script is empty.")
    total = sum(len(sc.speech_text) for sc in scenes)
    if total > MAX_SCRIPT:
        raise OrderError(f"Keep the script under {MAX_SCRIPT:,} characters.")
    for i, sc in enumerate(scenes, 1):
        sc.scene_id = i
        sc.speech_text = " ".join(sc.speech_text.split())[:1200]
        sc.visual_prompt = " ".join(sc.visual_prompt.split())[:400]
        sc.stock_query = " ".join(sc.stock_query.split())[:80]
    sb.scenes = scenes
    sb.title = " ".join(sb.title.split())[:100] or "Your video"
    sb.caption = " ".join(sb.caption.split())[:300]
    sb.hashtags = [str(h).strip().lstrip("#")[:40] for h in sb.hashtags[:12] if str(h).strip()]
    return sb.to_json()


def _hash(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:32]
