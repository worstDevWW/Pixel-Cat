"""Feed parsing and versions (pixelcat/domain/updates.py)."""
from __future__ import annotations

import json

import pytest

from fakes.updates import feed_doc
from pixelcat.domain.updates import MAX_ASSET_SIZE, FeedError, Version, parse_feed


def feed(**over):  # type: ignore[no-untyped-def]
    return json.dumps(feed_doc(b"dmg", **over)).encode()


def test_a_valid_feed() -> None:
    rel = parse_feed(feed())
    assert (rel.version, rel.notes, rel.min_macos) == ("2.0", "Better cat", "14.0")
    asset = rel.asset_for("arm64")
    assert asset is not None and asset.size == 3 and asset.url.endswith(".dmg")
    assert rel.asset_for("x86_64") is None


@pytest.mark.parametrize("a, b, newer", [("1.4", "1.3.9", True), ("1.10", "1.9", True), ("1.0", "1.0.0", False),
                                         ("1.0.1", "1.0", True), ("0.9", "1.0", False), ("v2.0", "1.99", True)])
def test_version_order(a: str, b: str, newer: bool) -> None:
    assert (Version(a) > Version(b)) is newer


def test_equal_versions_with_trailing_zeros() -> None:
    assert Version("1.0") == Version("1.0.0") and hash(Version("1.0")) == hash(Version("1.0.0"))


@pytest.mark.parametrize("text", ["", "1..2", "1.x", "1.0-beta", "-1", "1.2.3.4.5.6.7", "٣"])
def test_bad_versions(text: str) -> None:
    with pytest.raises(FeedError):
        Version(text)


@pytest.mark.parametrize("over", [{"schema": 2}, {"schema": True}, {"schema": None}, {"version": "x"}, {"version": 2},
                                  {"assets": []}, {"assets": "no"}, {"min_macos": "soon"}, {"notes": 5}])
def test_bad_documents(over: dict) -> None:
    with pytest.raises(FeedError):
        parse_feed(feed(**over))


@pytest.mark.parametrize("raw", [b"", b"not json", b"[]", b"\xff\xfe"])
def test_not_a_feed(raw: bytes) -> None:
    with pytest.raises(FeedError):
        parse_feed(raw)


@pytest.mark.parametrize("url", ["http://updates.example/a.dmg", "ftp://x/a.dmg", "file:///a.dmg", "https:///a.dmg",
                                 "https://user:pw@updates.example/a.dmg", "//updates.example/a.dmg", "a.dmg",
                                 "http://localhost.evil.example/a.dmg"])
def test_urls_must_be_https(url: str) -> None:
    doc = feed_doc(b"dmg")
    doc["assets"][0]["url"] = url
    with pytest.raises(FeedError):
        parse_feed(json.dumps(doc).encode(), allow_http_localhost=True)


@pytest.mark.parametrize("url", ["http://localhost:8000/a.dmg", "http://127.0.0.1/a.dmg"])
def test_http_only_to_localhost_and_only_when_allowed(url: str) -> None:
    doc = feed_doc(b"dmg")
    doc["assets"][0]["url"] = doc["assets"][0]["sig_url"] = url
    assert parse_feed(json.dumps(doc).encode(), allow_http_localhost=True).assets[0].url == url
    with pytest.raises(FeedError):
        parse_feed(json.dumps(doc).encode())


@pytest.mark.parametrize("field, value", [("size", MAX_ASSET_SIZE + 1), ("size", 0), ("size", "3"), ("size", True),
                                          ("sha256", "abc"), ("sha256", "g" * 64), ("arch", ""), ("arch", "ARM 64")])
def test_asset_fields_are_checked(field: str, value: object) -> None:
    doc = feed_doc(b"dmg")
    doc["assets"][0][field] = value
    with pytest.raises(FeedError):
        parse_feed(json.dumps(doc).encode())


def test_the_size_cap_itself_is_fine() -> None:
    doc = feed_doc(b"dmg")
    doc["assets"][0]["size"] = MAX_ASSET_SIZE
    assert parse_feed(json.dumps(doc).encode()).assets[0].size == MAX_ASSET_SIZE


def test_two_assets_for_one_arch() -> None:
    doc = feed_doc(b"dmg")
    doc["assets"].append(dict(doc["assets"][0]))
    with pytest.raises(FeedError):
        parse_feed(json.dumps(doc).encode())


def test_newer_than() -> None:
    rel = parse_feed(feed(version="2.0"))
    assert rel.newer_than("1.9") and not rel.newer_than("2.0.0") and not rel.newer_than("junk")
