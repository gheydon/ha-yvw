# Yarra Valley Water for Home Assistant

[![Install: custom repository](https://img.shields.io/badge/install-custom%20repository-41BDF5.svg)](#installing)
[![Release](https://img.shields.io/github/v/release/gheydon/ha-yvw?display_name=tag&sort=semver)](https://github.com/gheydon/ha-yvw/releases)
[![Validate](https://github.com/gheydon/ha-yvw/actions/workflows/validate.yml/badge.svg)](https://github.com/gheydon/ha-yvw/actions/workflows/validate.yml)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue.svg)](LICENSE)

Brings the hourly readings from a Yarra Valley Water digital meter into Home
Assistant, and writes them into long-term statistics so they show up on the
Water dashboard — including the hours that were recorded before Home Assistant
asked for them.

Requires a digital meter. If the Usage page of
[MyAccount](https://myaccount.yvw.com.au/) shows you an hourly chart, you have
one.

You sign in once with your MyAccount email, password and the verification code
they send you.
**Your password is never saved** — only the session that sign-in produces, which
is what every later request uses. See [What is stored](#what-is-stored).

> **This is an independent project.** It is not made by, associated with,
> endorsed by, or supported by Yarra Valley Water. Please do not contact them
> about it — their support staff did not write it and cannot help with it.
> Anything to do with this integration belongs in
> [issues on this repository](https://github.com/gheydon/ha-yvw/issues).
> Contact Yarra Valley Water about your water, your bill or your meter, as you
> normally would.

## Installing

Home Assistant 2026.11 brings HACS into Home Assistant itself, renamed the
**Marketplace**. Which of these you use depends on your version; nothing else
about installing changed, and an existing install carries over on its own.

Either way this is a custom repository rather than one of the listed ones, so
adding it asks you to connect a GitHub account. You enter a code on GitHub
rather than a password, and it is what lets Home Assistant see new releases
here.

**Home Assistant 2026.11 or newer**

[![Open this repository in the Marketplace on your Home Assistant.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=gheydon&repository=ha-yvw&category=integration)

By hand: **Settings → Marketplace** → three-dot menu → **Custom repositories**
→ add `https://github.com/gheydon/ha-yvw` with category **Integration**.

**Home Assistant 2026.10 or older**

[Open this repository in HACS](https://my.home-assistant.io/redirect/hacs_repository/?owner=gheydon&repository=ha-yvw&category=integration),
or by hand: HACS → three-dot menu → **Custom repositories** → add the same URL
with the same category.

Then install "Yarra Valley Water" and restart Home Assistant.

Or, without either of them, copy `custom_components/yvw` into your
`config/custom_components/` directory and restart.

## Setting up

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=yvw)

Or: **Settings → Devices & services → Add integration → Yarra Valley Water.**

1. Enter your MyAccount email and password.
2. Enter the verification code Yarra Valley Water sends you. The form repeats
   what the portal says about where it went — the channel your MyAccount uses,
   and the masked number or address it went to. Each code works once, so use
   the newest one.
3. Choose the property to follow, if your login covers more than one.

Properties are read from the portal, the same way its own account switcher does,
so there is nothing to look up. Closed accounts are listed too and labelled as
such, since they no longer have a meter reporting. If the list comes back empty,
setup asks for the account number instead — the 10-digit number on your bill.

### Where the code comes from

Most accounts get the code by text message. Some get it from an authenticator
app instead, and both work.

Which one you get is not yours to choose: MyAccount has no setting for it. The
profile menu offers your name, login email, password and mobile number, and
nothing else, and the portal's own help lists the same. Accounts on an
authenticator app are ones that had it set up on YVW Online, before the move to
MyAccount, and kept it through the migration. So it cannot be turned on, and as
far as anyone has found, not turned off either — if you are on it and would
rather not be, Yarra Valley Water would have to do it for you.

## What is stored

**Your email address and password are never saved.** They are sent once, to the
portal's own sign-in, and discarded the moment that request returns. They are
not written to the config entry, not written to disk, and not kept in memory
after setup finishes.

The same goes for the verification code: it is used once to complete that step
and then discarded.

What sign-in produces is a **session**, and that session is the only credential
kept. From that point on it is the only thing used to talk to Yarra Valley
Water — every reading, and every keep-alive, is that session and nothing else.
The integration cannot sign itself in again, by design and by necessity: the
portal issues a fresh verification code on every sign-in, so a stored password
would buy nothing anyway.

The config entry holds exactly this:

```
sid            the session cookie
cookies        the rest of the cookies signing in established
account_id     your water account number
meter_serial   your meter's serial number
address        the property address, used to name the device
signed_in_at   when you last signed in, so the session's age can be reported
statistic_id   which statistics series to record to, on installs old enough
               to have been recording before it was named after the account
```

The session id alone is not enough: Salesforce pairs it with others set during
sign-in, and a client offering only the id is bounced to the login page — even
through `frontdoor.jsp`. Home Assistant builds a new cookie jar on every
restart, so the whole set is kept. Analytics cookies the portal's pages collect
are deliberately left out.

Separately from the entry, the integration also keeps the last working Aura
context — the framework descriptor and CSRF token. Obtaining those fresh means
loading a portal page, which is the request most likely to be turned away, so a
restart that can reuse the previous one avoids the problem rather than needing
to survive it. The token carries no expiry of its own and lives as long as the
session behind it. Both are dropped when the integration is removed.

When the session eventually lapses, Home Assistant asks you to sign in again —
email, password and a fresh code — and the new session replaces the old one in
place. That is the only time your password is needed again.

You can confirm all of this yourself:

```bash
python -c "import json;print(json.load(open('.storage/core.config_entries'))['data'])" | grep -i pass
```

run from your Home Assistant config directory. It finds nothing.

## When it looks for readings

A day's readings appear the following morning, at no time the portal publishes.
Rather than polling blindly around the clock, the integration aims at that:

- from **4am** it looks every **ten minutes** for yesterday's readings
- as soon as yesterday is complete it stops, and waits until tomorrow
- after **6 hours** of looking it gives up until tomorrow

Both the hour it starts and how long it keeps looking are under **Configure**,
so they survive upgrades.

That stopping point matters. A meter that reported only part of a day is never
going to finish it, and without one the integration would ask every ten minutes
until midnight for readings that are not coming. A window is never allowed to
run past midnight into the next day's.

In the ordinary case that is one or two requests a day, replacing a blind poll
every twelve hours that could sit half a day behind.

### When a poll fails

The portal is occasionally unreachable — a maintenance window overnight, a
request that times out. A failure inside the morning window simply means the
window carries on: the next attempt is ten minutes later, as it would have been
anyway.

Outside the window, where nothing is owed, a failure is retried after half an
hour and then at doubling intervals up to two hours. That is not about the
readings, which are not going anywhere. It is because a failed poll takes the
sensors unavailable with it, and leaving them that way until tomorrow morning
over one bad request is a poor way to behave.

The session sensor is the exception: it stays available through a failed poll,
because whether the session is still good is precisely the question a failure
raises.

### Learning when your meter publishes

When readings actually appear is not documented, differs between meters, and is
not fixed. Smart meters are still being rolled out across the network, and the
more of them there are to process each night, the later a given meter's readings
are likely to land. An hour chosen today is the wrong hour eventually.

So the start time steers itself. **Learn when readings appear** is on by
default, and after each successful morning it moves the start by half an hour:

- **found on the first attempt** — they were already waiting, and had been for
  an unknown length of time. Start half an hour earlier tomorrow.
- **found after more than an hour of looking** — that is an hour of requests
  finding nothing. Start half an hour later tomorrow.
- **anything in between** — this is the intended state. Leave it alone.

Over a few mornings it walks to just before publication and settles there, then
follows if publication drifts later. Only an undisturbed morning teaches it
anything: a poll that failed, a window Home Assistant slept through, or readings
turning up outside the window because somebody forced a refresh all measure the
interruption rather than the meter, so they are ignored. It will not move earlier than midnight, or
later than 10am — past either, something other than the schedule is wrong, and
chasing it would only hide that. Only the first find of each day counts, so a
restart or an extra poll does not drag the time around.

The time is a reading of the local clock and stays put all year: if it has
settled on 01:30 it is 01:30 before and after daylight saving, not 00:30 for half
of it. The waits between windows are measured in real elapsed time so that holds
true across the night the clocks change, and the window lasts its full number of
hours even on the day that is only twenty-three hours long.

The learned time is shown by the **Looking for readings from** sensor, under
**Configure**, and in the diagnostics download. The sensor carries whether the
time was learned or configured, when it last moved, and when the next window
opens.

Its state is a number — hours after midnight, so 2.5 is half past two — rather
than a clock face, because the whole point of it is the trend. It moves half an
hour at a time, and which way it has been going is the thing worth seeing; a
graph of "02:30" cannot show that. The clock reading is an attribute, `clock`,
for when you want to read it rather than plot it. Turning
learning off pins the start back to the hour you set; what was learned is set
aside rather than discarded, and is picked up again if you turn it back on.

## Using it on the Water dashboard

**Settings → Dashboards → Energy → Water → Add water source**, and pick
**`<your address> water consumption`**.

Past readings will not show on an entity's History graph: they are long-term
statistics, which live on the Water dashboard and under **Developer Tools →
Statistics**. Readings arrive about a day late, so scroll back a day to see
them.

Use that statistic, not the sensors. The sensors exist to show you the latest
figures at a glance; the statistic is the complete hourly history. Adding both
would count the same water twice.

### What the water cost

Home Assistant only offers a price on a source that is an entity, and these
readings are statistics written straight into the database, so the price fields
in the water source dialog stay greyed out. The way round it is the dialog's
other option, **a statistic tracking the total cost**, and the integration can
write one: pick your customer type under **Configure** and a
`yvw:water_cost_…` series appears beside the consumption one, ready to select
there.

Nothing is priced until you choose, and that is deliberate. Yarra Valley Water
charges customers it also takes sewage from more per kilolitre than water-only
customers — around a quarter more — so guessing which applies would put a
confident wrong number on your dashboard. Saying which you are is what turns
pricing on.

**It will not match your bill exactly, but it is built to try.** Water is sold
in rising steps, and the steps are not a daily allowance however they are
written. The pricing handbook sets the first one at "440 litres times the number
of days in the meter reading period", so a whole quarter's water is pooled
before it is split across the steps. Charging each day on its own is a different
and always larger sum: for steady use the two agree within about a percent, but
for a garden watered hard on a few days of the month the daily reading can
overstate the bill by a quarter. So each hour is priced against the water its
own billing period had already used, which is what the portal's bills are for.

The length of a period is read off the bill rather than assumed. The pricing
handbook says one runs 85 to 95 days, but real bills come in outside that — 84
days and 102 days have both been seen on one account — and since the step
thresholds scale with the length, guessing it misprices everything inside.

Two things follow from that. The period still open has no bill yet, so its
length is taken from the date the portal expects to read the meter next; when
the real bill lands and names a different date, the period changes length and
every hour in it is priced again. And water used before 1 July 2026 is left
unpriced rather than charged at today's rates, because the rates that applied
then are not in the table.

Usage charges only. The fixed service charges — water supply, sewerage, the
trunk service charge — are not water through the meter, and folding an annual
amount into an hourly series would make both figures meaningless. Neither are
the Melbourne Water and Parks Victoria charges collected on your bill. So this
answers "what did the water cost", not "what will the bill be".

Rates come from the 2026-27 pricing handbook and are updated when Yarra Valley
Water publishes new ones, which it does each 1 July. The portal's own billed
amounts are never used as figures; only the periods they cover.

## Sensors

| Sensor | What it shows |
| --- | --- |
| Latest hourly usage | Litres in the most recent hour the meter reported |
| Last full day usage | Litres across the most recent complete day |
| Last reading | When the meter last reported, which is the end of the hour it covers |
| Session | Whether the sign-in still works: `active` or `expired` |
| Looking for readings from | Hours after midnight that each morning's look begins, learned or configured |
| Hours since the water stopped | How long since an hour the meter saw next to nothing, counted across days |
| Quiet hours in the last full day | How many of that day's hours the water was effectively off |

The keep-alive has no sensor of its own — when it last ran is an attribute of
the session sensor, which is the thing it exists to protect.

### Seeing the session's history

The session sensor reports `active` or `expired`, which means its **History**
shows exactly how long the session was up, and how long it was down, as a
timeline rather than a graph. Its attributes carry the detail:

| attribute | |
|---|---|
| `since` | when it last changed between working and not |
| `hours_in_state` | how long it has been that way, counted from the sign-in rather than from the last restart |
| `signed_in_at`, `session_age` | when the sign-in was made, and its age |
| `expired_at` | when it lapsed, if it has |
| `last_contact`, `last_keepalive` | when the portal was last touched |
| `keepalive_interval`, `next_poll` | what it is doing next |

`hours_in_state` counts in whole hours deliberately. Counting minutes would
write a history entry every few minutes for a number nobody reads that
precisely.

## Reacting to new readings

Every poll that records new hours fires a `yvw_new_readings` event, so an
automation can run when fresh consumption arrives rather than polling for it.
Nothing fires when a poll finds no new hours, which is most of them.

```yaml
automation:
  - alias: Warn about a heavy hour
    triggers:
      - trigger: event
        event_type: yvw_new_readings
    conditions:
      - condition: template
        value_template: "{{ trigger.event.data.litres > 200 }}"
    actions:
      - action: notify.persistent_notification
        data:
          message: >
            {{ trigger.event.data.count }} new hours recorded,
            {{ trigger.event.data.litres }} L up to
            {{ trigger.event.data.last_hour }}.
```

The event carries `count`, `litres`, `first_hour`, `last_hour`, `statistic_id`,
`meter_serial`, `account_id`, `address` and `entry_id`. Hours are the start of
the interval, in local time.

Once a day's hours are all in, `yvw_day_complete` fires with that day's shape:
`day`, `hours` (the hourly litres in order), `litres` for the total, and three
figures worked out from them — `zero_hours`, how many hours the meter saw
nothing at all; `baseline_litres`, the quietest hour of the day; and
`baseline_hours`, how much of the day was spent at exactly that figure. It
carries the same identifying fields as the others.

It fires when those hours are *recorded*, not whenever a day looks complete, so
a restart re-reading the same history announces nothing and nobody is told
twice about one day. A catch-up that fills several days at once announces the
newest of them.

### Spotting a leak

A daily total cannot tell a heavy day from a leaking one: the same hundred
litres can go through a shower and a washing machine, or through something that
never quite stops. The hours can, because a household that sleeps leaves hours
where the meter saw nothing, and a leak leaves none — just the same small figure
hour after hour, which is the leak itself metered while nobody was using
anything.

The clearest version of that question is not "did yesterday have a quiet hour"
but **how long has it been since one**. A leak that starts at nine in the
morning leaves the quiet night before it untouched, so the day it begins still
looks ordinary and nothing is said until the day after. Counting from the last
quiet hour notices the same leak as soon as that evening's hours arrive, and
keeps counting if it has now been three days — which is a far louder thing to
know than that yesterday happened to have no quiet hours in it.

That figure is a sensor, so an automation is a threshold rather than a
template:

```yaml
automation:
  - alias: Water may be running
    description: >-
      The water has not stopped for a day and a half. Either something is
      running, or something is leaking.
    triggers:
      - trigger: numeric_state
        entity_id: sensor.1_example_st_hours_since_the_water_stopped
        above: 36
    actions:
      - action: notify.persistent_notification
        data:
          title: Water may be running
          message: >-
            The meter has not seen the water stop for
            {{ states('sensor.1_example_st_hours_since_the_water_stopped') }}
            hours. Worth a look at the meter.
```

The entity is named after your address, so yours will not be
`1_example_st` — check **Settings → Devices & services → Yarra Valley Water**
for the real one.

Being a sensor, its history accumulates in the recorder, so it can be charted
and compared without any of this being worked out in a template. The same goes
for the companion sensor counting how many hours of a day were quiet.

#### Choosing a threshold

`above: 36` is a guess until it is your guess. How many quiet hours your house
actually has is a question about your house, and the answer is already
stored — the statistics reach back as far as the meter's own history, which is
further than any sensor created today can go.

The `yvw.get_quiet_hours` action reads it:

```yaml
action: yvw.get_quiet_hours
data:
  config_entry_id: <your meter>
  days: 30
response_variable: quiet
```

It comes back day by day, with the hours the meter reported, how many of them
were quiet, the day's total and its quietest hour. Give it a
`quiet_under_litres` to try a different threshold against the same history
without changing the setting and waiting a month to see what happens.

An hour counts as quiet below **1 L** by default, which is an option. Exactly
zero was the first answer and it was too strict: a meter reading a fraction of a
litre in an hour has stopped by any measure that matters, and holding out for a
true nought means a house whose meter never quite rests looks permanently like
a leak. Raise it if yours reads a little, lower it if a real trickle is slipping
past.

How far apart two houses can be is worth seeing before trusting any figure here.
Counting runs of consecutive hours with any flow at all, one meter over 82 days:

| run length | 1 | 2 | 3 | 4 | 5–9 | 10+ |
| --- | --- | --- | --- | --- | --- | --- |
| times seen | 158 | 58 | 36 | 19 | 44 | 29 |

That house goes 18 hours at a stretch without the meter stopping, so `above: 36`
leaves room and `above: 15` would fire most days. Another, reported on issue 5,
never drops below three quiet hours in a day — there 15 is worth a look and 36
would never arrive at all. The same number means opposite things in the two,
which is why this section has an action for reading your own history and not a
recommended figure.

#### The whole day's shape

`yvw_day_complete` carries the hours themselves, for anything the sensors do not
answer. The original version of this section used it, and still works:

```yaml
automation:
  - alias: Water may be running
    description: >-
      A day that never reached zero, and spent hours at the same small figure,
      is water that did not stop. Checked once, when yesterday's hours arrive.
    triggers:
      - trigger: event
        event_type: yvw_day_complete
    variables:
      base: "{{ trigger.event.data.baseline_litres }}"
      steady: "{{ trigger.event.data.baseline_hours }}"
      hours: "{{ trigger.event.data.hours | count }}"
    conditions:
      - condition: template
        value_template: >-
          {{ trigger.event.data.zero_hours == 0 and base > 0 and steady >= 3 }}
    actions:
      - action: notify.persistent_notification
        data:
          title: Water may be running
          message: >-
            {{ trigger.event.data.day }} never reached zero. The quietest hour
            still used {{ base }} L, and {{ steady }} of its {{ hours }} hours
            used exactly that — around {{ (base * hours) | round }} L a day
            running away. The day came to
            {{ trigger.event.data.litres | round }} L.
```

`steady >= 3` is the part worth tuning. A real leak runs through every quiet
hour of the day, so it will usually be far more than three; three is low enough
to catch a slow one and high enough that a single odd hour does not raise it.
Raise it if your household genuinely never stops.

`zero_hours` and `baseline_hours` count strictly: hours at exactly nought, and
hours at exactly the quietest figure. Both are kept exactly as they were, since
automations have been reading them since 1.1.0, but neither is the better
question. A real leak wanders — pressure moves through the day and a split
worsens — so demanding the identical figure hour after hour describes a
machine rather than a pipe. The event carries the gentler forms alongside:

| field | |
| --- | --- |
| `quiet_hours` | hours under the threshold, rather than at exactly nought |
| `quiet_under_litres` | the threshold that was used |
| `steady_hours` | hours *about* the quietest figure, not exactly it |
| `steady_within_litres` | how much either side counted as the same trickle |
| `hours_since_quiet` | the cross-day figure, the same one the sensor reports |

What this cannot know is whether the water was *wanted*. A rainwater tank
topping up overnight, a long irrigation cycle, a recirculating pump, a pool, or
an evaporative cooler running through a hot night all leave the same signature,
and so does a party.

What it will not notice is a leak of **less than about a litre an hour**, and
that is a floor rather than a matter of tuning. Every hour arrives as a whole
number of litres, so a litre is the smallest thing an hour can say, and water
moving more slowly than that cannot fill one. The portal holds nothing finer: the
only other figure it gives for an hour is the same number written in kilolitres.

Which of two things then happens is not settled, though the evidence leans. Either
the remainder carries, so half a litre an hour accrues and surfaces as
`0,1,0,1,0,1` — twelve quiet hours in the day, exactly the shape of a household
asleep. Or each hour is rounded on its own and the remainder dropped, so the same
leak reads as zeros throughout.

Asking the portal for the same eleven days by hour and by day gives totals that
agree to the litre on all eleven, over days ranging from 169 L to 960 L. Dropping
half a litre an hour would cost several litres on a day with twenty active hours
in it, so nothing is going missing between those two views. It stops short of
proof: if the daily figure is itself the hourly ones added up, their agreement
says nothing about what happened before either was written. The bill is the only
figure read anywhere else, and comparing a whole period against the hours that
make it up is the test still outstanding.

The outcome is the same either way, which is the part worth having: the rules in
this section count quiet hours, a sub-litre leak leaves plenty of them, and the
day reads as a healthy one.

At about a litre an hour and above there is something in every hour, no hour is
quiet, and the rules do see it. That is also why `hours_since_quiet` is worth
more than the per-hour figures: above the floor a leak shows as hour after hour
with something in it, whether or not any single hour looks like much.

For some meters the floor sits higher still. A litre an hour is what the
*readings* can carry; whether a trickle that slow turns the meter at all is a
property of the meter, and every flow meter has a rate below which it does not
start. So take a litre an hour as the best this can manage rather than a promise.

What that band costs is worth knowing before losing sleep over it. A litre an
hour is 8.8 kL a year — around $34 at the current first-step rate — and that one
is caught. Half a litre an hour is 4.4 kL and about $17, and that one hides. So
what escapes is the cheap end, which is not the same as nothing: a drip that
worsens starts its life down there and is only found on the way up.

**This is not leak detection.** It is a guess made from twenty-four numbers a
day, with no idea where the water went or whether anything is wrong at all, and
it can be wrong in both directions: a leak that never settles to a steady figure
will pass unnoticed, and a hot week of cooling will look like a burst pipe. Take
it as a prompt to go and read the meter yourself, never as a verdict, and never
as a reason not to call a plumber. The meter and a plumber are the instruments;
this only suggests when to use them.

It is also only as prompt as the readings: Yarra Valley Water publishes
yesterday, so a leak that starts this morning is reported tomorrow.

### Events about the session

A `yvw_auth_failed` event fires when the session lapses. Getting it back needs a
person and a verification code, so it is worth being told rather than noticing
later that readings stopped:

```yaml
automation:
  - alias: Yarra Valley Water needs signing in again
    triggers:
      - trigger: event
        event_type: yvw_auth_failed
    actions:
      - action: notify.persistent_notification
        data:
          title: Yarra Valley Water session expired
          message: >
            Sign in again to resume water readings
            (lapsed after {{ trigger.event.data.session_age }}).
```

It carries `detected_by` (`poll` or `keepalive`), `session_age`, `last_contact`,
and the same identifying fields. Home Assistant also raises its own repair and
re-authentication prompt at the same moment.

Every keep-alive attempt fires `yvw_keepalive` with its `outcome` — `ok`,
`failed` for something transient, `expired`, or `stalled` when the keep-alive is
found not to have run — along with `idle_minutes`,
`next_minutes`, `session_age`, `calibrating` and `measurement`. That is enough
to follow a timeout measurement from a notification rather than a log. A wake-up
that is skipped because a poll has already touched the portal fires nothing:
nothing was asked of it, so there is no outcome to report.

## Keeping the session alive

The portal has no API keys and no OAuth, and it sends a verification code on
every sign-in. So the integration holds onto the session it was given, touching
the portal periodically to stop it going idle. If the session lapses anyway, a
repair appears under **Settings → System → Repairs** asking you to sign in
again; nothing is recorded as zero usage in the meantime.

A session has been measured surviving a **120 minute** idle gap against the real
portal without complaint, so the default is to touch it every hour: comfortably
inside what is proven, at a sixth of the requests the original guess made.

Losing the session matters more than the request count, because getting it back
needs a person and a verification code. So the integration also watches that the
keep-alive is *running*: a loop that has stopped looks exactly like a healthy one
until the readings quietly stop, which is worth knowing about promptly. If the
portal has not been touched in well over the interval, that is reported as a
`stalled` outcome and the keep-alive is restarted.

Every keep-alive that comes back proves the session survived that gap, so the
longest one seen is recorded as it goes and shown under **Configure**. That
costs nothing and needs no measurement run.

What ordinary running cannot show is where the limit actually falls, since it
only ever proves the gaps it happens to use. Turn on **Find the session timeout** under **Configure** and each
keep-alive waits a little longer than the last gap the session came back from,
climbing until one finally lapses. That brackets the real limit — "timed out
between 40 and 45 minutes idle" — and it then sets the interval to sit safely
inside that and switches itself off.

It ends by costing one verification code, which is the whole price of the
measurement, so run it when you are around to sign in again. The result appears
under **Configure** and in the diagnostics download. Until then the default is
to touch the session every hour, which the portal has never objected to.

While measuring, each ping writes a line to the logbook — "session survived 45
minutes idle, testing 50 minutes next" — so a run can be followed from the
Home Assistant interface without reading a log file. When the portal was last
touched, the current interval and the measurement so far are all attributes of
the session sensor.

Debug logging additionally records how long each session lasted:

```yaml
logger:
  logs:
    custom_components.yvw: debug
```

Requests are made with browser headers and at slightly irregular intervals, and
readings are polled for once a morning in the ordinary case, so the traffic looks
like somebody keen on checking their water use rather than a script.

## If the session lapses while you are away

Nothing is lost, provided you sign in again within a month.

Readings are fetched from a rolling 30 day window and written into statistics by
the hour they belong to, so the next successful poll after signing back in fills
in everything missed. A fortnight away costs one sign-in and nothing else: the
gap is backfilled and the running total carries on from where it stopped.

The limit is the portal's, not this integration's. It only serves the last 30
days, so a gap longer than that loses the excess for good — there is nowhere to
fetch it from.

**So the rule is simple: sign in at least once every 30 days and your history
stays complete.** Nothing else is required of you. Whether the session lasted an
hour or a fortnight makes no difference to the data — only to how often you are
asked for a code.

That is worth being clear about, because it changes what the keep-alive is for.
It is a convenience that saves you sign-ins. It is not what protects your
readings; noticing promptly and signing back in is.

### A limit that turned out not to exist

The worry this section used to carry was that the portal might expire a session
at a fixed age regardless of activity — 24 hours after sign-in, say, no matter
how recently it had been used. If that were true **no keep-alive interval could
prevent it**, and you would face a verification code roughly once a day.

It is not true, at least nowhere near a day. A session signed in on 30 August
was still working on 14 September: **14 days and 13 hours old**, held open by
nothing but hourly keep-alives, never once asked to sign in again.

Two things that does and does not establish:

- **Age alone does not kill a session.** There is no cap at 24 hours, or at any
  point inside a fortnight. The keep-alive is doing exactly what it was built
  to do.
- **It says nothing about how long a session survives untouched.** Two weeks of
  age was reached by touching the portal every hour. The idle timeout is a
  separate question, and the answer there is at least
  [120 minutes](#keeping-the-session-alive).

So the keep-alive is worth having, and the effort spent on it was not misplaced.
The 30 day rule below is still what actually protects your history, and still
the only thing you need to remember.

The instrumentation that settled this stays in place, because the finding is one
account on one portal and the policy could change. Both the `yvw_auth_failed`
event and the stored measurement record the session's **age** alongside the idle
gap that killed it:

- expiring at a consistent age regardless of idle time → a hard limit after all
- expiring after a long idle gap at any age → an idle timeout

If yours expires at a suspiciously round age, that is worth
[telling me about](#do-say-hello).

## If your meter is replaced

Yarra Valley Water swaps meters — a digital one going in for a mechanical one,
or a failed unit being changed out — and the account is given a new serial when
they do. Nothing is required of you when it happens.

The portal stops serving the old serial the moment it leaves the account. It
does not say so: it answers every request for it with "not available", however
the window is cut, so the readings simply stop while the portal's own site goes
on showing them.

So an empty window is treated as a question rather than an answer. Every poll
asks for the whole 30 days the portal will serve, and nothing at all across a
month is not something a working meter produces — so before accepting it, the
integration asks the account which meter it has now. A different answer is
followed, written down, and polled immediately, which is why a swap heals
without a restart. The same answer means it really was a quiet window, and it is
left alone.

Your sensors, your device and your history all stay as they are. They are named
after the account, not the meter, so nothing that refers to them has to change:
the Water dashboard keeps its source, cards keep their entities, and the running
total carries on across the swap rather than starting again from zero.

You will find a line in the log saying which serial it moved to, in case you
want to confirm it against a letter from them.

## Limits worth knowing

- **The portal only serves about 30 days of hourly history.** A first setup
  backfills up to that, and no further back. History accumulates in Home
  Assistant from then on.
- **Hours the meter did not report are skipped, not stored as zero.** The portal
  pads its response with zero-litre rows; recording those would invent readings.
- **A day is complete when the meter has reported every hour that day actually
  had.** Usually twenty-four, but twenty-three the day daylight saving starts
  and twenty-five the day it ends.
- **History repairs itself.** The portal is re-read over a rolling window every
  time, so a stretch that went in wrong does not have to stay wrong. If any hour
  disagrees with what is stored, or is missing from it, that hour and everything
  after it is written again with the running total recalculated. Appending alone
  could never fix that, because a total that is short stays short for every hour
  that follows it. Hours the meter never reported are left alone: a gap the
  portal also has is normal, not damage.
- **Readings arrive about a day late.** That is the portal, not the integration.
- **Today is never asked for.** The portal will serve whichever hours of today
  have finished, but how many that is depends on the time the morning's look
  happens to start, so today's chart would gain a stray bar on some days and not
  others. Yarra Valley Water's own site does not offer today either. Those hours
  arrive tomorrow as part of a complete day.
- **Multiple properties on one login are unverified.** The code reads every
  property it can find and asks which to follow, but it has only been run
  against a single-property login. If yours covers several, see below.

## If your login covers several properties

Setup lists them and asks which to follow. Only one property can be followed per
config entry; add the integration again to follow another.

Very large numbers of properties are the one untested case: the portal pages its
account list, and nothing seen so far has needed a second page. If yours does,
the log says so and you can enter the account number by hand instead.

## Yarra Valley Water, could you help?

If anyone from Yarra Valley Water reads this, here are four things that would
help, in rough order of how much difference they would make.

This integration exists because there is no supported way for a customer to get
at their own meter readings. It works by replaying what the MyAccount website
does, which is nobody's idea of a good arrangement — least of all ours. None of
what follows is a complaint about the portal, which does its job well. Each item
would simply let us stop working around it.

**Offer OAuth 2.0 as an authentication method.** Today the only way in is to
post a password to the site's own sign-in and then complete a verification
step, because that is what the website does. That means a person has to be
present for every sign-in, and it means software holding a session cookie that
is indistinguishable from a browser's. An authorisation-code flow with a
refresh token would let a customer grant read-only access to their own usage,
review it, and revoke it — without any third-party software ever seeing a
password or a verification code. It would be better for you than the present
arrangement, in which the safest available option is still a password prompt.

While on the subject: **could you tell us the session policy?** We hold sessions
open by touching the portal periodically, and have had to establish the numbers
by experiment: a session survives at least 120 minutes idle, and one held open
by hourly contact reached 14 days without complaint. So there is no cap on
session age at anything like a day, which is the reassuring answer — but it was
found by running an account for a fortnight and watching, which is a silly way
to learn something you already know.

Both figures are one account on one portal, and neither is a policy we can rely
on staying put. If you told us the real idle timeout, this integration would
touch the portal as rarely as that allows instead of guessing conservatively —
fewer requests on your servers, not more. And if a maximum age does exist
further out, knowing it would be better than discovering it the hard way.

**Document two endpoints.** Only two are needed to do something useful:

- *list the accounts a login covers* — account number, address, and whether it
  is active
- *fetch metered usage* — an account, a meter, a date range, an interval, and
  readings back

Both already exist behind the website. Publishing them, with a stable contract,
would mean this integration stops depending on internal details that can change
without notice — an undocumented dispatcher, Visualforce form fields, a CSRF
token delivered in a cookie whose name is spelled backwards. When those change,
customers' integrations break and the first you hear of it is a support call.

**None of this is effort spent on us, and none of it is wasted.** If a mobile
app is ever on the roadmap, this is work you will do regardless.
A native app cannot scrape its own website: it needs exactly this — a token
based sign-in it can hold onto, a call that lists the customer's properties, and
a call that returns metered usage for a date range. Everything asked for here is
a strict subset of what an app requires, and an app needs a good deal more
besides: bills, payments, concessions, faults, notifications.

So the question is not whether to build it, but whether the small part of it
that already exists gets written down. Publishing these two first has a
practical advantage too — a handful of technical customers will exercise the
contract, find the awkward edges, and report them, long before an app in the
store depends on it. That is free integration testing by people who are
motivated to be careful, and we would rather do it early than have an app ship
around the same problems we have already worked through.

Put plainly: whatever you build here you keep. It serves your own app, your own
web front end, and any future one, and it costs a customer-facing team nothing
to have a few of us using it first and telling you what we find.

**Submit your logo to the Home Assistant brands repository.** Home Assistant
shows an integration's icon from
[home-assistant/brands](https://github.com/home-assistant/brands). Yours is not
there, so this integration ships a droplet of its own invention — deliberately
sharing nothing with your mark, because it is not ours to use. Adding
`custom_integrations/yvw/icon.png` would put your actual brand in front of your
own customers. It is a pull request with two images in it, and it should come
from you rather than from us.

**Tell us when the previous day's readings are published.** Readings arrive
about a day late, but not at a time we can predict, so this integration polls
blindly and re-reads a window of days each time to be sure it has not missed
any. If you could say when a day's meter data is normally available — even
roughly, "by 6am for the previous day" — every installation could poll once,
shortly after, instead of guessing. That is fewer requests on your servers, not
more, and it is the one item on this list that costs you nothing but a sentence
of documentation.

**And an offer.** I would be glad to work with you on any of this. If there is
an API in progress, I will happily build against it, test it against a real
account and report back before it ships. If an OAuth flow needs a client
registration, I will do the Home Assistant side of it. If you would rather this
integration worked differently — a different name, different branding, a rate
limit it should respect, endpoints it should leave alone — say so and it will.
The aim is for Yarra Valley Water customers to have the best Home Assistant
integration of any water utility, and that is much easier with you than around
you.

Open an issue on this repository, or get in touch with the maintainer. If any of
this is already planned or possible today, we would rather delete the
workarounds than keep them.

To be clear about what this project is: it is written by a customer, for
customers, and it is not affiliated with or endorsed by Yarra Valley Water. We
are not asking you to support it — only to make it unnecessary, or to make it
better together.

## Privacy

This integration does not want to know anything about you.

- **Nothing is sent anywhere except Yarra Valley Water.** The only host it ever
  contacts is `myaccount.yvw.com.au`, to read your own meter. There is no
  server behind this project, no account to create, and nowhere for your data
  to go.
- **No telemetry, no analytics, no crash reporting, no phoning home.** Not
  disabled by default — simply not written.
- **Your readings stay in your Home Assistant.** They go into your own recorder
  database and nowhere else.
- **Your password is never stored**, and the verification code is used once and
  discarded. See [What is stored](#what-is-stored).
- **Nothing is collected from you by the author.** No usage counts, no install
  pings, no identifiers. If you open an issue, you choose what to put in it.

The **diagnostics download** describes your account with the account number,
address and meter serial redacted, and your sign-in session is not in it at
all — not redacted, not optional, not there. Nor is the cached portal payload's
contents: the file reports its shape, the keys and the types, and nothing
filed under them. So it is safe to attach to an issue as it comes.

Nothing here can be taken on trust, and it should not be: the source is short,
and every outbound request is made in `aura.py` and `auth.py`. Reading them is
the only assurance worth having.

### Do say hello

A consequence of collecting nothing is that there is no way of knowing whether
anybody is using this. If you are, I would genuinely like to hear about it —
[open an issue](https://github.com/gheydon/ha-yvw/issues) and say so.

It is welcome for its own sake, and it is also useful. How many properties your
login covers, when your meter publishes each morning, whether your session
behaves like mine: those are the things that shaped this integration, and every
one of them was worked out from a single account. A second account is worth more
than any amount of guessing.

Bug reports and unhappy experiences are just as welcome as the other kind.

## Logo

A droplet holding a valley and a river: a nod to the name rather than anything
belonging to Yarra Valley Water. It shares nothing with their logo — no leaf,
none of their colours, and no imitation of their wordmark.

The images live in `custom_components/yvw/brand/`, which Home Assistant reads
directly as of 2026.3; local brand images take priority over the ones served
from the brands CDN, so there is nothing to submit anywhere and no wait for a
review. Sources are in `assets/`, rendered with:

```bash
inkscape assets/icon.svg -o /tmp/icon.png -w 1024 -h 1024 --export-background-opacity=0
```

then trimmed of surplus transparent space and written out at 256 and 512.

## Development

```bash
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/python -m pytest -q
uvx ruff check custom_components tests
```

## Licence

MIT. Not affiliated with or endorsed by Yarra Valley Water.
