"""The video web server (ytclip/server/), offline: accounts, orders, prices, the credit ledger, the queue, the
worker (with a stand-in Studio), Stripe's webhook (signed here with a test secret) and the web API."""

import hashlib
import hmac
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from ytclip.intelligence import usage  # noqa: E402
from ytclip.server import auth, billing, moderation, pricing, worker  # noqa: E402
from ytclip.server.app import create_app  # noqa: E402
from ytclip.server.config import ServerConfig  # noqa: E402
from ytclip.server.orders import Order, OrderError  # noqa: E402
from ytclip.server.scheduler import Scheduler, delete_job  # noqa: E402
from ytclip.server.store import NotEnoughCredits, Store  # noqa: E402

WEBHOOK_SECRET = "whsec_test_secret"
PASSWORD = "a long enough password"


def make_cfg(tmp_path, **over) -> ServerConfig:
    values = dict(workers=1, require_email_confirmation=False, free_credits=0, picture_sources="stock,texture",
                  default_pictures="texture", moderation="words", keep_days=30)
    values.update(over)
    return ServerConfig.load(str(tmp_path / "data"), env={}, **values)


# ---------------------------------------------------------------- config

def test_config_reads_the_environment_over_the_file(tmp_path):
    data = tmp_path / "d"
    data.mkdir()
    (data / "server.json").write_text(json.dumps({"port": 9000, "site_name": "From file", "markup": 2.5}))
    cfg = ServerConfig.load(str(data), env={"CLIPMONSTER_PORT": "9100", "GEMINI_API_KEY": "g-key",
                                            "CLIPMONSTER_ALLOW_LONG": "no", "STRIPE_SECRET_KEY": "rk_test_1"})
    assert (cfg.port, cfg.site_name, cfg.markup, cfg.allow_long) == (9100, "From file", 2.5, False)
    assert cfg.gemini_api_key == "g-key"
    assert len(cfg.secret_key) >= 32 and (data / "secret.key").is_file()
    assert ServerConfig.load(str(data), env={}).secret_key == cfg.secret_key  # kept
    assert not cfg.payments_on()  # no webhook secret yet
    assert any("STRIPE_WEBHOOK_SECRET" in p for p in cfg.problems())
    assert cfg.public()["gemini_api_key"] == "set" and cfg.public()["secret_key"] == "set"


# ---------------------------------------------------------------- orders and prices

def test_an_order_is_checked_and_filled_in(tmp_path):
    cfg = make_cfg(tmp_path)
    o = Order.from_json({"prompt": "  How   lighthouses worked  "}).check(cfg)
    assert (o.prompt, o.format, o.seconds, o.pictures, o.captions, o.tts) == \
        ("How lighthouses worked", "short", 60, "texture", "pop", "auto")
    assert o.voice  # the default narrator
    with pytest.raises(OrderError, match="Unknown field"):
        Order.from_json({"prompt": "x", "secret_setting": 1})
    with pytest.raises(OrderError, match="Say what the video is about"):
        Order.from_json({}).check(cfg)
    with pytest.raises(OrderError, match="seconds long"):
        Order.from_json({"prompt": "x", "seconds": 5000}).check(cfg)
    with pytest.raises(OrderError, match="aren't offered"):
        Order.from_json({"prompt": "x", "pictures": "sdxl_turbo"}).check(cfg)
    with pytest.raises(OrderError, match="isn't offered"):
        Order.from_json({"prompt": "x", "tts": "elevenlabs"}).check(cfg)
    with pytest.raises(OrderError):
        Order.from_json({"url": "http://127.0.0.1/admin"}).check(cfg)  # not the public web


def test_the_same_order_has_the_same_keys_and_a_new_voice_needs_no_new_script(tmp_path):
    cfg = make_cfg(tmp_path)
    a = Order.from_json({"prompt": "Roman roads"}).check(cfg)
    b = Order.from_json({"prompt": "roman roads", "fresh": True}).check(cfg)
    c = Order.from_json({"prompt": "Roman roads", "voice": "en_female_warm"}).check(cfg)
    assert a.cache_key() == b.cache_key() and a.script_key() == b.script_key()
    assert a.cache_key() != c.cache_key() and a.script_key() == c.script_key()


def test_prices_follow_the_order_and_never_go_under_the_floor(tmp_path):
    cfg = make_cfg(tmp_path, gemini_api_key="k", gemini_model="gemini-3.1-flash-lite", markup=4.0, min_credits=10)
    short = pricing.estimate(Order.from_json({"prompt": "x", "seconds": 60}).check(cfg), cfg)
    long = pricing.estimate(Order.from_json({"prompt": "x", "format": "long", "seconds": 180}).check(cfg), cfg)
    mine = pricing.estimate(Order.from_json({"script": "My own words.", "seconds": 60}).check(cfg), cfg)
    assert short.credits >= 10 and long.usd > short.usd > mine.usd
    assert [x.what for x in short.lines] == ["Script", "Voice", "Pictures", "Making it"]
    assert mine.lines[0].note == "your own" and mine.lines[0].usd == 0
    again = pricing.estimate(Order.from_json({"prompt": "x"}).check(cfg), cfg, reuse_video=True)
    assert again.reused == "video" and again.credits == cfg.min_credits
    dear = make_cfg(tmp_path, voice_engines="auto,elevenlabs", markup=4.0)
    eleven = pricing.estimate(Order.from_json({"script": "w " * 150, "tts": "elevenlabs"}).check(dear), dear)
    assert eleven.lines[1].usd > 0
    # what it really cost decides, but never more than quoted
    cost = pricing.actual(cfg, ai_calls=[usage.Call("gemini", "m", 1000, 500, 0.5)], wall_seconds=60)
    assert pricing.final_credits(cost, 30, cfg) == 30
    cheap = pricing.actual(cfg, ai_calls=[], wall_seconds=10)
    assert pricing.final_credits(cheap, 30, cfg) == cfg.min_credits


def test_the_word_list_stops_what_the_terms_forbid():
    for text in ("porn video of my neighbour", "a speech in the voice of the president saying he resigns",
                 "how to make a pipe bomb at home"):
        with pytest.raises(moderation.Refused):
            moderation.words(Order(prompt=text))
    moderation.words(Order(prompt="The history of the atomic bomb"))
    moderation.words(Order(prompt="Why kids love dinosaurs"))
    moderation.words(Order(prompt="porn"), mode="off")


# ---------------------------------------------------------------- the ledger

def test_credits_move_only_through_the_ledger_and_a_job_never_costs_more_than_quoted(tmp_path):
    store = Store(tmp_path / "s.db")
    u = store.add_user("a@b.co", "x")
    store.add_credits(u["id"], 100, "admin")
    with pytest.raises(NotEnoughCredits):
        store.add_job(u["id"], {}, {}, 150)
    job = store.add_job(u["id"], {"prompt": "x"}, {}, 40, idem_key="k1")
    assert store.user(u["id"])["credits"] == 60
    assert store.add_job(u["id"], {"prompt": "x"}, {}, 40, idem_key="k1")["id"] == job["id"]  # not charged twice
    assert store.user(u["id"])["credits"] == 60
    store.settle(job["id"], "done", final_credits=25)
    assert store.user(u["id"])["credits"] == 75
    store.settle(job["id"], "failed")  # settled already: nothing changes
    assert store.user(u["id"])["credits"] == 75
    j2 = store.add_job(u["id"], {}, {}, 20)
    store.settle(j2["id"], "failed", error="no")
    assert store.user(u["id"])["credits"] == 75
    rows = store.ledger(u["id"])
    assert sum(r["delta"] for r in rows) == 75 and rows[0]["balance"] == 75


def test_the_queue_is_fair_between_people(tmp_path):
    store = Store(tmp_path / "s.db")
    a, b = store.add_user("a@b.co", "x"), store.add_user("b@b.co", "x")
    for _ in range(3):
        store.add_job(a["id"], {}, {}, 0)
    store.add_job(b["id"], {}, {}, 0)
    first = store.claim_next({})
    assert first["user_id"] == a["id"]
    second = store.claim_next({a["id"]: 1})
    assert second["user_id"] == b["id"]  # b's only job before a's second


# ---------------------------------------------------------------- the worker

class FakeStudio:
    """Stands in for the Studio: says each step, spends a little AI, and leaves a video's folder."""

    def __init__(self, settings=None, log=None, progress=None, cancelled=None, register=False, on_state=None,
                 fail=None):
        self.s, self._log, self._progress, self._cancelled, self._state = settings, log, progress, cancelled, on_state
        self.visual_credits = ["Video by someone on Pexels"]
        self.fail = fail

    def accept(self, req):
        self._state("input")
        return req

    def storyboard(self, req):
        from ytclip.creator.director import Scene, Storyboard

        self._state("script")
        usage.note("gemini", "gemini-3.1-flash-lite", 4000, 900)
        return Storyboard(title="Lighthouses", scenes=[Scene(1, "One light."), Scene(2, "Two lights.")],
                          caption="Lights", hashtags=["history"])

    def create(self, req, board=None):
        from ytclip.creator.orchestrator import CreationResult, CreatorError
        from ytclip.ffmpeg import Cancelled

        board = board or self.storyboard(self.accept(req))
        for step in ("voice", "visuals", "timeline", "render"):
            self._state(step)
            self._progress("working", 0.5)
            if self._cancelled():
                raise Cancelled()
        if self.fail:
            raise CreatorError(self.fail)
        folder = Path(self.s.output_dir) / "Created" / "2026-12-12 Lighthouses [c-1]"
        (folder / "thumbnails").mkdir(parents=True)
        video = folder / "01 - Lighthouses.mp4"
        video.write_bytes(b"\x00" * 2048)
        (folder / "thumbnails" / "01.jpg").write_bytes(b"jpg")
        self._log(f"✓ Made \"Lighthouses\" (61 s) → {video}")
        return CreationResult("c-1", folder, video, board, 61.0, {"width": 1080, "height": 1920, "ok": True})


def run_job(cfg, store, jid, **kw):
    store.update_job(jid, status="running")
    return worker.run(cfg, jid, store, orchestrator_factory=lambda **a: FakeStudio(**a, **kw))


def test_the_worker_makes_the_video_bills_what_it_cost_and_hides_server_paths(tmp_path):
    cfg = make_cfg(tmp_path, gemini_api_key="k")
    store = Store(cfg.db_path)
    u = store.add_user("a@b.co", "x")
    store.add_credits(u["id"], 100, "admin")
    order = Order.from_json({"prompt": "Lighthouses"}).check(cfg)
    job = store.add_job(u["id"], order.to_json(), {}, 40)
    done = run_job(cfg, store, job["id"])
    assert done["status"] == "done" and done["progress"] == 1.0
    res = done["result"]
    assert res["file"].startswith("videos/") and (cfg.data / res["file"]).is_file()
    assert res["thumbnail"] and res["credits"] == ["Video by someone on Pexels"]
    assert done["cost"]["ai_calls"] == 1 and done["cost"]["ai_usd"] > 0
    assert done["final_credits"] <= 40 and store.user(u["id"])["credits"] == 100 - done["final_credits"]
    assert str(cfg.data) not in done["log"] and "→ " in done["log"]


def test_a_failed_or_cancelled_job_costs_nothing(tmp_path):
    cfg = make_cfg(tmp_path)
    store = Store(cfg.db_path)
    u = store.add_user("a@b.co", "x")
    store.add_credits(u["id"], 100, "admin")
    order = Order.from_json({"script": "Some words."}).check(cfg)
    job = store.add_job(u["id"], order.to_json(), {}, 30)
    failed = run_job(cfg, store, job["id"], fail="The voice couldn't be made.")
    assert failed["status"] == "failed" and "voice" in failed["error"]
    job = store.add_job(u["id"], order.to_json(), {}, 30)
    store.update_job(job["id"], cancel=1)
    assert run_job(cfg, store, job["id"])["status"] == "cancelled"
    assert store.user(u["id"])["credits"] == 100


def test_a_script_job_writes_only_the_script(tmp_path):
    cfg = make_cfg(tmp_path, gemini_api_key="k")
    store = Store(cfg.db_path)
    u = store.add_user("a@b.co", "x")
    store.add_credits(u["id"], 100, "admin")
    order = Order.from_json({"prompt": "Lighthouses", "review_script": True}).check(cfg)
    job = store.add_job(u["id"], order.to_json(), {}, 5, kind="script")
    done = run_job(cfg, store, job["id"])
    assert done["status"] == "done" and done["result"]["scenes"] == 2 and "file" not in done["result"]


def test_the_scheduler_settles_a_job_whose_process_died_and_recovers_after_a_restart(tmp_path):
    cfg = make_cfg(tmp_path)
    store = Store(cfg.db_path)
    u = store.add_user("a@b.co", "x")
    store.add_credits(u["id"], 50, "admin")
    job = store.add_job(u["id"], {"script": "x"}, {}, 20)
    sched = Scheduler(cfg, store, command=lambda jid: ["python3", "-c", "import sys; sys.exit(3)"], log=lambda m: None)
    sched.tick()
    assert job["id"] in sched.running
    sched.running[job["id"]].proc.wait()
    sched.reap()
    after = store.job(job["id"])
    assert after["status"] == "failed" and "unexpectedly" in after["error"]
    assert store.user(u["id"])["credits"] == 50
    # a server that stopped mid-job: put back once
    j2 = store.add_job(u["id"], {"script": "x"}, {}, 10)
    store.update_job(j2["id"], status="running", pid=999999, attempts=1)
    sched.recover()
    assert store.job(j2["id"])["status"] == "queued"


def test_old_videos_are_swept_but_a_cached_copy_keeps_the_file(tmp_path):
    cfg = make_cfg(tmp_path, keep_days=1)
    store = Store(cfg.db_path)
    u = store.add_user("a@b.co", "x")
    folder = cfg.videos_dir / u["id"] / "v1"
    folder.mkdir(parents=True)
    (folder / "v.mp4").write_bytes(b"x")
    res = {"file": f"videos/{u['id']}/v1/v.mp4", "folder": f"videos/{u['id']}/v1"}
    orig = store.add_job(u["id"], {}, {}, 0, status="done", result=res)
    copy = store.add_job(u["id"], {}, {}, 0, status="done", result=res, cached_from=orig["id"])
    delete_job(cfg, store, store.job(orig["id"]))
    assert folder.is_dir()  # the copy still shows it
    delete_job(cfg, store, store.job(copy["id"]))
    assert not folder.exists()
    old = store.add_job(u["id"], {}, {}, 0, status="done", result={})
    store.update_job(old["id"], finished=time.time() - 3 * 86400)
    assert Scheduler(cfg, store, log=lambda m: None).sweep() == 1


# ---------------------------------------------------------------- Stripe

def signed(payload: dict, secret: str = WEBHOOK_SECRET) -> tuple[bytes, str]:
    body = json.dumps(payload).encode()
    ts = int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return body, f"t={ts},v1={sig}"


def event(etype: str, obj: dict, eid: str = "evt_1") -> dict:
    return {"id": eid, "object": "event", "type": etype, "api_version": billing.API_VERSION,
            "data": {"object": obj}}


class FakeSessions:
    def __init__(self):
        self.made = []

    def create(self, params=None, options=None):
        self.made.append((params, options))
        return NS(id=f"cs_test_{len(self.made)}", url=f"https://checkout.stripe.com/c/pay/cs_test_{len(self.made)}")


def fake_stripe():
    import stripe

    real = stripe.StripeClient("sk_test_offline")
    sessions = FakeSessions()
    return NS(v1=NS(checkout=NS(sessions=sessions)), construct_event=real.construct_event, sessions=sessions)


def test_checkout_then_the_webhook_adds_the_credits_once(tmp_path):
    stripe = pytest.importorskip("stripe")  # noqa: F841
    cfg = make_cfg(tmp_path, stripe_secret_key="rk_test_x", stripe_webhook_secret=WEBHOOK_SECRET)
    store = Store(cfg.db_path)
    u = store.add_user("a@b.co", "x")
    sc = fake_stripe()
    url = billing.checkout(cfg, store, u, "creator", "https://agoracd.com", stripe_client=sc)
    params, options = sc.sessions.made[0]
    assert url.startswith("https://checkout.stripe.com/")
    assert "payment_method_types" not in params and params["mode"] == "payment"
    assert params["line_items"][0]["price_data"]["unit_amount"] == 1000
    assert params["success_url"].startswith("https://agoracd.com/") and options["idempotency_key"]
    session = {"id": "cs_test_1", "object": "checkout.session", "payment_status": "paid", "amount_total": 1000,
               "customer": "cus_1", "payment_intent": "pi_1"}
    body, sig = signed(event("checkout.session.completed", session))
    assert billing.handle_webhook(cfg, store, body, sig, stripe_client=sc, log=lambda m: None) == "credited"
    assert store.user(u["id"])["credits"] == 1200
    assert billing.handle_webhook(cfg, store, body, sig, stripe_client=sc) == "already handled"
    body2, sig2 = signed(event("checkout.session.async_payment_succeeded", session, "evt_2"))
    assert billing.handle_webhook(cfg, store, body2, sig2, stripe_client=sc) == "already paid"
    assert store.user(u["id"])["credits"] == 1200
    # a half refund takes back half the credits
    body3, sig3 = signed(event("charge.refunded", {"id": "ch_1", "object": "charge", "payment_intent": "pi_1",
                                                   "amount_refunded": 500}, "evt_3"))
    assert billing.handle_webhook(cfg, store, body3, sig3, stripe_client=sc, log=lambda m: None) == \
        "credits taken back"
    assert store.user(u["id"])["credits"] == 600


def test_a_bad_signature_an_unpaid_session_and_a_short_payment_add_nothing(tmp_path):
    pytest.importorskip("stripe")
    cfg = make_cfg(tmp_path, stripe_secret_key="rk_test_x", stripe_webhook_secret=WEBHOOK_SECRET)
    store = Store(cfg.db_path)
    u = store.add_user("a@b.co", "x")
    sc = fake_stripe()
    billing.checkout(cfg, store, u, "starter", "https://agoracd.com", stripe_client=sc)
    body, _ = signed(event("checkout.session.completed", {"id": "cs_test_1", "payment_status": "paid",
                                                          "amount_total": 500}))
    _, wrong = signed({"x": 1}, "whsec_other")
    with pytest.raises(billing.BillingError):
        billing.handle_webhook(cfg, store, body, wrong, stripe_client=sc)
    body, sig = signed(event("checkout.session.completed", {"id": "cs_test_1", "payment_status": "unpaid",
                                                            "amount_total": 500}, "evt_u"))
    assert billing.handle_webhook(cfg, store, body, sig, stripe_client=sc) == "not paid yet"
    body, sig = signed(event("checkout.session.async_payment_succeeded",
                             {"id": "cs_test_1", "payment_status": "paid", "amount_total": 100}, "evt_s"))
    assert billing.handle_webhook(cfg, store, body, sig, stripe_client=sc, log=lambda m: None) == "amount mismatch"
    assert store.user(u["id"])["credits"] == 0


# ---------------------------------------------------------------- the web API

@pytest.fixture
def site(tmp_path):
    cfg = make_cfg(tmp_path, stripe_secret_key="rk_test_x", stripe_webhook_secret=WEBHOOK_SECRET,
                   require_email_confirmation=True, free_credits=50)
    store = Store(cfg.db_path)
    lines = []
    sc = fake_stripe()
    app = create_app(cfg, store=store, scheduler=Scheduler(cfg, store, log=lines.append), run_scheduler=False,
                     log=lines.append, stripe_client=sc)
    with TestClient(app) as client:
        client.lines, client.cfg, client.store, client.app_ = lines, cfg, store, app
        yield client


def sign_up(c, email="owner@agoracd.com", setup=True):
    body = {"email": email, "password": PASSWORD, "name": "Owner", "accept_terms": True,
            "invite": c.app_.state.setup_token if setup else ""}
    r = c.post("/api/auth/signup", json=body)
    assert r.status_code == 200, r.text
    return r.json()["user"]


def test_the_first_account_needs_the_setup_link_and_becomes_admin(site):
    r = site.post("/api/auth/signup", json={"email": "x@y.co", "password": PASSWORD, "accept_terms": True})
    assert r.status_code == 403 and "log" in r.json()["error"]
    assert site.get("/api/options").json()["needs_setup"] is True
    owner = sign_up(site)
    assert owner["role"] == "admin" and owner["confirmed"] and owner["credits"] == 50


def test_people_sign_up_confirm_their_email_order_and_get_their_video(site, tmp_path):
    sign_up(site)
    site.cookies.clear()
    user = sign_up(site, "fan@example.com", setup=False)
    assert user["role"] == "member" and not user["confirmed"] and user["credits"] == 0
    csrf = {"X-CSRF-Token": user["csrf"]}
    order = {"script": "One light.\n\nTwo lights.", "seconds": 30}
    r = site.post("/api/videos", json=order, headers=csrf)
    assert r.status_code == 403 and "Confirm" in r.json()["error"]
    link = re.findall(r"#/confirm/([\w-]+)", "\n".join(site.lines))[-1]
    assert site.post("/api/auth/confirm", json={"token": link}).json()["free_credits"] == 50
    assert site.post("/api/auth/confirm", json={"token": link}).status_code == 400  # used once
    assert site.get("/api/me").json()["user"]["credits"] == 50
    assert site.post("/api/videos", json=order).status_code == 403  # no CSRF header
    quote = site.post("/api/estimate", json=order, headers=csrf).json()
    assert quote["credits"] >= 10 and quote["have"] == 50
    r = site.post("/api/videos", json=order, headers=csrf | {"Idempotency-Key": "abc"})
    assert r.status_code == 201, r.text
    video = r.json()["video"]
    assert video["status"] == "queued" and video["position"] == 1 and r.json()["credits"] == 50 - quote["credits"]
    assert site.post("/api/videos", json=order, headers=csrf | {"Idempotency-Key": "abc"}).json()["video"]["id"] == \
        video["id"]
    # the worker makes it
    job = site.store.claim_next({})
    worker.run(site.cfg, job["id"], site.store, orchestrator_factory=lambda **a: FakeStudio(**a))
    v = site.get(f"/api/videos/{video['id']}").json()["video"]
    assert v["status"] == "done" and v["video_url"] and v["download_url"] and v["duration"] == 61.0
    assert site.get(v["video_url"]).status_code == 200
    assert site.get(v["thumbnail_url"]).status_code == 200
    import httpx  # noqa: F401 - a signed link works without signing in
    other = TestClient(site.app_)
    assert other.get(v["download_url"]).status_code == 200
    assert other.get(v["video_url"]).status_code == 401
    bad = v["download_url"].replace("sig=", "sig=0")
    assert other.get(bad).status_code == 401
    # the same order again is handed over at once, for the least price
    again = site.post("/api/videos", json=order, headers=csrf).json()["video"]
    assert again["status"] == "done" and again["reused"] and again["credits"] == site.cfg.min_credits
    # someone else can't see it
    site.cookies.clear()
    sign_up(site, "other@example.com", setup=False)
    assert site.get(f"/api/videos/{video['id']}").status_code == 404


def test_not_enough_credits_is_a_402_with_the_numbers(site):
    owner = sign_up(site)
    order = {"script": "x " * 300, "seconds": 120}
    site.store.add_credits(owner["id"], -45, "admin")
    r = site.post("/api/videos", json=order, headers={"X-CSRF-Token": owner["csrf"]})
    assert r.status_code == 402 and r.json()["need"] > r.json()["have"] == 5


def test_api_keys_order_videos_without_a_session(site):
    owner = sign_up(site)
    r = site.post("/api/keys", json={"name": "my script"}, headers={"X-CSRF-Token": owner["csrf"]})
    key = r.json()["key"]
    assert key.startswith(auth.KEY_PREFIX) and key not in json.dumps(site.get("/api/keys").json())
    api = TestClient(site.app_)
    h = {"Authorization": f"Bearer {key}"}
    r = api.post("/api/videos", json={"script": "Hello there.", "seconds": 20}, headers=h)
    assert r.status_code == 201, r.text
    assert api.get("/api/videos", headers=h).json()["videos"][0]["id"] == r.json()["video"]["id"]
    assert api.post("/api/keys", json={}, headers=h).status_code == 403  # keys are made on the page
    kid = site.get("/api/keys").json()["keys"][0]["id"]
    site.delete(f"/api/keys/{kid}", headers={"X-CSRF-Token": owner["csrf"]})
    assert api.get("/api/videos", headers=h).status_code == 401


def test_cancelling_a_waiting_video_gives_the_credits_back(site):
    owner = sign_up(site)
    h = {"X-CSRF-Token": owner["csrf"]}
    v = site.post("/api/videos", json={"script": "Hi.", "seconds": 20}, headers=h).json()["video"]
    r = site.post(f"/api/videos/{v['id']}/cancel", headers=h).json()
    assert r["video"]["status"] == "cancelled" and r["credits"] == 50


def test_checkout_goes_to_stripe_and_the_webhook_route_checks_the_signature(site):
    owner = sign_up(site)
    r = site.post("/api/billing/checkout", json={"pack": "starter"}, headers={"X-CSRF-Token": owner["csrf"]})
    assert r.json()["url"].startswith("https://checkout.stripe.com/")
    body, sig = signed(event("checkout.session.completed", {"id": "cs_test_1", "payment_status": "paid",
                                                            "amount_total": 500, "payment_intent": "pi_9"}))
    assert site.post("/api/stripe/webhook", content=body, headers={"Stripe-Signature": "t=1,v1=00"}).status_code == 400
    r = site.post("/api/stripe/webhook", content=body, headers={"Stripe-Signature": sig})
    assert r.json()["result"] == "credited"
    assert site.get("/api/me").json()["user"]["credits"] == 550


def test_admin_pages_are_for_admins_and_the_page_and_legal_pages_load(site):
    owner = sign_up(site)
    assert site.get("/api/admin/overview").json()["users"] == 1
    site.cookies.clear()
    sign_up(site, "member@example.com", setup=False)
    assert site.get("/api/admin/overview").status_code == 403
    page = site.get("/")
    assert page.status_code == 200 and "Agora" in page.text and "default-src 'self'" in page.headers["content-security-policy"]
    assert "Agora" in site.get("/terms").text and site.get("/static/brand/agora-mark.svg").status_code == 200
    assert site.get("/api/nothing").status_code == 404
    assert owner["id"]


def test_logins_are_rate_limited(site):
    sign_up(site)
    codes = [site.post("/api/auth/login", json={"email": "owner@agoracd.com", "password": "wrong password"}).status_code
             for _ in range(11)]
    assert codes[0] == 401 and codes[-1] == 429


def test_password_rules_and_hashes():
    stored = auth.hash_password("correct horse battery", n=2 ** 12)
    assert auth.check_password("correct horse battery", stored) and not auth.check_password("nope", stored)
    assert auth.password_problem("short") and auth.password_problem("password123")
    assert not auth.password_problem("a long sentence for a password")


def test_label_writes_ai_generated_metadata(tmp_path):
    import subprocess

    from ytclip.ffmpeg import ffmpeg_exe
    from ytclip.server.worker import label

    video = tmp_path / "v.mp4"
    subprocess.run([ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=1",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)], check=True)
    assert label(video, "Agora", log=lambda *_: None)
    probe = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", str(video)], capture_output=True, text=True).stderr
    assert "AI-generated with Agora" in probe
    assert not list(tmp_path.glob("*.label.*"))
    assert not label(tmp_path / "missing.mp4", "Agora", log=lambda *_: None)
