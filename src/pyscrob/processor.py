from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from urllib.parse import urlparse

from pyscrob.models import EditRule, Track, apply_track_edit

YOUTUBE_PLAYERS = frozenset({
    "youtube-music",
    "youtube_music",
    "ytmdesktop",
    "pear-desktop",
    "freetube",
    "vacuumtube",
})

BROWSER_PLAYERS = frozenset({
    "firefox",
    "chromium",
    "chrome",
    "google-chrome",
    "brave",
    "vivaldi",
    "opera",
    "edge",
    "msedge",
    "zen",
    "librewolf",
    "waterfox",
    "floorp",
    "epiphany",
    "plasma-browser-integration",
})


@dataclass(frozen=True, slots=True)
class CleaningRules:
    """Declarative metadata cleaning toggles loaded from `[cleaning]` in config.toml."""

    first_artist_only: bool = False
    parse_youtube: bool = True
    strip_remastered: bool = True
    strip_release_type: bool = True
    strip_edition: bool = True
    strip_explicit: bool = True


DEFAULT_CLEANING_RULES = CleaningRules()

_DASH = r"[-–—―]"


def _compile_trailing_tag(body: str) -> re.Pattern[str]:
    return re.compile(
        rf"(?:\s+{_DASH}\s+{body}|\s*\(\s*{body}\s*\)|\s*\[\s*{body}\s*\]|\s*【\s*{body}\s*】)\s*$",
        re.IGNORECASE,
    )


_REMASTER_BODY = (
    r"(?:(?:\d{4}\s+)?(?:\d+(?:st|nd|rd|th)\s+Anniversary\s+)?"
    r"(?:(?:Digital|Stereo|Mono|HD|24[- ]?Bit)\s+)*"
    r"Remaster(?:ed)?(?:\s+\d{4})?(?:\s+(?:Version|Edition|Mix))?)"
)
_RELEASE_TYPE_BODY = r"(?:Single|E\.?P\.?)"
_EDITION_BODY = (
    r"(?:"
    r"(?:Super\s+)?Deluxe(?:\s+(?:Edition|Version))?"
    r"|Expanded(?:\s+(?:Edition|Version))?"
    r"|(?:\d+(?:st|nd|rd|th)\s+)?Anniversary(?:\s+(?:Super\s+)?Deluxe)?"
    r"(?:\s+(?:Edition|Version|Release|Remaster(?:ed)?))?"
    r"|(?:With\s+)?Bonus\s+Tracks?(?:\s+(?:Version|Edition))?"
    r"|(?:\d{4}\s+)?Reissue"
    r"|(?:Special|Collector'?s|Limited|Standard|Complete|Definitive|Legacy|Tour|International|Platinum|Gold|Digital)"
    r"\s+(?:Edition|Version)"
    r")"
)
_EXPLICIT_BODY = r"(?:Explicit|Clean)(?:\s+(?:Version|Edit))?"

_REMASTER_RE = _compile_trailing_tag(_REMASTER_BODY)
_RELEASE_TYPE_RE = _compile_trailing_tag(_RELEASE_TYPE_BODY)
_EDITION_RE = _compile_trailing_tag(_EDITION_BODY)
_EXPLICIT_RE = _compile_trailing_tag(_EXPLICIT_BODY)

_TOPIC_RE = re.compile(rf"\s+{_DASH}\s+Topic$", re.IGNORECASE)

_YT_BRACKET_BODY = (
    r"(?:"
    r"(?:Official\s+)?(?:(?:HD|HQ|4K|8K)\s+)?(?:Music\s+|Lyric[s]?\s+|Audio\s+)?"
    r"(?:Video|Audio|Visualizer|Visualiser|M/?V)"
    r"(?:\s+(?:HD|HQ|4K|8K|1080p|720p|Remaster(?:ed)?))?"
    r"|(?:Official\s+)?(?:with\s+)?Lyrics?(?:\s+Video)?"
    r"|Audio\s+Only"
    r"|(?:HD|HQ|4K|8K|1080p|720p|60fps)(?:\s+(?:Remaster(?:ed)?|Upgrade|Upscale))?"
    r")"
)
_YT_BRACKET_RE = re.compile(
    rf"(?:\s*\(\s*{_YT_BRACKET_BODY}\s*\)|\s*\[\s*{_YT_BRACKET_BODY}\s*\]|\s*【\s*{_YT_BRACKET_BODY}\s*】)\s*$",
    re.IGNORECASE,
)

_YT_SEP_BODY = (
    r"(?:"
    r"Official\s+(?:(?:HD|HQ|4K|8K)\s+)?(?:Music\s+|Lyric[s]?\s+|Audio\s+)?"
    r"(?:Video|Audio|Visualizer|Visualiser|M/?V)"
    r"|(?:Music|Lyric[s]?)\s+Video"
    r"|Audio\s+Only"
    r"|Lyrics?"
    r"|Visualizer|Visualiser"
    r"|M/V|MV"
    r")"
)
_YT_SEP_RE = re.compile(rf"\s+(?:{_DASH}|\|)\s+{_YT_SEP_BODY}\s*$", re.IGNORECASE)
_YT_PATTERNS: tuple[re.Pattern[str], ...] = (_YT_BRACKET_RE, _YT_SEP_RE)

_YT_SPLIT_RE = re.compile(rf"\s+{_DASH}\s+")

_VERSION_SUFFIX_RE = re.compile(
    r"^(?:"
    rf"{_REMASTER_BODY}"
    rf"|{_RELEASE_TYPE_BODY}"
    rf"|{_EDITION_BODY}"
    rf"|{_EXPLICIT_BODY}"
    r"|(?:Acoustic|Instrumental|Live|Demo|Remix|Radio\s+Edit|Single\s+Version|Single\s+Edit|Audio|Lyrics?|Video)"
    r")$",
    re.IGNORECASE,
)

_QUOTE_PAIRS = (('"', '"'), ("“", "”"))
_MAX_TAG_PASSES = 6


def _strip_if_nonempty(text: str, pattern: re.Pattern[str]) -> str:
    cleaned = pattern.sub("", text).strip()
    return cleaned if cleaned else text


def _apply_patterns(text: str, patterns: tuple[re.Pattern[str], ...]) -> str:
    if not text or not patterns:
        return text
    current = text
    for _ in range(_MAX_TAG_PASSES):
        updated = current
        for pattern in patterns:
            updated = _strip_if_nonempty(updated, pattern)
        if updated == current:
            break
        current = updated
    return current


def _build_standard_patterns(rules: CleaningRules) -> tuple[re.Pattern[str], ...]:
    patterns: list[re.Pattern[str]] = []
    if rules.strip_remastered:
        patterns.append(_REMASTER_RE)
    if rules.strip_release_type:
        patterns.append(_RELEASE_TYPE_RE)
    if rules.strip_edition:
        patterns.append(_EDITION_RE)
    if rules.strip_explicit:
        patterns.append(_EXPLICIT_RE)
    return tuple(patterns)


def _clean_title_tags(
    title: str,
    std_patterns: tuple[re.Pattern[str], ...],
    *,
    include_youtube: bool,
) -> tuple[str, bool]:
    """Strip video noise and standard trailing tags in a single fixed-point loop."""
    if not title:
        return title, False
    yt_patterns = _YT_PATTERNS if include_youtube else ()
    if not yt_patterns and not std_patterns:
        return title, False

    current = title
    had_video_tag = False
    for _ in range(_MAX_TAG_PASSES):
        updated = current
        for pattern in yt_patterns:
            candidate = _strip_if_nonempty(updated, pattern)
            if candidate != updated:
                had_video_tag = True
                updated = candidate
        for pattern in std_patterns:
            updated = _strip_if_nonempty(updated, pattern)
        if updated == current:
            break
        current = updated
    return current, had_video_tag


def _strip_outer_quotes(text: str) -> str:
    for left, right in _QUOTE_PAIRS:
        if len(text) >= 2 and text.startswith(left) and text.endswith(right):
            inner = text[len(left) : -len(right)].strip()
            return inner if inner else text
    return text


def _is_youtube_url(url: str) -> bool:
    if not url:
        return False
    hostname = (urlparse(url).hostname or "").lower()
    return (
        hostname == "youtube.com"
        or hostname == "youtu.be"
        or hostname.endswith(".youtube.com")
        or hostname.endswith(".youtu.be")
    )


def _apply_first_artist(track: Track) -> Track:
    if len(track.artists) <= 1 and len(track.album_artists) <= 1:
        return track

    new_artist = track.artists[0] if len(track.artists) > 1 else track.artist
    new_artists = (new_artist,) if len(track.artists) > 1 else track.artists

    new_album_artist = track.album_artist
    new_album_artists = track.album_artists
    if len(track.album_artists) > 1:
        new_album_artist = track.album_artists[0]
        new_album_artists = (new_album_artist,)
    elif (
        len(track.artists) > 1
        and track.album_artist
        and track.album_artist == track.artist
    ):
        new_album_artist = new_artist
        new_album_artists = (new_artist,)

    return replace(
        track,
        artist=new_artist,
        artists=new_artists,
        album_artist=new_album_artist,
        album_artists=new_album_artists,
    )


def _clean_youtube(
    track: Track,
    std_patterns: tuple[re.Pattern[str], ...],
    player_name: str,
) -> Track:
    artist = track.artist
    artists = track.artists
    album_artist = track.album_artist
    album_artists = track.album_artists

    had_topic_suffix = False
    cleaned_artist = _strip_if_nonempty(artist, _TOPIC_RE)
    if cleaned_artist != artist:
        had_topic_suffix = True
        artist = cleaned_artist
        artists = (artist,)
    if album_artist:
        cleaned_aa = _strip_if_nonempty(album_artist, _TOPIC_RE)
        if cleaned_aa != album_artist:
            album_artist = cleaned_aa
            album_artists = (album_artist,)

    # Strip video noise and standard tags together so trailing `[Explicit]` doesn't block
    # video-tag matching and `"Change - Remastered"` is stripped rather than split.
    title, had_video_tag = _clean_title_tags(track.title, std_patterns, include_youtube=True)

    player_lower = player_name.strip().lower()
    is_youtube_context = (
        _is_youtube_url(track.url)
        or player_lower in YOUTUBE_PLAYERS
        or player_lower in BROWSER_PLAYERS
        or had_video_tag
        or artist.lower().endswith("vevo")
    )
    if not track.album and not had_topic_suffix and is_youtube_context:
        parts = _YT_SPLIT_RE.split(title, maxsplit=1)
        if len(parts) == 2:
            left, right = parts[0].strip(), parts[1].strip()
            if left and right and not _VERSION_SUFFIX_RE.match(right):
                old_artist = artist
                unquoted = _strip_outer_quotes(right)
                if unquoted != right:
                    unquoted = _apply_patterns(unquoted, std_patterns)
                artist = left
                artists = (left,)
                title = unquoted
                if album_artist == old_artist:
                    album_artist = left
                    album_artists = (left,)

    return replace(
        track,
        artist=artist,
        artists=artists,
        title=title,
        album_artist=album_artist,
        album_artists=album_artists,
    )


def _clean_with_patterns(
    track: Track,
    rules: CleaningRules,
    std_patterns: tuple[re.Pattern[str], ...],
    *,
    player_name: str = "",
) -> Track:
    working = _apply_first_artist(track) if rules.first_artist_only else track
    if rules.parse_youtube:
        working = _clean_youtube(working, std_patterns, player_name)
    else:
        cleaned_title, _ = _clean_title_tags(working.title, std_patterns, include_youtube=False)
        working = replace(working, title=cleaned_title)
    cleaned_album = _apply_patterns(working.album, std_patterns)
    return replace(working, album=cleaned_album)


def clean_track(
    track: Track,
    rules: CleaningRules = DEFAULT_CLEANING_RULES,
    *,
    player_name: str = "",
) -> Track:
    """Apply declarative metadata cleaning rules without mutating raw track history."""
    return _clean_with_patterns(
        track,
        rules,
        _build_standard_patterns(rules),
        player_name=player_name,
    )


class TrackProcessor:
    """Runs declarative cleaning followed by persisted manual edit overrides keyed on raw metadata."""

    def __init__(
        self,
        *,
        cleaning: CleaningRules = DEFAULT_CLEANING_RULES,
        edit_lookup: Callable[[str, str], EditRule | None] | None = None,
    ) -> None:
        self._cleaning = cleaning
        self._std_patterns = _build_standard_patterns(cleaning)
        self._edit_lookup = edit_lookup

    def process(self, raw_track: Track, *, player_name: str = "") -> Track | None:
        cleaned = _clean_with_patterns(
            raw_track,
            self._cleaning,
            self._std_patterns,
            player_name=player_name,
        )

        result = cleaned
        if self._edit_lookup is not None:
            rule = self._edit_lookup(raw_track.artist, raw_track.title)
            if rule is not None:
                result = apply_track_edit(
                    cleaned,
                    artist=rule["artist"],
                    title=rule["title"],
                    album=rule["album"],
                    album_artist=rule["album_artist"],
                )

        return result if result.is_scrobbleable_metadata else None

    def __call__(self, track: Track, player_name: str = "") -> Track | None:
        return self.process(track, player_name=player_name)
