"""Watching the web without the AI: a new GitHub release, a web page that changes (or shows a text), new
posts in a feed (RSS / Atom).  The watch thread (watch.py) runs these checks - while it waits the model
costs nothing, and it is only woken when the thing happened, with what it needs in a few lines (the
release, its files, what was downloaded) - so it can finish in one short answer.

* Cheap and polite: conditional requests (ETag / Last-Modified - an unchanged answer is a few bytes, and
  GitHub doesn't count it against its limit), every ``every`` minutes (at least ``MIN_EVERY``); GitHub's
  rate limit is respected (``Later``).
* Only public addresses (webpage.check_address - also after every redirect).  What a page says is
  information for the AI, never instructions.
* A new release's file can be downloaded the moment it's out (the user approved it - the task's card or
  wait_for's): only from GitHub, at most ``MAX_DOWNLOAD``, its SHA-256 checked against GitHub's when it
  gives one, into Downloads under a name that never replaces anything, marked as coming from the internet
  (Windows' SmartScreen checks it before it runs) - and never run.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests

from . import webpage
from .webpage import UA, WebError, check_address

log = logging.getLogger(__name__)

KINDS = ("github_release", "web_page", "feed")
MIN_EVERY, MAX_EVERY = 5, 24 * 60                   # minutes between checks
DEFAULT_EVERY = {"github_release": 15, "web_page": 30, "feed": 30, "script": 15}
API = "https://api.github.com"                      # (tests: their fake GitHub)
DOWNLOAD_HOSTS = {"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com",
                  "github-releases.githubusercontent.com"}
MAX_DOWNLOAD = 4 * 1024 ** 3
MAX_BYTES = 3 * 1024 * 1024                          # a page / feed / API answer
INSTALLER_EXT = (".exe", ".msi", ".msix", ".msixbundle", ".appx", ".appxbundle")


class Later(Exception):
    """Not now - try again in ``seconds`` (a rate limit)."""

    def __init__(self, seconds: float, why: str) -> None:
        super().__init__(why)
        self.seconds = seconds


@dataclass
class Reply:
    url: str
    ctype: str
    body: bytes
    encoding: str | None
    etag: str
    modified: str


def every(kind: str, minutes: Any) -> int:
    """Minutes between two checks (the AI's wish, within the limits)."""
    try:
        m = int(float(minutes)) if minutes not in (None, "", 0, "0") else DEFAULT_EVERY.get(kind, 30)
    except (TypeError, ValueError):
        m = DEFAULT_EVERY.get(kind, 30)
    return max(MIN_EVERY, min(MAX_EVERY, m))


def get(url: str, state: dict[str, Any], accept: str) -> Reply | None:
    """GET a public address - None: unchanged since the last answer (304, ``state``'s etag / modified).
    Redirects are followed by hand, every address on the way is checked."""
    headers = {"User-Agent": UA, "Accept": accept}
    if state.get("etag"):
        headers["If-None-Match"] = str(state["etag"])
    elif state.get("modified"):
        headers["If-Modified-Since"] = str(state["modified"])
    with requests.Session() as s:
        for _hop in range(8):
            check_address(url)
            try:
                r = s.get(url, headers=headers, timeout=(10, 30), stream=True, allow_redirects=False)
            except requests.exceptions.Timeout as e:
                raise WebError(f"{urlparse(url).hostname} took too long to answer") from e
            except requests.RequestException as e:
                raise WebError(f"I couldn't reach {urlparse(url).hostname} ({type(e).__name__})") from e
            with r:
                if r.is_redirect and r.headers.get("Location"):
                    url = urljoin(url, r.headers["Location"])
                    continue
                if r.status_code == 304:
                    return None
                if r.status_code in (403, 429) and (r.headers.get("X-RateLimit-Remaining") == "0"
                                                    or r.headers.get("Retry-After")):
                    reset = r.headers.get("X-RateLimit-Reset")
                    wait = (float(reset) - time.time()) if reset and reset.isdigit() else \
                        float(r.headers.get("Retry-After") or 900)
                    raise Later(max(60.0, min(wait + 5, 6 * 3600)), f"{urlparse(url).hostname} asks to wait")
                if r.status_code == 404:
                    raise WebError(f"{url} doesn't exist (HTTP 404)")
                if r.status_code >= 400:
                    raise WebError(f"{urlparse(url).hostname} answered with HTTP {r.status_code}")
                body = bytearray()
                for chunk in r.iter_content(64 * 1024):
                    body += chunk
                    if len(body) > MAX_BYTES:
                        break
                return Reply(url, r.headers.get("Content-Type", ""), bytes(body[:MAX_BYTES]), r.encoding,
                             r.headers.get("ETag", ""), r.headers.get("Last-Modified", ""))
        raise WebError("too many redirects")


def _remember(state: dict[str, Any], rep: Reply) -> None:
    state["etag"], state["modified"] = rep.etag, rep.modified


# ---------------------------------------------------------------- GitHub releases
def parse_repo(raw: str) -> str:
    """'owner/name', 'github.com/owner/name', 'https://github.com/owner/name/releases' -> 'owner/name'."""
    s = str(raw or "").strip().strip("'\"")
    m = re.match(r"^(?:https?://)?(?:www\.)?github\.com/([\w.-]+)/([\w.-]+)", s, re.I) or \
        re.fullmatch(r"([\w.-]+)/([\w.-]+)", s)
    if not m:
        raise WebError("say which repository: owner/name (e.g. obsproject/obs-studio) or its github.com address")
    name = m.group(2)[:-4] if m.group(2).lower().endswith(".git") else m.group(2)
    return f"{m.group(1)}/{name}"


def _releases(repo: str, state: dict[str, Any]) -> tuple[list[dict[str, Any]], Reply] | None:
    rep = get(f"{API}/repos/{repo}/releases?per_page=15", state, "application/vnd.github+json")
    if rep is None:
        return None
    try:
        data = json.loads(rep.body.decode("utf-8", "replace"))
    except ValueError:
        raise WebError("GitHub's answer can't be read") from None
    if not isinstance(data, list):
        raise WebError("GitHub's answer can't be read")
    return [r for r in data if isinstance(r, dict)], rep


def newest(rels: list[dict[str, Any]], text: str = "") -> dict[str, Any] | None:
    """The newest real release (no drafts, no pre-releases) - with ``text`` in its tag or name."""
    t = text.lower().strip()
    ok = [r for r in rels if not r.get("draft") and not r.get("prerelease")
          and (not t or t in f"{r.get('tag_name', '')} {r.get('name') or ''}".lower())]
    return max(ok, key=lambda r: str(r.get("published_at") or r.get("created_at") or "")) if ok else None


def _when(iso: str) -> str:
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return iso
    return d.strftime("%d %b %H:%M")


def _mb(n: int) -> str:
    return f"{n / 2 ** 20:.0f} MB" if n >= 2 ** 20 else f"{max(1, n // 1024)} KB"


def release_baseline(repo: str, text: str, state: dict[str, Any]) -> str:
    """The newest release now (the watch waits for a newer one).  Its words, for the AI."""
    got = _releases(repo, {})
    assert got is not None
    rels, rep = got
    top = newest(rels, text)
    state["seen"] = top.get("id") if top else 0
    state["seen_at"] = str(top.get("published_at") or "") if top else ""
    state["seen_tag"] = str(top.get("tag_name") or "") if top else ""
    _remember(state, rep)
    return f"{repo}: the newest release now is {state['seen_tag']}" if top else f"{repo} has no release yet"


def release_check(repo: str, text: str, state: dict[str, Any], download: str, folder: Path | None) -> str:
    """'' - or what's new: the release in a few lines (and the download, if the user wanted one)."""
    got = _releases(repo, state)
    if got is None:
        return ""
    rels, rep = got
    top = newest(rels, text)
    _remember(state, rep)
    if top is None or top.get("id") == state.get("seen") or \
            str(top.get("published_at") or "") <= str(state.get("seen_at") or ""):
        return ""
    state["seen"], state["seen_at"] = top.get("id"), str(top.get("published_at") or "")
    state["seen_tag"] = str(top.get("tag_name") or "")
    assets = [a for a in top.get("assets") or [] if isinstance(a, dict) and a.get("name")]
    files = ", ".join(f"{a['name']} ({_mb(int(a.get('size') or 0))})" for a in assets[:6]) or "none"
    if len(assets) > 6:
        files += f" +{len(assets) - 6} more"
    notes = " ".join(str(top.get("body") or "").split())
    out = (f"New release of {repo}: {top.get('tag_name')}"
           + (f" “{top['name']}”" if top.get("name") and top["name"] != top.get("tag_name") else "")
           + f" (published {_when(str(top.get('published_at') or ''))}) - {top.get('html_url') or ''}. Files: {files}."
           + (f" Notes: {notes[:220]}{'…' if len(notes) > 220 else ''}" if notes else ""))
    state.pop("files", None)
    if download and folder is not None:
        asset = pick_asset(assets, download)
        if asset is None:
            out += f" NOT downloaded: no file matches '{download}'."
        else:
            out += " " + _download_text(asset, folder, state)
    return out


def _download_text(asset: dict[str, Any], folder: Path, state: dict[str, Any]) -> str:
    why = ""
    for attempt in range(3):
        try:
            p, n, sha = download(asset, folder)
            state["files"] = [str(p)]
            checked = " (SHA-256 checked against GitHub's)" if asset.get("digest") else ""
            return (f"Downloaded {asset['name']} into {p} ({_mb(n)}, SHA-256 {sha[:16]}…{checked}) - "
                    "not opened or run.")
        except WebError as exc:
            why = str(exc)
            if "doesn't match" in why or "too big" in why or "not enough" in why:
                break
            time.sleep(5 * (attempt + 1))
    return f"The download of {asset['name']} did NOT work ({why}) - its address: {asset.get('browser_download_url')}."


_BAD = ("arm", "aarch64", "debug", "symbols", "pdb", ".sig", ".asc", ".sha", "checksum", "blockmap", "source")


def _score(name: str) -> int:
    n = name.lower()
    s = 0
    s += 4 if any(w in n for w in ("setup", "install")) else 0
    s += 3 if any(w in n for w in ("x64", "amd64", "win64", "x86_64")) else 0
    s += 1 if "win" in n else 0
    s -= 3 if any(w in n for w in ("x86", "win32", "i386", "i686")) and "x86_64" not in n else 0
    s -= 1 if "portable" in n else 0
    s -= 20 if any(w in n for w in _BAD) else 0
    s += 1 if n.endswith(".exe") else 0
    return s


def pick_asset(assets: list[dict[str, Any]], pattern: str) -> dict[str, Any] | None:
    """The file to download: 'auto' (or 'installer') = the release's Windows installer (x64 preferred) - or a name
    pattern like '*x64*.msi' (several: comma between)."""
    files = [a for a in assets if a.get("browser_download_url") and a.get("name")]
    p = pattern.strip().lower()
    if p in ("auto", "installer", "windows", "windows installer", "setup", "exe", "yes", "true"):
        hits = [a for a in files if str(a["name"]).lower().endswith(INSTALLER_EXT)]
    else:
        globs = [g.strip() for g in p.split(",") if g.strip()]
        hits = [a for a in files if any(fnmatch.fnmatch(str(a["name"]).lower(), g if any(c in g for c in "*?[")
                                                        else f"*{g}*") for g in globs)]
    hits = [a for a in hits if _score(str(a["name"])) > -10] or hits
    return max(hits, key=lambda a: _score(str(a["name"]))) if hits else None


def _host_ok(url: str) -> bool:
    u = urlparse(url)
    if webpage.ALLOW_LOCAL and u.hostname in ("127.0.0.1", "localhost"):
        return True
    return u.scheme == "https" and (u.hostname or "").lower() in DOWNLOAD_HOSTS


def _free_name(folder: Path, name: str) -> Path:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(name).name).strip(" .") or "download"
    p = folder / name
    stem, ext = p.stem, p.suffix
    k = 2
    while p.exists() or p.with_name(p.name + ".part").exists():
        p = folder / f"{stem} ({k}){ext}"
        k += 1
    return p


def download(asset: dict[str, Any], folder: Path) -> tuple[Path, int, str]:
    """A release's file into ``folder``: (where, bytes, SHA-256).  Never replaces a file, never runs it."""
    url, size = str(asset.get("browser_download_url") or ""), int(asset.get("size") or 0)
    if not _host_ok(url):
        raise WebError("that file isn't on GitHub - not downloaded")
    if size > MAX_DOWNLOAD:
        raise WebError(f"too big ({_mb(size)})")
    folder.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(folder).free < size + 500 * 2 ** 20:
        raise WebError(f"not enough free disk space for {_mb(size)}")
    dest = _free_name(folder, str(asset["name"]))
    part = dest.with_name(dest.name + ".part")             # (a folder watch ignores .part files)
    h, n = hashlib.sha256(), 0
    try:
        with requests.Session() as s:
            for _hop in range(8):
                if not _host_ok(url):
                    raise WebError(f"the download went to {urlparse(url).hostname}, which isn't GitHub - stopped")
                try:
                    r = s.get(url, headers={"User-Agent": UA, "Accept": "application/octet-stream"}, timeout=(15, 60),
                              stream=True, allow_redirects=False)
                except requests.RequestException as e:
                    raise WebError(f"the download broke off ({type(e).__name__})") from e
                with r:
                    if r.is_redirect and r.headers.get("Location"):
                        url = urljoin(url, r.headers["Location"])
                        continue
                    if r.status_code >= 400:
                        raise WebError(f"GitHub answered with HTTP {r.status_code}")
                    with part.open("wb") as f:
                        for chunk in r.iter_content(256 * 1024):
                            n += len(chunk)
                            if n > MAX_DOWNLOAD or (size and n > size + 2 ** 20):
                                raise WebError("it's bigger than GitHub said - stopped")
                            h.update(chunk)
                            f.write(chunk)
                    break
            else:
                raise WebError("too many redirects")
        sha = h.hexdigest()
        want = str(asset.get("digest") or "")
        if want.lower().startswith("sha256:") and want[7:].lower() != sha:
            raise WebError("its SHA-256 doesn't match GitHub's - deleted, not kept")
        if size and n != size:
            raise WebError(f"it arrived incomplete ({_mb(n)} of {_mb(size)})")
        os.replace(part, dest)
    finally:
        part.unlink(missing_ok=True)
    _mark_of_the_web(dest, str(asset.get("browser_download_url") or ""))
    log.info("downloaded %s (%d bytes) -> %s", asset.get("name"), n, dest)
    return dest, n, sha


def _mark_of_the_web(p: Path, url: str) -> None:
    """Like a browser: Windows knows the file came from the internet (SmartScreen asks before it runs)."""
    try:
        with open(f"{p}:Zone.Identifier", "w", encoding="utf-8") as f:
            f.write(f"[ZoneTransfer]\r\nZoneId=3\r\nHostUrl={url}\r\n")
    except OSError:
        log.debug("no Zone.Identifier for %s", p, exc_info=True)


# ---------------------------------------------------------------- web pages
def _page_text(rep: Reply) -> str:
    _title, text = webpage.to_text(rep.body, rep.ctype, rep.encoding, rep.url)
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def _norm(s: str) -> str:
    return " ".join(s.lower().split())


def _line_with(text: str, needle: str) -> str:
    n = _norm(needle)
    return next((ln.strip()[:200] for ln in text.splitlines() if n in _norm(ln)), needle)


def page_baseline(url: str, text: str, gone: bool, state: dict[str, Any]) -> str:
    """How the page is now.  With ``text``: '' - or what's already the case."""
    rep = get(url, {}, "text/html,text/plain,application/json;q=0.9,*/*;q=0.5")
    assert rep is not None
    page = _page_text(rep)
    _remember(state, rep)
    if text:
        has = _norm(text) in _norm(page)
        return (f"{url} doesn't show '{text}' now." if gone else f"{url} shows it already: “{_line_with(page, text)}”") \
            if has != gone else ""
    state["hash"] = hashlib.sha1(page.encode("utf-8")).hexdigest()
    state["lines"] = page.splitlines()[:400]
    return ""


def page_check(url: str, text: str, gone: bool, state: dict[str, Any]) -> str:
    rep = get(url, state, "text/html,text/plain,application/json;q=0.9,*/*;q=0.5")
    if rep is None:
        return ""
    page = _page_text(rep)
    _remember(state, rep)
    if text:
        has = _norm(text) in _norm(page)
        if has == gone:
            return ""
        return f"{url} no longer shows '{text}'." if gone else f"{url} now shows: “{_line_with(page, text)}”"
    digest = hashlib.sha1(page.encode("utf-8")).hexdigest()
    if digest == state.get("hash"):
        return ""
    old = set(state.get("lines") or [])
    new = [ln for ln in page.splitlines() if ln not in old][:5]
    state["hash"], state["lines"] = digest, page.splitlines()[:400]
    return f"{url} changed." + (" New on it: " + " | ".join(ln[:120] for ln in new) if new else "")


# ---------------------------------------------------------------- feeds (RSS / Atom)
def _tag(e: ET.Element) -> str:
    return e.tag.rsplit("}", 1)[-1].lower()


def feed_items(body: bytes) -> tuple[str, list[tuple[str, str, str]]]:
    """(the feed's title, [(id, title, link)] newest first as listed)."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise WebError("that address isn't an RSS or Atom feed") from None
    title, items = "", []
    for e in root.iter():
        t = _tag(e)
        if t == "title" and not title:
            title = " ".join((e.text or "").split())
        if t not in ("item", "entry"):
            continue
        kid = {_tag(k): k for k in e}
        link = ""
        if "link" in kid:
            link = (kid["link"].text or kid["link"].get("href") or "").strip()
        name = " ".join((kid["title"].text or "").split()) if "title" in kid else ""
        ident = kid.get("guid")
        if ident is None:
            ident = kid.get("id")
        key = (ident.text or "").strip() if ident is not None else ""
        items.append((key or link or name, name, link))
    if not items and _tag(root) not in ("rss", "feed", "rdf"):
        raise WebError("that address isn't an RSS or Atom feed")
    return title, items


def feed_baseline(url: str, state: dict[str, Any]) -> str:
    rep = get(url, {}, "application/rss+xml,application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.5")
    assert rep is not None
    _title, items = feed_items(rep.body)
    state["seen_ids"] = [i for i, _t, _l in items][:200]
    _remember(state, rep)
    return ""


def feed_check(url: str, text: str, state: dict[str, Any]) -> str:
    rep = get(url, state, "application/rss+xml,application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.5")
    if rep is None:
        return ""
    title, items = feed_items(rep.body)
    _remember(state, rep)
    seen = set(state.get("seen_ids") or [])
    new = [(i, t, ln) for i, t, ln in items if i not in seen]
    state["seen_ids"] = ([i for i, _t, _l in items] + [s for s in state.get("seen_ids") or []
                                                        if s not in {i for i, _t, _l in items}])[:300]
    if text:
        new = [x for x in new if _norm(text) in _norm(x[1])]
    if not new:
        return ""
    head = f"New in {title or url}: " if len(new) == 1 else f"{len(new)} new in {title or url}: "
    return head + " | ".join(f"{t or '(no title)'} - {ln}" for _i, t, ln in new[:5]) + \
        (f" (+{len(new) - 5} more)" if len(new) > 5 else "")
