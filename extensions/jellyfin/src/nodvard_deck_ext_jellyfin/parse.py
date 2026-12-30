"""Liest die Antworten der Jellyfin-API defensiv: jedes Feld darf fehlen, dann ist der Wert `None`."""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .models import LatestItem, LibraryCounts, Playback

MAX_TEXT = 80  # längster Name oder Titel, den wir von Jellyfin übernehmen
UNKNOWN_TITLE = "Unbekannter Titel"

_VERSION = re.compile(r"[0-9][0-9A-Za-z .+_-]{0,38}")
_JELLYFIN_ID = re.compile(r"[0-9A-Za-z_-]{1,64}")
_SKIP_COLLECTION_TYPES = frozenset({"boxsets", "playlists", "livetv", "trailers"})
_KINDS = {
    "Movie": "movie",
    "Episode": "episode",
    "Audio": "audio",
    "MusicAlbum": "audio",
    "AudioBook": "audio",
    "MusicVideo": "video",
    "Video": "video",
    "Trailer": "video",
}
_METHODS = {"Transcode": "transcode", "DirectStream": "direct_stream", "DirectPlay": "direct_play"}


def clean_text(value: Any, limit: int = MAX_TEXT) -> str | None:
    """Kurzer Text ohne Steuerzeichen und Zeilenumbrüche; `None`, wenn es keiner ist oder er leer bleibt."""
    if not isinstance(value, str):
        return None
    text = "".join(" " if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") else ch for ch in value[: limit * 4])
    text = " ".join(text.split())
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _version(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if _VERSION.fullmatch(text) else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _whole(value: Any, high: int = 100_000) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value if 0 <= value <= high else None
    number = _number(value)
    if number is None or number < 0 or number > high:
        return None
    return int(number)


def _entries(body: Any) -> list[dict[str, Any]]:
    return [entry for entry in body if isinstance(entry, dict)] if isinstance(body, list) else []


@dataclass(frozen=True)
class ServerInfo:
    name: str | None
    version: str | None


def parse_system_info(body: Any) -> ServerInfo | None:
    """`GET /System/Info` -> Name und Version; `None`, wenn es nicht nach Jellyfin aussieht."""
    # SystemInfo (MediaBrowser.Model/System): ServerName, Version, Id.
    if not isinstance(body, dict) or not any(isinstance(body.get(key), str) for key in ("ServerName", "Version", "Id")):
        return None
    return ServerInfo(name=clean_text(body.get("ServerName")), version=_version(body.get("Version")))


def _clean_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if _JELLYFIN_ID.fullmatch(text) else None


def _audio_artist(item: dict[str, Any]) -> str | None:
    artists = item.get("Artists")
    if isinstance(artists, list) and artists:
        first = clean_text(artists[0])
        if first:
            return first
    album_artist = clean_text(item.get("AlbumArtist"))
    if album_artist:
        return album_artist
    album_artists = item.get("AlbumArtists")
    if isinstance(album_artists, list):
        for entry in album_artists:
            if isinstance(entry, dict):
                name = clean_text(entry.get("Name"))
                if name:
                    return name
    return None


def _media(item: dict[str, Any]) -> dict[str, Any]:
    """Felder von Playback und LatestItem aus einem `BaseItemDto`."""
    # BaseItemDto: Name, Type, SeriesName, ParentIndexNumber (Staffel), IndexNumber (Folge), Artists, ProductionYear.
    raw_kind = item.get("Type")
    kind = _KINDS.get(raw_kind, "other") if isinstance(raw_kind, str) else "other"
    episode = kind == "episode"
    return {
        "title": clean_text(item.get("Name")) or UNKNOWN_TITLE,
        "kind": kind,
        "series": clean_text(item.get("SeriesName")) if episode else None,
        "season": _whole(item.get("ParentIndexNumber")) if episode else None,
        "episode": _whole(item.get("IndexNumber")) if episode else None,
        "artist": _audio_artist(item) if kind == "audio" else None,
        "year": _whole(item.get("ProductionYear"), 3000) if kind in ("movie", "video") or raw_kind == "Series" else None,
    }


def _play_method(play_state: dict[str, Any], info: Any) -> str | None:
    """Was Jellyfin tatsächlich tut: Meldet es Umrechnung, gilt sie, auch wenn der Client „DirectStream“ sagt."""
    # PlayerStateInfo.PlayMethod (Transcode, DirectStream, DirectPlay) und TranscodingInfo.IsVideoDirect/IsAudioDirect.
    raw = play_state.get("PlayMethod")
    method = _METHODS.get(raw) if isinstance(raw, str) else None
    if method in ("transcode", "direct_play"):
        return method
    if isinstance(info, dict):
        return "direct_stream" if info.get("IsVideoDirect") is True and info.get("IsAudioDirect") is True else "transcode"
    return method


def _progress(position: Any, total: Any) -> int | None:
    pos, length = _number(position), _number(total)
    if pos is None or length is None or pos < 0 or length <= 0:
        return None
    return max(0, min(100, int(pos * 100 / length)))


def parse_sessions(body: Any) -> list[Playback] | None:
    """`GET /Sessions` -> die Sitzungen mit laufender Wiedergabe, nach Benutzer und Titel sortiert; `None`, wenn es keine Liste ist."""
    # SessionInfoDto: UserName, Client, DeviceName, NowPlayingItem, PlayState (PositionTicks, IsPaused), TranscodingInfo.
    if not isinstance(body, list):
        return None
    playbacks: list[Playback] = []
    for session in _entries(body):
        item = session.get("NowPlayingItem")
        if not isinstance(item, dict):
            continue
        state = session.get("PlayState")
        play_state: dict[str, Any] = state if isinstance(state, dict) else {}
        method = _play_method(play_state, session.get("TranscodingInfo"))
        playbacks.append(
            Playback(
                **_media(item),
                user=clean_text(session.get("UserName")),
                device=clean_text(session.get("DeviceName")),
                client=clean_text(session.get("Client")),
                play_method=method,
                transcoding=method == "transcode",
                progress_percent=_progress(play_state.get("PositionTicks"), item.get("RunTimeTicks")),
                paused=play_state.get("IsPaused") is True,
            )
        )
    playbacks.sort(key=lambda p: ((p.user or "").casefold(), p.title.casefold()))
    return playbacks


def parse_counts(body: Any) -> LibraryCounts | None:
    """`GET /Items/Counts` -> Anzahl je Art; `None`, wenn es kein Objekt ist."""
    # ItemCounts (MediaBrowser.Model/Dto): MovieCount, SeriesCount, EpisodeCount, AlbumCount, SongCount, ...
    if not isinstance(body, dict):
        return None
    return LibraryCounts(
        movies=_whole(body.get("MovieCount"), 10**9),
        series=_whole(body.get("SeriesCount"), 10**9),
        episodes=_whole(body.get("EpisodeCount"), 10**9),
        albums=_whole(body.get("AlbumCount"), 10**9),
        songs=_whole(body.get("SongCount"), 10**9),
        music_videos=_whole(body.get("MusicVideoCount"), 10**9),
        box_sets=_whole(body.get("BoxSetCount"), 10**9),
        books=_whole(body.get("BookCount"), 10**9),
    )


def _created(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value[:40])
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def parse_user_ids(body: Any) -> list[str] | None:
    """`GET /Users` -> Konten mit allen Bibliotheken, ohne Inhaltsfilter und mit sichtbaren abgespielten Titeln."""
    if not isinstance(body, list):
        return None
    ranked: list[tuple[bool, str]] = []
    seen: set[str] = set()
    for user in _entries(body):
        user_id = _clean_id(user.get("Id"))
        policy = user.get("Policy") if isinstance(user.get("Policy"), dict) else {}
        config = user.get("Configuration") if isinstance(user.get("Configuration"), dict) else {}
        if (
            user_id is None or user_id in seen or policy.get("IsDisabled") is True
            or policy.get("EnableAllFolders") is not True or config.get("HidePlayedInLatest") is not False
            or policy.get("MaxParentalRating") is not None or policy.get("BlockedTags")
            or policy.get("AllowedTags") or policy.get("BlockUnratedItems")
        ):
            continue
        seen.add(user_id)
        ranked.append((policy.get("IsAdministrator") is not True, user_id))
    ranked.sort(key=lambda pair: pair[0])
    return [user_id for _, user_id in ranked]


def parse_media_folders(body: Any) -> list[str] | None:
    """`GET /Library/MediaFolders` -> Bibliotheks-IDs ohne Sammlungen und Playlists; `None`, wenn `Items` fehlt."""
    items = body.get("Items") if isinstance(body, dict) else None
    if not isinstance(items, list):
        return None
    folders: list[str] = []
    seen: set[str] = set()
    for entry in _entries(items):
        ctype = entry.get("CollectionType")
        if isinstance(ctype, str) and ctype.strip().lower() in _SKIP_COLLECTION_TYPES:
            continue
        folder_id = _clean_id(entry.get("Id"))
        if folder_id is None or folder_id in seen:
            continue
        seen.add(folder_id)
        folders.append(folder_id)
    return folders


def _grouped_series_title(name: str, count: int) -> str:
    suffix = f" ({count} {'Folge' if count == 1 else 'Folgen'})"
    budget = MAX_TEXT - len(suffix)
    if len(name) <= budget:
        return f"{name}{suffix}"
    if budget <= 1:
        return clean_text(f"{name}{suffix}") or UNKNOWN_TITLE
    return f"{name[: budget - 1]}…{suffix}"


def _added_at(item: dict[str, Any]) -> datetime | None:
    return _created(item.get("DateLastMediaAdded")) or _created(item.get("DateCreated"))


@dataclass(frozen=True)
class RawLatest:
    item: LatestItem
    item_id: str | None = None
    raw_type: str | None = None
    series_key: str | None = None
    series_name: str | None = None
    album_key: str | None = None
    album_name: str | None = None


def _latest_entry(item: dict[str, Any]) -> RawLatest:
    raw_type = item.get("Type") if isinstance(item.get("Type"), str) else None
    media = _media(item)
    if raw_type == "Series":
        count = _whole(item.get("ChildCount"))
        if count and count > 1:
            media["title"] = _grouped_series_title(media["title"], count)
    latest = LatestItem(**media, added_at=_added_at(item))
    item_id = _clean_id(item.get("Id"))

    series_key: str | None = None
    series_name: str | None = None
    if raw_type == "Episode":
        series_name = media["series"]
        series_key = _clean_id(item.get("SeriesId"))
    elif raw_type == "Series":
        series_name = clean_text(item.get("Name"))
        series_key = item_id

    album_key: str | None = None
    album_name: str | None = None
    if raw_type == "Audio":
        album_name = clean_text(item.get("Album"))
        album_key = _clean_id(item.get("AlbumId"))
    elif raw_type == "MusicAlbum":
        album_name = clean_text(item.get("Name"))
        album_key = item_id

    return RawLatest(
        item=latest,
        item_id=item_id,
        raw_type=raw_type,
        series_key=series_key,
        series_name=series_name,
        album_key=album_key,
        album_name=album_name,
    )


def parse_latest_entries(body: Any, *, limit: int | None = None) -> list[RawLatest] | None:
    """`GET /Items/Latest` -> Einträge mit Gruppierungsschlüsseln; `None`, wenn es keine Liste ist."""
    if not isinstance(body, list):
        return None
    return [
        _latest_entry(item) for item in _entries(body[:limit])
        if item.get("Type") != "BoxSet"
        and item.get("LocationType") != "Virtual" and item.get("IsVirtualItem") is not True
    ]


def has_box_set(body: Any) -> bool:
    """Ob in einer Antwort von `GET /Items/Latest` eine Sammlung statt ihrer Filme steht."""
    return any(item.get("Type") == "BoxSet" for item in _entries(body))


def parse_items_entries(body: Any, *, limit: int | None = None) -> list[RawLatest] | None:
    """`GET /Items` -> Einträge mit Gruppierungsschlüsseln; `None`, wenn `Items` fehlt."""
    items = body.get("Items") if isinstance(body, dict) else None
    return parse_latest_entries(items, limit=limit)


def _newer(a: datetime | None, b: datetime | None) -> datetime | None:
    if a is None:
        return b
    if b is None:
        return a
    return a if a >= b else b


def merge_latest(batches: list[list[RawLatest]], *, limit: int) -> list[LatestItem]:
    """Führt Bibliotheken zusammen, entfernt Duplikate, gruppiert Folgen je Serie und sortiert neueste zuerst."""
    unique: list[RawLatest] = []
    by_id: dict[str, int] = {}
    for batch in batches:
        for entry in batch:
            if entry.item_id is not None:
                prev_idx = by_id.get(entry.item_id)
                if prev_idx is not None:
                    prev = unique[prev_idx]
                    if entry.item.added_at is not None and (
                        prev.item.added_at is None or entry.item.added_at > prev.item.added_at
                    ):
                        unique[prev_idx] = entry
                    continue
                by_id[entry.item_id] = len(unique)
            unique.append(entry)

    placed: list[tuple[int, LatestItem]] = []
    series_present: dict[str, int] = {}
    album_present: dict[str, int] = {}
    episodes_by_series: dict[str, tuple[int, list[RawLatest]]] = {}
    tracks_by_album: dict[str, tuple[int, list[RawLatest]]] = {}

    for pos, entry in enumerate(unique):
        if entry.raw_type == "Series" and entry.series_key:
            series_present.setdefault(entry.series_key, len(placed))
            placed.append((pos, entry.item))
        elif entry.raw_type == "MusicAlbum" and entry.album_key:
            album_present.setdefault(entry.album_key, len(placed))
            placed.append((pos, entry.item))
        elif entry.raw_type == "Episode" and entry.series_key:
            episodes_by_series.setdefault(entry.series_key, (pos, []))[1].append(entry)
        elif entry.raw_type == "Audio" and entry.album_key:
            tracks_by_album.setdefault(entry.album_key, (pos, []))[1].append(entry)
        else:
            placed.append((pos, entry.item))

    for key, (pos, group) in episodes_by_series.items():
        newest: datetime | None = None
        for entry in group:
            newest = _newer(newest, entry.item.added_at)
        if key in series_present:
            idx = series_present[key]
            slot_pos, existing = placed[idx]
            placed[idx] = (slot_pos, existing.model_copy(update={"added_at": _newer(existing.added_at, newest)}))
        elif len(group) == 1:
            placed.append((pos, group[0].item))
        else:
            name = next((entry.series_name for entry in group if entry.series_name), UNKNOWN_TITLE)
            placed.append(
                (
                    pos,
                    LatestItem(
                        title=_grouped_series_title(name, len(group)),
                        kind="other",
                        series=None,
                        season=None,
                        episode=None,
                        artist=None,
                        year=None,
                        added_at=newest,
                    ),
                )
            )

    for key, (pos, group) in tracks_by_album.items():
        newest = None
        for entry in group:
            newest = _newer(newest, entry.item.added_at)
        if key in album_present:
            idx = album_present[key]
            slot_pos, existing = placed[idx]
            placed[idx] = (slot_pos, existing.model_copy(update={"added_at": _newer(existing.added_at, newest)}))
        elif len(group) == 1:
            placed.append((pos, group[0].item))
        else:
            name = next((entry.album_name for entry in group if entry.album_name), UNKNOWN_TITLE)
            artist = next((entry.item.artist for entry in group if entry.item.artist), None)
            placed.append(
                (
                    pos,
                    LatestItem(
                        title=name,
                        kind="audio",
                        series=None,
                        season=None,
                        episode=None,
                        artist=artist,
                        year=None,
                        added_at=newest,
                    ),
                )
            )

    placed.sort(
        key=lambda pair: (
            pair[1].added_at is not None,
            pair[1].added_at.timestamp() if pair[1].added_at is not None else 0.0,
            -pair[0],
        ),
        reverse=True,
    )
    return [item for _, item in placed[:limit]]
