"""signApprove — FastMCP server exposing ONE tool, `approve_signature`, over streamable HTTP.

Run with the SAME `ZPLEDGER_*` environment as verdictLedger (:8011), so both read one stream,
one config and one sign queue:
    ZPLEDGER_DATA=... ZPLEDGER_CONFIG=... ZPLEDGER_REPO=... python -m signapprove_server.server
    # optional: SIGNAPPROVE_HOST (default 127.0.0.1), SIGNAPPROVE_PORT (default 8015)

⛔⛔ THE FENCE IS WHO HAS THIS SERVER REGISTERED, NOT ANYTHING IN THIS FILE. publishApprove's
arrangement, on Tim's ruling 2026-11-25: register it with `claude mcp add --scope local` from the
mcp-mayhem project only, and put an `ask` rule on `mcp__signApprove__approve_signature` there, so
every call prompts Tim with the full record. A drafting session never has the tool at all — a
stronger fence than a deny rule each session would have to remember.

⛔ THIS IS THE ONLY PROCESS THAT CONSTRUCTS `Ledger(human_route=True)`. That is what makes the
:8011 refusals real rather than advisory. Since this is a second writer of the stream, the store
holds an OS lock across every append (`mcpcommon.appendlog.cross_process_lock`); Tim chose that
over routing writes through :8011.

⚠ HTTP, not stdio, by Tim's standing preference. The port is reachable by local processes; the
fleet's threat model does not defend localhost ports.

⚠ The module path ``signapprove_server`` must stay unique across the supervisor's servers: it
force-kills every process whose command line contains the match string.
"""

from __future__ import annotations

import functools
import os
import sys
from pathlib import Path
from typing import Optional

import anyio.to_thread
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))   # mcpcommon
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # core, ledger_server

from mcpcommon.calllog import serve as _serve_with_call_log  # noqa: E402
from mcpcommon.iserror import install as _install_is_error, install_resource_classification  # noqa: E402

from core.errors import LedgerError, ValidationFailure  # noqa: E402
from core.ledger import Ledger  # noqa: E402
from core.signqueue import SignQueue  # noqa: E402
from ledger_server.inputs import Basis as BasisIn  # noqa: E402
from ledger_server.results import SignApproveResult  # noqa: E402

mcp = FastMCP(
    "signApprove",
    instructions="""Approve a queued human record (signature or override) and write it to the
verdict ledger. ONE tool: approve_signature.

Restate EVERY field exactly as verdictLedger's pending_signatures() shows it. The arguments are
what the approving human reads in the permission prompt, and the server refuses any difference
from the queued copy, so what is shown is what is written. An entry is written once. A refused
approve is terminal for that entry: queue the fields again with queue_sign / queue_override.""",
    host=os.environ.get("SIGNAPPROVE_HOST", "127.0.0.1"),
    port=int(os.environ.get("SIGNAPPROVE_PORT", "8015")),
)

_install_is_error(mcp)
install_resource_classification(mcp)


async def _guard(fn, *args, **kwargs) -> dict:
    """Same contract as verdictLedger's `_guard`: off the event loop, typed refusals."""
    try:
        return {"ok": True, **await anyio.to_thread.run_sync(
            functools.partial(fn, *args, **kwargs))}
    except ValidationFailure as exc:
        return {"ok": False, "error_type": "validation", "errors": exc.violations,
                "error": str(exc)}
    except LedgerError as exc:
        return {"ok": False, "error_type": exc.error_type, "error": str(exc)}


def _queue() -> SignQueue:
    # Fresh per call, like :8011's `_ledger()`, so a config edit is seen without a restart.
    return SignQueue(Ledger(human_route=True))


@mcp.tool(title='Approve and write a queued signature',
          annotations=ToolAnnotations(title='Approve and write a queued signature', readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
async def approve_signature(id: str, kind: str, step: str, subjects: list[dict], who: str,
                            reason: str, basis: BasisIn, tier: str,
                            evidence: Optional[list[dict]] = None) -> SignApproveResult:
    """WRITE a queued signature/override to the verdict ledger. Restate every field exactly as
    pending_signatures() shows it.

    The server compares each argument with the queued copy and refuses on any difference, then
    writes the stored fields once, stamping `run.env` with the queue id and payload hash so the
    record says it came through approval. Returns the record id."""
    b = basis if isinstance(basis, dict) else basis.model_dump(by_alias=True, exclude_unset=True)
    return await _guard(_queue().approve, id, kind=kind, step=step, subjects=subjects, who=who,
                        reason=reason, basis=b, tier=tier, evidence=evidence)


def main() -> None:
    _serve_with_call_log(mcp, "signApprove")


if __name__ == "__main__":
    main()
