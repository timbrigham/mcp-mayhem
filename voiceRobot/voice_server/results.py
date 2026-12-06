"""Declared RETURN shapes for voiceRobot. `ok` is on every path through `_guard`; a refusal
travels as `isError: true` with JSON content and no structuredContent."""

from __future__ import annotations

from typing import Any, Optional, TypedDict


class Result(TypedDict):
    ok: bool


class StatusResult(Result, total=False):
    ready: bool
    enabled: bool
    state: str
    voice: str
    speed: float
    paragraph: Optional[int]
    paragraphs: int
    source: Optional[str]
    received_at: Optional[str]
    has_last: bool
    spoken_jobs: int
    received: int
    last_error: Optional[dict[str, Any]]
    load_error: Optional[str]
    substitutions: int
    substitution_problems: list[str]
    voices: list[str]
    settings_path: str
    model_path: str


class ControlResult(Result, total=False):
    action: str
    changed: bool
    state: str
    paragraph: Optional[int]


class SayResult(Result, total=False):
    paragraphs: int
    cleaned: list[str]


class PronounceResult(Result, total=False):
    term: str
    say_as: Optional[str]
    previous: Optional[str]
    default: Optional[str]
    heard_as: str
    previewed: bool
    saved_to: str


class PronunciationsResult(Result, total=False):
    local: dict[str, str]
    default: dict[str, str]
    local_path: str
    problems: list[str]


class ConfigureResult(Result, total=False):
    voice: str
    speed: float
    enabled: bool
    saved_to: str
