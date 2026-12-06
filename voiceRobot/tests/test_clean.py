"""Cleaning: what a voice must not say, and what must survive in order."""

from voice_core.clean import clean_for_speech, sentences
from voice_core.settings import load_substitutions

SUBS, _ = load_substitutions()


def one(text, **kw):
    out = clean_for_speech(text, SUBS, **kw)
    return " ".join(out)


def test_fenced_code_is_dropped_with_a_cue_and_paragraphs_survive():
    out = clean_for_speech("First paragraph.\n\n```python\nimport os\nprint(os.sep)\n```\n\n"
                           "Second paragraph.", SUBS)
    assert out == ["First paragraph.", "Code block.", "Second paragraph."]
    assert "import" not in " ".join(out)


def test_unterminated_fence_drops_to_end():
    out = clean_for_speech("Before.\n\n```\nsecret = 1\nmore", SUBS)
    assert out == ["Before.", "Code block."]


def test_cue_can_be_silenced():
    out = clean_for_speech("A.\n\n```\nx\n```\n\nB.", SUBS, cues={"code_block": ""})
    assert out == ["A.", "B."]


def test_markdown_syntax_is_stripped():
    s = one("## Heading\n\n**bold** and *italic* and ~~gone~~ text\n\n> quoted line\n\n- item one\n- item two")
    for ch in "#*~>":
        assert ch not in s
    assert "Heading." in s and "bold and italic and gone text" in s
    assert "item one. item two." in s


def test_links_read_as_their_text_and_bare_urls_get_a_cue():
    s = one("See [the docs](https://code.claude.com/docs/en/hooks) or https://example.com/x?y=1 now.")
    assert "the docs" in s and "a link" in s
    assert "http" not in s and "example" not in s


def test_paths_hashes_and_ids_are_replaced():
    s = one(r"Edited C:\Workspace\mcp-mayhem\voiceRobot\voice_core\clean.py and /c/Users/x/y.txt "
            "at commit dae5768 in session 3f5b7bef-b30a-8f09-e22c-4f18565a3ce2.")
    assert "Workspace" not in s and "Users" not in s
    assert "dae5768" not in s and "3f5b7bef" not in s
    assert s.count("a file path") == 2 and "a hash" in s and "an id" in s


def test_relative_paths_and_file_refs():
    s = one("Look at voice_core/player.py:42 and server.py.")
    assert "player" not in s or "dot" in s
    assert ":42" not in s and "a file path" in s
    assert "server dot py" in s


def test_ordinary_words_survive():
    s = one("Use and/or here; 2026 was 1234567 people, not a deadbeef hash or a decade.")
    assert "and/or" in s and "1234567" in s and "deadbeef" in s and "decade" in s


def test_inline_code_identifiers_become_words():
    s = one("The field `last_assistant_message` is read; `dae5768abc` is a hash.")
    assert "last assistant message" in s and "a hash" in s and "`" not in s


def test_symbols_are_spelled_out():
    s = one("If x ≤ ε₀ then ⊥, and a → b with ∞ cost.")
    assert "less than or equal to" in s and "epsilon zero" in s and "bottom" in s
    assert "infinity" in s and " to b" in s
    assert "epsilon zero" in s and "epsilon zero zero" not in s


def test_tables_read_as_rows():
    s = clean_for_speech("| name | port |\n|---|---:|\n| gitRobot | 8010 |\n| voice | 8017 |", SUBS)
    assert s == ["name, port. gitRobot, 8010. voice, 8017."]


def test_emoji_markers_are_silent():
    s = one("⛔ Never do this. ⭐ Do this.")
    assert s == "Never do this. Do this."


def test_nothing_speakable_is_empty():
    assert clean_for_speech("```\nonly code\n```\n\n---\n", SUBS, cues={"code_block": ""}) == []
    assert clean_for_speech("", SUBS) == []


def test_sentences_split_for_latency():
    assert sentences("One. Two! Three? four stays with three.") == ["One.", "Two!", "Three? four stays with three."]


def test_default_table_loads_clean():
    table, problems = load_substitutions()
    assert problems == [] and len(table) > 40 and "_comment" not in table


def test_word_terms_match_whole_words_only_and_symbols_anywhere():
    from voice_core.clean import apply_substitutions
    table = {"ZP": "zee pee", "→": "to"}
    out = apply_substitutions("ZP and ZPLEDGER and aZP and ZP. a→b", table)
    assert out.count("zee pee") == 2 and "ZPLEDGER" in out and "aZP" in out
    assert "a to b" in out


def test_default_mcp_no_longer_rewrites_inside_a_longer_word():
    s = one("MCP servers and MCPs.")
    assert "M C P servers" in s and "MCPs" in s
