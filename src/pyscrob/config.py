from __future__ import annotations

import tomllib
from collections.abc import Callable
from dataclasses import dataclass, fields
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pyscrob.paths import config_dir
from pyscrob.processor import DEFAULT_CLEANING_RULES, CleaningRules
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

[cleaning]
# Keep only the first credited artist when the OS/player provides a multi-artist list.
# Safe for artists containing commas (e.g. "Tyler, The Creator", "Black Country, New Road").
first_artist_only = {str(DEFAULT_CLEANING_RULES.first_artist_only).lower()}
# Clean YouTube / YouTube Music noise ("- Topic", "(Official Video)", "Artist - Title" splits).
parse_youtube = {str(DEFAULT_CLEANING_RULES.parse_youtube).lower()}
# Strip trailing remaster markers (e.g. "- Remastered", "(2011 Remaster)").
strip_remastered = {str(DEFAULT_CLEANING_RULES.strip_remastered).lower()}
# Strip trailing release type tags (e.g. "- Single", "- EP").
strip_release_type = {str(DEFAULT_CLEANING_RULES.strip_release_type).lower()}
# Strip trailing edition tags (e.g. "(Deluxe Edition)", "(20th Anniversary)").
strip_edition = {str(DEFAULT_CLEANING_RULES.strip_edition).lower()}
# Strip trailing content tags (e.g. "[Explicit]", "[Clean]").
strip_explicit = {str(DEFAULT_CLEANING_RULES.strip_explicit).lower()}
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

    def to_backend_filters(self) -> tuple[frozenset[str] | None, frozenset[str] | None]:
        """Translate config into `(allowed_players, ignored_players)` for MediaBackend."""
        if self.mode is PlayerMode.WHITELIST:
            return frozenset(self.allowed), None
        return None, frozenset(self.ignored)


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Validated declarative settings loaded from config.toml."""

    players: PlayersConfig = PlayersConfig()
    scrobbling: ScrobbleRules = DEFAULT_SCROBBLE_RULES
    cleaning: CleaningRules = DEFAULT_CLEANING_RULES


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


def _parse_bool(value: Any, *, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"'{field_name}' must be a boolean, got {type(value).__name__}.")
    return value


def _parse_cli_bool(raw_value: str, *, key: str) -> bool:
    normalized = raw_value.strip().lower()
    if normalized in {"true", "yes", "on", "1"}:
        return True
    if normalized in {"false", "no", "off", "0"}:
        return False
    raise ConfigError(
        f"Value for '{key}' must be a boolean (true/false, yes/no, on/off, 1/0), got '{raw_value}'."
    )


def _parse_cli_number(raw_value: str, *, key: str) -> float:
    try:
        return float(raw_value)
    except ValueError as exc:
        raise ConfigError(f"Value for '{key}' must be a number, got '{raw_value}'.") from exc


def _parse_player_list(value: Any, *, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"'{field_name}' must be a list of player name strings.")
    return tuple(dict.fromkeys(norm for item in value if (norm := item.strip().lower())))


_CLEANING_FIELDS: tuple[str, ...] = tuple(f.name for f in fields(CleaningRules))
_CLEANING_KEYS = frozenset(_CLEANING_FIELDS)
_KNOWN_SECTIONS = frozenset({"players", "scrobbling", "cleaning"})
_PLAYERS_KEYS = frozenset({"mode", "allowed", "ignored"})
_SCROBBLING_KEYS = frozenset({"min_track_duration_sec", "threshold_percent", "max_threshold_sec"})


def _validate_table(
    raw: dict[str, Any],
    section: str,
    allowed_keys: frozenset[str],
) -> dict[str, Any]:
    table = raw.get(section, {})
    if not isinstance(table, dict):
        raise ConfigError(f"'[{section}]' section must be a TOML table.")
    unknown = sorted(set(table) - allowed_keys)
    if unknown:
        raise ConfigError(f"Unknown key(s) in '[{section}]': {', '.join(unknown)}.")
    return table


def _parse_players(raw: dict[str, Any]) -> PlayersConfig:
    players_raw = _validate_table(raw, "players", _PLAYERS_KEYS)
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
    return PlayersConfig(mode=mode, allowed=allowed, ignored=ignored)


def _parse_scrobbling(raw: dict[str, Any]) -> ScrobbleRules:
    scrob_raw = _validate_table(raw, "scrobbling", _SCROBBLING_KEYS)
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

    return ScrobbleRules(
        min_track_duration_sec=min_dur,
        threshold_percent=percent,
        max_threshold_sec=max_sec,
    )


def _parse_cleaning(raw: dict[str, Any]) -> CleaningRules:
    cleaning_raw = _validate_table(raw, "cleaning", _CLEANING_KEYS)
    values = {
        name: _parse_bool(
            cleaning_raw.get(name, getattr(DEFAULT_CLEANING_RULES, name)),
            field_name=f"cleaning.{name}",
        )
        for name in _CLEANING_FIELDS
    }
    return CleaningRules(**values)


def _parse_config_dict(raw: dict[str, Any]) -> AppConfig:
    unknown_sections = sorted(set(raw) - _KNOWN_SECTIONS)
    if unknown_sections:
        raise ConfigError(f"Unknown config section(s): {', '.join(unknown_sections)}.")
    return AppConfig(
        players=_parse_players(raw),
        scrobbling=_parse_scrobbling(raw),
        cleaning=_parse_cleaning(raw),
    )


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
    except (OSError, ValueError) as exc:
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


_KEY_PARSERS: dict[str, Callable[[str], Any]] = {
    "players.mode": lambda raw: raw.strip().lower(),
    "scrobbling.min_track_duration_sec": lambda raw: _parse_cli_number(
        raw, key="scrobbling.min_track_duration_sec"
    ),
    "scrobbling.threshold_percent": lambda raw: _parse_cli_number(
        raw, key="scrobbling.threshold_percent"
    ),
    "scrobbling.max_threshold_sec": lambda raw: _parse_cli_number(
        raw, key="scrobbling.max_threshold_sec"
    ),
    **{
        f"cleaning.{name}": (lambda raw, _k=f"cleaning.{name}": _parse_cli_bool(raw, key=_k))
        for name in _CLEANING_FIELDS
    },
}

SETTABLE_KEYS: tuple[str, ...] = tuple(_KEY_PARSERS)


def set_config_value(key: str, raw_value: str, path: Path | None = None) -> AppConfig:
    """Update a single scalar setting in config.toml via optional tomlkit."""
    parser = _KEY_PARSERS.get(key)
    if parser is None:
        allowed_keys = ", ".join(SETTABLE_KEYS)
        raise ConfigError(f"Unknown setting '{key}'. Supported keys: {allowed_keys}")

    section, field = key.split(".", maxsplit=1)
    parsed_value = parser(raw_value)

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
