# pln-monitor: design and rationale

This document records how pln-monitor works and, above all, **why** it works
that way: the goals and constraints, each design decision, and the
alternatives that were considered and rejected. It describes the project as
it stands; the git history holds the step-by-step record. The code and these
documents were written by Claude, an AI model from Anthropic, with the
maintainer making the decisions recorded here (see the README's "How this was
built").

For using the app, see the [README](../README.md). The QCA7500 tone-map
findings behind several of these decisions are in
[qca7500-tone-maps.md](qca7500-tone-maps.md); future work is in
[roadmap.md](roadmap.md).

## 1. Goal

Give owners of QCA7500 (HomePlug AV2) powerline adapters real visibility into
their links: PHY rates, error counters, and above all the **tone map**, the
per-carrier bit-loading each modem negotiates, together with its history, an
explanation of its gaps, and metrics for long-term trends.

Vendor apps show one "link speed". open-plc-utils can read much more, but only
from the command line, and its `plctone` can't decode an AV2 tone map at all.
pln-monitor closes that gap, and is meant to be shared.

**Non-goal: making the links faster.** Throughput is set by the wiring, the
noise on it and the modem silicon. No firmware or configuration change found
lifts it, and the firmware itself is closed (the main image is compressed
behind a proprietary ROM codec). The value is in seeing what is happening:
telling a poor socket from a noisy device, a regulatory notch from a fault,
and whether a change helped.

## 2. Constraints

- **Strictly read-only towards the adapters.** Nothing in pln-monitor writes
  to an adapter's flash or configuration. Every command it runs is a read.
  *Why:* a monitor must be safe to leave running on someone's network, and the
  adapters are easy to damage with a bad write. (`tools/plp-flash.sh` is a
  separate convenience script, not part of the app.)
- **No device keys.** The read paths work without the device access key (DAK)
  or network membership key (NMK), so pln-monitor never asks for, stores or
  prints them. *Why:* nothing secret to protect, leak or bake into an image.
- **Raw layer 2.** HomePlug management messages are raw Ethernet frames, not
  IP. The collector must share a layer-2 segment with an adapter and needs
  `CAP_NET_RAW` (root, or the capability; host networking in a container).
  This can't be sandboxed away, so the design accepts it and limits what the
  process does with it instead (section 13).
- **One vantage point.** The adapter cabled to the host (the *local* adapter)
  can see every adapter on the powerline network, so one host is enough.
- **Light dependencies.** The collector core is Python standard library only;
  numpy and matplotlib are used for plots and the daily analysis. No database,
  no web framework, no Prometheus client library. *Why:* easy to audit, easy
  to package, few moving parts on a small always-on host.

## 3. Architecture

```mermaid
flowchart LR
    A["Powerline adapters<br/>(QCA7500)"] -- "raw L2 frames" --> C
    subgraph host["Host (or container: host network, CAP_NET_RAW)"]
        C["Collector<br/>(open-plc-utils + patched plctone)"]
        W["Web UI :8080"]
        P["Prometheus exporter :9712"]
        D[("Data directory<br/>captures, settings, analyses")]
        C --- W
        C --- P
        C --- D
    end
    W -- "on-demand views" --> B["Browser"]
    P -- "/metrics" --> G["Prometheus / Grafana"]
```

One process holds the poller, the web UI and the exporter.

- **Why one process:** the web UI and the exporter share the device access,
  the discovered topology and the command locks (section 4). Separate
  processes would need a coordination layer for no benefit at this scale.
- **Why two front ends:** the tone map has 2,690 carriers per capture, far too
  many series for Prometheus. Scalar metrics go to Prometheus for long-term
  trends; per-carrier data is stored as files and viewed in the web UI.
- **Why a browser UI:** desktop use is just a browser pointed at the host. No
  client install, and no raw-network access needed on the desktop (which
  Windows can't easily give anyway).

The poller runs on three cadences: **fast** (every 15 s by default: topology and
the all-links counters, cheap), **per link** (every 60 s: each remote adapter's own
link statistics, one command per adapter) and **slow** (every 5 minutes by
default: tone maps, which cost more and are less volatile). `/metrics` serves
cached results and never waits on a device. Nor does the web UI in normal use;
it waits only when it is asked for something new: a manual capture, a graph of a
pair with no captures yet, or the anchor's current PHY rates (cached for 15 s, with
a short timeout).

## 4. Talking to the adapters

**Commands** (all open-plc-utils, read-only):

| Purpose | Command |
| --- | --- |
| Topology, PHY rates, roles, firmware | `plcstat -i IFACE -t` (optionally addressed to a remote adapter) |
| Link counters | `plcstat -i IFACE -d tx\|rx -s CSMA-ALL` |
| Link counters, one link | `plcstat -i IFACE -d both -s CSMA-PEER -p PEER` |
| Tone map X→Y | `plctone -i IFACE X Y` (patched) |
| Decoder cross-check | `int6ktone -i IFACE Y X` |

Flag behaviour was confirmed against the open-plc-utils source, not the
manual pages, which are incomplete in places. Omitting the device address
targets the local adapter.

**One command per family at a time.** open-plc-utils on Linux reads every
HomePlug frame on the interface and accepts a reply by message type alone,
without checking the sender, peer or slot. Two requests of the same kind in
flight at once can take each other's replies and silently mix data (seen in
practice; see the tone-map notes). The collector therefore serialises each
family: the tone-map tools share one lock, `plcstat` has another. The decoder
cross-check holds the tone-map lock across both of its reads. A command run by
hand at the same time is outside the lock's reach, so the docs warn against it.

**Command health.** Every run is counted per tool: ok, failed, timed out, busy
(lock wait), and **no tone map**. The last is a `plctone` refusal with status
0x02, "Bad TMSLOT": the adapter had no tone map for that peer just then,
usually while the link re-negotiates. It is counted separately so real
failures stand out, and it is not retried: the monitor records what the
adapter said rather than smoothing it over.

**Empty output is failure.** Without raw access the tools exit 0 and print
nothing, so an empty result (no local adapter, no counter block, no carriers)
counts as a failed poll.

**Remote anchors.** A tone map or topology can also be read from a remote
adapter's point of view, relayed over the powerline. It is slower and some
firmware may refuse it, so the local adapter is the default anchor and remote
reads are only done on request.

## 5. Tone maps

**The decoder.** Upstream `plctone` rejects an AV2 tone-map reply ("Too many
carriers"). `plctone-patch/av2-carriers.patch` enlarges the buffer and, more
importantly, recognises the QCA7500's 22-byte header extension, only when its
own fields prove the layout. It is carried as a patch over upstream (not a
fork) so it can be offered upstream. An earlier version that only enlarged
the buffer numbered every carrier 44 too high; the lesson kept in the patch is
that a parser which can't account for a reply's layout should refuse it, not
print it.

**Frequency mapping:** `freq (MHz) = (carrier + 74) / 40.96`, from
open-plc-utils' `INDEX_TO_FREQ`. Confirmed by the regulatory notches landing
exactly on their band edges.

**Continuous cross-check.** Every hour (configurable) the collector reads the
same direction with the patched `plctone` and with upstream `int6ktone` (a
different request, `VS_RX_TONE_MAP_CHAR`) and requires them to agree below
30 MHz, the range `int6ktone` reports correctly. The result is a metric, a
badge in the UI header and a gate on the daily analysis. *Why:* a decoder bug
once produced plausible but wrong conclusions; an independent reader catches
that class of error, and a mis-decode would otherwise be invisible.

**What isn't used:**

- `plctone -s` (SNR/attenuation): its figures are derived from the bit-loading
  through a fixed table, not measured, and its AV2 framing is unverified. The
  tone map itself is the honest per-carrier signal.
- `plctone`'s bit table covers modulation codes 0–8; AV2 codes above that
  mis-decode, affecting a few carriers. Low impact, noted in the roadmap.

## 6. Data

**Files, not a database.** Everything lives under `PLC_DATA_DIR`:

| Path | Contents |
| --- | --- |
| `captures/<anchor>_<peer>-<UTC time>-<auto\|manual>.csv` | One tone map: carrier, MHz, six slots, mean bits. |
| `analysis/<date>.json`, `analysis/<date>/*.png` | Daily analysis results and charts. |
| `settings.json` | Runtime settings saved from the UI. |
| `labels.json` | Each adapter's labels, with the time each applies from. |
| `aliases.json` | The current labels only, for versions before 0.2.0. |
| `counter-offsets.json` | What keeps the exported counters from falling (section 7). |

*Why files:* a capture is the natural shareable unit; files are easy to
inspect, copy, back up and delete; and the volume is small (a few hundred
captures per link). The file name carries everything needed to index it, so
no separate index can drift.

- **A label is only a label, but it has a start time** (`collector/labels.py`).
  Everything is measured and stored by MAC address; a label tells the operator
  which adapter that is. *Label, status and location are three separate things,
  never mixed:* the operator decides what a label means, the app sees for itself
  whether an adapter is on the network, and its location can't be known. Because
  people do label by room, and move adapters, past data shows the label that
  applied at the time: a graph's title goes by its newest capture, an earlier
  capture is listed with its own labels, and a summary goes by when it was made.
  Menus, the map and the file lists show current labels. A change
  therefore asks one question: from when, or for everything so far as well (a
  typo, a better word)? Two adapters can't have one label at the same time, so
  exchanging two is a single change. Labels are applied when something is shown,
  never written into captures, so every correction can be corrected again.
  Prometheus also stores the label at the time, but can't be corrected. Once
  `labels.json` exists it is what counts: labels changed after going back to a
  version before 0.2.0 are not picked up again on upgrading.
- **Captures are keyed by anchor and peer**, because a tone map is
  directional and depends on which adapter it was read from.
- **Origin is part of the name** (`auto` for scheduled, `manual` for the
  capture button or a graph needing data). Retention by age only removes
  `auto` captures; your own stay until you retire them, or until the per-link cap
  is reached, which removes the oldest whatever their origin (section 12).
- **Everything is stored in UTC**; only the display follows the configured
  time zone (section 10).

## 7. Metrics

Scalar metrics only (never per-carrier values, for cardinality): topology PHY
rates and link state, member and station counts, link counters (PB/MPDU/BER),
FEC BER, tone-map summaries (active carriers, mean bits, band edge,
channel-gap count), the decoder check, poll health and collector health
(uptime, CPU, memory, file descriptors). Served by a small standard-library
exporter with `# HELP`/`# TYPE` and proper label escaping.

- **Per-link link statistics are on the Status page**, read once a minute with
  `CSMA-PEER` (with `CSMA-ALL`, `plcstat` ignores `-p`). The all-links totals
  hide a poor link behind a busy one. The page shows errors over the last 15
  minutes and in total, and receive errors for each mains-cycle slot. The
  samples are kept in memory only, an hour of them; a link's counters
  restarting starts its history again. Prometheus gets each link's block totals
  only (four series per remote adapter), enough for error rates and
  throughput by link.
- **The operator's label for an adapter is exported as `alias`, on
  `plc_station_info` only.** On every series, relabelling an adapter would start
  new series throughout. The dashboard joins it on, and falls back to the MAC
  address for collectors that don't send it. Prometheus can't rewrite the past, so
  there a new label applies from when it is saved.
- **The link counters never fall.** They come from `plcstat -d … -s CSMA-ALL`,
  the local adapter's totals over its links, and the adapter computes those
  over its *current* links: when another adapter leaves the network, its
  link's counts drop out and every total falls (when the local adapter
  restarts, they fall to near zero). Prometheus reads any fall as a counter
  reset and counts the whole new value as new traffic, a false spike as large
  as the counter. So the collector adds each fall to a per-counter offset and
  exports the raw value plus the offset; the traffic in that one poll interval
  is lost. The offsets and last raw values are kept in
  `counter-offsets.json` in the data directory (saved when an offset changes,
  every five minutes, and on SIGTERM), so restarts don't undo them, and a fall
  while the collector was down is caught at startup. Exported values
  therefore differ from what `plcstat` prints; `plc_linkstats_counter_drops_total`
  counts the falls. The file is local state, not part of export bundles.
- **Tone-map metrics are forward-only** (local → peer), even when reverse
  captures are on, so a series keeps one meaning.
- **The gap metric excludes the active profile's notches** and carries a
  `profile` label, so switching profile starts a new series rather than
  silently changing an old one's meaning; the UI warns about this.
- **No per-interval RX PHY rates.** The link-statistics reply
  (`VS_LNK_STATS`) gives each tone-map interval's RX PHY rate in one byte,
  so on AV2 links it saturates at 255 Mbit/s. An early max/min "spread"
  metric built from it was dropped: with most links above 255 it showed a
  flat 255 and a spread that wasn't real. The Status page does
  show each slot's rate, on hover, as "255 or more" when it saturates. The
  per-link TX/RX PHY rates come from the topology reply, which uses two bytes and
  isn't affected. Parked
  until a dependable source exists (see the [roadmap](roadmap.md)).

## 8. Views

Two views, consolidated from five earlier ones (snapshot, diagnose, overlay,
notches, waterfall) that overlapped:

- **Spectrum:** the newest capture as a line over two bands, the typical range
  (10th–90th percentile) and the full range of the captures in the chosen
  span, so steady and fluctuating parts of the band show at a glance. Annotated
  with the profile's notches (and their margin), channel gaps, the PSD step and
  the band edge. Optional plain mode and a compare-with capture (the A/B
  comparison the old overlay view gave).
- **Waterfall:** captures over time, for watching a noise source come and go;
  the daily summary's chart is drawn by the same code so they look alike.

Choices behind them:

- **Y axis is bits per carrier**: the device's real bit-loading, the only
  honest per-carrier signal these adapters expose.
- **Notches are annotated** so the regulatory comb isn't mistaken for a fault.
- **A notched band counts as "loaded" only at 40% or more of its neighbours'
  loading** over the span. "Loaded in any one capture" over-flagged badly on
  links whose notches were all working.
- **The waterfall's columns are centred on each carrier's true frequency**,
  so it lines up with the notch strip above it.

## 9. Daily analysis

`analysis/daily.py` runs once a day at a set time and on demand, over the last
24 hours of captures for every anchor → peer pair. Per link:

- regulatory notches: dark, reduced or loaded, against neighbouring loading;
- persistent gaps the profile doesn't explain, naming the radio services they
  overlap;
- time-limited switch-offs, tested against the profile's broadcast bands with
  a shifted-band control (EN 50561-1 requires dynamic exclusion of received
  broadcast stations, so these are expected);
- margin: how often carriers flip between live and dead;
- day versus night by band;
- mains-cycle slots: whether one slot carries less than the rest, by how much,
  on which bands, how steadily, at what time of day, and whether the same slot
  is weak on other links;
- stale captures: captures identical to the one before;
- with reverse captures, path loss (weak both ways) versus noise at one end
  (weak one way).

Across links it scores every profile (F1 of the expected notch carriers
against carriers suppressed relative to their neighbours) and reports the best
match.

- **Reduced summary** for pairs with fewer than 12 captures (e.g. captured
  only by hand): notches, gaps and loading only, because switch-offs, margin
  and day/night need a time series.
- **Slots are compared with the link's median slot,** capture by capture, so a
  change that affects the whole link doesn't look like a slot problem, and one
  or two weak slots don't move the reference. A slot counts as weak when it
  typically carries less than 85% of the median slot *and* falls short of it
  in at least three captures out of four; on real links the ordinary
  unevenness is about 5–15%. The adapters don't report where in the mains
  cycle a slot sits, so findings name the slot number and never claim a
  position such as "at the voltage peak".
- **Stale captures are flagged, not dropped.** Adapters renew a tone map only
  while traffic flows, so an idle link returns the same map again and again.
  A live link practically never repeats all six slots exactly (no repeats in
  over 900 consecutive captures of two working links), so an exact repeat is
  a safe sign. Dropping them would hide that the link was idle; leaving them
  unmarked would make it look steady. A manual capture that repeats the last
  one says so straight away.
- **Per-slot figures stay out of Prometheus:** six more series per direction
  per link, for detail that only makes sense next to the analysis.
- **A changed label doesn't affect the analysis.** It might mean that an adapter
  moved or only that someone preferred another word, so no measurements are left
  out; the summary shows the label at the end of the day and says that it
  changed. Findings store MAC addresses, not labels, so past summaries follow a
  correction.
- **Skipped when the decoder check fails.** Conclusions built on a mis-decode
  are worse than none.
- **Wording stays at "consistent with".** Tone maps are a proxy; the analysis
  can't measure radiated power or tell a deliberate power cut from noise.
- **Findings are stored as a message key plus values**, with times as UTC
  ranges, and rendered when displayed. So a time-zone change applies to old
  results too, and translation can be added later without re-running anything.
- **numpy and matplotlib** are used here and in plots, but kept out of the
  collector core, which stays standard-library only.

## 10. Settings and time

**Two kinds of settings.** Deployment settings (interface, ports, data
directory, binaries, timeouts) come only from the environment: they're needed
before anything starts and belong to whoever deploys it. Runtime settings
(time zone, profile, capture interval, reverse captures, retention, analysis
time, decoder-check interval) are edited on the Configure page and applied
live.

- **Precedence: a value saved in the UI, then the environment, then the
  built-in default.** An environment value is a starting value for a new
  deployment (set in `.env`, compose or Portainer); the operator can change
  any setting in the UI from then on, and **reset** removes the saved value so
  the environment's value, or the default, applies again. The UI shows where
  each value comes from, and the start-up log names any environment value
  that a saved value has displaced. Import counts as a save. *Why:* the
  operator manages a running deployment from the UI, while a fresh deployment
  can still start with the right values without anyone visiting the page.
  Nothing is written behind the operator's back: the environment never
  copies itself into the saved settings. *Rejected:* the environment
  overriding and locking the field (the earlier design; a deployment's
  configuration then fought the operator, and changing a value meant
  redeploying), and copying environment values into the saved settings at
  first start (later environment changes would be silently ignored). There
  is deliberately no way to lock a setting against the UI: `PLC_UI_TOKEN`
  already controls who can change settings.
- Saves are validated all-or-nothing, with upper bounds that rule out
  nonsense values.
- Switching the regulatory profile asks for confirmation, because the gap
  metric changes meaning.

**Time zone:** UTC (default), `host`, or a named zone. Storage stays UTC;
display, the daily analysis time (a wall-clock time that follows daylight
saving), its day/night split and its result date use the zone. *Why:*
UTC storage keeps file names and metrics unambiguous; a local display is what
people read.

## 11. Regulatory profiles

Different regimes require different bands to be notched, so the bands are
**data** (`regulatory/profiles.json`), not code. A profile changes only how a
tone map is interpreted; it can't change what the adapters transmit (and no
way to steer their notching was found).

- `uk-eu` (EN 50561-1 and -3): the default, and the only profile verified
  against measurements (amateur bands, aeronautical mobile, CB, a reduced 6 m
  band, ~0.1–0.15 MHz notch margins).
- `us-ca`: FCC Part 15 in-home use plus the HomePlug/IEEE 1901 amateur-band
  practice. The §15.615 aeronautical exclusions apply to Access BPL only, so
  they aren't listed.
- `itu-r1`, `itu-r2`, `itu-r3`: amateur bands only, as fallbacks.
- Japan is left out until its rules can be verified.

Each band carries a `kind` (notch, or reduced), a `verified` flag, and each
profile a notch margin, the PSD-step frequency and a list of broadcast bands
to watch. The daily analysis reports which profile best matches what the
adapters actually do.

## 12. Retention

Scheduled captures are kept for a set time (default 24 h), each link has a
capture cap (default 320: a day of 5-minute captures is about 288, so the cap
leaves room for manual captures and an import's overlap before it bites), and
a set number of daily analyses is kept (default 30). Long-term history belongs in
Prometheus.

**Retention runs as one batch**: at startup, every hour of uptime, straight
after each daily analysis, and after an import. One log line per pass, and
only if something was removed.

- *Why batched:* removing a file or two after every capture round meant a
  constant trickle of deletes and log lines, and churn for anything watching
  the data directory (backups, snapshots, shares).
- *Why after the analysis:* the analysis reads the last 24 h and the default
  age limit is also 24 h; retention running just before it could take the
  oldest captures of its window.
- *Uptime rather than the clock* (a deliberate choice): passes are spaced from
  when the service started, not tied to the hour.
- *Cost:* between passes, storage can run up to an hour's captures over the
  limits.

Retiring and deleting from the Files tab is immediate: that's a person's
decision.

## 13. Security

The process needs raw network access, so it is built to do as little as
possible with untrusted input, and in the container to hold as little
privilege as possible.

- **MAC validation.** Every MAC from a request or a file must be exactly six
  colon-separated hex pairs before it reaches a path, a glob or a command line.
  Commands only ever receive MACs of adapters currently on the network (or
  listed in `PLC_ADAPTERS`), never ones taken from a file name. No shell is used
  anywhere: commands run as argument lists.
- **Paths.** Capture names must match the exact pattern; resolved paths must
  stay inside their directory.
- **Changes need proof of origin.** Every POST needs the `X-PLN-Request: 1`
  header (a cross-site page can't send it without a CORS preflight, which is
  never granted) and, if the browser sends an Origin, one matching the Host.
  With `PLC_UI_TOKEN` set, every POST also needs the token (constant-time
  comparison). Without it, the origin check only constrains browsers: any
  other client on the network can make changes, and the startup log warns
  about that unless `PLC_BIND` is a loopback address. Reading stays open: the page
  has no login, by design, for a tool on a home network; the README says to
  restrict the ports or add a proxy where that isn't enough.
- **Limits.** JSON bodies are capped at 64 KB; plot renders and zip builds are
  limited to two at a time; settings have upper bounds.
- **The page** runs under a Content-Security-Policy that allows only its own
  inline script (by hash), no inline event handlers and connections to itself
  only, plus `nosniff`, `no-referrer` and no framing. Values from imported
  files are escaped, attributes included.
- **Listening address** is configurable (`PLC_BIND`).
- **Files** are written owner-only inside a container (umask 077).
- **Import** (section 14) is the riskiest feature, since it writes uploaded
  files: it is only offered in the UI when a token is set, and every file is
  checked before anything changes.
- **Privileges.** In the container the app runs as an unprivileged user with
  every capability dropped; only the three open-plc-utils tools can use
  `CAP_NET_RAW` (section 17, "Container privileges"). `CAP_NET_ADMIN` is not
  needed: the tools ran with `CAP_NET_RAW` alone in testing. Run from source,
  the collector still needs root, or the tools need the capability.

## 14. Export and import

**Why:** to move a dataset between hosts (for example into a container) and to
take backups.

A bundle is one zip mirroring the data directory, with a manifest (format
version, app version, export time, source host, counts, SHA-256 of every file,
which settings had a starting value from the environment). The source's
environment is included for reference only and never applied; anything that
looks secret is left out. Format version 2 (pln-monitor 0.2.0) adds the labels'
times: version 1 bundles still import, but 0.1.x refuses version 2.
Prometheus history isn't included; Prometheus has its own snapshots.

Import runs in four steps, the same from the UI and the command line:

1. **Check:** every member name against an exact allowlist (no absolute paths,
   `..`, backslashes, links, directories or duplicates), sizes and compression
   ratio before unpacking (zip-bomb guard), checksums against the manifest, and
   each file's content by type (captures parse, analyses render, PNGs are PNGs,
   settings validate, alias keys are MACs). The bundle is unpacked into a
   staging folder; any failure refuses it whole and changes nothing.
2. **Plan:** each item is new, identical (skipped) or conflicting.
3. **Resolve:** the person chooses per conflict, or all at once.
4. **Apply:** files move into place under the data lock, settings and labels
   are written atomically, and retention then runs, because imported data
   obeys the current retention settings.

Staged imports expire after 30 minutes. A file lock keeps a command-line
import and a running service from interfering.

## 15. Web UI

One page, six tabs switched by the URL fragment, so the selected pair survives
a tab change and each tab can be bookmarked: **View**, **Files**,
**Configure**, **Status**, **About**, **Reference**.

- **View** is ordered the way it's used: the network map, the selected pair
  with its stats, the spectrum, the daily summary. The selection row pins
  under the header while scrolling, so the pair being described is always in
  sight.
- **The network map** shows links from the local adapter by default, using
  rates the poller already has (no extra commands). "All links" asks every
  other adapter for its view, which costs a relayed command per adapter, so it
  is opt-in and only polled while the page is open and visible. Past adapters
  stay on the map while they still have stored captures.
- **Health is a single coloured dot**, with the level and finding categories
  on hover. Earlier, wordier versions duplicated the daily summary, which is
  where the detail belongs.
- **Every control and heading has a hover explanation**, so the page itself
  carries the documentation of what each thing means.
- **No front-end framework or external resources**: one HTML file with inline
  script and style, which keeps the strict CSP possible and the page usable
  offline.

## 16. Operations

**Memory.** glibc keeps freed memory in per-thread arenas, so the resident
size of a threaded server rises to the high-water mark of its biggest jobs
(graph renders, the daily analysis) and stays there. The collector caps the
arenas at two and trims after heavy jobs. In a synthetic stress test this
took a plateau of roughly 400 MB down to under 200 MB. Python's own heap was
checked with tracemalloc and does not grow.

**Logging.** One line per event on stderr, without timestamps (the journal or
`docker logs -t` adds them). Recurring problems are logged when they start and
when they clear, not on every repeat. Logged: retention passes, adapters
joining and leaving, capture and poll failures and recoveries, and every
change made from the UI with the client's address. Not logged: each successful
scheduled capture (over a thousand a day; the Status page counts them).

**Dropped connections** (browsers open spare connections and close them
unused) are ignored rather than printed as tracebacks.

## 17. Packaging

Docker is the intended way to run it: the exotic dependencies (patched
open-plc-utils, numpy, matplotlib) stay inside one image. `deploy/Dockerfile`
builds `plcstat`, `plctone` and `int6ktone` from the pinned upstream commit
(`plctone-patch/UPSTREAM`) with the patch applied, and the build fails unless
the patch's replay test passes. The runtime image is Debian (`trixie-slim`)
with Debian's own Python, numpy and matplotlib. *Why Debian's packages rather
than the official Python image with pip:* distribution security updates, no
compiler or wheels to manage, and the same packages on x86_64 and arm64; the
app needs nothing newer than they provide. The compose files and the
Portainer stack in `deploy/` carry the run-time settings so nobody has to
remember unusual `docker run` flags.

### Container privileges

HomePlug management frames are raw layer 2, so the container needs the host's
network and the `CAP_NET_RAW` capability. Both choices below give it only
that; they differ in what an attacker who got code running inside the
container (through a flaw in the web UI or the import code, say) would hold.

**Chosen: an unprivileged user, with the capability on the tools.** The app
runs as uid 10001 with every capability dropped (`cap_drop: ALL`,
`cap_add: NET_RAW`). `CAP_NET_RAW` is attached to the three tool binaries as
a file capability (`setcap cap_net_raw+ep`), so only they can open a raw
socket. An attacker can run those tools, which only send fixed HomePlug
queries, but can't open a raw socket of their own; the kernel runs
capability-carrying binaries in secure mode, so they can't be hijacked with
`LD_PRELOAD` and the like. The root filesystem is read-only; `/data` and
`/tmp` are the only writable places.

**The trade-off: no `no-new-privileges`.** Docker's `no-new-privileges` stops
setuid programs (`su`, `mount`, `passwd` and so on) from raising a user to
root, but it also stops file capabilities from taking effect, and a file
capability is the only way left to give a non-root process `CAP_NET_RAW` on
Docker. The two can't be combined. Instead, the image build removes every
setuid and setgid bit, which takes away what `no-new-privileges` would guard
against, and `tests/container.sh` fails if any remain. Even if one slipped
through, root in this container would hold only `CAP_NET_RAW`.

**Rejected: root inside the container, `CAP_NET_RAW` only, with
`no-new-privileges`.** It works, but the attacker would be uid 0 holding
`CAP_NET_RAW` directly: able to open raw sockets from Python and capture or
forge any traffic on the host's interfaces, not just HomePlug queries. And
without user-namespace remapping, uid 0 in the container is uid 0 on the
host, should a kernel flaw ever let them out. Ambient capabilities set by a
privileged start-up wrapper could give a non-root user the capability under
`no-new-privileges`, but add moving parts for little gain.

**Consequences.** Files in the data volume belong to uid 10001. A named
volume gets that automatically; a host folder mounted at `/data` must be
`chown 10001:10001` first. Running the image with `no-new-privileges` makes
every tool fail with "Operation not permitted", and running it without
`CAP_NET_RAW` stops the tools from starting at all.

### Versions, CI and releases

How releases are made is in [releasing.md](releasing.md); the choices behind it:

- **Images on GitHub's container registry (GHCR)**, next to the code, with no
  separate account or credentials: the workflows use GitHub's own token.
  Docker Hub could be added later as a second name for the same image.
- **Releases only from version tags**, never from every push to `main`, so a
  published image is always a deliberate, hardware-checked release.
- **One image for amd64 and arm64**, each built natively on GitHub's runners
  for that architecture rather than emulated, then combined under one name.
- **Monthly base-image refreshes become patch releases.** A rebuild of an
  unchanged release that picks up Debian security fixes gets the next patch
  number, so a published version tag never changes meaning; the moving tags
  (`MAJOR.MINOR`, `latest`) carry the fix to anyone following them. *Rejected:*
  re-pushing the same version tag, which is common but means one version can
  name different images over time.
- **The version comes from the git tag**, passed into the image at build time,
  so the Status page and `plc_collector_info` always match the image tag.
- **A signed build-provenance attestation rather than cosign signatures.**
  The attestation records which repository, commit and workflow built each
  image, signed through Sigstore with no keys to manage, and answers the
  question a user would ask (was this built by this project, unaltered?).
  cosign signatures mainly help where deployments enforce them, which isn't
  the case for the hosts this targets; they can be added if needed.
- **The base image is named by tag, not digest**, so every release and
  refresh starts from the current Debian base; the attestation records which
  one was used.
