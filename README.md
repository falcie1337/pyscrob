# pyscrob

A lightweight CLI Last.fm scrobbler written in Python, designed with cross-platform support in mind.

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: GPL-3.0](https://img.shields.io/github/license/falcie1337/pyscrob)](LICENSE)
![Platform: Linux](https://img.shields.io/badge/platform-Linux-lightgrey)
![Version: 1.0.0](https://img.shields.io/badge/version-1.0.0-brightgreen)

## Project Status

`pyscrob` `v1.0.0` is ready for daily use on Linux.

The architecture is being built with cross-platform functionality in mind (using a pluggable backend interface and cross-platform data paths), though **only a Linux implementation (MPRIS over D-Bus) exists at this stage**.

Currently, the full Linux scrobbling pipeline and local IPC controls are implemented: MPRIS listener, playback tracker, SQLite storage, Last.fm batch scrobbler, interactive authentication, background daemon, and IPC-backed CLI commands (`auth`, `start`, `status`, `skip`, `edit`, `love`, `stop`, and `watch`). Unit tests cover every layer using mocked dependencies.

## Features

### Implemented components

- **MPRIS Media Tracking:** Player discovery and playback metadata monitoring.
- **Playback Tracking:** Session management and scrobble threshold calculation.
- **Offline Queue:** SQLite-backed persistence and automatic retry mechanism.
- **Last.fm Integration:** Interactive web authentication (`pyscrob auth`) and batch submission with exponential backoff.
- **Metadata Editing:** Core support for live editing and persistent rewrite rules.
- **Declarative Configuration (`config.toml`) & Cleaning (`processor.py`):** Player whitelist/blacklist mode (with discovered player history), custom scrobble timing rules, OS-level `first_artist_only` extraction (safe for comma-containing artists), YouTube / YouTube Music parsing, and opt-out trailing tag stripping (`- Remastered`, `- Single`, `- EP`, `(Deluxe Edition)`, `[Explicit]`, etc.).
- **Scrobbling Daemon (`daemon.py`):** Launches detached in the background via `pyscrob start` (or foreground with `-f`), orchestrating player events, Now Playing updates, periodic threshold checks, offline queuing, and graceful shutdown.
- **Local IPC & CLI Controls (`ipc.py`):** Unix domain socket (POSIX) / authenticated loopback TCP (Windows) transport powering `status` (including progress and Last.fm loved state), `skip`, `edit` (with `--album-artist` and `--save`), `love` (toggle love/unlove), and `stop`.
- **Pluggable Media Backend Interface:** Common interface for OS-specific media listeners.

### Planned functionality

- Optional Python scripting (`hooks.py`) for custom track transforms and scrobble hooks.
- Windows and macOS media backends.

## Requirements

- Python 3.11+
- Linux with a running D-Bus session bus.
- An MPRIS-compatible media player.
- Dependencies (installed automatically):
  - `pylast >= 7.3.0`
  - `dbus-fast >= 5.2.0` (Linux)

## Installation

Install from PyPI using `pipx` (recommended for CLI tools) or `pip`:

```bash
pipx install pyscrob
# or with optional CLI config editing support (`tomlkit`)
pipx install 'pyscrob[config]'
# or with pip
pip install pyscrob
```

### From Source

Clone the repository and install it in a virtual environment:

```bash
git clone https://github.com/falcie1337/pyscrob.git
cd pyscrob

python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

This installs the `pyscrob` CLI command.

## Usage

```bash
# Authenticate with Last.fm and store the session key locally
pyscrob auth

# Start the scrobbling daemon in the background (logs to data_dir/daemon.log)
pyscrob start

# Or run in the foreground with debug logging
pyscrob start -f -v

# Control and inspect the running daemon via local IPC
pyscrob status
pyscrob skip
pyscrob edit -a "Deftones" -t "Change (In the House of Flies)" -A "White Pony" -s
pyscrob edit -a "Crush 40" -B "SEGA SOUND TEAM"  # separate track artist & album artist
pyscrob love                                      # toggle loved status on Last.fm
pyscrob stop

# Manage detected media players and whitelist/blacklist filtering
pyscrob players
pyscrob players allow spotify_player
pyscrob players mode blacklist

# Inspect, initialize, or edit config.toml (editing via CLI requires pyscrob[config])
pyscrob config
pyscrob config path
pyscrob config init
pyscrob config set cleaning.first_artist_only true
pyscrob config set scrobbling.threshold_percent 60

# Stream live media player events to stdout (use -v/--verbose for debug logs)
pyscrob watch
pyscrob watch -v
```

`pyscrob edit` supports stackable flags: `-a/--artist`, `-t/--title`, `-A/--album`, `-B/--album-artist` (defaults to `--artist` when changing track artist), and `-s/--save` to persist a case-insensitive rewrite rule for future plays.

## Configuration

### Last.fm API Credentials

First, create a free Last.fm API application at [last.fm/api/account/create](https://www.last.fm/api/account/create) to obtain an **API key** and **shared secret**.

Then run `pyscrob auth` to authorize your Last.fm account. Credentials can be supplied through environment variables, loaded from previous runs, or entered interactively when prompted:

```bash
export PYSCROB_API_KEY="your_api_key"
export PYSCROB_API_SECRET="your_api_secret"
pyscrob auth
```

Once authorized in your browser, the API credentials and permanent session key are stored in the local SQLite database. If the daemon is already running when you re-authenticate, restart it (`pyscrob stop && pyscrob start`) so it picks up the new credentials and resumes submission.

### Settings (`config.toml`)

`pyscrob` reads declarative settings from `config.toml` under `paths.config_dir()` using Python's stdlib `tomllib`. Run `pyscrob config init` (or `pyscrob start`) to generate a commented starter file. Changes take effect after restarting the daemon (`pyscrob stop && pyscrob start`).

- **`[players]`** — `mode` (`"whitelist"` default or `"blacklist"`), `allowed`, and `ignored`. Whitelist mode ignores unrecognized players by default while recording them in `seen_players` so you can enable them via `pyscrob players allow <name>`.
- **`[scrobbling]`** — `min_track_duration_sec` (`30.0`), `threshold_percent` (`50.0`), and `max_threshold_sec` (`240.0`).
- **`[cleaning]`** — opt-out metadata cleaning toggles:
  - `first_artist_only` (`false`): keeps only the first credited artist when the OS/player supplies a multi-artist list (never splits on commas, so artists like `"Tyler, The Creator"` and `"Black Country, New Road"` remain intact).
  - `parse_youtube` (`true`): strips `" - Topic"` and unambiguous video noise tags, and splits `"Artist - Title"` on YouTube/browser streams without album metadata.
  - `strip_remastered` (`true`), `strip_release_type` (`true`), `strip_edition` (`true`), `strip_explicit` (`true`): strips matching trailing markers from titles and albums while guarding against emptying literal titles.

Editing values through `pyscrob config set` or `pyscrob players allow|disallow|ignore|unignore` uses the optional `pyscrob[config]` extra (`tomlkit`); reading and editing `config.toml` manually require no extra dependencies.

### Data Storage

The SQLite database path is resolved cross-platform via `paths.data_dir()`:

- **Linux:** `$XDG_DATA_HOME/pyscrob/pyscrob.db` (default: `~/.local/share/pyscrob/pyscrob.db`)
- **macOS:** `~/Library/Application Support/pyscrob/pyscrob.db`
- **Windows:** `%LOCALAPPDATA%\pyscrob\pyscrob.db`

The database stores the scrobble queue, metadata rewrite rules, and key-value data, including Last.fm credentials and session information. Background daemon logs are written to `daemon.log` in the same directory, and the local IPC socket/endpoint lives in `paths.runtime_dir()`. On POSIX systems, newly created database, log, and IPC endpoint files are restricted to owner-only permissions (`0600`).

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

1. **Discovery & Capture (`backends/mpris.py`)** — Watches `org.freedesktop.DBus` for `NameOwnerChanged`, subscribes to `PropertiesChanged` (including `invalidated` properties) on `org.mpris.MediaPlayer2.Player`, and runs a lightweight reconciliation poll for players that drop signals. Raw D-Bus variants are unwrapped into normalized `PlayerSnapshot` objects and pushed onto an `asyncio.Queue`.
2. **State & Threshold Tracking (`tracker.py`)** — `ScrobbleTracker` maintains a `PlaySession` per player source ID, applies metadata transforms or live edits, updates Now Playing on play transitions, and emits a `ScrobbleRecord` once effective elapsed time crosses the threshold.
3. **Persistence (`storage.py`)** — Stores four tables in `pyscrob.db` under `paths.data_dir()`:
   - `scrobbles`: offline retry queue (`pending`/`sent`/`failed`), attempt counts, error logs, and local play history/stats.
   - `edit_rules`: persisted case-insensitive metadata overrides (artist, title, album, album artist).
   - `kv_store`: Last.fm API credentials and session key.
   - `seen_players`: media player names discovered by the backend with last-seen timestamps.

   On POSIX systems, newly created database files are restricted to owner-only permissions (`0600`).
4. **Submission (`scrobbler.py`)** — `LastFmClient` wraps blocking `pylast` calls via `asyncio.to_thread`. `ScrobbleWorker` drains pending rows in batches of up to 50 with 3-way error classification: transient outages back off exponentially, auth failures pause submission while keeping plays queued offline, and permanently rejected payloads are marked `failed` so the queue stays unblocked.
5. **Local IPC (`ipc.py`)** — Exposes a newline-delimited JSON endpoint over a `0600` Unix domain socket (POSIX) or token-authenticated loopback TCP (Windows) for live CLI controls (`status`, `skip`, `edit`, `love`, `stop`) and single-instance detection.

## Development

### Project Structure

```text
src/pyscrob/
├── backends/
│   ├── __init__.py   # Platform backend factory
│   ├── base.py       # MediaBackend protocol
│   └── mpris.py      # Linux D-Bus MPRIS listener
├── cli.py            # CLI entry point and subcommands
├── config.py         # TOML settings loader, validation, and optional tomlkit writer
├── daemon.py         # End-to-end scrobbling daemon orchestration
├── ipc.py            # Cross-platform local IPC server and client (Unix socket / TCP+token)
├── models.py         # Core data models (Track, PlayerSnapshot, ScrobbleRecord)
├── paths.py          # Cross-platform config, data, and runtime paths
├── processor.py      # Metadata cleaning rules and TrackProcessor pipeline
├── scrobbler.py      # Last.fm client, auth flow, and batch worker
├── storage.py        # SQLite storage, queue, edit rules, seen players, and KV store
└── tracker.py        # Playback session timing and scrobble state machine
tests/
├── test_backends.py  # Platform-independent backend factory tests
├── test_cli.py       # CLI parser, formatting, auth, daemon, and IPC command tests
├── test_config.py    # TOML loading, validation, and CLI mutation tests
├── test_daemon.py    # End-to-end ScrobbleDaemon orchestration tests
├── test_ipc.py       # Unix socket and TCP+token IPC transport tests
├── test_mpris.py     # Linux MPRIS parsing and backend lifecycle tests
├── test_paths.py     # Cross-platform path and permission tests
├── test_processor.py # Metadata cleaning, YouTube parsing, and precedence tests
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

- Add optional Python scripting (`hooks.py`) for custom track transforms and scrobble hooks.
- Add additional platform backends (e.g., Windows GSMTC / macOS) using the `MediaBackend` interface.

## License

Licensed under the [GNU General Public License v3.0](LICENSE).
