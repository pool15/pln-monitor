# deploy

Running pln-monitor in Docker. Released images are published at
`ghcr.io/pool15/pln-monitor` for linux/amd64 and linux/arm64.

It needs a Linux host with Docker on the same Ethernet segment as one of your
adapters. Docker Desktop on Windows or macOS can't reach a physical network
card at layer 2, so it won't work there.

| File | For |
| --- | --- |
| `docker-compose.yml` | Running the published image with Docker Compose. |
| `portainer-stack.yml` | Running the published image as a Portainer stack. |
| `docker-compose.build.yml` | Building the image from a checkout instead (with `docker-compose.yml`). |
| `.env.example` | Every setting, with its default and an explanation. |
| `Dockerfile` | The image. |

## Docker Compose

Put `docker-compose.yml` and `.env.example` in one folder, then:

```sh
cp .env.example .env          # set PLC_IFACE to the interface your adapter is on
docker compose up -d
```

Then open `http://<host>:8080/`, and point Prometheus at
`http://<host>:9712/metrics` (see `grafana/`). To follow the collector's log:

```sh
docker compose logs -f
```

To update: `docker compose pull && docker compose up -d`. The image tag `0.2`
follows the newest 0.2.x release; pin a full version such as `0.2.0` in
`docker-compose.yml` to update only when you choose.

## Portainer

Stacks → Add stack → Web editor: paste `portainer-stack.yml`. Under
**Environment variables**, add `PLC_IFACE` and any other settings from
`.env.example`; Portainer passes them to the container (through the
`stack.env` file the stack refers to). To update, use **Update the stack**
with the option to re-pull the image turned on.

## Building from a checkout

To run your own build (for example to test a change on a host with an
adapter), from the repository root:

```sh
cp deploy/.env.example deploy/.env      # set PLC_IFACE
PLN_COMMIT=$(git rev-parse HEAD) docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.build.yml up -d --build
```

`PLN_COMMIT` labels the build with its commit, shown on the Status page and in
`plc_collector_info`. The image is tagged `pln-monitor:local`; a Portainer
stack can use it by changing its `image:` line.

## What the compose files set

| Setting | Why |
| --- | --- |
| `network_mode: host` | HomePlug management frames are raw layer 2, not IP; the tools need the host's interfaces. The web UI and metrics ports are host ports. |
| `cap_drop: [ALL]`, `cap_add: [NET_RAW]` | The only capability needed. Only the three open-plc-utils tools can use it. |
| `read_only: true`, `tmpfs: /tmp` | The image can't be changed at run time; `/tmp` holds plot scratch files. |
| `env_file` | `PLC_IFACE` (required) and any other settings. |
| volume `pln_data` at `/data` | Captures, analyses, settings and adapter labels. |
| `restart: unless-stopped`, log rotation | Usual for a long-running service. |

The image runs as an unprivileged user (uid 10001) and has no setuid or
setgid files. It does **not** use `no-new-privileges`, deliberately: that
option would stop the tools' capability from working. Don't add it, and
don't run the image without `CAP_NET_RAW`. The reasoning, and the
alternative that was rejected, is in `docs/design.md`, section 17, "Container
privileges".

Only one collector per host interface: two on one host would take each
other's replies (see `docs/qca7500-tone-maps.md`). Stop a collector run from
source before starting the container on the same host.

## Settings

`PLC_IFACE`, the ports, `PLC_BIND` and `PLC_UI_TOKEN` come only from the
environment. The runtime settings (time zone, capture interval, retention and
so on) belong to the web UI's Configure page; a value for one of them in the
environment is just its starting value for a new deployment. Once a value is
saved in the UI (or arrives with an import) it takes precedence, and **reset**
returns to the environment's value. See `.env.example`.

## Data

The named volume `pln_data` gets the right ownership automatically. To keep
the data in a host folder instead, mount it at `/data` and give it to uid
10001 first:

```sh
sudo install -d -o 10001 -g 10001 -m 0700 /srv/pln-monitor
```

Inside the container, everything the app writes is owner-only.

## Moving an existing installation into the container

Use export and import (`collector/bundle.py`; see the main README):

1. On the old host, export a bundle: from the web UI (Files tab, export), or
   `sudo PLC_DATA_DIR=/var/lib/pln-monitor python3 collector/bundle.py export -o pln.zip`.
2. Start the container.
3. Import the bundle, either:
   - in the web UI (Files tab, import), which needs `PLC_UI_TOKEN` set; or
   - from the command line, copying it into the data volume as the
     container's user and importing it there (`pln-monitor-pln-monitor-1` is
     the container's name under Docker Compose; `docker ps` lists it):

     ```sh
     docker exec -i pln-monitor-pln-monitor-1 sh -c 'cat > /data/import.zip' < pln.zip
     docker exec -it pln-monitor-pln-monitor-1 python3 /opt/pln-monitor/collector/bundle.py import /data/import.zip
     docker exec pln-monitor-pln-monitor-1 rm /data/import.zip
     ```

     (`docker cp` would leave the file owned by root and unreadable to the
     app.)

Import shows what is new, identical or conflicting and asks per conflict;
older captures beyond the retention settings are retired automatically.

## Checking an image

`tests/container.sh IMAGE` runs an image the way the compose files do and
checks that the tools can open raw sockets without root, that no
setuid/setgid files are left, and that the web UI and metrics work (against
stand-in tools, so no adapter is needed). CI runs it on every build; see
`docs/releasing.md`.

## Troubleshooting

- **"no adapters visible on …"**: `PLC_IFACE` is wrong, or that interface has
  no path to an adapter. `ip link` lists the host's interfaces.
- **Tools fail with "Operation not permitted"**: the container runs with
  `no-new-privileges`, or without `CAP_NET_RAW`. Use the compose file's
  settings.
- **Permission errors under `/data`**: a host folder mounted there isn't owned
  by uid 10001 (see Data).
- **The Status page shows "dev" as the version**: the image was built from a
  checkout rather than pulled from a release.
