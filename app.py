#!/usr/bin/env python3
"""
postplan — a local-first content calendar for posts you publish by hand.

The problem it solves: something else (an agent, a cron job, you at 2am) writes
post drafts, and a folder of markdown files is not a calendar. You want to open
one page, see what is lined up for each day and which platform it belongs to,
copy the text, and tick it off after posting.

No accounts, no OAuth, no publishing API, no JavaScript build step, no
dependencies outside the Python standard library. One SQLite file, one process.

    python3 app.py init
    python3 app.py add --date 2026-12-11 --platform x --text "hello"
    python3 app.py serve            # http://127.0.0.1:8777

MIT licensed. See README.md.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("POSTPLAN_DB", os.path.join(HERE, "postplan.db"))
MEDIA_DIR = os.environ.get("POSTPLAN_MEDIA", os.path.join(HERE, "media"))

PLATFORMS = ["x", "linkedin", "reddit", "mastodon", "bluesky", "blog", "email", "other"]
STATUSES = ["draft", "ready", "posted", "skipped"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  day        TEXT NOT NULL,              -- YYYY-MM-DD, the day it should go out
  platform   TEXT NOT NULL DEFAULT 'x',
  status     TEXT NOT NULL DEFAULT 'draft',
  body       TEXT NOT NULL,              -- the text you copy
  image      TEXT,                       -- optional absolute path to a PNG to attach
  reply_link TEXT,                       -- link to post in the first reply, if any
  notes      TEXT,
  fingerprint TEXT UNIQUE,               -- dedupe key, so an importer can re-run
  created_at TEXT NOT NULL,
  posted_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_posts_day ON posts(day);
"""


# ── storage ──────────────────────────────────────────────────────────────────
def connect() -> sqlite3.Connection:
    fresh = not os.path.exists(DB_PATH)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    # Older databases predate the image column; add it in place.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(posts)")}
    if "image" not in cols:
        conn.execute("ALTER TABLE posts ADD COLUMN image TEXT")
    if fresh:
        conn.commit()
    return conn


def fingerprint(day: str, platform: str, body: str) -> str:
    return hashlib.sha256(f"{day}|{platform}|{body.strip()}".encode()).hexdigest()[:32]


def normalise_day(value: str) -> str:
    if value in ("today", ""):
        return dt.date.today().isoformat()
    if value == "tomorrow":
        return (dt.date.today() + dt.timedelta(days=1)).isoformat()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return value
    raise SystemExit(f"not a date: {value!r} (want YYYY-MM-DD, today, tomorrow)")


def store_image(source: str) -> str:
    """Copy an image into the app's own media dir and return the stored name.

    The image is copied rather than referenced: a calendar that points at a path
    inside another project breaks when that project moves, and a service reading
    ~/Documents is blocked outright by macOS TCC (the server runs as launchd, not
    as the app that owns Documents).
    """
    os.makedirs(MEDIA_DIR, exist_ok=True)
    src = os.path.abspath(os.path.expanduser(source))
    if not os.path.isfile(src):
        raise SystemExit(f"no such image: {src}")
    name = os.path.basename(src)
    dest = os.path.join(MEDIA_DIR, name)
    if os.path.abspath(src) != os.path.abspath(dest):
        with open(src, "rb") as fh, open(dest, "wb") as out:
            out.write(fh.read())
    return name


def resolve_image(stored: str | None) -> str | None:
    """Stored name -> readable absolute path. Legacy rows hold absolute paths."""
    if not stored:
        return None
    if os.path.isabs(stored):            # pre-media-dir row: migrate it in place
        try:
            if not os.path.isfile(stored):
                return None
            return os.path.join(MEDIA_DIR, store_image(stored))
        except (SystemExit, OSError):
            # The service runs as launchd, which cannot read ~/Documents (TCC):
            # migrate such a row from the CLI, where the user's own permissions
            # apply, rather than crashing the request.
            return None
    path = os.path.join(MEDIA_DIR, stored)
    return path if os.path.isfile(path) else None


def add_post(conn, day, platform, body, reply_link=None, notes=None, status="draft", image=None) -> int:
    day = normalise_day(day)
    platform = platform.lower()
    if platform not in PLATFORMS:
        platform = "other"
    if status not in STATUSES:
        status = "draft"
    fp = fingerprint(day, platform, body)
    if image:
        image = store_image(image)
    cur = conn.execute(
        """INSERT OR IGNORE INTO posts (day, platform, status, body, image, reply_link, notes, fingerprint, created_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            day, platform, status, body.strip(), image, reply_link, notes, fp,
            dt.datetime.now().isoformat(timespec="seconds"),
        ),
    )
    conn.commit()
    return cur.lastrowid if cur.rowcount else 0


# ── markdown import ──────────────────────────────────────────────────────────
# Accepts the draft shape the appdex cron writes:
#   line 1..n  post text (blank line ends it)
#   Reply with: https://example.com/thing
# and the same with YAML front matter (day:, platform:, status:).
def import_markdown(conn, directory: str) -> tuple[int, int]:
    added = skipped = 0
    if not os.path.isdir(directory):
        return (0, 0)
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".md"):
            continue
        path = os.path.join(directory, name)
        raw = open(path, encoding="utf-8").read()
        day_from_name = re.match(r"(\d{4}-\d{2}-\d{2})", name)
        day = day_from_name.group(1) if day_from_name else dt.date.today().isoformat()
        platform, status, reply = "x", "draft", None
        if raw.startswith("---"):
            _, front, raw = raw.split("---", 2)
            for line in front.strip().splitlines():
                key, _, value = line.partition(":")
                key, value = key.strip().lower(), value.strip()
                if key == "day":
                    day = normalise_day(value)
                elif key in ("platform", "channel"):
                    platform = value.lower()
                elif key == "status":
                    status = value.lower()
        body_lines, reply = [], None
        for line in raw.strip().splitlines():
            if line.lower().startswith("reply with:") or line.lower().startswith("link:"):
                reply = line.split(":", 1)[1].strip()
                continue
            body_lines.append(line)
        body = "\n".join(body_lines).strip()
        if not body:
            continue
        new_id = add_post(conn, day, platform, body, reply, notes=f"imported from {name}", status=status)
        if new_id:
            added += 1
        else:
            skipped += 1
    return (added, skipped)


# ── HTTP ─────────────────────────────────────────────────────────────────────
PAGE = r"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>postplan</title>
<style>
  :root{
    --bg:#0f1114; --panel:#161a1f; --line:#262c34; --ink:#e7ecf2; --dim:#8b96a5;
    --x:#4b9fe1; --linkedin:#2f7ab8; --reddit:#e2703a; --mastodon:#7a63d6; --bluesky:#3b8ad9;
    --blog:#5c9a63; --email:#b08b3e; --other:#6b7482; --ok:#4ea36a; --warn:#c9a227; --gone:#5c6673;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,system-ui,sans-serif}
  header{display:flex;align-items:center;gap:16px;padding:14px 20px;border-bottom:1px solid var(--line);position:sticky;top:0;background:var(--bg);z-index:5}
  header h1{font-size:15px;margin:0;letter-spacing:.12em;text-transform:uppercase;color:var(--dim);font-weight:600}
  header .month{font-size:20px;font-weight:600;letter-spacing:-.01em;min-width:190px}
  button{font:inherit;color:var(--ink);background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:7px 12px;cursor:pointer}
  button:hover{border-color:#3a4351}
  button.primary{background:#1f6feb;border-color:#1f6feb;color:#fff}
  .ghost{background:transparent}
  .grid{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:1px;background:var(--line);border-top:1px solid var(--line)}
  .dow{background:var(--bg);padding:8px 10px;font-size:11px;letter-spacing:.1em;text-transform:uppercase;color:var(--dim)}
  .cell{background:var(--panel);min-height:118px;min-width:0;overflow:hidden;padding:8px;display:flex;flex-direction:column;gap:5px;cursor:pointer;position:relative}
  .cell:hover{background:#1a1f26}
  .cell.out{background:#12151a;color:var(--dim)}
  .cell.today{outline:2px solid #2f6fd0;outline-offset:-2px}
  .num{font-size:12px;color:var(--dim);font-variant-numeric:tabular-nums}
  .chip{display:flex;align-items:center;gap:6px;min-width:0;font-size:12px;padding:3px 6px;border-radius:5px;background:#20262e;border-left:3px solid var(--other);overflow:hidden}
  .chip .t{min-width:0;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
  .chip.posted{opacity:.45;text-decoration:line-through}
  .chip .p{font-size:10px;text-transform:uppercase;letter-spacing:.06em;color:var(--dim);flex:0 0 auto}
  .dot{width:7px;height:7px;border-radius:50%;flex:0 0 auto}
  dialog{border:1px solid var(--line);border-radius:14px;background:var(--panel);color:var(--ink);width:min(760px,94vw);padding:0}
  dialog::backdrop{background:#000a}
  .dlg-head{display:flex;align-items:center;justify-content:space-between;padding:16px 20px;border-bottom:1px solid var(--line)}
  .dlg-body{padding:16px 20px;max-height:70vh;overflow:auto;display:flex;flex-direction:column;gap:14px}
  .post{border:1px solid var(--line);border-radius:10px;padding:12px 14px;background:#12161b}
  .post .meta{display:flex;align-items:center;gap:10px;font-size:12px;color:var(--dim);margin-bottom:8px;flex-wrap:wrap}
  .post pre{margin:0;white-space:pre-wrap;word-break:break-word;font:inherit;font-size:14.5px}
  .post .row{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap}
  .post .row button{font-size:12.5px;padding:5px 10px}
  .reply{margin-top:8px;font-size:12.5px;color:var(--dim);word-break:break-all}
  .shot{margin-top:10px;display:flex;gap:12px;align-items:flex-start}
  .shot img{width:260px;height:auto;border-radius:8px;border:1px solid var(--line);display:block}
  .shot .side{display:flex;flex-direction:column;gap:6px;font-size:12px;color:var(--dim)}
  .pill{font-size:11px;padding:2px 8px;border-radius:99px;border:1px solid var(--line);text-transform:uppercase;letter-spacing:.06em}
  .pill.draft{color:var(--warn);border-color:#4a3f16}
  .pill.ready{color:var(--ok);border-color:#1d3d29}
  .pill.posted{color:var(--gone)}
  .pill.skipped{color:var(--gone);border-color:#2a2f36}
  textarea{width:100%;min-height:82px;background:#0d1013;color:var(--ink);border:1px solid var(--line);border-radius:8px;padding:10px;font:inherit;resize:vertical}
  input,select{background:#0d1013;color:var(--ink);border:1px solid var(--line);border-radius:8px;padding:7px 9px;font:inherit}
  .toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);background:#1f6feb;color:#fff;padding:9px 16px;border-radius:99px;font-size:13px;opacity:0;transition:opacity .15s;pointer-events:none}
  .toast.on{opacity:1}
  .empty{color:var(--dim);font-size:13.5px}
  .hint{color:var(--dim);font-size:12px}
  footer{padding:12px 20px;color:var(--dim);font-size:12px;border-top:1px solid var(--line)}
  kbd{background:#20262e;border:1px solid var(--line);border-radius:4px;padding:1px 5px;font-size:11px}
</style></head>
<body>
<header>
  <h1>postplan</h1>
  <button class="ghost" id="prev" aria-label="previous month">←</button>
  <span class="month" id="month">…</span>
  <button class="ghost" id="next" aria-label="next month">→</button>
  <button class="ghost" id="today">Today</button>
  <div style="flex:1"></div>
  <span class="hint">click a day to open its posts · <kbd>n</kbd> new on today</span>
</header>
<div class="grid" id="dow"></div>
<div class="grid" id="grid"></div>
<footer id="foot"></footer>

<dialog id="day">
  <div class="dlg-head"><strong id="dayTitle">…</strong><button class="ghost" id="closeDay">Close</button></div>
  <div class="dlg-body" id="dayBody"></div>
</dialog>

<div class="toast" id="toast"></div>

<script>
const $ = (s) => document.querySelector(s);
const PLATFORMS = %PLATFORMS%;
const STATUSES = %STATUSES%;
const colorOf = (p) => getComputedStyle(document.documentElement).getPropertyValue("--" + p) || "var(--other)";
let cursor = new Date();           // month being displayed
let currentDay = null;

const iso = (d) => `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,"0")}-${String(d.getDate()).padStart(2,"0")}`;
const toast = (m) => { const t = $("#toast"); t.textContent = m; t.classList.add("on"); setTimeout(()=>t.classList.remove("on"), 1400); };

async function api(path, opts) {
  const r = await fetch(path, Object.assign({headers:{"content-type":"application/json"}}, opts));
  if (!r.ok) throw new Error(await r.text());
  return r.status === 204 ? null : r.json();
}

function renderDow() {
  $("#dow").innerHTML = ["Mon","Tue","Wed","Thu","Fri","Sat","Sun"].map(d=>`<div class="dow">${d}</div>`).join("");
}

function monthRange(d) {
  const first = new Date(d.getFullYear(), d.getMonth(), 1);
  const offset = (first.getDay() + 6) % 7;           // Monday-first
  const start = new Date(first); start.setDate(1 - offset);
  const cells = [];
  for (let i = 0; i < 42; i++) { const x = new Date(start); x.setDate(start.getDate() + i); cells.push(x); }
  return cells;
}

async function loadMonth() {
  $("#month").textContent = cursor.toLocaleString(undefined, {month:"long", year:"numeric"});
  const first = new Date(cursor.getFullYear(), cursor.getMonth(), 1);
  const last = new Date(cursor.getFullYear(), cursor.getMonth()+1, 0);
  const posts = await api(`/api/posts?from=${iso(first)}&to=${iso(last)}`);
  const byDay = {};
  for (const p of posts) (byDay[p.day] ||= []).push(p);
  const today = iso(new Date());
  $("#grid").innerHTML = monthRange(cursor).map((d) => {
    const key = iso(d);
    const out = d.getMonth() !== cursor.getMonth() ? " out" : "";
    const isToday = key === today ? " today" : "";
    const chips = (byDay[key] || []).slice(0,4).map(p =>
      `<div class="chip ${p.status}" title="${escapeHtml(p.body)}"><span class="dot" style="background:${colorOf(p.platform)}"></span><span class="p">${p.platform}</span><span class="t">${escapeHtml(p.body)}</span></div>`
    ).join("");
    const more = (byDay[key]||[]).length > 4 ? `<div class="hint">+${(byDay[key]).length-4} more</div>` : "";
    return `<div class="cell${out}${isToday}" data-day="${key}"><div class="num">${d.getDate()}</div>${chips}${more}</div>`;
  }).join("");
  document.querySelectorAll(".cell").forEach(c => c.onclick = () => openDay(c.dataset.day));
  $("#foot").textContent = `${posts.length} post${posts.length===1?"":"s"} in ${cursor.toLocaleString(undefined,{month:"long"})} · ${posts.filter(p=>p.status==="posted").length} posted`;
}

const escapeHtml = (s) => s.replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));

async function copyText(text) {
  try { await navigator.clipboard.writeText(text); toast("Copied"); }
  catch { const ta = document.createElement("textarea"); ta.value = text; document.body.appendChild(ta); ta.select(); document.execCommand("copy"); ta.remove(); toast("Copied"); }
}

async function copyImage(id) {
  // Chrome/Brave can put a PNG on the clipboard for a paste into X, Slack, etc.
  try {
    const blob = await (await fetch(`/api/image/${id}`)).blob();
    await navigator.clipboard.write([new ClipboardItem({"image/png": blob})]);
    toast("Image copied — paste it into the post");
  } catch (e) {
    toast("Clipboard blocked the image; opening it instead");
    window.open(`/api/image/${id}`, "_blank");
  }
}

async function openDay(day) {
  currentDay = day;
  $("#dayTitle").textContent = new Date(day + "T12:00:00").toLocaleDateString(undefined, {weekday:"long", day:"numeric", month:"long", year:"numeric"});
  await refreshDay();
  $("#day").showModal();
}

async function refreshDay() {
  const posts = await api(`/api/posts?from=${currentDay}&to=${currentDay}`);
  const body = $("#dayBody");
  if (!posts.length) body.innerHTML = `<p class="empty">Nothing planned. Write one:</p>` + composer();
  else body.innerHTML = posts.map(postCard).join("") + `<div><p class="empty" style="margin:14px 0 6px">Add another</p>${composer()}</div>`;
  body.querySelectorAll("[data-copy]").forEach(b => b.onclick = () => copyText(posts.find(p=>p.id==+b.dataset.copy).body));
  body.querySelectorAll("[data-copyimg]").forEach(b => b.onclick = () => copyImage(+b.dataset.copyimg));
  body.querySelectorAll("[data-copyreply]").forEach(b => b.onclick = () => copyText(posts.find(p=>p.id==+b.dataset.copyreply).reply_link));
  body.querySelectorAll("[data-status]").forEach(b => b.onclick = async () => {
    const id = +b.dataset.status, next = b.dataset.next;
    await api(`/api/post/${id}`, {method:"PATCH", body: JSON.stringify({status: next})});
    await refreshDay(); await loadMonth();
  });
  body.querySelectorAll("[data-edit]").forEach(b => b.onclick = () => {
    const p = posts.find(x => x.id == +b.dataset.edit);
    const card = b.closest(".post");
    card.innerHTML = `<div class="meta"><span class="pill ${p.status}">${p.status}</span></div>
      <textarea data-ta>${escapeHtml(p.body)}</textarea>
      <div class="row"><input data-link style="flex:1;min-width:200px" placeholder="reply link" value="${escapeHtml(p.reply_link||"")}"></div>
      <div class="row"><input data-img style="flex:1;min-width:200px" placeholder="image to copy in (path, e.g. ~/Documents/appdex_landing/outreach/cards/latest.png)" value="${escapeHtml(p.image||"")}">
      <button class="primary" data-save>Save</button></div>`;
    card.querySelector("[data-save]").onclick = async () => {
      await api(`/api/post/${p.id}`, {method:"PATCH", body: JSON.stringify({
        body: card.querySelector("[data-ta]").value,
        reply_link: card.querySelector("[data-link]").value || null,
        image: card.querySelector("[data-img]").value.trim() || null,
      })});
      await refreshDay(); await loadMonth(); toast("Saved");
    };
  });
  body.querySelectorAll("[data-del]").forEach(b => b.onclick = async () => {
    if (!confirm("Delete this post?")) return;
    await api(`/api/post/${b.dataset.del}`, {method:"DELETE"});
    await refreshDay(); await loadMonth();
  });
  const add = body.querySelector("[data-add]");
  if (add) add.onclick = async () => {
    const text = body.querySelector("[data-newtext]").value.trim();
    if (!text) return;
    const platform = body.querySelector("[data-platform]").value;
    const link = body.querySelector("[data-newlink]").value.trim();
    await api("/api/posts", {method:"POST", body: JSON.stringify({day: currentDay, platform, body: text, reply_link: link || null})});
    await refreshDay(); await loadMonth(); toast("Added");
  };
}

function postCard(p) {
  const nextStatus = {draft:"ready", ready:"posted", posted:"draft", skipped:"draft"}[p.status] || "draft";
  return `<div class="post" style="border-left:3px solid ${colorOf(p.platform)}">
    <div class="meta">
      <strong>${p.platform}</strong>
      <span class="pill ${p.status}">${p.status}</span>
      <span>${p.body.length} chars</span>
      ${p.posted_at ? `<span>posted ${p.posted_at.slice(0,16).replace("T"," ")}</span>` : ""}
    </div>
    <pre>${escapeHtml(p.body)}</pre>
    ${
      p.image
        ? `<div class="shot">
             <img src="/api/image/${p.id}" alt="card for this post">
             <div class="side">
               <button class="primary" data-copyimg="${p.id}">Copy image</button>
               <a href="/api/image/${p.id}" target="_blank" rel="noopener" style="color:var(--dim)">open full size</a>
               <span>${escapeHtml(p.image.split("/").pop())}</span>
             </div>
           </div>`
        : `<div class="reply">no image attached · <span class="hint">add a path in Edit</span></div>`
    }
    ${p.reply_link ? `<div class="reply">reply: ${escapeHtml(p.reply_link)}</div>` : ""}
    <div class="row">
      <button class="primary" data-copy="${p.id}">Copy text</button>
      ${p.reply_link ? `<button data-copyreply="${p.id}">Copy reply link</button>` : ""}
      <button data-status="${p.id}" data-next="${nextStatus}">Mark ${nextStatus}</button>
      <button data-edit="${p.id}">Edit</button>
      <button class="ghost" data-del="${p.id}">Delete</button>
    </div>
  </div>`;
}

function composer() {
  return `<div class="post">
    <div class="meta"><input type="date" value="${currentDay}" disabled style="opacity:.6">
      <select data-platform>${PLATFORMS.map(p=>`<option value="${p}">${p}</option>`).join("")}</select>
      <span class="hint">post text — put the link in the reply field, not the body</span></div>
    <textarea data-newtext placeholder="One number, no adjectives, no link in the body…"></textarea>
    <div class="row"><input data-newlink style="flex:1;min-width:200px" placeholder="reply link (optional)">
      <button class="primary" data-add>Add</button></div>
  </div>`;
}

$("#prev").onclick = () => { cursor = new Date(cursor.getFullYear(), cursor.getMonth()-1, 1); loadMonth(); };
$("#next").onclick = () => { cursor = new Date(cursor.getFullYear(), cursor.getMonth()+1, 1); loadMonth(); };
$("#today").onclick = () => { cursor = new Date(); loadMonth(); };
$("#closeDay").onclick = () => $("#day").close();
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") $("#day").open && $("#day").close();
  if (e.key === "n" && !$("#day").open && document.activeElement.tagName !== "TEXTAREA") {
    currentDay = iso(new Date()); $("#dayTitle").textContent = "New post"; refreshDay(); $("#day").showModal();
  }
});
renderDow(); loadMonth().then(() => {
  const wanted = new URLSearchParams(location.search).get("day");
  if (wanted && /^\d{4}-\d{2}-\d{2}$/.test(wanted)) {
    cursor = new Date(wanted + "T12:00:00");
    loadMonth().then(() => openDay(wanted));
  }
});
</script>
</body></html>
"""


def page() -> bytes:
    return (
        PAGE.replace("%PLATFORMS%", json.dumps(PLATFORMS)).replace("%STATUSES%", json.dumps(STATUSES)).encode()
    )


class Handler(BaseHTTPRequestHandler):
    server_version = "postplan/0.1"

    def log_message(self, fmt, *args):  # keep the terminal quiet
        pass

    def _send(self, code: int, body: bytes, ctype="application/json"):
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(body)))
        self.send_header("cache-control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode())

    def _body(self):
        length = int(self.headers.get("content-length") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            return self._send(200, page(), "text/html; charset=utf-8")
        if url.path == "/health":
            return self._json({"status": "ok", "db": DB_PATH})
        m = re.fullmatch(r"/api/image/(\d+)", url.path)
        if m:
            conn = connect()
            row = conn.execute("SELECT image FROM posts WHERE id = ?", (int(m.group(1)),)).fetchone()
            path = resolve_image(row["image"]) if row else None
            if not path:
                return self._json({"error": "no image"}, 404)
            ctype = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(
                os.path.splitext(path)[1].lower(), "application/octet-stream"
            )
            try:
                with open(path, "rb") as fh:
                    data = fh.read()
            except OSError as exc:
                return self._json({"error": f"cannot read image: {exc.strerror}"}, 500)
            self.send_response(200)
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(len(data)))
            self.send_header("cache-control", "no-store")
            self.end_headers()
            return self.wfile.write(data)
        if url.path == "/api/posts":
            q = parse_qs(url.query)
            start = q.get("from", ["0000-01-01"])[0]
            end = q.get("to", ["9999-12-31"])[0]
            conn = connect()
            rows = conn.execute(
                "SELECT * FROM posts WHERE day >= ? AND day <= ? ORDER BY day, id", (start, end)
            ).fetchall()
            return self._json([dict(r) for r in rows])
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        if urlparse(self.path).path != "/api/posts":
            return self._json({"error": "not found"}, 404)
        data = self._body()
        if not str(data.get("body", "")).strip():
            return self._json({"error": "body required"}, 400)
        conn = connect()
        new_id = add_post(
            conn,
            data.get("day") or "today",
            data.get("platform") or "x",
            data["body"],
            data.get("reply_link") or None,
            data.get("notes") or None,
            data.get("status") or "draft",
        )
        return self._json({"id": new_id}, 201 if new_id else 200)

    def do_PATCH(self):
        m = re.fullmatch(r"/api/post/(\d+)", urlparse(self.path).path)
        if not m:
            return self._json({"error": "not found"}, 404)
        post_id = int(m.group(1))
        data = self._body()
        fields, values = [], []
        for key in ("day", "platform", "status", "body", "image", "reply_link", "notes"):
            if key in data:
                value = data[key]
                if key == "image" and value:
                    try:
                        value = store_image(value)
                    except SystemExit as exc:
                        return self._json({"error": str(exc)}, 400)
                fields.append(f"{key} = ?")
                values.append(value)
        if not fields:
            return self._json({"error": "nothing to update"}, 400)
        if "status" in data:
            # posted_at records when it went out, so un-posting must clear it
            fields.append("posted_at = ?")
            values.append(
                dt.datetime.now().isoformat(timespec="seconds") if data["status"] == "posted" else None
            )
        conn = connect()
        conn.execute(f"UPDATE posts SET {', '.join(fields)} WHERE id = ?", (*values, post_id))
        conn.commit()
        row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
        return self._json(dict(row)) if row else self._json({"error": "not found"}, 404)

    def do_DELETE(self):
        m = re.fullmatch(r"/api/post/(\d+)", urlparse(self.path).path)
        if not m:
            return self._json({"error": "not found"}, 404)
        conn = connect()
        conn.execute("DELETE FROM posts WHERE id = ?", (int(m.group(1)),))
        conn.commit()
        self._send(204, b"")

    do_HEAD = do_GET


def serve(host: str, port: int):
    conn = connect()
    count = conn.execute("SELECT count(*) FROM posts").fetchone()[0]
    print(f"postplan · {count} posts · db {DB_PATH}")
    print(f"open http://{host}:{port}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()


# ── CLI ──────────────────────────────────────────────────────────────────────
def main(argv=None):
    ap = argparse.ArgumentParser(prog="postplan", description="local-first content calendar")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create the database")

    a = sub.add_parser("add", help="add a post")
    a.add_argument("--date", "-d", default="today")
    a.add_argument("--platform", "-p", default="x", choices=PLATFORMS)
    a.add_argument("--text", "-t", required=True)
    a.add_argument("--url", "-u", help="link for the first reply")
    a.add_argument("--notes", "-n")
    a.add_argument("--status", "-s", default="draft", choices=STATUSES)
    a.add_argument("--image", "-i", help="absolute path to a PNG to attach")

    at = sub.add_parser("attach-image", help="attach an image to the newest post on a day")
    at.add_argument("--date", "-d", default="today")
    at.add_argument("--path", "-p", required=True)

    i = sub.add_parser("import-md", help="import a folder of .md drafts")
    i.add_argument("directory")

    ls = sub.add_parser("list", help="print the upcoming queue")
    ls.add_argument("--days", type=int, default=14)

    s = sub.add_parser("serve", help="run the web UI")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8777)

    args = ap.parse_args(argv)

    if args.cmd == "init":
        connect()
        print(f"created {DB_PATH}")
        return 0
    if args.cmd == "add":
        conn = connect()
        new_id = add_post(
            conn, args.date, args.platform, args.text, args.url, args.notes, args.status, args.image
        )
        print(f"added #{new_id}" if new_id else "already there (same day, platform and text)")
        return 0
    if args.cmd == "attach-image":
        day = normalise_day(args.date)
        try:
            stored = store_image(args.path)
        except SystemExit as exc:
            print(exc)
            return 1
        conn = connect()
        row = conn.execute(
            "SELECT id FROM posts WHERE day = ? ORDER BY id DESC LIMIT 1", (day,)
        ).fetchone()
        if not row:
            print(f"nothing queued on {day} to attach an image to")
            return 1
        conn.execute("UPDATE posts SET image = ? WHERE id = ?", (stored, row["id"]))
        conn.commit()
        print(f"attached {stored} to post #{row['id']} ({day})")
        return 0
    if args.cmd == "import-md":
        added, skipped = import_markdown(connect(), args.directory)
        print(f"imported {added}, skipped {skipped} duplicate(s)")
        return 0
    if args.cmd == "list":
        conn = connect()
        today = dt.date.today().isoformat()
        end = (dt.date.today() + dt.timedelta(days=args.days)).isoformat()
        rows = conn.execute(
            "SELECT * FROM posts WHERE day >= ? AND day <= ? ORDER BY day, id", (today, end)
        ).fetchall()
        if not rows:
            print("nothing queued")
        for r in rows:
            print(f"{r['day']}  {r['platform']:<9} {r['status']:<7} {r['body'][:64]}")
        return 0
    if args.cmd == "serve":
        serve(args.host, args.port)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
