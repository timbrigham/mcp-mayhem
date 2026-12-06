"""Persisted settings (voice, speed, enabled) and the speech substitution table.

Settings live OUTSIDE the repo, in %LOCALAPPDATA%\\voiceRobot\\settings.json, because they are
one person's preferences and this repo is public. The substitution table has a public default
in the repo (`config/substitutions.json`) and an optional local overlay beside the settings
(`substitutions.local.json`), merged key by key, so a private term can be taught a
pronunciation without committing it.

⭐ A BAD FILE IS REPORTED, NEVER FATAL. Read-back is a convenience: a malformed settings file
must not stop the service, so it falls back to defaults and `load_error` says why, which
status() shows. The opposite default (refuse to start) would turn a typo into silence that
looks exactly like "nothing to read".
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parents[1]
LOCAL = Path(os.environ.get("VOICEROBOT_HOME")
             or Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
             / "voiceRobot")
DEFAULT_SUBS = HERE / "config" / "substitutions.json"


@dataclass
class Settings:
    voice: str = "af_heart"
    speed: float = 1.0
    enabled: bool = True
    cues: dict = field(default_factory=dict)


def _read_json(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("%s: top level must be an object" % path)
    return data


def load_settings(path: Optional[Path] = None) -> tuple[Settings, Optional[str]]:
    path = path or LOCAL / "settings.json"
    s = Settings()
    if not path.exists():
        return s, None
    try:
        data = _read_json(path)
        for key in ("voice", "speed", "enabled", "cues"):
            if key in data:
                setattr(s, key, data[key])
        s.speed = float(s.speed)
        s.enabled = bool(s.enabled)
        return s, None
    except (OSError, ValueError, TypeError) as exc:
        return Settings(), "settings not loaded, defaults in use: %s" % exc


def save_settings(s: Settings, path: Optional[Path] = None) -> None:
    path = path or LOCAL / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes((json.dumps(asdict(s), indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    os.replace(tmp, path)


def load_substitutions(default: Optional[Path] = None,
                       local: Optional[Path] = None) -> tuple[dict, list[str]]:
    """Merged table plus a list of problems (a missing local overlay is not a problem)."""
    default = default or DEFAULT_SUBS
    local = local or LOCAL / "substitutions.local.json"
    table: dict = {}
    problems: list[str] = []
    for path, required in ((default, True), (local, False)):
        if not path.exists():
            if required:
                problems.append("missing: %s" % path)
            continue
        try:
            data = _read_json(path)
            table.update({k: str(v) for k, v in data.items() if not k.startswith("_")})
        except (OSError, ValueError) as exc:
            problems.append(str(exc))
    return table, problems
