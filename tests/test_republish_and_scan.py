"""Republishing a page that is already live, and the cost of a scan.

Two failures this pins down:

  - A republish that failed, or that rendered exactly the page already on the
    site, used to DELETE the tracked page. That left the site repo dirty, and a
    dirty repo makes the publisher refuse every later publish.
  - A scan used to resolve every ledger entry's path once per published file
    and re-read every note, over a minute of CPU per poll at ~800 entries.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

import config
from publisher import publish as publish_mod
from publisher import watcher as watcher_mod
from publisher.publish import publish_clipping, publish_note
from publisher.watcher import (
    BlockedLedger,
    PublishedLedger,
    run_once,
    scan_for_publishable,
)
from tests.test_clippings import _git, _make_clipping, tmp_env  # noqa: F401
from tests.test_publisher import _make_transcript


def _status(env) -> str:
    return _git(["status", "--porcelain"], cwd=env.site).stdout.strip()


def _head(env) -> str:
    return _git(["rev-parse", "HEAD"], cwd=env.site).stdout.strip()


def _clipping(env, body: str) -> Path:
    return _make_clipping(env.clippings_dir, "live_clip", title="Live clip", body=body)


def _note(env, body: str) -> Path:
    src = _make_transcript(env.transcript_dir, "live_note", frontmatter_publish=True)
    text = src.read_text(encoding="utf-8")
    src.write_text(text.rstrip("\n") + f"\n\n{body}\n", encoding="utf-8")
    return src


KINDS = {"clipping": (_clipping, publish_clipping), "note": (_note, publish_note)}


def _failing(step: str):
    """Patch exactly one git step (add / commit / push) to fail."""
    if step == "push":
        real_ok = publish_mod._git_ok

        def fake_ok(args, cwd):
            if args and args[0] == "push":
                return subprocess.CompletedProcess(["git", *args], 1, "", "simulated")
            return real_ok(args, cwd)

        return patch.object(publish_mod, "_git_ok", side_effect=fake_ok)

    real = publish_mod._git

    def fake(args, cwd):
        if args and args[0] == step:
            raise subprocess.CalledProcessError(1, ["git", *args], "", "simulated")
        return real(args, cwd)

    return patch.object(publish_mod, "_git", side_effect=fake)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("step", ["add", "commit", "push"])
def test_failed_republish_restores_the_live_page(tmp_env, kind, step):  # noqa: F811
    make, publish = KINDS[kind]
    first = publish(make(tmp_env, "version one"))
    assert first["status"] == "published", first
    page, before, head = first["site_path"], first["site_path"].read_bytes(), _head(tmp_env)

    src = make(tmp_env, "version two")
    with _failing(step):
        failed = publish(src, existing_slug=first["slug"])

    assert failed["status"] == "error", failed
    assert page.read_bytes() == before
    assert _status(tmp_env) == ""
    assert _head(tmp_env) == head

    # The next pass goes through: nothing is left blocking it.
    retried = publish(src, existing_slug=first["slug"])
    assert retried["status"] == "published", retried
    assert "version two" in page.read_text(encoding="utf-8")


def test_failed_copy_restores_the_live_page(tmp_env):  # noqa: F811
    first = publish_clipping(_clipping(tmp_env, "version one"))
    before = first["site_path"].read_bytes()

    def half_copy(_src, dst):
        Path(dst).write_text("half a pa", encoding="utf-8")
        raise OSError("disk full")

    with patch.object(publish_mod.shutil, "copy2", side_effect=half_copy):
        failed = publish_clipping(
            _clipping(tmp_env, "version two"), existing_slug=first["slug"]
        )
    assert failed["status"] == "error", failed
    assert first["site_path"].read_bytes() == before
    assert _status(tmp_env) == ""


def test_edit_that_does_not_change_the_page_is_a_no_op(tmp_env, monkeypatch):  # noqa: F811
    """Editing past the preview cut-off changes the hash but not the page."""
    monkeypatch.setattr(config, "CLIPPING_PREVIEW_CHARS", 60)
    opening = "A sentence that fills the preview. " * 6
    _clipping(tmp_env, opening + "old ending")
    ledger = PublishedLedger(path=tmp_env.ledger_path)
    scan = dict(
        transcript_dir=tmp_env.transcript_dir,
        clippings_dir=tmp_env.clippings_dir,
        ledger=ledger,
    )
    (first,) = run_once(**scan)
    head = _head(tmp_env)

    src = _clipping(tmp_env, opening + "NEW ending")
    assert scan_for_publishable(**scan) == [src]
    (second,) = run_once(**scan)

    assert second["status"] == "published", second
    assert second["commit_sha"] == head and _head(tmp_env) == head
    assert first["site_path"].exists() and _status(tmp_env) == ""
    # The new hash is on record, so the watcher does not come back to it.
    assert scan_for_publishable(**scan) == []


class TestLedgerLookup:
    def _ledger(self, tmp_path: Path, n: int) -> tuple[PublishedLedger, list[Path]]:
        ledger = PublishedLedger(path=tmp_path / "ledger.json")
        sources = [tmp_path / f"{i}.md" for i in range(n)]
        for i, s in enumerate(sources):
            ledger.mark_published(
                f"slug-{i}", site_path=tmp_path / "x", commit_sha="c", source=s,
                content_hash=f"h{i}",
            )
        return ledger, sources

    def test_lookup_resolves_only_the_path_asked_about(self, tmp_path: Path):
        ledger, sources = self._ledger(tmp_path, 20)
        ledger.contains_source(sources[0])  # builds the index
        with patch.object(Path, "resolve", autospec=True, side_effect=Path.resolve) as r:
            assert ledger.hash_for_source(sources[7]) == "h7"
            assert ledger.slug_for_source(sources[19]) == "slug-19"
            assert r.call_count == 2

    def test_index_follows_new_publishes_and_reloads(self, tmp_path: Path):
        ledger, _ = self._ledger(tmp_path, 1)
        new = tmp_path / "new.md"
        assert not ledger.contains_source(new)
        ledger.mark_published("new", site_path=new, commit_sha="c", source=new)
        assert ledger.slug_for_source(new) == "new"
        ledger.path.write_text("{}", encoding="utf-8")
        ledger.load()
        assert not ledger.contains_source(new)

    @pytest.mark.skipif(os.name != "nt", reason="paths are case-sensitive here")
    def test_lookup_ignores_case_on_windows(self, tmp_path: Path):
        ledger, _ = self._ledger(tmp_path, 1)
        assert ledger.slug_for_source(tmp_path / "0.MD") == "slug-0"


class TestScanCache:
    @pytest.fixture
    def scan(self, tmp_env):  # noqa: F811
        ledger = PublishedLedger(path=tmp_env.ledger_path)
        blocked = BlockedLedger(path=tmp_env.tmp_path / "blocked.json")
        cache: watcher_mod.ScanCache = {}

        def run() -> list[Path]:
            return scan_for_publishable(
                transcript_dir=tmp_env.transcript_dir,
                clippings_dir=tmp_env.clippings_dir,
                ledger=ledger, blocked_ledger=blocked, cache=cache,
            )

        run.ledger, run.blocked = ledger, blocked
        return run

    def test_unchanged_files_are_not_read_again(self, tmp_env, scan):  # noqa: F811
        _make_clipping(tmp_env.clippings_dir, "untagged", publish=False)
        tagged = _make_clipping(tmp_env.clippings_dir, "tagged")
        assert scan() == [tagged]
        with patch.object(Path, "read_text", side_effect=AssertionError("re-read")):
            assert scan() == [tagged]

    def test_adding_the_tag_or_editing_is_noticed(self, tmp_env, scan):  # noqa: F811
        src = _make_clipping(tmp_env.clippings_dir, "clip", publish=False)
        assert scan() == []
        _make_clipping(tmp_env.clippings_dir, "clip", publish=True)
        assert scan() == [src]
        scan.ledger.mark_published(
            "clip", site_path=src, commit_sha="c", source=src,
            content_hash=watcher_mod._hash_for_source(src),
        )
        assert scan() == []  # the ledger is consulted fresh, not cached
        _make_clipping(tmp_env.clippings_dir, "clip", body="edited")
        assert scan() == [src]

    def test_blocking_applies_to_a_cached_file(self, tmp_env, scan):  # noqa: F811
        src = _make_clipping(tmp_env.clippings_dir, "clip")
        assert scan() == [src]
        scan.blocked.block(src, error="x", slug=None, commit_sha=None)
        assert scan() == []
