"""Search matches where a word starts, by default; schema warnings ride only on flagged packages.

⚠ From a prior-art trial 2026-11-22 (relayed by the reservoir session): substring matching
returned 4 of 5 "valuation" hits from "evaluation", "modal" matched "multi-modal", and an
index-wide schema warning about one package rode on every answer.
"""

from __future__ import annotations

import json

import pytest

from reservoir_core.index import ReservoirError, Store
from tests.test_index import _pkg, _ver


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "idx"
    r.mkdir()
    _pkg(r, "a", "valuations", desc="Valuations on fields", stars=1, versions=[_ver("v4.35.0")])
    _pkg(r, "b", "evals", desc="Model evaluation harness", stars=90, versions=[_ver("v4.35.0")])
    _pkg(r, "c", "mm", desc="A multi-modal agent", stars=50, versions=[_ver("v4.35.0")])
    _pkg(r, "d", "modallogic", desc="Modal logic in Lean", stars=2, versions=[_ver("v4.35.0")])
    _pkg(r, "e", "fix", desc="Fixed point theorems", stars=3, versions=[_ver("v4.35.0")])
    old = _pkg(r, "f", "legacy", desc="Old schema package", versions=[_ver("v4.35.0")])
    m = json.loads((old / "metadata.json").read_text(encoding="utf-8"))
    m["schemaVersion"] = "1.0.0"
    (old / "metadata.json").write_text(json.dumps(m), encoding="utf-8")
    return r


def _names(out):
    return [r["fullName"] for r in out["results"]]


def test_word_mode_is_the_default_and_skips_mid_word_hits(root):
    st = Store(root)
    out = st.search("valuation")
    assert out["match"] == "word" and _names(out) == ["a/valuations"]   # plural still matches


def test_a_hyphen_is_part_of_a_word(root):
    assert _names(Store(root).search("modal")) == ["d/modallogic"]


def test_substring_mode_ranks_word_starts_first_and_tags_them(root):
    out = Store(root).search("valuation", match="substring")
    # b/evals has 90 stars, but a mid-word hit ranks below a word-start hit
    assert _names(out) == ["a/valuations", "b/evals"]
    assert [r["matched_at"] for r in out["results"]] == ["word", "mid-word"]


def test_no_stemming_is_the_documented_behaviour(root):
    st = Store(root)
    assert st.search("fixpoint")["total"] == 0
    assert _names(st.search("fixed point")) == ["e/fix"]


def test_an_unknown_match_mode_is_refused(root):
    with pytest.raises(ReservoirError) as e:
        Store(root).search("x", match="fuzzy")
    assert "'word'" in e.value.satisfied_when


def test_schema_warning_rides_only_on_the_flagged_package(root):
    st = Store(root)
    clean = st.search("valuation")
    assert "schema_warnings" not in clean["index"]
    assert clean["index"]["schema_flagged"] == 1                         # never hidden
    assert all("schema_warning" not in r for r in clean["results"])
    flagged = st.search("legacy")["results"][0]
    assert "1.0.0" in flagged["schema_warning"]
    assert "1.0.0" in st.get_package("f/legacy")["schema_warning"]
    assert "schema_warning" not in st.get_package("a/valuations")
    s = st.status()
    assert s["schema_warnings"] and s["schema_flagged_packages"] == ["f/legacy"]
