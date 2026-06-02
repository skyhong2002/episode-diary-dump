#!/usr/bin/env python3
import argparse
import hashlib
import html
import json
import mimetypes
import os
import re
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, Iterable, List, Optional
from urllib.parse import parse_qs, quote, urljoin, urlparse

import requests


BASE_URL = "https://episode.cc"
USER_AGENT = "Mozilla/5.0"


@dataclass
class Account:
    event_url: str
    account: str
    password: str
    story_urls: List[str]


class HtmlNode:
    def __init__(self, tag: str, attrs: Optional[Dict[str, str]] = None, parent=None, data: str = ""):
        self.tag = tag
        self.attrs = attrs or {}
        self.parent = parent
        self.children: List["HtmlNode"] = []
        self.data = data

    def append(self, child: "HtmlNode") -> None:
        self.children.append(child)

    def text(self) -> str:
        if self.tag == "#text":
            return self.data
        return "".join(child.text() for child in self.children)

    def find_all(self, predicate) -> List["HtmlNode"]:
        out = []
        if predicate(self):
            out.append(self)
        for child in self.children:
            out.extend(child.find_all(predicate))
        return out

    def find_first(self, predicate) -> Optional["HtmlNode"]:
        if predicate(self):
            return self
        for child in self.children:
            found = child.find_first(predicate)
            if found:
                return found
        return None


class TreeParser(HTMLParser):
    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.root = HtmlNode("document")
        self.current = self.root

    def handle_starttag(self, tag, attrs):
        node = HtmlNode(tag.lower(), {k.lower(): v or "" for k, v in attrs}, self.current)
        self.current.append(node)
        if tag.lower() not in self.VOID_TAGS:
            self.current = node

    def handle_endtag(self, tag):
        tag = tag.lower()
        node = self.current
        while node.parent is not None and node.tag != tag:
            node = node.parent
        if node.parent is not None:
            self.current = node.parent

    def handle_data(self, data):
        self.current.append(HtmlNode("#text", parent=self.current, data=data))

    def handle_entityref(self, name):
        self.handle_data(html.unescape(f"&{name};"))

    def handle_charref(self, name):
        self.handle_data(html.unescape(f"&#{name};"))


def parse_tree(markup: str) -> HtmlNode:
    parser = TreeParser()
    parser.feed(markup or "")
    return parser.root


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(value or "")).strip()


def strip_tags(markup: str) -> str:
    return normalize_space(parse_tree(markup).text())


def clean_comment_date(value: str) -> str:
    return re.sub(r"\s+(?:E\s*)?X\s*$", "", normalize_space(value or "")).strip()


def safe_slug(value: str) -> str:
    value = re.sub(r"https?://", "", value)
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-")
    return value[:120] or "item"


def load_account_config(path: Path) -> Account:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Account config not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Account config must be valid JSON: {path}") from exc

    required = ["event_url", "account", "password", "story_urls"]
    missing = [key for key in required if not payload.get(key)]
    if missing:
        raise ValueError(f"Account config missing required field(s): {', '.join(missing)}")
    if not isinstance(payload["story_urls"], list) or not payload["story_urls"]:
        raise ValueError("Account config field story_urls must be a non-empty list.")

    story_urls = []
    for url in payload["story_urls"]:
        if not isinstance(url, str) or "/read/" not in url:
            raise ValueError(f"Unsupported story URL in account config: {url!r}")
        story_urls.append(url)

    return Account(
        event_url=str(payload["event_url"]),
        account=str(payload["account"]),
        password=str(payload["password"]),
        story_urls=story_urls,
    )


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Referer": BASE_URL + "/",
        "X-Requested-With": "XMLHttpRequest",
    })
    return session


def login(session: requests.Session, account: Account) -> None:
    session.get(BASE_URL + "/user/login", timeout=30)
    response = session.post(
        BASE_URL + "/User/TryLogin",
        data={"ACCOUNT": account.account, "PASSWORD": account.password, "KEEPLOGIN": "true"},
        timeout=30,
    )
    if response.ok:
        payload = response.json()
        if payload.get("CODE") == 0:
            return

    session.get(BASE_URL + "/user/LoginWithFBID", timeout=30)
    response = session.post(
        BASE_URL + "/User/fbidLogin",
        data={"FBEMAIL": account.account, "FBID": account.password, "KEEPLOGIN": "true"},
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("CODE") == 0:
        return
    raise RuntimeError(f"Login failed for {account.account}: {payload}")


def post_json(session: requests.Session, url: str, data: Dict[str, object]) -> Dict:
    response = session.post(urljoin(BASE_URL, url), data=data, timeout=30)
    response.raise_for_status()
    return response.json()


def post_text(session: requests.Session, url: str, data: Dict[str, object]) -> str:
    response = session.post(urljoin(BASE_URL, url), data=data, timeout=30)
    response.raise_for_status()
    return response.text


def get_text(session: requests.Session, url: str) -> str:
    response = session.get(url, timeout=30)
    response.raise_for_status()
    return response.text


def parse_story_url(url: str) -> Tuple[str, str, str]:
    parsed = urlparse(url)
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 3 or parts[0].lower() != "read":
        raise ValueError(f"Unsupported story URL: {url}")
    return parts[1], parts[2], f"{BASE_URL}/read/{parts[1]}/{parts[2]}"


def parse_story_shell(markup: str, story_url: str) -> Dict:
    author, story_key, canonical = parse_story_url(story_url)
    sid_match = re.search(r'SID\s*:\s*"([A-F0-9]+)"', markup)
    if not sid_match:
        sid_match = re.search(r"SID:\s*'([A-F0-9]+)'", markup)
    tail_candidates = [int(v) for v in re.findall(r"pPID\s*>=\s*(\d+)|pPID\s*==\s*(\d+)", markup)[0] if v] if re.findall(r"pPID\s*>=\s*(\d+)|pPID\s*==\s*(\d+)", markup) else []
    tail_more = [int(v) for v in re.findall(r"pPID\s*=\s*(\d+)", markup)]
    tail = max(tail_candidates + tail_more) if (tail_candidates or tail_more) else 0

    title = ""
    og_title = re.search(r'<meta\s+property="og:title"\s+content="([^"]*)"', markup, re.I)
    if og_title:
        title = html.unescape(og_title.group(1)).split("|")[0].strip()
    title_tag = re.search(r"<title>(.*?)</title>", markup, re.I | re.S)
    if not title and title_tag:
        title = normalize_space(title_tag.group(1)).split(" - ")[0]

    page_meta = {}
    for match in re.finditer(
        r'<span[^>]+data-pid="(\d+)"[^>]*>.*?<span[^>]+data-tpost="([^"]*)"'
        r'[^>]+data-title="([^"]*)"[^>]+id="ptln-\1"[^>]*>',
        markup,
        re.I | re.S,
    ):
        pid, tpost, page_title = match.groups()
        page_meta[pid] = {"date": html.unescape(tpost), "navTitle": html.unescape(page_title)}

    return {
        "slug": safe_slug(f"{author}-{story_key}"),
        "author": author,
        "storyKey": story_key,
        "url": canonical,
        "sid": sid_match.group(1) if sid_match else "",
        "tailPid": tail,
        "title": title or story_key,
        "pageMeta": page_meta,
    }


def collect_urls(markup: str, extra: Iterable[str] = ()) -> List[str]:
    found = set()
    for pattern in [
        r'''(?:src|href)=["']([^"']+)["']''',
        r'''url\(["']?([^"')]+)["']?\)''',
    ]:
        for value in re.findall(pattern, markup or "", re.I):
            if value and not value.startswith(("javascript:", "mailto:", "data:")):
                found.add(value)
    for value in extra:
        if value:
            found.add(value)
    return sorted(found)


def asset_path_for(url: str, content_type: str = "") -> Path:
    parsed = urlparse(url)
    stem = safe_slug(parsed.netloc + parsed.path)
    suffix = Path(parsed.path).suffix
    if not suffix or len(suffix) > 8:
        suffix = mimetypes.guess_extension((content_type or "").split(";")[0].strip()) or ".bin"
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
    return Path("assets") / f"{stem}-{digest}{suffix}"


def download_asset(session: requests.Session, url: str, out_dir: Path, asset_map: Dict[str, str], failures: Dict[str, str]) -> str:
    absolute = urljoin(BASE_URL, url)
    if absolute in asset_map:
        return asset_map[absolute]
    parsed = urlparse(absolute)
    if parsed.scheme not in {"http", "https"}:
        failures[absolute] = "unsupported scheme"
        return url
    try:
        response = session.get(absolute, timeout=45)
        response.raise_for_status()
        rel_path = asset_path_for(absolute, response.headers.get("content-type", ""))
        target = out_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(response.content)
        asset_map[absolute] = rel_path.as_posix()
        return rel_path.as_posix()
    except Exception as exc:
        failures[absolute] = str(exc)
        return absolute


def sanitize_offline_markup(markup: str) -> str:
    if not markup:
        return markup
    # Episode wraps local images in <picture> with AVIF <source> tags. In a file://
    # reader those absolute srcset URLs can win over the downloaded <img src>.
    return re.sub(r"<source\b[^>]*>", "", markup, flags=re.I)


def rewrite_asset_urls(markup: str, asset_map: Dict[str, str]) -> str:
    if not markup:
        return markup
    out = markup
    for original, local in sorted(asset_map.items(), key=lambda item: len(item[0]), reverse=True):
        parsed = urlparse(original)
        candidates = {original, parsed.path}
        if parsed.query:
            candidates.add(parsed.path + "?" + parsed.query)
        for candidate in candidates:
            out = out.replace(candidate, local)
    return sanitize_offline_markup(out)


def parse_span_comments(span_html: str) -> List[Dict]:
    root = parse_tree(span_html)
    comments = []
    for node in root.find_all(lambda n: n.attrs.get("id", "").startswith("cmt-")):
        tuid = node.attrs.get("id", "")[4:]
        if not tuid or "-" in tuid:
            continue
        author_node = root.find_first(lambda n, tid=tuid: n.attrs.get("id") == f"cmtauthor-{tid}")
        rx = node.attrs.get("data-rx", "")
        try:
            rx_number = float(rx)
        except ValueError:
            rx_number = None
        comments.append({
            "tuid": tuid,
            "rx": rx,
            "position": {
                "rx": rx_number,
                "percent": round(rx_number * 100, 2) if rx_number is not None else None,
            },
            "headAccount": node.attrs.get("data-headaccount", ""),
            "landowner": node.attrs.get("data-landowner", ""),
            "displayAuthor": normalize_space(author_node.text()) if author_node else "",
        })
    unique = {}
    for comment in comments:
        unique[comment["tuid"]] = comment
    return list(unique.values())


def parse_comment_item(tuid: str, raw_html: str) -> Dict:
    root = parse_tree(raw_html)
    header_author = root.find_first(lambda n: n.attrs.get("id") == f"cmtauthor-{tuid}")
    items = []
    body_nodes = root.find_all(lambda n: "stycommentitembody" in n.attrs.get("class", "").lower())
    for body in body_nodes:
        container = body.parent
        info = None
        if container:
            info = container.find_first(lambda n: "stycommentinfo" in n.attrs.get("class", "").lower())
        author = ""
        account = ""
        date = ""
        if info:
            link = info.find_first(lambda n: n.tag == "a")
            if link:
                author = normalize_space(link.text())
                href = link.attrs.get("href", "")
                account = href.rstrip("/").split("/")[-1] if href else ""
            date = clean_comment_date(info.text().replace(author, "", 1).lstrip("：:"))
        items.append({
            "id": body.attrs.get("id", ""),
            "author": author,
            "account": account,
            "dateText": date,
            "text": normalize_space(body.text()),
        })
    return {
        "tuid": tuid,
        "header": normalize_space(header_author.text()) if header_author else "",
        "items": items,
        "text": "\n".join(item["text"] for item in items if item["text"]),
        "rawHtml": raw_html,
    }


def fetch_story(session: requests.Session, story_url: str, out_dir: Path, asset_map: Dict[str, str], failures: Dict[str, str]) -> Dict:
    print(f"Inspecting {story_url}", flush=True)
    shell = get_text(session, story_url)
    story = parse_story_shell(shell, story_url)
    if not story["sid"]:
        raise RuntimeError(f"Could not parse SID from {story_url}")
    pages = []
    comment_seen = set()

    for pid in range(story["tailPid"] + 1):
        if pid % 25 == 0 or pid == story["tailPid"]:
            print(f"  {story['title']}: page {pid}/{story['tailPid']}", flush=True)
        page = post_json(session, "/Reading/GetPage", {
            "SID": story["sid"],
            "PID": pid,
            "StoryPW": "",
            "PagePW": "",
            "CountHit": "false",
        })
        page_uid = page.get("UID", "")
        raw_body = page.get("HTMLBODY", "") or ""
        body_urls = collect_urls(raw_body)
        bg = page.get("BG", "")
        extra_urls = []
        if bg and not bg.startswith("#"):
            extra_urls.append("/Content/storyimage/" + bg)
        page_asset_map = {}
        for url in body_urls + extra_urls:
            local = download_asset(session, url, out_dir, asset_map, failures)
            page_asset_map[urljoin(BASE_URL, url)] = local

        comment_markers: Dict[str, Dict] = {}
        if page_uid and page.get("COMMENTSIZE", 0):
            span_html = post_text(session, "/Comment/Span", {"SID": story["sid"], "PUID": page_uid})
            for marker in parse_span_comments(span_html):
                comment_markers[marker["tuid"]] = marker

        comments = []
        for marker in comment_markers.values():
            tuid = marker["tuid"]
            if tuid in comment_seen:
                continue
            raw_comment = post_text(session, "/Comment/CommentItem", {"TUID": tuid})
            for url in collect_urls(raw_comment):
                download_asset(session, url, out_dir, asset_map, failures)
            parsed = parse_comment_item(tuid, raw_comment)
            parsed.update(marker)
            parsed["rawHtml"] = rewrite_asset_urls(raw_comment, asset_map)
            comments.append(parsed)
            comment_seen.add(tuid)

        nav_meta = story["pageMeta"].get(str(pid), {})
        pages.append({
            "pid": pid,
            "uid": page_uid,
            "title": page.get("TITLE", "") or nav_meta.get("navTitle", ""),
            "date": nav_meta.get("date", ""),
            "htmlBody": rewrite_asset_urls(raw_body, asset_map),
            "text": strip_tags(raw_body),
            "style": {
                "fc": page.get("FC", ""),
                "fc1": page.get("FC1", ""),
                "fc2": page.get("FC2", ""),
                "bg": rewrite_asset_urls(page.get("BG", ""), asset_map),
                "paraBgOp": page.get("PARABGOP", ""),
            },
            "metadata": {
                "commentSize": page.get("COMMENTSIZE", 0),
                "pageLock": page.get("PAGELOCK", 0),
                "imageSource": page.get("IMAGESOURCE", ""),
                "photographer": page.get("PHOTOGRAPHER", ""),
                "rawKeys": sorted(page.keys()),
            },
            "comments": comments,
        })
        time.sleep(0.05)

    story["pages"] = pages
    story["pageCount"] = len(pages)
    story["downloadedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    return story


def write_reader(out_dir: Path) -> None:
    (out_dir / "index.html").write_text(READER_HTML, encoding="utf-8")


READER_HTML = r"""<!doctype html>
<html lang="zh-Hant">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>艾比索交換日記離線閱讀器</title>
  <style>
    :root {
      color-scheme: dark;
      --bg:#111;
      --ink:#eeeeee;
      --muted:rgba(238,238,238,.62);
      --faint:rgba(238,238,238,.35);
      --line:rgba(238,238,238,.22);
      --panel:rgba(22,22,22,.86);
      --panel2:rgba(38,38,38,.72);
      --hover:rgba(245,245,245,.14);
      --accent:#f5f5f5;
    }
    * { box-sizing: border-box; }
    [hidden] { display:none !important; }
    html { min-height:100%; background:var(--bg); -webkit-font-smoothing:antialiased; }
    body {
      margin:0;
      min-height:100vh;
      color:var(--ink);
      font:16px/1.8 "PMingLiU","MingLiU","新細明體","Songti TC","Noto Serif TC",serif;
      letter-spacing:0;
      background:
        radial-gradient(circle at 70% 20%, rgba(255,255,255,.08), transparent 26rem),
        linear-gradient(rgba(0,0,0,.68), rgba(0,0,0,.76)),
        #111;
    }
    a { color:inherit; text-decoration:none; border-bottom:1px dotted var(--faint); }
    .app { display:grid; grid-template-columns:300px minmax(0,1fr); min-height:100vh; align-content:start; }
    aside {
      position:sticky;
      top:0;
      height:100vh;
      overflow:auto;
      padding:14px 13px 18px;
      color:var(--ink);
      background:rgba(0,0,0,.58);
      border-right:1px solid rgba(238,238,238,.18);
      box-shadow:8px 0 24px rgba(0,0,0,.28);
    }
    main { width:100%; max-width:980px; padding:20px clamp(20px, 5vw, 70px) 56px; }
    .brand { display:flex; align-items:baseline; gap:12px; margin-bottom:16px; color:var(--ink); }
    .ep { font-size:25px; font-weight:bold; opacity:.72; line-height:1; }
    h1 { font-size:14px; font-weight:normal; margin:0; opacity:.86; }
    h2 { font-size:24px; line-height:1.3; margin:0 0 4px; font-weight:bold; }
    h3 { font-size:18px; margin:30px 0 12px; font-weight:bold; }
    .topline { color:var(--muted); font-size:13px; margin-bottom:18px; }
    .home-covers, .event-intros {
      max-width:46em;
      display:grid;
      gap:14px;
    }
    .event-intros { margin:8px 0 14px; }
    .home-covers { margin:0 0 26px; }
    .event-card, .cover-card {
      border:1px solid rgba(245,245,245,.2);
      border-radius:8px;
      background:
        linear-gradient(135deg, rgba(255,255,255,.07), rgba(255,255,255,0) 42%),
        rgba(0,0,0,.4);
      box-shadow:5px 5px 20px rgba(0,0,0,.3);
      padding:24px 26px 22px;
    }
    .event-author { display:flex; align-items:center; gap:12px; margin-bottom:12px; color:#fff; }
    .event-avatar { width:52px; height:52px; border-radius:50%; object-fit:cover; border:1px solid rgba(245,245,245,.38); }
    .event-name { font-size:24px; line-height:1.2; }
    .event-account { color:var(--muted); font-size:15px; }
    .event-note { color:var(--ink); line-height:1.75; }
    .event-date { color:var(--muted); font-size:13px; margin-top:10px; }
    .cover-card { cursor:pointer; }
    .cover-card:hover { background-color:rgba(18,18,18,.58); border-color:rgba(245,245,245,.34); }
    .cover-kicker { color:var(--muted); font-size:13px; margin-bottom:16px; }
    .cover-avatars { display:flex; align-items:center; margin-bottom:18px; }
    .cover-avatar {
      width:54px;
      height:54px;
      border-radius:50%;
      object-fit:cover;
      border:2px solid rgba(245,245,245,.42);
      box-shadow:0 6px 16px rgba(0,0,0,.28);
      background:#222;
    }
    .cover-avatar + .cover-avatar { margin-left:-12px; }
    .cover-title {
      display:grid;
      gap:6px;
      color:#fff;
      font-size:32px;
      line-height:1.28;
      font-weight:bold;
    }
    .cover-x { color:var(--muted); font-size:18px; font-weight:normal; }
    .cover-meta {
      margin-top:18px;
      padding-top:13px;
      border-top:1px solid rgba(238,238,238,.14);
      color:var(--muted);
      font-size:13px;
      line-height:1.6;
    }
    .cover-dates { color:rgba(238,238,238,.76); margin-bottom:5px; }
    label { display:block; font-size:12px; color:var(--muted); margin:12px 0 5px; }
    select, input {
      width:100%;
      min-height:38px;
      font:14px/1.4 "PMingLiU","MingLiU","新細明體","Noto Serif TC",serif;
      color:var(--ink);
      background:rgba(18,18,18,.78);
      border:1px solid var(--line);
      border-radius:4px;
      padding:7px 24px 7px 9px;
      outline:none;
    }
    select {
      appearance:none;
      -webkit-appearance:none;
      background-image:linear-gradient(45deg, transparent 50%, rgba(238,238,238,.86) 50%), linear-gradient(135deg, rgba(238,238,238,.86) 50%, transparent 50%);
      background-position:calc(100% - 19px) 50%, calc(100% - 13px) 50%;
      background-size:6px 6px, 6px 6px;
      background-repeat:no-repeat;
    }
    input { padding-right:9px; }
    select:focus, input:focus { border-color:rgba(245,245,245,.55); box-shadow:0 0 0 2px rgba(245,245,245,.08); }
    option { background:#202020; color:var(--ink); }
    #storySelect, #pageSelect { font-size:16px; }
    .pager { display:grid; grid-template-columns:36px 1fr 36px; gap:6px; align-items:center; margin:12px 0 0; }
    .nav-btn {
      width:36px;
      height:36px;
      border:1px solid var(--line);
      border-radius:4px;
      background:rgba(18,18,18,.78);
      color:var(--ink);
      cursor:pointer;
      display:flex;
      align-items:center;
      justify-content:center;
      padding:0 0 2px;
      font:18px/1 Arial, sans-serif;
    }
    .nav-btn:disabled { opacity:.35; cursor:default; }
    .page-list { margin:14px 0 0; display:grid; gap:2px; }
    .page-btn {
      width:100%;
      min-height:30px;
      text-align:left;
      border:0;
      border-radius:4px;
      background:transparent;
      color:var(--ink);
      cursor:pointer;
      padding:5px 7px;
      font:14px/1.45 "PMingLiU","MingLiU","新細明體","Noto Serif TC",serif;
    }
    .page-btn:hover, .page-btn.active { background:var(--hover); }
    .page-btn.active { color:#fff; box-shadow:inset 2px 0 0 rgba(245,245,245,.7); }
    .page-btn small { color:var(--muted); display:inline-block; min-width:58px; font-size:12px; }
    .page-head {
      min-height:88px;
      display:flex;
      flex-direction:column;
      justify-content:flex-end;
      margin:10px 0 18px;
    }
    .meta { color:var(--muted); font-size:14px; margin:0; }
    .body {
      writing-mode:horizontal-tb;
      position:relative;
      max-width:46em;
      min-height:18em;
      color:var(--ink);
      background:rgba(0,0,0,.38);
      border:1px solid rgba(245,245,245,.18);
      border-radius:4px;
      box-shadow:5px 5px 20px 5px rgba(0,0,0,.36);
      padding:28px 30px;
      overflow-wrap:anywhere;
    }
    .body.empty-body { min-height:7em; }
    .body img {
      display:block;
      max-width:100% !important;
      width:auto !important;
      height:auto !important;
      object-fit:contain;
      border-radius:3px;
      box-shadow:0 10px 28px rgba(0,0,0,.32);
    }
    .body .styPageImgContainer,
    .body .styPageImgOuterContainer,
    .body .styImageContainer {
      max-width:100% !important;
      width:100% !important;
      height:auto !important;
      overflow:hidden;
    }
    .body .styPageImgContainerAttribution { color:var(--muted); font-size:12px; margin-top:4px; }
    .comment-pin {
      position:absolute;
      right:7px;
      z-index:2;
      width:12px;
      height:12px;
      min-width:12px;
      min-height:12px;
      padding:0;
      border:1px solid rgba(245,245,245,.5);
      border-radius:50%;
      background:rgba(0,0,0,.76);
      color:#fff;
      cursor:pointer;
      box-shadow:0 4px 12px rgba(0,0,0,.35);
    }
    .comment-pin:hover, .comment-pin.active { background:rgba(245,245,245,.92); color:#111; }
    .comments { max-width:46em; margin-top:10px; display:grid; gap:8px; }
    .comment {
      background:var(--panel);
      border:1px solid var(--line);
      border-radius:4px;
      box-shadow:5px 5px 18px rgba(0,0,0,.28);
      padding:10px 12px;
    }
    .comment.active { border-color:rgba(245,245,245,.62); box-shadow:0 0 0 2px rgba(245,245,245,.12), 5px 5px 18px rgba(0,0,0,.28); }
    .reply { border-top:1px solid rgba(238,238,238,.13); padding-top:7px; margin-top:7px; }
    .reply:first-of-type { border-top:0; padding-top:0; }
    .reply-author { font-weight:bold; color:#fff; }
    .empty { color:var(--muted); }
    .search-hit { font-size:13px; color:var(--muted); margin-top:7px; }
    @media (max-width: 780px) {
      body { background-attachment:scroll; }
      .app { grid-template-columns:1fr; min-height:0; }
      aside {
        position:relative;
        height:auto;
        overflow:visible;
        padding:10px 12px 12px;
        border-right:0;
        border-bottom:1px solid rgba(238,238,238,.18);
      }
      main { padding:14px 16px 36px; }
      .brand { margin-bottom:8px; gap:9px; }
      .ep { font-size:21px; }
      h1 { font-size:13px; }
      h2 { font-size:22px; }
      h3 { margin-top:22px; }
      .home-covers, .event-intros { max-width:none; gap:10px; }
      .event-intros { margin:8px 0 10px; }
      .home-covers { margin:0 0 18px; }
      .event-card, .cover-card { border-radius:8px; padding:18px 18px 16px; }
      .event-avatar { width:42px; height:42px; }
      .event-name { font-size:20px; }
      .event-note { line-height:1.65; }
      .cover-avatars { margin-bottom:14px; }
      .cover-avatar { width:46px; height:46px; }
      .cover-title { font-size:27px; }
      .cover-x { font-size:16px; }
      label { margin:6px 0 3px; font-size:11px; }
      select, input { min-height:36px; padding:5px 22px 5px 8px; font-size:13px; line-height:1.35; }
      input { padding-right:8px; }
      #storySelect, #pageSelect { font-size:15px; }
      .pager { grid-template-columns:32px 1fr 32px; gap:5px; margin-top:7px; }
      .nav-btn { width:32px; height:32px; font-size:16px; padding-bottom:2px; }
      .search-hit { display:none; }
      .topline { display:none; }
      .page-head { min-height:0; margin:10px 0 12px; }
      .body { max-width:none; padding:18px; }
      .body.empty-body { min-height:5em; }
      .body img { margin-left:auto; margin-right:auto; }
      .comments { max-width:none; }
      .page-list { max-height:34vh; overflow:auto; padding-right:3px; }
      .page-list:empty { display:none; }
      .page-list:not(.searching) { display:none; }
    }
  </style>
</head>
<body>
  <div class="app">
    <aside>
      <div id="homeLink" class="brand"><div class="ep">Ep</div><h1>交換日記</h1></div>
      <label for="storySelect">日記</label>
      <select id="storySelect"></select>
      <label for="searchInput">搜尋</label>
      <input id="searchInput" type="search" placeholder="標題、正文、留言">
      <div id="resultInfo" class="search-hit"></div>
      <label for="pageSelect">頁面</label>
      <div class="pager">
        <button id="prevPage" class="nav-btn" type="button" title="上一頁">‹</button>
        <select id="pageSelect"></select>
        <button id="nextPage" class="nav-btn" type="button" title="下一頁">›</button>
      </div>
      <div id="pageList" class="page-list"></div>
    </aside>
    <main>
      <div class="topline">Ep 交換日記 | 離線閱讀</div>
      <section id="eventIntros" class="event-intros"></section>
      <section id="homeStats" class="home-covers"></section>
      <div id="pageHead" class="page-head">
        <h2 id="pageTitle"></h2>
        <div id="pageMeta" class="meta"></div>
      </div>
      <article id="pageBody" class="body"></article>
      <section id="commentsSection">
        <h3>提問與回覆</h3>
        <div id="comments" class="comments"></div>
      </section>
    </main>
  </div>
  <script src="data/app-data.js"></script>
  <script>
    const state = { manifest:null, stories:[], storyIndex:0, pid:0, query:"", home:false };
    const $ = (id) => document.getElementById(id);
    async function load() {
      if (window.EPISODE_DIARY_DATA) {
        state.manifest = window.EPISODE_DIARY_DATA.manifest;
        state.stories = window.EPISODE_DIARY_DATA.stories;
      } else {
        state.manifest = await (await fetch("data/manifest.json")).json();
        state.stories = await Promise.all(state.manifest.stories.map(async s => await (await fetch(s.path)).json()));
      }
      renderEventIntros();
      renderHomeCovers();
      $("storySelect").innerHTML = state.stories.map((s,i) => `<option value="${i}">${escapeHtml(s.title)} | ${escapeHtml(s.author)}</option>`).join("");
      $("storySelect").addEventListener("change", e => { state.home = false; state.storyIndex = Number(e.target.value); state.pid = defaultPagePid(); render(); updateUrl(); });
      $("searchInput").addEventListener("input", e => { state.home = false; state.query = e.target.value.trim().toLowerCase(); render(); updateUrl(); });
      $("pageSelect").addEventListener("change", e => { state.home = false; state.pid = Number(e.target.value); render(); updateUrl(); });
      $("prevPage").addEventListener("click", () => movePage(-1));
      $("nextPage").addEventListener("click", () => movePage(1));
      $("homeLink").addEventListener("click", e => {
        e.preventDefault();
        state.home = true;
        history.replaceState(null, "", location.pathname);
        render();
      });
      applyUrlState();
      render();
    }
    function story() { return state.stories[state.storyIndex]; }
    function page() { return readablePages().find(p => p.pid === state.pid) || readablePages()[0] || story().pages[0]; }
    function sortedPages() { return readablePages().slice().sort((a,b) => a.pid - b.pid); }
    function readablePages(targetStory = story()) {
      const pages = targetStory.pages.filter(hasPageContent);
      return pages.length ? pages : targetStory.pages;
    }
    function hasPageContent(p) {
      const html = p.htmlBody || "";
      const hasBody = stripHtml(html).trim() || /<(img|picture|iframe|video|audio|embed)\b/i.test(html);
      return Boolean(hasBody || (p.comments || []).length);
    }
    function renderHomeCovers() {
      const groups = [];
      for (let index = 0; index < state.stories.length; index += 2) {
        const pair = state.stories.slice(index, index + 2);
        const pageGroups = pair.map(s => readablePages(s));
        const allPages = pageGroups.flat();
        const pages = allPages.length;
        const comments = pair.reduce((sum, s) => sum + s.pages.reduce((count, p) => count + (p.comments || []).length, 0), 0);
        const replies = pair.reduce((sum, s) => sum + s.pages.reduce((count, p) => count + (p.comments || []).reduce((replyCount, c) => replyCount + ((c.items && c.items.length) || 0), 0), 0), 0);
        groups.push({pair, firstIndex:index, pages, comments, replies, dateRange: dateRange(allPages)});
      }
      $("homeStats").innerHTML = groups.map(group => {
        const titles = group.pair.map(s => escapeHtml(s.title || s.storyKey));
        const avatars = group.pair.filter(s => s.avatar).map(s => `<img class="cover-avatar" src="${escapeHtml(s.avatar)}" alt="${escapeHtml(s.author || "")}">`).join("");
        return `<article class="cover-card" data-story-index="${group.firstIndex}">
          <div class="cover-kicker">交換日記</div>
          ${avatars ? `<div class="cover-avatars">${avatars}</div>` : ""}
          <div class="cover-title">${titles.map((title, idx) => `${idx ? '<span class="cover-x">x</span>' : ''}<span>${title}</span>`).join("")}</div>
          <div class="cover-meta">${group.dateRange ? `<div class="cover-dates">${escapeHtml(group.dateRange)}</div>` : ""}${formatNumber(group.pages)} 頁 · ${formatNumber(group.comments)} 則提問 · ${formatNumber(group.replies)} 則回覆</div>
        </article>`;
      }).join("");
      $("homeStats").querySelectorAll(".cover-card").forEach(card => card.addEventListener("click", () => {
        state.home = false;
        state.storyIndex = Number(card.dataset.storyIndex);
        state.pid = defaultPagePid();
        render();
        updateUrl();
      }));
    }
    function renderEventIntros() {
      const intros = state.manifest.eventIntros || [];
      $("eventIntros").innerHTML = intros.map(intro => `<article class="event-card">
        <div class="event-author">
          ${intro.avatar ? `<img class="event-avatar" src="${escapeHtml(intro.avatar)}" alt="">` : ""}
          <div><div class="event-name">${escapeHtml(intro.author || "")}</div><div class="event-account">/ ${escapeHtml(intro.account || "")}</div></div>
        </div>
        <div class="event-note">${escapeHtml(intro.text || "")}</div>
        ${intro.date ? `<div class="event-date">${escapeHtml(intro.date)}</div>` : ""}
      </article>`).join("");
    }
    function formatNumber(value) {
      return Number(value || 0).toLocaleString("zh-Hant");
    }
    function dateRange(pages) {
      const dates = pages.map(p => p.date).filter(Boolean).sort();
      if (!dates.length) return "";
      return dates[0] === dates[dates.length - 1] ? dates[0] : `${dates[0]} - ${dates[dates.length - 1]}`;
    }
    function defaultPagePid() {
      const pages = sortedPages();
      return pages.length ? pages[pages.length - 1].pid : 0;
    }
    function movePage(delta) {
      const pages = sortedPages();
      const index = Math.max(0, pages.findIndex(p => p.pid === state.pid));
      const next = pages[Math.min(pages.length - 1, Math.max(0, index + delta))];
      if (next) {
        state.home = false;
        state.pid = next.pid;
        render();
        updateUrl();
      }
    }
    function applyUrlState() {
      const params = new URLSearchParams(location.search);
      state.home = !params.has("story") && !params.has("pid");
      const storyParam = params.get("story");
      const pidParam = Number(params.get("pid"));
      const storyIndex = findStoryIndex(storyParam);
      state.storyIndex = storyIndex >= 0 ? storyIndex : 0;
      const pages = sortedPages();
      const exact = pages.find(p => p.pid === pidParam);
      if (exact) {
        state.pid = exact.pid;
      } else {
        const nearest = pages.slice().reverse().find(p => p.pid < pidParam) || pages[pages.length - 1];
        state.pid = nearest ? nearest.pid : 0;
      }
    }
    function findStoryIndex(value) {
      if (!value) return -1;
      const text = String(value).toLowerCase();
      const numeric = Number(value);
      if (Number.isInteger(numeric) && state.stories[numeric]) return numeric;
      return state.stories.findIndex(s => [s.slug, s.storyKey, s.author, s.title].some(item => String(item || "").toLowerCase() === text));
    }
    function updateUrl() {
      const s = story();
      const params = new URLSearchParams(location.search);
      params.set("story", s.slug || s.storyKey || String(state.storyIndex));
      params.set("pid", String(state.pid));
      const next = `${location.pathname}?${params.toString()}${location.hash || ""}`;
      history.replaceState(null, "", next);
    }
    function pageText(p) {
      return [p.title, p.date, p.text, ...(p.comments || []).flatMap(c => [c.header, c.text, ...(c.items || []).map(i => `${i.author} ${i.text}`)])].join(" ").toLowerCase();
    }
    function searchResults(q) {
      const results = [];
      state.stories.forEach((s, storyIndex) => {
        readablePages(s).forEach(p => {
          if (pageText(p).includes(q)) results.push({story:s, storyIndex, page:p});
        });
      });
      return results.sort((a,b) => a.storyIndex - b.storyIndex || b.page.pid - a.page.pid);
    }
    function renderList() {
      const s = story();
      const q = state.query;
      const available = readablePages();
      const results = q ? searchResults(q) : available.slice().reverse().map(p => ({story:s, storyIndex:state.storyIndex, page:p}));
      $("resultInfo").textContent = q ? `${results.length} 個結果` : `${available.length} 頁，可用頁面選單快速跳頁`;
      $("pageList").classList.toggle("searching", Boolean(q));
      $("pageList").innerHTML = results.map(result => {
        const p = result.page;
        const active = result.storyIndex === state.storyIndex && p.pid === state.pid;
        const prefix = q ? `${result.story.title} / ` : "";
        return `<button class="page-btn ${active?'active':''}" data-story-index="${result.storyIndex}" data-pid="${p.pid}"><small>${p.date || ('#'+p.pid)}</small>${escapeHtml(prefix + (p.title || '(無標題)'))}</button>`;
      }).join("");
      $("pageList").querySelectorAll("button").forEach(btn => btn.addEventListener("click", () => {
        state.home = false;
        state.storyIndex = Number(btn.dataset.storyIndex);
        state.pid = Number(btn.dataset.pid);
        render();
        updateUrl();
      }));
    }
    function renderPage() {
      const s = story();
      const p = page();
      const pages = sortedPages();
      const index = pages.findIndex(item => item.pid === p.pid);
      $("pageTitle").textContent = p.title || "(無標題)";
      $("pageMeta").textContent = `${s.title} / ${s.author} / 第 ${p.pid} 頁${p.date ? " / " + p.date : ""}`;
      $("pageBody").classList.toggle("empty-body", !stripHtml(p.htmlBody || "").trim());
      $("pageBody").innerHTML = p.htmlBody || "<p class='empty'>無正文</p>";
      $("pageSelect").innerHTML = pages.slice().reverse().map(item => `<option value="${item.pid}">第 ${item.pid} 頁${item.date ? " / " + escapeHtml(item.date) : ""} / ${escapeHtml(item.title || "(無標題)")}</option>`).join("");
      $("pageSelect").value = String(p.pid);
      $("prevPage").disabled = index <= 0;
      $("nextPage").disabled = index < 0 || index >= pages.length - 1;
      const comments = p.comments || [];
      $("comments").innerHTML = comments.length ? comments.map((comment, idx) => renderComment(comment, idx)).join("") : "<div class='empty'>這一頁沒有提問或回覆。</div>";
      renderCommentPins(comments);
    }
    function renderCommentPins(comments) {
      const body = $("pageBody");
      body.querySelectorAll(".comment-pin").forEach(node => node.remove());
      comments.forEach((comment, idx) => {
        const pos = comment.position || {};
        const rx = typeof pos.rx === "number" ? pos.rx : Number(comment.rx);
        if (!Number.isFinite(rx)) return;
        const button = document.createElement("button");
        button.type = "button";
        button.className = "comment-pin";
        button.dataset.tuid = comment.tuid || "";
        button.setAttribute("aria-label", `提問 ${idx + 1}`);
        button.title = `提問 ${idx + 1}`;
        button.style.top = `${Math.max(0, Math.min(100, (1 - rx) * 100))}%`;
        button.addEventListener("click", () => focusComment(comment.tuid));
        body.appendChild(button);
      });
    }
    function focusComment(tuid) {
      if (!tuid) return;
      document.querySelectorAll(".comment.active,.comment-pin.active").forEach(node => node.classList.remove("active"));
      document.querySelectorAll(`.comment-pin[data-tuid="${cssEscape(tuid)}"]`).forEach(node => node.classList.add("active"));
      const target = document.getElementById(`comment-${tuid}`);
      if (target) {
        target.classList.add("active");
        target.scrollIntoView({behavior:"smooth", block:"center"});
      }
    }
    function focusPin(tuid) {
      if (!tuid) return;
      document.querySelectorAll(".comment.active,.comment-pin.active").forEach(node => node.classList.remove("active"));
      const pin = document.querySelector(`.comment-pin[data-tuid="${cssEscape(tuid)}"]`);
      const target = document.getElementById(`comment-${tuid}`);
      if (pin) {
        pin.classList.add("active");
        pin.scrollIntoView({behavior:"smooth", block:"center"});
      }
      if (target) target.classList.add("active");
    }
    function renderComment(c, index) {
      const items = c.items && c.items.length ? c.items : [{author:c.displayAuthor || c.header, dateText:"", text:c.text || ""}];
      return `<div class="comment" id="comment-${escapeHtml(c.tuid || index)}">${items.map(item => `<div class="reply"><div><span class="reply-author">${escapeHtml(item.author || item.account || "")}</span> <span class="meta">${escapeHtml(item.dateText || "")}</span></div><div>${escapeHtml(item.text || "")}</div></div>`).join("")}</div>`;
    }
    function render() {
      $("storySelect").value = String(state.storyIndex);
      renderList();
      $("homeStats").hidden = !state.home;
      $("eventIntros").hidden = !state.home || !(state.manifest.eventIntros || []).length;
      $("pageHead").hidden = state.home;
      $("pageBody").hidden = state.home;
      $("commentsSection").hidden = state.home;
      if (state.home) return;
      renderPage();
    }
    function escapeHtml(value) {
      return String(value || "").replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
    }
    function stripHtml(value) {
      const div = document.createElement("div");
      div.innerHTML = value || "";
      return div.textContent || "";
    }
    function escapeJs(value) {
      return String(value || "").replace(/\\/g, "\\\\").replace(/'/g, "\\'");
    }
    function cssEscape(value) {
      return String(value || "").replace(/[^A-Za-z0-9_-]/g, ch => `\\${ch}`);
    }
    load().catch(err => {
      document.body.innerHTML = `<pre style="padding:20px;color:#900">${escapeHtml(err.stack || err)}</pre>`;
    });
  </script>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="account.json")
    parser.add_argument("--out", default="offline_reader")
    args = parser.parse_args()

    root = Path.cwd()
    out_dir = root / args.out
    data_dir = out_dir / "data"
    stories_dir = data_dir / "stories"
    stories_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "assets").mkdir(parents=True, exist_ok=True)

    account = load_account_config(root / args.config)
    session = make_session()
    print(f"Logging in {account.account}", flush=True)
    login(session, account)

    unique_urls = []
    for story_url in account.story_urls:
        canonical = parse_story_url(story_url)[2]
        if canonical not in unique_urls:
            unique_urls.append(canonical)

    asset_map: Dict[str, str] = {}
    failures: Dict[str, str] = {}
    stories_manifest = []
    full_stories = []
    for story_url in unique_urls:
        story = fetch_story(session, story_url, out_dir, asset_map, failures)
        full_stories.append(story)
        story_path = stories_dir / f"{story['slug']}.json"
        story_path.write_text(json.dumps(story, ensure_ascii=False, indent=2), encoding="utf-8")
        stories_manifest.append({
            "slug": story["slug"],
            "title": story["title"],
            "author": story["author"],
            "url": story["url"],
            "sid": story["sid"],
            "tailPid": story["tailPid"],
            "pageCount": story["pageCount"],
            "path": f"data/stories/{story['slug']}.json",
        })

    manifest = {
        "title": "艾比索交換日記離線閱讀器",
        "sourceEvent": account.event_url,
        "downloadedAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "stories": stories_manifest,
        "assetFailures": failures,
    }
    (data_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    app_data = {"manifest": manifest, "stories": full_stories}
    (data_dir / "app-data.js").write_text(
        "window.EPISODE_DIARY_DATA = "
        + json.dumps(app_data, ensure_ascii=False, separators=(",", ":"))
        + ";\n",
        encoding="utf-8",
    )
    write_reader(out_dir)
    print(f"Done: {out_dir / 'index.html'}", flush=True)
    if failures:
        print(f"Asset failures: {len(failures)}; see data/manifest.json", flush=True)


if __name__ == "__main__":
    main()
