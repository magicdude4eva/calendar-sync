"""Tests for --export-busy: selection, payload, change detection and email."""

import base64
import json
import sys
from datetime import date, datetime, timedelta
from email import message_from_bytes, policy
from types import SimpleNamespace

import pytest

import busy_export
import calendar_sync
from conftest import TZ, make_ics, vevent

NOW = datetime(2027, 3, 1, 12, 0, tzinfo=TZ)
WORK = "CATEGORIES:Work-Block"


def at(day, hour=10, month=3):
    return datetime(2027, month, day, hour, tzinfo=TZ)


class Source:
    """A calendar whose events are raw ICS resources."""

    def __init__(self, *resources):
        self.resources = list(resources)

    def events(self):
        return [SimpleNamespace(data=data) for data in self.resources]


def event(summary="Car", start=None, end=None, extra=WORK, **kwargs):
    start = start or at(10)
    return make_ics(vevent(summary, start, end or start + timedelta(hours=1), extra=extra, **kwargs))


@pytest.fixture
def config(tmp_path):
    return {
        "timezone": "Europe/Vienna",
        "busy_export": {
            "categories": ["Work-Block"],
            "state_file": str(tmp_path / "state.json"),
            "token": "secret",
            "to": "me@work.example",
            "smtp": {"host": "smtp.example", "username": "me@home.example", "password": "p"},
        },
    }


@pytest.fixture
def outbox(monkeypatch):
    """Record emails instead of sending them. Set outbox.error to fail."""

    class Outbox(list):
        error = None

    box = Outbox()

    class FakeSMTP:
        def __init__(self, host, port, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def login(self, username, password):
            pass

        def send_message(self, message):
            if box.error:
                raise box.error
            box.append(message.as_bytes())

    monkeypatch.setattr(busy_export.smtplib, "SMTP_SSL", FakeSMTP)
    return box


def payload(raw):
    """Decode an email the way the flow does."""
    body = message_from_bytes(raw, policy=policy.default).get_content()
    return json.loads(base64.b64decode(body.split("CALSYNC1:")[-1].split(":END")[0]))


def run(source, config, outbox, now=NOW):
    """Export and return the blocks of the email, or None if none was sent."""
    count = len(outbox)
    busy_export.export_busy(source, config, now=now)
    return payload(outbox[-1])["blocks"] if len(outbox) > count else None


def test_email_carries_details_token_and_window(config, outbox):
    source = Source(event("Zahnarzt 🦷", extra=f"{WORK}\nLOCATION:Graz\nDESCRIPTION:a <b> & c\\nline 2"))
    [block] = run(source, config, outbox)
    data = payload(outbox[0])
    assert data["token"] == "secret"
    assert data["from"] == "2027-02-28T23:00:00Z"
    digest = block["key"].split("-")[2]
    assert block == {
        "key": f"202703100900-202703101000-{digest}",
        "start": "2027-03-10T09:00:00",
        "end": "2027-03-10T10:00:00",
        "title": "Zahnarzt 🦷",
        "location": "Graz",
        "body": f"a &lt;b&gt; &amp; c<br>line 2<br><br>[calsync:{digest}]",
    }


def test_long_list_survives_email_encoding(config, outbox):
    source = Source(*(event(f"Event {i}", at(10) + timedelta(hours=i)) for i in range(150)))
    assert len(run(source, config, outbox)) == 150


def test_only_wanted_events_are_selected(config, outbox):
    source = Source(
        event("match", extra="CATEGORIES:Other,work-block"),
        event("other category", extra="CATEGORIES:Other"),
        event("no category", extra=""),
        event("free", extra=f"{WORK}\nTRANSP:TRANSPARENT"),
        event("cancelled", extra=f"{WORK}\nSTATUS:CANCELLED"),
        event("yesterday", datetime(2027, 2, 28, 10, tzinfo=TZ)),
        event("too far", at(10, month=7)),
    )
    assert [b["title"] for b in run(source, config, outbox)] == ["match"]


def test_without_categories_every_event_counts(config, outbox):
    del config["busy_export"]["categories"]
    assert len(run(Source(event("a", extra=""), event("b")), config, outbox)) == 2


def test_recurring_event_across_dst_with_moved_and_cancelled_occurrence(config, outbox):
    rule = f"{WORK}\nRRULE:FREQ=WEEKLY;COUNT=4\nEXDATE;TZID=Europe/Vienna:20270322T100000"
    master = "\n".join([
        "BEGIN:VEVENT", "UID:gym", "DTSTART;TZID=Europe/Vienna:20270315T100000",
        "DTEND;TZID=Europe/Vienna:20270315T110000", "SUMMARY:Gym", rule, "END:VEVENT",
    ])
    moved = "\n".join([
        "BEGIN:VEVENT", "UID:gym", "RECURRENCE-ID;TZID=Europe/Vienna:20270405T100000",
        "DTSTART;TZID=Europe/Vienna:20270406T140000", "DTEND;TZID=Europe/Vienna:20270406T150000",
        "SUMMARY:Gym", WORK, "END:VEVENT",
    ])
    blocks = run(Source(make_ics(master, moved)), config, outbox)
    # Summer time starts on 28 March: 10:00 local is 09:00 UTC before and 08:00 UTC after
    assert [b["start"] for b in blocks] == [
        "2027-03-15T09:00:00", "2027-03-29T08:00:00", "2027-04-06T12:00:00",
    ]


def test_all_day_events_cover_local_days(config, outbox):
    source = Source(
        event("today", date(2027, 3, 1), date(2027, 3, 2), all_day=True),
        event("dst weekend", date(2027, 3, 27), date(2027, 3, 29), all_day=True),
    )
    assert [(b["start"], b["end"]) for b in run(source, config, outbox)] == [
        ("2027-02-28T23:00:00", "2027-03-01T23:00:00"),
        ("2027-03-26T23:00:00", "2027-03-28T22:00:00"),
    ]


def test_fields_limit_what_is_sent(config, outbox):
    config["busy_export"]["fields"] = ["location"]
    source = Source(event("Secret", extra=f"{WORK}\nLOCATION:Graz\nDESCRIPTION:hidden"))
    [block] = run(source, config, outbox)
    assert (block["title"], block["location"]) == ("Private", "Graz")
    assert "Secret" not in json.dumps(block) and "hidden" not in json.dumps(block)


def test_unchanged_list_sends_nothing(config, outbox):
    source = Source(event())
    assert run(source, config, outbox)
    assert run(source, config, outbox) is None


@pytest.mark.parametrize("changed", [
    event("Car 2"),
    event(start=at(11)),
    event(extra=f"{WORK}\nLOCATION:Graz"),
    event(extra=f"{WORK}\nDESCRIPTION:note"),
])
def test_any_change_sends_a_new_list(config, outbox, changed):
    run(Source(event()), config, outbox)
    assert len(run(Source(changed), config, outbox)) == 1


def test_deleted_event_sends_an_empty_list(config, outbox):
    run(Source(event()), config, outbox)
    assert run(Source(), config, outbox) == []


def test_passing_time_alone_sends_nothing_until_resend(config, outbox):
    source = Source(event("soon", at(2)), event("later"))
    run(source, config, outbox)
    assert run(source, config, outbox, NOW + timedelta(days=3)) is None
    assert [b["title"] for b in run(source, config, outbox, NOW + timedelta(days=7))] == ["later"]


@pytest.mark.parametrize("bad", [
    None,
    make_ics(f"BEGIN:VEVENT\nUID:x\nSUMMARY:no start\n{WORK}\nEND:VEVENT"),
    make_ics(f"BEGIN:VEVENT\nUID:x\nDTSTART:garbage\nSUMMARY:bad\n{WORK}\nEND:VEVENT"),
    event("bad rule", extra=f"{WORK}\nRRULE:FREQ=NONSENSE"),
])
def test_unreadable_event_sends_nothing(config, outbox, bad):
    with pytest.raises(Exception):
        run(Source(event(), bad), config, outbox)
    assert outbox == []


def test_smtp_error_is_retried_on_the_next_run(config, outbox, tmp_path):
    outbox.error = OSError("down")
    with pytest.raises(OSError):
        run(Source(event()), config, outbox)
    assert list(tmp_path.iterdir()) == []
    outbox.error = None
    assert run(Source(event()), config, outbox)


def test_unwritable_state_sends_nothing(config, outbox, tmp_path):
    config["busy_export"]["state_file"] = str(tmp_path / "missing" / "state.json")
    with pytest.raises(OSError):
        run(Source(event()), config, outbox)
    assert outbox == []


def test_state_file_holds_no_details(config, outbox, tmp_path):
    run(Source(event("Secret", extra=f"{WORK}\nLOCATION:Graz")), config, outbox)
    state = (tmp_path / "state.json").read_text()
    assert "Secret" not in state and "Graz" not in state


def test_dry_run_sends_and_saves_nothing(config, outbox, tmp_path):
    assert busy_export.export_busy(Source(event()), config, dry_run=True, now=NOW)
    assert outbox == [] and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("option", [{"token": "CHANGE-ME"}, {"token": ""}, {"fields": ["tittle"]}])
def test_invalid_config_sends_nothing(config, outbox, option):
    config["busy_export"].update(option)
    with pytest.raises(ValueError):
        run(Source(event()), config, outbox)
    assert outbox == []


@pytest.mark.parametrize("source_url, expected", [(None, "main"), ("https://dav.example/work", "work")])
def test_cli_exports_from_the_configured_calendar(monkeypatch, tmp_path, config, outbox, source_url, expected):
    start = datetime.now(TZ) + timedelta(days=5)
    calendars = {
        "https://dav.example/cal": Source(event("main", start)),
        "https://dav.example/work": Source(event("work", start)),
    }
    for url, cal in calendars.items():
        cal.url = url
    client = SimpleNamespace(calendar=lambda url: calendars[url])
    monkeypatch.setattr(calendar_sync, "DAVClient", lambda *a, **k: client)
    config.update(caldav_url="https://dav.example/cal", username="u", password="p")
    if source_url:
        config["busy_export"]["caldav_url"] = source_url
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    monkeypatch.setattr(sys, "argv", ["calendar_sync.py", "--export-busy", "--config", str(path)])
    assert calendar_sync.main() == 0
    assert [b["title"] for b in payload(outbox[0])["blocks"]] == [expected]

    outbox.error = OSError("down")
    (tmp_path / "state.json").unlink()
    assert calendar_sync.main() == 1


def test_cli_source_calendar_may_be_on_another_host(monkeypatch, tmp_path, config):
    """Uses the real DAVClient (no request is made): it rejects calendars of a foreign host."""
    config.update(caldav_url="https://dav-sso.example/caldav/a", username="u", password="p")
    config["busy_export"]["caldav_url"] = "https://dav.example/caldav/b"
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    used = []
    monkeypatch.setattr(calendar_sync, "export_busy", lambda source, *a, **k: used.append(str(source.url)))
    monkeypatch.setattr(sys, "argv", ["calendar_sync.py", "--export-busy", "--config", str(path)])
    assert calendar_sync.main() == 0
    assert [url.rstrip("/") for url in used] == ["https://dav.example/caldav/b"]
