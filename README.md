# mcp-mayhem

[![CI](https://github.com/timbrigham/mcp-mayhem/actions/workflows/ci.yml/badge.svg)](https://github.com/timbrigham/mcp-mayhem/actions/workflows/ci.yml)

Guardrails and measurement for AI coding agents. An agent with git access can force-push or
reset away work, and a "tests passed" note can outlive the code it described. The tools here
stand between the agent and the repository: they refuse operations that destroy work, record
each check result against the exact file content it examined, and hold the agent's public GitHub
posts until a human approves each one. Three measurement methods from this work are proposed to
the NIST AI Metrology Center as community submissions (open pull requests, not yet reviewed as of December 2026).

Python 3.11+; most servers need only the standard library plus the `mcp` package. Most tools
are local [MCP](https://modelcontextprotocol.io) servers that an agent calls; two are
standalone measurement tools.

## What CI checks

On every push to `main` and every pull request:

| jobs | what they show |
|---|---|
| **NIST #25 Evidence Currency** (2 jobs) | the method reproduces its documented numbers on its demo data, and the method's tests pass, on Linux (Python 3.11) and Windows (3.12) |
| **NIST #26 AI Inventory Fidelity** (2 jobs) | the same, for the inventory method |
| **NIST #27 Incident-Driven Guard Coverage** (2 jobs) | the same, plus the published fixture's checksums |
| **Server tests** (one job per component with a test suite) | every component's own test suite, about 2,100 tests, on Windows |
| **Hygiene** | no personal home paths, personal email, or private run data in a public repository |

Each NIST job also plants two defects, in the method's code or its data, and fails unless each
one turns its named check red. A check that has never been seen to fail is not trusted as a
check. The pull requests cite the frozen tag `nist2026.1`; CI shows the current code still
reproduces the same numbers. To run it locally:
`python ci/nist_gate.py evidence-currency --controls`.

## NIST AI Metrology Center submissions

Open pull requests to [usnistgov/ai-metrology-submissions](https://github.com/usnistgov/ai-metrology-submissions),
the Center's public intake for community submissions. Each cites the reference implementation
here at tag `nist2026.1`.

| submission | measures | reference implementation |
|---|---|---|
| [#25 Evidence Currency](https://github.com/usnistgov/ai-metrology-submissions/pull/25) | for each release check, the share of the files it covers whose recorded result describes the exact bytes being released; stale and never-examined files reported separately | `verdictLedger/examples/evidence-currency/` |
| [#26 AI Inventory Fidelity](https://github.com/usnistgov/ai-metrology-submissions/pull/26) | how far an AI system's recorded component inventory matches what is actually deployed | `inventoryFidelity/examples/inventory-fidelity/` |
| [#27 Incident-Driven Guard Coverage](https://github.com/usnistgov/ai-metrology-submissions/pull/27) | the share of risky agent behaviours seen in practice that have a regression-tested guard, with time to guard, discovery trend and an estimate of patterns not yet seen | `guardCoverage/examples/guard-coverage/` |

Each example runs in seconds from a fresh clone.

## The tools

| folder | what it is |
|---|---|
| `gitRobot/` | a git front end the agent must go through: refuses work-destroying operations, gates and audits the rest |
| `verdictLedger/` | append-only record of check results, each bound to the exact file content it examined; also holds human signature and override records proposed by an agent until a human approves them |
| `publishRobot/` | queue for an agent's public GitHub posts on allow-listed repositories, sent only when a human approves each one |
| `inventoryFidelity/` | compares an inventory of an AI system's components with what is deployed (standalone) |
| `guardCoverage/` | measures how well tested guards keep up with the risky actions agents attempt (standalone; reads gitRobot's logs and an incident register) |
| `structuredJsonValidator/` | a schema-checked JSON registry |
| `notesSearch/` | full-text search over local notes |
| `reservoirSearch/` | search over the Lean package index (Reservoir) |
| `repoSearch/` | search over text and proof-assistant files in public GitHub repositories, at exact commits, and over local papers by page |
| `leanExplore/` | meaning-based search over Lean declarations; front door for a GPU backend in its own VM, shut down when idle |
| `voiceRobot/` | reads an agent's replies aloud with local text-to-speech |
| `mcpSupervisor/` | keeps the local servers running (Windows, PowerShell) |
| `mcpcommon/` | code shared by the servers |

## Scope

A single-author proof of concept, built for and used in one dedicated environment. Its controls
are best effort against a well-intentioned agent that drifts, covering the common patterns
rather than every possible variation. It is not a production or complete security tool.

`CLAUDE.md` holds the working notes for the AI sessions that develop this repository. It is not
user documentation.
