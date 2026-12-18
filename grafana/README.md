# grafana

`pln-monitor.json` is a Grafana dashboard for pln-monitor's Prometheus
metrics. It needs Grafana 10 or later and a Prometheus data source that
scrapes one or more collectors.

## Prometheus

Add a scrape job for each collector's metrics port (`PLC_METRICS_PORT`, default
9712); `prometheus.example.yml` shows one. Scrape at the collector's
`PLC_SCRAPE_INTERVAL` (default 15 s): faster scrapes only repeat the same
values. Check the job with `promtool check config`, reload Prometheus, and
confirm the targets are UP on its `/targets` page.

## Installing the dashboard

Either:

- **Import it in the UI:** Dashboards → New → Import, then upload
  `pln-monitor.json`.
- **Provision it from files:** copy `provisioning/pln-monitor.yaml` into
  Grafana's `provisioning/dashboards/` directory, and put `pln-monitor.json`
  in the directory the file's `path` names. Grafana reloads it when the file
  changes; edits made in the UI are refused (`allowUiUpdates: false`), so
  change the file instead.

The dashboard has no fixed data source: pick one from the **Data source**
menu at the top.

### grafana.com version

`pln-monitor.grafana-com.json` is the same dashboard in the format grafana.com's
dashboard library expects (with `__inputs` and `__requires` sections, so the
importer is asked for a Prometheus data source). It is generated from
`pln-monitor.json` by `make-grafana-com.py`; edit `pln-monitor.json` and re-run
the script rather than editing the generated file. `tests/run.sh` fails if the
two have drifted apart.

## Several collectors

The **Job**, **Instance** and **Remote adapter** menus select which
collectors and links to show; all default to everything. Every graph labels
its lines by instance, so two collectors (for example an on-host one and a
container on another architecture) can be compared side by side. Two
collectors on the same powerline network see the same adapters; each reports
from the adapter nearest its own host (its `LOC` adapter), which may or may not
be the same one.

Run only one collector per host interface. open-plc-utils accepts any reply of
the right message type that reaches the interface, so two collectors on one
host would take each other's replies. Collectors on different hosts are kept
apart by the kernel: an adapter replies to the requesting host's MAC address,
and only frames addressed to a host (or broadcast) reach it. The exception is
an interface in promiscuous mode, which sees other hosts' traffic too. (Two
collectors on different hosts sharing one adapter hasn't been tested at
length.)

## What it shows

| Section | Panels | Metrics |
| --- | --- | --- |
| Overview | Collector reachable, adapters on the network, links up, failing polls; an adapter table with identity and PHY rates; a collector table with version, commit, architecture and container | `up`, `plc_member_count`, `plc_link_up`, `plc_poll_ok`, `plc_station_info`, `plc_*_phy_rate_mbps`, `plc_collector_info` |
| PHY rates | TX and RX PHY rate per link | `plc_tx_phy_rate_mbps`, `plc_rx_phy_rate_mbps` |
| Traffic and errors | Powerline throughput, PB error ratio, FEC bit-error rate, MPDU traffic and collisions, MPDU failures (the local adapter's totals over all its links) | `plc_tx/rx_*_total`, `plc_rx_fec_ber_pct` |
| Tone maps | Mean bits per carrier, active carriers, band edge, channel gaps per link (local → peer) | `plc_mean_bits_per_carrier`, `plc_active_carriers`, `plc_band_edge_mhz`, `plc_channel_gap_carriers` |
| Decoder cross-check (collapsed) | Last result (OK, DISAGREE, or NOT RUN when a read failed), match ratio, carrier shift | `plc_tonemap_xcheck_*` |
| Collector (collapsed) | Poll status, age and duration; memory, CPU, file descriptors, uptime | `plc_poll_*`, `plc_last_poll_timestamp_seconds`, `plc_collector_*` |

Collector restarts are marked on every graph. Each panel's description
(the ⓘ by its title) says what it shows and how to read it.

The per-carrier tone maps, SNR and the waterfall are not in Prometheus (too
many series); they stay in pln-monitor's own web UI.

## Metrics

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `plc_up` | gauge | | 1 while the collector runs |
| `plc_member_count` | gauge | | Adapters visible on the network |
| `plc_station_count` | gauge | | Remote stations seen from the local adapter |
| `plc_station_info` | gauge | `mac`, `bda`, `tei`, `location`, `role`, `chipset`, `firmware` | Adapter identity (always 1) |
| `plc_link_up` | gauge | `mac` | 1 if a remote adapter reports PHY rates |
| `plc_tx_phy_rate_mbps`, `plc_rx_phy_rate_mbps` | gauge | `mac` | PHY rates between the local adapter and `mac` |
| `plc_{tx,rx}_pbs_{pass,fail}_total` | counter | `device` | Physical blocks passed and failed |
| `plc_{tx,rx}_mpdu_{ackd,fail}_total`, `plc_tx_mpdu_coll_total` | counter | `device` | MPDUs acknowledged, failed, collided |
| `plc_rx_ber_{pass,fail}_total` | counter | `device` | FEC bits passed and failed |
| `plc_rx_fec_ber_pct` | gauge | `device` | FEC bit-error rate (percent) |
| `plc_linkstats_counter_drops_total` | counter | `device` | Times the adapter's totals fell (an adapter left, or the local one restarted) and the collector carried them forward |
| `plc_active_carriers` | gauge | `peer` | Carriers carrying bits |
| `plc_mean_bits_per_carrier` | gauge | `peer` | Mean bits per active carrier |
| `plc_band_edge_mhz` | gauge | `peer` | Highest active carrier |
| `plc_channel_gap_carriers` | gauge | `peer`, `profile` | Dead carriers outside the profile's notches |
| `plc_tonemap_xcheck_ok`, `_ran`, `_timestamp_seconds` | gauge | `anchor`, `peer` | Last decoder cross-check attempt: whether the readers agreed, and whether they could be compared at all (`ok` is 0 too when `ran` is 0) |
| `plc_tonemap_xcheck_match_ratio`, `_shift_carriers` | gauge | `anchor`, `peer` | Its measurements; absent when it couldn't run |
| `plc_poll_ok`, `plc_poll_duration_seconds`, `plc_last_poll_timestamp_seconds` | gauge | `source` | Per-source poll health |
| `plc_collector_uptime_seconds`, `_resident_memory_bytes`, `_open_fds` | gauge | | Collector process |
| `plc_collector_cpu_seconds_total` | counter | | Collector CPU time |
| `plc_collector_info` | gauge | `version`, `commit`, `arch`, `python`, `container` | Collector build and runtime (always 1) |

`device` is the local adapter's MAC; `mac` and `peer` are remote adapters'.

The link counters are the local adapter's totals over its current links, so the
adapter's own figures fall whenever another adapter leaves the network. The
collector carries them forward so the exported counters never fall (otherwise
every `rate()` would show a huge false spike); their values therefore differ
from what `plcstat` prints. See `docs/design.md`, section 7.
The link-statistics counters are the adapter's own and restart from zero when
the adapter does.
