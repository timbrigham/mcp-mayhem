"""Declared RETURN shapes for reservoirSearch.

`ok` is the only required key: `_guard` puts it on every path. A refusal travels as
`isError: true` with JSON in `content` and no `structuredContent`, so it is never validated
against these.
"""

from __future__ import annotations

from typing import Any, TypedDict


class Result(TypedDict):
    ok: bool


class SearchResult(Result, total=False):
    match: str
    total: int
    truncated: int
    results: list[dict[str, Any]]
    index: dict[str, Any]


class PackageResult(Result, total=False):
    requested: str
    key: str
    resolved_alias: bool
    metadata: dict[str, Any]
    latest: dict[str, Any]
    versions_total: int
    versions: list[dict[str, Any]]
    versions_truncated: int
    builds_total: int
    builds_latest: list[dict[str, Any]]
    readme_note: str
    schema_warning: str
    index: dict[str, Any]


class DependentsResult(Result, total=False):
    requested: str
    package: str
    key: str
    direct_total: int
    transitive_total: int
    total: int
    total_counts: str
    matched_by_counts: dict[str, int]
    truncated: int
    results: list[dict[str, Any]]
    scope: str
    index: dict[str, Any]


class BuildsOnResult(Result, total=False):
    toolchain: str
    total: int
    truncated: int
    results: list[dict[str, Any]]
    scope: str
    index: dict[str, Any]


class ToolchainsResult(Result, total=False):
    toolchains: list[dict[str, Any]]
    index: dict[str, Any]


class StatusResult(Result, total=False):
    root: str
    source: str
    source_detail: dict[str, Any]
    packages_with_builds: int
    schema_versions: dict[str, int]
    schema_warnings: list[str]
    schema_flagged_packages: list[str]
    loaded_at: str
    packages: int
    aliases: int
    skipped: int
    load_seconds: float
    reloads: int
    skipped_entries: list[dict[str, Any]]
    unresolved_dependency_entries: int
    freshness: str
