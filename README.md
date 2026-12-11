# postplan

A local-first content calendar for posts you publish **by hand**.

Open `http://127.0.0.1:8777`, see what is lined up for each day and which platform it
belongs to, click a day, copy the text, tick it off. One SQLite file, one process, no
dependencies outside the Python standard library, no build step.

![postplan calendar](screenshot.png)

![a day, with the image to attach](screenshot-dialog.png)

## Why this exists

Every open-source tool in this space is a **scheduler**: Postiz, Mixpost, OpenPost,
openpublish. They all want OAuth tokens for your accounts so they can publish for you.
That is the right shape if you post constantly. It is the wrong shape when you post once
a day yourself and the only thing you actually need is *the text, on the right day, in
front of you* — and it is a genuinely bad shape once you learn what those APIs charge
(X bills $0.015 per post, and **$0.20 for any post containing a link**).

postplan does not post. It holds the queue, shows it as a calendar, and gets out of the
way. Something else — a cron job, an agent, you — writes the drafts in; you publish them
however you like.

## Install

```bash
git clone https://github.com/TheValkDokk/postplan
cd postplan
python3 app.py init
python3 app.py serve
# open http://127.0.0.1:8777
```

Requires Python 3.9+ and nothing else. The database is `postplan.db` next to the script —
put the folder in Dropbox/iCloud and the queue syncs between machines for free.

## Feeding it

Three ways in, all writing to the same table:

**1. The CLI** — a cron job or agent can queue a post without the UI:

```bash
python3 app.py add --date today --platform x \
  --text "546 apps entered a chart we track this week, 634 left." \
  --url https://example.com/movers
```

`--date` accepts `YYYY-MM-DD`, `today`, `tomorrow`.

**2. `import-md`** — it eats a folder of markdown drafts, each file named `YYYY-MM-DD-*.md`:

```bash
python3 app.py import-md ~/notes/drafts
printf 'the post text\n\nReply with: https://example.com/thing\n' > ~/notes/drafts/2026-12-11-x.md
```

YAML front matter is understood if present (`day:`, `platform:`, `status:`). Imports are
deduplicated on `(day, platform, text)`, so pointing it at the same folder every morning
is safe — that is the intended cron pattern.

**3. The UI** — click any day, write, add.

## The workflow it is designed for

Put the link in the **reply**, never in the post body. Not only because link posts get
less reach — on X's metered API a post containing a URL costs thirteen times a plain one.
postplan keeps the body and the reply link as separate fields for exactly this reason, so
the copy button gives you one and the other button gives you the other.

| field | what it is for |
|---|---|
| `body` | the text you paste into the composer. Keep it under the platform's limit. |
| `reply_link` | the URL for the first reply. Its own field so it never lands in the body. |
| `status` | `draft` → `ready` → `posted` (or `skipped`). Marking `posted` stamps the time. |
| `platform` | colour-coded chip: x, linkedin, reddit, mastodon, bluesky, blog, email, other. |

## HTTP API

Anything that can POST JSON can queue a post.

```
GET    /api/posts?from=2026-12-01&to=2026-12-31
POST   /api/posts              {day, platform, body, reply_link?, notes?, status?}
PATCH  /api/post/<id>          {any of the above}
DELETE /api/post/<id>
GET    /health
```

## A note on scope

No scheduling, no publishing, no accounts, no AI. If you want a scheduler, Postiz and
Mixpost are good and this is not them. This is a shelf, not a robot.

## Licence

MIT.

## Images

A post can carry an image, and the day view gives you **Copy image** next to
**Copy text** — so the card and the words go to the clipboard separately and you
paste both into the composer. `paste` an image into X needs the PNG on the
clipboard, which `navigator.clipboard.write` handles in Chrome/Brave; if the
browser refuses, the button opens the file instead of failing silently.

Attach one from the CLI:

```bash
python3 app.py attach-image --date today --path ~/Documents/project/cards/latest.png
```

The file is **copied into `media/`** rather than referenced. A calendar that
points at a path inside another project breaks when that project moves — and on
macOS a background service cannot read `~/Documents` at all (TCC), so a referenced
path works when you run the app from a terminal and fails the moment it runs as a
launchd agent.
