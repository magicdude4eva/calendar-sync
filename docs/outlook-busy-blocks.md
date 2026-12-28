# Design: private events in Outlook

Status: `--export-busy` is implemented and covered by unit tests. The flow was tested by hand with a
sample event, and with real emails for a new and a changed event (mailbox.org, 2026-12-28).

## Goal

Events with a chosen category in the private CalDAV calendar block the same time in a
Microsoft 365 work calendar. The owner sees title, location and notes in Outlook. The event is
marked private, so colleagues only see that the time is taken.

```
CalDAV calendar -> calendar-sync -> email -> Power Automate flow -> Outlook calendar
```

## Main decision: send the full list, not single changes

Each email holds every block in the coming window. The flow creates what is missing and
deletes what is no longer listed.

- A lost email is repaired by the next one.
- No Outlook event IDs have to be stored.
- A moved event is one delete and one create, so no update step is needed.
- The block's identity (`key`) is its UTC start and end plus a hash of title, location and notes.
  Any change to one of them gives a new key, so the old event is replaced.
- The hash is also written at the end of the Outlook event's notes as `[calsync:<hash>]`, so the
  flow can recognise the event later.

## Email

Plain text, fixed subject `[calsync] busy blocks`, one line in the body:

```
CALSYNC1:<base64 of the JSON>:END
```

Base64 has no spaces or HTML characters, so the flow can cut it out of a text or HTML body.

```json
{
  "token": "<shared secret>",
  "from": "2027-01-10T23:00:00Z",
  "blocks": [
    {"key": "202701120800-202701120900-1f3a9c0b7d2e4f56",
     "start": "2027-01-12T08:00:00", "end": "2027-01-12T09:00:00",
     "title": "Car service", "location": "Garage, Main St 1",
     "body": "Bring the service book<br><br>[calsync:1f3a9c0b7d2e4f56]"}
  ]
}
```

`body` is HTML: calendar-sync escapes the notes and adds the marker. All times are UTC. `from` is today 00:00 local time; the flow never touches blocks before it.

## calendar-sync change

New option `--export-busy` (works with `--dry-run`) and an optional config section:

```json
"busy_export": {
  "caldav_url": "https://dav.mailbox.org/caldav/...",
  "categories": ["Work-Block"],
  "fields": ["title", "location", "notes"],
  "window_days": 90,
  "resend_days": 7,
  "state_file": "/data/busy_export.json",
  "token": "<long random value>",
  "to": "you@work.example",
  "smtp": {"host": "smtp.mailbox.org", "port": 465,
           "username": "...", "password": "<app password>", "from": "..."}
}
```

`caldav_url` defaults to the main one. Without `categories`, every event in that calendar
counts, which allows a separate "Work-Block" calendar instead of categories. `fields` limits what
is sent; without `title` the event is called `Private`.

1. Read the source calendar. On any read or parse error, stop and send nothing: an incomplete
   list would delete valid blocks.
2. Expand recurring events, reusing `feed_occurrences()`.
3. Keep matching categories. Skip `STATUS:CANCELLED` and `TRANSP:TRANSPARENT` (shown as free).
4. Turn all-day events into timed blocks, 00:00 to 24:00 local time. The flow then has one event
   type and no all-day time zone shift.
5. Build UTC blocks with the chosen fields and the key, sort them and drop identical ones.
6. Compare with the last sent list, ignoring blocks that are now before `from`. Send if it
   differs, or if the last email is older than `resend_days`.
7. Save the new state only after the SMTP server accepted the email.

The weekly resend repairs missed emails and keeps the flow active: Microsoft may turn off a flow
that has not been triggered for 90 days.

`docker-compose.yml` needs a writable `./data:/data` volume. The state holds keys
only (times and hashes), no titles.

### Tests

Category match, recurring event with a moved and a cancelled occurrence, DST change, all-day and
multi-day events, free/cancelled events, unchanged list sends nothing, passing time alone sends
nothing, weekly resend, read error sends nothing, SMTP error keeps the old state, a changed title,
location or note changes the key, notes are HTML-escaped, a field left out of `fields` is not sent,
no titles in the state file, dry run sends and saves nothing.

## Flow

Uses the Office 365 Outlook connector (Standard) and built-in actions.

| # | Action (rename it as shown) | Settings |
|---|---|---|
| 1 | Trigger **When a new email arrives (V3)** | From: private address. Subject Filter: `[calsync]`. Include Attachments: No. Settings: Concurrency on, 1 |
| 2 | Compose **Payload** | `json(base64ToString(first(split(last(split(triggerOutputs()?['body/body'], 'CALSYNC1:')), ':END'))))` |
| 3 | Condition | `outputs('Payload')?['token']` is equal to the token. Everything below goes under **If yes** |
| 4 | **Get events (V4)** | Calendar: Calendar. Filter Query: see below |
| 5 | Filter array **Ours** | From: `outputs('Get_events_(V4)')?['body/value']`. Condition (advanced): `@contains(item()?['categories'], 'calsync')` |
| 6 | Select **Existing** | From: `body('Ours')`. Map (text mode): existing key, see below |
| 7 | Select **Wanted** | From: `outputs('Payload')?['blocks']`. Map (text mode): `item()?['key']` |
| 8 | Filter array **To create** | From: `outputs('Payload')?['blocks']`. `@not(contains(body('Existing'), item()?['key']))` |
| 9 | Filter array **To delete** | From: `body('Ours')`. `@not(contains(body('Wanted'), <existing key>))` |
| 10 | Apply to each `body('To_create')` -> **Create event (V4)** | Subject, Location, Body, Start and End from the item (`title`, `location`, `body`, `start`, `end`), Time zone `(UTC) Coordinated Universal Time` (not `UTC-02`), Show as busy, **Sensitivity private**, Categories `calsync`, Is reminder on: No |
| 11 | Apply to each `body('To_delete')` -> **Delete event (V2)** | Id: `item()?['id']` |
| 12 | Delete the triggering email | Message Id from the trigger. Only after steps 10 and 11 succeeded |

Filter Query for step 4:

```
start/dateTime ge '@{outputs('Payload')?['from']}' and categories/any(c:c eq 'calsync')
```

Existing key for steps 6 and 9:

```
concat(formatDateTime(item()?['start'], 'yyyyMMddHHmm'), '-', formatDateTime(item()?['end'], 'yyyyMMddHHmm'), '-',
  first(split(last(split(item()?['body'], '[calsync:')), ']')))
```

Step 5 repeats the category check on purpose: the flow must never delete an event it did not
create, even if the server-side filter is ignored.

## Security and privacy

- Sender addresses can be forged, so the token decides. Its worst-case misuse is adding or removing
  `calsync` blocks. The token is visible in the work mailbox and in the flow's run history.
- **Private is a display setting, not encryption.** Colleagues with normal calendar access see only
  a private appointment. Delegates allowed to see private items, and administrators with mailbox
  access, can read the details.
- The details also pass through the work mailbox by email. Base64 is not encryption. Step 12
  removes the email from the inbox, but it can remain in Deleted Items, backups or archives.
- Turn on **Secure inputs/outputs** for the trigger and all steps that handle the details, so they
  do not appear in the flow's run history. Turn it on after testing, because it hides debug data.
- For a sensitive event, use a neutral title and leave the notes empty, or limit `fields`.
- Get the employer's OK for an automated flow fed by private email.

## To test before or during implementation

1. The work tenant allows both connector actions and receives the email outside Junk.
2. A category set in the mailbox.org web calendar arrives over CalDAV. Fallback: separate calendar.
3. Get events (V4) accepts the category filter, returns all matches and returns UTC times.
   Otherwise blocks would be duplicated or recreated.
4. Two runs with the same list: the second creates and deletes nothing. This also proves that
   Outlook keeps the `[calsync:...]` marker in the notes.
5. A colleague sees the time as taken but no title, location or notes.

## Order and rollback

Test the flow by hand with a sample email, then build the export, then a dry run, then one real
test event, then schedule it on the NAS.

Rollback: turn off the flow, remove `--export-busy` from the schedule and delete the events with
category `calsync` in Outlook. The private calendar is only ever read.
