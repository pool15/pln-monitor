# pln-monitor

Read-only monitoring for **QCA7500 (HomePlug AV2) powerline adapters**, such as
the Netgear PLP1200 and the many other AV2 units built on the same chip.

Vendor powerline apps show a single "link speed". pln-monitor shows what the
adapters actually negotiate: per-link PHY rates, error counters, and the
**tone map**, the number of bits each of the 2,690 carriers (about 1.8 to
67.5 MHz) is loaded with. It keeps a history of those tone maps, explains the
gaps in them, and exports scalar metrics to Prometheus.

It does not change anything on the adapters, and it can't make them faster:
throughput is set by the wiring, the noise on it and the modem silicon. What
it gives you is visibility, so you can tell a poor socket from a noisy charger,
a regulatory notch from a fault, and see whether moving an adapter helped.

## How this was built

All of pln-monitor's code, tests and documentation were written by Claude, an
AI model from Anthropic, working with the maintainer in an extended
conversation. The maintainer set the goals, made the design decisions recorded
in [docs/design.md](docs/design.md), and tested every release on real Netgear
PLP1200 adapters before publishing it. The automated tests (`tests/`), run on
every change, and the decoder cross-check, repeated hourly while the app runs,
exist partly because AI-written code needs independent checking.

The parts best verified against reality are the tone-map decoding (checked
bit-for-bit against an independent reader, on two firmware versions) and the
container's security model (tested with and without each privilege). The
interpretations in the daily analysis (what counts as a regulatory notch or a
channel gap) are reasoned from public standards and one home's measurements,
and deserve a sceptical eye.

Bug reports and corrections are welcome, and are especially useful where the
code meets real hardware.

## Features

- **Network map.** The adapters on your powerline network, past adapters that
  still have stored data, and the PHY rate of each link (from the local adapter
  by default, or between every pair). Colour shows each link's health from the
  daily analysis; click an adapter or a link to select it.
- **Tone-map views.** For any pair of adapters:
  - **spectrum**: the newest tone map over the range of recent ones, annotated
    with the regulatory notches, unexplained channel gaps, the PSD step and the
    band edge, optionally compared against another capture;
  - **waterfall**: carriers over time, for watching a noise source come and go.
- **Daily analysis.** Once a day (and on demand), each link's last 24 hours:
  whether the expected notches are dark, persistent gaps the regulatory profile
  doesn't explain (with the radio services they overlap), time-limited
  switch-offs in broadcast bands, how much margin the link has, day versus
  night, whether one part of the mains cycle is weaker than the rest (typical of
  chargers, dimmers and power supplies), captures that only repeat the one
  before, and, with both directions captured, path loss versus noise at one end.
  It also scores which regulatory profile best matches what the adapters do.
- **Errors by link.** How many data blocks arrive damaged on each link in each
  direction, which usually shows the end where the noise is. Receive errors are
  also split over the mains cycle.
- **Labels with dates.** Call each adapter what you like. When you change a
  label, earlier data can keep the old one.
- **Regulatory profiles.** Which bands count as expected notches: `uk-eu`
  (EN 50561-1), `us-ca` (FCC Part 15) and ITU Region 1, 2 and 3 amateur-band
  fallbacks. They are data (`regulatory/profiles.json`), not code.
- **Prometheus metrics** on a separate port: PHY rates, link state, error
  counters (for each link and in total), tone-map summaries (active carriers,
  mean bits, band edge, gap count), decoder check, and collector health.
- **Status page.** Host, adapters (role, chipset, firmware), Prometheus
  activity, the health of each open-plc-utils command, retention, memory.
- **Export and import** of settings and data as one zip, from the web UI or the
  command line, for backups and moving hosts.
- **Decoder self-check.** The tone-map decoder is regularly compared with an
  independent reader (`int6ktone`), hourly by default, so that a mis-decode is
  noticed.

## How it works

The adapters are managed with HomePlug management messages, which are raw
Ethernet frames, not IP. So pln-monitor must run on a Linux host that shares a
layer-2 segment with one of your adapters (the **local** adapter), with raw
network access. From there it can see every adapter on the powerline network.

One Python process does everything:

- a **poller** that runs open-plc-utils (`plcstat`, a patched `plctone`, and
  `int6ktone`) to a schedule: PHY rates and total counters every 15 s, each
  link's own counters every minute, and tone maps every 5 minutes (the first and
  last are configurable);
- a **web UI** (default port 8080);
- a **Prometheus endpoint** (default port 9712).

Tone maps are stored as small CSV files under the data directory, so the
history, the waterfall and the daily analysis work without Prometheus. Long-term
trends of the scalar metrics belong in Prometheus.

Upstream open-plc-utils can't decode an AV2 tone map: its `plctone` rejects the
reply. `plctone-patch/` carries the fix, as a patch over upstream, with a
hardware-free test that proves the decode correct. See
[docs/qca7500-tone-maps.md](docs/qca7500-tone-maps.md).

## Which adapters work

pln-monitor talks to the adapters with Qualcomm's own management messages
(through open-plc-utils), so it only works with adapters built on Qualcomm
(formerly Atheros and Intellon) HomePlug chips.

| Adapters | Expect |
| --- | --- |
| QCA7500 (HomePlug AV2), for example Netgear PLP1200 | Works. Tested on the PLP1200 with firmware 2.11, 2.13 and 2.2.2. Other makers' firmware may differ in details; the decoder cross-check flags a mis-read. |
| Other Qualcomm AV2 chips (QCA7450, QCA7451) | Probably works; untested. |
| Older Qualcomm HomePlug AV chips (INT6400, QCA7420) | Partly: rates and counters should work, but the tone-map views assume AV2's wider band and will look odd. |
| Broadcom-based HomePlug adapters, and G.hn adapters | No: they don't answer Qualcomm's management messages. |

To check before installing, ask your adapters with the `plcstat` in the
published image (replace `eth0` with the interface your adapter is on):

```sh
sudo docker run --rm --network host --entrypoint plcstat ghcr.io/pool15/pln-monitor:0.2 -i eth0 -t
```

If it lists your adapters, with their chipsets, pln-monitor can see them; if it
prints nothing, it can't. Reports from other adapters are very welcome (see
the issue template for hardware reports).

## Requirements

- A Linux host on the same Ethernet segment as one of your adapters.
- Raw layer-2 access on that interface: root, or the `CAP_NET_RAW` capability.
- open-plc-utils with `plctone-patch/av2-carriers.patch` applied, providing
  `plcstat`, `plctone` and `int6ktone`.
- Python 3.11 or newer, with numpy and matplotlib.

Or use the published Docker image, which bundles all of this (next section).

## Running with Docker

Images for linux/amd64 and linux/arm64 are published at
`ghcr.io/pool15/pln-monitor`. Put `deploy/docker-compose.yml` and
`deploy/.env.example` in one folder on the host, then:

```sh
cp .env.example .env          # set PLC_IFACE to the interface your adapter is on
docker compose up -d
```

[deploy/README.md](deploy/README.md) covers Portainer, building from a
checkout, moving existing data in, and why the container is set up the way it
is.

## Running from source

1. Build open-plc-utils with the patch and install the three tools pln-monitor
   uses (see [plctone-patch/README.md](plctone-patch/README.md)):

   ```sh
   plctone-patch/build.sh                  # must print PASS twice
   sudo install -m 0755 open-plc-utils/plc/{plcstat,plctone,int6ktone} /usr/local/bin/
   ```

   This needs git, gcc, make and Python 3.

2. Install numpy and matplotlib, for example
   `sudo dnf install python3-numpy python3-matplotlib` or
   `sudo apt install python3-numpy python3-matplotlib`.

3. Start the collector as root, naming the interface your adapter is on:

   ```sh
   sudo PLC_IFACE=eth0 PLC_DATA_DIR=/var/lib/pln-monitor python3 collector/collector.py
   ```

4. Open `http://<host>:8080/`. Point Prometheus at `http://<host>:9712/metrics`;
   `grafana/` has a scrape example and a dashboard.

While the collector is running, don't run `plctone`, `int6ktone` or `plcstat`
by hand: open-plc-utils can mix up the replies of two requests in flight at
once. Use the web UI's **capture** button instead.

## Configuration

Deployment settings come from the environment (`deploy/.env.example` lists
them all with comments):

| Variable | Default | Meaning |
| --- | --- | --- |
| `PLC_IFACE` | *(required)* | Host interface your adapter is connected to. |
| `PLC_DATA_DIR` | `/data` | Captures, settings, analyses. |
| `PLC_WEB_PORT` | `8080` | Web UI port. |
| `PLC_METRICS_PORT` | `9712` | Prometheus endpoint port. |
| `PLC_BIND` | all interfaces | Address both servers listen on. |
| `PLC_UI_TOKEN` | unset | Access token required for every change made in the web UI; also enables import from the UI. |
| `PLC_SCRAPE_INTERVAL` | `15` | Seconds between counter polls. |
| `PLC_ADAPTERS` | `auto` | `auto`, or a comma-separated allowlist of peer MACs. |
| `PLC_PLCSTAT`, `PLC_PLCTONE`, `PLC_INT6KTONE` | on `PATH` | The open-plc-utils binaries. |
| `PLC_CMD_TIMEOUT`, `PLC_RATES_TIMEOUT` | `20`, `5` | Command timeouts, seconds. |
| `PLC_IMPORT_MAX_MB` | `512` | Largest bundle the web UI accepts. |
| `PLC_PRIVATE_FILES` | on in a container | Write files owner-only. |
| `PLC_REG_PROFILES_FILE` | `regulatory/profiles.json` | The regulatory profiles to load. |

**Runtime settings** are set on the web UI's **Configure** page and applied
live: time zone, regulatory profile, capture interval, reverse-direction
captures, how long scheduled captures are kept, the per-link capture cap, the
daily analysis time, how many analyses are kept, and the decoder-check
interval. Each can also be given in the environment (`PLC_TIME_ZONE`,
`PLC_REG_PROFILE`, `PLC_SPECTRAL_INTERVAL`, `PLC_REVERSE_CAPTURES`,
`PLC_CAPTURE_MAX_AGE_H`, `PLC_CAPTURE_KEEP`, `PLC_ANALYSIS_TIME`,
`PLC_ANALYSIS_KEEP`, `PLC_XCHECK_INTERVAL`) as a starting value for a new
deployment: a value saved in the UI takes precedence, and the UI's **reset**
returns a setting to the environment's value (or the built-in default).

## The web UI

- **View:** the network map, the anchor (the adapter you view the network from)
  and peer, the pair's live stats and health, the spectrum and waterfall views,
  and the daily summary. Hover over any control for an explanation.
- **Files:** stored captures and daily analyses: download, retire, delete;
  export and import.
- **Configure:** adapter labels, each with the time it applies from (so
  earlier data can keep the old one), and runtime settings.
- **Status:** the server, the adapters and command health.
- **About** and **Reference:** how to read the graphs, and background on
  powerline, regulatory notching and the terms used.

## Export and import

A bundle is a zip of the settings, adapter labels, captures and daily analyses,
with a checksummed manifest. A bundle from 0.2.0 or later can't be imported into
0.1.x; the other way round works. Export from the Files tab or:

```sh
python3 collector/bundle.py export [--scope config|data|all] [-o FILE]
python3 collector/bundle.py import FILE [--scope config|data|all] [--dry-run] [--on-conflict imported|existing]
```

Import checks every file before anything changes, shows what is new, identical
or conflicting, and lets you choose per conflict. Importing from the web UI is
only available when `PLC_UI_TOKEN` is set.

## Security

- **Read-only towards the adapters.** pln-monitor never writes to an adapter
  and needs no device keys (DAK/NMK).
- **Raw network access.** It needs `CAP_NET_RAW` (and host networking in a
  container), so it is not network-isolated by design. The container runs as
  an unprivileged user and only the three open-plc-utils tools can use the
  capability; it deliberately doesn't use `no-new-privileges`, which would
  stop that working (see `docs/design.md`, section 17).
- **The web UI has no login.** Anyone who can reach the port can view
  everything. The same-origin check only stops other web pages from making
  changes through your browser; without `PLC_UI_TOKEN`, anything else on the
  network can make changes (delete captures and analyses, relabel adapters,
  change settings). Set `PLC_UI_TOKEN` if the port is reachable by machines or
  people you don't trust, and keep the ports on a trusted network, restricted
  with `PLC_BIND` or a firewall, or behind a reverse proxy with
  authentication. The collector's startup log warns when no token is set and
  the port isn't limited to this host.
- Inputs are validated before they reach a file path or a command line,
  imports are checked file by file, and the page runs under a strict Content
  Security Policy. Details in [docs/design.md](docs/design.md).

## Limitations

- Tone maps are a proxy for the channel: they show the bits the modems chose,
  not measured SNR or radiated power.
- Only links involving an adapter that answers management requests can be
  read; reading a remote pair relays over the powerline and some firmware
  refuses it.
- Only tested with QCA7500 adapters (Netgear PLP1200); see
  [Which adapters work](#which-adapters-work).
- `int6ktone` only reports carriers up to about 30 MHz, so the decoder check
  covers that range.

## Tests

`tests/run.sh` runs the test suite against fake open-plc-utils tools: no
adapters or root needed. See [tests/README.md](tests/README.md).

## Repository layout

| Path | Contents |
| --- | --- |
| `collector/` | The service: poller, Prometheus exporter, parsers, export/import. |
| `web/` | The web UI page, its server and the plots. |
| `analysis/` | The daily analysis. |
| `regulatory/` | Regulatory profiles. |
| `plctone-patch/` | The AV2 tone-map fix for open-plc-utils, its test, the pinned upstream commit and a build script. |
| `tests/` | The test suite (no hardware needed): `tests/run.sh`. |
| `deploy/` | Dockerfile, compose files and a Portainer stack (see `deploy/README.md`). |
| `.github/` | CI and release workflows (see `docs/releasing.md`). |
| `grafana/` | Grafana dashboard, Prometheus scrape example. |
| `samples/` | Example command output, used by tests and the About page. |
| `docs/` | Design and rationale, tone-map findings, releasing, roadmap. |
| `tools/` | `plp-flash.sh`, a firmware flasher **not** part of pln-monitor (see `tools/README.md`). |

## Licence

ISC (see `LICENSE`). open-plc-utils is also ISC, so the `plctone` fix can be
offered upstream.
