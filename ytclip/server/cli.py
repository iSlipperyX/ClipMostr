"""ytclip serve: run the web server, and look after it.

    ytclip serve                                   start it (settings: CLIPMONSTER_* or <data>/server.json)
    ytclip serve --host 0.0.0.0 --port 8080 --data /srv/agora --workers 2
    ytclip serve check                             what's set up and what's missing
    ytclip serve admin you@example.com             make an account an admin
    ytclip serve credits you@example.com 500       add credits to an account (negative takes away)
    ytclip serve sample "How lighthouses worked"   make one video now, without the web page (a test)
"""

from __future__ import annotations

import argparse
import os
import sys

from .config import ServerConfig


def main(argv: list[str]) -> int:
    if argv[:1] and argv[0] in ("check", "admin", "credits", "sample"):
        return tool(argv)
    p = argparse.ArgumentParser(prog="ytclip serve", description="Run the video web server.",
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--data", help="the data folder (default ./clipmonster-data, or CLIPMONSTER_DATA_DIR)")
    p.add_argument("--workers", type=int, help="videos made at once (default one per 4 CPU cores)")
    p.add_argument("--public-url", help="the address people use, e.g. https://agoracd.com")
    a = p.parse_args(argv)
    try:
        import uvicorn
    except ImportError:
        print("The web server needs its extras: pip install \"ytclip[server,creator,studio]\"", file=sys.stderr)
        return 2
    cfg = ServerConfig.load(a.data, host=a.host, port=a.port, workers=a.workers, public_url=a.public_url)
    from .app import create_app
    from .worker import point_home

    os.environ.update(point_home(cfg))
    app = create_app(cfg)
    print(f"{cfg.site_name} on http://{cfg.host}:{cfg.port}  (data: {cfg.data}, {cfg.worker_count()} at once)")
    uvicorn.run(app, host=cfg.host, port=cfg.port, proxy_headers=cfg.behind_proxy,
                forwarded_allow_ips="*" if cfg.behind_proxy else None, log_level="info")
    return 0


def tool(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="ytclip serve")
    p.add_argument("command", choices=["check", "admin", "credits", "sample"])
    p.add_argument("args", nargs="*")
    p.add_argument("--data")
    a = p.parse_args(argv)
    cfg = ServerConfig.load(a.data)
    from .store import Store

    store = Store(cfg.db_path)
    if a.command == "check":
        print(f"Data folder: {cfg.data}\nWorkers: {cfg.worker_count()}\nPayments: "
              f"{'on' if cfg.payments_on() else 'off'}\nAccounts: {store.count_users()}")
        for problem in cfg.problems():
            print(f"  ! {problem}")
        return 0
    if a.command in ("admin", "credits"):
        if not a.args:
            p.error("give the account's email")
        user = store.user_by_email(a.args[0])
        if not user:
            print(f"No account for {a.args[0]}.", file=sys.stderr)
            return 1
        if a.command == "admin":
            store.update_user(user["id"], role="admin", confirmed=1)
            print(f"{user['email']} is an admin.")
        else:
            n = int(a.args[1]) if len(a.args) > 1 else 0
            print(f"{user['email']} now has {store.add_credits(user['id'], n, 'admin', note='ytclip serve credits')} "
                  "credits.")
        return 0
    # sample: one video through the same worker the server uses
    from . import pricing
    from .orders import Order
    from .worker import point_home, run

    os.environ.update(point_home(cfg))
    prompt = " ".join(a.args) or "How lighthouses worked before electricity"
    user = store.user_by_email("sample@localhost") or store.add_user("sample@localhost", "!", "Sample", confirmed=True)
    order = Order(prompt=prompt, seconds=45).check(cfg)
    est = pricing.estimate(order, cfg)
    store.add_credits(user["id"], est.credits, "admin", note="sample")
    job = store.add_job(user["id"], order.to_json(), est.to_json(), est.credits, title=order.label())
    job = store.claim_next({})
    print(f"Making \"{prompt}\" (quoted {est.credits} credits, about {est.seconds:.0f} s)…")
    done = run(cfg, job["id"], store)
    print(f"{done['status']}: {done['error'] or (done['result'] or {}).get('file', '')}  cost {done['cost']}")
    return 0 if done["status"] == "done" else 1
