# pyscrob

A lightweight CLI Last.fm scrobbler written in Python, designed with cross-platform support in mind.

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: GPL-3.0](https://img.shields.io/github/license/falcie1337/pyscrob)](LICENSE)
![Platform: Linux](https://img.shields.io/badge/platform-Linux-lightgrey)
![Status: Early Development](https://img.shields.io/badge/status-early%20development-orange)

## Project Status

`pyscrob` is in early development (`v0.1.0`).

The architecture is being built with cross-platform functionality in mind (using a pluggable backend interface and cross-platform data paths), though **only a Linux implementation (MPRIS over D-Bus) exists at this stage**.

Currently, core components like the MPRIS listener, playback tracker, SQLite storage, and Last.fm batch scrobbler are implemented. Unit tests cover the playback tracker, storage layer, and scrobbling worker using mocked dependencies. The `watch` command works today, while `daemon`, `status`, and the `auth` CLI command are still being wired up.

## Features

### Implemented components

- **MPRIS Media Tracking:** Player discovery and playback metadata monitoring.
- **Playback Tracking:** Session management and scrobble threshold calculation.
- **Offline Queue:** SQLite-backed persistence and automatic retry mechanism.
- **Last.fm Integration:** Batch submission with exponential backoff.
- **Metadata Editing:** Core support for live editing and persistent rewrite rules.
- **Pluggable Media Backend Interface:** Common interface for OS-specific media listeners.

### Planned functionality

- Background daemon and lifecycle management.
- CLI controls for skipping, loving tracks, and editing metadata.
- Last.fm authentication through the CLI.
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
# Stream live MPRIS player events to stdout (use -v for debug logs)
pyscrob watch
pyscrob -v watch

# In-progress commands
pyscrob daemon   # Run the background scrobbling daemon (WIP)
pyscrob status   # Show current playback and daemon status (WIP)
```

## Configuration

### Last.fm API Credentials

Last.fm API credentials are intended to be provided through environment variables:

```bash
export PYSCROB_API_KEY="your_api_key"
export PYSCROB_API_SECRET="your_api_secret"
```

The authentication implementation is present internally, but the `auth` CLI subcommand is not yet exposed. These variables will be used by the authentication workflow once it is wired up.

### Data Storage

The SQLite database currently follows XDG conventions on Linux:

- `$XDG_DATA_HOME/pyscrob/pyscrob.db`
- Default: `~/.local/share/pyscrob/pyscrob.db`

The database stores the scrobble queue, metadata rewrite rules, and key-value data, including Last.fm credentials and session information.

Cross-platform path helpers are present in `paths.py`, but they have not yet been integrated into SQLite storage. Only the Linux database path described above is currently used by the application.

## Architecture & Data Flow

`pyscrob` is split into decoupled layers communicating through normalized data models (`Track`, `PlayerSnapshot`, and `ScrobbleRecord`).

The following diagram illustrates the intended data flow between the application's core components. Full daemon integration is still under development.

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
3. **Persistence (`storage.py`)** — Stores three tables in `$XDG_DATA_HOME/pyscrob/pyscrob.db`:
   - `scrobbles`: offline retry queue (`pending`/`sent`), attempt counts, error logs, and local play history/stats.
   - `edit_rules`: persisted case-insensitive metadata overrides.
   - `kv_store`: Last.fm API credentials and session key.

   On Linux, newly created database files are restricted to owner-only permissions (`0600`).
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
├── models.py         # Core data models (Track, PlayerSnapshot, ScrobbleRecord)
├── paths.py          # Cross-platform config, data, and runtime paths
├── scrobbler.py      # Last.fm client, auth flow, and batch worker
├── storage.py        # SQLite storage, queue, edit rules, and KV store
└── tracker.py        # Playback session timing and scrobble state machine
tests/
├── test_scrobbler.py
├── test_storage.py
└── test_tracker.py
```

### Running Tests

Tests use Python's built-in `unittest` module with in-memory SQLite and mock clocks/clients (no network or D-Bus session required):

```bash
python3 -m unittest discover -s tests -v
```

## Roadmap

- Wire up the `auth` CLI subcommand for Last.fm authentication.
- Implement the background `daemon` and `status` commands.
- Add CLI controls for live track skipping, loving tracks, and metadata editing.
- Add additional platform backends (e.g., Windows / macOS) using the `MediaBackend` interface.

## License

Licensed under the [GNU General Public License v3.0](LICENSE).
