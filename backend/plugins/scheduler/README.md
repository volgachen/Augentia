# Scheduler

Sends a message to a session when a time condition is hit: on a recurring
schedule (`cron`) or at a single moment (`once_at`).

- Configured on the **Plugins** page (global settings only). No tools are
  exposed to the model; nothing changes inside a session.
- Standard library only. No extra Python packages.

## Settings

| Field | Meaning |
|---|---|
| `timezone` | IANA name such as `Asia/Shanghai`. Empty = the backend machine's local timezone. An unknown name is accepted when you save (the field is a free string) and then reported on the status card; no schedule runs until it is fixed. |
| `schedules` | A list of schedule objects (below). Edited as JSON on the page. |

Saving checks the **shape** of the settings: required fields, unknown
fields, `enabled` being a boolean, and exactly one of `cron` / `once_at`
per schedule. Those errors are rejected with a message. The **meaning** is
checked when the ticker runs: an unknown timezone or a malformed cron
expression is skipped and listed on the status card, and the other
schedules keep running.

Timezone data: the plugin uses Python's `zoneinfo`, which reads the
operating system's tz database. Windows ships none, so on Windows the plugin
falls back to a built-in table of zones with a fixed UTC offset
(`Asia/Shanghai`, `Asia/Tokyo`, `Asia/Kolkata`, `UTC`, ...). Zones with
daylight saving time (`Europe/Berlin`, `America/New_York`) need the tz
database: install the `tzdata` package into the backend's environment, or
use a fixed-offset zone.

Each schedule object:

| Field | Required | Meaning |
|---|---|---|
| `id` | no | Stable key of the schedule. It is what remembers "this already fired", so keep it fixed; give each schedule its own. Falls back to `name`. |
| `name` | no | Label on the status card and in logs. |
| `enabled` | no | `true` (default) or `false`. A disabled schedule is kept but never fires. |
| `session_id` | **yes** | The session that receives the message. |
| `message` | **yes** | The text sent. |
| `cron` | one of | Five fields `minute hour day-of-month month day-of-week`. |
| `once_at` | one of | One moment, `YYYY-MM-DD HH:MM` or an ISO datetime. |

`cron` and `once_at` are mutually exclusive: exactly one of them is required.

### Cron

Standard 5-field syntax. Accepted in every field: `*`, `*/n`, `a`, `a-b`,
`a-b/n`, and comma lists `a,b,c`. Ranges must go upwards (`9-17`, not
`17-9`). Months and weekdays may be English names (`jan`, `mon`), including
in ranges (`mon-fri`); names are case-insensitive. Weekdays follow cron:
`0` and `7` are both Sunday.

When both day-of-month and day-of-week are restricted (neither is `*`), a
minute matches if **either** matches, as in standard cron. When only one of
them is restricted, the other is unrestricted.

| Expression | Fires |
|---|---|
| `*/15 * * * *` | every 15 minutes |
| `0 9 * * mon-fri` | weekdays at 09:00 |
| `0 0 1 * *` | first day of every month at 00:00 |
| `30 8,18 * * *` | 08:30 and 18:30 every day |
| `0 0 1 * mon` | every Monday **and** the first of every month (union) |

### Once at

`YYYY-MM-DD HH:MM`, `YYYY-MM-DD HH:MM:SS`, or ISO 8601
(`2026-12-31T17:30`). Without an offset the time is in the configured
timezone. A trailing `Z` or an offset such as `+08:00` is honoured and
converted.

A `once_at` schedule whose moment is in the past when the service starts
never fires (there is no catch-up). It stays in the list; remove it when you
no longer need the record.

## How it runs

The global `ticker` service wakes at every minute boundary, reads the clock
in the configured timezone, and for every enabled schedule whose condition
matches the current minute sends `message` to `session_id` through the
plugin API (`ctx.sessions.send`). Saving the settings restarts the service,
so changes apply within seconds.

- **No catch-up.** Only the current minute is checked. Times missed while
  the backend was down are not replayed.
- **Once per schedule per minute, across restarts.** Every delivery is
  recorded in `plugin_data/scheduler/fired_state.json` as
  `(schedule key, minute)`. The most recent 2000 entries are kept. A restart
  in the same minute, or a settings change, does not resend.
- **One failing schedule never stops the others.** An invalid schedule is
  skipped and listed on the status card; a delivery that fails (for example
  the session was closed) is logged and shown, and the ticker keeps running.

## Status card

The plugin page shows the number of active schedules, the timezone, one line
per schedule (`on`/`off`, its condition, the target session), invalid
schedules with the reason, and the most recent deliveries or failures.

## Example

```json
{
  "timezone": "Asia/Shanghai",
  "schedules": [
    {
      "id": "standup",
      "name": "Morning brief",
      "session_id": "3f2a9c1e-5b7d-4e0a-9c21-7d4e8f1a2b3c",
      "message": "Summarize today's plan and open questions.",
      "cron": "0 9 * * mon-fri"
    },
    {
      "name": "One-off reminder",
      "session_id": "3f2a9c1e-5b7d-4e0a-9c21-7d4e8f1a2b3c",
      "message": "The release window is open.",
      "once_at": "2026-12-31 17:30"
    }
  ]
}
```

## Files

`backend/plugins/scheduler/`:

| File | Contents |
|---|---|
| `plugin.json` | Manifest and the settings schema. |
| `plugin.py` | The plugin: settings validation, the `ticker` service, de-duplication, status card. |
| `schedule.py` | Time matching only: cron parsing, `once_at` parsing, timezone helpers. |

Data: `plugin_data/scheduler/fired_state.json`.

## Tests

From `backend/`: `python scripts/test_plugin_scheduler.py` (offline, no
server, no model).
