# Plan: state, timing and time windows in the rule engine

**Status:** implemented on 2026-12-10, after the owner's "Start
implementation.": Phases 0 to 4 and item 1 of Phase 5, tested in software.
Not yet run on hardware and not yet on `block`; item 2 of Phase 5 is not
done. §11 is the record: what was built, where it differs from the wording
below, what was checked and how, and what is left. The plan itself, with
all eight decisions settled (§9), is kept below as it was written. It
follows the recommendation in
[../rule-hysteresis-timeouts-evaluation.md](../rule-hysteresis-timeouts-evaluation.md)
(Option A). Owner, 2026-12-10: "Plan an extension to the system as
rocommended." Owner, later the same day: "Add schedule improvements to the
plan so that things like "presence light only at night" could be
implemented." That second request added time windows, sun times and the
schedule repairs (§3.4, §3.5, Phases 3 and 4) and moved "time windows" out
of the left-out list. Owner, on where the sun times get their place from:
"latitude and longitude can part of some settings"; so the location is a
controller setting, set by an admin (§3.4), and the plan does not wait for
it. Owner on where that setting is edited (decision D8): "A general
settings page."; so Phase 4 adds a Settings page (§3.8). Owner on the
other seven decisions, after seeing them listed with the default the plan
assumed for each: "Gi with the plan assumptions." So D1 to D7 stand as
assumed.

## 1. Goal and limits

Give a rule four things it lacks:

1. comparisons above and below a number;
2. a remembered on/off state, which is what hysteresis is;
3. timers: an on-delay, an off-delay and a cooldown;
4. a time window it is limited to, with clock times or sunrise and sunset
   as its bounds.

"The hall route follows presence, stays on five minutes after, and only at
night" becomes one rule instead of two rules and a sequence with no way to
say "night", and it comes back correctly after a controller restart.

The line this plan holds: **conditioning and timing of one input,
optionally limited to a time window, and nothing else.** No second input as
a condition, no variables or templates (§10). A behaviour that needs those
is a reason to bridge to Home Assistant, not to grow the engine.

## 2. What a rule can say afterwards

Every new field is optional and is written to `controller.yaml` only when
set, so existing rules load, behave (with the one exception in §7) and save
as they do now.

| Field | On | Meaning | Default |
| --- | --- | --- | --- |
| `comparison: gt`, `ge`, `lt`, `le` | input trigger | Above, at or above, below, at or below `value` (numbers only) | |
| `release` | `input_state` trigger with an ordering comparison | Second threshold: once the condition is true it stays true until the value passes `release` going back | none: no hysteresis |
| `for_s` | `input_state` trigger | Seconds the condition must hold without a break before the rule turns on | 0 |
| `hold_s` | `input_state` trigger | Seconds the rule stays on after the condition ends; the condition returning cancels the wait | 0 |
| `exit_actions` | rule with an `input_state` or `time_window` trigger | Actions run when the rule turns off | none |
| `cooldown_s` | `input_change` trigger | After firing, further matches are ignored for this many seconds | 0 |
| `during` | rule with an input trigger | A time window (below); outside it the rule's condition counts as false | none: always |
| `type: time_window` | trigger | The window is the condition: the rule is on while the time is inside it | |
| `at`, `offset_min` | `schedule` trigger | `at: sunrise` or `at: sunset`, shifted by `offset_min` minutes, in place of `cron` | |
| `stale_s` (Phase 5) | `input_state` trigger | If the trigger's device has been unreachable this long, the condition counts as false | none: keep the last value |

A time window, wherever it appears, has the same keys:

| Key | Meaning |
| --- | --- |
| `from`, `to` | A clock time `"HH:MM"` in the controller's local time, or `sunrise` or `sunset` |
| `from_offset_min`, `to_offset_min` | Minutes added to a sunrise or sunset bound; may be negative |
| `days` | Optional list of day names. A window belongs to the day it starts on: `22:00` to `06:00` on `fri` runs from Friday evening into Saturday morning |

The `_s` and `_min` suffixes follow the radar source's `near_m` and `far_m`.

```yaml
location:                  # a controller setting, needed only for sunrise
  latitude: 0.0            # and sunset; degrees. Set here or by an admin
  longitude: 0.0           # on the Settings page; one decimal is enough

rules:
  # Presence light, only at night. Today: two rules, a sequence, and no way
  # to say "night".
  - name: Hall light follows presence at night
    during: {from: sunset, to: sunrise}
    trigger:
      type: input_state
      sink_id: <radar source id>
      input_id: 0          # presence
      comparison: eq
      value: true
      for_s: 1             # ignore blips shorter than this
      hold_s: 300          # stay on this long after presence ends
    actions:
      - {type: enable_route, target_id: hall}
    exit_actions:
      - {type: disable_route, target_id: hall}

  # The same with clock times, on weekdays.
  #   during: {from: "22:00", to: "06:00", days: [mon, tue, wed, thu, fri]}

  # A span of time as one rule. A controller restart at 21:00 turns it on;
  # two cron rules ("on at sunset", "off at 23:30") would have missed it.
  - name: Porch light in the evening
    trigger: {type: time_window, from: sunset, from_offset_min: -20, to: "23:30"}
    actions:
      - {type: enable_route, target_id: porch}
    exit_actions:
      - {type: disable_route, target_id: porch}

  # A moment tied to the sun.
  - name: Blinds sequence at sunrise
    trigger: {type: schedule, at: sunrise, offset_min: 15}
    actions:
      - {type: start_sequence, target_id: morning}

  # Hysteresis: on below 20, off again only above 30. Illustration only:
  # no device has an ambient-light input today.
  - name: Evening light
    trigger:
      type: input_state
      sink_id: <sink id>
      input_id: 1          # ambient
      comparison: lt
      value: 20
      release: 30
    actions:
      - {type: set_control, target_id: porch, control_id: brightness, value: 200}
    exit_actions:
      - {type: set_control, target_id: porch, control_id: brightness, value: 0}

  # Long press: the on-delay does it.
  - name: Long press starts the show
    trigger: {type: input_state, sink_id: <sink id>, input_id: 0,
              comparison: eq, value: true, for_s: 1}
    actions:
      - {type: start_sequence, target_id: show}

  # Cooldown on an edge rule.
  - name: Touch flashes, at most every 10 s
    trigger: {type: input_change, sink_id: <ring id>, input_id: 2,
              comparison: changed_to, value: true, cooldown_s: 10}
    actions:
      - {type: start_sequence, target_id: flash}
```

Two notes on values:

- The radar's `distance` input reads 0 with nobody there, so `lt 150` would
  be true in an empty room. Distance bands stay on the `zone` input, which
  already has hysteresis in the source; `distance` is also sent at most
  twice a second in 10 cm steps.
- An unquoted clock time in YAML is not always a string: PyYAML 6.0.3 reads
  `22:00` as the integer 1320 and `9:30` as 570, while `06:00` stays text
  (checked 2026-12-10). The loader therefore also accepts an integer as
  minutes since midnight, and the controller always writes times quoted.

## 3. Semantics

### 3.1 The condition

For a trigger and the input's current value `v`:

| Comparison | True when |
| --- | --- |
| `eq`, `changed_to` | `v == value` (as today) |
| `ne`, `changed_from` | `v != value` (as today) |
| `gt`, `ge`, `lt`, `le` | `v` is a number (not a boolean) and passes the comparison |

With `release` on `gt`/`ge`: once true, the condition stays true until
`v < release`. On `lt`/`le`: until `v > release`. `release` must lie on the
"letting go" side of `value` (at or below it for `gt`/`ge`, at or above for
`lt`/`le`); anything else is rejected when the rule is saved. When the
previous state is not known (first value after a start) and `v` is inside
the band, the condition starts false.

The condition is **unknown** when the input has no value yet, or the value
is not a number for an ordering comparison. Unknown changes nothing: no
transition, no timer; logged once per rule.

With `during`, the condition is false whenever the time is outside the
window, whatever the input says (§3.4).

### 3.2 Level rules: `input_state` and `time_window`

A level rule is on or off. `actions` run when it turns on, `exit_actions`
when it turns off.

| State | Event | Next state | Effect |
| --- | --- | --- | --- |
| off | condition true, `for_s` = 0 | on | run `actions` |
| off | condition true, `for_s` > 0 | waiting to turn on | start the `for_s` timer |
| waiting to turn on | condition false | off | cancel the timer |
| waiting to turn on | timer ends | on | run `actions` |
| on | condition false, `hold_s` = 0 | off | run `exit_actions` |
| on | condition false, `hold_s` > 0 | waiting to turn off | start the `hold_s` timer |
| waiting to turn off | condition true | on | cancel the timer; run nothing |
| waiting to turn off | timer ends | off | run `exit_actions` |

A blip of the condition shorter than `for_s` never turns the rule on. While
the rule is on or waiting to turn off, the condition coming back does not
run `actions` again, so `hold_s` is also the retrigger guard for level
rules.

**At start, on enable and after an edit** a rule has no state. The first
known value decides: condition true is handled as "off, condition true"
(so `for_s` applies and `actions` run); condition false is handled as "on,
condition false" (the full `hold_s` runs, then `exit_actions`). This is how
a controller restart in the middle of a hold recovers without saved timers:
at worst things stay on one `hold_s` longer. `enable_route`,
`disable_route` and `set_control` are safe to repeat (the router ignores an
enable of an enabled route).

**Disabling or deleting** a rule cancels its timers and runs nothing; what
it switched stays as it is.

### 3.3 Edge rules: `input_change`

Unchanged for the four existing comparisons. With an ordering comparison an
edge rule fires on a crossing: the new value passes the comparison and the
old one did not (an unknown old value counts as "did not", as `changed_to`
does today). There is no `release` on edge rules; hysteresis is a level
rule with `actions` only.

With `cooldown_s`, a match within that many seconds of the rule's last
firing is dropped. With `during`, a match outside the window is dropped.

### 3.4 Time windows

A window is a function of the current local time, never a pair of events.
That is the point of it: nothing can be missed by a restart, a stalled
loop or a clock change, because the engine asks "is it inside now?" rather
than waiting to be told "it began".

- **Inside or outside.** Each bound resolves to a time of day for a given
  date. A window that does not run past midnight is inside from `from` to
  `to` on that date, and is empty on a date where `from` is not before
  `to`. A window that runs past midnight is inside from `from` until
  midnight, and from midnight until `to` as the tail of the previous day's
  window.
- **Past midnight or not** is decided once, from the bounds as written,
  with sunrise counted as 06:00 and sunset as 18:00. So `sunset` to
  `sunrise` and `"22:00"` to `"06:00"` run past midnight; `sunrise` to
  `sunset` and `sunset` to `"23:30"` do not. On a midsummer day in the far
  north when the sun sets after 23:30, `sunset` to `"23:30"` is empty
  rather than nearly a day long.
- **`from` equal to `to`** as written is rejected when the rule is saved.
- **When it is evaluated.** At every input event, for the rule the event
  concerns; and on the scheduler's pass every 30 s, for every rule with a
  window. A window therefore opens and closes within 30 s of its bound,
  the same resolution schedule triggers have.
- **With a level rule** the window is part of the condition (§3.1). When it
  opens while the input condition already holds, the rule turns on (after
  `for_s`). When it closes while the rule is on, the condition is false:
  `hold_s` runs, then `exit_actions` (decision D6).
- **`time_window` as a trigger** is a level rule whose whole condition is
  the window: `actions` when it opens, `exit_actions` when it closes, and
  the start-up rule of §3.2 puts it in the right state after a restart.
  `for_s` and `hold_s` do not apply to it.
- **Clock changes.** Windows follow the wall clock: `"22:00"` to `"06:00"`
  is an hour longer on the night the clocks go back and an hour shorter
  when they go forward.

**Sunrise and sunset** are computed on the controller from the location
and the date; nothing is fetched from the network. Where the sun does not
rise or does not set on a date, a bound has no time that day: a `sunset` to
`sunrise` window is then inside all day in the polar night and empty under
the midnight sun.

**The location is a controller setting**: latitude and longitude in
degrees, kept in `controller.yaml` as `location:` beside `device:`, `web:`
and `discovery:`, and edited by an admin on the Settings page (§3.8). It
takes effect at once. The time zone stays the host's.

- A rule that needs the sun while no location is set is kept and shown as
  "needs a location"; its condition is unknown, so it does nothing. It
  starts working when the location is set, without a restart. It is not
  refused or dropped: a rule the engine drops at load disappears from the
  file at the next "Save Config", which is what happens today to a rule
  that fails to load.
- One decimal place is enough: 0.1° of longitude moves the sun times by
  24 s, well inside the 30 s resolution.
- The coordinates are readable by an admin only. The computed sunrise and
  sunset times are shown on the Rules page to anyone who can see it, which
  with `public_read` on includes someone on the network who is not logged
  in.

### 3.5 Schedule moments: repairs and sun times

`schedule` triggers stay what they are, a moment in time, with four repairs
and one addition.

| Today | After |
| --- | --- |
| Only the current minute is checked, every 30 s. A pass that runs late (a stalled loop) skips a time for good | Each pass checks every local minute since the previous pass, up to a bound (`SCHEDULE_CATCH_UP_MAX_S`, proposed 300 s), so a late pass still fires |
| The "already fired" key is the epoch minute: on the night the clocks go back, a time in the repeated hour fires twice; a time in the hour skipped in spring never fires | The key is the local wall-clock minute, so the repeated hour fires once. A time inside the skipped hour fires at the first minute after the jump |
| The form builds `minute hour * * *` only. A hand-written cron such as `*/10 * * * *` is shown as "At 00:00 daily", and saving it from the form replaces it (read from the page script, not tried in a browser) | The form has three kinds of moment: a time, sunrise or sunset with an offset, and "cron" as text. A cron it cannot show as a time stays text and is saved back unchanged; the rule's words show it as written |
| Jitter is shown as "±N m" but only ever delays | Shown as "up to N min later" |
| Day of week in a cron is a number with 0 = Monday, where standard cron has 0 = Sunday | Day names (`mon` to `sun`) are accepted in that field and used whenever the controller writes one. The numbers keep their present meaning, so no saved rule changes; the example config states it |
| | `at: sunrise` or `at: sunset` with `offset_min`, in place of `cron`; `days` and `jitter_minutes` apply as before |

A time that passes while the controller is not running is still not made
up afterwards: a moment is a moment. A state that must be right after a
restart ("on from sunset to 23:30") is a `time_window` rule, which is.

### 3.6 Clocks, timers, ordering

- `for_s`, `hold_s` and `cooldown_s` run on the event loop's monotonic
  clock (`loop.time()`, `loop.call_later`), so wall-clock steps do not move
  them.
- Windows and schedule moments use local wall-clock time, read through one
  injectable function so tests can set it.
- Per rule, the two action lists run one list at a time, in the order the
  state changes happened. A slow `set_control` (5 s timeout) cannot let
  `exit_actions` overtake `actions`.
- All per-rule state lives on the event loop. Input events, timers and the
  scheduler already run there (`ControlClient` calls its handler from the
  reader task). Rule edits come from web threads; they post the reset of a
  rule's state to the loop with `call_soon_threadsafe`.

### 3.7 Unreachable devices (Phase 5)

Today the controller keeps an input's last value for as long as it runs.
With `stale_s`, a level rule treats the condition as false once its device
has been offline, or its input connection down, for that long; `hold_s`
then runs as usual. Without `stale_s` nothing changes. How long it takes to
notice: the controller marks a device offline after 5 failed health checks
(interval 10 s from `cli.py`) or when its mDNS record goes; the input
manager retries a dropped source connection every 5 s (`SOURCE_RETRY_S`).

### 3.8 The Settings page (Phase 4)

The controller has no settings page today: its settings are
`controller.yaml`, edited by hand and read at start. Phase 4 adds a general
one, admin-only, linked in the navigation for admins. The location is its
first editable setting; the page is built so that the next one is an entry
in a table of settings, not a new page or endpoint.

- **What it shows.** One editable section, Location. Below it, read-only,
  the settings the controller is running with: device name, display name
  and description; web host, port, TLS mode, public read, whether
  authentication is on; the discovery intervals; the logging level. Each
  carries the note that it is set in `controller.yaml` and read at start.
  No password hash, token hash or key is shown.
- **Saving.** A change applies at once and is written to `controller.yaml`
  in the same step, touching only that setting's own key; there is no
  second "Save Config" to remember. Unsaved routes and rules are not
  written by it. The file is rewritten the way "Save Config" rewrites it
  today, which drops hand-written comments. If the controller was started
  without a config file, the change holds until the next restart and the
  page says so.
- **What it will never edit.** Users, tokens, password hashes, TLS files
  and the bind address and port stay in the file. A page that can change
  who may log in is the page an attacker wants, and the project keeps
  those behind access to the host.
- **Candidates for later, not part of this plan:** the logging level
  (could apply at once), display name and description (needs the mDNS
  record sent again), the discovery intervals and `public_read` (read at
  start today).

## 4. Changes by file

| File | Change |
| --- | --- |
| `src/ltp_controller/rules.py` | `ComparisonOp` gains `gt`, `ge`, `lt`, `le`. `Trigger` gains `release`, `for_s`, `hold_s`, `cooldown_s` (later `stale_s`), `at` and `offset_min` for schedules, and a `validate()` that raises `ValueError`. `TriggerType` gains `time_window`. A `TimeWindow` class (bounds, offsets, days) with its own `validate()`, used by `Rule.during` and by the `time_window` trigger. `Rule` gains `exit_actions` and `during`. `to_dict` writes new fields only when set, and clock times as quoted text |
| `src/ltp_controller/rule_state.py` (new) | Pure code, no asyncio, no clock: `condition(trigger, value, latched)` returning true, false or unknown, and the level-rule state machine of §3.2 as a function from (state, event) to (state, effects). This is where the tests concentrate |
| `src/ltp_controller/time_window.py` (new) | Pure code: `in_window(window, local_time, sun)` per §3.4, and the next local minute a schedule moment falls on |
| `src/ltp_controller/sun.py` (new) | Pure code: sunrise and sunset for a date, latitude and longitude, or "none that day" (decision D7) |
| `src/ltp_controller/rule_engine.py` | A runtime record per rule (state, timer handle, action queue), touched only on the loop. `_on_input_event` routes level rules through `rule_state` and applies the effects; edge rules get crossings, the cooldown and the window check. The scheduler pass also evaluates every rule with a window, walks the minutes since its last pass, keys "already fired" by local minute, and handles `at`. Timers and the wall clock are injectable. `rule_status(rule_id)` for the API. `stop()` cancels timers. Create, update, delete, enable and disable reset the rule's runtime on the loop. The comment that says input events arrive on "the input-manager thread" is corrected |
| `src/ltp_controller/input_manager.py` | `add_load_listener(callback)`: called with (device, input, value) whenever input values are loaded from a capability reply, including the first time. Level rules use it for their first value; edge rules do not, so nothing fires on a start that does not fire today. Phase 5: a connection listener, and the sink path |
| `src/ltp_controller/cli.py` | Reads `location` from the config and hands it to the rule engine |
| `src/ltp_controller/web/app.py` | Create and update pass `exit_actions` and `during` through and call `validate()` (a `ValueError` is already a 400). List and get add a `status` object for level rules: state, since, seconds left, inside its window or not, and "needs a location". It is added by the API, not by `Rule.to_dict`, so it never reaches `controller.yaml`. The Settings page `/settings` and its API, `GET` and `PUT /api/settings` (§3.8): the `PUT` validates (latitude -90 to 90, longitude -180 to 180), applies the value on the loop, and writes that setting's key to `controller.yaml`. "Save Config" already keeps top-level keys it does not own, so `location` survives it. `/api/rules/comparison-ops` and `/api/rules/trigger-types` list the new values by themselves (they are built from the enums) |
| `src/ltp_controller/settings.py` (new) | The table of settings: for each, its key in the file, its type and range, how it is applied, and whether it is editable or shown only. One editable entry for now, the location |
| `src/ltp_controller/web/auth.py` | Policy rows: `GET /settings` and `GET /api/settings` are admin-only. Without them the reads would fall to the default, which is viewer and so open to anyone when `public_read` is on. The `PUT` is admin-only by the existing default for unlisted writes; a row names it too, so the rule is visible in the table |
| `src/ltp_controller/web/templates/settings.html` (new), `base.html` | The page of §3.8; a "Settings" link in the navigation, shown to admins as "Save Config" is |
| `src/ltp_controller/web/templates/rules.html` | Four more comparisons. For `input_state`: "must hold for (s)", "stay on after (s)", "release at" (for ordering comparisons), and a second action list "When it ends". For `input_change`: "cooldown (s)". For both: "Only during", with each bound a clock time, sunrise or sunset plus offset, and the day boxes the schedule form already has. A "Time window" trigger type with the same bound fields. The schedule form as in §3.5. Rule in words, for example "While **presence** on **Hall Radar** equals **true** (after 1 s; stays on 300 s), during **sunset** to **sunrise** / Then: … / Afterwards: …". A state badge fed by the page's existing 3 s refresh: "on, off in 4:12", "outside its window". A line with today's sunrise and sunset as computed, or "location not set", with a link to the Settings page for an admin |
| `configs/controller-example.yaml` | A commented `location:` and a commented `rules:` section with the examples of §2 (the file has neither today), including the day-of-week numbering |
| `src/ltp_radar_source/README.md` | The sentence "Rules compare by equality" and its two-rule example are replaced by the one-rule form |
| `docs/TODO.md` | An entry for this work, marked per phase |

Rough size, an estimate from the size of the existing modules and not a
measurement: `rule_state.py` about 150 lines, `time_window.py` 90,
`sun.py` 80, `rule_engine.py` +300, `rules.py` +150, `input_manager.py`
+40, `settings.py` 80, `app.py` +120, `auth.py` +10, `cli.py` +10,
`rules.html` +310, `settings.html` 150, tests +950.

## 5. Phases

Each phase ends with the whole test suite passing and can go to `block` on
its own. "Presence light only at night" works with clock times after
Phase 3 and with sunset and sunrise after Phase 4.

### Phase 0: groundwork, no behaviour change

1. An engine test harness: a stand-in input manager (a listener list), a
   manual timer source and a manual wall clock that tests advance by hand.
2. Tests that pin today's behaviour: the four comparisons on both trigger
   types, including an unknown old value; and the scheduler pass (a match,
   the once-per-minute guard, a jittered firing), which has no test today.
   Only cron fields (`test_rule_engine.py`) and one end-to-end input rule
   (`test_source_inputs.py`) are tested now.
3. Rule create, update, delete, enable and disable post their side effects
   to the loop. The threading comment is corrected.

Done when: the new tests pass and no rule behaves differently.

### Phase 1: ordering comparisons and cooldown

1. `gt`, `ge`, `lt`, `le` with crossing semantics on `input_change`.
2. `cooldown_s`.
3. `Trigger.validate()`; the form's comparison list and cooldown field; the
   words.

Done when: unit tests pass, and on the bench a rule on the radar's
`distance` fires once per crossing and respects its cooldown.

### Phase 2: level rules (the main part)

1. `rule_state.py` with its tests.
2. The engine runtime: condition with `release`, the state machine with
   `for_s` and `hold_s`, `exit_actions`, per-rule action ordering.
3. The load listener in the input manager; evaluation at start, on enable
   and after an edit.
4. `status` in the API; the form fields, words and state badge.
5. The example config and the radar README.

Done when: the tests of §6 pass, and the presence light passes on hardware
(§8.1).

### Phase 3: time windows and schedule repairs

Part A does not depend on Phases 1 and 2 and can be done straight after
Phase 0. Part B needs Phase 2.

A. Schedule repairs (§3.5): the minute walk and the local-minute key; the
   schedule form keeps a hand-written cron; the jitter wording; day names.

B. Windows with clock-time bounds (§3.4): `time_window.py`; `during` on
   input rules; the `time_window` trigger; evaluation on the scheduler
   pass; the form, words and badge; the YAML time handling of §2.

Done when: the tests of §6 pass, and the presence light at night passes on
hardware with clock times (§8.2).

### Phase 4: sunrise and sunset

1. `sun.py` with its tests (decision D7).
2. The Settings page (§3.8, decision D8): `settings.py`, the page, its API
   and policy rows, the navigation link; the location as its first
   editable setting, written to `controller.yaml` when changed; the other
   settings shown read-only.
3. `sunrise` and `sunset` as window bounds, with offsets; `at` on schedule
   triggers; the form's sun choices; the sun times line on the Rules page.
4. A rule that needs the sun with no location set is kept, does nothing,
   and says "needs a location".

Done when: the tests pass; the owner sets the location on the Settings
page, finds it in `controller.yaml` afterwards, and finds the sunrise and
sunset the Rules page then shows right; and the hall rule runs one night
on `during: {from: sunset, to: sunrise}`.

### Phase 5: unreachable devices and reconnects

1. A connection listener in the input manager; `stale_s`.
2. The sink path on reconnect. Today it reuses the capabilities the
   controller cached, which can be from before the disconnect, and it
   notifies nothing. It should ask the sink again and report differences,
   as the source path does and as `spec/protocol.md` §3.2.7 already
   describes. This needs a look at each sink type first (serial sinks
   reach the controller through the fleet bridge).

Done when: stopping a test source turns a level rule off after `stale_s`
plus `hold_s`, and a radar power cut on 3pi does the same on hardware.

## 6. Tests

| File | Covers |
| --- | --- |
| `tests/test_controller/test_rule_state.py` (new) | Every row of the §3.2 table; the band of `release` in both directions; unknown values; a start with the condition true, false and inside the band. Pure functions: no loop, no clock |
| `tests/test_controller/test_time_window.py` (new) | Same-day and past-midnight windows at, just before and just after each bound; `days` on the day a window starts; an empty day; sun bounds through a stand-in sun function, with offsets; the mixed case `sunset` to `"23:30"` when sunset is later; each `validate()` refusal; an integer time as PyYAML gives it |
| `tests/test_controller/test_sun.py` (new) | Sunrise and sunset against published tables for at least three latitudes at both solstices and an equinox, within 2 minutes; the reference values and where they came from are written in the test file. A polar day and a polar night give "none" |
| `tests/test_controller/test_rule_engine.py` | With the manual timers and wall clock. Level rules: the presence light including a retrigger during the hold; a blip shorter than `for_s`; cooldown; an edit, a disable and a delete cancel a pending timer; start with the condition false runs the full hold and then `exit_actions`; `exit_actions` never overtake slow `actions`. Windows: presence outside the window does nothing; the window opening with presence already true turns the rule on within one pass; the window closing while on runs the hold and then `exit_actions`; a start inside and a start outside the window; a `time_window` rule across a restart. Schedules: a late pass still fires; the bound on catching up; the repeated and the skipped hour, with the process time zone set in the test; `at: sunset` |
| `tests/test_controller/test_rules.py` | Round trip of every new field; a rule dict from today's config loads and saves unchanged; clock times are written quoted |
| `tests/test_controller/test_source_inputs.py` | End to end on loopback with the real `Source`, `InputEventManager` and `RuleEngine`: a level rule with a short `hold_s` enables and then disables a route; a rule created after the source connected gets its first value |
| Same file, web part | The new words and the `status` object; a bad `release` or a window with equal bounds is a 400; a schedule rule with a hand-written cron survives a load and save through the API unchanged |
| `tests/test_controller/test_web_settings.py` (new) | The Settings page and API: an admin can open it and set the location; an operator, a viewer and an anonymous reader with `public_read` on get neither the page nor the coordinates; out-of-range values are a 400; a change is in `controller.yaml` afterwards with every other key of the file as it was; a later "Save Config" keeps it; the read-only part shows no hash or key; started without a config file, a change applies and the reply says it was not saved. And with the engine: a sun rule created before the location is set does nothing and starts working once it is set |

Test environment in this VM: the repo's `venv/` does not work under
Python 3.14. The tests have been run from a scratch `uv venv -p 3.14` with
`pip install -e ".[controller,dev]"`; the same applies here.

## 7. Compatibility

- **Config and API:** additive. Old rule dicts load; saved files for old
  rules do not change; API clients that ignore unknown keys are unaffected.
- **`input_change` rules:** unchanged.
- **`input_state` rules: one deliberate change.** Today an `input_state`
  rule runs its actions on every event of its input that matches. After
  Phase 2 it runs them once when the condition becomes true, and also once
  at start (or on enable) if the condition already holds. For an input
  that is sent only on change these are the same moments, apart from the
  start. A rule that relies on firing on every matching event keeps that
  behaviour as `input_change` with `eq` or `ne`. Before Phase 2 goes to
  `block`, its `controller.yaml` is checked for `input_state` rules.
- **`schedule` rules:** fire at the same times as now, with three
  differences, all repairs: a late pass no longer skips a time, the
  repeated hour in autumn fires once instead of twice, and a time in the
  skipped hour in spring fires just after the jump instead of never. Cron
  numbers for the day of week keep their meaning.
- **Sequences:** untouched. The two-rules-and-a-sequence pattern keeps
  working; it is simply no longer needed for an off-delay.

## 8. Hardware checks

On `block` (controller) with the radar source on 3pi, the owner present.

### 8.1 Phase 2: the presence light

1. Create "Hall light follows presence" with `for_s: 1`, `hold_s: 20`.
2. Walk in: the route enables about 1 s after `presence` turns true.
3. Walk out: the Rules page shows "off in …"; the route disables 20 s after
   `presence` turns false (the radar itself holds `presence` 5 s first).
4. Walk out and back within the 20 s: the route stays enabled and the
   countdown disappears.
5. Restart the controller during a countdown with the room empty: the
   route disables one full `hold_s` after the rule's first value arrives.
6. Restart it with someone present: the route is enabled after the start.

### 8.2 Phase 3: only at night

1. Give the rule `during` with `from` a few minutes ahead and `to` a few
   minutes after that.
2. Before the window, walk in: nothing happens; the page shows "outside
   its window".
3. Stay in the room until `from`: the route enables within 30 s of it.
4. Stay until `to`: the route disables `hold_s` after it, within 30 s.
5. Restart the controller inside the window with someone present, then
   outside it: enabled after the first start, disabled after the second.

## 9. Decisions

All eight were settled by the owner on 2026-12-10. D8 in their words: "A
general settings page." D1 to D7, after seeing each listed with the default
the plan assumed and its alternative: "Gi with the plan assumptions."

| # | Decision | Decided | Not chosen |
| --- | --- | --- | --- |
| D1 | Where level behaviour lives | `input_state` becomes the level trigger (§7 change) | A new trigger type beside it, leaving `input_state` exactly as it is |
| D2 | After a controller restart | Evaluate current values; a false condition runs the full `hold_s`, then `exit_actions`; no timers are saved | Saving timer deadlines to disk; never running `exit_actions` at start |
| D3 | Disabling a rule that is on | Cancel its timers, run nothing | Running `exit_actions` on disable |
| D4 | First behaviour on hardware | The hall presence light with the radar on 3pi, then the same at night | |
| D5 | Unreachable device, when `stale_s` is not set | Keep the last value, as today | Treating it as false after a fixed time for every level rule |
| D6 | A window closes while the rule is on and the input condition still holds (someone is still in the hall at sunrise) | The rule turns off: `hold_s`, then `exit_actions` | The window only gating turning on |
| D7 | Where sunrise and sunset come from | A function in `sun.py`, tested against published tables; no new dependency on any host | A package such as `astral` |
| D8 | Where the location setting is edited | A general Settings page (§3.8) | One field on the Rules page; the file only |

D1 carries one check that is still to do: before Phase 2 goes to `block`,
its `controller.yaml` is looked at for `input_state` rules (§7). The
latitude and longitude are not needed to build anything: the owner enters
them on the Settings page once Phase 4 is running.

## 10. Left out on purpose

- A second input as a condition, AND/OR. "Night" as a reading from a light
  sensor is this case; a window with sun times is the substitute.
- Anything else from outside LTP: phones, calendars, other household
  sensors.
- Variables, templates, "put back the previous value".
- Timers that survive a restart by being saved (D2 covers the case).
- Making up, after a restart, a schedule moment that passed while the
  controller was down (§3.5; a `time_window` rule covers the cases where it
  matters).
- More than one window per rule, and dates or seasons ("only in December").
- Editing any setting other than the location on the Settings page (§3.8
  lists the candidates), and editing security settings there at all.
- Smoothing or filtering of analog values: that belongs in the source,
  where the full-rate signal is.
- Short, long and double press as distinct events (the on-delay gives long
  press only).
- A bridge to Home Assistant (webhook or MQTT). The evaluation describes
  it; it gets its own proposal when a behaviour needs outside conditions.

Considered and not chosen for "only at night": a pair of actions
`enable_rule` and `disable_rule`, fired by two schedule rules. It is less
code, but it is built from moments: a controller restart between the two
leaves the presence rule in whichever state the last save recorded, and
"night" could only be clock times. A window has neither problem.

## 11. Implementation record (2026-12-10)

Owner, 2026-12-10: "Start implementation."

### 11.1 What was built

| Phase | Built | Where |
| --- | --- | --- |
| 0 | Test harness (stand-in input manager, manual clock and timers); tests pinning the old behaviour; rule changes posted to the loop | `tests/test_controller/rule_harness.py`, `test_rule_engine.py`, `rule_engine.py` |
| 1 | `gt`, `ge`, `lt`, `le` (a crossing on `input_change`); `cooldown_s`; `Trigger.validate()` | `rules.py`, `rule_state.py`, `rule_engine.py` |
| 2 | Level rules: `for_s`, `hold_s`, `release`, `exit_actions`, action lists kept in order per rule; the load listener; `status` in the API; form, words, badge | `rule_state.py`, `rule_engine.py`, `input_manager.py`, `web/app.py`, `web/templates/rules.html` |
| 3 | Schedule repairs; `during`; the `time_window` trigger; windows evaluated on the scheduler pass | `time_window.py`, `rule_engine.py`, `rules.py`, `rules.html` |
| 4 | Sunrise and sunset (`sun.py`); `at` on schedule triggers; the Settings page with the location, `GET`/`PUT /api/settings`, admin-only policy rows, navigation link; `location:` read at start | `sun.py`, `settings.py`, `web/app.py`, `web/auth.py`, `web/templates/settings.html`, `base.html`, `cli.py` |
| 5, item 1 | A connection listener in the input manager; `stale_s` | `input_manager.py`, `rule_engine.py` |
| Docs | Rule and location examples; the radar README's rule paragraph; a TODO entry | `configs/controller-example.yaml`, `src/ltp_radar_source/README.md`, `docs/TODO.md` |

### 11.2 Where it says more than the plan did

Points the plan left open, settled while building. None changes a decision
of §9.

- **Past midnight.** Whether a window runs past midnight is decided from
  its bounds as written, with sunrise taken as 06:00 and sunset as 18:00
  and each bound's offset added.
- **A late scheduler pass** fires a rule once, however many of its minutes
  the pass covers.
- **Sun moments are rounded to the nearest minute**, as tables print them:
  a 16:37:55 sunset fires in the minute 16:38.
- **The `days` of a sun moment** are those of the day of that sunrise or
  sunset.
- **Enabling a rule that is already enabled** (a scene being applied)
  changes nothing: its state and timers stay.
- **A rule that does not validate.** The API refuses it (400) and nothing
  changes. One written by hand in `controller.yaml` is kept, shown as "not
  running: …" with the reason, and does nothing, so that a later "Save
  Config" does not lose it.
- **`status` in the API** has `problem`, `needs_location`, `in_window`,
  and for level rules `state`, `since`, `seconds_left` and `unreachable`.
- **`stale_s`.** Unreachable means the input manager is not hearing the
  device (`is_connected()` false: the held connection to a source, the
  pool's connection to a sink). The time counts from when the engine first
  finds it so. The input manager looks every 5 s (`SOURCE_RETRY_S`). A
  source that is stopped closes its connection, so its rule turns off at
  most about 5 s + `stale_s` + `hold_s` later; a host that vanishes without
  closing it (power, network) is given up by the held connection after
  about 11 s more (`KEEPALIVE_*` in `libltp/transport.py`). A radar that
  loses power while its source program keeps running is a different case
  and does not involve `stale_s`: the radar source itself reports nobody
  there after 2 s without a report, and the rule turns off by `hold_s` as
  usual. A device that has not been heard since the controller started
  counts from the start: the rule comes to "off" after `stale_s` and
  `hold_s`, as D2 has it for a rule that starts false, instead of waiting
  for ever. When a source comes back, the values read on the new
  connection are applied first and the connection reported after them, so
  the value from before the gap is never taken for the current one.
- **The Settings page shows one discovery setting**, the health check
  interval: it is the only one `cli.py` reads. `browse_interval` and
  `timeout` in `configs/controller-example.yaml` are not read by anything.
- **The read-only part shows what is in effect, which is not always what
  the file says.** `--name`, `--display-name` and `--log-level` have
  defaults in `cli.py`, and the command line is looked at first, so
  `device.name`, `device.display_name` and `logging.level` in
  `controller.yaml` have no effect unless those options are given. Found
  while trying the page; left as it is (changing it would rename a running
  controller whose file says something else) and for the owner to decide.
- **The header wraps** when its links and buttons do not fit in a row
  (`style.css`): an admin has one link more, and at about 1100 px the row
  ran off the page.
- **Tests of level rules, windows and `stale_s`** are in
  `test_rule_engine_level.py`, not in `test_rule_engine.py`.

### 11.3 Not done: the sink path on reconnect (Phase 5, item 2)

Each sink type was looked at, as the plan asked, and the change was not
made: what it should do differs by sink type and cannot be checked without
the hardware.

- The Python `ltp_sink` and the ESP32 ring firmware declare their inputs
  without a `value`; only `ltp_serial_sink` (the bridge for serial devices)
  sends values. Asking a sink again after a reconnect therefore gives
  current values for serial sinks only. For the others the value after a
  gap is not known until the next event.
- When a sink is advertised again, the controller starts fetching its
  capabilities and notifies at once, so the input manager loads the inputs
  from the cache as it was before. A pool connection that drops and comes
  back without a new advertisement makes nothing read anything.
- A serial sink has a third way of being unreachable: the bridge answers
  and the serial device behind it is unplugged (`backend_connected`
  false). `stale_s` does not see that.

As it stands, `stale_s` on a sink's input turns the rule off once the
sink's connection has been gone for that long. When the sink is back, the
rule goes by the value on record from before the gap until the sink reports
a change. Sources (the radar, the ToF source) are read afresh and do not
have this limit.

### 11.4 Checked, and how

- The controller's test suite: 695 passed (270 before the work began; 629
  before the start-up tests of §11.7). All tests outside
  `tests/test_media_source` and `tests/test_firmware`: 1143 passed. Those
  two folders were not run for this work: the first does not import
  in the scratch environment (a dependency of `ltp_media_source` is
  missing there); the second I left out on the assumption that the
  firmware toolchains were missing. They are not: run later the same day,
  that folder passed too.
- `sun.py` against 26 sunrise and sunset times published by the US Naval
  Observatory (five places, three dates, the table in `test_sun.py`):
  worst difference 0.51 min against values rounded to the minute. Against
  the `astral` package over 9636 events: worst 2.94 min, at 65° N in
  December.
- The 34 tests written in Phase 0 to pin how input events fire rules
  passed against the engine as it was before the work. One of them was
  then changed, with the one deliberate change of §7 (D1).
- End to end on loopback with a real source: a level rule enables and,
  after its hold, disables a route; a source that is stopped turns its
  rule off after `stale_s` and `hold_s`.
- The pages: `/rules`, the rule form in four states, and `/settings` were
  rendered by headless Firefox against the real web application with a
  real rule engine and no devices, and looked at as screenshots (light
  theme). The form's own script was run with a stand-in for the page: for
  nine rules, one of each kind, editing and saving sends back exactly what
  was loaded. Nobody has clicked through the pages by hand.

### 11.5 Left to do

- The hardware checks of §8 with the owner present, and Phase 1's bench
  check (a rule on the radar's `distance`). For `stale_s`: stop the radar
  source's service on 3pi, or take 3pi off the network, with someone in
  the room; the rule should turn off after `stale_s` and `hold_s`. Cutting
  only the radar's power tests the source's own 2 s rule instead (§11.2).
- Before this goes to `block`: its `controller.yaml` is looked at for
  `input_state` rules (§7, D1).
- The owner sets the location on the Settings page and compares the
  sunrise and sunset the Rules page then shows with a table.
- Item 2 of Phase 5 (§11.3), if sinks with level inputs are to be used
  with `stale_s`.

### 11.6 Known limits

- **Actions at start can run before their targets are found.** A level
  rule takes its state from the first value it sees, which can be within
  seconds of the controller starting. Enabling and disabling a route works
  then; a `set_control`, fill or clear on a device not yet discovered is
  logged and lost. A waiting time at start was not added: it is not in the
  plan and would be a constant nobody has measured.
- **`stale_s` on sinks** as in §11.3.
- **A rule on a moment the controller was down for** is not made up (§10);
  a `time_window` rule is the form that is right after a restart.

### 11.7 Start-up and the config file

Found while trying the start-up wiring: the example config stopped the
controller at start with a `TypeError`. It has `routes:` with only comments
under it, which YAML reads as nothing (None) and not as an empty list, and
the routes loop ran over it unguarded. Owner, 2026-12-10: "We do not want
crashes." Changed the same day. The sink, the source and the serial sink
(single device and fleet) read their files the same way and stopped the
same way on an empty section or an empty file, so they were changed with
it; their example files have no empty section and started as shipped.

The reading is done once, in `libltp/config.py`, and used by all four
programs:

- **A section left empty counts as "none"**, for every section a program
  reads, however the emptiness is written: nothing, `[]`, `{}` or `""`. An
  empty file is an empty configuration. In the controller: `device`, `web`
  with `auth` and `tls` inside it, `discovery`, `logging`, `routes`,
  `rules`, `sequences`, `sink_groups`, `virtual_sources`,
  `scalar_sources`.
- **A file that is wrong is refused in one line** that names the file or
  the key and says what is wrong, with exit code 1 and no traceback: a
  file that is not YAML or cannot be opened, one that is not made of
  sections, a section that holds the wrong kind of thing (`routes: yes`,
  `web:` holding a list). Such a section is refused and not skipped,
  because the controller would otherwise run without it and the next
  "Save Config" would write the running state over what was meant. The
  sink, source and serial sink also refuse in one line a value they cannot
  take (`pixels: many`), which used to be a traceback as well.
- **In the controller, one entry that cannot be read is logged and left
  out**, and the rest load. Five of its six lists did this already;
  virtual sources stopped the start instead (`virtual_sources/base.py`),
  and now do the same as the others.

Checked by `tests/test_libltp/test_config.py` (the reading),
`tests/test_controller/test_cli_config.py` (the controller's `main()` run
up to the point where it would start networking: the example config and
each empty section start, each kind of wrong file is refused in one line)
and `tests/test_config_files.py` (the other three programs: each empty
section loads as if it were not there, each kind of wrong file is refused
by `main()` in one line). The controller check run with the loader as it
was fails with the original `TypeError`. The sink and source example files
load to the same settings as before the change.

Not checked: none of the four programs was started for real with these
changes; the mains were run only as far as reading the file.
