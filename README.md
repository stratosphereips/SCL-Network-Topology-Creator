# Network Topology Builder

A [StratoCyberLab](https://github.com/stratosphereips/StratoCyberLab) plugin
for designing and running lab networks: routed networks, Ubuntu hosts,
services, background traffic and attackers, deployed as Docker containers.
It can also build networks of [Slips](https://github.com/stratosphereips/StratosphereLinuxIPS)
sensors that share detections over P2P, to test federated detection.

The plugin is a web UI and an HTTP API on `127.0.0.1:9002`. It writes a
`docker-compose.yml` per topology and starts it through the Docker socket.

## Quick start

```bash
cd /path/to/stratocyberlab
git clone https://github.com/stratosphereips/SCL-Network-Topology-Creator.git plugins/network-topology
cd plugins/network-topology
docker compose up -d --build
```

Open `http://127.0.0.1:9002` (or the plugin page in the SCL dashboard). The
port listens on localhost only; from another machine use an SSH tunnel:
`ssh -N -L 9002:127.0.0.1:9002 user@server`.

You can design and save topologies right away. Images are only needed to
start topologies with Slips sensors or service hosts (next section).

## Building the images

```bash
./build-images.sh [slips_branch_or_commit]   # or "Build images" in the UI
```

This builds three images:

| Image | What it is |
|---|---|
| `federation_network-slips` | Slips from the given branch or commit (default `fl_module_jan_rebased`), plus the lab layer and the sensor configs |
| `federation_network-service` | a host running any mix of FTP, SNMP, web and SQLite services |
| `federation_network-attacker` | Ubuntu with nmap and hydra, for scripted attacks |

Slips is built from the official repository at one exact commit; the commit is
recorded as the image label `org.stratosphere.slips.commit`.

## Designing a topology

A topology has networks (each a `10.77.<n>.0/24` subnet), routers, and hosts.
Every host has a **profile**:

- **Slips variant** (`strong`, `middle`, `weak`, or none): makes the host a
  Slips sensor. The variants enable fewer detection modules from strong to
  weak; see `federation/slips/configs/variants.yaml`.
- **Services**: tick any of `ftp`, `snmp`, `web`, `sqlite`, `apache`.
- **Connections**: background traffic, each a type, an optional target host
  and a cron schedule (e.g. browse Wikipedia every 5 minutes, check the FTP
  server every minute). Types are defined in `connections.json`; add your own
  there.
- **Static attacker**: a host of type *Static attacker* scans its subnet and
  brute-forces SSH every `ATTACK_INTERVAL` seconds (default 60) once the file
  `/tmp/start_static_attacker` exists in it.
- **Repeats**: clone the host N times with their own names and addresses.

Networks with internet access are NATed through the root router. Hosts are
addressed by hostname, so topologies contain no hardcoded IPs.

Three ready topologies are in `topologies/` (`small`, `medium`, `large`), each
with an `inventory.md` describing its hosts and traffic.

## Running a topology

Start and stop topologies through the API, by hand or from the
[Experiment Runner](https://github.com/stratosphereips/SCL-Federation-Experiment-Runner)
plugin:

```bash
curl -s http://127.0.0.1:9002/api/topologies                           # list
JOB=$(curl -s -X POST http://127.0.0.1:9002/api/topologies/<id>/start -d '{}' \
      | python3 -c 'import sys,json;print(json.load(sys.stdin)["job_id"])')
curl -s http://127.0.0.1:9002/api/jobs/$JOB                            # until "completed"
curl -s -X POST http://127.0.0.1:9002/api/topologies/<id>/stop -d '{}'
```

Each Slips sensor's logs are written live to the host, under
`<EXPERIMENTS_ROOT>/<experiment>/<sensor>/` (`EXPERIMENTS_ROOT` defaults to
`/var/lib/scl-experiments`; `<experiment>` is the `log_name` given to
`start`, else the topology name).

## HTTP API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/topologies` | list saved topologies |
| `POST` | `/api/topologies` | create or update a topology (JSON body) |
| `GET` | `/api/topologies/<id>` | one topology |
| `POST` | `/api/topologies/<id>/start` | deploy it (returns a `job_id`) |
| `POST` | `/api/topologies/<id>/stop` | tear it down (returns a `job_id`) |
| `GET` | `/api/images` | which images exist, and their Slips commit |
| `POST` | `/api/images/build` | build the images (`{"slips_branch": ..., "slips_ref": ...}`) |
| `GET` | `/api/jobs/<job_id>` | status of a background job |
| `POST` | `/api/generate-data` | AI-generated seed data for hosts (uses the SCL LLM) |

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `EXPERIMENTS_ROOT` | `/var/lib/scl-experiments` | where Slips logs are written on the host |
| `SIM_DNS` | `8.8.8.8,1.1.1.1` | resolvers for hosts on internet-enabled networks |
| `SLIPS_REPO`, `SLIPS_BRANCH` | official repo, `fl_module_jan_rebased` | what `build-images.sh` builds Slips from |

## Tests

```bash
python3 -m pytest tests            # unit tests, no Docker needed
SCLLONG=1 python3 -m pytest tests  # also build and run the images (needs Docker)
```

## Files

| Path | Content |
|---|---|
| `app.py` | the UI, API, compose generation and deployment |
| `connections.json` | background traffic types |
| `federation/` | the Slips and service images: Dockerfiles, entrypoints, traffic scripts, sensor configs |
| `attacker/` | the static attacker image |
| `topologies/` | the bundled small / medium / large topologies |
| `make_inventory.py` | writes a topology's `inventory.md` |
