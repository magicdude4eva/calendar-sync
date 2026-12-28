"""
Send selected calendar events by email, for a Power Automate flow that mirrors
them as private events in a Microsoft 365 calendar (docs/outlook-busy-blocks.md).

Every email holds the full list of events in the window. The flow deletes what is
not listed, so an incomplete list must never be sent: anything that cannot be
read raises an exception instead of being skipped.
"""

import base64
import hashlib
import html
import json
import logging
import os
import smtplib
import ssl
from datetime import datetime, time, timedelta
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

import icalendar
import recurring_ical_events

from utils import UTC, _as_utc, _categories, _sanitize

logger = logging.getLogger("calendar_sync")

SUBJECT = "[calsync] busy blocks"
FIELDS = ("title", "location", "notes")
KEY_TIME = "%Y%m%d%H%M"
MAX_TEXT = 255  # Outlook's limit for the subject
SMTP_TIMEOUT = 60
# Properties that decide when an event takes place
TIME_PROPERTIES = {"DTSTART", "DTEND", "DURATION", "RRULE", "RDATE", "EXDATE", "RECURRENCE-ID"}


def _wanted(component, categories):
    if str(component.get("STATUS", "")).upper() == "CANCELLED":
        return False
    if str(component.get("TRANSP", "")).upper() == "TRANSPARENT":
        return False
    if not categories:
        return True
    return any(cat.strip().lower() in categories for cat in _categories(component))


def _times(component, tz):
    """Start and end in UTC. All-day events become 00:00-24:00 local time."""
    start = component.decoded("DTSTART")
    all_day = not isinstance(start, datetime)
    if "DTEND" in component:
        end = component.decoded("DTEND")
    elif "DURATION" in component:
        end = start + component.decoded("DURATION")
    else:
        end = start + timedelta(days=1) if all_day else start

    if all_day:
        start = datetime.combine(start, time(), tzinfo=tz)
        end = datetime.combine(end, time(), tzinfo=tz)
    return _as_utc(start, tz), _as_utc(end, tz)


def _block(component, start, end, fields):
    def text(prop):
        return str(component.get(prop, "")).strip()

    title = " ".join(text("SUMMARY").split())[:MAX_TEXT] if "title" in fields else ""
    title = title or "Private"
    location = " ".join(text("LOCATION").split())[:MAX_TEXT] if "location" in fields else ""
    notes = text("DESCRIPTION") if "notes" in fields else ""

    digest = hashlib.sha256(json.dumps([title, location, notes]).encode()).hexdigest()[:16]
    body = "<br>".join(html.escape(notes).splitlines())
    marker = f"[calsync:{digest}]"
    return {
        "key": f"{start.strftime(KEY_TIME)}-{end.strftime(KEY_TIME)}-{digest}",
        "start": start.strftime("%Y-%m-%dT%H:%M:00"),
        "end": end.strftime("%Y-%m-%dT%H:%M:00"),
        "title": title,
        "location": location,
        "body": f"{body}<br><br>{marker}" if body else marker,
    }


def collect_blocks(calendar_events, categories, fields, tz, window_start, window_end):
    """All wanted occurrences starting in [window_start, window_end), sorted, without duplicates."""
    categories = {cat.strip().lower() for cat in categories}
    blocks = {}
    for item in calendar_events:
        if not item.data:
            raise ValueError("the server returned an event without data")
        cal = icalendar.Calendar.from_ical(item.data)
        components = [c for c in cal.walk("VEVENT") if _wanted(c, categories)]
        if not components:
            continue
        for component in cal.walk("VEVENT"):
            broken = {str(name).upper() for name, _ in component.errors} & TIME_PROPERTIES
            if broken or "DTSTART" not in component:
                raise ValueError(f"cannot read the time of event {component.get('UID')}")

        # Query one day more on both sides: all-day dates have no time zone
        query = recurring_ical_events.of(_sanitize(cal))
        day = timedelta(days=1)
        for occurrence in query.between(window_start - day, window_end + day):
            if not _wanted(occurrence, categories):
                continue
            start, end = _times(occurrence, tz)
            if window_start <= start < window_end:
                block = _block(occurrence, start, end, fields)
                blocks[block["key"]] = block
    return [blocks[key] for key in sorted(blocks)]


def encode_payload(token, window_start, blocks):
    """One line without spaces or HTML characters, so it survives an HTML mail body."""
    payload = {
        "token": token,
        "from": window_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "blocks": blocks,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return f"CALSYNC1:{base64.b64encode(raw).decode('ascii')}:END"


def send_email(smtp, recipient, text):
    message = EmailMessage()
    message["Subject"] = SUBJECT
    message["From"] = smtp.get("from", smtp["username"])
    message["To"] = recipient
    message.set_content(text)

    port = smtp.get("port", 465)
    context = ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(smtp["host"], port, timeout=SMTP_TIMEOUT, context=context)
    else:
        server = smtplib.SMTP(smtp["host"], port, timeout=SMTP_TIMEOUT)
    with server:
        if port != 465:
            server.starttls(context=context)
        server.login(smtp["username"], smtp["password"])
        server.send_message(message)


def _load_state(path):
    try:
        state = json.loads(path.read_text())
        return datetime.fromisoformat(state["sent_at"]), set(state["keys"])
    except FileNotFoundError:
        return None, set()
    except (ValueError, KeyError, TypeError) as e:
        logger.warning(f"⚠️ Ignoring unreadable state file {path}: {e}")
        return None, set()


def _send_reason(state, blocks, window_start, now, resend_after):
    """Why an email is due, or None. Blocks that merely passed are no change."""
    sent_at, old_keys = state
    if sent_at is None:
        return "first export"
    earliest = window_start.strftime(KEY_TIME)
    if {key for key in old_keys if key >= earliest} != {block["key"] for block in blocks}:
        return "events changed"
    if now - sent_at >= resend_after:
        return "regular resend"
    return None


def export_busy(calendar, config, dry_run=False, now=None):
    """Email the current list if it changed or a resend is due. Returns True if an email was due."""
    options = config["busy_export"]
    fields = options.get("fields", list(FIELDS))
    if unknown := set(fields) - set(FIELDS):
        raise ValueError(f"unknown busy_export fields: {', '.join(sorted(unknown))}")
    if options.get("token") in (None, "", "CHANGE-ME"):
        raise ValueError("busy_export needs its own secret 'token'")

    tz = ZoneInfo(config.get("timezone", "Europe/Vienna"))
    now = now or datetime.now(tz)
    today = now.astimezone(tz).date()
    window_start = datetime.combine(today, time(), tzinfo=tz).astimezone(UTC)
    last_day = today + timedelta(days=options.get("window_days", 90))
    window_end = datetime.combine(last_day, time(), tzinfo=tz).astimezone(UTC)

    blocks = collect_blocks(
        calendar.events(), options.get("categories", []), fields, tz, window_start, window_end
    )
    logger.info(f"📤 {len(blocks)} event(s) to mirror until {last_day}")

    state_file = Path(options.get("state_file", "/data/busy_export.json"))
    resend_after = timedelta(days=options.get("resend_days", 7))
    reason = _send_reason(_load_state(state_file), blocks, window_start, now, resend_after)

    if dry_run:
        for block in blocks:
            logger.info(f"💡 [Dry-run] {block['start']}Z to {block['end']}Z: {block['title']}")
        logger.info(f"💡 [Dry-run] {f'Would send an email ({reason})' if reason else 'No email due'}")
        return reason is not None
    if not reason:
        logger.info("⏭️ Nothing changed, no email sent")
        return False

    # Write the new state first and activate it after sending. A folder that is not
    # writable then stops the export, instead of causing a new email on every run.
    pending = state_file.with_name(state_file.name + ".tmp")
    state = {"sent_at": now.astimezone(UTC).isoformat(), "keys": [b["key"] for b in blocks]}
    pending.write_text(json.dumps(state))
    try:
        send_email(options["smtp"], options["to"], encode_payload(options["token"], window_start, blocks))
    except BaseException:
        pending.unlink(missing_ok=True)
        raise
    os.replace(pending, state_file)
    logger.info(f"✅ Email sent ({reason})")
    return True
