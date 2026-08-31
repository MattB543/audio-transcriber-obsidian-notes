"""Render an X/Twitter bookmark clipping as a thread of tweet cards.

Web clippings and tweet bookmarks are different animals. A clipping is an
article: the right presentation is a mirrored preview that fades out and points
at the source. A bookmark is a *tweet* -- short, often threaded, often carrying
an image or a video -- and truncating it at 5000 characters or dropping it into
prose loses the shape entirely. So tweets get their own page builder.

WHAT THIS PARSES
    The notes are written by `bookmarks_to_obsidian.py`, whose layout is regular:

        *Thread context (fetched from X — this bookmark is a reply):*

        > **Name** @handle          <- ancestor header; handle OUTSIDE the bold
        > text line
        >
        > more text (same ancestor -- a blank line, NOT a new tweet)
        > [image]                   <- placeholder marker, no URL available
        > ⤷ quoting **Name** @handle: text
        >
        > **Name2** @handle2        <- next ancestor starts here
        ...
        ---
        <the bookmarked tweet's text>

        > **Name @handle** · 2025-08-10   <- quoted tweet; handle INSIDE the bold
        >
        > quoted text
        > ![Image](url)

        ![Image](url) ![Image](url)       <- attached media, always last

    Ancestor boundaries are the author-header lines, NOT lone `>` lines -- a
    blank line inside one tweet also renders as `>`. The two header shapes are
    mutually exclusive (verified across all 754 publish targets), which is what
    lets a quoted tweet be told apart from the next ancestor.

    Text comes from the NOTE, never the sidecar, so Matt's edits to a note body
    are what get published.

WHAT THE SIDECAR ADDS
    `render_media` in the importer writes `media_url_https`, which for a video
    or GIF is the poster still -- there is no playable URL anywhere in the note.
    The mp4 lives in the scraped JSONL, exported by `build_tweet_media.py` to a
    sidecar keyed by tweet id. We join on the id in the note's `source:` URL and
    upgrade poster stills to real <video>. Avatars come from the same file.

    A missing or unreadable sidecar degrades to poster images and monogram
    avatars; it never blocks a publish.
"""
from __future__ import annotations

import html
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

CONTEXT_MARK = "*Thread context (fetched from X"
MORE_ABOVE = "…earlier tweets in this thread not shown"

# `> **Name** @handle` -- an ancestor. The handle sits outside the bold.
_ANCESTOR_HEAD = re.compile(r"^\*\*(?P<name>[^*]*)\*\*\s*(?:@(?P<handle>\S+))?\s*$")
# `> **Name @handle** · 2025-08-10` -- a quoted tweet. Handle inside the bold.
_QUOTED_HEAD = re.compile(r"^\*\*(?P<who>[^*]*@[^*]*)\*\*\s*·\s*(?P<date>\S+)\s*$")
_QUOTING_LINE = re.compile(r"^⤷ quoting\s+(?:\*\*(?P<name>[^*]*)\*\*)?\s*(?:@(?P<handle>\S+))?:?\s*(?P<text>.*)$")
# Alt text comes from X's `ext_alt_text` and routinely contains NEWLINES (a
# screenshot of a prompt, say), so this must not be anchored to one line.
_MEDIA_MD = re.compile(r"!\[(?P<alt>[^\]]*)\]\((?P<url>https?://[^)\s]+)\)")
_MEDIA_ONLY_LINE = re.compile(r"^\s*(?:!\[[^\]]*\]\(https?://[^)\s]+\)\s*)+$")
_PLACEHOLDER = re.compile(r"^\[(?:image|video|gif|photo)\]$", re.I)
_TWEET_ID = re.compile(r"(?:x|twitter)\.com/[^/]+/status/(\d+)")

_URL_RE = re.compile(r"https?://[^\s<>\"]+")
_HANDLE_RE = re.compile(r"(?<![\w/@])@(\w{1,15})\b")
_HASHTAG_RE = re.compile(r"(?<![\w&])#(\w+)\b")


# --------------------------------------------------------------------------- #
# model
# --------------------------------------------------------------------------- #
@dataclass
class Media:
    kind: str  # "photo" | "video" | "animated_gif" | "placeholder"
    poster: str = ""
    src: str = ""
    alt: str = ""
    w: int | None = None
    h: int | None = None


@dataclass
class Quoted:
    name: str = ""
    handle: str = ""
    date: str = ""
    text: str = ""
    media: list[Media] = field(default_factory=list)


@dataclass
class Tweet:
    name: str = ""
    handle: str = ""
    date: str = ""
    text: str = ""
    media: list[Media] = field(default_factory=list)
    quoted: Quoted | None = None
    is_bookmark: bool = False


# --------------------------------------------------------------------------- #
# sidecar
# --------------------------------------------------------------------------- #
def load_sidecar(path: Path | str | None) -> dict:
    """Load the media/author sidecar. Never raises -- returns empty on any problem."""
    if not path:
        return {"media": {}, "authors": {}}
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.info("[tweet] no media sidecar at %s; posters and monograms only", p)
        return {"media": {}, "authors": {}}
    except (OSError, ValueError) as exc:
        logger.warning("[tweet] unreadable media sidecar %s: %s", p, exc)
        return {"media": {}, "authors": {}}
    if not isinstance(data, dict):
        return {"media": {}, "authors": {}}
    return {
        "media": data.get("media") or {},
        "authors": data.get("authors") or {},
    }


# Path segment each twimg host is proxied under. See netlify.toml.
_TWIMG_HOSTS = {"pbs.twimg.com": "pbs", "video.twimg.com": "video"}

# Prefix the site proxies twimg media under; "" hotlinks twimg directly.
# publish.py overrides this from config.TWEET_MEDIA_PROXY.
MEDIA_PROXY_PREFIX = "/tw"


def proxy_url(url: str) -> str:
    """Route twimg media through our own origin.

    Firefox's strict tracking protection and the usual content blockers block
    `*.twimg.com` outright, so a hotlinked avatar or photo renders as an empty
    box -- not a broken image, just nothing. Netlify proxies `/tw/pbs/*` and
    `/tw/video/*` to the real hosts with `status = 200`, and a same-origin path
    is never blocked. Verified against the live site: byte-identical responses,
    and Range requests pass through (206 + Content-Range) so video still seeks.

    Anything that is not a known twimg host is returned untouched.
    """
    if not MEDIA_PROXY_PREFIX or not url:
        return url
    m = re.match(r"https?://([^/]+)/(.+)$", url)
    if not m:
        return url
    seg = _TWIMG_HOSTS.get(m.group(1).lower())
    if not seg:
        return url
    return f"{MEDIA_PROXY_PREFIX}/{seg}/{m.group(2)}"


def tweet_id_from_url(url: str) -> str:
    m = _TWEET_ID.search(url or "")
    return m.group(1) if m else ""


def is_tweet_clipping(fm: dict, source_url: str) -> bool:
    """A clipping is a tweet if it is tagged `twitter_bookmark` or its source is
    a status URL. The tag is the primary signal; the URL covers hand-clipped
    tweets that never went through the bookmark importer."""
    tags = fm.get("tags")
    if isinstance(tags, str):
        tags = [tags]
    if isinstance(tags, (list, tuple)):
        for t in tags:
            if str(t).strip().strip('"').lower() == "twitter_bookmark":
                return True
    return bool(tweet_id_from_url(source_url))


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #
def _strip_quote(lines: list[str]) -> list[str]:
    out = []
    for ln in lines:
        if ln.startswith("> "):
            out.append(ln[2:])
        elif ln == ">":
            out.append("")
        else:
            out.append(ln)
    return out


def _split_context(body: str) -> tuple[list[str], str]:
    """Return (context_lines_without_quote_markers, remaining_body)."""
    if CONTEXT_MARK not in body:
        return [], body
    lines = body.split("\n")
    # Drop the marker line itself, then take the blockquote up to the `---`
    # rule the importer writes after the context block.
    start = next((i for i, ln in enumerate(lines) if CONTEXT_MARK in ln), None)
    if start is None:
        return [], body
    end = None
    for i in range(start + 1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        return [], body
    ctx = [ln for ln in lines[start + 1 : end]]
    rest = "\n".join(lines[end + 1 :])
    return _strip_quote(ctx), rest


def _parse_ancestors(ctx: list[str]) -> list[Tweet]:
    """Split the context block into tweets at author-header lines."""
    out: list[Tweet] = []
    cur: Tweet | None = None
    buf: list[str] = []

    def flush():
        nonlocal cur, buf
        if cur is not None:
            cur.text = "\n".join(buf).strip("\n")
            out.append(cur)
        cur, buf = None, []

    for raw in ctx:
        ln = raw.rstrip()
        s = ln.strip()
        if MORE_ABOVE in s:
            continue
        head = _ANCESTOR_HEAD.match(s)
        # A quoted-tweet header must not be mistaken for a new ancestor.
        if head and not _QUOTED_HEAD.match(s):
            flush()
            cur = Tweet(name=(head.group("name") or "").strip(),
                        handle=(head.group("handle") or "").strip())
            continue
        if cur is None:
            continue
        q = _QUOTING_LINE.match(s)
        if q:
            cur.quoted = Quoted(
                name=(q.group("name") or "").strip(),
                handle=(q.group("handle") or "").strip(),
                text=(q.group("text") or "").strip(),
            )
            continue
        if _PLACEHOLDER.match(s):
            cur.media.append(Media(kind="placeholder", alt=s.strip("[]")))
            continue
        # A line of only placeholders, e.g. "[image] [image]".
        if s and all(_PLACEHOLDER.match(tok) for tok in s.split()):
            for tok in s.split():
                cur.media.append(Media(kind="placeholder", alt=tok.strip("[]")))
            continue
        buf.append(ln)
    flush()
    return out


def _extract_media(body: str) -> tuple[str, list[Media]]:
    """Pull every `![alt](url)` out of the body, in order.

    The importer appends attached media as a trailing line, so in the ordinary
    case this strips the tail. It is deliberately not anchored to the end
    though: 5 of the 754 notes carry alt text with embedded newlines, which
    splits the markdown across lines and leaves a literal `![` in the rendered
    text if we only look at whole lines.

    Must run AFTER the quoted tweet is lifted out, or it would also swallow the
    quoted tweet's own images.
    """
    media: list[Media] = [
        Media(kind="photo", poster=m.group("url"), alt=(m.group("alt") or "").strip())
        for m in _MEDIA_MD.finditer(body)
    ]
    text = _MEDIA_MD.sub("", body)
    # Collapse the blank lines the removal leaves behind.
    text = re.sub(r"\n{3,}", "\n\n", text).strip("\n")
    return text, media


def _extract_quoted(body: str) -> tuple[str, Quoted | None]:
    """Pull the quoted-tweet blockquote out of the body."""
    lines = body.split("\n")
    start = None
    for i, ln in enumerate(lines):
        if ln.startswith(">") and _QUOTED_HEAD.match(ln[1:].strip()):
            start = i
            break
    if start is None:
        return body, None
    end = start
    while end < len(lines) and (lines[end].startswith(">") or not lines[end].strip()):
        # stop at a blank line that is followed by a non-quote line
        if not lines[end].strip():
            nxt = next((j for j in range(end + 1, len(lines)) if lines[j].strip()), None)
            if nxt is None or not lines[nxt].startswith(">"):
                break
        end += 1

    block = _strip_quote([ln for ln in lines[start:end]])
    head = _QUOTED_HEAD.match(block[0].strip())
    who = (head.group("who") or "").strip() if head else ""
    name, _, handle = who.partition("@")
    q = Quoted(name=name.strip(), handle=handle.strip(),
               date=(head.group("date") if head else "") or "")
    rest_lines = block[1:]
    qmedia: list[Media] = []
    keep: list[str] = []
    for ln in rest_lines:
        if _MEDIA_ONLY_LINE.match(ln):
            qmedia += [
                Media(kind="photo", poster=m.group("url"), alt=m.group("alt"))
                for m in _MEDIA_MD.finditer(ln)
            ]
        else:
            keep.append(ln)
    q.text = "\n".join(keep).strip("\n")
    q.media = qmedia
    remaining = "\n".join(lines[:start] + lines[end:])
    return remaining, q


def parse_note(body: str, *, name: str, handle: str, date: str) -> list[Tweet]:
    """Parse a bookmark note into its thread, oldest first, bookmark last."""
    ctx, rest = _split_context(body)
    ancestors = _parse_ancestors(ctx)

    # Quoted tweet first -- it owns any images inside its blockquote.
    rest, quoted = _extract_quoted(rest)
    rest, media = _extract_media(rest)

    main = Tweet(
        name=name,
        handle=handle,
        date=date,
        text=rest.strip("\n"),
        media=media,
        quoted=quoted,
        is_bookmark=True,
    )
    return ancestors + [main]


# --------------------------------------------------------------------------- #
# enrichment
# --------------------------------------------------------------------------- #
def enrich(tweets: list[Tweet], tweet_id: str, sidecar: dict) -> None:
    """Upgrade poster stills to playable video, in place.

    Only the bookmarked tweet can be enriched: the sidecar is keyed by tweet id
    and we only know the id of the bookmark itself. Ancestors keep whatever the
    note gave them (usually a bare `[image]` placeholder).
    """
    entries = (sidecar.get("media") or {}).get(str(tweet_id)) or []
    if not entries:
        return
    by_poster = {e.get("poster"): e for e in entries if e.get("poster")}
    for t in tweets:
        if not t.is_bookmark:
            continue
        for m in t.media:
            e = by_poster.get(m.poster)
            if not e:
                continue
            m.kind = e.get("type") or m.kind
            m.src = e.get("src") or ""
            m.w = e.get("w")
            m.h = e.get("h")
            if e.get("alt") and not m.alt.strip():
                m.alt = e["alt"]


def author_info(handle: str, sidecar: dict) -> dict:
    return (sidecar.get("authors") or {}).get((handle or "").lower().lstrip("@")) or {}


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def _linkify(escaped: str) -> str:
    """Link URLs, @handles and #hashtags inside ALREADY-ESCAPED text."""
    def url_sub(m):
        u = m.group(0).rstrip(".,);:")
        tail = m.group(0)[len(u):]
        label = u
        if len(label) > 60:
            label = label[:57] + "…"
        return (f'<a href="{u}" class="tw-link" rel="noopener nofollow">{label}</a>{tail}')

    out = _URL_RE.sub(url_sub, escaped)
    out = _HANDLE_RE.sub(
        lambda m: f'<a href="https://x.com/{m.group(1)}" class="tw-link" rel="noopener nofollow">@{m.group(1)}</a>',
        out,
    )
    out = _HASHTAG_RE.sub(
        lambda m: f'<a href="https://x.com/hashtag/{m.group(1)}" class="tw-link" rel="noopener nofollow">#{m.group(1)}</a>',
        out,
    )
    return out


def _body_html(text: str) -> str:
    """Escaped + linkified tweet text, newlines preserved verbatim.

    X renders tweet text as ONE block with `white-space: pre-wrap` (confirmed
    off a live status page) rather than reflowing it into paragraphs. Matching
    that is both more faithful and simpler: a blank line in the tweet stays a
    blank line, and a leading `>` stays the literal character the author typed
    -- which is what greentext looks like on X itself.
    """
    text = (text or "").strip()
    if not text:
        return ""
    # Blank lines may carry stray spaces (the quoted-tweet lift leaves some
    # behind), so collapse on whitespace rather than on "\n" alone.
    text = re.sub(r"\n[ \t]*(?:\n[ \t]*)+", "\n\n", text)
    out = _linkify(html.escape(text))
    # NOT ONE literal newline may reach the page. Per CommonMark a blank line
    # ENDS a raw HTML block, so Astro would close this <div> at the first one
    # and parse the rest of the tweet as markdown -- wrapping it in <p> tags
    # that inherit the site's 1.75rem paragraph margin. `&#10;` is the same
    # character to `white-space: pre-wrap` but invisible to the block parser.
    return out.replace("\n", "&#10;")


def _avatar_html(t: Tweet, sidecar: dict) -> str:
    info = author_info(t.handle, sidecar)
    avatar = info.get("avatar")
    if avatar:
        alt = html.escape(t.name or t.handle or "", quote=True)
        return (
            f'<img class="tw-avatar" src="{html.escape(proxy_url(avatar), quote=True)}" '
            f'alt="{alt}" loading="lazy" width="48" height="48">'
        )
    # No avatar on file (an ancestor by someone outside the bookmark set):
    # a monogram keeps the row rhythm instead of collapsing the column.
    letter = html.escape((t.name or t.handle or "?").strip()[:1].upper())
    return f'<span class="tw-avatar tw-avatar-mono" aria-hidden="true">{letter}</span>'


def _media_html(media: list[Media]) -> str:
    if not media:
        return ""
    cells = []
    for m in media:
        if m.kind == "placeholder":
            cells.append(
                f'<div class="tw-media-missing">{html.escape(m.alt or "media")} not captured</div>'
            )
            continue
        alt = html.escape(m.alt or ("Video" if m.kind != "photo" else "Image"), quote=True)
        poster = html.escape(proxy_url(m.poster), quote=True)
        if m.kind in ("video", "animated_gif") and m.src:
            src = html.escape(proxy_url(m.src), quote=True)
            if m.kind == "animated_gif":
                # A GIF on X is really a silent looping mp4.
                cells.append(
                    f'<video class="tw-media-item" src="{src}" poster="{poster}" '
                    f'autoplay loop muted playsinline preload="metadata"></video>'
                )
            else:
                cells.append(
                    f'<video class="tw-media-item" src="{src}" poster="{poster}" '
                    f'controls preload="none" playsinline></video>'
                )
            continue
        if m.kind in ("video", "animated_gif"):
            # Poster still with no mp4 -- mark it so it doesn't look like a
            # broken image the reader is meant to be able to play.
            cells.append(
                f'<div class="tw-media-still"><img class="tw-media-item" src="{poster}" '
                f'alt="{alt}" loading="lazy"><span class="tw-media-badge">video</span></div>'
            )
            continue
        cells.append(
            f'<img class="tw-media-item" src="{poster}" alt="{alt}" loading="lazy">'
        )
    grid = " tw-media-grid" if len([m for m in media if m.kind != "placeholder"]) > 1 else ""
    return f'<div class="tw-media{grid}">{"".join(cells)}</div>'


def _quoted_html(q: Quoted | None) -> str:
    if q is None:
        return ""
    bits = []
    who = []
    if q.name:
        who.append(f'<span class="tw-name">{html.escape(q.name)}</span>')
    if q.handle:
        who.append(f'<span class="tw-handle">@{html.escape(q.handle)}</span>')
    if q.date:
        who.append(f'<span class="tw-date">{html.escape(q.date)}</span>')
    if who:
        bits.append(f'<div class="tw-head">{"".join(who)}</div>')
    body = _body_html(q.text)
    if body:
        bits.append(f'<div class="tw-text">{body}</div>')
    bits.append(_media_html(q.media))
    inner = "".join(b for b in bits if b)
    if not inner:
        return ""
    return f'<blockquote class="tw-quote">{inner}</blockquote>'


def _tweet_html(
    t: Tweet, sidecar: dict, *, source_url: str = "", permalink: str = ""
) -> str:
    info = author_info(t.handle, sidecar)
    name = t.name or info.get("name") or (f"@{t.handle}" if t.handle else "")
    head = [_avatar_html(t, sidecar)]
    # Name + badge are wrapped together so the focused tweet can stack the
    # handle underneath them the way X's status page does, while thread
    # context keeps them on one line like X's conversation rows.
    who = []
    if name:
        badge = (
            '<span class="tw-verified" title="Verified">✓</span>'
            if info.get("verified")
            else ""
        )
        who.append(
            f'<span class="tw-nameline"><span class="tw-name">{html.escape(name)}</span>{badge}</span>'
        )
    if t.handle:
        who.append(
            f'<a class="tw-handle" href="https://x.com/{html.escape(t.handle, quote=True)}" '
            f'rel="noopener nofollow">@{html.escape(t.handle)}</a>'
        )
    meta = ""
    if t.date:
        d = html.escape(t.date)
        # In the feed the date is the entry's permalink; on the entry's own
        # page it points back at the tweet on X.
        href = permalink or (source_url if t.is_bookmark else "")
        rel = "" if permalink else ' rel="noopener nofollow"'
        meta = (
            f'<a class="tw-date" href="{html.escape(href, quote=True)}"{rel}>{d}</a>'
            if href
            else f'<span class="tw-date">{d}</span>'
        )
    head.append(f'<div class="tw-head"><div class="tw-who">{"".join(who)}</div>{meta}</div>')

    # X's STATUS page (not its timeline) puts the avatar beside the name only,
    # and runs the text, media and quote across the card's full width beneath
    # -- so the body has equal margins on both sides instead of being indented
    # into a column. Header row first, then full-width content.
    parts = []
    body = _body_html(t.text)
    if body:
        parts.append(f'<div class="tw-text">{body}</div>')
    parts.append(_media_html(t.media))
    parts.append(_quoted_html(t.quoted))

    cls = "tw-tweet tw-bookmark" if t.is_bookmark else "tw-tweet"
    return (
        f'<article class="{cls}">'
        f'<div class="tw-head-row">{head[0]}{head[1]}</div>'
        f'{"".join(p for p in parts if p)}</article>'
    )


VISIBLE_WHEN_COLLAPSED = 3


def toggle_html() -> str:
    """The "Show full tweets" control.

    A bare checkbox plus CSS -- the compressed view needs no JavaScript. The
    styles hang off `article:has(.tw-full-input:not(:checked))` rather than a
    sibling combinator, so the control works wherever it sits in the document:
    beside the thread on a tweet page, or once at the top of the /consuming
    feed governing every card below it.

    Layout.astro adds a small script purely to REMEMBER the choice across
    pages; the toggle itself does not depend on it.
    """
    return (
        '<input type="checkbox" id="tw-full" class="tw-full-input" checked>'
        '<label class="tw-full-label" for="tw-full">'
        '<span class="tw-box" aria-hidden="true"></span>'
        '<span class="tw-full-text">Show full tweets</span>'
        "</label>"
    )


def render_feed_card(
    tweets: list[Tweet],
    sidecar: dict,
    *,
    permalink: str,
) -> str:
    """One card for the /consuming feed: the bookmarked tweet, nothing else.

    Thread context stays on the entry's own page -- inlining 754 full threads
    into one feed would be unreadable and enormous. The date links to that page
    rather than to x.com, so the card doubles as the entry's permalink.

    `data-slug` is the idempotency marker the index updater matches on when
    replacing an entry, mirroring what `](/consuming/<slug>)` does for a bullet.
    """
    if not tweets:
        return ""
    slug = permalink.rstrip("/").rsplit("/", 1)[-1]
    card = _tweet_html(tweets[-1], sidecar, source_url="", permalink=permalink)
    return (
        f'<div class="feed-tweet" data-slug="{html.escape(slug, quote=True)}">{card}</div>'
    )


def render_thread(
    tweets: list[Tweet],
    sidecar: dict,
    *,
    source_url: str = "",
    with_toggle: bool = True,
) -> str:
    """Render the thread, collapsing the middle when it runs long.

    The bookmarked tweet is ALWAYS visible -- it is the reason the page exists,
    so it must never be the thing hidden behind the toggle. With a long thread
    we therefore show the first two ancestors, fold everything between them and
    the bookmark into a <details>, and leave the bookmark below it. Three tweets
    visible either way.

    <details>/<summary> means the toggle is native HTML: no JavaScript, works
    with JS disabled, and the hidden text is still in the DOM for search.
    """
    if not tweets:
        return ""

    def wrap(inner: str) -> str:
        # The checkbox must PRECEDE the thread: the compressed styles hang off
        # `.tw-full-input:not(:checked) ~ .tw-thread`, and `~` only reaches
        # later siblings.
        toggle = toggle_html() if with_toggle else ""
        return f'<div class="tw-wrap">{toggle}<div class="tw-thread">{inner}</div></div>'

    if len(tweets) <= VISIBLE_WHEN_COLLAPSED:
        return wrap("".join(_tweet_html(t, sidecar, source_url=source_url) for t in tweets))

    head = tweets[: VISIBLE_WHEN_COLLAPSED - 1]
    hidden = tweets[VISIBLE_WHEN_COLLAPSED - 1 : -1]
    tail = tweets[-1:]

    parts = [_tweet_html(t, sidecar, source_url=source_url) for t in head]
    n = len(hidden)
    label = "1 more tweet" if n == 1 else f"{n} more tweets"
    parts.append(
        '<details class="tw-more">'
        f'<summary class="tw-more-summary"><span>Read {label}</span></summary>'
        '<div class="tw-more-body">'
        + "".join(_tweet_html(t, sidecar, source_url=source_url) for t in hidden)
        + "</div></details>"
    )
    parts += [_tweet_html(t, sidecar, source_url=source_url) for t in tail]
    return wrap("".join(parts))
