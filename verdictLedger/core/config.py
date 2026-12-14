"""Policy and the type registry — CONFIG, never constants.

**The line (§9d): if changing a POLICY means editing LOGIC, it is in the wrong
place.** How to validate a record is code. Which types exist, which actions exist,
how many passes unanimity means, and every signal threshold are data.

⚠⚠ FAIL CLOSED ON THE CONFIG ITSELF. An unloadable or schema-invalid config
serves NOTHING — validate, requirements and inventory all return UNDECIDED and
every gated action refuses. It must NEVER fall back to a built-in default,
because a built-in default is a second copy of the policy and the weaker of the
two is the copy nobody notices.

⚠ REQUIRED BY DEFAULT (§9b). A registered type binds on every action unless an
entry says otherwise, and saying otherwise costs a stated `reason`. A narrowing
without a reason is IGNORED and the type stays required — reusing the
`encoding_whitelist.txt` convention on purpose, because a typo in an exemption
must fail safe. Inclusion is free; exclusion is the thing that takes effort.
"""

from __future__ import annotations

import codecs
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Optional

from core.errors import ConfigError

POLICY_SCHEMA = "zp.policy.v1"
REQUIRED_SCHEMA = "zp.required.v2"

FAMILIES = ("mechanical", "review")


def _read(path: Path, label: str) -> dict:
    if not path.exists():
        raise ConfigError(
            f"{label} not found at {path}. The ledger serves nothing without it — "
            f"a built-in default would be a second copy of the policy.")
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"{label} unreadable at {path}: {exc}") from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{label} is not valid JSON ({path}): {exc}") from exc


def _strip_rationale(obj):
    """Drop every `_`-prefixed key, at any depth. See `registry_scope_digest` for why."""
    if isinstance(obj, dict):
        return {k: _strip_rationale(v) for k, v in obj.items() if not k.startswith("_")}
    if isinstance(obj, list):
        return [_strip_rationale(x) for x in obj]
    return obj


# ⛔⛔ THE PIN FIELDS — ENFORCEMENT THAT THE RULE DIGEST IS DELIBERATELY BLIND TO.
#
# ⭐⭐ Tim, 2026-09-26: **freeze at the ends of the arcs.** Measured that day, and the number is
# the whole argument: SIX re-freezes in one day, every one from pin churn inside a single review
# arc on a guard living in a pinned checker. The canonical length held at **27254 across all six**
# and moved only on the one genuine policy change that day (**+846**). So the instrument was
# already telling us the two populations are distinct; what it was not doing was charging them
# differently.
#
# ⚠⚠ AND SIMPLY NOT RE-FREEZING WAS NOT AVAILABLE, which is the ZeroParadox session's correction
# and it is right. `approved_modules` IS enforcement and IS inside the scope digest by design —
# `_refrozen_2026_09_23` says a repin widens nothing and still moves the digest, correctly. So
# "exempt the repin" against the SAME comparison object means the bar reads BROKEN for the whole
# length of every arc, which `_cleared_2026_09_18` calls *reporting nothing* and judges worse than
# no bar at all. **An exemption needs a second object, not a suppressed alarm.**
#
# ⛔ THIS IS A DENYLIST ENTRY THAT REMOVES A REAL ENFORCEMENT FIELD, WHICH IS DIFFERENT IN KIND
# FROM `_strip_rationale` AND MUST NOT BE READ AS MORE OF THE SAME. Stripping `_`-prefixed keys
# drops prose nothing enforces; stripping this drops a rule that genuinely binds. So the rule
# digest is BLIND to a pin substitution on purpose, and the only thing that makes that safe is
# that the scope digest is still computed, still stored, and still SERVED beside it — the churn
# becomes visible instead of blocking, never invisible. Delete the disclosure and this becomes an
# unpriced exemption.
PIN_FIELDS = ("approved_modules",)


def _strip_pins(obj):
    """Drop every pin field, at any depth. Pairs with `_strip_rationale`; see `PIN_FIELDS`."""
    if isinstance(obj, dict):
        return {k: _strip_pins(v) for k, v in obj.items() if k not in PIN_FIELDS}
    if isinstance(obj, list):
        return [_strip_pins(x) for x in obj]
    return obj


def _digest_rules(doc: dict) -> str:
    """SHA-256 of the registry with rationale AND pins removed — moves only on a RULE change.

    ⚠ The recursion matters and is not theoretical: `_strip_rationale` was unguarded through
    lists until 2026-09-25, and a pin field nested inside a list would be the same hole. Both
    strippers walk lists.
    """
    canonical = json.dumps(_strip_pins(_strip_rationale(doc)),
                           sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _digest_enforcement(doc: dict) -> str:
    """SHA-256 of the parsed registry with rationale removed and keys ordered.

    ⚠ OVER THE PARSED OBJECT, NOT THE TEXT, so re-indenting, reordering keys or changing
    separators move nothing either — the same reason `_sha` normalises newlines. A digest that
    moves on formatting is a digest people learn to ignore.
    """
    canonical = json.dumps(_strip_rationale(doc), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sha(path: Path) -> str:
    """The identity of a config file, NORMALISED so that transport cannot change it.

    ⚠⚠ MEASURED 2026-08-25, AND IT IS THE DEFECT CLASS THIS SERVER EXISTS TO END.
    `policy.v1.json` moved from `6c62b62b…` to `380f4a70…` on being copied into
    ZeroParadox, because that repo's `.gitattributes` mandates LF for `*.json` and the
    file arrived CRLF. **Not one byte of the bar changed** — proved two ways, equal
    after newline normalisation and equal as parsed objects — yet the value that says
    "this is the policy your verdict was judged under" moved.

    Every reader was then wrong in a different direction: the migration check reads a
    correct move as a failed one, and V10 sees a policy it has never seen. Worse, it
    RECURS — a checkout with a different `core.autocrlf`, a new `.gitattributes` line,
    an editor that rewrites on save. Pinning the new value would have fixed one
    instance of a class.

    So line endings and a BOM are stripped before hashing. Both are invisible to
    `_read`, which parses with `utf-8-sig`, so two files that this loader cannot tell
    apart must not have different identities.

    ⚠ THIS IS NOT §4d's CANONICAL-JSON CONTRACT RETURNING. That was retired because
    RECORD identity needed a reproducible digest over a data structure, and git had
    already content-addressed the thing being judged. This hashes BYTES, as before —
    it merely declines to treat two encodings of one byte sequence as two files. No
    key order, no separators, nothing to reproduce.
    """
    raw = path.read_bytes()
    if raw.startswith(codecs.BOM_UTF8):
        raw = raw[len(codecs.BOM_UTF8):]
    raw = raw.replace(b'\r\n', b'\n').replace(b'\r', b'\n')
    return hashlib.sha256(raw).hexdigest()


# ⭐ The opening review cadence for a harness loop break, in days. Tim, 2026-09-08:
# "one month increments at least to start". A constant here and NOT in policy.v1.json on
# purpose — that file lives in the CONSUMER's tree, and the gated party must not be able to
# widen the window on its own exemptions.
MAX_CARVE_DAYS = 31


class Config:
    """Both config files plus the sha that identifies them together.

    ``config_sha`` covers BOTH files: a verdict is judged under the thresholds AND
    the type registry in force, so a change to either moves the bar. Recording one
    and not the other would let half the policy shift invisibly.

    ⚠⚠ IT WAS CALLED ``policy_sha`` UNTIL 2026-08-25, AND THE NAME WAS A LIE THIS
    VERY PARAGRAPH ALREADY CONTRADICTED. The text said "covers BOTH files"; the name
    said it digests one. ZeroParadox edited only ``required.v2.json``, watched the
    value move, and correctly reported that a field named for the policy file cannot
    answer "which policy file is deployed".

    ⚠ The name had already misled its own author: the registry-move handover told
    ZeroParadox to expect ``policy_sha`` unchanged across the move, AS a policy-file
    digest. That was wrong twice — once for line endings, once because it is a
    composite. A name that misleads the person who wrote it will mislead everyone.

    ⚠ RETIRED, NOT REDEFINED, following ``subjects[].sha256`` -> ``git_blob_id``: the
    same defect and the same fix. Redefining a name in place leaves every prior reader
    holding a meaning nobody will ever correct.
    """

    def __init__(self, policy_path, required_path):
        self.policy_path = Path(policy_path)
        self.required_path = Path(required_path)
        self.policy = _read(self.policy_path, "policy")
        self.required = _read(self.required_path, "required")
        # ⭐⭐ HARNESS-OWNED, AND DELIBERATELY NOT BESIDE THE OTHER TWO. `policy` and
        # `required` live in the CONSUMER's tree (ZPLEDGER_CONFIG). This file lives in THIS
        # repo, resolved from `__file__` so no env var can point it at the gated party's
        # checkout. Tim, 2026-09-08: circular-gate management leaves the consumer's hands.
        # ⚠ A break NARROWS a gate, so it is the one thing the gated party must not author —
        # `scope_exclude` is already the harness's call in the tenancy contract *because
        # carving is deciding*. Written in their registry it is a rule they can edit; written
        # here it is unrepresentable from that side.
        self.loopbreaks_path = Path(
            os.environ.get("ZPLEDGER_LOOPBREAKS")
            or Path(__file__).resolve().parents[1] / "config" / "loopbreaks.v1.json")
        self.loopbreaks = (_read(self.loopbreaks_path, "loopbreaks")
                           if self.loopbreaks_path.is_file() else {"breaks": {}})
        self._validate_loopbreaks()
        self._validate()
        self.config_sha = hashlib.sha256(
            # ⚠ THE LOOP-BREAK FILE IS IN THE HASH. A carve changes what every gate
            # examines; leaving it out would let the bar move while `config_sha` swore
            # nothing had, and every record pins that sha as its provenance.
            (_sha(self.policy_path) + _sha(self.required_path)
             + (_sha(self.loopbreaks_path) if self.loopbreaks_path.is_file() else "")
             ).encode()).hexdigest()

    # -- schema checks, because a malformed policy must not half-apply ---------

    def _validate(self) -> None:
        p, r = self.policy, self.required
        if p.get("schema") != POLICY_SCHEMA:
            raise ConfigError(f"policy schema must be {POLICY_SCHEMA!r}, got {p.get('schema')!r}")
        if r.get("schema") != REQUIRED_SCHEMA:
            raise ConfigError(f"required schema must be {REQUIRED_SCHEMA!r}, got {r.get('schema')!r}")
        if not isinstance(p.get("actions"), list) or not p["actions"]:
            raise ConfigError("policy.actions must be a non-empty list")
        if not isinstance(p.get("agreement", {}).get("min_passes"), int):
            raise ConfigError("policy.agreement.min_passes must be an integer")
        if not isinstance(p.get("supersede", {}).get("max_depth"), int):
            raise ConfigError("policy.supersede.max_depth must be an integer")
        # ⭐⭐ REFUSE ON A MISSING POLICY-GRADE KEY, added 2026-09-07. This file's own
        # header has always said the bar "must never fall back to a built-in default,
        # because a built-in default is a second copy of the policy and the weaker one
        # is the copy nobody notices" — and that was enforced for the WHOLE FILE and
        # never for an INDIVIDUAL KEY. `push.bar` ran as an invisible built-in for
        # THREE DAYS, was "fixed" in the file only the tests load, and was found again
        # a day later because the live server reads a different one. Two discoveries
        # of one defect. `min_passes` and `max_depth` above are the model: no built-in
        # at all, raise if unset.
        #
        # ⛔⛔ THE LIST IS DELIBERATELY NOT ALL THREE KEYS THAT WERE DISCLOSED.
        # `migration.v16_evidence_required` is ABSENT FROM IT ON PURPOSE, and adding
        # it would be a real regression, not extra safety:
        #
        #   push.bar                        absent -> tip_green   PERMISSIVE
        #   coverage.require_complete       absent -> False       PERMISSIVE
        #   migration.v16_evidence_required absent -> True        STRICT
        #
        # Absence is only a defect where absence is the LOOSE direction. For V16,
        # deleting the key is how the cutover ENDS — `test_deleting_the_key_re_arms_
        # the_rule` pins that removal re-arms the rule, and `test_the_shipped_policy_
        # relaxes_nothing` pins that the shipped policy carries NO `migration` block
        # precisely so that leaving a live relaxation behind turns the suite red.
        # Requiring the key would force that block back into every policy file and
        # convert a safe, intended, terminal absence into a fatal one.
        #
        # ⚠ A TYPO IS STILL NOT REFUSED HERE, and that asymmetry is deliberate: an
        # unknown `push.bar` falls back to `every_commit`, the STRICTER bar. Missing
        # was the loose direction; misspelt is already the safe one.
        for dotted, block, key, kind, what in (
                ("push.bar", "push", "bar", str,
                 "what may be published: whether every commit in a range is judged, "
                 "or only the tip"),
                ("coverage.require_complete", "coverage", "require_complete", bool,
                 "whether a step may report SATISFIED having examined almost none of "
                 "its declared scope"),
        ):
            node = p.get(block)
            if not isinstance(node, dict) or key not in node:
                # ⚠ Kept OUT of the f-string: a backslash inside an f-string expression is
                # Python 3.12+ syntax, and the Evidence Currency README promises 3.11. Measured
                # 2026-12-14: CI on 3.11 failed to import this module at all.
                _TODAYS_VALUE = {"push.bar": '"tip_green"'}
                raise ConfigError(
                    f"policy.{dotted} is not set. It governs {what}. Its built-in "
                    f"fallback is the PERMISSIVE direction, so an absent key quietly "
                    f"buys the looser rule — write the value you are actually running "
                    f"under into the policy file. To keep today's behaviour exactly, "
                    f"set it to "
                    f"{_TODAYS_VALUE.get(dotted, 'false')}.")
            # ⚠ `False` IS A CONFIGURED VALUE. A truthiness test here would refuse the
            # very value coverage.require_complete actually holds.
            if not isinstance(node[key], kind) or isinstance(node[key], bool) != (kind is bool):
                raise ConfigError(
                    f"policy.{dotted} must be {kind.__name__}, got {node[key]!r}")

        mig = p.get("migration")
        if mig is not None:
            if not isinstance(mig, dict):
                raise ConfigError("policy.migration must be an object")
            for key, val in mig.items():
                if not key.startswith("_") and not isinstance(val, bool):
                    # ⚠ A relaxation misspelt as the string "false" is TRUTHY, and a
                    # relaxation that silently reads as ON is the one failure this block
                    # must not have. Refuse the config outright rather than guess.
                    raise ConfigError(
                        f"policy.migration.{key} must be a boolean, got {val!r} — a "
                        f"relaxation written as a string reads as ON, which is the "
                        f"wrong direction to be wrong in")
        types = r.get("types")
        if not isinstance(types, dict) or not types:
            raise ConfigError("required.types must be a non-empty object")
        for name, spec in types.items():
            if not isinstance(spec, dict):
                raise ConfigError(f"required.types[{name!r}] must be an object")
            fam = spec.get("family")
            if fam not in FAMILIES:
                raise ConfigError(
                    f"required.types[{name!r}].family must be one of {FAMILIES}, got {fam!r}")

            # ⚠⚠ SHAPE-CHECK EVERY FIELD THE CODE READS. A config is data read LIVE
            # while the code that understands it needs a RESTART, so a value this build
            # predates would otherwise surface as a TypeError from inside fnmatch --
            # naming neither the file nor the field, and indistinguishable from the
            # server being down to any caller that swallows errors.
            for field in ("when", "module"):
                val = spec.get(field)
                if val is not None and not isinstance(val, str):
                    raise ConfigError(
                        f"required.types[{name!r}].{field} must be a string, got "
                        f"{type(val).__name__}. If this config was written for a newer "
                        f"build, RESTART the ledger rather than editing it back.")
            for field in ("scope", "switches", "scope_exclude"):
                val = spec.get(field)
                if val is None:
                    continue
                if isinstance(val, str):
                    val = [val]
                if not isinstance(val, list) or not all(
                        isinstance(x, str) and x for x in val):
                    raise ConfigError(
                        f"required.types[{name!r}].{field} must be a string or a list "
                        f"of non-empty strings, got {val!r}. If this config was written "
                        f"for a newer build, RESTART the ledger rather than editing it "
                        f"back — the config is read live and the code is not.")
            acts = spec.get("actions")
            if acts is not None and not (isinstance(acts, list) and all(
                    isinstance(x, str) for x in acts)):
                raise ConfigError(
                    f"required.types[{name!r}].actions must be a list of action names, "
                    f"got {acts!r}")

    # -- the values the rest of the system compares against -------------------

    @property
    def min_passes(self) -> int:
        return int(self.policy["agreement"]["min_passes"])

    @property
    def panel_min_threshold(self) -> int:
        """The smallest threshold a `panel` record may claim. Default 2.

        ⭐ DEFAULTED RATHER THAN REQUIRED, DELIBERATELY, AND THE DIRECTION IS THE ARGUMENT. An
        absent `policy.panel` block must not make the floor 1 — that would let a single agent
        record a "panel" and is exactly what V3 was written to stop. So the default is the SAFE
        value and raising it is the deliberate act, which is the same choice `_strip_rationale`
        makes with a denylist: an unconfigured case trips rather than passes.

        ⚠ AND IT IS A FLOOR, NOT THE VALUE. The threshold that APPLIED is on the record, so a
        later edit here cannot re-interpret a stored verdict; this only refuses a record claiming
        less than the fleet permits. Two objects, two homes — the freeze lesson applied before it
        cost anything.
        """
        raw = (self.policy.get("panel") or {}).get("min_threshold")
        try:
            floor = int(raw)
        except (TypeError, ValueError):
            return 2
        # ⛔ A CONFIGURED 1 IS REFUSED AS FIRMLY AS AN ABSENT BLOCK. Policy may tighten this and
        # may not open the hole the value exists to close.
        return floor if floor >= 2 else 2

    def paths(self) -> dict:
        """The resolved locations of both config files, and how they were chosen.

        ⚠ `config_sha` answers "are we reading the same bytes?"; this answers "from
        where?". They are different questions and only the first one had an answer.
        """
        return {"policy_path": str(self.policy_path),
                "required_path": str(self.required_path),
                "config_source": (
                    f"ZPLEDGER_CONFIG={os.environ['ZPLEDGER_CONFIG']}"
                    if os.environ.get("ZPLEDGER_CONFIG") else
                    "per-file ZPLEDGER_POLICY/ZPLEDGER_REQUIRED"
                    if (os.environ.get("ZPLEDGER_POLICY")
                        or os.environ.get("ZPLEDGER_REQUIRED")) else
                    "the ledger's own config/ — the last-resort location, and NOT "
                    "where §7 says the bar belongs")}

    @property
    def registry_sha(self) -> str:
        """The identity of the TYPE REGISTRY alone — not the composite `config_sha`.

        ⚠⚠ SCOPE LIVES IN THE REGISTRY, so freezing scope means freezing THIS. It is
        deliberately separate from `config_sha`, which also covers `policy.v1.json`:
        raising a threshold or flipping a migration switch must not read as "the scope
        moved", or the freeze cries wolf and gets ignored — and a freeze people ignore
        is worse than none, because it still reads as protection.
        """
        return _sha(self.required_path)

    @property
    def session_state_paths(self) -> frozenset:
        """Repo-relative paths that are SESSION STATE and can never be a verdict SUBJECT.

        ⛔⛔ WHY A READER HERE AT ALL — `RATCHET-2`, reported by ZeroParadox 2026-09-18, and it
        BLOCKED A REAL PUSH FOR SIX COMMITS. The changed-path ratchet demands a verdict at the new
        bytes of every changed path in scope. `gate_round.json` is session state: the subject fence
        refuses UNCONDITIONALLY to let anyone record a verdict about it. So a commit touching it
        made `can_push` owe a `check_encoding` signature **that no caller is permitted to record**,
        and the remedy the refusal printed — *"run each step over the paths named and record"* —
        could not be executed by anyone. A gate whose stated remedy is structurally impossible is
        worse than one that simply refuses: it sends the caller to do work the system will reject.

        ⚠ THE SAME SHAPE AS THE V11 ITEM FILED BESIDE IT: a rule correct about its own question,
        applied against the wrong object. The ratchet asked "has this path been judged?" of a path
        that is definitionally unjudgeable.

        ⭐ IT READS THE CONSUMER'S OWN DECLARATION RATHER THAN CARRYING A COPY, and that is the
        whole point. `tools/verify/session_state.txt` lives in the directory this config already
        reads, its header states the format (repo-relative, one per line, EXACT MATCH, no globs,
        no directories) and says it is *"offered as the place the other three collapse ONTO, not as
        a fifth copy."* gitRobot declares the same set three times (`_SESSION_STATE`, `_ARC_STATE`,
        `_EXPECTED_LOCAL`); this makes the ledger a READER of the consumer's list, not a fourth
        declarer. ⛔ Do not inline these names here — a copy in this file is exactly what the
        consumer's header asks nobody to make.

        ⚠ EXACT MATCH IS LOAD-BEARING and is their rule, not a simplification of it: their header
        records that `vendored.is_vendored` once matched `/Vendored/` at any depth, which exempted
        a whole directory from four checkers. A loose match here would be a self-exemption route.

        ⚠ ABSENT FILE = EMPTY SET, NOT AN ERROR. The list is the consumer's, and a consumer that
        has no session state is a legitimate configuration. Absence widens the ratchet (more paths
        are owed), which fails CLOSED — the safe direction.
        """
        path = self.required_path.parent / "session_state.txt"
        try:
            raw = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return frozenset()
        out = set()
        for line in raw.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                out.add(line)
        return frozenset(out)

    @property
    def registry_scope_digest(self) -> str:
        """The identity of what the registry ENFORCES, with rationale stripped out.

        ⛔⛔ WHY THIS EXISTS, MEASURED 2026-09-18 ON THE CONSUMER'S OWN REGISTRY. `registry_sha`
        hashes the FILE, so **812 bytes of added rationale moved the freeze while enforcement
        stayed byte-identical**:

            file sha      66d088e536d2 -> 9be58fb9e626     MOVED
            scope digest  d168b82b4783 -> d168b82b4783     IDENTICAL

        ⚠⚠ `convergence_bar` ALREADY MAKES THIS ARGUMENT AND STOPPED ONE LEVEL TOO HIGH: *"raising
        a threshold or flipping a migration switch must not read as 'the scope moved', or the
        freeze cries wolf and gets ignored — and a freeze people ignore is worse than none,
        because it still reads as protection."* That split `registry_sha` from `config_sha` —
        registry FILE from policy FILE — and stopped. Inside the registry the same collapse
        survived, and this project writes long rationale into that exact file: the 2026-09-18
        strike carried ~2.7KB of it on a single step. A freeze keyed on the file would have broken
        on that edit, for a change that altered no rule.

        ⭐ IT IS A DENYLIST (strip `_`-prefixed keys), NOT AN ALLOWLIST OF ENFORCEMENT FIELDS, AND
        THE DIRECTION IS THE WHOLE POINT. An allowlist silently ignores a field added LATER, so a
        genuine new rule would move nothing and the freeze would hold while the rules changed —
        failure in the direction nobody checks. The denylist's failure mode is a new non-`_`
        documentation field tripping the bar, which is visible and recoverable. **Fail toward
        noticing.** ⚠ Verified 2026-09-18 that `_`-prefix means rationale in this registry and
        nothing reads those keys: 17 such fields, every one prose, no reader in either repo.

        ⚠ SAME ARGUMENT AS `_sha`'s NEWLINE NORMALISATION, one level up: an identity that moves
        when nothing meaningful changed makes every reader wrong in a different direction. That
        one fixed transport; this one fixes commentary.
        """
        return _digest_enforcement(self.required)

    def scope_exclude_for(self, step: str) -> list:
        """The ONE answer to "what paths are outside this step's scope" — registry UNION carve.

        ⛔⛔ IT EXISTS BECAUSE THE CARVE WAS HALF-APPLIED FOR A DAY AND I VERIFIED IT ON THE HALF
        THAT WORKED. Measured 2026-09-27, after the ZeroParadox session reported an obligation I
        had told them was impossible:

            requirements('push')['copy_editor']['scope_exclude']   carve PRESENT
            config.required['types']['copy_editor']['scope_exclude'] carve ABSENT
            canpush._in_scope(copy_editor, '.claude/commands/copy-editor.md')  ->  True

        `requirements()` merged the loop break into its OWN returned entry; `_in_scope` read
        `config.required` directly, so the changed-path ratchet owed verdicts on a path Tim had
        signed a carve for. **Two readers of "is this in scope", one of them carrying the
        harness register and one not.**

        ⚠⚠ AND THE COMMENT AT THAT MERGE SITE ALREADY WARNED ABOUT EXACTLY THIS — *"only the
        served requirement has both"* — and records the consumer asserting three times that
        `adversary` has no `loop_break`, "each time correctly scoped to the file it could read and
        each time concluding about the system." I wrote that warning, then built a second scope
        reader that bypasses the merge, then used the served surface to tell them their correct
        report was wrong. The register is useless to any reader that does not go through it.

        ⭐ SO THE FIX IS NOT "MERGE IN TWO PLACES", IT IS ONE FUNCTION BOTH CALLERS USE. A second
        correct copy is the next divergence waiting for someone to add a third reader.

        ⛔ AND IT IS DELIBERATELY *NOT* MERGED INTO `self.required` AT LOAD TIME, which would have
        been the smaller diff: that dict must stay the registry AS WRITTEN, because
        `registry_scope_digest` and the convergence freeze hash it and compare against the
        consumer's own file. Merging a harness-side carve into it would make the freeze price a
        value that exists in no revision of their repo.
        """
        spec = (self.required.get("types") or {}).get(step) or {}
        base = set(spec.get("scope_exclude") or [])
        brk = (self.loopbreaks.get("breaks") or {}).get(step) or {}
        carve = {p for p in (brk.get("exclude") or [])
                 if isinstance(p, str) and p.strip()}
        return sorted(base | carve)

    @property
    def pin_fields(self) -> tuple:
        """`PIN_FIELDS`, reachable from a caller holding only a Config.

        ⚠ EXISTS SO NOBODY RESTATES THE NAMES. `inventory.py` deliberately imports nothing from
        `core` — it takes a config and reads it — and it has to name the excused field in the
        disclosure it renders. The two ways to get it there without this were an import that
        breaks that property, or a literal that becomes the second copy which will be wrong.
        """
        return PIN_FIELDS

    @property
    def registry_rule_digest(self) -> str:
        """What the registry RULES, with rationale AND pins stripped — the arc-length object.

        ⭐⭐ THE COMPARISON OBJECT THE ARC-END FREEZE NEEDS. Tim ruled 2026-09-26 that the freeze
        belongs at the ends of arcs, and a freeze taken at the arc's end cannot be compared
        against an object that moves every time a pin is substituted inside the arc — six times
        in the day that produced the ruling. Against THIS object those six moved nothing, and
        the one real policy change that day still moved it.

        ⛔ IT IS BLIND TO A PIN SUBSTITUTION AND THAT IS THE POINT, SO THE SCOPE DIGEST IS NOT
        RETIRED. `registry_scope_digest` stays, is still computed on every call, and is served
        beside this one — so pin churn shows up as a DISCLOSURE rather than as a blocked bar.
        ⚠ The pair is the mechanism; either half alone is a defect. This one alone is an
        exemption nobody can see; the other one alone is the bar that cried wolf six times
        before lunch.

        ⚠ WHAT THIS CANNOT DO, STATED HERE BECAUSE IT WOULD OTHERWISE BE INFERRED WRONGLY: it
        does not bound the exemption to the arc. This server cannot observe an arc boundary —
        the round counter is worktree-local by construction and dies with the worktree — so the
        re-freeze at the arc's end is a HUMAN act that `convergence_bar` names and asks for. A
        days-based or count-based proxy was considered and rejected: a control testing a proxy
        for the property is the shape that holds while the property fails.
        """
        return _digest_rules(self.required)

    @property
    def frozen_rule_digest(self):
        """The RULE DIGEST this arc was frozen against, or None.

        ⚠ A THIRD FIELD, NOT A REINTERPRETATION OF EITHER EXISTING ONE. `frozen_registry_sha` is
        a file hash, `frozen_scope_digest` is enforcement-with-pins, and this is
        enforcement-without-pins. Three distinct objects, three names — the fleet rule that two
        objects may not share a name, applied before rather than after the eleven-day
        `push_bar`/`registry_freeze` collision it was learned from.
        """
        return (self.policy.get("convergence") or {}).get("frozen_rule_digest")

    @property
    def frozen_scope_digest(self):
        """The SCOPE DIGEST this convergence run was frozen against, or None.

        ⚠ A SEPARATE FIELD FROM `frozen_registry_sha`, NOT A REINTERPRETATION OF IT. The two hold
        different objects — a file hash and an enforcement hash — and this fleet's rule is that
        two distinct objects may not share a name (see `EXIT_CODES`, and the `push_bar` /
        `registry_freeze` collision that hid a broken freeze for eleven days). Reusing the old
        field would silently re-interpret every stored value as something it is not.
        """
        return (self.policy.get("convergence") or {}).get("frozen_scope_digest")

    @property
    def frozen_registry_sha(self):
        """The registry sha this convergence run was started against, or None.

        ⚠ Tim, 2026-08-29: "no more random ass stuff getting into scope at a later
        point." Stating that as a rule makes it a convention someone remembers; putting
        the sha here makes every `progress` call check it. The mechanism is the point —
        `bar_drift` already showed that 8 of 12 green steps had earned their green
        under a registry that no longer existed, and nothing had surfaced it.
        """
        return (self.policy.get("convergence") or {}).get("frozen_registry_sha")

    @property
    def coverage_complete_required(self) -> bool:
        """Whether an in-scope path a step has NEVER examined blocks the action.

        ⚠⚠ THE POLICY CHANGE `subjects_unexamined` WAS ALWAYS WAITING FOR. `inventory`
        has counted it since 2026-08-23 and deliberately did not block, because
        refusing every action until every step covers every in-scope path is a
        decision about what a green row MEANS, not a bug fix.

        Tim made it 2026-08-25: *"every file needs a complete set of actual successful
        gate analysis.. not just this historical checkoff."*

        And the measurement that forced it: `guards` recorded a PASS over FOUR
        subjects — one .lean file and three baseline files — while declaring no scope,
        which under the strict default means it owes all 504 tracked paths. The row
        read SATISFIED. `check_prose` and `check_classes` read SATISFIED on records
        from 2026-08-23 covering ~216 of 504, still matching only because those files
        had not moved. A green row over 0.8% of a tree is the warrant-satisfied-
        while-empty defect with a rounding error instead of a zero.

        ⚠ DEFAULT FALSE, because turning it on refuses everything until the corpus is
        genuinely covered — which is the intended forcing function, but it must be a
        deliberate act with the sweep already planned, not a side effect of this
        landing. Read live like every other policy value: no restart.
        """
        return bool((self.policy.get("coverage") or {}).get("require_complete", False))

    @property
    def push_bar(self) -> str:
        """`"tip_green"` or `"every_commit"` — how a RANGE is judged.

        Tim, 2026-09-02, choosing between two stated options: **the published tip carries the
        full push bar, and every defect an intermediate honestly carries is FIXED BY THE TIP.**

        ⚠⚠ THE SECOND CLAUSE IS A REAL CONDITION, NOT A GRACE NOTE. "The tip is green" alone
        would publish a broken intermediate whose defect was never fixed at all. What
        `tip_green` forgives is a FAIL or UNDECIDED whose **indicted blobs are absent at the
        tip** — checkable only because `failing` made a FAIL say which bytes it condemns.

        ⚠ MISSING, STALE and LEGACY_IDENTITY still block at every commit. *"We never looked"*
        and *"we looked, it was broken, we fixed it"* are different facts, and only the second
        is a defect that can be fixed within a push.

        ⭐ WHY THE OLD BAR HAD TO MOVE: `every_commit` cannot express the normal shape of a
        remediation arc — a real defect at commit N, fixed at commit M, both inside one push.
        Under it that range can never be pushed commit-by-commit-green, and the only escape is
        rewriting history. `squash` does that and is remediation-only ON PRINCIPLE, because
        `can_push` justifies per-commit strictness on the grounds that intermediates are
        "fetchable, bisectable, citable forever" — so squashing satisfies the gate by destroying
        exactly what the gate protects.

        ⚠ UNKNOWN VALUES FALL BACK TO THE STRICTER BAR. A typo must not silently widen what may
        be published; `every_commit` is the safe direction to be wrong in.
        """
        raw = (self.policy.get("push") or {}).get("bar")
        value = str(raw).strip().lower() if raw is not None else "tip_green"
        return value if value in ("tip_green", "every_commit") else "every_commit"

    @property
    def forgive_inherited_published(self) -> bool:
        """Does a commit ALREADY PUBLISHED on the push target stop blocking this range?

        ⭐⭐ Tim's ruling 2026-09-25, and the case that produced it. `ce32401a` is GitHub's own
        merge commit for PR #139 — created by the remote when the PR merged, pulled in by the
        `R-BRANCH`-mandated `merge(origin/main)`, and **already an ancestor of `origin/main`**.
        Four mechanical steps read STALE there, so the gate demanded verdicts on a commit whose
        bytes the world already has. **Pushing `illustrated` publishes no new content from it.**

        ⚠⚠ THAT IS THE GRANDFATHERING CASE THE RATCHET MODEL ALREADY DESCRIBES — Tim, 2026-09-17:
        accept today's baseline, ratchet new bytes. Bytes inherited from a required merge of a
        published ref are baseline; they were authored elsewhere and this branch is not their
        publication event.

        ⛔⛔ AND IT IS **NOT** THE SAME AS FORGIVING STALE, which Tim ruled against the same week.
        The difference is what each keys on, and it is measurable on the live range:

            commit      blobs absent at tip    ancestor of origin/main
            ce32401a           141                     YES     <- inherited, already published
            69d1d979             9                      no     <- authored HERE, never judged
            3233e56f             0                      no

        A STALE forgiveness fires on the LEFT column — churn — and so cannot tell an inherited
        commit from one we wrote, never reviewed, and overwrote before pushing. This fires on
        the RIGHT column, which is PROVENANCE. `69d1d979` is exactly what the ratchet is for and
        this leaves it blocking.

        ⚠ DEFAULTS **FALSE**. A forgiveness that arrives switched on is a gate that quietly
        widened; the consumer's policy has to say so deliberately, which is also where the
        reason gets stated.
        """
        raw = (self.policy.get("push") or {}).get("forgive_inherited_published")
        return raw is True

    @property
    def push_bar_source(self) -> str:
        """`"policy"` if the bar was configured, `"default"` if nothing named it.

        ⛔⛔ THE BAR RAN ON AN INVISIBLE DEFAULT FOR THREE DAYS. Found by ZeroParadox 2026-09-05
        while a push was blocked: `can_push` reported `push_bar: "tip_green"` and they could not
        find the mechanism anywhere. They were right — **it is not in the policy the server
        reads.** I added `push.bar` to `verdictLedger/config/policy.v1.json`, which the TESTS
        load; the live server reads `ZPLEDGER_CONFIG` at ZeroParadox's `tools/verify`, and that
        file has no `push` key at all.

        ⚠⚠ So a rule governing what may be published was a hardcoded fallback, in a project
        whose first principle is CONFIG, NOT CONSTANTS — and it was undiscoverable precisely
        because it was working. A default that behaves correctly is the hardest kind to notice.

        ⭐ Reporting the SOURCE rather than only the value is what makes that findable: a reader
        asking "where is this configured" gets `default` and knows the answer is nowhere, rather
        than searching a file that will never contain it. Same reason `policy()` reports the
        PATH it loaded and not just a sha — nobody noticed the registry being served from the
        wrong repo for three days because nothing said where it came from.
        """
        return "policy" if (self.policy.get("push") or {}).get("bar") is not None else "default"

    @property
    def coverage_unbarred(self) -> list:
        """Registered steps with NO declared `min_coverage` — no bar on how much of their
        scope they must examine.

        ⚠⚠ THE COMPANION TO `coverage.require_complete`, WHICH IS ONE SWITCH FOR EVERY STEP AT
        ONCE. Measured 2026-09-07: `false` (today) means 9 gating steps read SATISFIED over
        823 in-scope paths they never examined; `true` blocks essentially everything until a
        full sweep runs. **Neither answer is the one anybody wants**, and the spread is why —
        `check_classes` sits at 220/220 and could be barred at 1.0 today for nothing, while
        `check_pov` is at 305/522 and plainly cannot.

        ⭐ So the bar is PER STEP and declared, like `approved_modules`: a step naming
        `min_coverage: 1.0` must have examined its whole scope. That turns one flip that
        blocks 823 paths into a ratchet that advances as sweeps land.

        ⛔ AND AN ABSENT BAR IS DISCLOSED, NEVER SILENT — the same rule as an absent pin.
        Requiring every step to declare one would brick the corpus on the day it shipped;
        letting absence pass unmentioned is how 823 unexamined paths came to sit under green
        rows in the first place. **Absence disclosed is not absence defaulted.**

        ⚠ A NAIVE RATCHET OFF THE RECORD STREAM WAS TRIED FIRST AND IS WRONG. "Most paths this
        step has EVER covered" flags 13 of 27 steps as regressed — `adversary` reads 14 against
        120, `rely` 5 against 73 — because the union aggregates scopes and bases that no longer
        apply. A step reviewing a rotating subset is not backsliding. The baseline has to be
        the CURRENT scope, which is what a declared bar is.
        """
        types = (self.required or {}).get("types") or self.required or {}
        if not isinstance(types, dict):
            return []
        out = []
        for step, spec in sorted(types.items()):
            if not isinstance(spec, dict):
                continue
            if spec.get("min_coverage") is None:
                out.append({"step": step,
                            "risk": "may report SATISFIED having examined any fraction of "
                                    "its declared scope"})
        return out

    @property
    def min_coverage(self) -> dict:
        """`{step: float}` for steps that declare a coverage bar. Empty until one is set."""
        types = (self.required or {}).get("types") or self.required or {}
        if not isinstance(types, dict):
            return {}
        out = {}
        for step, spec in (types or {}).items():
            if isinstance(spec, dict) and isinstance(spec.get("min_coverage"), (int, float)):
                out[step] = float(spec["min_coverage"])
        return out

    @property
    def unpinned_modules(self) -> list:
        """Steps that declare a `module` but no `approved_modules` — running unpinned.

        ⚠⚠ THE COMPANION TO V16c, AND THE REASON AN ABSENT PIN IS NOT A SILENT PERMIT. V16 pins
        a step to a PATH; `approved_modules` pins it to a set of git blob ids, so an edited
        checker cannot record until its new build is approved by a reviewable edit in the same
        history as the change.

        ⛔ Refusing every UNPINNED step would brick all twenty mechanical steps the moment this
        shipped. That is an outage, not a loud failure. So an unpinned step still records — and
        appears here, on every `policy()` call, so nobody has to read source to discover which
        tools are unconstrained. **Absence disclosed is not the same as absence defaulted.**

        ⭐ Tim, 2026-09-06: *"the 'silently can't record' is the problem. fail loudly."* Both
        halves answer that. A VIOLATED pin refuses with the offending blob and the remedy; an
        ABSENT pin is named here rather than being invisible.
        """
        types = (self.required or {}).get("types") or self.required or {}
        if not isinstance(types, dict):
            return []
        out = []
        for step, spec in sorted(types.items()):
            if not isinstance(spec, dict):
                continue
            module = spec.get("module")
            if module and not spec.get("approved_modules"):
                out.append({"step": step, "module": module,
                            "risk": "any build of this file can record for this step"})
        return out

    def _validate_loopbreaks(self) -> None:
        """Every carve must be attributed AND dated. Refused at load, not disclosed later.

        ⚠⚠ THE FIELD THAT KEEPS A CARVE HONEST IS `review_by`. Tim, 2026-09-08, on being
        offered it: *"I like the idea of having review date?"* A loop break is an EXEMPTION —
        it makes a gate examine less — and an exemption with no expiry stops being a decision
        and becomes scenery. Six months on, nobody remembers which carves are still load-
        bearing and which are scar tissue, and the register reads as "this is how it works"
        rather than "this is what we suspended and why".

        ⛔ REQUIRED, NOT DEFAULTED. An absent `review_by` is refused, because the loose
        direction here is the undated carve — exactly the shape `push.bar` had when a missing
        key fell back to the more permissive answer for three days.
        """
        breaks = (self.loopbreaks or {}).get("breaks") or {}
        if not isinstance(breaks, dict):
            raise ConfigError(
                f"{self.loopbreaks_path}: `breaks` must be an object keyed by step. "
                f"Satisfied when it maps each step name to its carve.")
        for step, brk in sorted(breaks.items()):
            if not isinstance(brk, dict):
                raise ConfigError(f"{self.loopbreaks_path}: break {step!r} must be an object. "
                                  f"Satisfied when it carries exclude/reason/decided_by/review_by.")
            missing = [k for k in ("exclude", "reason", "decided_by", "review_by")
                       if not (brk.get(k) or (isinstance(brk.get(k), list) and brk[k]))]
            if missing:
                raise ConfigError(
                    f"{self.loopbreaks_path}: break {step!r} is missing {', '.join(missing)}. "
                    f"A carve makes a gate examine LESS, so it must name what it excludes, why, "
                    f"who decided it, and the date it gets looked at again. Satisfied when all "
                    f"four are present; `review_by` is an ISO date (YYYY-MM-DD).")
            rb = str(brk.get("review_by"))
            if not (len(rb) == 10 and rb[4] == "-" and rb[7] == "-"
                    and rb.replace("-", "").isdigit()):
                raise ConfigError(
                    f"{self.loopbreaks_path}: break {step!r} has review_by={rb!r}. "
                    f"Satisfied when it is an ISO date, YYYY-MM-DD, interpreted as UTC - "
                    f"every date and timestamp on this fleet is UTC, and expiry is compared "
                    f"against the UTC date, never the machine's local one.")
            # ⭐⭐ THE CADENCE IS ENFORCED, NOT REMEMBERED. Tim, 2026-09-08: *"let's do their
            # reviews in one month increments at least to start."* Written here rather than
            # held as a habit, because a rule agreed in conversation binds only the people in
            # the conversation — and the person who writes the next carve is a fresh session
            # that never had it. A far-future date is how a dated exemption becomes an
            # undated one while still passing the field check: `review_by: 2099-01-01`
            # satisfies every rule above and expires after everyone who wrote it is gone.
            # ⚠ "AT LEAST TO START" — this is the opening cadence, not a permanent ceiling.
            # Widening it is a deliberate edit here, which is the point: the window gets
            # longer when someone decides it should, not when someone forgets to look.
            dec = str(brk.get("decided") or "")
            if len(dec) == 10 and dec[4] == "-":
                import datetime
                try:
                    span = (datetime.date.fromisoformat(rb)
                            - datetime.date.fromisoformat(dec)).days
                except ValueError:
                    span = None
                if span is not None and span > MAX_CARVE_DAYS:
                    raise ConfigError(
                        f"{self.loopbreaks_path}: break {step!r} runs {span} days "
                        f"({dec} -> {rb}), past the {MAX_CARVE_DAYS}-day review cadence. "
                        f"Satisfied when `review_by` is at most {MAX_CARVE_DAYS} days after "
                        f"`decided`; re-date the carve when it is next looked at rather than "
                        f"dating it far enough out that nobody has to.")

    @property
    def loop_breaks_expired(self) -> list:
        """Carves whose `review_by` has passed. **Disclosed, never auto-removed.**

        ⛔ AND THAT ASYMMETRY IS THE WHOLE DESIGN. Dropping a carve on its date would
        re-introduce a deadlock at an arbitrary moment — a gate that passed at 23:59 blocking
        at 00:01 with nothing in the history to explain it. That is an outage on a timer, not
        a loud failure, and it is the one shape this file's own header calls worse than the
        defect. So the break KEEPS APPLYING and says loudly that it is overdue.

        ⚠ The enforcement that IS safe happens at load: an undated carve cannot be written at
        all. The date is required; acting on it is a decision, and decisions are Tim's.
        """
        import datetime
        # THE COMPARISON IS UTC, BECAUSE EVERYTHING IT COMPARES AGAINST IS.
        # `date.today()` is the LOCAL date. Every timestamp this fleet stores carries an
        # explicit +00:00 - all 2,625 records, the refusal sidecar, every `_now()` - so a
        # local `today` would price a UTC-dated carve against a local calendar and read a
        # break as expired up to six hours early, or late, depending on the machine's zone.
        # Tim, 2026-09-09: make it blatantly obvious what timezone entries use.
        today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        out = []
        for step, brk in sorted(((self.loopbreaks or {}).get("breaks") or {}).items()):
            if not isinstance(brk, dict):
                continue
            if str(brk.get("review_by") or "") < today:
                out.append({"step": step, "review_by": brk.get("review_by"),
                            "decided": brk.get("decided"),
                            "decided_by": brk.get("decided_by"),
                            "reason": brk.get("reason"),
                            "exclude": list(brk.get("exclude") or []),
                            "risk": ("this carve is past its review date and is STILL IN "
                                     "FORCE — the gate is still examining less")})
        return out

    @property
    def undeclared_producers(self) -> list:
        """Steps that name NO `module` at all — so there is nothing for a pin to pin.

        ⚠⚠ THE BLIND SPOT IN `unpinned_modules`, AND IT IS THE LARGER POPULATION. That property
        asks "declares a module but no approved_modules", so a step declaring NO module is not
        unpinned in its eyes — it is invisible. Measured 2026-09-08 on the live registry:

            pinned (module + approved_modules)   16
            unpinned, REPORTED by that property   4
            no module at all, reported by NOBODY  9   <- of which SIX are admitted

        So `policy()` read "4 unpinned" while 13 of 29 steps had no enforceable producer pin
        and six of those gated an action. Tim, 2026-09-08: *"everything is supposed to have
        some kind of pin for marking scope."* This is the half that was never enumerated.

        ⛔ THE SAME SHAPE AS THE DEFECT IT DISCLOSES, WHICH IS WHY IT IS A SEPARATE PROPERTY
        AND NOT A WIDER FILTER. A check that reads one of two declaration routes does not
        report a smaller number — it CERTIFIES THE OTHER ROUTE CLEAN. That happened three
        times on 2026-09-08 alone: here; in `circular_gates`, whose first draft read the
        registry route and missed `adversary` and `editorial` entirely; and in the consumer's
        own `SH-3` (*"fixed ONE OF TWO routes to the same property"*). The remedy differs too,
        which is why the two lists stay distinct: an unpinned step needs its BUILD approved, a
        step here needs a PRODUCER DECLARED before a pin can exist at all.

        ⚠ DISCLOSURE, NEVER A GATE — the same rule as its companion. Refusing these would
        brick six gating steps on the day it shipped, which is an outage, not a loud failure.
        """
        types = (self.required or {}).get("types") or self.required or {}
        if not isinstance(types, dict):
            return []
        out = []
        for step, spec in sorted(types.items()):
            if not isinstance(spec, dict):
                continue
            if spec.get("module"):
                continue          # has a producer; `unpinned_modules` owns that question
            out.append({
                "step": step,
                "family": spec.get("family"),
                "risk": ("no producer is declared, so no build can be pinned and a verdict "
                         "cannot be tied to the code or brief that reached it"),
            })
        return out

    @property
    def defaulted(self) -> list:
        """Every policy setting whose key is ABSENT, so a built-in constant is in force.

        ⚠⚠ A DEFAULT THAT BEHAVES CORRECTLY IS THE HARDEST KIND TO NOTICE, and this file's own
        header forbids exactly this: *"it must NEVER fall back to a built-in default, because a
        built-in default is a second copy of the policy and the weaker of the two is the copy
        nobody notices."* That rule is enforced for the WHOLE FILE — an unloadable config serves
        UNDECIDED — and was never enforced for an INDIVIDUAL KEY. A missing key defaults in
        silence.

        ⭐ Measured 2026-09-06: `push.bar` had been an invisible default for THREE DAYS, found by
        the consumer while a push was blocked, "fixed" by adding the key to the file the TESTS
        load, and found AGAIN a day later because the LIVE server reads a different file. Two
        discoveries of one defect, because nothing enumerated what was running on a built-in.

        ⛔ `direction` IS THE FIELD THAT MATTERS AND IT IS NOT COSMETIC. `push.bar` documents
        "UNKNOWN VALUES FALL BACK TO THE STRICTER BAR… every_commit is the safe direction to be
        wrong in" — and implements that for a TYPO while a MISSING key falls back to the LOOSER
        `tip_green`. So the more likely mistake gets the more permissive treatment. Reporting the
        direction is what makes that visible without changing what anything enforces.

        ⚠ `agreement.min_passes` and `supersede.max_depth` are deliberately ABSENT from this list:
        they have no built-in at all and raise if unset, which is the behaviour every entry here
        should eventually have. They are the model, not an oversight.

        ⭐ AND AS OF 2026-09-07 TWO ENTRIES REACHED THAT MODEL. `push.bar` and
        `coverage.require_complete` now RAISE in `_validate` when absent, so on a config that
        loaded they can never appear here — this list reports them only via the `Config.__new__`
        path a unit test uses. They are KEPT rather than deleted: the disclosure is what the
        refusal is built on, and if the refusal is ever weakened the disclosure must come back
        rather than the key going quiet again.

        ⛔ `migration.v16_evidence_required` STAYS DISCLOSURE-ONLY, and that is not an oversight
        either. Its default is STRICT, and deleting the key is how a V16 cutover ENDS — making
        absence fatal would force a live `migration` block into every policy file, which is the
        exact thing `test_the_shipped_policy_relaxes_nothing` exists to prevent. **Absence is a
        defect only where absence is the loose direction.** Disclosed, never refused.

        ⚠ The `lock.*` entries are operational rather than policy and stay disclosure-only for a
        different reason: a wrong lock timeout is a performance bug, not a widening of what may
        be published.
        """
        out = []

        def note(path: str, present: bool, in_force, direction: str, why: str):
            if not present:
                out.append({"key": path, "in_force": in_force,
                            "direction": direction, "governs": why})

        note("push.bar", (self.policy.get("push") or {}).get("bar") is not None,
             "tip_green", "LOOSER than the typo fallback (every_commit)",
             "what may be published: whether every commit in a range is judged or only the tip")
        note("coverage.require_complete",
             "require_complete" in (self.policy.get("coverage") or {}),
             False, "PERMISSIVE — coverage is not enforced",
             "whether a step may report SATISFIED having examined almost none of its scope")
        note("migration.v16_evidence_required",
             "v16_evidence_required" in (self.policy.get("migration") or {}),
             True, "strict — the safe direction",
             "whether a mechanical PASS is refused without evidence naming its checker")
        for k, v in (("soft_seconds", 5), ("hard_seconds", 30)):
            note(f"lock.{k}", k in (self.policy.get("lock") or {}), v,
                 "operational, not policy", "store lock timing")
        return out

    @property
    def v16_required(self) -> bool:
        """Whether V16 REFUSES a mechanical PASS with no evidence.

        ⚠⚠ ABSENT MEANS STRICT, and that direction is the whole safety of the switch.
        A relaxation must be written down to exist, so deleting the key at the end of
        the cutover re-arms the rule rather than disarming it, and a policy file that
        predates this build is strict rather than silently permissive. It is the
        reason-less-narrowing convention again: suppression costs effort, never
        absent-mindedness.
        """
        return bool((self.policy.get("migration") or {}).get(
            "v16_evidence_required", True))

    @property
    def relaxations(self) -> list[str]:
        """Every rule currently relaxed by `policy.migration`, with its consequence.

        ⚠ Read by `status()` on EVERY call, clean or not. A migration aid that stops
        announcing itself is how a temporary relaxation becomes the permanent bar --
        the same reason `signals` prints its counts when they are zero.
        """
        out = []
        if not self.v16_required:
            out.append(
                "V16 RELAXED: a mechanical PASS may carry no `evidence`, so the ledger "
                "cannot presently tell 'the checker ran and exited 0' from 'an agent "
                "said it did'. Set policy.migration.v16_evidence_required = true (read "
                "live, no restart) once emitters pass evidence, then delete the key.")
        return out

    @property
    def max_depth(self) -> int:
        return int(self.policy["supersede"]["max_depth"])

    @property
    def actions(self) -> list[str]:
        return list(self.policy["actions"])

    @property
    def genesis(self) -> Optional[str]:
        """⛔ REMOVED AS A CONFIG VALUE — always None, and callers must not add one.

        The floor is a claim about WHEN RECORDING BEGAN, so it belongs in the
        append-only, validated, attributable stream, not in a file anyone can edit
        without a trace. `crossref` has always read it from the genesis RECORD; this
        accessor read `policy.genesis.commit` and was called by nothing, while the
        policy comment instructed readers to set exactly that. A config value that
        looks authoritative, is documented as authoritative, and is consumed by
        nothing is the two-copies defect with the weaker copy being the one a reader
        is told to edit.

        Seed the floor with `zpledger genesis <sha>`.
        """
        return None

    @property
    def signals(self) -> dict:
        return dict(self.policy.get("signals") or {})

    @property
    def lock(self) -> dict:
        """Bounded-wait numbers. ⚠ ``hard_seconds`` is coupled to the process
        supervisor's poll interval — see store.py."""
        cfg = self.policy.get("lock") or {}
        return {"soft_seconds": float(cfg.get("soft_seconds", 5)),
                "hard_seconds": float(cfg.get("hard_seconds", 30))}

    @property
    def types(self) -> dict:
        return dict(self.required["types"])

    def is_registered(self, step: str) -> bool:
        return step in self.required["types"]

    def requirements(self, action: Optional[str] = None) -> dict:
        """Which types bind for an action, and why any of them do not.

        ⚠ REQUIRED BY DEFAULT. A minimal entry ``{"family": "..."}`` is the STRICT
        one: no `actions` and no `when` means required everywhere. A narrowing
        without a `reason` is dropped and the type falls back to required — so a
        typo in an exemption fails safe rather than silently exempting.
        """
        if action is not None and action not in self.actions:
            raise ConfigError(
                f"unknown action {action!r}; policy.actions = {self.actions}")
        out: dict[str, dict] = {}
        for name, spec in self.types.items():
            entry = {"family": spec["family"], "required": True,
                     "when": None, "scope": None, "reason": None, "narrowed": False,
                     # ⚠ NOT a narrowing: `switches` makes a type STRICTER, so it
                     # costs no stated reason. The reason-less-narrowing rule exists to
                     # stop silent WEAKENING; requiring one here would price the safe
                     # direction the same as the dangerous one.
                     "switches": list(spec.get("switches") or []),
                     # ⚠ NOT a narrowing either: `module` names the file whose
                     # execution a `mechanical` verdict is claiming, so declaring it
                     # makes V16 STRICTER — from "carry some evidence" to "carry THIS
                     # module". A stated reason is the price of weakening; this is the
                     # other direction and is free.
                     #
                     # ⚠ It is OPTIONAL, and that is a graduated bar, not an oversight.
                     # With no `module` declared V16 still refuses an empty `evidence`
                     # array, which is the forgery measured on 2026-08-24; declaring it
                     # additionally pins WHICH file. A required `module` would have
                     # refused every mechanical record until every type in a registry
                     # this server does not own had been annotated — the correct
                     # implementation bricking the system, again.
                     "module": spec.get("module"),
                     # ⚠⚠ AND WHICH BUILD OF IT — the same graduation one notch further.
                     # `module` pins the PATH so V16 goes from "carry some evidence" to
                     # "carry THIS module"; `approved_modules` pins the VERSION so V16c
                     # goes from "this module" to "an APPROVED build of this module". Also
                     # free: it makes the bar stricter, never weaker.
                     #
                     # ⚠ THIS ENTRY IS AN EXPLICIT WHITELIST AND THAT IS A TRAP FOR THE NEXT
                     # FIELD. `requirements()` rebuilds each spec key by key rather than
                     # passing the registry entry through, so a key absent from THIS dict is
                     # invisible to every rule downstream no matter what the registry says.
                     # Measured 2026-09-06: V16c was written, the registry was pinned, the
                     # spec looked correct when read directly — and nothing fired, because
                     # the key never survived this function. **A validator can only enforce
                     # what this dict carries.**
                     "approved_modules": list(spec.get("approved_modules") or []) or None,
                     "scope_exclude": None}
            reason = spec.get("reason")
            actions = spec.get("actions")
            when = spec.get("when")
            # ⚠ `scope` is NOT `when`. `when` says whether the type applies at all;
            # `scope` says which paths it examines when it does. A type with a narrow
            # scope is still REQUIRED -- it simply owes coverage of fewer paths.
            scope = spec.get("scope")
            if (actions is not None or when is not None or scope is not None
                    or spec.get("scope_exclude") is not None) and not (
                    isinstance(reason, str) and reason.strip()):
                # ⚠ Reason-less narrowing is IGNORED, not honoured.
                entry["reason"] = ("narrowing ignored: no reason given, so the type "
                                   "stays required for every action")
                out[name] = entry
                continue
            if actions is not None:
                entry["narrowed"] = True
                entry["reason"] = reason
                if action is not None and action not in actions:
                    entry["required"] = False
            if when is not None:
                entry["when"] = when
                entry["narrowed"] = True
                entry["reason"] = reason
            excl = spec.get("scope_exclude")
            if excl is not None:
                entry["scope_exclude"] = [excl] if isinstance(excl, str) else list(excl)
                # ⚠ An exclusion NARROWS, so it costs a stated reason like the rest.
                entry["narrowed"] = True
                entry["reason"] = reason
            if scope is not None:
                # ⚠ A STRING OR A LIST. A checker that reads two roots had to either
                # widen its glob until it was wrong or stay unscoped; both are worse
                # than saying what it reads. Normalised here so every consumer sees a
                # list and nobody re-implements the string case.
                scope = [scope] if isinstance(scope, str) else list(scope)
                # ⚠ A narrowing, so it costs a reason like the others -- and the
                # reason-less case above already fell through to "stays required over
                # every path", which is the safe direction.
                entry["scope"] = scope
                entry["narrowed"] = True
                entry["reason"] = reason
            out[name] = entry
        # ⭐⭐ HARNESS LOOP-BREAKS, APPLIED LAST AND OVER EVERY ENTRY. Deliberately a final
        # pass rather than a branch inside the narrowing logic above: that logic has an early
        # `continue` for reason-less registry narrowing, and a break routed through it would
        # be silently dropped for a step whose REGISTRY happened to lack a reason. A carve the
        # harness decided must not depend on the gated party's paperwork.
        #
        # ⚠ It only ever ADDS exclusions. A break can never widen a gate, so a malformed or
        # over-broad entry cannot make a step examine LESS than the registry asked minus what
        # Tim carved — and `circular_gates` still reports the underlying intersection, so a
        # break silences the deadlock, never the measurement.
        for _name, _entry in out.items():
            _brk = (self.loopbreaks.get("breaks") or {}).get(_name)
            if not isinstance(_brk, dict):
                continue
            _paths = [p for p in (_brk.get("exclude") or []) if isinstance(p, str) and p.strip()]
            if not _paths:
                continue
            # ⚠ THROUGH THE ONE RESOLVER. This used to compute the union inline, and that inline
            # copy was the whole defect: `canpush._in_scope` computed scope from the RAW registry
            # and never saw a carve. See `scope_exclude_for`.
            _entry["scope_exclude"] = self.scope_exclude_for(_name)
            _entry["loop_break"] = {"exclude": sorted(set(_paths)),
                                    "reason": _brk.get("reason"),
                                    "decided": _brk.get("decided"),
                                    "decided_by": _brk.get("decided_by")}
            # ⭐⭐ THIS MERGE IS THE CROSS-BOUNDARY READ, AND IT TOOK A DAY OF FALSE ABSENCE
            # CLAIMS TO NOTICE. Named here 2026-09-22 because here is where the two halves
            # actually meet: the REGISTER lives in this repo (`config/loopbreaks.v1.json`),
            # the REGISTRY lives in the consumer's (`tools/verify/required.v2.json`), and
            # **only the served requirement has both**.
            #
            # ⛔⛔ THE CONSUMER SESSION ASSERTED THREE TIMES THAT `adversary` HAS NO
            # `loop_break`, each time correctly scoped to the file it could read and each time
            # concluding about the system. It does have one — Tim's, 2026-09-08 — and
            # `requirements()` serves it. Their own `/rely` round found the route from entirely
            # inside its own scope: call the server, read the SERVED payload, and the answer
            # names a decision recorded in a repo the caller has no access to.
            #
            # ⚠⚠ SO "I CANNOT READ THE OTHER REPO" DOES NOT ENTAIL "NO ROUTE EXISTS", and that
            # non-sequitur produced four false-absence claims in one day, in both directions.
            # The boundary is real, load-bearing, and stays — what crosses it is the RESOLVED
            # ANSWER, not the files. A caller who cannot see a register can still ask the
            # server that merges it.
            #
            # ⭐ THE DESIGN RULE THAT FOLLOWS: anything this server RESOLVES from two sources
            # must be reachable in a served payload, or one side of the boundary is left with
            # no way to check a claim about it — and a claim nobody can check is one people
            # assert. `loop_break` clears that bar; a resolution that only ever appeared in an
            # internal dict would not.

        return out


_ROOT = Path(__file__).resolve().parents[1]


def _resolve(kind: str, filename: str, local_name: str) -> Path:
    """Where a config file lives, in precedence order.

    ``ZPLEDGER_CONFIG`` names a DIRECTORY holding both files — normally
    ``<ZeroParadox>/tools/verify``, because the bar must be a reviewable diff in
    the same history as the work it gates (§7). A per-file override wins over it,
    and the ledger's own ``config/`` is the last resort.

    ⚠ THIS IS A SEARCH PATH, NOT A FALLBACK VALUE. If a location is named and the
    file is not there, the loader RAISES — it never quietly serves different
    content than the operator pointed it at. Falling back to built-in *values* is
    the forbidden thing; choosing between explicitly configured *locations* is not.
    """
    per_file = os.environ.get(f"ZPLEDGER_{kind}")
    if per_file:
        return Path(per_file)
    directory = os.environ.get("ZPLEDGER_CONFIG")
    if directory:
        candidate = Path(directory) / filename
        if not candidate.exists():
            raise ConfigError(
                f"ZPLEDGER_CONFIG names {directory}, but {filename} is not there. "
                f"The ledger serves nothing rather than reading a different copy — "
                f"two copies of the bar is the defect this arrangement exists to "
                f"prevent. Put {filename} in that directory, or unset ZPLEDGER_CONFIG "
                f"to use the ledger's own config/.")
        return candidate
    # ⚠⚠ THE LOCAL COPY IS `.sample.json`, AND THE SUFFIX IS THE POINT. Tim, 2026-09-06:
    # *"if we have local copies of those files such as required.v2.json, I really want
    # '.sample', '.test' or something appended so it's obvious when we have segregated files
    # being used that aren't what we generally would have in use in production. Duplicate names
    # not segmenting which is which is dangerous."*
    #
    # ⛔ MEASURED COST OF THE OLD NAMING, TWICE IN TWO DAYS. `verdictLedger/config/policy.v1.json`
    # and `ZeroParadox/tools/verify/policy.v1.json` were the same filename in two repos. The
    # `push.bar` key was added to the first — which only tests and this last-resort read — while
    # the LIVE server reads the second. The bar went on running as a built-in, and the consumer
    # session discovered the same defect a second time a day later, because nothing in either
    # path said which one was the bar.
    #
    # ⚠ AND THE DIRECTION IS NOT UNIFORM ACROSS THE FLEET, which is why the names have to carry
    # it: for policy and the registry MY copy is the local one and ZeroParadox's is live, but for
    # `admission.v1.json` it is the other way round — gitRobot's IS live and ZeroParadox's is read
    # by nothing. A reader who learns the rule from one file gets the other backwards.
    return _ROOT / "config" / local_name


def load(policy_path=None, required_path=None) -> Config:
    return Config(policy_path or _resolve("POLICY", "policy.v1.json",
                                       "policy.v1.sample.json"),
                  required_path or _resolve("REQUIRED", "required.v2.json",
                                            "required.v2.sample.json"))
