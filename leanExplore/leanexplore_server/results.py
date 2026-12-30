"""Declared RETURN shapes. `ok` is the only key on every success; a refusal is never validated
against these."""

from __future__ import annotations

from typing import Any, Optional, TypedDict


class Result(TypedDict):
    ok: bool


class SearchSummaryResult(Result, total=False):
    results: list[dict[str, Any]]
    count: int
    processing_time_ms: Optional[int]
    source: dict[str, Any]


class FieldResult(Result, total=False):
    found: bool
    id: int
    name: str
    source_text: Optional[str]
    source_link: Optional[str]
    docstring: Optional[str]
    informalization: Optional[str]
    module: Optional[str]
    dependencies: Any
    source: dict[str, Any]


class StatusResult(Result, total=False):
    vm: str
    vm_state: str
    ready: bool
    in_flight: int
    ocr_ready: Optional[bool]
    idle_seconds: int
    stops_after_seconds: float
    device: Optional[str]
    last_device_choice: Optional[dict[str, Any]]
    last_start_seconds: Optional[float]
    last_stop_error: Optional[str]
    source: Optional[dict[str, Any]]
