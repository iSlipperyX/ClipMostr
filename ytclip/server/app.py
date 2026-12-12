"""The web API and the web page.

Everything the page does goes through this API, so anything it can do a script can do with an API key:

    curl -H "Authorization: Bearer cm_live_..." https://videos.example.com/api/videos \\
         -H "Content-Type: application/json" -d '{"prompt": "How lighthouses worked", "seconds": 60}'

The full list, with every field, is at /api/docs on a running server. Errors come back as {"error": "..."} with
a sentence fit to show the person, and a status code: 400 a bad order, 401 not signed in, 402 not enough
credits, 403 not allowed, 404 not found, 409 a conflict, 429 too many tries.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import time
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from .. import __version__
from . import auth, billing, mailer, moderation, pricing
from .config import ServerConfig
from .orders import CAPTIONS, Order, OrderError
from .scheduler import Scheduler, delete_job
from .store import NotEnoughCredits, Store, StoreError

WEB = Path(__file__).with_name("web")
COOKIE = "cm_session"
CACHE_DAYS = 7  # an identical order within this long gets the same video
SIGNED_HOURS = 24
TERMINAL = ("done", "failed", "cancelled")


# ---------------------------------------------------------------- bodies (they also document the API)

class SignUp(BaseModel):
    email: str
    password: str
    name: str = ""
    invite: str = ""
    turnstile: str = ""
    accept_terms: bool = False


class SignIn(BaseModel):
    email: str
    password: str


class EmailOnly(BaseModel):
    email: str


class NewPassword(BaseModel):
    token: str = ""
    password: str
    current: str = ""


class TokenOnly(BaseModel):
    token: str


class OrderIn(BaseModel):
    """An order for a video. Give one of prompt, url or script."""

    model_config = ConfigDict(extra="forbid")
    prompt: str = Field("", description="What the video is about, in a sentence")
    url: str = Field("", description="A public article to retell in new words")
    script: str = Field("", description="Your own narration (blank lines start new scenes)")
    title: str = ""
    format: Literal["short", "long"] = Field("short", description="short: upright 9:16; long: wide 16:9")
    seconds: float = Field(0, description="Length (0 = 60 s for short, 5 minutes for long)")
    voice: str = Field("", description="A narrator from GET /api/options")
    tts: str = Field("auto", description="The voice engine, from those GET /api/options offers")
    pictures: str = Field("", description="stock | texture | ... (GET /api/options)")
    captions: str = Field("pop", description="pop | karaoke | bounce | plain | off")
    style: str = Field("", description="The look (GET /api/options); empty picks one for the topic")
    review_script: bool = Field(False, description="Write the script only, to read and edit first")
    fresh: bool = Field(False, description="Make it again even if the same order was made recently")
    storyboard: dict | None = Field(None, description="An edited script from a review_script job")


class Remake(BaseModel):
    critique: str = Field(..., description="What to change, in a sentence or two")


class Checkout(BaseModel):
    pack: str


class NewKey(BaseModel):
    name: str = ""


class Credits(BaseModel):
    delta: int
    note: str = ""


class UserPatch(BaseModel):
    disabled: bool | None = None
    role: Literal["member", "admin"] | None = None
    confirmed: bool | None = None


class NewInvite(BaseModel):
    credits: int = 0
    days: int = 14


# ---------------------------------------------------------------- the app

def create_app(cfg: ServerConfig | None = None, *, store: Store | None = None, scheduler: Scheduler | None = None,
               run_scheduler: bool = True, log=print, stripe_client=None) -> FastAPI:
    cfg = cfg or ServerConfig.load()
    store = store or Store(cfg.db_path)
    sched = scheduler or Scheduler(cfg, store, log=log)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        for problem in cfg.problems():
            log(f"[config] {problem}")
        if store.count_users() == 0:
            where = cfg.public_url.rstrip("/") or f"http://{cfg.host}:{cfg.port}"
            log(f"[setup] No accounts yet. Make the admin account here (the link works until it's used):\n"
                f"        {where}/#/signup?setup={app.state.setup_token}")
        if run_scheduler:
            sched.start()
        yield
        if run_scheduler:
            sched.stop()

    app = FastAPI(title=f"{cfg.site_name} API", version=__version__, lifespan=lifespan, docs_url="/api/docs",
                  redoc_url=None, openapi_url="/api/openapi.json")
    app.state.cfg, app.state.store, app.state.scheduler = cfg, store, sched
    import secrets as _secrets

    # The first account is the admin, and only someone holding this (printed in the server's log) can make it.
    app.state.setup_token = _secrets.token_urlsafe(18)

    # ------------------------------------------------------------ plumbing
    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        body = exc.detail if isinstance(exc.detail, dict) else {"error": str(exc.detail)}
        return JSONResponse(body, status_code=exc.status_code, headers=getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def bad_body(request: Request, exc: RequestValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(x) for x in first.get("loc", [])[1:]) or "body"
        return JSONResponse({"error": f"{where}: {first.get('msg', 'not valid')}"}, status_code=400)

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("X-Frame-Options", "DENY")
        if not request.url.path.startswith("/api/docs"):
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
                "script-src 'self' https://challenges.cloudflare.com; frame-src https://challenges.cloudflare.com; "
                "style-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self' https://checkout.stripe.com; "
                "frame-ancestors 'none'")
        if cfg.public_url.startswith("https://"):
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return response

    def ip_of(request: Request) -> str:
        if cfg.behind_proxy:
            fwd = request.headers.get("x-forwarded-for", "")
            if fwd:
                return fwd.split(",")[0].strip()[:64]
        return (request.client.host if request.client else "")[:64]

    def base_url(request: Request) -> str:
        if cfg.public_url:
            return cfg.public_url.rstrip("/")
        scheme = request.headers.get("x-forwarded-proto", request.url.scheme) if cfg.behind_proxy else \
            request.url.scheme
        host = request.headers.get("x-forwarded-host", request.url.netloc) if cfg.behind_proxy else request.url.netloc
        return f"{scheme}://{host}"

    def limit(key: str, n: int, window: float) -> None:
        if not store.hit(key, n, window):
            raise HTTPException(429, "Too many tries. Wait a few minutes and try again.")

    def who(request: Request) -> tuple[dict | None, dict | None]:
        """(user, session): a session when signed in with the cookie, None with an API key."""
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            user = auth.key_user(store, header[7:].strip())
            if user is None:
                raise HTTPException(401, "That API key isn't valid (revoked, or mistyped).")
            return user, None
        found = auth.session_user(store, request.cookies.get(COOKIE, ""))
        if not found:
            return None, None
        user, sess = found
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            if not hmac.compare_digest(request.headers.get("x-csrf-token", ""), sess["csrf"]):
                raise HTTPException(403, "The page is out of date. Reload it and try again.")
        if time.time() - user["last_seen"] > 300:
            store.update_user(user["id"], last_seen=time.time())
        return user, sess

    def need_user(request: Request) -> dict:
        user, _ = who(request)
        if user is None:
            raise HTTPException(401, "Sign in first.")
        return user

    def need_admin(user: dict = Depends(need_user)) -> dict:
        if user["role"] != "admin":
            raise HTTPException(403, "Only an admin can do that.")
        return user

    def own_job(jid: str, user: dict) -> dict:
        job = store.job(jid)
        if not job or job["deleted"] or (job["user_id"] != user["id"] and user["role"] != "admin"):
            raise HTTPException(404, "There's no such video.")
        return job

    def sign(jid: str, what: str, hours: float = SIGNED_HOURS) -> str:
        exp = int(time.time() + hours * 3600)
        mac = hmac.new(cfg.secret_key.encode(), f"{jid}:{what}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]
        return f"exp={exp}&sig={mac}"

    def signed_ok(jid: str, what: str, exp: str, sig: str) -> bool:
        try:
            if int(exp) < time.time():
                return False
        except ValueError:
            return False
        mac = hmac.new(cfg.secret_key.encode(), f"{jid}:{what}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]
        return hmac.compare_digest(mac, sig or "")

    def queue_position(job: dict) -> int:
        if job["status"] != "queued":
            return 0
        row = store.one("SELECT COUNT(*) AS n FROM jobs WHERE status = 'queued' AND cancel = 0 AND created < ?",
                        (job["created"],))
        return int(row["n"]) + 1 if row else 1

    def view(job: dict, *, full: bool = True) -> dict:
        res = job.get("result") or {}
        out = {
            "id": job["id"], "kind": job["kind"], "status": job["status"], "title": job["title"],
            "progress": job["progress"], "stage": job["stage"], "step": job["state"], "created": job["created"],
            "started": job["started"], "finished": job["finished"], "error": job["error"],
            "estimate": {"credits": (job["estimate"] or {}).get("credits", 0),
                         "seconds": (job["estimate"] or {}).get("seconds", 0)},
            "charged": job["charged"], "credits": job["final_credits"] if job["status"] in TERMINAL else
            job["charged"], "reused": bool(job["cached_from"]) or (job["estimate"] or {}).get("reused", ""),
            "position": queue_position(job), "parent": job["parent"],
        }
        if job["status"] == "done" and job["kind"] == "video" and res.get("file"):
            out |= {"duration": res.get("duration"), "width": res.get("width"), "height": res.get("height"),
                    "size_bytes": res.get("size_bytes"), "caption": res.get("caption"),
                    "hashtags": res.get("hashtags") or [], "video_url": f"/api/videos/{job['id']}/file",
                    "thumbnail_url": f"/api/videos/{job['id']}/thumbnail" if res.get("thumbnail") else "",
                    "download_url": f"/api/videos/{job['id']}/file?download=1&{sign(job['id'], 'file')}"}
        if full:
            out["order"] = {k: v for k, v in (job["request"] or {}).items() if k not in ("extra", "storyboard")}
            out["log"] = (job["log"] or "").splitlines()[-30:]
            if res:
                out |= {"warnings": res.get("warnings") or [], "sources": res.get("sources") or [],
                        "stock_credits": res.get("credits") or [], "storyboard": res.get("storyboard"),
                        "timings": res.get("timings") or {}}
            out["cost"] = {k: (job["cost"] or {}).get(k) for k in ("seconds",)}
        return out

    def me_view(user: dict, sess: dict | None) -> dict:
        return {"id": user["id"], "email": user["email"], "name": user["name"], "role": user["role"],
                "credits": user["credits"], "confirmed": bool(user["confirmed"]), "created": user["created"],
                "csrf": sess["csrf"] if sess else ""}

    def set_cookie(response: Response, token: str, request: Request) -> None:
        secure = base_url(request).startswith("https://")
        response.set_cookie(COOKIE, token, max_age=auth.SESSION_DAYS * 86400, httponly=True, samesite="lax",
                            secure=secure, path="/")

    def send_confirm(user: dict, request: Request) -> None:
        token = auth.new_link_token(store, user["id"], "confirm")
        subject, text = mailer.confirm_text(cfg, f"{base_url(request)}/#/confirm/{token}", user["name"])
        mailer.send(cfg, user["email"], subject, text, log=log)

    def give_free(uid: str) -> None:
        with store.tx() as db:
            row = db.execute("SELECT free_given FROM users WHERE id = ?", (uid,)).fetchone()
            if row and not row[0] and cfg.free_credits > 0:
                store.add_credits(uid, cfg.free_credits, "free", note="welcome credits", db=db)
            db.execute("UPDATE users SET free_given = 1 WHERE id = ?", (uid,))

    def turnstile_ok(token: str, ip: str) -> bool:
        if not cfg.turnstile_secret:
            return True
        data = urllib.parse.urlencode({"secret": cfg.turnstile_secret, "response": token, "remoteip": ip}).encode()
        try:
            with urllib.request.urlopen("https://challenges.cloudflare.com/turnstile/v0/siteverify", data,
                                        timeout=10) as r:
                return bool(json.loads(r.read()).get("success"))
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------ the page
    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=WEB / "static"), name="static")

    @app.get("/terms", include_in_schema=False, response_class=HTMLResponse)
    async def terms():
        return legal("terms.html")

    @app.get("/privacy", include_in_schema=False, response_class=HTMLResponse)
    async def privacy():
        return legal("privacy.html")

    def legal(name: str) -> str:
        text = (WEB / name).read_text("utf-8")
        return text.replace("{{site}}", html.escape(cfg.site_name)).replace(
            "{{keep_days}}", str(cfg.keep_days or "a long")).replace("{{updated}}", "December 2026")

    @app.get("/healthz", include_in_schema=False)
    async def health():
        q = store.one("SELECT COUNT(*) AS n FROM jobs WHERE status = 'queued'")
        return {"ok": True, "version": __version__, "queued": q["n"] if q else 0, "running": len(sched.running)}

    # ------------------------------------------------------------ what can be ordered
    @app.get("/api/options", tags=["videos"])
    async def options():
        from ..creator import director, voice_engine

        return {
            "site": cfg.site_name, "version": __version__,
            "voices": [{"id": v.key, "label": v.label, "gender": v.gender, "for": v.blurb} for v in
                       voice_engine.VOICES.values()],
            "engines": cfg.voices_allowed(), "pictures": cfg.pictures_allowed(),
            "default_pictures": cfg.default_pictures if cfg.default_pictures in cfg.pictures_allowed() else
            cfg.pictures_allowed()[0],
            "captions": list(CAPTIONS), "styles": [{"id": k, "label": s.label} for k, s in director.STYLES.items()],
            "formats": ["short"] + (["long"] if cfg.allow_long else []), "max_seconds": cfg.max_seconds,
            "urls": cfg.allow_urls, "signup": cfg.signup, "payments": cfg.payments_on(),
            "packs": [p.to_json() for p in cfg.pack_list()], "credit_usd": cfg.credit_usd,
            "turnstile_site_key": cfg.turnstile_site_key, "confirm_email": cfg.require_email_confirmation,
            "free_credits": cfg.free_credits, "keep_days": cfg.keep_days,
            "stock": bool(cfg.pexels_api_key or cfg.pixabay_api_key), "needs_setup": store.count_users() == 0,
        }

    # ------------------------------------------------------------ accounts
    @app.post("/api/auth/signup", tags=["account"])
    async def signup(body: SignUp, request: Request, response: Response):
        ip = ip_of(request)
        limit(f"signup:{ip}", 5, 3600)
        first = store.count_users() == 0
        if first and not hmac.compare_digest(body.invite.strip(), app.state.setup_token):
            raise HTTPException(403, "This server isn't set up yet: its owner makes the first account with the "
                                     "link in the server's log.")
        if cfg.signup == "closed" and not first:
            raise HTTPException(403, "Sign-up is closed on this server.")
        if not body.accept_terms:
            raise HTTPException(400, "Please accept the Terms to sign up.")
        try:
            email = auth.clean_email(body.email)
        except auth.AuthError as exc:
            raise HTTPException(400, str(exc)) from exc
        problem = auth.password_problem(body.password, email)
        if problem:
            raise HTTPException(400, problem)
        invite = None
        if cfg.signup == "invite" and not first:
            invite = store.one("SELECT * FROM invites WHERE code = ? AND used_by = ''", (body.invite.strip(),))
            if not invite or (invite["expires"] and invite["expires"] < time.time()):
                raise HTTPException(403, "That invite code isn't valid.")
        if not first and not await asyncio.to_thread(turnstile_ok, body.turnstile, ip):
            raise HTTPException(400, "The are-you-human check didn't pass. Try again.")
        confirmed = first or not cfg.require_email_confirmation
        # A listed admin address becomes an admin only once it's confirmed as theirs.
        admin = first or (confirmed and email in cfg.admin_list())
        pw = await asyncio.to_thread(auth.hash_password, body.password)
        try:
            user = store.add_user(email, pw, body.name, "admin" if admin else "member", confirmed=confirmed)
        except StoreError as exc:
            raise HTTPException(409, str(exc)) from exc
        if invite:
            with store.tx() as db:
                db.execute("UPDATE invites SET used_by = ? WHERE code = ?", (user["id"], invite["code"]))
                if invite["credits"]:
                    store.add_credits(user["id"], invite["credits"], "invite", note=invite["code"], db=db)
        if confirmed:
            give_free(user["id"])
        else:
            send_confirm(user, request)
        token, csrf = auth.start_session(store, user["id"], ip, request.headers.get("user-agent", ""))
        set_cookie(response, token, request)
        log(f"[account] new {'admin' if admin else 'member'} {user['id']}")
        return {"user": me_view(store.user(user["id"]), {"csrf": csrf})}

    @app.post("/api/auth/login", tags=["account"])
    async def login(body: SignIn, request: Request, response: Response):
        ip = ip_of(request)
        limit(f"login:{ip}", 20, 900)
        limit(f"login:{body.email.strip().lower()}", 10, 900)
        user = store.user_by_email(body.email)
        ok = await asyncio.to_thread(auth.check_password, body.password, user["pw_hash"] if user else
                                     "scrypt$32768$8$1$00$00")
        if not user or not ok:
            raise HTTPException(401, "That email and password don't match.")
        if user["disabled"]:
            raise HTTPException(403, "This account is turned off. Contact the site's owner.")
        token, csrf = auth.start_session(store, user["id"], ip, request.headers.get("user-agent", ""))
        set_cookie(response, token, request)
        return {"user": me_view(user, {"csrf": csrf})}

    @app.post("/api/auth/logout", tags=["account"])
    async def logout(request: Request, response: Response):
        who(request)  # checks the CSRF token
        auth.end_session(store, request.cookies.get(COOKIE, ""))
        response.delete_cookie(COOKIE, path="/")
        return {"ok": True}

    @app.post("/api/auth/confirm", tags=["account"])
    async def confirm(body: TokenOnly):
        try:
            uid = auth.use_link_token(store, body.token, "confirm")
        except auth.AuthError as exc:
            raise HTTPException(400, str(exc)) from exc
        user = store.user(uid)
        store.update_user(uid, confirmed=1, **({"role": "admin"} if user and user["email"] in cfg.admin_list() else {}))
        give_free(uid)
        return {"ok": True, "free_credits": cfg.free_credits}

    @app.post("/api/auth/resend", tags=["account"])
    async def resend(request: Request, user: dict = Depends(need_user)):
        limit(f"resend:{user['id']}", 3, 3600)
        if not user["confirmed"]:
            send_confirm(user, request)
        return {"ok": True}

    @app.post("/api/auth/forgot", tags=["account"])
    async def forgot(body: EmailOnly, request: Request):
        limit(f"forgot:{ip_of(request)}", 5, 3600)
        user = store.user_by_email(body.email)
        if user and not user["disabled"]:
            token = auth.new_link_token(store, user["id"], "reset")
            subject, text = mailer.reset_text(cfg, f"{base_url(request)}/#/reset/{token}")
            mailer.send(cfg, user["email"], subject, text, log=log)
        return {"ok": True}  # the same answer either way: it doesn't say who has an account

    @app.post("/api/auth/reset", tags=["account"])
    async def reset(body: NewPassword):
        try:
            uid = auth.use_link_token(store, body.token, "reset")
        except auth.AuthError as exc:
            raise HTTPException(400, str(exc)) from exc
        user = store.user(uid)
        problem = auth.password_problem(body.password, user["email"] if user else "")
        if problem:
            raise HTTPException(400, problem)
        store.update_user(uid, pw_hash=await asyncio.to_thread(auth.hash_password, body.password), confirmed=1)
        auth.end_all_sessions(store, uid)
        return {"ok": True}

    @app.get("/api/me", tags=["account"])
    async def me(request: Request):
        user, sess = who(request)
        if user is None:
            return {"user": None}
        return {"user": me_view(user, sess)}

    @app.post("/api/me/password", tags=["account"])
    async def change_password(body: NewPassword, request: Request, user: dict = Depends(need_user)):
        if not await asyncio.to_thread(auth.check_password, body.current, user["pw_hash"]):
            raise HTTPException(400, "Your current password isn't right.")
        problem = auth.password_problem(body.password, user["email"])
        if problem:
            raise HTTPException(400, problem)
        store.update_user(user["id"], pw_hash=await asyncio.to_thread(auth.hash_password, body.password))
        auth.end_all_sessions(store, user["id"])
        return {"ok": True, "signed_out": True}

    @app.delete("/api/me", tags=["account"])
    async def delete_me(body: SignIn, request: Request, response: Response, user: dict = Depends(need_user)):
        if body.email.strip().lower() != user["email"] or not await asyncio.to_thread(
                auth.check_password, body.password, user["pw_hash"]):
            raise HTTPException(400, "Type your email and password to delete your account.")
        for job in store.jobs(user["id"], limit=100000, include_deleted=True):
            if job["status"] in ("queued", "running"):
                store.update_job(job["id"], cancel=1)
            delete_job(cfg, store, job)
        with store.tx() as db:
            db.execute("DELETE FROM users WHERE id = ?", (user["id"],))
        response.delete_cookie(COOKIE, path="/")
        return {"ok": True}

    @app.get("/api/me/ledger", tags=["account"])
    async def my_ledger(user: dict = Depends(need_user)):
        rows = store.ledger(user["id"], 200)
        return {"credits": user["credits"], "entries": [
            {k: r[k] for k in ("delta", "balance", "reason", "job_id", "note", "created")} for r in rows]}

    # ------------------------------------------------------------ API keys
    @app.get("/api/keys", tags=["account"])
    async def keys(user: dict = Depends(need_user)):
        return {"keys": auth.list_keys(store, user["id"])}

    @app.post("/api/keys", tags=["account"])
    async def new_key(body: NewKey, request: Request, user: dict = Depends(need_user)):
        if who(request)[1] is None:
            raise HTTPException(403, "Make API keys from the web page, signed in.")
        if len(auth.list_keys(store, user["id"])) >= 10:
            raise HTTPException(409, "You have 10 keys already. Delete one first.")
        key, row = auth.new_api_key(store, user["id"], body.name)
        return {"key": key, "info": row}

    @app.delete("/api/keys/{kid}", tags=["account"])
    async def delete_key(kid: str, user: dict = Depends(need_user)):
        if not auth.revoke_key(store, user["id"], kid):
            raise HTTPException(404, "There's no such key.")
        return {"ok": True}

    # ------------------------------------------------------------ videos
    def checked_order(body: dict, user: dict) -> Order:
        try:
            order = Order.from_json(body).check(cfg)
            moderation.words(order, cfg.moderation)
        except (OrderError, moderation.Refused) as exc:
            raise HTTPException(400, str(exc)) from exc
        return order

    def can_order(user: dict) -> None:
        if cfg.require_email_confirmation and not user["confirmed"]:
            raise HTTPException(403, "Confirm your email address first: we sent you a link.")
        if store.active_count(user["id"]) >= cfg.max_active_per_user:
            raise HTTPException(429, f"You have {cfg.max_active_per_user} videos waiting or being made. Wait for "
                                     "one to finish.")
        if store.started_since(user["id"], time.time() - 86400) >= cfg.max_jobs_per_day:
            raise HTTPException(429, f"That's {cfg.max_jobs_per_day} videos in the last 24 hours, the most this "
                                     "server makes for one account. Try again tomorrow.")

    def quote(order: Order) -> tuple[pricing.Estimate, dict | None, dict | None]:
        """(estimate, a finished job to hand over as it is, a script to reuse)."""
        cached = script = None
        if not order.fresh and not order.review_script:
            key = order.cache_key()
            if key:
                found = store.find_cached(key, CACHE_DAYS * 86400)
                if found and (cfg.data / (found["result"] or {}).get("file", "-")).is_file():
                    cached = found
        if cached is None and not order.fresh and order.mode in ("prompt", "url"):
            key = order.script_key()
            if key:
                found = store.find_script(key, CACHE_DAYS * 86400)
                if found and (found["result"] or {}).get("storyboard"):
                    script = found
        if cached:
            return pricing.estimate(order, cfg, reuse_video=True), cached, None
        if order.review_script:
            return pricing.estimate_script(order, cfg, reuse_script=bool(script)), None, script
        return pricing.estimate(order, cfg, reuse_script=bool(script)), None, script

    @app.post("/api/estimate", tags=["videos"])
    async def estimate(body: OrderIn, request: Request):
        user, _ = who(request)
        order = checked_order(body.model_dump(), user or {})
        est, _, _ = quote(order)
        out = est.to_json()
        out["have"] = user["credits"] if user else None
        out["usd_price"] = round(est.credits * cfg.credit_usd, 2)
        return out

    @app.post("/api/videos", tags=["videos"], status_code=201)
    async def order_video(body: OrderIn, request: Request, user: dict = Depends(need_user),
                          idempotency_key: str = Header("", alias="Idempotency-Key")):
        can_order(user)
        order = checked_order(body.model_dump(), user)
        return place(order, user, idempotency_key[:80])

    def place(order: Order, user: dict, idem: str = "", parent: str = "") -> dict:
        est, cached, script = quote(order)
        if script is not None:
            order.extra = {"reuse_storyboard": script["result"]["storyboard"]}
        title = order.label()
        try:
            if cached is not None:
                job = store.add_job(user["id"], order.to_json(), est.to_json(), est.credits, title=title,
                                    cache_key=order.cache_key(), script_key=order.script_key(), status="done",
                                    result=cached["result"], cached_from=cached["id"], idem_key=idem,
                                    parent=parent)
            else:
                job = store.add_job(user["id"], order.to_json(), est.to_json(), est.credits,
                                    kind="script" if order.review_script else "video", title=title,
                                    cache_key="" if order.review_script else order.cache_key(),
                                    script_key=order.script_key(), idem_key=idem, parent=parent)
        except NotEnoughCredits as exc:
            raise HTTPException(402, {"error": f"This costs {exc.need} credits and you have {exc.have}. Buy "
                                               "credits to make it.", "need": exc.need, "have": exc.have}) from exc
        sched.poke()
        return {"video": view(job), "credits": store.user(user["id"])["credits"]}

    @app.get("/api/videos", tags=["videos"])
    async def list_videos(user: dict = Depends(need_user), before: float = 0, limit: int = 30):
        jobs = store.jobs(user["id"], limit=max(1, min(100, limit)), before=before)
        return {"videos": [view(j, full=False) for j in jobs],
                "next": jobs[-1]["created"] if len(jobs) == max(1, min(100, limit)) else None}

    @app.get("/api/videos/{jid}", tags=["videos"])
    async def get_video(jid: str, user: dict = Depends(need_user)):
        return {"video": view(own_job(jid, user))}

    @app.post("/api/videos/{jid}/cancel", tags=["videos"])
    async def cancel(jid: str, user: dict = Depends(need_user)):
        job = own_job(jid, user)
        if job["status"] in TERMINAL:
            raise HTTPException(409, "That video has already finished.")
        store.update_job(jid, cancel=1, stage="Cancelling")
        if job["status"] == "queued":
            job = store.settle(jid, "cancelled")
        sched.poke()
        return {"video": view(store.job(jid)), "credits": store.user(job["user_id"])["credits"]}

    @app.delete("/api/videos/{jid}", tags=["videos"])
    async def delete_video(jid: str, user: dict = Depends(need_user)):
        job = own_job(jid, user)
        if job["status"] not in TERMINAL:
            raise HTTPException(409, "Cancel it first.")
        delete_job(cfg, store, job)
        return {"ok": True}

    @app.post("/api/videos/{jid}/remake", tags=["videos"], status_code=201)
    async def remake(jid: str, body: Remake, user: dict = Depends(need_user)):
        """Make a finished video again with changes ("slower voice, more about the keeper, end on the storm")."""
        parent = own_job(jid, user)
        board = (parent["result"] or {}).get("storyboard")
        if parent["status"] != "done" or not board:
            raise HTTPException(409, "Only a finished video can be made again with changes.")
        can_order(user)
        was = parent["request"] or {}
        order = checked_order({k: was.get(k) for k in ("title", "format", "seconds", "voice", "tts", "pictures",
                                                       "captions", "style") if k in was}
                              | {"storyboard": board, "critique": body.critique, "parent": jid}, user)
        return place(order, user, parent=jid)

    @app.post("/api/videos/{jid}/make", tags=["videos"], status_code=201)
    async def make_from_script(jid: str, body: dict, user: dict = Depends(need_user)):
        """Make the video from a reviewed script (body: {"storyboard": {...}} with your edits; empty = as written)."""
        job = own_job(jid, user)
        if job["kind"] != "script" or job["status"] != "done":
            raise HTTPException(409, "That isn't a finished script.")
        can_order(user)
        was = job["request"] or {}
        board = body.get("storyboard") or (job["result"] or {}).get("storyboard")
        order = checked_order({k: was.get(k) for k in ("title", "format", "seconds", "voice", "tts", "pictures",
                                                       "captions", "style") if k in was}
                              | {"storyboard": board} | {k: body[k] for k in ("voice", "captions", "pictures", "tts",
                                                                                 "title") if k in body}, user)
        return place(order, user, parent=jid)

    def video_file(job: dict, what: str) -> Path:
        res = job.get("result") or {}
        rel = res.get("file") if what == "file" else res.get("thumbnail")
        if job["status"] != "done" or not rel:
            raise HTTPException(404, "That video isn't ready.")
        path = (cfg.data / rel).resolve()
        if cfg.videos_dir.resolve() not in path.parents or not path.is_file():
            raise HTTPException(404, "That video's file is gone (videos are kept "
                                     f"{cfg.keep_days} days).")
        return path

    def file_access(request: Request, jid: str, what: str, exp: str, sig: str) -> dict:
        if exp and sig and signed_ok(jid, what, exp, sig):
            job = store.job(jid)
            if job and not job["deleted"]:
                return job
            raise HTTPException(404, "There's no such video.")
        return own_job(jid, need_user(request))

    @app.get("/api/videos/{jid}/file", tags=["videos"])
    async def get_file(jid: str, request: Request, download: int = 0, exp: str = "", sig: str = ""):
        job = file_access(request, jid, "file", exp, sig)
        path = video_file(job, "file")
        name = (job["result"] or {}).get("name") or "video.mp4"
        return FileResponse(path, media_type="video/mp4", filename=name if download else None,
                            content_disposition_type="attachment" if download else "inline",
                            headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/api/videos/{jid}/thumbnail", tags=["videos"])
    async def get_thumb(jid: str, request: Request, exp: str = "", sig: str = ""):
        job = file_access(request, jid, "thumbnail", exp, sig)
        return FileResponse(video_file(job, "thumbnail"), media_type="image/jpeg",
                            headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/api/videos/{jid}/events", tags=["videos"])
    async def events(jid: str, request: Request):
        """Server-sent events: the job as it changes, until it ends."""
        user = need_user(request)
        own_job(jid, user)

        async def stream():
            last = None
            ends = time.monotonic() + 3600
            while time.monotonic() < ends:
                if await request.is_disconnected():
                    return
                job = await asyncio.to_thread(store.job, jid)
                if job is None:
                    return
                v = view(job)
                text = json.dumps(v, default=str)
                if text != last:
                    last = text
                    yield f"data: {text}\n\n"
                if job["status"] in TERMINAL:
                    return
                await asyncio.sleep(1.0)
        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ------------------------------------------------------------ credits
    @app.post("/api/billing/checkout", tags=["credits"])
    async def buy(body: Checkout, request: Request, user: dict = Depends(need_user)):
        limit(f"checkout:{user['id']}", 10, 3600)
        try:
            url = await asyncio.to_thread(billing.checkout, cfg, store, user, body.pack, base_url(request),
                                          stripe_client=stripe_client)
        except billing.BillingError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"url": url}

    @app.post("/api/stripe/webhook", include_in_schema=False)
    async def stripe_webhook(request: Request, stripe_signature: str = Header("", alias="Stripe-Signature")):
        payload = await request.body()
        try:
            done = await asyncio.to_thread(billing.handle_webhook, cfg, store, payload, stripe_signature,
                                           stripe_client=stripe_client, log=log)
        except billing.BillingError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"received": True, "result": done}

    @app.get("/api/billing/payments", tags=["credits"])
    async def payments(user: dict = Depends(need_user)):
        rows = store.all("SELECT pack, credits, amount, currency, status, created, paid FROM payments WHERE "
                         "user_id = ? AND status != 'open' ORDER BY created DESC LIMIT 100", (user["id"],))
        return {"payments": rows}

    # ------------------------------------------------------------ admin
    @app.get("/api/admin/overview", tags=["admin"])
    async def admin_overview(admin: dict = Depends(need_admin)):
        from ..intelligence import usage

        day, month = time.time() - 86400, time.time() - 30 * 86400
        recent = store.all("SELECT cost, estimate, request FROM jobs WHERE status = 'done' AND kind = 'video' AND "
                           "cached_from = '' ORDER BY finished DESC LIMIT 50")
        speeds = []
        for r in recent:
            try:
                c, o = json.loads(r["cost"]), json.loads(r["request"])
                if c.get("seconds") and o.get("seconds"):
                    speeds.append(float(c["seconds"]) / float(o["seconds"]))
            except (ValueError, TypeError):
                pass
        ai_month = 0.0
        try:
            ai_month = usage.spent("month", file=cfg.app_home / "ClipMonster" / usage.FILE)
        except Exception:  # noqa: BLE001
            pass
        return {
            "day": store.stats(day), "month": store.stats(month), "users": store.count_users(),
            "queue": {"queued": len(store.jobs(status="queued", limit=1000)), "running": len(sched.running),
                      "workers": cfg.worker_count()},
            "ai_month_usd": ai_month, "ai_budget_usd": cfg.monthly_ai_budget_usd,
            "seconds_per_video_second": round(sum(speeds) / len(speeds), 2) if speeds else None,
            "problems": cfg.problems(), "config": cfg.public(), "version": __version__,
        }

    @app.get("/api/admin/users", tags=["admin"])
    async def admin_users(q: str = "", admin: dict = Depends(need_admin)):
        rows = store.users(q, 200)
        return {"users": [{k: u[k] for k in ("id", "email", "name", "role", "credits", "confirmed", "disabled",
                                              "created", "last_seen")} for u in rows]}

    @app.post("/api/admin/users/{uid}/credits", tags=["admin"])
    async def admin_credits(uid: str, body: Credits, admin: dict = Depends(need_admin)):
        try:
            balance = store.add_credits(uid, body.delta, "admin", note=f"{body.note} (by {admin['email']})"[:200])
        except StoreError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"credits": balance}

    @app.patch("/api/admin/users/{uid}", tags=["admin"])
    async def admin_patch(uid: str, body: UserPatch, admin: dict = Depends(need_admin)):
        if uid == admin["id"] and (body.disabled or body.role == "member"):
            raise HTTPException(409, "You can't turn off or demote your own account.")
        values = {k: int(v) if isinstance(v, bool) else v for k, v in body.model_dump().items() if v is not None}
        store.update_user(uid, **values)
        if body.disabled:
            auth.end_all_sessions(store, uid)
        return {"ok": True}

    @app.get("/api/admin/jobs", tags=["admin"])
    async def admin_jobs(status: str = "", admin: dict = Depends(need_admin)):
        rows = store.jobs(status=status, limit=200, include_deleted=True)
        emails = {u["id"]: u["email"] for u in store.users("", 100000)}
        return {"jobs": [view(j, full=False) | {"user": emails.get(j["user_id"], j["user_id"]),
                                                "cost_usd": (j["cost"] or {}).get("usd")} for j in rows]}

    @app.post("/api/admin/invites", tags=["admin"])
    async def admin_invite(body: NewInvite, admin: dict = Depends(need_admin)):
        import secrets as _s

        code = _s.token_urlsafe(9)
        with store.tx() as db:
            db.execute("INSERT INTO invites (code, credits, created_by, created, expires) VALUES (?, ?, ?, ?, ?)",
                       (code, max(0, body.credits), admin["id"], time.time(),
                        time.time() + max(1, body.days) * 86400))
        return {"code": code}

    @app.get("/api/{rest:path}", include_in_schema=False)
    async def api_404(rest: str):
        raise HTTPException(404, "There's no such API address.")

    @app.get("/{rest:path}", include_in_schema=False)
    async def spa(rest: str):
        return RedirectResponse("/")

    return app
