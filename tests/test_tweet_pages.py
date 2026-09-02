"""Tweet-page rendering contracts.

These cover the seams that broke in practice and that the rest of the suite
does not touch: the builder's return shape, the frontmatter the site's feed is
built from, and alt text that must never carry a literal newline.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from publisher import publish as P  # noqa: E402
from publisher import tweet as T  # noqa: E402

NOTE_BODY = "We're launching!\n\nSecond paragraph with a link https://example.com/x\n"
TWEET_URL = "https://x.com/0xthestudents/status/2044156234958508356"


def _build():
    return P._build_tweet_md(
        title="@0xthestudents - We're launching",
        description="d",
        comment="",
        source_url=TWEET_URL,
        created_iso="2026-04-14",
        clipping_body=NOTE_BODY,
    )


def test_build_tweet_md_returns_page_and_thread():
    """The builder hands back (markdown, tweets, sidecar).

    Regression: it once returned only the markdown, so the call site's
    three-way unpack raised `ValueError: too many values to unpack` -- and
    because a str IS iterable, the failure surfaced as an unpack error rather
    than a TypeError, on every publish.
    """
    out = _build()
    assert isinstance(out, tuple) and len(out) == 3, "expected (md, tweets, sidecar)"
    md, tweets, sidecar = out
    assert isinstance(md, str) and md.startswith("---")
    assert isinstance(tweets, list) and tweets
    assert isinstance(sidecar, dict)


def test_page_frontmatter_feeds_the_site_index():
    """The site builds /links-and-tweets from each page's frontmatter: `kind`
    tells it to lift the bookmarked tweet's HTML, `sourceUrl` is what a click
    opens, `created` is the sort key."""
    md, _, _ = _build()
    fm = md.split("---", 2)[1]
    assert "kind: tweet" in fm
    assert f'sourceUrl: "{TWEET_URL}"' in fm
    assert "created: 2026-04-14" in fm
    # exactly one bookmarked tweet for the feed to lift
    assert md.count('<article class="tw-tweet tw-bookmark">') == 1


def test_media_alt_text_never_contains_a_literal_newline():
    """@simonw's bookmark had 17 lines of alt text on its screenshot. Inside
    alt="..." a literal newline is legal HTML, but it breaks every tool that
    treats a card as one line (the old index did; grep still does)."""
    html = T._media_html(
        [T.Media(kind="photo", poster="https://pbs.twimg.com/media/x.png", alt="line one\n    line two\nline three")]
    )
    assert "\n" not in html, html
    assert "line one&#10;    line two&#10;line three" in html
