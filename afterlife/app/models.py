"""Pydantic response models exposed through the OpenAPI schema."""
from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field


class _Base(BaseModel):
    model_config = ConfigDict(extra="allow")


class ErrorBody(_Base):
    code: str
    message: str
    details: Any = None


class ErrorResponse(_Base):
    error: ErrorBody
    request_id: Optional[str] = None


class FeatureState(_Base):
    available: bool
    error: Optional[str] = None


class EngineStatus(_Base):
    engine_path: str
    engine_found: bool
    available: bool
    features: dict[str, FeatureState] = Field(default_factory=dict)


class HealthResponse(_Base):
    status: str
    version: str
    engine: EngineStatus
    writes_enabled: bool
    library_root: str


class SearchRow(_Base):
    kind: Optional[str] = None
    id: Optional[str] = None
    title: Optional[str] = None
    artists: Optional[str] = None
    album: Optional[str] = None
    artwork_url: Optional[str] = None
    duration_ms: Optional[int] = None
    is_explicit: Optional[bool] = None
    year: Optional[int] = None
    track_count: Optional[int] = None
    match_score: Optional[float] = None
    url: Optional[str] = None
    source: Optional[str] = None


class SearchResponse(_Base):
    query: str
    kind: str
    source: str
    count: int
    results: list[SearchRow]


class ArtistSearchResponse(_Base):
    query: str
    source: str
    count: int
    results: list[SearchRow]


class Track(_Base):
    title: str
    artists: list[str] = Field(default_factory=list)
    album: str = ""
    artist_string: Optional[str] = None
    isrc: Optional[str] = None
    duration_ms: Optional[int] = None
    track_number: Optional[int] = None
    disc_number: Optional[int] = None
    release_date: Optional[str] = None
    genres: list[str] = Field(default_factory=list)
    composer: Optional[str] = None
    spotify_url: Optional[str] = None


class MetadataResponse(_Base):
    url: str
    track_count: int
    playlist_name: Optional[str] = None
    playlist_owner: Optional[str] = None
    cover_art_url: Optional[str] = None
    tracks: list[Track]


class DedupeReport(_Base):
    dry_run: bool
    groups_found: Optional[int] = None
    duplicate_albums_removed: Optional[int] = None
    duplicate_tracks_deleted: Optional[int] = None
    tracks_moved: Optional[int] = None
    playlist_entries_rewritten: Optional[int] = None
    groups: Optional[list[dict]] = None


class CleanupReport(_Base):
    dry_run: bool
    candidates: Optional[list[dict]] = None
    reclaimable_bytes: Optional[int] = None
    files_removed: Optional[int] = None
    dirs_removed: Optional[int] = None
    bytes_reclaimed: Optional[int] = None


class LyricsResponse(_Base):
    plain: Optional[str] = None
    synced: Optional[str] = None
    has_timing: bool
    line_count: int


class TagResponse(_Base):
    path: str
    tagged: bool


class PlaylistExportResponse(_Base):
    path: str
    format: str
    track_count: int
    columns: list[str] = Field(default_factory=list)
    omitted_columns: list[str] = Field(default_factory=list)
    bytes: int


class PlaylistImportResponse(_Base):
    name: str
    track_count: int
    tracks: list[Track]


class JobAccepted(_Base):
    job_id: str
    status: str
    poll_url: str
    events_url: str


class JobStatus(_Base):
    id: str
    name: str
    status: str
    created_at: float
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    duration_seconds: float
    result: Any = None
    error: Optional[str] = None


class SuggestSeed(_Base):
    artist: str
    song: str


class SuggestTrack(_Base):
    title: str
    artist: Optional[str] = None


class SuggestMix(_Base):
    title: str
    description: Optional[str] = None
    tracks: list[SuggestTrack] = Field(default_factory=list)


class SuggestPlaylist(_Base):
    title: str
    description: Optional[str] = None
    tracks: list[SuggestTrack] = Field(default_factory=list)


class SuggestArtist(_Base):
    name: str
    reason: Optional[str] = None


class SuggestSong(_Base):
    title: str
    artist: Optional[str] = None
    reason: Optional[str] = None


class SuggestResponse(_Base):
    seed: SuggestSeed
    mix: SuggestMix
    playlists: list[SuggestPlaylist] = Field(default_factory=list)
    artists: list[SuggestArtist] = Field(default_factory=list)
    songs: list[SuggestSong] = Field(default_factory=list)


class SuggestRequest(_Base):
    input: str = Field(min_length=1, max_length=2000,
                       description="Natural-language music request or listening preference")


class AISuggestResponse(_Base):
    input: str
    mode: str
    title: str
    description: str = ""
    count: int
    tracks: list[dict[str, Any]] = Field(default_factory=list)
    catalog_candidates: int = 0
    catalog_matches: int = 0
