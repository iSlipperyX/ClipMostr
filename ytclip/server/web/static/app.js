/* ClipMonster Server web page. No framework and no build step: a hash router, a tiny element helper (every
   bit of text goes in as text, never as HTML), and the API. */
"use strict";

const S = { me: null, opts: null, csrf: "", streams: {} };
const $ = (sel, root = document) => root.querySelector(sel);
const main = () => $("#main");

/* ---------------------------------------------------------------- helpers */
function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "style") Object.assign(el.style, v);
    else if (k === "value") el.value = v;
    else if (v === true) el.setAttribute(k, "");
    else el.setAttribute(k, v);
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
function mount(...nodes) { const m = main(); m.replaceChildren(...nodes); m.focus({ preventScroll: true }); window.scrollTo(0, 0); }
function toast(text, bad = false) {
  const t = $("#toast"); t.textContent = text; t.className = "show" + (bad ? " bad" : "");
  clearTimeout(toast.timer); toast.timer = setTimeout(() => { t.className = ""; }, 4200);
}
const fmtSecs = (s) => { s = Math.round(s || 0); return s < 60 ? `${s} s` : `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`; };
const fmtWhen = (t) => t ? new Date(t * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "";
const fmtMoney = (cents, cur = "usd") => new Intl.NumberFormat([], { style: "currency", currency: cur.toUpperCase() }).format(cents / 100);
const plural = (n, w) => `${n.toLocaleString()} ${w}${n === 1 ? "" : "s"}`;

async function api(path, { method = "GET", body, quiet = false } = {}) {
  const headers = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET" && S.csrf) headers["X-CSRF-Token"] = S.csrf;
  let res;
  try {
    res = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body), credentials: "same-origin" });
  } catch (e) {
    if (!quiet) toast("Couldn't reach the server. Check your connection.", true);
    throw e;
  }
  let data = {};
  try { data = await res.json(); } catch (_) { /* empty */ }
  if (!res.ok) {
    const err = new Error(data.error || `The server answered ${res.status}.`);
    err.status = res.status; err.data = data;
    if (res.status === 401 && S.me) { S.me = null; renderTop(); }
    throw err;
  }
  return data;
}

function setMe(user) {
  S.me = user; S.csrf = user ? user.csrf || S.csrf : "";
  renderTop();
}

/* ---------------------------------------------------------------- frame */
function renderTop() {
  const nav = $("#nav"), box = $("#account-box");
  const here = location.hash.split("?")[0] || "#/";
  const link = (href, text) => h("a", { href, class: here === href || (href !== "#/" && here.startsWith(href)) ? "on" : "" }, text);
  if (S.me) {
    nav.replaceChildren(link("#/create", "New video"), link("#/videos", "My videos"), link("#/credits", "Credits"),
      link("#/account", "Account"), S.me.role === "admin" ? link("#/admin", "Admin") : "");
    box.replaceChildren(h("a", { class: "credit-pill", href: "#/credits", title: "Your credits" }, h("span", { class: "dot" }),
      `${S.me.credits.toLocaleString()} credits`));
  } else {
    nav.replaceChildren(link("#/", "Home"), link("#/pricing", "Pricing"));
    box.replaceChildren(h("a", { class: "btn small", href: "#/signin" }, "Sign in"), " ",
      h("a", { class: "btn small primary", href: "#/signup" }, "Sign up"));
  }
}

const routes = [];
function route(pattern, fn, { auth = false, admin = false } = {}) { routes.push({ rx: new RegExp("^" + pattern + "$"), fn, auth, admin }); }

async function go() {
  for (const k of Object.keys(S.streams)) { S.streams[k].close(); delete S.streams[k]; }
  const [path, query] = (location.hash.slice(1) || "/").split("?");
  const params = new URLSearchParams(query || "");
  renderTop();
  for (const r of routes) {
    const m = path.match(r.rx);
    if (!m) continue;
    if (r.auth && !S.me) { location.hash = "#/signin?next=" + encodeURIComponent(location.hash); return; }
    if (r.admin && (!S.me || S.me.role !== "admin")) { location.hash = "#/"; return; }
    try { await r.fn(params, ...m.slice(1)); } catch (e) { mount(h("div", { class: "card" }, h("h2", {}, "Something went wrong"), h("p", { class: "muted" }, e.message))); }
    return;
  }
  location.hash = "#/";
}

async function refreshMe() {
  try { const d = await api("/api/me", { quiet: true }); setMe(d.user); } catch (_) { /* offline */ }
}

/* ---------------------------------------------------------------- home and pricing */
route("/", async () => {
  if (S.me) { location.hash = "#/create"; return; }
  const o = S.opts;
  mount(
    h("section", { class: "hero" },
      h("h1", {}, "Describe it. ", h("span", { class: "g" }, "Get a finished video.")),
      h("p", { class: "lead" }, "Type an idea, paste a public article or your own script. We write it, narrate it, find the footage, add captions and music, and hand you an MP4 ready for TikTok, Reels, Shorts or YouTube."),
      h("div", { class: "row" },
        h("a", { class: "btn primary", href: "#/signup" }, o.free_credits ? `Start free with ${o.free_credits} credits` : "Create an account"),
        h("a", { class: "btn", href: "#/pricing" }, "See pricing"))),
    h("div", { class: "steps" },
      ...[["Say what it's about", "One sentence, an article's address, or a script you wrote."],
        ["See the price first", "Every part's cost is shown before you start. You never pay more than quoted."],
        ["Watch it being made", "Script, voice, footage, captions and render, live."],
        ["Download or change it", "Ask for changes in plain words and it's made again."]]
        .map(([t, d], i) => h("div", { class: "card" }, h("b", {}, String(i + 1)), h("h3", {}, t), h("p", { class: "muted" }, d)))),
    pricingSection(),
  );
});

function pricingSection() {
  const o = S.opts;
  if (!o.packs.length) return h("div");
  const per = (p) => Math.round(p.credits / 18);
  return h("section", {},
    h("h2", {}, "Credits"),
    h("p", { class: "muted" }, `A one-minute short usually costs 10 to 20 credits: it depends on the length, the voice and the footage. You see the exact price before you make anything, and a video that fails costs nothing.`),
    h("div", { class: "packs" }, ...o.packs.map((p, i) => h("div", { class: "card pack" + (i === 1 ? " best" : "") },
      h("h3", {}, p.label), h("div", { class: "big" }, fmtMoney(Math.round(p.usd * 100))),
      h("p", { class: "muted" }, `${p.credits.toLocaleString()} credits · about ${per(p)} one-minute videos`),
      S.me ? h("button", { class: "btn primary", onclick: () => buy(p.id), disabled: !o.payments }, "Buy") :
        h("a", { class: "btn", href: "#/signup" }, "Sign up to buy")))),
    o.payments ? "" : h("p", { class: "faint" }, "Card payments aren't switched on for this server yet."));
}
route("/pricing", async () => mount(h("div", { class: "stack" }, pricingSection())));

/* ---------------------------------------------------------------- sign in, sign up */
function authPage(title, sub, fields, submitText, onsubmit, foot) {
  const err = h("div", { class: "error" });
  const btn = h("button", { class: "btn primary big", type: "submit" }, submitText);
  const form = h("form", { class: "stack", onsubmit: async (e) => {
    e.preventDefault(); err.textContent = ""; btn.disabled = true;
    try { await onsubmit(new FormData(form)); } catch (x) { err.textContent = x.message; } finally { btn.disabled = false; }
  } }, ...fields, err, btn);
  mount(h("div", { class: "auth card" }, h("h1", {}, title), sub ? h("p", { class: "muted" }, sub) : "", form, foot || ""));
}
const field = (label, name, type = "text", extra = {}) => h("label", { class: "field" }, h("span", {}, label), h("input", { name, type, required: true, ...extra }));

route("/signin", async (params) => authPage("Welcome back", "", [
  field("Email", "email", "email", { autocomplete: "email" }),
  field("Password", "password", "password", { autocomplete: "current-password" }),
], "Sign in", async (f) => {
  const d = await api("/api/auth/login", { method: "POST", body: { email: f.get("email"), password: f.get("password") } });
  setMe(d.user); location.hash = params.get("next") || "#/create";
}, h("p", { class: "faint" }, h("a", { href: "#/forgot" }, "Forgot your password?"), " · ", h("a", { href: "#/signup" }, "Make an account"))));

route("/signup", async (params) => {
  const o = S.opts;
  const setup = params.get("setup") || "";
  const ts = h("div", { class: "cf-turnstile", "data-sitekey": o.turnstile_site_key });
  if (o.turnstile_site_key && !setup && !document.querySelector("script[data-ts]")) {
    document.head.append(h("script", { src: "https://challenges.cloudflare.com/turnstile/v0/api.js", async: true, defer: true, "data-ts": "1" }));
  }
  const needInvite = o.signup === "invite" && !setup;
  authPage(setup ? "Set up your server" : "Make your account",
    setup ? "This first account is the admin." : (o.free_credits ? `Confirm your email and get ${o.free_credits} free credits.` : ""), [
      field("Your name", "name", "text", { required: false, autocomplete: "name", maxlength: 80 }),
      field("Email", "email", "email", { autocomplete: "email" }),
      field("Password (10 characters or more)", "password", "password", { autocomplete: "new-password", minlength: 10 }),
      needInvite ? field("Invite code", "invite") : "",
      o.turnstile_site_key && !setup ? ts : "",
      h("label", { class: "check" }, h("input", { type: "checkbox", name: "terms", required: true }),
        h("span", {}, "I agree to the ", h("a", { href: "/terms", target: "_blank" }, "Terms"), " and ", h("a", { href: "/privacy", target: "_blank" }, "Privacy policy"), ".")),
    ], o.signup === "closed" && !setup ? "Sign-up is closed" : "Create account", async (f) => {
      const tok = document.querySelector("[name='cf-turnstile-response']");
      const d = await api("/api/auth/signup", { method: "POST", body: {
        name: f.get("name") || "", email: f.get("email"), password: f.get("password"), invite: setup || f.get("invite") || "",
        accept_terms: !!f.get("terms"), turnstile: tok ? tok.value : "" } });
      setMe(d.user);
      toast(d.user.confirmed ? "Welcome! Your account is ready." : "Check your email for a link to confirm your address.");
      location.hash = "#/create";
    }, h("p", { class: "faint" }, "Have an account? ", h("a", { href: "#/signin" }, "Sign in")));
});

route("/forgot", async () => authPage("Reset your password", "We'll email you a link.", [field("Email", "email", "email")], "Send the link", async (f) => {
  await api("/api/auth/forgot", { method: "POST", body: { email: f.get("email") } });
  mount(h("div", { class: "auth card" }, h("h1", {}, "Check your email"), h("p", { class: "muted" }, "If there's an account with that address, a link is on its way. It works for 2 hours.")));
}));

route("/reset/([\\w-]+)", async (_, token) => authPage("Choose a new password", "", [field("New password", "password", "password", { minlength: 10, autocomplete: "new-password" })], "Save it", async (f) => {
  await api("/api/auth/reset", { method: "POST", body: { token, password: f.get("password") } });
  toast("Password changed. Sign in with it."); location.hash = "#/signin";
}));

route("/confirm/([\\w-]+)", async (_, token) => {
  mount(h("div", { class: "auth card" }, h("div", { class: "spinner" })));
  try {
    const d = await api("/api/auth/confirm", { method: "POST", body: { token } });
    await refreshMe();
    mount(h("div", { class: "auth card" }, h("h1", {}, "Email confirmed"),
      h("p", { class: "muted" }, d.free_credits ? `${d.free_credits} free credits were added. Make your first video!` : "You can make videos now."),
      h("a", { class: "btn primary big", href: S.me ? "#/create" : "#/signin" }, S.me ? "Make a video" : "Sign in")));
  } catch (e) {
    mount(h("div", { class: "auth card" }, h("h1", {}, "That link didn't work"), h("p", { class: "muted" }, e.message)));
  }
});

/* ---------------------------------------------------------------- the order form */
const CAPTION_WORDS = { pop: "Pop", karaoke: "Karaoke", bounce: "Bounce", plain: "Plain", off: "None" };
const PICTURE_WORDS = { stock: ["Stock footage", "real video clips"], texture: ["Drawn", "abstract, free"], comfyui: ["AI pictures", "ComfyUI"], sdxl_turbo: ["AI pictures", "SDXL Turbo"], flux_schnell: ["AI pictures", "FLUX"], local_broll: ["Server's B-roll", ""], auto: ["Best available", ""] };
const ENGINE_WORDS = { auto: "Best free voice", kokoro: "Kokoro (natural)", piper: "Piper (fast)", espeak: "eSpeak (robotic)", elevenlabs: "ElevenLabs (premium)" };

route("/create", async (params) => {
  const o = S.opts;
  const st = { source: "prompt", format: "short", seconds: 60, voice: o.voices[0].id, tts: o.engines[0], pictures: o.default_pictures, captions: "pop", style: "", review: false };
  const prefill = params.get("prompt");
  const err = h("div", { class: "error" });
  const prompt = h("textarea", { placeholder: "e.g. How lighthouses worked before electricity", maxlength: 1500, rows: 3, value: prefill || "" });
  const url = h("input", { type: "url", placeholder: "https://… a public article to retell in new words" });
  const script = h("textarea", { placeholder: "Your narration. Leave a blank line between scenes.", rows: 9 });
  const title = h("input", { type: "text", maxlength: 100, placeholder: "Leave empty and the AI names it" });
  const sources = { prompt: h("div", {}, prompt, h("p", { class: "faint" }, "Facts are looked up online first (news, Wikipedia) and checked before it's written.")),
    url: h("div", {}, url, h("p", { class: "faint" }, "Only public pages. The script retells the article in new words and credits it.")),
    script: h("div", {}, script, h("p", { class: "faint" }, "Read as written. Each paragraph becomes a scene.")) };
  const sourceBox = h("div", {}, sources.prompt);
  const seg = (items, key, after) => {
    const box = h("div", { class: "seg", role: "tablist" });
    const draw = () => box.replaceChildren(...items.map(([v, label]) => h("button", { type: "button", class: st[key] === v ? "on" : "", onclick: () => { st[key] = v; draw(); after && after(); quoteSoon(); } }, label)));
    draw(); return box;
  };
  const chips = (items, key, extra) => {
    const box = h("div", { class: "chips" });
    const draw = () => box.replaceChildren(...items.map(([v, label, small]) => h("button", { type: "button", class: "chip" + (st[key] === v ? " on" : ""), onclick: () => { st[key] = v; draw(); extra && extra(); quoteSoon(); } }, label, small ? h("small", {}, small) : "")));
    draw(); return box;
  };
  const srcItems = [["prompt", "An idea"]].concat(o.urls ? [["url", "An article"]] : []).concat([["script", "My script"]]);
  const lenOut = h("b", {}, "60 s");
  const len = h("input", { type: "range", min: 15, max: 90, step: 5, value: 60, oninput: () => { st.seconds = +len.value; lenOut.textContent = fmtSecs(st.seconds); quoteSoon(); } });
  const setFormat = () => {
    const long = st.format === "long";
    len.min = long ? 60 : 15; len.max = long ? o.max_seconds : Math.min(90, o.max_seconds); len.step = long ? 15 : 5;
    st.seconds = long ? Math.min(300, o.max_seconds) : 60; len.value = st.seconds; lenOut.textContent = fmtSecs(st.seconds);
  };
  const voiceHint = h("div", { class: "hint" }, o.voices[0].for);
  const voiceSel = h("select", { onchange: () => { st.voice = voiceSel.value; voiceHint.textContent = (o.voices.find((v) => v.id === st.voice) || {}).for || ""; quoteSoon(); } }, ...o.voices.map((v) => h("option", { value: v.id }, v.label)));
  const engineSel = h("select", { onchange: () => { st.tts = engineSel.value; quoteSoon(); } }, ...o.engines.map((e) => h("option", { value: e }, ENGINE_WORDS[e] || e)));
  const styleSel = h("select", { onchange: () => { st.style = styleSel.value; quoteSoon(); } }, h("option", { value: "" }, "Picked for the topic"), ...o.styles.map((s) => h("option", { value: s.id }, s.label)));
  const review = h("input", { type: "checkbox", onchange: () => { st.review = review.checked; quoteSoon(); } });

  // the quote
  const price = h("div", { class: "price" }, "–");
  const lines = h("table", { class: "lines" });
  const when = h("p", { class: "faint" });
  const have = h("p", { class: "muted" });
  const make = h("button", { class: "btn primary big", type: "button", onclick: () => submit() }, "Make my video");
  const order = () => {
    const b = { format: st.format, seconds: st.seconds, voice: st.voice, tts: st.tts, pictures: st.pictures, captions: st.captions, style: st.style, title: title.value, review_script: st.review };
    if (st.source === "prompt") b.prompt = prompt.value; else if (st.source === "url") b.url = url.value; else b.script = script.value;
    return b;
  };
  let timer = null, seq = 0, last = null;
  const quoteSoon = () => { clearTimeout(timer); timer = setTimeout(quoteNow, 350); };
  async function quoteNow() {
    const b = order(); const mine = ++seq;
    if (!(b.prompt || b.url || b.script || "").trim()) { price.replaceChildren("–"); lines.replaceChildren(); when.textContent = "Say what the video is about to see its price."; err.textContent = ""; last = null; return; }
    try {
      const q = await api("/api/estimate", { method: "POST", body: b, quiet: true });
      if (mine !== seq) return;
      last = q; err.textContent = "";
      price.replaceChildren(String(q.credits), h("small", {}, " credits"));
      lines.replaceChildren(...q.lines.map((l) => h("tr", {}, h("td", {}, h("span", { class: "what" }, l.what), h("span", { class: "why" }, l.note)), h("td", {}, l.usd > 0 ? `$${l.usd < 0.01 ? l.usd.toFixed(4) : l.usd.toFixed(3)}` : "free"))));
      when.textContent = q.reused === "video" ? "This exact video was made recently: it's ready at once." : `Ready in about ${fmtSecs(q.seconds)} once it starts. You never pay more than this; if it costs less, the difference comes back.`;
      if (q.have !== null && q.have !== undefined) {
        have.textContent = q.have >= q.credits ? `You have ${q.have.toLocaleString()} credits.` : `You have ${q.have.toLocaleString()} credits: buy more to make this.`;
      }
      make.textContent = st.review ? "Write the script first" : "Make my video";
    } catch (e) { if (mine === seq) { err.textContent = e.message; price.replaceChildren("–"); lines.replaceChildren(); last = null; } }
  }
  async function submit() {
    err.textContent = "";
    if (!S.me) { location.hash = "#/signup"; return; }
    if (!S.me.confirmed && o.confirm_email) { err.textContent = "Confirm your email address first: check your inbox for the link."; return; }
    if (last && S.me.credits < last.credits) { location.hash = "#/credits?need=" + last.credits; return; }
    make.disabled = true;
    try {
      const d = await api("/api/videos", { method: "POST", body: order() });
      S.me.credits = d.credits; renderTop();
      location.hash = "#/videos/" + d.video.id;
    } catch (e) {
      err.textContent = e.message;
      if (e.status === 402) setTimeout(() => { location.hash = "#/credits?need=" + (e.data.need || ""); }, 1200);
    } finally { make.disabled = false; }
  }
  [prompt, url, script, title].forEach((el) => el.addEventListener("input", quoteSoon));

  const confirmNote = S.me && !S.me.confirmed && o.confirm_email ? h("div", { class: "note warn" }, "Confirm your email to start making videos. ",
    h("button", { class: "btn small", type: "button", onclick: async () => { try { await api("/api/auth/resend", { method: "POST" }); toast("Sent. Check your inbox."); } catch (e) { toast(e.message, true); } } }, "Send the link again")) : "";
  const picItems = o.pictures.map((p) => [p, ...(PICTURE_WORDS[p] || [p, ""])]);
  mount(h("div", { class: "grid2" },
    h("div", { class: "stack" },
      h("div", {}, h("h1", {}, "New video"), h("p", { class: "muted" }, "Every choice below changes the price on the right as you go.")),
      confirmNote,
      h("div", { class: "card stack" },
        h("div", { class: "row" }, h("span", { class: "label grow" }, "Make it from"), seg(srcItems, "source", () => { sourceBox.replaceChildren(sources[st.source]); })),
        sourceBox,
        h("label", { class: "field" }, h("span", {}, "Title (optional)"), title)),
      h("div", { class: "card stack" },
        h("div", { class: "row" }, h("span", { class: "label grow" }, "Shape"), seg(o.formats.map((f) => [f, f === "short" ? "Short · 9:16" : "Long · 16:9"]), "format", setFormat)),
        h("div", {}, h("div", { class: "row" }, h("span", { class: "label grow" }, "Length"), lenOut), len)),
      h("div", { class: "card stack" },
        h("div", { class: "cols" },
          h("label", { class: "field" }, h("span", {}, "Narrator"), voiceSel, voiceHint),
          h("label", { class: "field" }, h("span", {}, "Voice engine"), engineSel)),
        h("div", {}, h("span", { class: "label" }, "Pictures"), chips(picItems, "pictures")),
        !o.stock && o.pictures.includes("stock") ? h("p", { class: "faint" }, "Stock footage isn't connected on this server yet, so drawn pictures are used.") : "",
        h("div", {}, h("span", { class: "label" }, "Captions"), chips(o.captions.map((c) => [c, CAPTION_WORDS[c] || c]), "captions")),
        h("label", { class: "field" }, h("span", {}, "Look"), styleSel)),
      h("label", { class: "check card" }, review, h("span", {}, h("b", {}, "Let me read the script first. "), h("span", { class: "muted" }, "Only the writing is charged now; edit any scene, then make the video.")))),
    h("aside", { class: "quote card" },
      h("div", { class: "faint" }, "Price"), price, lines, when, have, err, make,
      h("p", { class: "faint" }, "Failed or cancelled videos cost nothing."))));
  if (prefill) quoteSoon(); else quoteNow();
}, { auth: false });

/* ---------------------------------------------------------------- the videos */
function statusBadge(v) {
  const words = { queued: v.position ? `Waiting · #${v.position}` : "Waiting", running: `${Math.round(v.progress * 100)}%`, done: v.kind === "script" ? "Script ready" : "Ready", failed: "Failed", cancelled: "Cancelled" };
  return h("span", { class: "badge " + v.status }, words[v.status] || v.status);
}
function videoCard(v) {
  const wide = v.width && v.height && v.width > v.height;
  const script = v.kind === "script";
  const th = h("div", { class: "thumb" + (wide ? " wide" : "") + (script ? " script" : "") }, statusBadge(v));
  if (v.thumbnail_url) th.style.backgroundImage = `url("${v.thumbnail_url}")`;
  else if (v.status === "running" || v.status === "queued") th.append(h("div", { class: "spinner" }));
  else th.append(h("div", { class: "doc" }, h("b", {}, script ? "¶" : "×"), script ? "SCRIPT TO REVIEW" : v.status.toUpperCase()));
  if (v.duration) th.append(h("span", { class: "len" }, fmtSecs(v.duration)));
  return h("a", { class: "vcard", href: "#/videos/" + v.id }, th,
    h("div", { class: "meta" }, h("div", { class: "t" }, v.title || "Untitled"),
      v.status === "running" ? h("div", { class: "bar" }, h("i", { style: { width: `${Math.round(v.progress * 100)}%` } })) : "",
      h("div", { class: "faint" }, fmtWhen(v.created), " · ", plural(v.credits || 0, "credit"))));
}

route("/videos", async () => {
  const d = await api("/api/videos?limit=60");
  const grid = h("div", { class: "vgrid" }, ...d.videos.map(videoCard));
  mount(h("div", { class: "row" }, h("h1", { class: "grow" }, "My videos"), h("a", { class: "btn primary", href: "#/create" }, "New video")),
    d.videos.length ? grid : h("div", { class: "card" }, h("h3", {}, "No videos yet"), h("p", { class: "muted" }, "Your videos appear here as they're made."), h("a", { class: "btn primary", href: "#/create" }, "Make your first video")),
    h("p", { class: "faint" }, `Videos are kept for ${S.opts.keep_days} days. Download the ones you want to keep.`));
  if (d.videos.some((v) => v.status === "queued" || v.status === "running")) {
    const t = setInterval(async () => {
      if (!location.hash.startsWith("#/videos") || location.hash.length > 9) { clearInterval(t); return; }
      try { const n = await api("/api/videos?limit=60", { quiet: true }); grid.replaceChildren(...n.videos.map(videoCard)); if (!n.videos.some((v) => v.status === "queued" || v.status === "running")) { clearInterval(t); refreshMe(); } } catch (_) { clearInterval(t); }
    }, 3000);
  }
}, { auth: true });

const STEPS = [["script", "Writing the script"], ["voice", "Recording the voice"], ["visuals", "Finding the footage"], ["timeline", "Laying out the edit"], ["render", "Rendering"], ["check", "Checking it"], ["deliver", "Saving it"]];

route("/videos/([\\w]+)", async (_, id) => {
  const d = await api("/api/videos/" + id);
  drawVideo(d.video);
  if (d.video.status === "queued" || d.video.status === "running") {
    const es = new EventSource(`/api/videos/${id}/events`);
    S.streams[id] = es;
    es.onmessage = (ev) => {
      const v = JSON.parse(ev.data);
      if (!location.hash.startsWith("#/videos/" + id)) { es.close(); return; }
      if (v.status === "queued" || v.status === "running") updateProgress(v); else { es.close(); delete S.streams[id]; drawVideo(v); refreshMe(); }
    };
    es.onerror = () => { /* the browser reconnects by itself */ };
  }
}, { auth: true });

function updateProgress(v) {
  const bar = $("#pbar"), stage = $("#pstage"), list = $("#psteps"), log = $("#plog");
  if (!bar) { drawVideo(v); return; }
  bar.style.width = `${Math.max(2, Math.round(v.progress * 100))}%`;
  stage.textContent = v.status === "queued" ? (v.position > 1 ? `Waiting its turn: ${v.position - 1} ahead of it` : "Starting in a moment…") : v.stage;
  const at = STEPS.findIndex(([k]) => k === v.step);
  [...list.children].forEach((li, i) => { li.className = at < 0 ? "" : i < at ? "past" : i === at ? "now" : ""; });
  if (log && v.log) { log.textContent = v.log.join("\n"); log.scrollTop = log.scrollHeight; }
}

function drawVideo(v) {
  const head = h("div", { class: "row" }, h("a", { href: "#/videos", class: "faint" }, "← My videos"));
  const titleRow = h("div", { class: "row" }, h("h1", { class: "grow" }, v.title || "Untitled"), statusBadge(v));
  if (v.status === "queued" || v.status === "running") {
    const steps = v.kind === "script" ? STEPS.slice(0, 1) : STEPS;
    const node = h("div", { class: "card stack" },
      h("div", { class: "row" }, h("div", { class: "spinner" }), h("div", { class: "grow" }, h("div", { id: "pstage" }, ""), h("div", { class: "faint" }, `Quoted ${plural(v.charged, "credit")} · about ${fmtSecs(v.estimate.seconds)} once started`))),
      h("div", { class: "bar" }, h("i", { id: "pbar" })),
      h("ul", { class: "steps-list", id: "psteps" }, ...steps.map(([, t]) => h("li", {}, t))),
      h("details", {}, h("summary", { class: "faint" }, "What it's doing"), h("div", { class: "log", id: "plog" })),
      h("div", { class: "row" }, h("button", { class: "btn danger", onclick: async () => { try { await api(`/api/videos/${v.id}/cancel`, { method: "POST" }); toast("Cancelled. Your credits are back."); refreshMe(); go(); } catch (e) { toast(e.message, true); } } }, "Cancel")));
    mount(head, titleRow, node); updateProgress(v); return;
  }
  if (v.status === "failed" || v.status === "cancelled") {
    mount(head, titleRow, h("div", { class: "card stack" },
      h("p", {}, v.error || (v.status === "cancelled" ? "You cancelled this video. Nothing was charged." : "This video couldn't be made.")),
      h("p", { class: "faint" }, "Your credits were given back."),
      v.log && v.log.length ? h("details", {}, h("summary", { class: "faint" }, "What happened"), h("div", { class: "log" }, v.log.join("\n"))) : "",
      h("div", { class: "row" }, h("a", { class: "btn primary", href: "#/create" }, "Try again"), deleteBtn(v))));
    return;
  }
  if (v.kind === "script") { drawScript(v, head, titleRow); return; }
  const wide = v.width && v.height && v.width > v.height;
  const player = h("video", { class: "player", controls: true, playsinline: true, preload: "metadata", src: v.video_url, poster: v.thumbnail_url || null });
  const sb = v.storyboard || {};
  const critique = h("textarea", { rows: 3, maxlength: 1000, placeholder: "e.g. Make the opening punchier, say more about the keeper, and end on the storm." });
  const remakeErr = h("div", { class: "error" });
  mount(head, titleRow, h("div", { class: "player-wrap" + (wide ? " wide" : "") }, player,
    h("div", { class: "stack" },
      h("div", { class: "row" }, h("a", { class: "btn primary", href: v.download_url }, "Download MP4"),
        h("button", { class: "btn", onclick: () => { navigator.clipboard.writeText(location.origin + v.download_url).then(() => toast("Download link copied (it works for 24 hours).")); } }, "Copy link"),
        deleteBtn(v)),
      h("div", { class: "card stack" },
        h("div", { class: "faint" }, `${fmtSecs(v.duration)} · ${v.width}×${v.height} · ${(v.size_bytes / 1e6).toFixed(1)} MB · ${plural(v.credits, "credit")}${v.reused ? " · reused" : ""}`),
        v.caption ? h("div", {}, h("span", { class: "label" }, "Caption"), h("p", {}, v.caption)) : "",
        v.hashtags && v.hashtags.length ? h("div", { class: "tags" }, ...v.hashtags.map((t) => h("span", {}, "#" + t))) : "",
        (v.warnings || []).length ? h("div", { class: "note warn" }, ...v.warnings.map((w) => h("div", {}, w))) : "",
        h("p", { class: "faint" }, "Label it as AI-generated when you post it (TikTok, YouTube and Instagram ask for this).")),
      h("div", { class: "card stack" },
        h("h3", {}, "Change something"), h("p", { class: "muted" }, "Say what to change. It's made again from this script with your changes; the price is shown before it starts."),
        critique, remakeErr,
        h("button", { class: "btn", onclick: async () => {
          remakeErr.textContent = "";
          try { const d = await api(`/api/videos/${v.id}/remake`, { method: "POST", body: { critique: critique.value } }); S.me.credits = d.credits; renderTop(); location.hash = "#/videos/" + d.video.id; } catch (e) { remakeErr.textContent = e.message; }
        } }, "Make it again with these changes")),
      sb.scenes ? h("details", { class: "card" }, h("summary", {}, h("b", {}, "Script"), h("span", { class: "faint" }, ` · ${sb.scenes.length} scenes`)),
        ...sb.scenes.map((sc, i) => h("div", { class: "scene" }, h("div", { class: "n" }, String(i + 1)), h("div", {}, h("div", {}, sc.speech_text), h("div", { class: "faint" }, sc.stock_query || sc.visual_prompt))))) : "",
      (v.sources || []).length || (v.stock_credits || []).length ? h("details", { class: "card" }, h("summary", {}, h("b", {}, "Sources and credits")),
        ...(v.sources || []).map((s) => h("div", { class: "faint" }, typeof s === "string" ? s : `${s.title || ""} ${s.url ? "· " + s.url : ""}`)),
        ...(v.stock_credits || []).map((c) => h("div", { class: "faint" }, c))) : "")));
}

function deleteBtn(v) {
  return h("button", { class: "btn danger", onclick: async () => {
    if (!confirm("Delete this video? It can't be brought back.")) return;
    try { await api(`/api/videos/${v.id}`, { method: "DELETE" }); toast("Deleted."); location.hash = "#/videos"; } catch (e) { toast(e.message, true); }
  } }, "Delete");
}

function drawScript(v, head, titleRow) {
  const sb = JSON.parse(JSON.stringify(v.storyboard || { scenes: [] }));
  const title = h("input", { type: "text", value: sb.title || "", maxlength: 100 });
  const scenesBox = h("div");
  const drawScenes = () => scenesBox.replaceChildren(...sb.scenes.map((sc, i) => {
    const ta = h("textarea", { rows: 2, value: sc.speech_text, oninput: () => { sc.speech_text = ta.value; } });
    return h("div", { class: "scene" }, h("div", { class: "n" }, String(i + 1)), h("div", { class: "stack" }, ta,
      h("div", { class: "row" }, h("span", { class: "faint grow" }, "Footage: " + (sc.stock_query || sc.visual_prompt || "picked from the words")),
        h("button", { class: "btn small", type: "button", onclick: () => { sb.scenes.splice(i + 1, 0, { ...sc, speech_text: "" }); drawScenes(); } }, "+ scene"),
        sb.scenes.length > 1 ? h("button", { class: "btn small danger", type: "button", onclick: () => { sb.scenes.splice(i, 1); drawScenes(); } }, "Remove") : "")));
  }));
  drawScenes();
  const err = h("div", { class: "error" });
  mount(head, titleRow, h("div", { class: "grid2" },
    h("div", { class: "card stack" }, h("p", { class: "muted" }, "Here's the script. Change any line, add or remove scenes, then make the video. The writing is already paid for."),
      h("label", { class: "field" }, h("span", {}, "Title"), title), scenesBox),
    h("aside", { class: "quote card stack" }, h("h3", {}, "Make the video"),
      h("p", { class: "muted" }, `${sb.scenes.length} scenes · about ${fmtSecs((v.order || {}).seconds)} · same voice, captions and pictures you chose.`),
      err,
      h("button", { class: "btn primary big", onclick: async () => {
        err.textContent = ""; sb.title = title.value;
        sb.scenes = sb.scenes.filter((s) => (s.speech_text || "").trim());
        try { const d = await api(`/api/videos/${v.id}/make`, { method: "POST", body: { storyboard: sb } }); S.me.credits = d.credits; renderTop(); location.hash = "#/videos/" + d.video.id; } catch (e) { err.textContent = e.message; }
      } }, "Make the video"), deleteBtn(v))));
}

/* ---------------------------------------------------------------- credits */
async function buy(pack) {
  try { const d = await api("/api/billing/checkout", { method: "POST", body: { pack } }); location.href = d.url; } catch (e) { toast(e.message, true); }
}
route("/credits", async (params) => {
  await refreshMe();
  const [led, pay] = await Promise.all([api("/api/me/ledger"), api("/api/billing/payments")]);
  const reasons = { order: "Video", refund: "Given back", purchase: "Bought", free: "Welcome credits", admin: "Adjusted", invite: "Invite" };
  const banner = params.get("paid") ? h("div", { class: "note" }, "Thanks! Your payment went through. Credits appear here as soon as Stripe confirms it (usually a few seconds).")
    : params.get("cancelled") ? h("div", { class: "note warn" }, "The payment was cancelled. Nothing was charged.")
    : params.get("need") ? h("div", { class: "note warn" }, `That video needs ${params.get("need")} credits. Pick a pack below.`) : "";
  mount(h("div", { class: "stack" },
    h("h1", {}, "Credits"), banner,
    h("div", { class: "stats" }, h("div", { class: "card stat" }, h("div", { class: "v" }, S.me.credits.toLocaleString()), h("div", { class: "k" }, "credits now"))),
    pricingSection(),
    h("div", { class: "card" }, h("h2", {}, "History"),
      led.entries.length ? h("table", { class: "list" }, h("thead", {}, h("tr", {}, h("th", {}, "When"), h("th", {}, "What"), h("th", {}, ""), h("th", { class: "num" }, "Credits"), h("th", { class: "num" }, "Balance"))),
        h("tbody", {}, ...led.entries.map((e) => h("tr", {}, h("td", {}, fmtWhen(e.created)), h("td", {}, reasons[e.reason] || e.reason), h("td", { class: "faint" }, e.job_id ? h("a", { href: "#/videos/" + e.job_id }, e.note || "video") : e.note),
          h("td", { class: "num " + (e.delta > 0 ? "plus" : "minus") }, (e.delta > 0 ? "+" : "") + e.delta), h("td", { class: "num" }, e.balance))))) : h("p", { class: "muted" }, "Nothing yet.")),
    pay.payments.length ? h("div", { class: "card" }, h("h2", {}, "Payments"), h("table", { class: "list" }, h("tbody", {}, ...pay.payments.map((p) => h("tr", {}, h("td", {}, fmtWhen(p.created)), h("td", {}, `${p.credits.toLocaleString()} credits`), h("td", {}, fmtMoney(p.amount, p.currency)), h("td", {}, p.status)))))) : ""));
  if (params.get("paid")) {
    let n = 0; const before = S.me.credits;
    const t = setInterval(async () => { n++; await refreshMe(); if (S.me.credits !== before || n > 15) { clearInterval(t); if (S.me.credits !== before) go(); } }, 2000);
  }
}, { auth: true });

/* ---------------------------------------------------------------- account */
route("/account", async () => {
  const keys = await api("/api/keys");
  const keyName = h("input", { type: "text", placeholder: "What it's for (e.g. my script)", maxlength: 60 });
  const newKey = h("div");
  const keyList = h("tbody");
  const drawKeys = (list) => keyList.replaceChildren(...list.map((k) => h("tr", {}, h("td", {}, k.name), h("td", { class: "mono" }, k.prefix + "…"), h("td", { class: "faint" }, k.last_used ? "used " + fmtWhen(k.last_used) : "never used"),
    h("td", { class: "num" }, h("button", { class: "btn small danger", onclick: async () => { if (!confirm("Delete this key? Anything using it stops working.")) return; await api(`/api/keys/${k.id}`, { method: "DELETE" }); drawKeys((await api("/api/keys")).keys); } }, "Delete")))));
  drawKeys(keys.keys);
  const cur = h("input", { type: "password", autocomplete: "current-password" }), nw = h("input", { type: "password", autocomplete: "new-password", minlength: 10 });
  const pwErr = h("div", { class: "error" });
  const origin = location.origin;
  mount(h("div", { class: "stack" }, h("h1", {}, "Account"),
    h("div", { class: "card stack" }, h("h2", {}, S.me.name || S.me.email), h("p", { class: "muted" }, S.me.email, " · member since ", fmtWhen(S.me.created)),
      h("button", { class: "btn", onclick: async () => { await api("/api/auth/logout", { method: "POST" }); setMe(null); location.hash = "#/"; } }, "Sign out")),
    h("div", { class: "card stack" }, h("h2", {}, "API keys"), h("p", { class: "muted" }, "Order videos from your own scripts or tools. A key acts as you and spends your credits: keep it secret."),
      h("div", { class: "row" }, h("div", { class: "grow" }, keyName), h("button", { class: "btn primary", onclick: async () => {
        try { const d = await api("/api/keys", { method: "POST", body: { name: keyName.value } }); newKey.replaceChildren(h("div", { class: "note" }, h("p", {}, "Your new key. Copy it now: it won't be shown again."), h("div", { class: "keybox" }, d.key))); drawKeys((await api("/api/keys")).keys); } catch (e) { toast(e.message, true); }
      } }, "Make a key")),
      newKey, h("table", { class: "list" }, keyList),
      h("pre", { class: "code" }, `# order a video\ncurl -X POST ${origin}/api/videos \\\n  -H "Authorization: Bearer cm_live_…" -H "Content-Type: application/json" \\\n  -d '{"prompt": "How lighthouses worked", "seconds": 60, "captions": "karaoke"}'\n\n# see how it's going (status, progress, download_url when done)\ncurl ${origin}/api/videos/<id> -H "Authorization: Bearer cm_live_…"`),
      h("p", {}, h("a", { href: "/api/docs", target: "_blank" }, "Every API address and field →"))),
    h("div", { class: "card stack" }, h("h2", {}, "Password"),
      h("div", { class: "cols" }, h("label", { class: "field" }, h("span", {}, "Current"), cur), h("label", { class: "field" }, h("span", {}, "New (10+ characters)"), nw)), pwErr,
      h("div", {}, h("button", { class: "btn", onclick: async () => { pwErr.textContent = ""; try { await api("/api/me/password", { method: "POST", body: { current: cur.value, password: nw.value } }); toast("Password changed. Sign in again."); setMe(null); location.hash = "#/signin"; } catch (e) { pwErr.textContent = e.message; } } }, "Change password"))),
    h("div", { class: "card stack" }, h("h2", {}, "Delete account"), h("p", { class: "muted" }, "Deletes your account, your videos and your API keys. Credits you haven't used are lost."),
      h("div", {}, h("button", { class: "btn danger", onclick: async () => {
        const pw = prompt("Type your password to delete your account for good:"); if (!pw) return;
        try { await api("/api/me", { method: "DELETE", body: { email: S.me.email, password: pw } }); setMe(null); toast("Your account was deleted."); location.hash = "#/"; } catch (e) { toast(e.message, true); }
      } }, "Delete my account")))));
}, { auth: true });

/* ---------------------------------------------------------------- admin */
route("/admin", async () => {
  const [ov, us, jb] = await Promise.all([api("/api/admin/overview"), api("/api/admin/users"), api("/api/admin/jobs")]);
  const stat = (v, k) => h("div", { class: "card stat" }, h("div", { class: "v" }, v), h("div", { class: "k" }, k));
  const m = ov.month;
  const invOut = h("div");
  mount(h("div", { class: "stack" }, h("h1", {}, "Admin"),
    ov.problems.length ? h("div", { class: "note warn" }, h("b", {}, "Set-up notes"), ...ov.problems.map((p) => h("div", {}, "• " + p))) : "",
    h("div", { class: "stats" },
      stat(fmtMoney(m.revenue_cents), "sold, 30 days"), stat("$" + m.cost_usd.toFixed(2), "cost to make, 30 days"),
      stat(String((m.jobs.done || 0)), "videos made, 30 days"), stat(String(ov.users), "accounts"),
      stat(`${ov.queue.running}/${ov.queue.workers}`, `making now · ${ov.queue.queued} waiting`),
      stat("$" + (ov.ai_month_usd || 0).toFixed(2), `AI this month (limit $${ov.ai_budget_usd})`),
      stat(ov.seconds_per_video_second ? ov.seconds_per_video_second + "×" : "–", "seconds to make a second of video")),
    h("div", { class: "card" }, h("h2", {}, "Accounts"), h("table", { class: "list" },
      h("thead", {}, h("tr", {}, h("th", {}, "Email"), h("th", {}, "Role"), h("th", { class: "num" }, "Credits"), h("th", {}, "Joined"), h("th", {}, ""))),
      h("tbody", {}, ...us.users.map((u) => h("tr", {}, h("td", {}, u.email, u.confirmed ? "" : h("span", { class: "faint" }, " (unconfirmed)"), u.disabled ? h("span", { class: "badge failed" }, "off") : ""),
        h("td", {}, u.role), h("td", { class: "num" }, u.credits), h("td", { class: "faint" }, fmtWhen(u.created)),
        h("td", { class: "num" }, h("button", { class: "btn small", onclick: async () => { const n = prompt(`Credits to add for ${u.email} (negative takes away):`, "100"); if (!n) return; try { await api(`/api/admin/users/${u.id}/credits`, { method: "POST", body: { delta: parseInt(n, 10), note: "admin" } }); go(); } catch (e) { toast(e.message, true); } } }, "Credits"), " ",
          h("button", { class: "btn small danger", onclick: async () => { try { await api(`/api/admin/users/${u.id}`, { method: "PATCH", body: { disabled: !u.disabled } }); go(); } catch (e) { toast(e.message, true); } } }, u.disabled ? "Turn on" : "Turn off"))))))),
    h("div", { class: "card stack" }, h("h2", {}, "Invites"), h("p", { class: "muted" }, "An invite code lets someone sign up when sign-up is invite-only, and can carry credits."),
      h("div", {}, h("button", { class: "btn", onclick: async () => { const c = prompt("Credits that come with it:", "50"); if (c === null) return; const d = await api("/api/admin/invites", { method: "POST", body: { credits: parseInt(c, 10) || 0, days: 14 } }); invOut.replaceChildren(h("div", { class: "keybox" }, d.code)); } }, "Make an invite code")), invOut),
    h("div", { class: "card" }, h("h2", {}, "Recent jobs"), h("table", { class: "list" },
      h("thead", {}, h("tr", {}, h("th", {}, "When"), h("th", {}, "Who"), h("th", {}, "What"), h("th", {}, "Status"), h("th", { class: "num" }, "Credits"), h("th", { class: "num" }, "Cost"))),
      h("tbody", {}, ...jb.jobs.slice(0, 80).map((j) => h("tr", {}, h("td", { class: "faint" }, fmtWhen(j.created)), h("td", {}, j.user), h("td", {}, j.title), h("td", {}, statusBadge(j)), h("td", { class: "num" }, j.credits), h("td", { class: "num" }, j.cost_usd != null ? "$" + Number(j.cost_usd).toFixed(4) : "")))))),
    h("details", { class: "card" }, h("summary", {}, h("b", {}, "Server settings")), h("pre", { class: "code" }, JSON.stringify(ov.config, null, 2)))));
}, { auth: true, admin: true });

/* ---------------------------------------------------------------- start */
function theme(next) {
  const saved = next || localStorage.getItem("theme") || (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
  document.documentElement.dataset.theme = saved; localStorage.setItem("theme", saved);
}
async function start() {
  theme();
  $("#theme").addEventListener("click", () => theme(document.documentElement.dataset.theme === "light" ? "dark" : "light"));
  S.opts = await api("/api/options");
  $("#foot-site").textContent = S.opts.site;
  document.title = `${S.opts.site}: AI videos, made to order`;
  await refreshMe();
  if (S.opts.needs_setup && !location.hash.includes("setup=")) {
    mount(h("div", { class: "auth card" }, h("h1", {}, "Almost there"), h("p", { class: "muted" }, "This server has no accounts yet. Its owner makes the first one with the link in the server's log.")));
    return;
  }
  window.addEventListener("hashchange", go);
  go();
}
start();
