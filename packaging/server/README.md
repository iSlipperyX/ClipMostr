# Agora: running the video web server

Agora is ClipMonster's Studio as a website: people sign up at **agoracd.com**, buy credits with Stripe, describe a
video (an idea, a public article, or their own script), see its price, watch it being made, and download the MP4.
The same things work through an API with keys (`/api/docs` on a running server).

It's the code in `ytclip/server/`, started with `ytclip serve`. This folder has what runs it in production.

## What runs where, and what it costs

| Part | Runs on | Cost per one-minute video |
|---|---|---|
| Script (writing, fact lookup, fact check, order check) | Gemini Flash-Lite or Claude Haiku over their APIs | about $0.002–0.01 |
| Voice (Kokoro-82M, natural; Piper; eSpeak) | the server's **CPU** | free (about 15 s of CPU) |
| Footage | Pexels and Pixabay (free API keys), or drawn on the CPU | free |
| Captions, music, sound effects, the edit | the server's **CPU** (ffmpeg) | free |
| Rendering 1080×1920 | the server's **CPU** (x264) | about 1.6 s of 4 cores per second of video |
| AI pictures (optional) | a **GPU** running ComfyUI | GPU time, a few seconds a picture |

Measured on a 4-core cloud machine: a 40-second video with the Kokoro voice took **83 seconds** from order to
download. The server's time for it cost **$0.0007**, and with Gemini writing the script the total stays under **two
cents**. At the default prices (1 credit = 1 cent, ×4 markup, 10 credits minimum) that video sells for **10 credits
($0.10)**. The admin page shows real costs and revenue as they come in.

**No GPU is needed.** Everything above runs on the CPU, and stock footage looks better than most AI pictures for
faceless videos. Add a GPU later only if you want AI-drawn scenes.

### Hosting

| Setup | Good for | Monthly |
|---|---|---|
| **One VPS, 4 vCPU / 8 GB** (Hetzner CPX31 or similar) | launch: about 25 one-minute videos an hour, one at a time | about €16 |
| 8 vCPU / 16 GB, `CLIPMONSTER_WORKERS=2` | two videos at once | about €30 |
| Add a GPU box with ComfyUI (RunPod, Vast.ai, or your own PC over Tailscale) | AI pictures | GPU by the hour, or free on your PC |

Disk: a one-minute 1080p video with its files is about 40–60 MB, kept `keep_days` (30) days. 40 GB holds about
800 videos. The Kokoro voice model (300 MB) downloads on the first video.

## Going live on agoracd.com

1. **A server.** Any Linux VPS with Docker (`curl -fsSL https://get.docker.com | sh`).
2. **DNS.** At your domain registrar, add an `A` record for `agoracd.com` and one for `www` with the server's IP.
3. **Settings.** `cd packaging/server && cp .env.example .env`, then fill in:
   - `GEMINI_API_KEY` (aistudio.google.com) or `ANTHROPIC_API_KEY`: writes the scripts.
   - `PEXELS_API_KEY` and `PIXABAY_API_KEY` (both free): real footage.
   - Stripe: see below.
   - SMTP: for sign-up confirmations and password resets (Amazon SES, Postmark, Resend, Mailgun…).
   - `CLIPMONSTER_TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET_KEY` (Cloudflare, free): stops sign-up bots.
4. **Start it:** `docker compose up -d --build`. Caddy gets the HTTPS certificate by itself.
5. **Your admin account:** `docker compose logs agora | grep setup=` and open that link. Only someone with that link
   can make the first (admin) account; after that, sign-up is open to everyone.
6. **Check:** `docker compose exec agora ytclip serve check` lists anything still missing.

### Stripe

1. In the Stripe Dashboard, make a **restricted key** with *Checkout Sessions: Write* (Developers → API keys →
   Create restricted key). Put it in `STRIPE_SECRET_KEY`. Test with a test-mode key first.
2. Developers → Webhooks → Add endpoint: `https://agoracd.com/api/stripe/webhook`, with the events
   `checkout.session.completed`, `checkout.session.async_payment_succeeded`, `checkout.session.async_payment_failed`,
   `checkout.session.expired` and `charge.refunded`. Put its signing secret in `STRIPE_WEBHOOK_SECRET`.
3. Payment methods are chosen in the Dashboard (Settings → Payment methods); the code doesn't fix them.
4. Credits are added only when Stripe's webhook says the payment went through, never by the "thanks" page.
   A refund takes the matching share of the credits back.
5. Before taking real money: Stripe's go-live checklist, your business details in Stripe, and sales tax/VAT
   (Stripe Tax) if you need it. Packs and prices are `CLIPMONSTER_PACKS` (JSON) or `packs` in `server.json`.

## Running it without Docker

```
pip install -e ".[server,creator,studio]"
ytclip serve --data ./agora-data --port 8080 --public-url https://agoracd.com
```

Settings come from `CLIPMONSTER_*` environment variables or `<data>/server.json`; see `ytclip/server/config.py`.

## Looking after it

- `ytclip serve check` · `ytclip serve admin EMAIL` · `ytclip serve credits EMAIL 500`
- Back up the data volume's `server.db` (accounts, credits, payments). Videos can be made again.
- Logs: `docker compose logs -f agora`; each video's own log is in `/data/logs/<job>.log`.
- Spending: paid AI stops for everyone once `MONTHLY_AI_BUDGET_USD` is reached that month (the local AI
  isn't limited).

## What's checked before a video is made

Orders go through a word list at once and a short AI check before anything is made (`moderation.py`): no sexual
content, nothing involving minors, no impersonating real people, no harassment, hate, extremism, weapons or
self-harm instructions, no scams. A refused order gets its credits back. Articles are read only from public
pages (no addresses on private networks, `robots.txt` honoured, paywalls left alone) and retold in new words with
the source credited. Every video is AI-generated, and the page tells people to label it so when they post it.

## Logos

`packaging/server/brand/make_logos.py` draws the Agora mark, wordmark, favicons and social card into
`ytclip/server/web/static/brand/`.
