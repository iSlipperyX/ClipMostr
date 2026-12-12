"""ClipMonster Server: the Studio as a web service people order videos from.

    ytclip serve                      # http://127.0.0.1:8080, data in ./clipmonster-data
    ytclip serve --host 0.0.0.0 --port 8080 --data /var/lib/clipmonster --workers 2

Someone signs up, buys credits (Stripe Checkout), types what the video is about (or pastes a public article's
address, or their own script), sees what it will cost before it starts, and watches it being made. The finished
video plays in the browser and downloads as an MP4. Everything the web page does is also an API, with keys.

The pieces:

    config.py      the server's settings, from environment variables (CLIPMONSTER_*) and an optional JSON file
    store.py       one SQLite database: people, sessions, API keys, jobs, the credit ledger, payments
    auth.py        passwords (scrypt), sessions, API keys, email confirmation and password reset tokens
    pricing.py     what a job will cost to make (AI tokens, voice, pictures, CPU time) and what it's charged
    moderation.py  what may be asked for: a word list and, when a cloud AI is set up, a short AI check
    scheduler.py   the queue: runs each job in its own process, a fair share per person, cancels, timeouts
    worker.py      one job: the Studio orchestrator with the server's settings, progress into the database
    billing.py     Stripe Checkout for credit packs, and its webhook (the only thing that adds bought credits)
    mailer.py      the emails (confirm your address, reset your password), over SMTP when it's set up
    app.py         the web API (FastAPI) and the web page (web/)
    cli.py         `ytclip serve` and its admin commands

Nothing here changes how the desktop app works: the server keeps its own settings, usage counts, models and
videos under its data folder.
"""
