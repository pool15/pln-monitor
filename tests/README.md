# tests

```sh
tests/run.sh                    # everything that needs no hardware
tests/run.sh --opu DIR          # also the plctone patch's replay test
```

No adapters and no root needed: `fakebin/` holds stand-ins for `plcstat`,
`plctone` and `int6ktone` that replay the captures in `samples/`. The runner
starts two collectors on loopback ports (A with `PLC_UI_TOKEN` set and a
regulatory profile given in the environment, B with neither), runs the
scripts below, stops the collectors and exits non-zero if anything failed,
printing the collectors' logs.

| Script | Checks |
| --- | --- |
| `smoke.py` | The collector starts, finds the network and serves the web UI, its API, the network map, a matplotlib plot and `/metrics`. Can also be pointed at a running collector (see the script's docstring). |
| `hostile.py` | Request forgery and token checks, request size limits, settings bounds, hostile MAC addresses (never reach a command line), path traversal, security headers, import gating. |
| `roundtrip.py` | Export and import through the UI and the CLI: conflicts, choices, retention, cancel, and 23 malicious bundles (zip-slip, symlinks, bad checksums, zip bombs and so on), none of which may change anything. |
| `counters.py` | The all-links counters never fall: a fall is carried forward, across collector restarts too; bad state files are ignored; SIGTERM saves the state. Runs its own collector. |
| `slots.py` | The daily analysis's mains-cycle slot and stale-capture findings, on synthetic captures with known weaknesses; a manual capture that repeats the last one is reported. |
| `labels.py` | Adapter labels and the times they apply from: changes, swaps, corrections and refusals; the upgrade from `aliases.json`; what summaries and graphs show after a change; export and import. |
| `links.py` | Per-link statistics: totals, the 15-minute window, counter resets, adapters leaving, failed reads. |

`hostile.py` leaves a capture in collector B that `roundtrip.py` exports, so
they run in that order.

Before starting the collectors, the runner also builds `/metrics` from the
sample captures, and checks that `grafana/pln-monitor.grafana-com.json` is up
to date with `grafana/pln-monitor.json`.

Needs Python 3.11+ with numpy and matplotlib. The tests use ports
18081/18082 (web) and 19081/19082 (metrics) on 127.0.0.1; set
`PLN_TEST_PORT_A`, `PLN_TEST_PORT_B`, `PLN_TEST_METRICS_A` and
`PLN_TEST_METRICS_B` to move them.

`container.sh IMAGE` checks a built image: the tools open raw sockets as the
image's non-root user with only `CAP_NET_RAW`, no setuid/setgid files remain,
and `smoke.py` passes against the container (with the stand-in tools).

CI runs `run.sh` and `container.sh` (on amd64 and arm64) for every push and
pull request; see `docs/releasing.md`.

Not covered: real adapters. Before a release, run the candidate on a host with
an adapter and check the web UI, the decoder cross-check and the metrics.
