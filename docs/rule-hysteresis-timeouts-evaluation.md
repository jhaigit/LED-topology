# Hysteresis and timeouts in the rule system: current capabilities and options

**Status:** evaluation, 2026-12-10, read from the code at commit `6d1ccb5`.
Owner's brief, 2026-12-10: "Some controls require hysteresis and timeouts in
general. First evaluate the current capabilites of the rule system and the
pros and cons of augumenting it or interfacing with another system like Home
Assistant." Owner's follow-up the same day: "Plan an extension to the system
as rocommended." The plan is
[proposals/rule-engine-state-and-timing-plan.md](proposals/rule-engine-state-and-timing-plan.md).
The extension was implemented later the same day (the plan's §11); what
follows describes the rule system as it was before that.

## 1. Summary

The rule system cannot do hysteresis and does timeouts only by hand: it
matches one input by equality, keeps no state and has no timers. The
recommended path is a bounded extension of the rule engine, with Home
Assistant kept for behaviours that need conditions from outside LTP.

- **Today:** hysteresis and debounce exist only on devices (radar `zone`,
  ring touch, sink buttons). In the controller an off-delay takes two rules
  and a sequence, and is lost on a restart.
- **Extending the engine** with thresholds, two-threshold hysteresis, an
  on-delay, an off-delay, a cooldown, exit actions and evaluation at start
  closes the gap for LTP's own inputs with no new service. The cost is owning
  timer and restart behaviour, and holding the line against a general
  automation system.
- **Home Assistant** has all of it already, and the controller's REST API
  accepts a scoped token for it today. It needs a bridge for inputs and puts
  a second service in the path of each behaviour it carries.
- **Why extend first:** the inputs involved exist only in LTP, the gap is
  small and well defined, and a presence light should not depend on a second
  service being up.

Where hysteresis and timing can sit. Input events run down from the devices
and actions run back up; the layer that holds the hysteresis and timers
decides what else must be running for a behaviour to work.

```
Devices: sinks and sources                (all of today's hysteresis is here)
  Radar source    zone: 15 cm hysteresis; presence: radar holds 5 s;
                  no report for 2 s = nobody
  ESP32 ring      touch and release spread 5 %; debounce 100 ms
  AVR sinks       button debounce 20 ms
        |  input events, sent on change        ^  actions: controls, routes, pixels
        v                                      |
Controller
  Input manager   last value per input; events only on a change
  Rule engine     today: equality, no state
                  OPTION A adds: thresholds, for, hold, cooldown, exit actions
  Sequences       delays between steps; a start restarts the delay;
                  lost on a controller restart
        :  inputs out: webhook or MQTT         ^  REST with a token
        v  (to build)                          |  (in the code today)
Home Assistant, if used (OPTION B)        (not part of the system today)
  Threshold helper         upper, lower, hysteresis
  Triggers and templates   for, delay_on, delay_off
  Timers and modes         Timer helper with restore; automation mode restart
```

## 2. What the rule system does today

Each rule is one trigger, compared by equality, and a list of actions that
run at once. The engine keeps no state between events and has no timers;
delays exist only in sequences. Read from `src/ltp_controller/` (`rules.py`,
`rule_engine.py`, `sequence.py`, `input_manager.py`).

| Part | Offers | Limits |
| --- | --- | --- |
| Triggers | `input_change` (edge), `input_state` (level), `schedule` (5-field cron, day filter, jitter in minutes) | One trigger per rule: no AND/OR, no time window, no second input as a condition |
| Comparisons | `changed_to`, `changed_from`, `eq`, `ne` | Equality only: no above/below, so an analog input cannot be thresholded |
| Inputs | Any input a sink or source declares (button, switch, motion, zone, analog), sent when it changes | Rules are evaluated only when an event arrives; values already present when the controller starts fire nothing |
| Actions | `set_control`, `enable_route`, `disable_route`, `enable_source`, `disable_source`, `set_pixel`, `fill_solid`, `clear`, `start_sequence`, `stop_sequence` | Run in order, immediately: no delay, no "put back the previous value" |
| Sequences | Steps with `delay_before` and `jitter` in seconds; loop, pause, resume; starting a running sequence restarts it | A running sequence is not saved, so a controller restart drops its pending steps. No waiting on an input, no branching |
| Schedule | Checked every 30 s, at most one firing per rule per minute | Minute resolution |
| Interfaces | Rules page; REST (`/api/rules`, `/api/sequences/<id>/start`, and others) with session or bearer-token auth and an `automation` scope; `rules:` and `sequences:` in `controller.yaml` | Nothing is pushed out: no MQTT, webhook or event stream carries input events |

For inputs sent only on change, `input_state` with `eq` fires at the same
moments as `input_change` with `changed_to`, so the level trigger adds
nothing yet.

### Hysteresis and timeouts that exist now

All of it sits on the devices; the controller has none built in.

| Where | What | Setting |
| --- | --- | --- |
| Radar source | Hysteresis on the `zone` boundaries | 15 cm (`ZONE_HYSTERESIS_M`), fixed in code |
| Radar source | `presence` holds through the radar's own no-one duration; 2 s without a report counts as nobody there | 5 s as set on the radar |
| ESP32 ring | Touch and release thresholds with a spread, plus debounce | 5 % spread by default (`hysteresis` console command), 100 ms |
| AVR sinks (`ltp_328p_dual`, `ltp_apa102_strip`) | Button debounce | 20 ms |
| Controller | An off-delay assembled from two rules and one sequence | Per behaviour, by hand |

The assembled off-delay: rule 1, `presence` changes to `true`, runs
`stop_sequence "hall off"` then `enable_route hall`. Rule 2, `presence`
changes to `false`, runs `start_sequence "hall off"`. The sequence has one
step, `disable_route hall` with `delay_before: 300`.

A scratch check against `sequence.py` on 2026-12-10 confirmed the three
behaviours this relies on: stop cancels the pending step, a second start
restarts the full delay, and the step then fires once. It costs three objects
per behaviour, and the pending delay is lost if the controller restarts.

## 3. What hysteresis and timeouts need that is missing

Both need a rule to remember something between events: a latched on/off state
and a running timer. The engine has neither, and hysteresis on a number also
needs above/below comparisons.

| Need | Example here | Today | Missing in the engine |
| --- | --- | --- | --- |
| Hysteresis on a number: on above X, off below Y | Radar `distance` picks a brightness step without flicker at the boundary | Only where a device does it (radar `zone`) | Above/below comparison; a latched state per rule |
| Off-delay: hold N s after the condition ends, restart on retrigger | Hall route stays on 5 min after `presence` goes false | Two rules and one sequence | A timer owned by the rule; actions for "condition ended" |
| On-delay: the condition must hold N s first | Ignore a 1 s blip of `presence`; long press on a button | Two rules and one sequence, same pattern | A duration on the trigger |
| Cooldown: not again within N s | A touch starts a sequence at most once per 10 s | Not possible | A last-fired check before firing |
| Stale input: no report for N s | A source drops off WiFi while `presence` is true | The controller keeps the last value indefinitely | A rule-visible "device offline" state |
| State after a restart | The controller restarts while the hall is occupied or a delay is pending | Nothing fires; the pending delay is gone | Evaluation of current values at start; timers saved or recomputed |

Two related gaps in the input path affect any stateful rule. A sink input
that changed while the sink was disconnected is not reported on reconnect,
although a source's is (and `spec/protocol.md` §3.2.7 says a controller
treats such differences as changes). The radar's `distance` input is sent at
most twice a second in 10 cm steps, so fine-grained hysteresis on it still
belongs in the source.

## 4. Option A: add state and timing to the rule engine

A bounded extension covers every need in the table above for LTP's own
inputs. The cost is that timer and restart behaviour becomes this project's
code to get right.

| Addition | Covers |
| --- | --- |
| Comparisons `gt`, `ge`, `lt`, `le` | Thresholds on analog inputs |
| Two thresholds on one trigger, with a latched state per rule | Hysteresis |
| An on-delay: seconds the condition must hold before the rule turns on | Blip rejection, long press |
| An off-delay: seconds the rule stays on after the condition ends, restarted by a retrigger | Hold time |
| A cooldown: minimum seconds between firings | Rate limit |
| Exit actions beside the actions | One rule per behaviour instead of two rules and a sequence |
| Evaluation of current values at start, on reconnect and when a device goes offline | Restart and stale-input cases |

Every addition is an optional field, so existing rules load unchanged. The
work is a per-rule runtime state and timers in `rule_engine.py` (611 lines
today), fields in `rules.py` (205 lines), form fields on the Rules page, and
tests that drive a controllable clock.

**For**

- The controller stays self-contained: behaviours run with no other service up.
- It covers inputs only LTP has (radar, touch, sink buttons), and LTP actions
  (routes, sequences, pixels) stay first-class.
- One place to read and change a behaviour: the Rules page and
  `controller.yaml`, under the existing roles and `automation` scope.
- Input event to action stays inside one process.
- A device-ID change already re-points rules, so stateful rules inherit that.

**Against**

- Timer semantics become project code: retrigger, cancel, recovery after a
  restart, and ordering when a timer and an event land together.
- Rules are touched from two contexts today: the event loop (input events,
  the scheduler) and the web threads (create, update, delete, enable).
  Timers need the per-rule state confined to the event loop.
- The rule form grows, and each field also needs its "rule in words"
  rendering.
- Inputs and outputs remain LTP-only: no sun position, no other household
  sensors, no notifications.
- No history or trace view: "why did it switch off" is answered from logs.
- Scope pressure: conditions on a second input, variables and templates are
  the next requests, and that road rebuilds Home Assistant.

## 5. Option B: hand timing to Home Assistant

Home Assistant has every primitive in the needs table, and the controller's
REST API already accepts a scoped token. What does not exist is the outbound
half: the controller's inputs reaching Home Assistant. The Home Assistant
facts below were read from its documentation on 2026-12-10.

| Need | Home Assistant feature | Source |
| --- | --- | --- |
| Hysteresis on a number | Threshold helper: `upper`, `lower`, `hysteresis`; yields a binary sensor | [Threshold](https://www.home-assistant.io/integrations/threshold/) |
| On-delay | `for` on state and numeric-state triggers (`above`, `below`); `delay_on` on a template binary sensor | [State trigger](https://www.home-assistant.io/triggers/state/), [Numeric state trigger](https://www.home-assistant.io/triggers/numeric_state/), [Template](https://www.home-assistant.io/integrations/template/) |
| Off-delay | Automation mode `restart` around a delay; `delay_off`; the Timer helper | [Automation modes](https://www.home-assistant.io/docs/automation/modes/), [Timer](https://www.home-assistant.io/integrations/timer/) |
| Timers across a restart | Timer `restore`, off by default, restores active timers. One that expires while Home Assistant is down does not fire `timer.finished` at startup | [Timer](https://www.home-assistant.io/integrations/timer/) |
| Noisy analog values | Filter: `lowpass`, `outlier`, `range`, `throttle`, `time_throttle`, `time_simple_moving_average` | [Filter](https://www.home-assistant.io/integrations/filter/) |

### The bridge between the two

| Direction | Mechanism | State |
| --- | --- | --- |
| Home Assistant to controller | [rest_command](https://www.home-assistant.io/integrations/rest_command/) with an authorization header, calling `POST /api/routes/<id>/enable`, `POST /api/sequences/<id>/start` or `PUT /api/sinks/<id>/controls` | In the code today: bearer tokens with an `automation: run` scope, and `configs/controller-example.yaml` names a `home-assistant` token. Not yet exercised from Home Assistant |
| Inputs out, by polling | Home Assistant polls `GET /api/inputs` | No new code; each input is late by up to the polling interval |
| Inputs out, pushed | One POST per input change to a [webhook trigger](https://www.home-assistant.io/triggers/webhook/) at `/api/webhook/<webhook_id>`, which accepts POST and PUT from the local network by default | To build: a small listener beside the rule engine; no broker |
| Both ways, as entities | [MQTT](https://www.home-assistant.io/integrations/mqtt/) with discovery under the `homeassistant` prefix: inputs, controls, routes and sequences appear as entities | To build: larger; needs a broker and an MQTT client dependency; the project has no MQTT code today |

**For**

- The hysteresis and timing logic exists and is documented; none of it is
  written or tested here.
- Conditions from outside LTP become available: sun, time of day, phones,
  other sensors; and notifications out.
- [State history](https://www.home-assistant.io/integrations/history/) and
  [automation traces](https://www.home-assistant.io/docs/automation/troubleshooting/)
  help answer "why did it switch" (each run's trace shows the trigger that
  started it).
- LTP inputs and lights become usable by the rest of the house, and the
  reverse.
- A push bridge is not tied to Home Assistant. Node-RED's
  [trigger node](https://flowfuse.com/node-red/core-nodes/trigger/) ("Extend
  Delay if New Message Arrives") and
  [filter node](https://flowfuse.com/node-red/core-nodes/filter/) (Deadband
  mode) do the same two jobs.

**Against**

- A second always-on service to install, update, back up and secure. The OS
  install asks for a Raspberry Pi 4 or 5 with at least 2 GB RAM; the
  Container install runs under Docker on a Linux host
  ([Installation](https://www.home-assistant.io/installation/)).
- Every behaviour routed through it stops when it or the path to it is down.
  The path grows from one process to controller, Home Assistant, controller;
  the added delay is not measured.
- Behaviour is split across two systems and two editors, and LTP device IDs
  appear in both.
- The bridge is still project code, and a new way into a controller that has
  roles and scopes: a token held in Home Assistant, or broker credentials.
- Restart behaviour is not free there either: `restore` is off by default.
- Home Assistant has its own
  [LD2410 BLE](https://www.home-assistant.io/integrations/ld2410_ble/)
  integration, but whether the radar accepts it and the radar source at once
  is untested. Radar inputs should reach it through the controller.
- Analog inputs arrive already thinned (radar `distance`: twice a second,
  10 cm steps), so hysteresis there is only as fine as what the source sends.

## 6. The two options side by side

The options are not exclusive: A covers behaviours that live entirely inside
LTP, and the inbound half of B already exists.

| Criterion | A: extend the rule engine | B: Home Assistant |
| --- | --- | --- |
| Hysteresis and timeouts on LTP inputs | Yes, once built | Yes, once inputs reach it |
| Conditions from outside LTP | No | Yes |
| Works with nothing else running | Yes | No |
| New code here | Rule state, timers, form fields, tests | A bridge: none (polling), small (webhook) or larger (MQTT) |
| New things to run | None | Home Assistant; a broker for MQTT |
| Where a behaviour is edited | Rules page, `controller.yaml` | Home Assistant, plus LTP for the routes and sequences it calls |
| After a restart | To design: evaluate current inputs at start | Timer `restore`, off by default |
| Finding out why something switched | Controller log | History and traces |
| Main risk | Scope creep toward a general automation system | A dependency in the path of every behaviour routed through it |

### Open questions

- Is Home Assistant or an MQTT broker already running on this network? If
  so, most of the running cost of Option B is already paid.
- Which behaviours come first? That decides which of the on-delay, the
  off-delay, the cooldown and thresholds to build first.
- Must a pending hold survive a controller restart, or is evaluating the
  inputs again at start enough?

The last two were settled by the owner on 2026-12-10 with the plan's other
decisions (its §9): the hall presence light comes first, and inputs are
evaluated again at start with no saved timers. The first question is still
open and does not block the plan.
