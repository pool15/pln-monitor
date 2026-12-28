# collector

The pln-monitor service: polls the adapters with open-plc-utils (including the
patched `plctone`), stores tone-map captures, serves the web UI (from `web/`)
and a Prometheus `/metrics` endpoint, and runs retention. Start it with
`collector.py` (see the top-level README); its docstring lists every setting.

- `collector.py`: the service.
- `plctone_parse.py`, `topology_parse.py`, `linkstats_parse.py`: parsers for
  the command output (each also usable on its own).
- `labels.py`: adapter labels and the times they apply from: the rules.
- `regprofile.py`: loads the regulatory profiles.
- `bundle.py`: export and import.

Metrics are scalars only, never the per-carrier tone map (cardinality): PHY
rates, link state, member and station counts, link counters (all links, and block
totals for each) and FEC BER,
tone-map summaries (active carriers, mean bits, band edge, channel-gap count),
the decoder check, and poll and collector health.

Three cadences: topology and the all-links counters every `PLC_SCRAPE_INTERVAL`
seconds; each link's own statistics every minute; tone maps on the capture
interval set in the UI, or on demand.

`bundle.py`: export and import of the config and dataset (one zip), shared by
the web UI and its own command line:

```sh
python3 collector/bundle.py export [--scope config|data|all] [-o FILE]
python3 collector/bundle.py import FILE [--scope config|data|all] [--dry-run] [--on-conflict imported|existing]
```

It uses `PLC_DATA_DIR`. Without `--on-conflict`, conflicts are asked about one
by one.
