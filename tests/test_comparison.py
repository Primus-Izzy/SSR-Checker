import pytest

from ssr_checker import comparison as c


def test_content_match_counts_words_as_a_multiset():
    assert c.content_match("a b c d", "a b c d") == 100.0
    assert c.content_match("a b", "a b c d") == 50.0
    # "a" appears three times after rendering but only once in the server HTML
    assert c.content_match("a b", "a a a b") == 50.0


def test_content_match_is_case_and_punctuation_insensitive():
    assert c.content_match("Hello, World!", "hello world") == 100.0


def test_content_match_empty_rendered_page_is_complete():
    assert c.content_match("anything", "") == 100.0
    assert c.content_match("", None) == 100.0


def test_content_match_extra_server_text_is_not_penalised():
    assert c.content_match("a b c d e f", "a b") == 100.0


def test_missing_words_ordered_by_count():
    assert c.missing_words("a", "a b b c", limit=2) == ["b", "c"]


def test_metadata_match_and_differences():
    server = c.seo_fields("Old", {"description": "d"}, None)
    client = c.seo_fields("New", {"description": "d", "robots": "noindex"}, "https://x/")
    pct, diffs = c.metadata_match(server, client)
    assert pct == 25.0  # description matches; title, robots, canonical differ
    assert {d.field for d in diffs} == {"title", "robots", "canonical"}
    assert any("only set by JavaScript" in d.describe() for d in diffs)


def test_metadata_match_nothing_to_compare():
    assert c.metadata_match({}, {}) == (100.0, [])


def test_structured_data_ignores_key_order_and_whitespace():
    server = ['{"a": 1, "b": 2}']
    client = ['{"b":2,\n "a":1}']
    assert c.structured_data_match(server, client) == 100.0
    assert c.structured_data_match([], client) == 0.0
    assert c.structured_data_match([], []) == 100.0
    assert c.structured_data_match([], ["not json"]) == 100.0  # invalid blocks are not counted


def test_link_match_ignores_fragments_and_non_http_links():
    server = ["https://x/a", "https://x/b#top"]
    client = ["https://x/a#intro", "https://x/b", "https://x/c", "mailto:a@b.c", "javascript:void(0)"]
    assert c.link_match(server, client) == pytest.approx(66.67)
    assert c.link_match([], []) == 100.0


@pytest.mark.parametrize("content, expected", [
    (100, "server-rendered"), (90, "server-rendered"), (89.99, "partially server-rendered"),
    (50, "partially server-rendered"), (49.99, "client-rendered"), (0, "client-rendered"),
])
def test_verdict_thresholds(content, expected):
    assert c.verdict(content) == expected


def test_score_weights():
    server = {"text": "one two three four five six seven eight nine ten " * 3}
    client = dict(server)
    assert c.compare(server, client).score == 100.0
    # Only the content differs: 60 points come from the content match.
    result = c.compare({"text": "x"}, {"text": " ".join(["word"] * 30)})
    assert result.content_match == 0.0
    assert result.score == 40.0  # metadata, structured data and links have nothing to compare
    assert sum(b["points"] for b in result.breakdown().values()) == pytest.approx(result.score, abs=0.01)


def test_low_text_warning():
    result = c.compare({"text": "hi"}, {"text": "hi there"})
    assert any("only 2 visible words" in w for w in result.warnings)
