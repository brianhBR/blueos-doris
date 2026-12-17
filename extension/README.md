# DORIS - Deep Ocean Research and Imaging System

A BlueOS extension for deep ocean research and imaging operations.

## bh-0.6 safe-surface wiring

Lua owns release policy and mirrors every release request to both controllers:
it drives the Navigator relay on `DORIS_RELAY_CH` and repeatedly sends the
`RELAY` request over MAVLink, which AGT firmware v0.3.0 or newer uses to drive
AGT Relay 2. One software build therefore covers legacy Navigator-wired systems
and AGT-wired systems.

Wire the release actuator to exactly one output. Never wire it to both
Navigator SERVO14 and AGT Relay 2: two independent controller outputs driving
one relay input is not a supported electrical configuration. Set
`DORIS_RELAY_CH=-1` on AGT-wired systems to leave the Navigator output idle.

The backend blocks mission start only when neither release path is usable. A
single degraded path — for example AGT firmware older than v0.3.0, or Navigator
frame parameters that do not match — starts the mission with a warning that
release redundancy is reduced.

AGT-requested host shutdown is enabled by default and is independent of which
controller owns the release actuator. One fresh post-dive `STATE=4` is the
AGT's sole surface authority and starts its three-minute powered logging dwell.
Lua remains armed and continues sending telemetry so ArduPilot keeps MCAP and
BIN logging throughout that dwell. The backend then commands and verifies
disarm, quiesces the dive, runs `sync`, sends `PWR_ACK=1` from system
1/component 191 until the AGT confirms `PWR_STAGE=2`, and only then asks BlueOS
Commander to power off. Operators
can persistently enable **Bench mode** on the AGT sensor card: BlueOS still
disarms and closes the dive on `PWR_SHDN`, but withholds both `PWR_ACK` and host
poweroff so the payload remains powered.

Component 191 is `MAV_COMP_ID_ONBOARD_COMPUTER`, which BlueOS's mavlink-server
also advertises for itself. A successful HTTP injection only proves that the
router accepted the message, not that the AGT received it, so BlueOS repeats
the ACK and waits for the AGT's named-float confirmation before halting.

The bh-0.6 MAVLink names are `RELAY` (Lua request), `AGT_CAP` (capability
bitmask), `REL_STAT` (legacy physical release state), `PWR_SHDN` (`1` requests
shutdown and `0` resets the request), `PWR_ACK=1`, and `PWR_STAGE` (`1` awaiting
ACK, `2` ACK accepted, `3` payload off).
Only capability bit 1 gates the shutdown ACK; release readiness evaluates bit 0
separately. Names are intentionally at most ten characters for
`NAMED_VALUE_FLOAT`.

## How the AGT reaches the autopilot

The AGT is a MAVLink serial device. `ardupilot-manager` hands it to ArduPilot
as **port G**, which the Linux HAL maps to SERIAL6, and the DORIS frame sets
`SERIAL6_PROTOCOL=2` and `SERIAL6_BAUD=57` to match. The frame also sets
`GPS_TYPE=14` (the MAV backend), so position arrives as `GPS_INPUT` over that
link rather than from a GPS attached to a port of its own. One link therefore
carries the AGT's GPS, the release named floats and the safe-surface
handshake — lose it and all three go at once, with the AGT tile going blank as
the only outward sign.

The extension reconciles this mapping on startup, so it is not a manual step.
It will not touch the configuration unless it has to, because writing it
restarts the autopilot:

- An entry that already resolves to the AGT is left alone, whatever it is
  named. Renaming a working port is not worth a restart.
- A missing or stale entry is rewritten to the adapter's
  `/dev/serial/by-id` name.
- Ports other than the AGT's are passed through untouched, and an empty port
  list is refused rather than completed, since the Navigator's UARTs cannot be
  reconstructed from here.
- The repair is skipped entirely while a dive record is open or the vehicle is
  armed.

Prefer `by-id` over `by-path` if you ever set this by hand. `by-path` encodes
the physical USB socket, and a Pi 5 puts its USB-2 and USB-3 sockets behind
different host controllers, so moving the plug renames the device. The saved
entry then names something that does not exist and `ardupilot-manager` drops it
silently — no error, no log line, just a vehicle that dives with no AGT.

Note that the AGT is only ever reachable through one path at a time. Adding a
serial endpoint on the same device in BlueOS's MAVLink endpoint list puts a
second reader on the same tty, and the two readers split the byte stream
between them.

## Surface detection

`ASCENT` ends in one of two ways. The fast path is a 3D GPS fix together with
depth under `DORIS_DPT_GAT`, unchanged. The fallback is depth alone: every
sample in a `DORIS_SRF_SEC` window (default 30 s) shallower than `DORIS_SRF_DPT`
(default 1.5 m, and never allowed above `DORIS_DPT_GAT`), with the window
spanning at least 0.02 m.

The fallback exists because a fix used to be mandatory, and measured over four
dives it arrived 17 s, 6.8 min, 30.4 min, and 38.7 min after the vehicle was
already floating — `RECOVERY` followed within a second of the fix every time, so
acquisition was the only thing gating the end of the mission.

The span requirement is what makes depth safe to rely on. A stuck sensor reads
shallow and perfectly steady, which is indistinguishable from floating; across
146 surface windows the quietest real one still held 0.070 m of spread.

## Post-dive processing

Reaching the surface no longer processes or immediately closes the dive. Lua
stays armed and keeps terminal `STATE=4` and telemetry publishing while the AGT
holds the payload up for its three-minute surface-logging dwell. When
`PWR_SHDN=1` arrives, the shutdown service disarms and verifies the vehicle,
then quiesces in seconds: it stops any remaining camera recorder, records the
dive stamp and bottom mode, closes the dive as completed, and marks it pending
processing. The bottom mode is recovered from the dive's saved configuration
snapshot because Lua no longer calls the finalize endpoint.

Everything expensive runs later, when an operator presses **Process Dive** on the
Previous Dives page with the vehicle on deck:

| Endpoint | Purpose |
|---|---|
| `POST /api/v1/dive/history/:dive_id/process` | Start a run; returns a `session_id`, or 409 if one is already in flight |
| `GET /api/v1/dive/process/status?session_id=&from_line=` | Poll steps and log lines; omit `session_id` to re-attach to the latest run |

The job builds per-phase MP4s and verifies them before releasing the raw `.ts`
segments. It then gathers everything for the dive into one dated folder:

```
DORIS/
  2026-12-09_DorisHawaiiDock3/     videos, photos and the telemetry CSV
    System Logs/
      autopilot/                   ArduPilot BIN logs
      telemetry/                   BlueOS recorder .mcap
      dive_record/                 dive record and video manifest
      camera/                      camera stream log, RadCam Spy session logs
      kernel/                      dmesg
      extension/                   DORIS extension and power logs
  Unprocessed/dive_<stamp>/        recordings waiting to be processed
```

The folder name is the UTC start date and the dive name as typed, with spaces
turned into `_` and characters a FAT stick cannot hold removed.

The camera records straight to a mounted flash drive. Without one, it records
to `userdata/DORIS` on the vehicle and processing builds the same tree there.
Recording refuses to start, or stops cleanly, when the SD card falls below
`internal_min_free_mb` (4 GB), and the home screen warns before a deploy that
would record to the vehicle. Processing the dive again with a flash drive
inserted copies its folder to the stick, then removes the vehicle's copy once
every file has verified.

Every copy is size-verified and the stick is flushed before the UI reports it
safe to remove. Recordings are removed from `Unprocessed` only once all their
files have a verified copy in the dive folder. Only one run happens at a time,
and runs are safe to repeat. Sticks written by older builds (`DORIS/dives/`,
`DORIS/system/`) are still read by the media library.

To collect RadCam Spy logs while that extension is stopped, add a read-only bind
to this extension's Custom Settings under `HostConfig.Binds`:

```
"/usr/blueos/extensions/radcam-spy:/tmp/storage/radcam_spy:ro"
```

Without it the logs are fetched over that extension's HTTP API instead, which
only answers while it is running.

## Features

- **Real-time System Status**: Battery, storage, and CPU monitoring
- **Location Tracking**: GPS position with satellite count
- **Network Management**: WiFi scanning and connection via BlueOS
- **Mission Programming**: Configure and manage research missions
- **Sensor Configuration**: Monitor and configure connected modules
- **Media Management**: Access captured images and video
- **BlueOS Integration**: Automatic service registration and discovery

## Architecture

```
blueos-doris-extension/
├── frontend/              # Vue 3 + TypeScript web interface
├── backend/               # Python + Robyn API server
│   └── src/doris/
│       ├── routes/        # API endpoints
│       ├── services/      # BlueOS service integrations
│       └── models/        # Pydantic data models
├── .github/workflows/     # CI/CD deployment
├── Dockerfile             # BlueOS extension container
└── docker-compose.yml     # Local development setup
```

## Quick Start

### Using Docker (Recommended)

```bash
# Build the image
docker build -t doris:latest .

# Run locally
docker run -p 8095:8095 --add-host=host.docker.internal:host-gateway doris:latest
```

Then open http://localhost:8095

### Using Docker Compose

```bash
# Edit docker-compose.yml to set your BlueOS IP if needed
docker-compose up --build
```

## Development

### Prerequisites

- Node.js 20+ with Yarn
- Python 3.11+
- Docker (for container builds)

### Local Development

1. **Start the frontend dev server:**

```bash
cd frontend
yarn install
yarn dev
```

2. **Start the backend:**

```bash
cd backend
uv sync
uv run python -m doris.main
```

3. **Configure BlueOS connection:**

Set the environment variable to point to your BlueOS instance:

```bash
export DORIS_BLUEOS_ADDRESS=http://192.168.2.2
```

### Editing `doris.lua`

ArduPilot vendors Lua with `MAXVARS` lowered from upstream's 200 to 100, so the
main chunk may hold at most 100 locals open — that is, `local` declarations at
column 0. Desktop Lua and SITL will not catch an overrun; the vehicle rejects the
script and names whichever declaration landed on slot 101, which is normally not
the line that needs changing. `tests/test_lua_limits.py` counts the chunk and
fails while ten slots remain. When it does, group related values into a table
(as the `prm` parameter handles are) rather than freeing a single slot.

### Building for Production

```bash
# Build frontend
cd frontend && yarn build

# Run backend (serves frontend)
cd backend && python -m doris.main
```

## Docker

### Build Optimization

The Dockerfile is optimized for layer caching. Only changes to `pyproject.toml` will trigger a full rebuild (including `uvloop` compilation which takes ~10 minutes). Source code changes use cached dependencies for fast rebuilds (~30 seconds).

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `DORIS_BLUEOS_ADDRESS` | `http://host.docker.internal` | BlueOS API base URL |
| `DORIS_PORT` | `8095` | Backend server port |
| `DORIS_HOST` | `0.0.0.0` | Backend bind address |

## BlueOS Extension

When installed as a BlueOS extension, DORIS automatically connects to BlueOS services via `host.docker.internal`.

### Service Registration

DORIS implements the `/register_service` endpoint for BlueOS Helper discovery. This allows BlueOS to:

- Display DORIS in the extensions menu
- Set up automatic nginx routing
- Show service metadata (icon, description, version)

### Installation

**From Docker Hub:**
```
sailorman225/blueos-doris:latest
```

**From GitHub Container Registry:**
```
ghcr.io/brianhBR/blueos-doris:latest
```

1. In BlueOS, go to **Extensions → Install from URL**
2. Enter one of the Docker image URLs above
3. DORIS will appear in the extensions menu

### BlueOS APIs Used

| Service | Port | Purpose |
|---------|------|---------|
| WiFi Manager | 9000 | Network scanning and connection |
| MAVLink2Rest | 6040 | GPS, battery, and vehicle data |
| Linux2Rest | 6030 | System information and storage |
| Ping Service | 9110 | Sonar sensor data |
| Camera Manager | 6020 | Camera control |
| Bag of Holding | 9101 | Persistent storage |

## API Documentation

When running, API documentation is available at:

- **OpenAPI (Swagger)**: http://localhost:8095/docs

### Key Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/register_service` | BlueOS service registration |
| GET | `/api/v1/health` | Health check |
| GET | `/api/v1/system/status` | System status (battery, storage, location) |
| GET | `/api/v1/network` | Network information |
| GET | `/api/v1/sensors/modules` | Connected modules |
| GET | `/api/v1/missions` | List missions |
| POST | `/api/v1/missions` | Create mission |
| GET | `/api/v1/media/files` | List media files |

## Deployment

### GitHub Actions

The repository includes automated deployment to both Docker Hub and GitHub Container Registry:

```yaml
# .github/workflows/deploy.yml
# Triggers on push, pull request, and manual dispatch
```

**Required Secrets:**
- `DOCKER_USERNAME` - Docker Hub username
- `DOCKER_PASSWORD` - Docker Hub password/token

GHCR uses the built-in `GITHUB_TOKEN` (no additional secrets needed).

### Manual Deployment

```bash
# Build and tag
docker build -t sailorman225/blueos-doris:latest .

# Push to Docker Hub
docker push sailorman225/blueos-doris:latest

# Push to GHCR
docker tag sailorman225/blueos-doris:latest ghcr.io/brianhBR/blueos-doris:latest
docker push ghcr.io/brianhBR/blueos-doris:latest
```

