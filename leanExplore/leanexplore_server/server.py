"""FastMCP server: LeanExplore search, served from a VM that is shut down when nobody uses it.

Run:
    python -m leanexplore_server.server
    # LEANEXPLORE_VM             the Hyper-V VM; its Notes must contain 'leanexplore-backend'
    # LEANEXPLORE_URL            the service in it, e.g. http://<vm-name>.mshome.net:8080
    # LEANEXPLORE_IDLE_MINUTES   default 10
    # LEANEXPLORE_START_TIMEOUT  seconds, default 300
    # LEANEXPLORE_GPU_NEEDS_MB   default 5000; with less free on the card, models load on the CPU
    # LEANEXPLORE_OCR_URL        optional: an OCR service in the same VM, e.g. http://<vm-name>.mshome.net:8081
    # LEANEXPLORE_HOST (default 127.0.0.1, loopback only), LEANEXPLORE_PORT (default 8019)

⛔ THE HTTP CALL LOG IS FORCED OFF, NOT LEFT TO ENV. A query can describe unpublished work, and
`mcpcommon.calllog` writes request bodies into a folder the backup pushes off this machine.

⚠ THE MODULE PATH ``leanexplore_server`` IS LOAD-BEARING: the supervisor force-kills every
process whose command line contains a server's match, so no two servers may share one.
"""

from __future__ import annotations

import functools
import ipaddress
import json
import os
import sys
import threading
from pathlib import Path
from typing import Annotated, Optional

import anyio.to_thread
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcpcommon.calllog import serve as _serve_with_call_log  # noqa: E402
from mcpcommon.iserror import install as _install_is_error, install_resource_classification  # noqa: E402

from leanexplore_core.door import Door, DoorError  # noqa: E402
from leanexplore_core.hyperv import HyperVBackend, OcrService  # noqa: E402
from leanexplore_server.results import FieldResult, SearchSummaryResult, StatusResult  # noqa: E402

HERE = Path(__file__).resolve().parents[1]
HOST = os.environ.get("LEANEXPLORE_HOST", "127.0.0.1")


def _require_loopback(host: str) -> None:
    try:
        ok = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        ok = False
    if not ok:
        raise SystemExit("leanExplore refuses LEANEXPLORE_HOST=%r: loopback only" % host)


_require_loopback(HOST)

mcp = FastMCP(
    "leanExplore",
    instructions="""Search Lean 4 declarations by name or by meaning, from a LOCAL copy of
LeanExplore's data. Runs on this host; queries do not leave it.

START HERE: search_summary(query), then get_source_code / get_docstring / get_description /
get_module / get_source_link / get_dependencies with an id from its results.

SAY WHEN THE DATA IS FROM: every answer carries `source` with the package version and data date.
Quote the date with any "not found": newer declarations are not in it.

THE FIRST CALL AFTER A QUIET SPELL IS SLOW: the backend is shut down when idle, to
free the GPU, and this call starts it. Wait for it. status() reports without starting it.""",
    host=HOST,
    port=int(os.environ.get("LEANEXPLORE_PORT", "8019")),
)

_install_is_error(mcp)
install_resource_classification(mcp)

_READ = dict(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)

_door: Optional[Door] = None
_door_lock = threading.Lock()


def door() -> Door:
    global _door
    with _door_lock:
        if _door is None:
            try:
                idle = float(os.environ.get("LEANEXPLORE_IDLE_MINUTES", "10")) * 60
                timeout = float(os.environ.get("LEANEXPLORE_START_TIMEOUT", "300"))
                needs = int(os.environ.get("LEANEXPLORE_GPU_NEEDS_MB", "5000"))
            except ValueError as exc:
                raise DoorError("config", str(exc), "LEANEXPLORE_IDLE_MINUTES, _START_TIMEOUT "
                                "and _GPU_NEEDS_MB are numbers") from exc
            _door = Door(HyperVBackend(os.environ.get("LEANEXPLORE_VM", ""),
                                       os.environ.get("LEANEXPLORE_URL", "")),
                         idle_seconds=idle, start_timeout=timeout,
                         gpu_needs_mb=needs)
        return _door


_ocr: Optional[OcrService] = None


def ocr() -> Optional[OcrService]:
    global _ocr
    url = os.environ.get("LEANEXPLORE_OCR_URL")
    if _ocr is None and url:
        _ocr = OcrService(url)
    return _ocr


# What may pass to Ollama, and nothing else: no pulling, creating or deleting of models.
_OCR_KEYS = ("model", "prompt", "images", "options")
_OCR_MAX_BYTES = 40_000_000


async def _ocr_route(request: Request, path: str) -> JSONResponse:
    """OCR for local scripts, in the shape of Ollama's own API. 503 means the service is not
    available, so stop; any other error is about this one page."""
    # A web page in the user's browser can reach a loopback port. It sends Origin, a foreign Host, or
    # (an <img> sends neither, and would start the VM) the Sec-Fetch headers that only browsers add.
    if any(h == "origin" or h.startswith("sec-fetch-") for h in request.headers) or request.url.hostname not in ("127.0.0.1", "localhost"):
        return JSONResponse({"error": "local programs only"}, 403)
    body = None
    if request.method == "POST":
        if int(request.headers.get("content-length") or _OCR_MAX_BYTES + 1) > _OCR_MAX_BYTES:
            return JSONResponse({"error": "the request is over %d bytes" % _OCR_MAX_BYTES}, 413)
        try:
            sent = await request.json()
            body = {**{k: sent[k] for k in _OCR_KEYS if k in sent}, "stream": False}
        except (ValueError, TypeError):
            return JSONResponse({"error": "the body is not a JSON object"}, 400)
    try:
        service = ocr()
        if service is None:
            raise DoorError("config", "no OCR service is set up", "LEANEXPLORE_OCR_URL is set")
        code, out = await anyio.to_thread.run_sync(
            functools.partial(door().call, path, body, service))
        return JSONResponse(out, code)
    except DoorError as exc:
        return JSONResponse({"error": str(exc), "error_type": exc.error_type,
                             "satisfied_when": exc.satisfied_when}, 503)


@mcp.custom_route("/ocr/api/tags", methods=["GET"])
async def _ocr_tags(request: Request) -> JSONResponse:
    return await _ocr_route(request, "/api/tags")


@mcp.custom_route("/ocr/api/generate", methods=["POST"])
async def _ocr_generate(request: Request) -> JSONResponse:
    return await _ocr_route(request, "/api/generate")


def source_of(identity: Optional[dict]) -> Optional[dict]:
    """Where an answer came from. Tim, 2026-12-30: "Just say where we searched was as of that
    project and date"."""
    if not identity:
        return None
    version = str(identity.get("data_version") or "")
    date = "%s-%s-%s" % (version[:4], version[4:6], version[6:8]) if version[:8].isdigit() else None
    return {"project": "LeanExplore (local copy)", "package_version": identity.get("package_version"),
            "data_version": version or None, "data_date": date}


async def _guard(fn, *args) -> dict:
    try:
        return {"ok": True, **await anyio.to_thread.run_sync(functools.partial(fn, *args))}
    except DoorError as exc:
        return {"ok": False, "error_type": exc.error_type, "error": str(exc),
                "satisfied_when": exc.satisfied_when}


def _search(query: str, limit: int, rerank_top: int, packages: Optional[list[str]]) -> dict:
    if not query.strip():
        raise DoorError("usage", "query is empty", "query holds a name or a description")
    d = door()
    out = d.call("/search", {"query": query, "limit": limit, "rerank_top": rerank_top,
                             "packages": packages})
    return {**out, "source": source_of(d.identity)}


def _field(declaration_id: int, field: str) -> dict:
    d = door()
    decl = d.call("/declaration", {"id": declaration_id}).get("declaration")
    source = source_of(d.identity)
    if decl is None:
        return {"found": False, "id": declaration_id, "source": source}
    value = decl.get(field)
    if field == "dependencies" and isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            pass                    # hand back the text rather than lose it
    return {"found": True, "id": declaration_id, "name": decl["name"], field: value,
            "source": source}


DeclarationId = Annotated[int, Field(ge=0, description="An `id` from search_summary.")]


@mcp.tool(title="Search Lean declarations",
          annotations=ToolAnnotations(title="Search Lean declarations", **_READ))
async def search_summary(
        query: str,
        limit: Annotated[int, Field(ge=1, le=100)] = 10,
        rerank_top: Annotated[int, Field(ge=0, le=100)] = 50,
        packages: Optional[list[str]] = None) -> SearchSummaryResult:
    """Lean 4 declarations matching a name ('List.map') or a plain-language meaning ('a
    continuous function on a compact set'). Returns id, name and a short description.

    `rerank_top`: how many candidates the second model re-scores. It is most of the running
    time; 0 skips it for a faster, rougher order. `packages` limits results, e.g. ['Mathlib'].

    Descriptions are AI-written upstream: read the source before relying on one."""
    return await _guard(_search, query, limit, rerank_top, packages)


def _field_tool(name: str, title: str, field: str, doc: str) -> None:
    async def tool(declaration_id: DeclarationId) -> FieldResult:
        return await _guard(_field, declaration_id, field)
    mcp.add_tool(tool, name=name, title=title, description=doc,
                 annotations=ToolAnnotations(title=title, **_READ))


for _args in (
    ("get_source_code", "Lean source code", "source_text",
     "The Lean source of one declaration, in `source_text`."),
    ("get_source_link", "Link to the source", "source_link",
     "The GitHub link to one declaration's source, in `source_link`."),
    ("get_docstring", "Docstring", "docstring",
     "One declaration's docstring; null when the source has none."),
    ("get_description", "Plain-language description", "informalization",
     "An AI-written description of one declaration, in `informalization`. Not evidence of what "
     "it states: use get_source_code for that."),
    ("get_module", "Module path", "module",
     "The Lean module that holds one declaration, e.g. 'Mathlib.Data.List.Basic'."),
    ("get_dependencies", "Dependencies", "dependencies",
     "The names of the declarations that one declaration depends on."),
):
    _field_tool(*_args)


@mcp.tool(title="Backend status", annotations=ToolAnnotations(title="Backend status", **_READ))
async def status() -> StatusResult:
    """The VM's state, whether search is ready, which device holds the models, time since the
    last call, whether OCR answers (null when none is set up), and the data version. Never starts the backend. `source` is null until it has answered once since this server
    started."""
    def read() -> dict:
        d = door()
        return {**d.status(ocr()), "source": source_of(d.identity)}
    return await _guard(read)


@mcp.resource("docs://leanexplore/readme", name="leanExplore README",
              title="leanExplore - local LeanExplore search",
              description="What the server answers, where it runs, and how it releases the GPU.",
              mime_type="text/markdown")
def _readme() -> str:
    try:
        return (HERE / "README.md").read_text(encoding="utf-8")
    except OSError as exc:
        return "README could not be read: %s" % exc


def main() -> None:
    os.environ["ZPLOG_ENABLED"] = "0"       # see the module docstring: queries stay here
    try:
        threading.Thread(target=door().run_background, args=(threading.Event(),), daemon=True,
                         name="leanExplore-idle").start()
    except DoorError:
        pass                                # served as a `config` refusal on every call
    _serve_with_call_log(mcp, "leanExplore")


if __name__ == "__main__":
    main()
