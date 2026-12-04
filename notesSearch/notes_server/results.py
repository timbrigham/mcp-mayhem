"""Declared RETURN shapes for notesSearch.

`ok` is the only required key: `_guard` puts it on every path. A refusal travels as
`isError: true` with JSON in `content` and no `structuredContent`, so it is never validated
against these.
"""

from __future__ import annotations

from typing import Any, TypedDict


class Result(TypedDict):
    ok: bool


class SearchResult(Result, total=False):
    query: str
    mode: str
    unit: str
    total: int
    total_files: int
    glob_files: int | None
    returned: int
    offset: int
    truncated: int
    results: list[dict[str, Any]]
    complete: bool
    coverage: dict[str, Any]
    searched: dict[str, Any]


class StatusResult(Result, total=False):
    roots: dict[str, Any]
    searched: dict[str, Any]
    index_path: str
    index_bytes: int
    config_path: str
    rescan_seconds: int
    wal_bytes: int
    wal_size_limit: int
    checkpoint_seconds: int
    last_checkpoint: dict[str, Any]
    blocks: int
    files_decode_replaced: int
    max_block_lines: int
    modes: list[str]


class ReindexResult(Result, total=False):
    scans: list[dict[str, Any]]
