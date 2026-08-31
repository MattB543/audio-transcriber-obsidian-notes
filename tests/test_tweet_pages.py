"""Tweet-page rendering contracts.

These cover the seams that broke in practice and that the rest of the suite
does not touch: the builder's return shape, the one-line invariant that lets a
card slot into the index's line-based machinery, and the CommonMark blank-line
rule that decides whether bullets below a card survive.
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from publisher import publish as P  # noqa: E402
from publisher import tweet as T  # noqa: E402

NOTE_BODY = "We're launching!\n\nSecond paragraph with a link https://example.com/x\n"


def _tweets():
    return T.parse_note(NOTE_BODY, name="The Students", handle="0xthestudents", date="2026-04-14")


def test_build_tweet_md_returns_page_and_thread():
    """The builder hands back (markdown, tweets, sidecar).

    Regression: it once returned only the markdown, so the call site's
    three-way unpack raised `ValueError: too many values to unpack` -- and
    because a str IS iterable, the failure surfaced as an unpack error rather
    than a TypeError, on every publish.
    """
    out = P._build_tweet_md(
        title="@0xthestudents - We're launching",
        description="d",
        comment="",
        source_url="https://x.com/0xthestudents/status/2044156234958508356",
        created_iso="2026-04-14",
        clipping_body=NOTE_BODY,
    )
    assert isinstance(out, tuple) and len(out) == 3, "expected (md, tweets, sidecar)"
    md, tweets, sidecar = out
    assert isinstance(md, str) and md.startswith("---")
    assert isinstance(tweets, list) and tweets, "thread must come back for the feed card"
    assert isinstance(sidecar, dict)


def test_feed_card_is_a_single_line():
    """The index inserts entries line by line, so a card must not contain a
    newline -- tweet text encodes its own as `&#10;` for exactly this reason."""
    card = T.render_feed_card(_tweets(), {"media": {}, "authors": {}}, permalink="/consuming/Slug")
    assert card, "expected a card"
    assert "\n" not in card, "a multi-line card would corrupt the index"
    assert 'data-slug="Slug"' in card, "card needs its idempotency marker"


def test_card_in_index_keeps_following_bullets_intact(tmp_path: Path):
    """A raw HTML block runs until a blank line, so a card written without one
    swallows the bullets under it and they render as literal text."""
    index = tmp_path / "index.md"
    index.write_text(
        "---\ntitle: t\n---\n\nintro\n\n## 2026\n\n### April\n\n"
        "- **[Existing](/consuming/Existing)** - already here\n",
        encoding="utf-8",
    )
    card = T.render_feed_card(_tweets(), {"media": {}, "authors": {}}, permalink="/consuming/New")
    P._update_consuming_index(
        index,
        title="@0xthestudents - We're launching",
        slug="New",
        description="d",
        entry_date=date(2026, 4, 14),
        domain="x.com",
        entry_html=card,
    )
    lines = index.read_text(encoding="utf-8").splitlines()
    i = next(i for i, ln in enumerate(lines) if "feed-tweet" in ln)
    assert lines[i + 1].strip() == "", "a card must be followed by a blank line"
    assert any("- **[Existing]" in ln for ln in lines), "existing bullet must survive"


def test_republish_converts_bullet_to_card_without_duplicating(tmp_path: Path):
    """Entries published before the feed existed are bullets; republishing must
    replace them, not leave both forms in the index."""
    index = tmp_path / "index.md"
    index.write_text(
        "---\ntitle: t\n---\n\nintro\n\n## 2026\n\n### April\n\n"
        "- **[@a - old](/consuming/Slug)** (x.com) - was a bullet\n",
        encoding="utf-8",
    )
    card = T.render_feed_card(_tweets(), {"media": {}, "authors": {}}, permalink="/consuming/Slug")
    for _ in range(3):  # idempotent across repeated republishes
        P._update_consuming_index(
            index,
            title="@a - old",
            slug="Slug",
            description="d",
            entry_date=date(2026, 4, 14),
            domain="x.com",
            entry_html=card,
        )
    text = index.read_text(encoding="utf-8")
    assert text.count('data-slug="Slug"') == 1, "exactly one card"
    assert "](/consuming/Slug)**" not in text, "the old bullet must be gone"
    assert "\n\n\n" not in text, "blank lines must not accumulate"
