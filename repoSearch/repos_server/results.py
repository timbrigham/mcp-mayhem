"""Declared RETURN shapes for repoSearch. `ok` is on every path; a refusal travels as
`isError: true` with JSON in `content` and is never validated against these."""

from __future__ import annotations

from typing import Any, TypedDict


class Result(TypedDict):
    ok: bool


class SearchResult(Result, total=False):
    query: str
    total: int
    returned: int
    offset: int
    truncated: int
    results: list[dict[str, Any]]
    complete: bool
    not_yet_indexed: dict[str, Any]
    searched: dict[str, Any]


class ScanResult(Result, total=False):
    query: str
    pattern: str | None
    match: str
    outer_context: str
    languages: list[str]
    total: int
    returned: int
    offset: int
    truncated: int
    results: list[dict[str, Any]]
    files_with_words: int
    files_with_match: int
    files_without_match: int
    files_without_copy: int
    files_not_reached: int
    note: str
    complete: bool
    not_yet_indexed: dict[str, Any]
    searched: dict[str, Any]


class PaperSearchResult(Result, total=False):
    query: str
    within: str
    total: int
    papers: int
    returned: int
    offset: int
    truncated: int
    results: list[dict[str, Any]]
    complete: bool
    incomplete: dict[str, Any]
    searched: dict[str, Any]


class PaperReadResult(Result, total=False):
    paper: str
    folder: str
    file: str
    sha256: str
    pages_total: int
    parts_total: int
    same_bytes_at: list[str]
    text_is: str
    content: list[dict[str, Any]]


class PapersResult(Result, total=False):
    total: int
    returned: int
    offset: int
    truncated: int
    papers: list[dict[str, Any]]
    complete: bool
    incomplete: dict[str, Any]
    searched: dict[str, Any]


class AllResult(Result, total=False):
    query: str
    complete: bool
    papers: dict[str, Any]
    repositories: dict[str, Any]


class LocateResult(Result, total=False):
    blob: str
    bytes: int | None
    lines: int | None
    index_state: str
    copy_held: bool
    places_total: int
    places: list[dict[str, Any]]


class ReadResult(Result, total=False):
    repo: str
    commit: str
    path: str
    url: str
    blob: str
    source: str
    total_lines: int
    start_line: int
    end_line: int
    truncated: bool
    text: str


class VersionsResult(Result, total=False):
    total: int
    versions: list[dict[str, Any]]
    unavailable: list[dict[str, Any]]


class CompareResult(Result, total=False):
    repo: str
    a: str
    b: str
    files_a: int
    files_b: int
    same: int
    different: int
    truncated: int
    files: list[dict[str, Any]]


class StatusResult(Result, total=False):
    repos: int
    versions: int
    distinct_files: dict[str, int]
    text_bytes_indexed: int
    requests: dict[str, int]
    pending: list[dict[str, Any]]
    failed: list[dict[str, Any]]
    index_path: str
    index_bytes: int
    copies_path: str
    copies_bytes: int
    copies_max_bytes: int
    disk_free_bytes: int
    extensions: list[str]
    max_file_bytes: int
    papers: dict[str, Any]


class AddResult(Result, total=False):
    queued: list[dict[str, Any]]
    note: str
