"""Daily email digest of new posts from the feeds in feeds.opml.

Usage:
    python digest.py             # build and send the email
    python digest.py --dry-run   # write digest_preview.html instead of sending
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import feedparser
import requests

ROOT = Path(__file__).parent


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """Read KEY=value lines from .env for local runs. Real env vars win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv()

# Settings
OPML_FILE = ROOT / "feeds.opml"
STATE_FILE = ROOT / "state" / "seen.json"

MODEL = os.environ.get("DIGEST_MODEL", "openai/gpt-4o-mini")
MODELS_URL = "https://models.github.ai/inference/chat/completions"
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "3"))   # ignore anything older
FIRST_RUN_HOURS = 48                                          # first run: only last 2 days
MAX_PER_FEED = int(os.environ.get("MAX_PER_FEED", "5"))       # stops one busy blog flooding you
KEEP_SEEN_DAYS = 60
BATCH_SIZE = 15
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
    "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}


@dataclass
class Item:
    uid: str
    folder: str
    source: str
    title: str
    link: str
    published: datetime | None
    text: str
    summary: str = ""
    priority: str = "medium"
    why: str = ""


@dataclass
class Feed:
    folder: str
    name: str
    url: str
    site: str = ""


@dataclass
class RunResult:
    items: list[Item] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    overview: list[str] = field(default_factory=list)
    ai_used: bool = False
    overflow: dict = field(default_factory=dict)   # source -> (extra count, site link)
    skipped_uids: list = field(default_factory=list)


# Feeds
def load_feeds(path: Path = OPML_FILE) -> list[Feed]:
    root = ET.parse(path).getroot()
    feeds: list[Feed] = []

    def walk(node, folder):
        for child in node.findall("outline"):
            url = child.get("xmlUrl")
            name = child.get("title") or child.get("text") or url
            if url:
                feeds.append(Feed(folder or "Other", name, url, child.get("htmlUrl") or ""))
            else:
                walk(child, name)

    walk(root.find("body"), None)
    return feeds


def clean_text(raw: str, limit: int = 1500) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw or "", flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def entry_time(entry) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        value = entry.get(key)
        if value:
            return datetime(*value[:6], tzinfo=timezone.utc)
    return None


def fetch_feed(feed: Feed) -> list:
    # YouTube and some hosts return 5xx/429 now and then; try a few times
    for attempt in range(3):
        try:
            resp = requests.get(feed.url, headers=HEADERS, timeout=25)
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            resp.raise_for_status()
            break
        except (requests.ConnectionError, requests.Timeout):
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))
    parsed = feedparser.parse(resp.content)
    if parsed.bozo and not parsed.entries:
        raise ValueError(f"could not read feed ({parsed.bozo_exception})")
    return parsed.entries


def collect_new_items(feeds: list[Feed], seen: dict, now: datetime, fetch=fetch_feed) -> RunResult:
    first_run = not seen
    cutoff = now - (timedelta(hours=FIRST_RUN_HOURS) if first_run else timedelta(days=LOOKBACK_DAYS))
    result = RunResult()

    for feed in feeds:
        try:
            entries = fetch(feed)
        except Exception as exc:  # skip broken feeds, keep going
            print(f"  ! {feed.name}: {exc}", file=sys.stderr)
            result.failed.append(feed.name)
            continue

        fresh: list[Item] = []
        for e in entries:
            link = e.get("link") or ""
            uid = e.get("id") or link or e.get("title", "")
            if not uid or uid in seen:
                continue
            published = entry_time(e)
            if published and published < cutoff:
                continue
            if published is None and first_run:
                continue  # no date + first run = probably old
            body = ""
            if e.get("content"):
                body = e["content"][0].get("value", "")
            body = body or e.get("summary", "") or e.get("description", "")
            fresh.append(Item(
                uid=uid, folder=feed.folder, source=feed.name,
                title=clean_text(e.get("title", "(untitled)"), 200),
                link=link, published=published, text=clean_text(body),
            ))
        fresh.sort(key=lambda i: i.published or now, reverse=True)
        result.items.extend(fresh[:MAX_PER_FEED])
        extra = fresh[MAX_PER_FEED:]
        if extra:  # mark as seen so they don't show up tomorrow
            result.overflow[feed.name] = (len(extra), feed.site)
            result.skipped_uids.extend(i.uid for i in extra)
        print(f"  {feed.name}: {len(fresh)} new")
    return result


# Summaries
def call_model(messages: list[dict], token: str) -> dict:
    """Ask the model and return its JSON answer. Retries on rate limits and bad replies."""
    last_error = "no reply"
    for attempt in range(4):
        body = {"model": MODEL, "messages": messages, "temperature": 0.2}
        if attempt < 2:  # some replies come back empty in JSON mode; drop it on later tries
            body["response_format"] = {"type": "json_object"}
        resp = requests.post(
            MODELS_URL,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                     "Accept": "application/json"},
            json=body, timeout=120,
        )
        if resp.status_code == 429:
            last_error = "rate limited"
            time.sleep(20 * (attempt + 1))
            continue
        if resp.status_code >= 400:
            last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
            time.sleep(5)
            continue
        try:
            content = resp.json()["choices"][0]["message"].get("content") or ""
            return parse_json(content)
        except (ValueError, KeyError, IndexError) as exc:
            last_error = f"{exc}; reply started with: {resp.text[:200]!r}"
            time.sleep(3)
    raise RuntimeError(last_error)


def parse_json(text: str) -> dict:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    if not text.startswith("{"):  # model added words around the JSON
        match = re.search(r"\{.*\}", text, flags=re.S)
        if not match:
            raise ValueError("reply had no JSON")
        text = match.group(0)
    return json.loads(text)


SUMMARY_PROMPT = """You write a daily AI-news digest for a busy reader who skims summaries
and clicks through only to what deserves attention. For EACH item return:
- "summary": 1-2 plain sentences, max 40 words: what it is and the key point. No hype.
- "priority": "high" (important development, release, or unusually insightful piece
  worth reading in full), "medium" (useful), or "low" (minor, routine, or niche).
- "why": max 12 words on why it is worth opening (only for high priority, else "").
Return JSON: {"items": [{"n": <number>, "summary": "...", "priority": "...", "why": "..."}]}"""

OVERVIEW_PROMPT = """From today's AI digest items below, write 3-5 short bullets (max 20 words
each) on what is happening in AI today: the themes and the biggest news. Plain language.
Return JSON: {"overview": ["...", "..."]}"""


def fallback_summary(item: Item) -> None:
    sentences = re.split(r"(?<=[.!?])\s+", item.text)
    item.summary = " ".join(sentences[:2])[:300] or "No description provided; open the link to see it."
    item.priority = "medium"


def summarize(items: list[Item], token: str | None) -> tuple[list[str], bool]:
    if not token or not items:
        for it in items:
            fallback_summary(it)
        return [], False

    ai_ok = True
    for start in range(0, len(items), BATCH_SIZE):
        batch = items[start:start + BATCH_SIZE]
        listing = "\n\n".join(
            f"[{n}] Source: {it.source}\nTitle: {it.title}\nText: {it.text[:1200]}"
            for n, it in enumerate(batch, 1)
        )
        try:
            data = call_model(
                [{"role": "system", "content": SUMMARY_PROMPT},
                 {"role": "user", "content": listing}], token)
            by_n = {int(d["n"]): d for d in data.get("items", [])}
        except Exception as exc:
            print(f"  ! AI summary failed, using excerpts: {exc}", file=sys.stderr)
            by_n, ai_ok = {}, False
        for n, it in enumerate(batch, 1):
            d = by_n.get(n)
            if d and d.get("summary"):
                it.summary = d["summary"].strip()
                it.priority = d.get("priority", "medium").lower()
                if it.priority not in PRIORITY_ORDER:
                    it.priority = "medium"
                it.why = (d.get("why") or "").strip()
            else:
                fallback_summary(it)

    overview: list[str] = []
    try:
        listing = "\n".join(f"- {it.source}: {it.title}. {it.summary}" for it in items)
        overview = call_model(
            [{"role": "system", "content": OVERVIEW_PROMPT},
             {"role": "user", "content": listing}], token).get("overview", [])[:5]
    except Exception as exc:
        print(f"  ! overview failed: {exc}", file=sys.stderr)
    return overview, ai_ok


# Email
def esc(s: str) -> str:
    return html.escape(s or "", quote=True)


def item_html(it: Item) -> str:
    date = it.published.strftime("%d %b") if it.published else ""
    badge = ('<span style="background:#fde68a;color:#78350f;font-size:11px;font-weight:600;'
             'padding:2px 6px;border-radius:4px;margin-right:6px;">WORTH READING</span>'
             if it.priority == "high" else "")
    why = (f'<div style="font-size:13px;color:#92400e;margin-top:2px;">{esc(it.why)}</div>'
           if it.priority == "high" and it.why else "")
    return f"""
<tr><td style="padding:12px 0;border-bottom:1px solid #eee;">
  <div style="font-size:12px;color:#6b7280;">{badge}{esc(it.source)}{' · ' + date if date else ''}</div>
  <div style="font-size:16px;font-weight:600;margin:4px 0;">
    <a href="{esc(it.link)}" style="color:#111827;text-decoration:none;">{esc(it.title)}</a></div>
  <div style="font-size:14px;color:#374151;line-height:1.5;">{esc(it.summary)}</div>{why}
  <div style="margin-top:6px;"><a href="{esc(it.link)}" style="font-size:13px;color:#2563eb;">Read the full piece &rarr;</a></div>
</td></tr>"""


def build_email(result: RunResult, today: datetime) -> tuple[str, str, str]:
    items = result.items
    high = [i for i in items if i.priority == "high"]
    subject = f"AI Digest · {today.strftime('%a %d %b')} · {len(items)} new" + (
        f", {len(high)} worth reading" if high else "")

    parts = [f"""<div style="max-width:640px;margin:0 auto;font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;color:#111827;">
<h1 style="font-size:22px;margin:16px 0 4px;">AI Digest</h1>
<div style="font-size:13px;color:#6b7280;">{today.strftime('%A, %d %B %Y')} · {len(items)} new items from your feeds</div>"""]

    if result.overview:
        bullets = "".join(f'<li style="margin-bottom:4px;">{esc(b)}</li>' for b in result.overview)
        parts.append(f"""<div style="background:#f3f4f6;border-radius:8px;padding:12px 16px;margin:16px 0;">
<div style="font-weight:600;margin-bottom:6px;">What's happening today</div>
<ul style="margin:0;padding-left:18px;font-size:14px;line-height:1.5;">{bullets}</ul></div>""")

    folders: dict[str, list[Item]] = {}
    for it in items:
        folders.setdefault(it.folder, []).append(it)
    for folder, group in folders.items():
        group.sort(key=lambda i: (PRIORITY_ORDER.get(i.priority, 1),
                                  -(i.published.timestamp() if i.published else 0)))
        rows = "".join(item_html(i) for i in group)
        for src, (count, site) in result.overflow.items():
            if any(i.source == src for i in group):
                more = f'+{count} more from {esc(src)}'
                link = f'<a href="{esc(site)}" style="color:#2563eb;">{more} &rarr;</a>' if site else more
                rows += f'<tr><td style="padding:8px 0;font-size:13px;color:#6b7280;">{link}</td></tr>'
        parts.append(f"""<h2 style="font-size:15px;text-transform:uppercase;letter-spacing:.04em;color:#4b5563;
border-bottom:2px solid #111827;padding-bottom:4px;margin:24px 0 0;">{esc(folder)}</h2>
<table width="100%" cellpadding="0" cellspacing="0">{rows}</table>""")

    notes = []
    if not result.ai_used:
        notes.append("AI summaries were unavailable today, so these are the first lines of each piece.")
    if result.failed:
        notes.append("Couldn't load: " + ", ".join(result.failed) + ".")
    if notes:
        parts.append(f'<p style="font-size:12px;color:#9ca3af;margin-top:24px;">{esc(" ".join(notes))}</p>')
    parts.append("</div>")

    text_lines = [subject, ""]
    if result.overview:
        text_lines += ["What's happening today:"] + [f"- {b}" for b in result.overview] + [""]
    for folder, group in folders.items():
        text_lines.append(folder.upper())
        for it in group:
            star = "[WORTH READING] " if it.priority == "high" else ""
            text_lines += [f"{star}{it.title} ({it.source})", f"  {it.summary}", f"  {it.link}", ""]
    return subject, "".join(parts), "\n".join(text_lines)


def send_email(subject: str, html_body: str, text_body: str) -> None:
    sender = os.environ.get("GMAIL_ADDRESS", "").strip()
    password = re.sub(r"\s", "", os.environ.get("GMAIL_APP_PASSWORD", ""))
    if not sender or not password:
        raise SystemExit("GMAIL_ADDRESS or GMAIL_APP_PASSWORD secret is missing or empty.")
    if len(password) != 16:
        print(f"  ! Warning: app password is {len(password)} characters; Gmail app passwords are 16.",
              file=sys.stderr)
    to = (os.environ.get("TO_EMAIL") or "").strip() or sender
    # accept commas, semicolons, spaces or new lines between addresses
    recipients = [a for a in re.split(r"[,;\s]+", to) if a]
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, f"AI Digest <{sender}>", ", ".join(recipients)
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    # Gmail sometimes drops connections from cloud servers; retry, then try port 587
    attempts = [("ssl", 465), ("ssl", 465), ("starttls", 587), ("starttls", 587)]
    for n, (mode, port) in enumerate(attempts, 1):
        try:
            ctx = ssl.create_default_context()
            if mode == "ssl":
                server = smtplib.SMTP_SSL("smtp.gmail.com", port, context=ctx, timeout=60)
            else:
                server = smtplib.SMTP("smtp.gmail.com", port, timeout=60)
                server.starttls(context=ctx)
            with server as s:
                s.login(sender, password)
                s.sendmail(sender, recipients, msg.as_string())
            return
        except smtplib.SMTPAuthenticationError as exc:
            raise SystemExit(
                "Gmail rejected the login. Check GMAIL_ADDRESS, and create a new app password "
                f"at https://myaccount.google.com/apppasswords. ({exc.smtp_code})")
        except (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, OSError) as exc:
            print(f"  ! Email attempt {n} ({mode}:{port}) failed: {exc}", file=sys.stderr)
            if n == len(attempts):
                raise
            time.sleep(10 * n)


# State
def load_seen() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_seen(seen: dict, items: list[Item], now: datetime, extra_uids=()) -> None:
    for uid in [it.uid for it in items] + list(extra_uids):
        seen[uid] = now.isoformat()
    cutoff = now - timedelta(days=KEEP_SEEN_DAYS)
    seen = {k: v for k, v in seen.items() if datetime.fromisoformat(v) >= cutoff}
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(seen, indent=0, sort_keys=True), encoding="utf-8")


# Main
def main() -> int:
    # Windows terminals can choke on non-English characters in titles
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="write digest_preview.html, send nothing")
    args = ap.parse_args()

    now = datetime.now(timezone.utc)
    seen = load_seen()
    feeds = load_feeds()
    print(f"Checking {len(feeds)} feeds...")
    result = collect_new_items(feeds, seen, now)
    print(f"{len(result.items)} new items")

    if not result.items:
        print("Nothing new; no email sent.")
        if not args.dry_run:
            save_seen(seen, [], now)
        return 0

    result.overview, result.ai_used = summarize(result.items, os.environ.get("GITHUB_TOKEN"))
    subject, html_body, text_body = build_email(result, now)

    if args.dry_run:
        page = f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{html.escape(subject)}</title></head><body>{html_body}</body></html>'
        (ROOT / "digest_preview.html").write_text(page, encoding="utf-8")
        print(f"Dry run: wrote digest_preview.html ({subject})")
        return 0

    send_email(subject, html_body, text_body)
    save_seen(seen, result.items, now, result.skipped_uids)
    print(f"Sent: {subject}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
