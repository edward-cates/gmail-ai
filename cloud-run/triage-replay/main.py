"""Triage Replay - Cloud Run Job.

Nightly email that replays the day's email triage: reads the email-processor's
classification logs for the last 24 hours, counts how many emails took each
path (Decisions keep / Decisions archive / Opus 5.5 keep / Opus 5.5 archive),
draws it as an animated tree GIF and emails it to the user, listing the emails
Opus 5.5 decided (the uncertain band, where misses would happen).
No AI calls. Triggered at 9 PM CT by Cloud Scheduler.
"""

import base64
import html
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

from google.auth.transport.requests import Request
from google.cloud import logging as cloud_logging
from google.cloud import storage
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from render import render_gif

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
]
SUMMARY_LABEL = "ai-summary"
KEEP_CATEGORIES = ("other", "recruiting")
CT = ZoneInfo("America/Chicago")


def get_gmail_service():
    """Get Gmail API service using token from Cloud Storage."""
    client = storage.Client(project=os.getenv("GMAIL_AI_PROJECT_ID"))
    blob = client.bucket(os.getenv("GMAIL_AI_STORAGE_BUCKET")).blob("token.json")
    temp_file = os.path.join(tempfile.gettempdir(), "gmail_token.json")
    blob.download_to_filename(temp_file)
    creds = Credentials.from_authorized_user_file(temp_file, SCOPES)
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return build("gmail", "v1", credentials=creds)


def route_bin(route: str, category: str) -> int | None:
    """Map a logged classification to a bin: 0 D-keep, 1 Opus-keep, 2 Opus-archive, 3 D-archive."""
    if route == "decisions-keep":
        return 0
    if route == "decisions-archive":
        return 3
    if route.startswith("opus55"):
        return 1 if category in KEEP_CATEGORIES else 2
    return None


def fetch_classifications(hours: int = 24) -> list[dict]:
    """Classification log entries from the last `hours`, oldest first, one per email."""
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    client = cloud_logging.Client(project=os.getenv("GMAIL_AI_PROJECT_ID"))
    flt = (
        'resource.type="cloud_run_job" AND resource.labels.job_name="email-processor" '
        f'AND jsonPayload.stage="classification" AND timestamp>="{since}"'
    )
    by_id = {}
    for entry in client.list_entries(filter_=flt, order_by=cloud_logging.ASCENDING, page_size=1000):
        p = entry.payload if isinstance(entry.payload, dict) else {}
        meta = p.get("metadata") or {}
        if not p.get("email_id"):
            continue
        by_id[p["email_id"]] = {  # a retried email keeps its latest result
            "id": p["email_id"],
            "result": p.get("result", ""),
            "route": meta.get("route", ""),
            "category": meta.get("category", ""),
            "p_keep": meta.get("p_keep"),
        }
    return list(by_id.values())


def headers_for(service, email_id: str) -> tuple[str, str]:
    try:
        m = service.users().messages().get(
            userId="me", id=email_id, format="metadata", metadataHeaders=["Subject", "From"]
        ).execute()
        h = {x["name"].lower(): x["value"] for x in m.get("payload", {}).get("headers", [])}
        sender = h.get("from", "").split("<")[0].strip().strip('"') or h.get("from", "")
        return h.get("subject", "(no subject)"), sender
    except Exception as e:  # deleted since, etc.
        logger.warning(f"Could not fetch headers for {email_id}: {e}")
        return "(email no longer available)", ""


def build_email(rows, bins, gif, date_label, service, to):
    counts = [bins.count(i) for i in range(4)]
    n = len(bins)
    opus_rows = [(r, b) for r, b in zip(rows, bins) if b in (1, 2)]
    fallbacks = sum(1 for r in rows if r["route"].startswith("opus55 ("))
    unrouted = [r for r in rows if route_bin(r["route"], r["category"]) is None]

    def li(r):
        subj, sender = headers_for(service, r["id"])
        pk = f"{round(r['p_keep'] * 100)}%" if isinstance(r.get("p_keep"), (int, float)) else "n/a"
        link = f"https://mail.google.com/mail/u/0/#all/{r['id']}"
        return (f'<li><a href="{link}">{html.escape(subj)}</a> '
                f'<span style="color:#5b6469">from {html.escape(sender)}, {html.escape(r["category"])}, '
                f'Decisions said {pk}</span></li>')

    archived = [r for r, b in opus_rows if b == 2]
    kept = [r for r, b in opus_rows if b == 1]
    parts = [
        '<div style="font:15px/1.5 -apple-system,Helvetica,Arial,sans-serif;color:#121212;max-width:720px">',
        f'<p style="font-size:18px;margin:0 0 4px"><b>{n} emails sorted {date_label}.</b> '
        f'Decisions settled {counts[0] + counts[3]} on its own; Opus 5.5 read {len(opus_rows)}.</p>',
        f'<p style="margin:0 0 12px;color:#5b6469">Kept {counts[0] + counts[1]}, archived {counts[2] + counts[3]}.</p>',
        '<img src="cid:replay" width="720" alt="Animated tree of today\'s email triage" style="max-width:100%;height:auto">',
    ]
    if archived:
        parts.append(f'<p style="margin:16px 0 4px"><b>Opus 5.5 archived {len(archived)}</b> '
                     '(Decisions was unsure about these, so this is where a miss would be):</p><ul>')
        parts += [li(r) for r in archived] + ["</ul>"]
    if kept:
        parts.append(f'<p style="margin:12px 0 4px"><b>Opus 5.5 kept {len(kept)}:</b></p><ul>')
        parts += [li(r) for r in kept] + ["</ul>"]
    notes = []
    if fallbacks:
        notes.append(f"{fallbacks} went straight to Opus because the Decisions API failed or refused.")
    if unrouted:
        notes.append(f"{len(unrouted)} were classified by an older path and aren't drawn.")
    errors = sum(1 for r in rows if r["result"] not in ("success", ""))
    if errors:
        notes.append(f"{errors} classifications logged an error.")
    if notes:
        parts.append('<p style="color:#5b6469">' + " ".join(notes) + "</p>")
    parts.append("</div>")

    msg = MIMEMultipart("related")
    msg["to"] = to
    msg["subject"] = f"🤖 Email triage replay: {n} emails, {len(opus_rows)} to Opus"
    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(f"{n} emails sorted {date_label}. Counts: {counts}.", "plain"))
    alt.attach(MIMEText("".join(parts), "html"))
    msg.attach(alt)
    img = MIMEImage(gif, "gif")
    img.add_header("Content-ID", "<replay>")
    img.add_header("Content-Disposition", "inline", filename="triage-replay.gif")
    msg.attach(img)
    return msg


def label_summary_thread(service, sent_id: str) -> None:
    """Tag the sent replay like the other digests (never fatal)."""
    try:
        labels = service.users().labels().list(userId="me").execute().get("labels", [])
        label_id = next((lb["id"] for lb in labels if lb["name"] == SUMMARY_LABEL), None)
        if not label_id:
            label_id = service.users().labels().create(userId="me", body={"name": SUMMARY_LABEL}).execute()["id"]
        sent = service.users().messages().get(userId="me", id=sent_id, format="minimal").execute()
        service.users().threads().modify(
            userId="me", id=sent["threadId"], body={"addLabelIds": [label_id]}
        ).execute()
    except Exception as e:
        logger.error(f"Failed to label replay thread {sent_id}: {e}")


def main():
    hours = int(os.getenv("REPLAY_HOURS", "24"))
    rows = fetch_classifications(hours)
    drawn = [r for r in rows if route_bin(r["route"], r["category"]) is not None]
    bins = [route_bin(r["route"], r["category"]) for r in drawn]
    logger.info(f"{len(rows)} classifications, {len(drawn)} on the hybrid paths")
    if not drawn:
        logger.info("Nothing to replay")
        return

    date_label = "today" if hours <= 24 else f"in the last {hours} hours"
    date_label += f" ({datetime.now(CT):%a %b %-d})"
    gif = render_gif(bins, date_label)
    service = get_gmail_service()
    to = service.users().getProfile(userId="me").execute()["emailAddress"]
    msg = build_email(drawn + [r for r in rows if r not in drawn], bins, gif, date_label, service, to)
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    sent = service.users().messages().send(userId="me", body={"raw": raw}).execute()
    label_summary_thread(service, sent["id"])
    logger.info(f"Sent replay {sent['id']} ({len(gif)} byte GIF)")


if __name__ == "__main__":
    main()
