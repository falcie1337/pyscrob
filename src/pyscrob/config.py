from __future__ import annotations

import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pyscrob.paths import config_dir
from pyscrob.tracker import (
    DEFAULT_SCROBBLE_RULES,
    DEFAULT_THRESHOLD_PERCENT,
    MAX_SCROBBLE_THRESHOLD_SEC,
    MIN_TRACK_DURATION_SEC,
    ScrobbleRules,
)

CONFIG_FILENAME = "config.toml"

DEFAULT_CONFIG_TOML = f"""\
# pyscrob configuration
# Changes take effect after restarting the daemon (`pyscrob stop && pyscrob start`).

[players]
# "whitelist" (default): only scrobble players explicitly listed in `allowed`.
# "blacklist": scrobble all detected players except those listed in `ignored`.
mode = "whitelist"
allowed = []
ignored = []

[scrobbling]
# Minimum track length (in seconds) required to scrobble (Last.fm default: {MIN_TRACK_DURATION_SEC}).
min_track_duration_sec = {MIN_TRACK_DURATION_SEC}
# Percentage of track duration that must be played before scrobbling (1-100, default: {DEFAULT_THRESHOLD_PERCENT}).
threshold_percent = {DEFAULT_THRESHOLD_PERCENT}
# Maximum delay (in seconds) before scrobbling long tracks (default: {MAX_SCROBBLE_THRESHOLD_SEC} = 4 minutes).
max_threshold_sec = {MAX_SCROBBLE_THRESHOLD_SEC}
"""


class ConfigError(RuntimeError):
    """Raised when config.toml cannot be parsed or contains invalid values."""


class ConfigWriteUnavailableError(ConfigError):
    """Raised when CLI config editing is requested without optional `tomlkit` installed."""


class PlayerMode(StrEnum):
    """Player filtering mode for MediaBackend."""

    WHITELIST = "whitelist"
    BLACKLIST = "blacklist"


@dataclass(frozen=True, slots=True)
class PlayersConfig:
    """Media player selection settings."""

    mode: PlayerMode = PlayerMode.WHITELIST
    allowed: tuple[str, ...] = ()
    ignored: tuple[str, ...] = ()

    def to_backend_filters(self) -> tuple[set[str] | None, set[str] | None]:
        """Translate config into `(allowed_players, ignored_players)` for MediaBackend."""
        if self.mode is PlayerMode.WHITELIST:
            return set(self.allowed), None
        return None, set(self.ignored)


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Validated declarative settings loaded from config.toml."""

    players: PlayersConfig = PlayersConfig()
    scrobbling: ScrobbleRules = DEFAULT_SCROBBLE_RULES


def config_path(base_dir: Path | None = None) -> Path:
    """Return the path to config.toml."""
    return (base_dir if base_dir is not None else config_dir()) / CONFIG_FILENAME


def ensure_default_config(path: Path | None = None) -> tuple[Path, bool]:
    """Write the default commented config.toml if missing. Returns `(path, created)`."""
    target = path if path is not None else config_path()
    if target.exists():
        return target, False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(DEFAULT_CONFIG_TOML, encoding="utf-8")
    return target, True


def _parse_number(value: Any, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"'{field_name}' must be a number, got {type(value).__name__}.")
    return float(value)


def _parse_player_list(value: Any, *, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"'{field_name}' must be a list of player name strings.")
    seen: dict[str, None] = {}
    for item in value:
        normalized = item.strip().lower()
        if normalized:
            seen[normalized] = None
    return tuple(seen.keys())


def _parse_config_dict(raw: dict[str, Any]) -> AppConfig:
    players_raw = raw.get("players", {})
    if not isinstance(players_raw, dict):
        raise ConfigError("'[players]' section must be a TOML table.")

    mode_raw = players_raw.get("mode", PlayerMode.WHITELIST.value)
    if not isinstance(mode_raw, str):
        raise ConfigError("'players.mode' must be 'whitelist' or 'blacklist'.")
    try:
        mode = PlayerMode(mode_raw.strip().lower())
    except ValueError as exc:
        raise ConfigError(
            f"Invalid 'players.mode' value '{mode_raw}'. Expected 'whitelist' or 'blacklist'."
        ) from exc

    allowed = _parse_player_list(players_raw.get("allowed", []), field_name="players.allowed")
    ignored = _parse_player_list(players_raw.get("ignored", []), field_name="players.ignored")
    players = PlayersConfig(mode=mode, allowed=allowed, ignored=ignored)

    scrob_raw = raw.get("scrobbling", {})
    if not isinstance(scrob_raw, dict):
        raise ConfigError("'[scrobbling]' section must be a TOML table.")

    min_dur = _parse_number(
        scrob_raw.get("min_track_duration_sec", MIN_TRACK_DURATION_SEC),
        field_name="scrobbling.min_track_duration_sec",
    )
    if min_dur < 0.0:
        raise ConfigError("'scrobbling.min_track_duration_sec' must be >= 0.")

    percent = _parse_number(
        scrob_raw.get("threshold_percent", DEFAULT_THRESHOLD_PERCENT),
        field_name="scrobbling.threshold_percent",
    )
    if not (0.0 < percent <= 100.0):
        raise ConfigError("'scrobbling.threshold_percent' must be between 0 (exclusive) and 100.")

    max_sec = _parse_number(
        scrob_raw.get("max_threshold_sec", MAX_SCROBBLE_THRESHOLD_SEC),
        field_name="scrobbling.max_threshold_sec",
    )
    if max_sec <= 0.0:
        raise ConfigError("'scrobbling.max_threshold_sec' must be > 0.")

    scrobbling = ScrobbleRules(
        min_track_duration_sec=min_dur,
        threshold_percent=percent,
        max_threshold_sec=max_sec,
    )
    return AppConfig(players=players, scrobbling=scrobbling)


def load_config(path: Path | None = None) -> AppConfig:
    """Load and validate config.toml using stdlib tomllib (defaults if file is absent)."""
    target = path if path is not None else config_path()
    if not target.exists():
        return AppConfig()
    try:
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to read {target}: {exc}") from exc
    return _parse_config_dict(raw)


def _import_tomlkit(target: Path) -> Any:
    try:
        import tomlkit
    except ModuleNotFoundError as exc:
        raise ConfigWriteUnavailableError(
            "CLI config editing requires the optional 'tomlkit' package.\n"
            "Install it with: pip install 'pyscrob[config]'\n"
            f"Or edit the file directly in a text editor: {target}"
        ) from exc
    return tomlkit


def _mutate_toml(path: Path | None, mutator: Callable[[Any, Any], None]) -> AppConfig:
    target, _ = ensure_default_config(path)
    tomlkit = _import_tomlkit(target)

    try:
        doc = tomlkit.parse(target.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ConfigError(f"Failed to parse {target}: {exc}") from exc

    mutator(tomlkit, doc)

    rendered = tomlkit.dumps(doc)
    validated = _parse_config_dict(tomllib.loads(rendered))
    target.write_text(rendered, encoding="utf-8")
    return validated


def _ensure_table(tomlkit: Any, doc: Any, name: str) -> Any:
    if name not in doc or not isinstance(doc[name], dict):
        doc[name] = tomlkit.table()
    return doc[name]


SETTABLE_KEYS = (
    "players.mode",
    "scrobbling.min_track_duration_sec",
    "scrobbling.threshold_percent",
    "scrobbling.max_threshold_sec",
)


def set_config_value(key: str, raw_value: str, path: Path | None = None) -> AppConfig:
    """Update a single scalar setting in config.toml via optional tomlkit."""
    if key not in SETTABLE_KEYS:
        allowed_keys = ", ".join(SETTABLE_KEYS)
        raise ConfigError(f"Unknown setting '{key}'. Supported keys: {allowed_keys}")

    section, field = key.split(".", maxsplit=1)
    if key == "players.mode":
        parsed_value: Any = raw_value.strip().lower()
    else:
        try:
            parsed_value = float(raw_value)
        except ValueError as exc:
            raise ConfigError(f"Value for '{key}' must be a number, got '{raw_value}'.") from exc

    def _apply(tomlkit: Any, doc: Any) -> None:
        table = _ensure_table(tomlkit, doc, section)
        table[field] = parsed_value

    return _mutate_toml(path, _apply)


def update_player_list(
    list_name: Literal["allowed", "ignored"],
    player_name: str,
    *,
    add: bool,
    path: Path | None = None,
) -> AppConfig:
    """Add or remove a normalized player name from `[players].allowed` or `ignored`."""
    normalized = player_name.strip().lower()
    if not normalized:
        raise ConfigError("Player name cannot be empty.")

    def _apply(tomlkit: Any, doc: Any) -> None:
        table = _ensure_table(tomlkit, doc, "players")
        existing = list(_parse_player_list(list(table.get(list_name, [])), field_name=f"players.{list_name}"))
        if add and normalized not in existing:
            existing.append(normalized)
        elif not add:
            existing = [p for p in existing if p != normalized]
        table[list_name] = existing

    return _mutate_toml(path, _apply)
