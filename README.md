# pyscrob

A lightweight CLI Last.fm scrobbler written in Python, designed with cross-platform support in mind.

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: GPL-3.0](https://img.shields.io/github/license/falcie1337/pyscrob)](LICENSE)
![Platform: Linux](https://img.shields.io/badge/platform-Linux-lightgrey)
![Status: Early Development](https://img.shields.io/badge/status-early%20development-orange)

## Project Status

`pyscrob` is in early development (`v0.1.0`).

The architecture is being built with cross-platform functionality in mind (using a pluggable backend interface and cross-platform data paths), though **only a Linux implementation (MPRIS over D-Bus) exists at this stage**.

Currently, the full Linux scrobbling pipeline and local IPC controls are implemented: MPRIS listener, playback tracker, SQLite storage, Last.fm batch scrobbler, interactive authentication, background daemon, and IPC-backed CLI commands (`auth`, `daemon`, `status`, `skip`, `edit`, `love`, `stop`, and `watch`). Unit tests cover every layer using mocked dependencies.

## Features

### Implemented components

- **MPRIS Media Tracking:** Player discovery and playback metadata monitoring.
- **Playback Tracking:** Session management and scrobble threshold calculation.
- **Offline Queue:** SQLite-backed persistence and automatic retry mechanism.
- **Last.fm Integration:** Interactive web authentication (`pyscrob auth`) and batch submission with exponential backoff.
- **Metadata Editing:** Core support for live editing and persistent rewrite rules.
- **Scrobbling Daemon (`daemon.py`):** Full end-to-end orchestration of player events, Now Playing updates, periodic threshold checks, offline queuing, and graceful shutdown.
- **Local IPC & CLI Controls (`ipc.py`):** Unix domain socket (POSIX) / authenticated loopback TCP (Windows) transport powering `status`, `skip`, `edit` (with `--save`), `love`, and `stop`.
- **Pluggable Media Backend Interface:** Common interface for OS-specific media listeners.

### Planned functionality

- User configuration layer (player whitelist/blacklist, custom rules).
- Windows and macOS media backends.

## Requirements

- Python 3.11+
- Linux with a running D-Bus session bus.
- An MPRIS-compatible media player.
- Dependencies (installed automatically):
  - `pylast >= 7.3.0`
  - `dbus-fast >= 5.2.0` (Linux)

## Installation

Clone the repository and install it in a virtual environment:

```bash
git clone https://github.com/falcie1337/pyscrob.git
cd pyscrob

python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

This installs both `pyscrob` and `scrobble` as CLI commands.

## Usage

```bash
# Authenticate with Last.fm and store the session key locally
pyscrob auth

# Run the scrobbling daemon (use -v for debug logs)
pyscrob daemon
pyscrob -v daemon

# Control and inspect the running daemon via local IPC
pyscrob status
pyscrob skip
pyscrob edit --artist "Deftones" --title "Change (In the House of Flies)" --save
pyscrob love
pyscrob stop

# Stream live media player events to stdout (use -v for debug logs)
pyscrob watch
pyscrob -v watch
```

## Configuration

### Last.fm API Credentials

Run `pyscrob auth` to authorize your Last.fm account. Credentials can be supplied through environment variables, loaded from previous runs, or entered interactively when prompted:

```bash
export PYSCROB_API_KEY="your_api_key"
export PYSCROB_API_SECRET="your_api_secret"
pyscrob auth
```

Once authorized in your browser, the API credentials and permanent session key are stored in the local SQLite database.

### Data Storage

The SQLite database path is resolved cross-platform via `paths.data_dir()`:

- **Linux:** `$XDG_DATA_HOME/pyscrob/pyscrob.db` (default: `~/.local/share/pyscrob/pyscrob.db`)
- **macOS:** `~/Library/Application Support/pyscrob/pyscrob.db`
- **Windows:** `%LOCALAPPDATA%\pyscrob\pyscrob.db`

The database stores the scrobble queue, metadata rewrite rules, and key-value data, including Last.fm credentials and session information. On POSIX systems, newly created database files are restricted to owner-only permissions (`0600`).

## Architecture & Data Flow

`pyscrob` is split into decoupled layers communicating through normalized data models (`Track`, `PlayerSnapshot`, and `ScrobbleRecord`).

The following diagram illustrates the data flow orchestrated by `ScrobbleDaemon` (`daemon.py`) across the application's core components:

```mermaid
flowchart LR
    MPRIS["D-Bus / MPRIS Players"] --> Backend["MprisBackend<br/>(backends/mpris.py)"]
    Backend --> Queue["asyncio.Queue&lt;PlayerSnapshot&gt;"]
    Queue --> Tracker["ScrobbleTracker<br/>(tracker.py)"]
    Tracker -->|now_playing| Client["LastFmClient<br/>(scrobbler.py)"]
    Tracker -->|ScrobbleRecord| DB[("SQLite Storage<br/>(storage.py)")]
    DB -->|pending batch| Worker["ScrobbleWorker<br/>(scrobbler.py)"]
    Worker --> Client
    Client --> LastFM["Last.fm API"]
```

1. **Discovery & Capture (`backends/mpris.py`)** — Watches `org.freedesktop.DBus` for `NameOwnerChanged` and subscribes to `PropertiesChanged` on `org.mpris.MediaPlayer2.Player`. Raw D-Bus variants are unwrapped into normalized `PlayerSnapshot` objects and pushed onto an `asyncio.Queue`.
2. **State & Threshold Tracking (`tracker.py`)** — `ScrobbleTracker` maintains a `PlaySession` per player source ID, applies optional metadata transforms or live edits, updates Now Playing on play transitions, and emits a `ScrobbleRecord` once effective elapsed time crosses the threshold.
3. **Persistence (`storage.py`)** — Stores three tables in `pyscrob.db` under `paths.data_dir()`:
   - `scrobbles`: offline retry queue (`pending`/`sent`), attempt counts, error logs, and local play history/stats.
   - `edit_rules`: persisted case-insensitive metadata overrides.
   - `kv_store`: Last.fm API credentials and session key.

   On POSIX systems, newly created database files are restricted to owner-only permissions (`0600`).
4. **Submission (`scrobbler.py`)** — `LastFmClient` wraps blocking `pylast` calls via `asyncio.to_thread`. `ScrobbleWorker` drains pending rows in batches of up to 50 and backs off exponentially when offline.

## Development

### Project Structure

```text
src/pyscrob/
├── backends/
│   ├── __init__.py   # Platform backend factory
│   ├── base.py       # MediaBackend protocol
│   └── mpris.py      # Linux D-Bus MPRIS listener
├── cli.py            # CLI entry point and subcommands
├── daemon.py         # End-to-end scrobbling daemon orchestration
├── ipc.py            # Cross-platform local IPC server and client (Unix socket / TCP+token)
├── models.py         # Core data models (Track, PlayerSnapshot, ScrobbleRecord)
├── paths.py          # Cross-platform config, data, and runtime paths
├── scrobbler.py      # Last.fm client, auth flow, and batch worker
├── storage.py        # SQLite storage, queue, edit rules, and KV store
└── tracker.py        # Playback session timing and scrobble state machine
tests/
├── test_backends.py  # Platform-independent backend factory tests
├── test_cli.py       # CLI parser, formatting, auth, daemon, and IPC command tests
├── test_daemon.py    # End-to-end ScrobbleDaemon orchestration tests
├── test_ipc.py       # Unix socket and TCP+token IPC transport tests
├── test_mpris.py     # Linux MPRIS parsing and backend lifecycle tests
├── test_paths.py     # Cross-platform path and permission tests
├── test_scrobbler.py # ScrobbleWorker batching, backoff, and error tests
├── test_storage.py   # SQLite queue, edit rules, stats, and KV tests
└── test_tracker.py   # Playback timing and session state machine tests
```

### Running Tests

Tests use Python's built-in `unittest` module with in-memory SQLite and mock clocks/clients (no network or D-Bus session required). On non-Linux systems without `dbus-fast`, MPRIS-specific tests in `test_mpris.py` are skipped automatically:

```bash
python3 -m unittest discover -s tests -v
```

## Roadmap

- Add a user settings layer (opt-in player whitelist/blacklist, daemon defaults).
- Add additional platform backends (e.g., Windows GSMTC / macOS) using the `MediaBackend` interface.

## License

Licensed under the [GNU General Public License v3.0](LICENSE).
