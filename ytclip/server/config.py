"""The server's settings.

Each is read from an environment variable named CLIPMONSTER_<NAME IN CAPITALS> (CLIPMONSTER_PORT=8080), then
from <data>/server.json if that file exists ({"port": 8080}), then the default below. The environment wins, so a
Docker container or a systemd unit can override the file. Keys for the AIs and the stock sites have their
usual names too (GEMINI_API_KEY, ANTHROPIC_API_KEY, PEXELS_API_KEY, ...), and Stripe's are STRIPE_SECRET_KEY
and STRIPE_WEBHOOK_SECRET.

Money is in US dollars and credits. One credit is `credit_usd` (a cent by default): a pack of 500 credits sells
for $5. A job's price is what it costs to make times `markup`, never under `min_credits`, so the price covers the
server, the AI and Stripe's fee with room to spare.
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass, field, fields
from pathlib import Path

ENV_PREFIX = "CLIPMONSTER_"

# Settings → keys the Studio reads, filled from their usual environment names when the server's own are empty.
KEY_ENV = {
    "gemini_api_key": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "anthropic_api_key": ("ANTHROPIC_API_KEY",),
    "pexels_api_key": ("PEXELS_API_KEY",),
    "pixabay_api_key": ("PIXABAY_API_KEY",),
    "elevenlabs_api_key": ("ELEVENLABS_API_KEY",),
    "stripe_secret_key": ("STRIPE_SECRET_KEY",),
    "stripe_webhook_secret": ("STRIPE_WEBHOOK_SECRET",),
    "smtp_password": ("SMTP_PASSWORD",),
    "turnstile_secret": ("TURNSTILE_SECRET_KEY",),
}
SECRET_FIELDS = frozenset(KEY_ENV) | {"secret_key"}

VOICE_ENGINES = ("auto", "kokoro", "piper", "espeak", "elevenlabs")
PICTURE_SOURCES = ("stock", "texture", "comfyui", "sdxl_turbo", "flux_schnell", "local_broll", "auto")


@dataclass
class Pack:
    """A credit pack sold through Stripe Checkout."""

    id: str
    credits: int
    usd: float
    label: str = ""

    def to_json(self) -> dict:
        return {"id": self.id, "credits": self.credits, "usd": self.usd, "label": self.label or f"{self.credits} credits"}


DEFAULT_PACKS = [Pack("starter", 500, 5.0, "Starter"), Pack("creator", 1200, 10.0, "Creator"),
                 Pack("studio", 3500, 25.0, "Studio")]


@dataclass
class ServerConfig:
    # Where and how it listens
    data_dir: str = "clipmonster-data"
    host: str = "127.0.0.1"
    port: int = 8080
    public_url: str = ""  # https://agoracd.com: links in emails and Stripe's return pages ("" = guessed)
    site_name: str = "Agora"
    behind_proxy: bool = False  # trust X-Forwarded-For / -Proto from a reverse proxy (Caddy, nginx)
    secret_key: str = ""  # signs sessions; "" = made once and kept in <data>/secret.key

    # Who can sign up
    signup: str = "open"  # open | invite | closed
    require_email_confirmation: bool = True  # free credits and ordering wait for a confirmed address
    free_credits: int = 50  # given once an address is confirmed (0 = none)
    turnstile_site_key: str = ""  # Cloudflare Turnstile on the sign-up form ("" = off)
    turnstile_secret: str = ""
    admin_emails: str = ""  # comma-separated: these accounts are admins when they sign up

    # The queue
    workers: int = 0  # jobs made at once (0 = one per 4 CPU cores, at least one)
    max_active_per_user: int = 2  # a person's jobs waiting or being made at once
    max_jobs_per_day: int = 40  # a person's jobs started in 24 hours
    job_timeout_minutes: int = 45
    keep_days: int = 30  # finished videos are deleted after this many days (0 = kept)

    # What a video may be
    max_seconds: int = 180  # the longest video someone can order
    allow_long: bool = True  # wide videos of several minutes (up to max_seconds)
    allow_urls: bool = True  # "make it from this article" (public pages only)
    voice_engines: str = "auto,kokoro,piper,espeak"  # the voice engines people can pick (elevenlabs costs money)
    picture_sources: str = "stock,texture"  # what people can pick for pictures (comfyui etc. need a GPU)
    default_pictures: str = "stock"  # stock falls back to drawn textures when no stock key or no match
    ai_priority: str = "cloud_first"  # agent_router: cloud_first | local_first | local_only | cloud_only
    ai_provider: str = "gemini"  # the cloud AI asked first: gemini | claude
    gemini_model: str = "gemini-3.1-flash-lite"  # cheapest good script writer (usage.PRICES)
    claude_model: str = "claude-haiku-5-5"
    web_lookup: bool = True  # look a prompt's topic up online before writing (news, Wikipedia)
    fact_check: str = "fix"  # fix | flag | off
    moderation: str = "ai"  # ai (word list, then a short AI check) | words (word list only) | off
    studio_settings: dict = field(default_factory=dict)  # any other ClipMonster setting, by its key

    # Money
    credit_usd: float = 0.01
    markup: float = 4.0  # price = cost to make x markup (covers Stripe's fee and failed jobs)
    min_credits: int = 10  # the least a video costs
    server_usd_per_hour: float = 0.03  # what the server costs to run, per hour (CPU time is billed from this)
    gpu_usd_per_hour: float = 0.0  # a GPU's hourly cost, when pictures are drawn on one
    gpu_seconds_per_picture: float = 4.0  # how long the GPU takes for one AI picture
    render_speed: float = 1.6  # seconds of rendering per second of video, per worker (measure yours: admin page)
    elevenlabs_usd_per_1k_chars: float = 0.18  # what ElevenLabs charges you per 1,000 characters
    monthly_ai_budget_usd: float = 50.0  # paid AI stops for everyone once the month's spend reaches this (0 = none)
    packs: list = field(default_factory=lambda: [p.to_json() for p in DEFAULT_PACKS])
    currency: str = "usd"

    # Keys (from the environment, usually)
    gemini_api_key: str = ""
    anthropic_api_key: str = ""
    pexels_api_key: str = ""
    pixabay_api_key: str = ""
    elevenlabs_api_key: str = ""
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    comfy_url: str = ""  # a ComfyUI server for AI pictures (a GPU machine)

    # Email (confirmations and password resets). Without a host, links are written to the log instead.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_tls: str = "starttls"  # starttls | ssl | none

    # ------------------------------------------------------------ derived
    @property
    def data(self) -> Path:
        return Path(self.data_dir).expanduser().resolve()

    @property
    def db_path(self) -> Path:
        return self.data / "server.db"

    @property
    def videos_dir(self) -> Path:
        return self.data / "videos"

    @property
    def app_home(self) -> Path:
        """What the Studio takes for %APPDATA%\\ClipMonster (its settings, usage count, originality)."""
        return self.data / "app"

    @property
    def local_home(self) -> Path:
        """What the Studio takes for %LOCALAPPDATA%\\ClipMonster (models, work folders)."""
        return self.data / "local"

    def worker_count(self) -> int:
        if self.workers > 0:
            return self.workers
        return max(1, (os.cpu_count() or 4) // 4)

    def voices_allowed(self) -> list[str]:
        return [v for v in _list(self.voice_engines) if v in VOICE_ENGINES] or ["auto"]

    def pictures_allowed(self) -> list[str]:
        return [p for p in _list(self.picture_sources) if p in PICTURE_SOURCES] or ["texture"]

    def admin_list(self) -> set[str]:
        return {e.strip().lower() for e in self.admin_emails.split(",") if e.strip()}

    def pack_list(self) -> list[Pack]:
        out = []
        for p in self.packs or []:
            try:
                out.append(Pack(str(p["id"]), int(p["credits"]), float(p["usd"]), str(p.get("label") or "")))
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def pack(self, pack_id: str) -> Pack | None:
        return next((p for p in self.pack_list() if p.id == pack_id), None)

    def payments_on(self) -> bool:
        return bool(self.stripe_secret_key and self.stripe_webhook_secret)

    def problems(self) -> list[str]:
        """What's wrong or missing, for the log at start-up and the admin page."""
        out = []
        if self.signup not in ("open", "invite", "closed"):
            out.append(f"signup is \"{self.signup}\": use open, invite or closed.")
        if self.stripe_secret_key and not self.stripe_webhook_secret:
            out.append("STRIPE_SECRET_KEY is set without STRIPE_WEBHOOK_SECRET: payments stay off until both are.")
        if self.stripe_secret_key.startswith("sk_live") and not self.public_url.startswith("https://"):
            out.append("Live Stripe keys need public_url to be an https:// address.")
        if self.stripe_secret_key.startswith("sk_"):
            out.append("STRIPE_SECRET_KEY is a full-access key: a restricted key (rk_) with only Checkout Sessions "
                       "write access is safer.")
        if self.require_email_confirmation and not self.smtp_host:
            out.append("No SMTP server is set: confirmation and password-reset links are written to the log only.")
        if not (self.gemini_api_key or self.anthropic_api_key) and self.ai_priority != "local_only":
            out.append("No Gemini or Claude key: scripts need the local AI (a model download, slow on a CPU).")
        if "stock" in self.pictures_allowed() and not (self.pexels_api_key or self.pixabay_api_key):
            out.append("Stock footage is offered but there's no Pexels or Pixabay key: drawn textures are used.")
        if self.markup < 1.0:
            out.append(f"markup is {self.markup}: videos sell for less than they cost to make.")
        return out

    def public(self) -> dict:
        """The settings with keys hidden (for the admin page)."""
        out = {}
        for f in fields(self):
            v = getattr(self, f.name)
            out[f.name] = ("set" if v else "") if f.name in SECRET_FIELDS else v
        return out

    # ------------------------------------------------------------ loading
    @classmethod
    def load(cls, data_dir: str | None = None, env: dict | None = None, **overrides) -> "ServerConfig":
        env = os.environ if env is None else env
        base = data_dir or env.get(ENV_PREFIX + "DATA_DIR") or overrides.get("data_dir") or cls.data_dir
        values: dict = {}
        file = Path(base).expanduser() / "server.json"
        if file.is_file():
            try:
                loaded = json.loads(file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    values.update(loaded)
            except (OSError, ValueError) as exc:
                raise SystemExit(f"{file} isn't valid JSON: {exc}") from exc
        names = {f.name: f for f in fields(cls)}
        for name, f in names.items():
            raw = env.get(ENV_PREFIX + name.upper())
            if raw is None:
                continue
            values[name] = _parse(raw, f.default if not callable(f.default_factory) else f.default_factory())
        for name, envs in KEY_ENV.items():
            if not values.get(name):
                found = next((env[e] for e in envs if env.get(e)), "")
                if found:
                    values[name] = found
        values.update({k: v for k, v in overrides.items() if v is not None})
        values["data_dir"] = str(base)
        cfg = cls(**{k: v for k, v in values.items() if k in names})
        cfg.data.mkdir(parents=True, exist_ok=True)
        if not cfg.secret_key:
            cfg.secret_key = _secret(cfg.data / "secret.key")
        return cfg


def _list(text: str) -> list[str]:
    return [p.strip().lower() for p in str(text or "").split(",") if p.strip()]


def _parse(raw: str, like):
    if isinstance(like, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(like, int):
        return int(raw)
    if isinstance(like, float):
        return float(raw)
    if isinstance(like, (list, dict)):
        return json.loads(raw)
    return raw


def _secret(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8").strip()
        if len(text) >= 32:
            return text
    except OSError:
        pass
    text = secrets.token_urlsafe(48)
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return text
