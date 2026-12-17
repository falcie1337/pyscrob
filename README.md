# pyscrob

A lightweight CLI Last.fm scrobbler written in Python, designed for cross-platform support.

## Project Status

`pyscrob` is in early development (`v0.1.0`).

The architecture is being built with cross-platform functionality in mind (using a pluggable backend interface and cross-platform data paths), though **only a Unix/Linux implementation (MPRIS over D-Bus) exists at this stage**.

Currently, the core MPRIS listener, playback tracker, SQLite storage, and Last.fm batch scrobbler are implemented and tested. The `watch` command works today, while `daemon`, `status`, and the `auth` CLI command are still being wired up.

## Features

* **MPRIS Media Tracking:** Automatically discovers running and newly opened media players over D-Bus (`spotify`, `mpv`, `firefox`, etc.), with support for player allowlists and ignorelists.
* **Accurate Scrobble Timing:** Uses a monotonic clock so paused time does not count toward scrobble thresholds (50% of track length or 4 minutes, for tracks at least 30 seconds long).
* **Offline-First Queue:** Persists scrobbles locally in SQLite before submitting them to Last.fm in batches of up to 50, retrying automatically with exponential backoff when offline.
* **Metadata Edits & Rules:** Supports skipping the current track, editing metadata before scrobbling, and saving case-insensitive rewrite rules for future plays.
* **Pluggable Backend Architecture:** Media player listeners implement a minimal `MediaBackend` protocol to make adding non-Unix backends straightforward.

## Requirements

* Python 3.11+
* Linux / Unix with a running D-Bus session bus (for the current MPRIS backend)
* Dependencies (installed automatically):
  * `pylast >= 7.3.0`
  * `dbus-fast >= 5.2.0` (Linux)

## Installation

Clone the repository and install it in a virtual environment:

```bash
git clone https://github.com/falcie1337/pyscrob.git
cd pyscrob

python3 -m venv .venv
source .venv/bin/activate
pip install -e .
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

Last.fm API credentials can be provided via environment variables:

```bash
export PYSCROB_API_KEY="your_api_key"
export PYSCROB_API_SECRET="your_api_secret"
```

Default paths follow XDG conventions on Linux:

| Purpose | Linux Default |
| --- | --- |
| Config directory | `$XDG_CONFIG_HOME/pyscrob` (`~/.config/pyscrob`) |
| Data directory | `$XDG_DATA_HOME/pyscrob` (`~/.local/share/pyscrob`) |
| Runtime directory | `$XDG_RUNTIME_DIR/pyscrob` (falls back to data dir) |

## Architecture & Data Flow

`pyscrob` is split into decoupled layers communicating through normalized immutable models (`Track`, `PlayerSnapshot`, `ScrobbleRecord`):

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
2. **State & Threshold Tracking (`tracker.py`)** — `ScrobbleTracker` maintains a `PlaySession` per player bus name, applies optional metadata transforms or live edits, updates Now Playing on play transitions, and emits a `ScrobbleRecord` once effective elapsed time crosses the threshold.
3. **Persistence (`storage.py`)** — Stores three tables in `$XDG_DATA_HOME/pyscrob/pyscrob.db` (created with `0600` permissions):
   - `scrobbles`: offline retry queue (`pending`/`sent`), attempt counts, error logs, and local play history/stats.
   - `edit_rules`: persisted case-insensitive metadata overrides.
   - `kv_store`: Last.fm API credentials and session key.
4. **Submission (`scrobbler.py`)** — `LastFmClient` wraps blocking `pylast` calls via `asyncio.to_thread`. `ScrobbleWorker` drains pending rows in batches of up to 50 and backs off exponentially when offline.

## Data Storage

`pyscrob` stores its state in a local SQLite database (`pyscrob.db` in the data directory, created with `0600` permissions in WAL mode) using three tables:

* **`scrobbles`**: Offline retry queue (`pending`/`sent`), attempt counts, error logs, and local listening history.
* **`edit_rules`**: Saved case-insensitive metadata rewrite rules (`raw_artist` + `raw_title`).
* **`kv_store`**: Stored Last.fm API credentials and session key.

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

* Wire up the `auth` CLI subcommand for Last.fm authentication.
* Implement the background `daemon` and `status` commands.
* Add CLI controls for live track skipping and metadata edit rules.
* Add additional platform backends (e.g., Windows / macOS) using the `MediaBackend` interface.

## License

Licensed under the [GNU General Public License v3.0](LICENSE).
