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
from typing import Dict, Iterable, List, Optional, Tuple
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


class ReaderError(Exception):
    """A problem the user can act on; shown as one line instead of a traceback."""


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
        raise ReaderError(f"找不到設定檔 {path.name}。請先執行 cp account.example.json account.json 並填入自己的資料。") from exc
    except json.JSONDecodeError as exc:
        raise ReaderError(f"{path.name} 不是有效的 JSON（第 {exc.lineno} 行附近）。") from exc

    required = ["event_url", "account", "password", "story_urls"]
    missing = [key for key in required if not payload.get(key)]
    if missing:
        raise ReaderError(f"{path.name} 缺少必要欄位：{', '.join(missing)}")
    if not isinstance(payload["story_urls"], list) or not payload["story_urls"]:
        raise ReaderError("story_urls 必須是至少有一個網址的清單。")

    story_urls = []
    for url in payload["story_urls"]:
        if not isinstance(url, str) or "/read/" not in url:
            raise ReaderError(f"story_urls 裡的網址不是日記頁面（需含 /read/）：{url!r}")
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
    raise ReaderError(f"登入失敗，請確認帳號與密碼。（Episode 代碼 {payload.get('CODE')}）")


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
        raise ReaderError(f"日記網址格式不對，應為 https://episode.cc/read/作者/日記：{url}")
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
        raise ReaderError(f"讀不到這本日記，請確認網址正確，而且這個帳號有權限閱讀：{story_url}")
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
  <meta http-equiv="Content-Security-Policy" content="img-src 'self' data: blob:">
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
    button { font-family:inherit; }
    :focus-visible { outline:2px solid rgba(245,245,245,.85); outline-offset:2px; }
    #main:focus, #pageTitle:focus, .comment:focus { outline:none; }
    mark { background:rgba(240,214,140,.28); color:#fff; border-radius:2px; }
    .skip { position:absolute; left:-999px; top:8px; z-index:20; padding:8px 14px; background:#222; }
    .skip:focus { left:8px; }
    a { color:inherit; text-decoration:none; border-bottom:1px dotted var(--faint); }
    .app { display:grid; grid-template-columns:320px minmax(0,1fr); min-height:100vh; align-content:start; }
    aside {
      position:sticky;
      top:0;
      height:100vh;
      overflow:auto;
      display:flex;
      flex-direction:column;
      padding:14px 13px 0;
      color:var(--ink);
      background:rgba(0,0,0,.58);
      border-right:1px solid rgba(238,238,238,.18);
      box-shadow:8px 0 24px rgba(0,0,0,.28);
    }
    main { width:100%; max-width:980px; padding:20px clamp(20px, 5vw, 70px) 56px; }
    .topbar { margin-bottom:8px; }
    .brand { display:flex; align-items:center; gap:12px; min-height:36px; padding:4px; border:0; border-radius:4px; background:none; color:var(--ink); font-size:14px; cursor:pointer; }
    .brand:hover { background:var(--hover); }
    .quick { display:none; }
    .menu { flex:1; min-height:0; display:flex; flex-direction:column; }
    .menu > * { flex-shrink:0; }
    .sr-only { position:absolute; width:1px; height:1px; overflow:hidden; clip-path:inset(50%); white-space:nowrap; }
    .ep { font-size:25px; font-weight:bold; opacity:.72; line-height:1; }
    h1 { font-size:14px; font-weight:normal; margin:0; }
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
    .event-note { color:var(--ink); line-height:1.75; white-space:pre-line; }
    .event-date { color:var(--muted); font-size:13px; margin-top:10px; }
    .cover-kicker { display:flex; align-items:center; gap:12px; color:var(--muted); font-size:13px; margin-bottom:14px; }
    .cover-avatars { display:flex; }
    .cover-avatar {
      width:44px;
      height:44px;
      border-radius:50%;
      object-fit:cover;
      border:2px solid rgba(245,245,245,.42);
      box-shadow:0 6px 16px rgba(0,0,0,.28);
      background:#222;
    }
    .cover-avatar + .cover-avatar { margin-left:-12px; }
    .cover-title { margin:0; color:#fff; font-size:28px; line-height:1.3; overflow-wrap:anywhere; }
    .cover-author { color:var(--muted); font-size:14px; }
    .cover-actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:8px; }
    .cover-actions button, .menu-toggle {
      min-height:40px;
      padding:6px 16px;
      border:1px solid var(--line);
      border-radius:4px;
      background:rgba(18,18,18,.78);
      color:var(--ink);
      font-size:15px;
      cursor:pointer;
    }
    .cover-actions button:first-child { background:rgba(245,245,245,.14); border-color:rgba(245,245,245,.42); }
    .cover-actions button:hover, .menu-toggle:hover, .nav-btn:hover:not(:disabled), .foot-btn:hover { background:rgba(245,245,245,.22); }
    .cover-x { color:var(--muted); font-size:20px; margin:8px 0 4px; }
    .cover-books.pair { display:grid; grid-template-columns:minmax(0,1fr) auto minmax(0,1fr); gap:18px; }
    .cover-books.pair .cover-x { align-self:start; margin:4px 0 0; }
    .partner { margin-top:6px; padding:4px 0; min-height:32px; border:0; background:none; color:var(--ink); font-size:15px; text-align:left; text-decoration:underline; text-decoration-color:var(--faint); text-underline-offset:4px; cursor:pointer; }
    .partner:hover { text-decoration-color:currentColor; }
    .cover-meta {
      margin-top:18px;
      padding-top:13px;
      border-top:1px solid rgba(238,238,238,.14);
      color:var(--muted);
      font-size:13px;
      line-height:1.6;
    }
    .cover-dates { color:rgba(238,238,238,.76); margin-bottom:5px; }
    label { display:block; font-size:13px; color:var(--muted); margin:12px 0 5px; }
    select, input {
      width:100%;
      min-height:38px;
      font:14px/1.4 "PMingLiU","MingLiU","新細明體","Noto Serif TC",serif;
      color:var(--ink);
      background:rgba(18,18,18,.78);
      border:1px solid var(--line);
      border-radius:4px;
      padding:7px 28px 7px 9px;
      text-overflow:ellipsis;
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
    select:focus, input:focus { border-color:rgba(245,245,245,.7); }
    option { background:#202020; color:var(--ink); }
    #storySelect, #pageSelect, #searchInput { font-size:16px; }
    .pager { display:grid; grid-template-columns:36px 1fr 36px; gap:6px; align-items:center; }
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
    .list-head { display:flex; align-items:center; justify-content:space-between; gap:10px; margin-top:8px; }
    .list-head button { flex:none; min-height:32px; padding:3px 10px; border:1px solid var(--line); border-radius:4px; background:none; color:var(--ink); font-size:13px; cursor:pointer; }
    .list-head button:hover { background:var(--hover); }
    .pin-note { margin:-6px 0 12px; color:var(--muted); font-size:13px; }
    .page-list:empty { display:none; }
    .page-list { position:relative; flex:1 1 0; min-height:180px; overflow:auto; margin:10px 0 0; padding:3px 3px 18px; }
    .page-btn + .page-btn { margin-top:2px; }
    .page-btn {
      width:100%;
      min-height:36px;
      display:grid;
      grid-template-columns:78px minmax(0,1fr);
      align-items:baseline;
      gap:8px;
      text-align:left;
      border:0;
      border-radius:4px;
      background:transparent;
      color:var(--ink);
      cursor:pointer;
      padding:5px 7px;
      font:15px/1.45 "PMingLiU","MingLiU","新細明體","Noto Serif TC",serif;
    }
    .page-btn:hover, .page-btn.active { background:var(--hover); }
    .page-btn.active { color:#fff; box-shadow:inset 2px 0 0 rgba(245,245,245,.7); }
    .page-btn small { color:var(--muted); font-size:13px; white-space:nowrap; }
    .page-btn > span { overflow-wrap:anywhere; }
    .hit-story, .hit-text { display:block; color:var(--muted); font-size:13px; }
    .page-head {
      max-width:46em;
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
      color:var(--ink);
      background:rgba(0,0,0,.38);
      border:1px solid rgba(245,245,245,.18);
      border-radius:4px;
      box-shadow:5px 5px 20px 5px rgba(0,0,0,.36);
      padding:28px 30px;
      overflow-wrap:anywhere;
    }
    .body.has-pins { padding-right:48px; }
    .body > :first-child { margin-top:0; }
    .body > p:last-of-type { margin-bottom:0; }
    .image-missing { padding:22px 16px; border:1px dashed var(--faint); border-radius:4px; color:var(--muted); font-size:14px; text-align:center; }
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
      right:10px;
      z-index:2;
    }
    .comment-pin, .comment-num {
      width:26px;
      height:26px;
      padding:0;
      border:1px solid rgba(245,245,245,.5);
      border-radius:50%;
      background:#1c1c1c;
      color:#fff;
      font-size:13px;
      line-height:1;
      cursor:pointer;
    }
    .comment-pin::after { content:""; position:absolute; inset:-3px -11px; }
    .comment-pin.roomy::after { inset:-9px; }
    .comment-num { position:relative; float:right; margin-left:10px; }
    .comment-num::after { content:""; position:absolute; inset:-9px; }
    .comment-pin:hover, .comment-num:hover { background:#4a4a4a; }
    .comment-pin.active, .comment.active .comment-num { background:#f0f0f0; color:#111; }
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
    .page-foot { max-width:46em; display:grid; grid-template-columns:1fr 1fr; gap:10px; margin-top:28px; }
    .foot-btn { min-height:60px; min-width:0; padding:9px 14px; border:1px solid var(--line); border-radius:4px; background:rgba(18,18,18,.78); color:var(--ink); text-align:left; font-size:16px; line-height:1.4; cursor:pointer; }
    .foot-btn.next { grid-column:2; text-align:right; }
    .foot-btn small { display:block; color:var(--muted); font-size:13px; }
    .foot-btn span { display:block; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
    .notice { max-width:36em; margin:0 auto; padding:14vh 24px 40px; }
    .notice h1 { margin:18px 0 10px; font-size:26px; font-weight:bold; line-height:1.35; }
    .notice details { margin-top:22px; color:var(--muted); font-size:14px; }
    .notice summary { cursor:pointer; min-height:32px; }
    .notice code { overflow-wrap:anywhere; }
    .empty { color:var(--muted); }
    .search-hit { font-size:13px; line-height:1.5; color:var(--muted); }
    @media (max-width: 780px), (max-height: 480px) {
      .app { display:block; }
      aside {
        display:block;
        z-index:10;
        height:auto;
        overflow:visible;
        padding:6px 10px;
        background:#0c0c0c;
        border-right:0;
        border-bottom:1px solid rgba(238,238,238,.18);
        box-shadow:0 4px 16px rgba(0,0,0,.4);
      }
      .topbar { display:flex; align-items:center; justify-content:space-between; margin:0; }
      .brand { gap:9px; min-height:44px; font-size:13px; white-space:nowrap; }
      .ep { font-size:21px; }
      .quick { display:flex; gap:6px; }
      .quick .nav-btn { width:44px; height:44px; font-size:20px; }
      .menu-toggle { min-height:44px; min-width:104px; padding:6px 10px; }
      .menu {
        display:none;
        position:absolute;
        left:0;
        right:0;
        top:100%;
        max-height:calc(100vh - 58px);
        max-height:calc(100dvh - 58px);
        overflow:auto;
        overscroll-behavior:contain;
        padding:0 14px 12px;
        background:#0c0c0c;
        border-bottom:1px solid var(--line);
        box-shadow:0 16px 30px rgba(0,0,0,.6);
      }
      .open .menu { display:flex; }
      select, input { min-height:44px; }
      .pager { display:block; }
      .pager .nav-btn { display:none; }
      .page-list { flex:0 1 auto; padding-bottom:0; }
      .page-btn, .list-head button { min-height:44px; }
      .page-btn { padding:10px 7px; }
      main { padding:14px 16px 36px; }
      h2 { font-size:22px; }
      .home-covers, .event-intros { max-width:none; gap:10px; }
      .event-intros { margin:4px 0 10px; }
      .home-covers { margin:0 0 18px; }
      .event-card, .cover-card { padding:18px 18px 16px; }
      .event-avatar { width:42px; height:42px; }
      .event-name { font-size:20px; }
      .event-note { line-height:1.65; }
      .cover-title { font-size:25px; }
      .cover-actions button, .partner { min-height:44px; }
      .cover-books.pair { display:block; }
      .cover-books.pair .cover-x { margin:8px 0 4px; }
      .topline { display:none; }
      .page-head { min-height:0; margin:10px 0 12px; }
      .body { max-width:none; padding:18px; }
      .body.has-pins { padding-right:46px; }
      .body img { margin-left:auto; margin-right:auto; }
      .comments, .page-foot { max-width:none; }
    }
  </style>
</head>
<body>
  <a class="skip" href="#main">跳到內容</a>
  <div id="app" class="app">
    <aside id="sidebar" aria-label="日記導覽">
      <div class="topbar">
        <h1><button id="homeLink" class="brand" type="button" title="回到封面"><span class="ep">Ep</span><span>交換日記</span></button></h1>
        <div class="quick">
          <button id="quickPrev" class="nav-btn" type="button" aria-label="上一頁">‹</button>
          <button id="quickNext" class="nav-btn" type="button" aria-label="下一頁">›</button>
          <button id="menuToggle" class="menu-toggle" type="button" aria-expanded="false" aria-controls="menuPanel">目錄與搜尋</button>
        </div>
      </div>
      <div id="menuPanel" class="menu">
        <label for="storySelect">日記</label>
        <select id="storySelect"></select>
        <label for="searchInput">搜尋所有日記</label>
        <input id="searchInput" type="search" placeholder="標題、正文、留言" autocomplete="off">
        <label for="pageSelect">頁面</label>
        <div class="pager">
          <button id="prevPage" class="nav-btn" type="button" title="上一頁（←）" aria-label="上一頁">‹</button>
          <select id="pageSelect"></select>
          <button id="nextPage" class="nav-btn" type="button" title="下一頁（→）" aria-label="下一頁">›</button>
        </div>
        <div class="list-head">
          <div id="resultInfo" class="search-hit" role="status"></div>
          <button id="orderToggle" type="button"></button>
          <button id="clearSearch" type="button">清除搜尋</button>
        </div>
        <div id="pageList" class="page-list"></div>
      </div>
    </aside>
    <main id="main" tabindex="-1">
      <div id="announce" class="sr-only" aria-live="polite"></div>
      <div class="topline">Ep 交換日記 | 離線閱讀</div>
      <section id="eventIntros" class="event-intros" aria-label="活動介紹"></section>
      <section id="homeStats" class="home-covers" aria-label="日記封面"></section>
      <div id="pageHead" class="page-head">
        <h2 id="pageTitle" tabindex="-1"></h2>
        <div id="pageMeta" class="meta"></div>
        <button id="partnerLink" class="partner" type="button"></button>
      </div>
      <article id="pageBody" class="body"></article>
      <section id="commentsSection" aria-labelledby="commentsTitle">
        <h3 id="commentsTitle">提問與回覆</h3>
        <p id="pinNote" class="pin-note">編號對應正文旁的標記，標示提問在原文的大約位置。</p>
        <div id="comments" class="comments"></div>
      </section>
      <nav id="pageFoot" class="page-foot" aria-label="翻頁">
        <button id="footPrev" class="foot-btn" type="button"></button>
        <button id="footNext" class="foot-btn next" type="button"></button>
      </nav>
    </main>
  </div>
  <noscript><p class="notice">這份閱讀器需要開啟 JavaScript 才能顯示日記。</p></noscript>
  <script src="data/app-data.js"></script>
  <script>
    const state = { manifest:null, stories:[], storyIndex:0, pid:0, query:"", terms:[], oldestFirst:false, home:false };
    const UNNAMED_IMAGE = "日記圖片（沒有說明）";
    const LAST_READ_KEY = "episode-diary-last-read";
    let currentUrl = location.pathname + location.search;
    const readableCache = new Map();
    const textCache = new Map();
    const pairOf = new Map();
    const compactLayout = matchMedia("(max-width: 780px), (max-height: 480px)");
    // 先記住閱讀器自己的元素，日記內容就算用了相同的 id 也不會被誤認。
    const elements = new Map([...document.querySelectorAll("[id]")].map(node => [node.id, node]));
    const $ = (id) => elements.get(id);
    async function load() {
      if (window.EPISODE_DIARY_DATA) {
        state.manifest = window.EPISODE_DIARY_DATA.manifest;
        state.stories = window.EPISODE_DIARY_DATA.stories;
      } else {
        state.manifest = await (await fetch("data/manifest.json")).json();
        state.stories = await Promise.all(state.manifest.stories.map(async s => await (await fetch(s.path)).json()));
      }
      // 日記依原始順序兩本一組；先記下配對再濾掉空的日記，後面的日記才不會遞補成別人的對象。
      state.stories.forEach((s, i) => pairOf.set(s, Math.floor(i / 2)));
      state.stories = state.stories.filter(s => s.pages && s.pages.length);
      if (!state.stories.length) {
        showNotice("這份閱讀器裡還沒有日記", ["目前沒有可以閱讀的內容。", "如果這份閱讀器是你自己建立的，請確認 account.json 的 story_urls 有填入日記網址，再重新執行 download_episode_diaries.py。"]);
        return;
      }
      renderEventIntros();
      $("storySelect").innerHTML = '<option value="" disabled hidden>選擇日記</option>' + state.stories.map((s,i) => `<option value="${i}">${escapeHtml(s.title)} | ${escapeHtml(s.author)}</option>`).join("");
      $("storySelect").addEventListener("change", e => {
        clearSearch();
        setMenu(false);
        const index = Number(e.target.value);
        const pages = readablePages(state.stories[index]);
        const saved = pages.find(p => p.pid === lastRead()[storyId(state.stories[index])]);
        openPage(index, (saved || pages[pages.length - 1]).pid);
      });
      $("pageSelect").addEventListener("change", e => { openPage(state.storyIndex, Number(e.target.value), {remember:true}); setMenu(false); });
      $("clearSearch").addEventListener("click", () => { clearSearch(); renderList(); $("searchInput").focus(); });
      $("orderToggle").addEventListener("click", () => {
        state.oldestFirst = !state.oldestFirst;
        renderList();
        renderPageOptions();
      });
      // 螢幕鍵盤可能讓畫面變矮而切換成精簡版面；先標成展開，搜尋欄才不會在打字時消失。
      $("searchInput").addEventListener("focus", () => setMenu(true, true));
      $("searchInput").addEventListener("blur", () => { if (!$("menuToggle").offsetParent) setMenu(false); });
      ["prevPage", "quickPrev"].forEach(id => $(id).addEventListener("click", () => movePage(-1)));
      ["nextPage", "quickNext"].forEach(id => $(id).addEventListener("click", () => movePage(1)));
      $("footPrev").addEventListener("click", () => movePage(-1, true));
      $("footNext").addEventListener("click", () => movePage(1, true));
      $("homeLink").addEventListener("click", () => {
        setMenu(false);
        clearSearch();
        pushUrl(location.pathname);
        state.home = true;
        render();
        window.scrollTo(0, 0);
      });
      let searchTimer = 0;
      const search = e => {
        // 注音、拼音選字途中不搜尋，避免結果閃爍。
        if (e.isComposing) return;
        clearTimeout(searchTimer);
        searchTimer = setTimeout(() => { setQuery($("searchInput").value); renderList(); $("pageList").scrollTop = 0; }, 120);
      };
      $("searchInput").addEventListener("input", search);
      $("searchInput").addEventListener("compositionend", () => search({}));
      $("menuToggle").addEventListener("click", () => setMenu(!$("sidebar").classList.contains("open")));
      document.addEventListener("click", e => { if (!$("sidebar").contains(e.target)) setMenu(false); });
      document.addEventListener("focusin", e => { if ($("sidebar").classList.contains("open") && !$("sidebar").contains(e.target)) setMenu(false); });
      compactLayout.addEventListener("change", coverMain);
      document.addEventListener("keydown", onKey);
      $("partnerLink").addEventListener("click", () => openPage(Number($("partnerLink").dataset.storyIndex), Number($("partnerLink").dataset.pid), {focus:true}));
      $("pageList").addEventListener("keydown", moveInList);
      window.addEventListener("popstate", () => {
        // 日記裡的 # 連結也會觸發 popstate；網址沒有換頁時維持原處。
        if (location.pathname + location.search === currentUrl) return;
        currentUrl = location.pathname + location.search;
        setMenu(false);
        applyUrlState();
        render();
      });
      new ResizeObserver(layoutPins).observe($("pageBody"));
      applyUrlState();
      render();
    }
    function onKey(e) {
      if (e.key === "Escape" && $("sidebar").classList.contains("open")) {
        setMenu(false);
        $("menuToggle").focus();
        return;
      }
      if (state.home || e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
      if (e.target.closest && e.target.closest("input,select,textarea,video,audio,[contenteditable]")) return;
      if (e.key === "ArrowLeft") movePage(-1);
      if (e.key === "ArrowRight") movePage(1);
    }
    function setMenu(open, keepScroll) {
      const toggle = $("menuToggle");
      const focused = document.activeElement;
      const closing = !open && $("sidebar").classList.contains("open");
      if (closing && toggle.offsetParent && (focused === document.body || $("menuPanel").contains(focused))) toggle.focus({preventScroll:true});
      $("sidebar").classList.toggle("open", open);
      coverMain();
      $("menuToggle").setAttribute("aria-expanded", String(open));
      $("menuToggle").textContent = open ? "關閉" : "目錄與搜尋";
      if (open && !keepScroll && !state.query) revealActive();
    }
    function coverMain() {
      // 精簡版面的目錄會蓋住正文；這段期間正文不接受焦點與點擊。
      $("main").inert = compactLayout.matches && $("sidebar").classList.contains("open");
    }
    function clearSearch() {
      $("searchInput").value = "";
      setQuery("");
    }
    function setQuery(value) {
      state.query = value.trim().toLowerCase();
      // 空白分隔的詞要同時出現；2024/4/9 視同 2024-04-09。
      state.terms = state.query.split(/\s+/).filter(Boolean).map(term => /^\d{4}([/.]\d{1,2}){1,2}$/.test(term) ? [term, term.split(/[/.]/).map(part => part.padStart(2, "0")).join("-")] : [term]);
      if (!state.home) refreshHighlights();
    }
    function moveInList(e) {
      const step = {ArrowDown:1, ArrowUp:-1}[e.key];
      const items = [...$("pageList").children];
      const next = step && items[items.indexOf(document.activeElement) + step];
      if (!next) return;
      e.preventDefault();
      items.forEach(item => { item.tabIndex = item === next ? 0 : -1; });
      next.focus();
    }
    function story() { return state.stories[state.storyIndex]; }
    function page() { return readablePages().find(p => p.pid === state.pid) || readablePages()[0]; }
    function readablePages(targetStory = story()) {
      if (!readableCache.has(targetStory)) {
        const pages = targetStory.pages.filter(hasPageContent);
        readableCache.set(targetStory, (pages.length ? pages : targetStory.pages).slice().sort((a,b) => a.pid - b.pid));
      }
      return readableCache.get(targetStory);
    }
    function hasText(html) {
      return Boolean((html || "").replace(/<[^>]*>/g, "").replace(/&nbsp;|&#160;|\s/gi, ""));
    }
    function hasBody(p) {
      return hasText(p.htmlBody) || /<(img|picture|iframe|video|audio|embed|object|svg)\b/i.test(p.htmlBody || "");
    }
    function hasPageContent(p) {
      return hasBody(p) || Boolean((p.comments || []).length);
    }
    function inOrder(pages) {
      return state.oldestFirst ? pages : pages.slice().reverse();
    }
    function pageLabel(p) {
      return p.pid === 0 ? "封面" : `第 ${p.pid} 頁`;
    }
    function renderPageOptions() {
      $("pageSelect").innerHTML = '<option value="" disabled hidden>選擇頁面</option>' + inOrder(readablePages()).map(p => `<option value="${p.pid}">${pageLabel(p)} / ${escapeHtml(p.title || "(無標題)")}${p.date ? " / " + escapeHtml(p.date) : ""}</option>`).join("");
      $("pageSelect").value = state.home ? "" : String(state.pid);
    }
    function storyId(s) { return s.slug || s.storyKey || s.title; }
    function lastRead() {
      try { return JSON.parse(localStorage.getItem(LAST_READ_KEY)) || {}; } catch (err) { return {}; }
    }
    function rememberPage() {
      try { localStorage.setItem(LAST_READ_KEY, JSON.stringify({...lastRead(), [storyId(story())]:state.pid})); } catch (err) {}
    }
    function renderHomeCovers() {
      const groups = [];
      const last = lastRead();
      for (let index = 0, pair; index < state.stories.length; index += pair.length) {
        pair = state.stories.filter(s => pairOf.get(s) === pairOf.get(state.stories[index]));
        const allPages = pair.flatMap(s => readablePages(s));
        const comments = pair.flatMap(s => s.pages.flatMap(p => p.comments || []));
        const replies = comments.reduce((sum, c) => sum + Math.max(0, (c.items || []).length - 1), 0);
        groups.push({pair, firstIndex:index, pages:allPages.length, comments:comments.length, replies, dateRange:dateRange(allPages)});
      }
      $("homeStats").innerHTML = groups.map(group => {
        const avatars = group.pair.filter(s => s.avatar && !isRemote(s.avatar)).map(s => `<img class="cover-avatar" src="${escapeHtml(s.avatar)}" alt="">`).join("");
        const books = group.pair.map((s, offset) => {
          const index = group.firstIndex + offset;
          const title = escapeHtml(s.title || s.storyKey);
          const pages = readablePages(s);
          const count = pages.length;
          const resume = pages.slice(0, -1).find(p => p.pid === last[storyId(s)]);
          return `${offset ? '<div class="cover-x" aria-hidden="true">x</div>' : ""}<div class="cover-book">
            <h2 class="cover-title">${title}</h2>
            <div class="cover-author">${escapeHtml(s.author || "")} · ${formatNumber(count)} 頁</div>
            <div class="cover-actions">
              ${resume ? `<button type="button" data-story-index="${index}" data-pid="${resume.pid}" aria-label="${title}：繼續讀${pageLabel(resume)}">繼續讀${pageLabel(resume)}</button>` : ""}
              <button type="button" data-story-index="${index}" data-pid="${pages[0].pid}" aria-label="${title}：${count > 1 ? "從頭開始讀" : "開始讀"}">${count > 1 ? "從頭開始讀" : "開始讀"}</button>
              ${count > 1 ? `<button type="button" data-story-index="${index}" data-pid="${pages[count - 1].pid}" aria-label="${title}：讀最新一頁">讀最新一頁</button>` : ""}
            </div>
          </div>`;
        }).join("");
        return `<article class="cover-card">
          <div class="cover-kicker">${avatars ? `<span class="cover-avatars">${avatars}</span>` : ""}${group.pair.length > 1 ? "交換日記" : "日記"}</div>
          <div class="cover-books ${group.pair.length > 1 ? "pair" : ""}">${books}</div>
          <div class="cover-meta">${group.dateRange ? `<div class="cover-dates">${escapeHtml(group.dateRange)}</div>` : ""}共 ${formatNumber(group.pages)} 頁 · ${formatNumber(group.comments)} 則提問 · ${formatNumber(group.replies)} 則回覆</div>
        </article>`;
      }).join("");
      $("homeStats").querySelectorAll("button").forEach(btn => btn.addEventListener("click", () => {
        openPage(Number(btn.dataset.storyIndex), Number(btn.dataset.pid), {focus:true});
      }));
    }
    function renderEventIntros() {
      const intros = state.manifest.eventIntros || [];
      $("eventIntros").innerHTML = intros.map(intro => `<article class="event-card">
        <div class="event-author">
          ${intro.avatar && !isRemote(intro.avatar) ? `<img class="event-avatar" src="${escapeHtml(intro.avatar)}" alt="">` : ""}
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
      return dates[0] === dates[dates.length - 1] ? dates[0] : `${dates[0]} – ${dates[dates.length - 1]}`;
    }
    // 只有翻頁或從目錄選頁才更新閱讀進度；看一眼對方日記、最新一頁或搜尋結果不會蓋掉它。
    function openPage(storyIndex, pid, {focus, toMatch, remember} = {}) {
      state.home = false;
      state.storyIndex = storyIndex;
      state.pid = pid;
      // 先存網址再重畫，瀏覽器才會記住離開前的捲動位置。
      updateUrl();
      if (remember) rememberPage();
      render();
      window.scrollTo(0, 0);
      $("announce").textContent = $("pageTitle").textContent;
      if (focus) $("pageTitle").focus({preventScroll:true});
      const hit = toMatch && ($("pageBody").querySelector("mark[data-hit]") || $("comments").querySelector("mark[data-hit]"));
      if (!hit) return;
      const comment = hit.closest(".comment");
      if (comment) markPair(comment.dataset.index);
      if (hit.getBoundingClientRect().bottom > innerHeight * .75) hit.scrollIntoView({block:"center"});
    }
    function movePage(delta, focus) {
      const pages = readablePages();
      const next = pages[pages.findIndex(p => p.pid === state.pid) + delta];
      if (next) openPage(state.storyIndex, next.pid, {focus, remember:true});
    }
    function applyUrlState() {
      const params = new URLSearchParams(location.search);
      state.home = !params.has("story") && !params.has("pid");
      const storyIndex = findStoryIndex(params.get("story"));
      state.storyIndex = storyIndex >= 0 ? storyIndex : 0;
      const pidParam = Number(params.get("pid"));
      const pages = readablePages();
      const nearest = pages.find(p => p.pid === pidParam) || pages.slice().reverse().find(p => p.pid < pidParam) || pages[pages.length - 1];
      state.pid = nearest.pid;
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
      pushUrl(`${location.pathname}?${params.toString()}`);
    }
    function pushUrl(next) {
      // content:// 等開啟方式可能不允許改網址；閱讀功能不應因此中斷。
      try {
        if (next === currentUrl) return;
        history.pushState(null, "", next);
        currentUrl = location.pathname + location.search;
      } catch (err) {}
    }
    function pageText(p) {
      if (!textCache.has(p)) {
        const body = textNodes(safeBody(p.htmlBody)).map(node => node.data).join("");
        const text = [p.title, p.date, body, ...(p.comments || []).flatMap(c => c.items && c.items.length ? c.items.map(i => `${i.author || ""} ${i.text || ""}`) : [c.header, c.text])].filter(Boolean).join(" ");
        textCache.set(p, {body, text});
      }
      return textCache.get(p);
    }
    function searchResults() {
      return state.stories.flatMap((s, storyIndex) => inOrder(readablePages(s))
        .filter(p => { const text = pageText(p).text.toLowerCase(); return state.terms.every(forms => forms.some(form => text.includes(form))); })
        .map(p => ({story:s, storyIndex, page:p})));
    }
    function termPattern() {
      return new RegExp(`(${state.terms.flat().map(term => term.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})`, "gi");
    }
    function snippet(p) {
      const fields = [pageText(p).body, ...(p.comments || []).flatMap(c => c.items && c.items.length ? c.items.map(i => `${i.author || ""}：${i.text || ""}`) : [c.text])];
      const text = fields.find(value => value && value.search(termPattern()) >= 0);
      if (!text) return "";
      const start = Math.max(0, text.search(termPattern()) - 12);
      const end = start + 52;
      return `${start ? "…" : ""}${markText(text.slice(start, end))}${end < text.length ? "…" : ""}`;
    }
    function markText(text) {
      if (!state.terms.length) return escapeHtml(text);
      return text.split(termPattern()).map((part, i) => i % 2 ? `<mark>${escapeHtml(part)}</mark>` : escapeHtml(part)).join("");
    }
    function renderList() {
      const q = state.query;
      const available = readablePages();
      const results = q ? searchResults() : inOrder(available).map(p => ({story:story(), storyIndex:state.storyIndex, page:p}));
      const focused = $("pageList").contains(document.activeElement) ? document.activeElement.dataset : null;
      $("orderToggle").hidden = Boolean(q);
      $("orderToggle").textContent = state.oldestFirst ? "由舊到新" : "由新到舊";
      $("orderToggle").setAttribute("aria-label", `目前${$("orderToggle").textContent}，切換排序`);
      $("clearSearch").hidden = !q;
      $("resultInfo").textContent = !q ? `《${story().title}》共 ${available.length} 頁` : results.length ? `所有日記中有 ${results.length} 頁符合` : "找不到符合的頁面。可以搜尋標題、正文、留言和日期，多個詞用空白隔開。";
      $("pageList").innerHTML = results.map(result => {
        const p = result.page;
        const active = !state.home && result.storyIndex === state.storyIndex && p.pid === state.pid;
        return `<button type="button" class="page-btn ${active ? "active" : ""}" ${active ? 'aria-current="page"' : ""} data-story-index="${result.storyIndex}" data-pid="${p.pid}"><small>${escapeHtml(p.date || ("#" + p.pid))}</small><span>${markText(p.title || "(無標題)")}${q ? `<span class="hit-story">${escapeHtml(result.story.title)}</span><span class="hit-text">${snippet(p)}</span>` : ""}</span></button>`;
      }).join("");
      $("pageList").querySelectorAll("button").forEach(btn => btn.addEventListener("click", () => {
        setMenu(false);
        openPage(Number(btn.dataset.storyIndex), Number(btn.dataset.pid), {focus:true, toMatch:Boolean(state.query), remember:!state.query});
      }));
      const items = [...$("pageList").children];
      const entry = $("pageList").querySelector(".active") || (focused && items.find(item => item.dataset.storyIndex === focused.storyIndex && item.dataset.pid === focused.pid)) || items[0];
      items.forEach(item => { item.tabIndex = item === entry ? 0 : -1; });
      if (focused && entry) entry.focus({preventScroll:true});
      revealActive();
    }
    function revealActive() {
      const list = $("pageList");
      const active = list.querySelector(".active");
      if (!active) return;
      const top = active.offsetTop;
      if (top < list.scrollTop || top + active.offsetHeight > list.scrollTop + list.clientHeight) list.scrollTop = top - list.clientHeight / 2;
    }
    function renderPage() {
      const s = story();
      const p = page();
      const pages = readablePages();
      const index = pages.indexOf(p);
      const title = p.title || "(無標題)";
      document.title = `${title} · ${s.title}`;
      $("pageTitle").textContent = title;
      $("pageMeta").textContent = `${s.title} / ${s.author} / ${pageLabel(p)}${p.date ? " / " + p.date : ""}`;
      if (hasBody(p)) $("pageBody").replaceChildren(...safeNodes(p.htmlBody));
      else $("pageBody").innerHTML = "<p class='empty'>這一頁沒有正文。</p>";
      renderPartner(s, p);
      renderPageOptions();
      setNeighbour(pages[index - 1], ["prevPage", "quickPrev"], "footPrev", "上一頁");
      setNeighbour(pages[index + 1], ["nextPage", "quickNext"], "footNext", "下一頁");
      const comments = p.comments || [];
      $("commentsTitle").textContent = comments.length ? `提問與回覆（${comments.length}）` : "提問與回覆";
      $("comments").innerHTML = comments.length ? comments.map(renderComment).join("") : "<div class='empty'>這一頁沒有提問或回覆。</div>";
      $("comments").querySelectorAll("button").forEach(btn => btn.addEventListener("click", () => focusPair(btn.dataset.index, ".comment-pin")));
      renderCommentPins(comments);
      refreshHighlights();
    }
    function setNeighbour(target, buttonIds, footId, label) {
      buttonIds.forEach(id => { $(id).disabled = !target; });
      $(footId).hidden = !target;
      $(footId).innerHTML = target ? `<small>${label}</small><span>${escapeHtml(target.title || "(無標題)")}</span>` : "";
    }
    function renderPartner(s, p) {
      // 雙方都有可讀的內容時，連到對方日期最接近的一頁。
      const index = state.stories.findIndex(other => other !== s && pairOf.get(other) === pairOf.get(s));
      const partner = state.stories[index];
      const link = $("partnerLink");
      link.hidden = !partner || ![s, partner].every(item => item.pages.some(hasPageContent));
      if (link.hidden) return;
      const pages = readablePages(partner);
      const distance = item => Math.abs(Date.parse(item.date) - Date.parse(p.date));
      const target = pages.reduce((best, item) => distance(item) < distance(best) || Number.isNaN(distance(best)) ? item : best);
      link.dataset.storyIndex = index;
      link.dataset.pid = target.pid;
      link.textContent = `對方的日記：${partner.title}${target.date ? `（${target.date}）` : ""}`;
    }
    function safeNodes(markup) {
      return [...safeBody(markup).childNodes];
    }
    function safeBody(markup) {
      // DOMParser 不會執行內容。直接搬移節點，不再轉回字串，避免重新解析後又出現可執行的部分。
      const doc = new DOMParser().parseFromString("<body>" + (markup || ""), "text/html");
      doc.querySelectorAll("script,noscript,link,meta,base,animate,set").forEach(node => node.remove());
      doc.querySelectorAll("*").forEach(node => [...node.attributes].forEach(attr => {
        const scheme = attr.value.replace(/[\u0000-\u0020]/g, "").toLowerCase();
        if (/^on|^srcdoc$/i.test(attr.name) || /^(javascript|vbscript|data:text\/html)/.test(scheme)) node.removeAttribute(attr.name);
      }));
      blockRemoteImages(doc);
      doc.querySelectorAll("img:not([alt]),img[alt='']").forEach(img => { img.alt = UNNAMED_IMAGE; });
      return doc.body;
    }
    function isRemote(value) {
      try {
        const url = new URL(value, location.href);
        // file://主機/… 在 Windows 會連到網路上的另一台電腦。
        return url.protocol === "file:" ? url.host !== location.host : /^https?:$/.test(url.protocol) && url.origin !== location.origin;
      } catch (err) { return false; }
    }
    function localCss(css) {
      // 逐一看註解、url(…) 與字串，只換掉指向外部的；data: 與本機素材保持原樣。
      return css.replace(/\/\*[\s\S]*?\*\/|url\(\s*(?:"[^"\\\n]*(?:\\[\s\S][^"\\\n]*)*"?|'[^'\\\n]*(?:\\[\s\S][^'\\\n]*)*'?|[^)]*)\s*\)?|"[^"\\\n]*(?:\\[\s\S][^"\\\n]*)*"?|'[^'\\\n]*(?:\\[\s\S][^'\\\n]*)*'?/gi, token => {
        if (token.startsWith("/*")) return token;
        const value = token.replace(/^url\(\s*/i, "").replace(/\s*\)$/, "").replace(/^["']|["']$/g, "");
        return isRemote(value) ? (/^url/i.test(token) ? 'url("about:invalid")' : '"about:invalid"') : token;
      });
    }
    function blockRemoteImages(doc) {
      // 離線閱讀時不自動向外部網站要圖片，以免洩漏閱讀紀錄；讀者仍可自己點開原圖。
      doc.querySelectorAll("style").forEach(node => { node.textContent = localCss(node.textContent); });
      doc.querySelectorAll("*").forEach(node => [...node.attributes].forEach(attr => {
        if (attr.name === "style" || (node.namespaceURI.endsWith("svg") && /url\(/i.test(attr.value))) attr.value = localCss(attr.value);
        if (attr.name === "srcset") {
          const remote = attr.value.split(/\s+|,(?=\s*(?:https?:|\/\/))/i).find(isRemote);
          if (!remote) return;
          node.removeAttribute("srcset");
          if (node.matches("img:not([src])")) node.setAttribute("src", remote);
        }
        const loadsImage = /^(poster|background)$/.test(attr.name) || (/href$/.test(attr.name) && /^(image|feImage)$/i.test(node.localName)) || (attr.name === "src" && node.localName === "input");
        if (loadsImage && isRemote(attr.value)) node.removeAttribute(attr.name);
      }));
      doc.querySelectorAll("img[src],embed[src],object[data]").forEach(node => {
        const source = node.getAttribute(node.localName === "object" ? "data" : "src") || "";
        if (!isRemote(source)) return;
        const url = new URL(source, location.href);
        if (node.localName !== "img" && !/^image\//i.test(node.type) && !/\.(png|jpe?g|gif|webp|avif|svg|bmp)$/i.test(url.pathname)) return;
        node.replaceWith(missingImage(node.alt, url.href.replace(/^file:/, "https:")));
      });
    }
    function missingImage(alt, remoteUrl) {
      const note = document.createElement("div");
      note.className = "image-missing";
      note.textContent = alt && alt !== UNNAMED_IMAGE ? `圖片沒有保存到：${alt}` : "這張圖片沒有保存到";
      if (remoteUrl) {
        const link = document.createElement("a");
        link.href = remoteUrl;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = "連網開啟原圖";
        note.append(document.createElement("br"), link);
      }
      return note;
    }
    function refreshHighlights() {
      document.querySelectorAll("mark[data-hit]").forEach(mark => {
        const parent = mark.parentNode;
        mark.replaceWith(...mark.childNodes);
        parent.normalize();
      });
      if (state.terms.length) [$("pageBody"), ...$("comments").querySelectorAll(".reply span, .reply > div:last-child")].forEach(highlight);
    }
    function textNodes(root) {
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      const nodes = [];
      while (walker.nextNode()) if (!walker.currentNode.parentElement.closest("style,button,svg,.image-missing")) nodes.push(walker.currentNode);
      return nodes;
    }
    function highlight(root) {
      // 搜尋看的是整頁文字，詞可能跨過粗體、連結等格式；先接成一段找範圍，再分別標在原本的文字節點上。
      const nodes = textNodes(root);
      const hits = [...nodes.map(node => node.data).join("").matchAll(termPattern())].map(match => [match.index, match.index + match[0].length]);
      let offset = 0;
      nodes.forEach(node => {
        const text = node.data;
        const start = offset;
        offset += text.length;
        const parts = [];
        let done = 0;
        hits.forEach(([from, to]) => {
          const a = Math.max(from - start, 0);
          const b = Math.min(to - start, text.length);
          if (a >= b) return;
          const mark = document.createElement("mark");
          mark.dataset.hit = "";
          mark.textContent = text.slice(a, b);
          parts.push(text.slice(done, a), mark);
          done = b;
        });
        if (parts.length) node.replaceWith(...parts, text.slice(done));
      });
    }
    function commentRx(comment) {
      const pos = comment.position || {};
      const raw = typeof pos.rx === "number" ? pos.rx : comment.rx;
      return raw === "" || raw === null || raw === undefined ? NaN : Number(raw);
    }
    function renderCommentPins(comments) {
      const body = $("pageBody");
      comments.forEach((comment, idx) => {
        const rx = commentRx(comment);
        if (!Number.isFinite(rx)) return;
        const button = document.createElement("button");
        button.type = "button";
        button.className = "comment-pin";
        button.dataset.index = idx;
        button.dataset.at = Math.max(0, Math.min(1, 1 - rx));
        button.textContent = idx + 1;
        button.title = `看提問 ${idx + 1}`;
        button.setAttribute("aria-label", button.title);
        button.addEventListener("click", () => focusPair(idx, ".comment"));
        body.appendChild(button);
      });
      const pinCount = body.querySelectorAll(".comment-pin").length;
      body.classList.toggle("has-pins", pinCount > 0);
      $("pinNote").hidden = !pinCount;
      body.style.minHeight = pinCount ? `${pinCount * 30 + 6}px` : "";
      layoutPins();
    }
    function layoutPins() {
      // 位置相近的提問會往下錯開，避免互相蓋住；靠近底部時再整體往上收。
      const gap = 30;
      const height = $("pageBody").clientHeight;
      const pins = [...$("pageBody").querySelectorAll(".comment-pin")].sort((a,b) => a.dataset.at - b.dataset.at);
      const tops = [];
      pins.forEach((pin, i) => tops.push(Math.max(pin.dataset.at * height - gap / 2, i ? tops[i - 1] + gap : 2)));
      for (let i = pins.length - 1, limit = height - gap; i >= 0; i--, limit -= gap) tops[i] = Math.min(tops[i], limit);
      pins.forEach((pin, i) => {
        pin.style.top = `${tops[i]}px`;
        pin.classList.toggle("roomy", !(tops[i] - tops[i - 1] < 44) && !(tops[i + 1] - tops[i] < 44));
      });
    }
    function markPair(index) {
      document.querySelectorAll(".comment.active,.comment-pin.active").forEach(node => node.classList.remove("active"));
      const pair = [...document.querySelectorAll(`.comment[data-index="${index}"],.comment-pin[data-index="${index}"]`)];
      pair.forEach(node => node.classList.add("active"));
      return pair;
    }
    function focusPair(index, targetSelector) {
      const target = markPair(index).find(node => node.matches(targetSelector));
      if (!target) return;
      const calm = matchMedia("(prefers-reduced-motion: reduce)").matches;
      target.scrollIntoView({behavior:calm ? "auto" : "smooth", block:"center"});
      target.focus({preventScroll:true});
    }
    function renderComment(c, index) {
      const items = c.items && c.items.length ? c.items : [{author:c.displayAuthor || c.header, dateText:"", text:c.text || ""}];
      const number = Number.isFinite(commentRx(c)) ? `<button type="button" class="comment-num" data-index="${index}" title="回到原文大約位置" aria-label="提問 ${index + 1}，回到原文大約位置">${index + 1}</button>` : "";
      return `<div class="comment" data-index="${index}" tabindex="-1">${number}${items.map(item => `<div class="reply"><div><span class="reply-author">${escapeHtml(item.author || item.account || "")}</span> <span class="meta">${escapeHtml(item.dateText || "")}</span></div><div>${escapeHtml(item.text || "")}</div></div>`).join("")}</div>`;
    }
    function render() {
      $("storySelect").value = state.home ? "" : String(state.storyIndex);
      renderList();
      $("homeStats").hidden = !state.home;
      $("eventIntros").hidden = !state.home || !(state.manifest.eventIntros || []).length;
      ["pageHead", "pageBody", "commentsSection", "pageFoot", "quickPrev", "quickNext"].forEach(id => { $(id).hidden = state.home; });
      if (!state.home) {
        renderPage();
        return;
      }
      document.title = "交換日記離線閱讀器";
      renderHomeCovers();
      renderPageOptions();
      $("prevPage").disabled = $("nextPage").disabled = true;
    }
    function escapeHtml(value) {
      return String(value || "").replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
    }
    function showNotice(title, lines, detail) {
      document.title = title;
      $("app").outerHTML = `<main class="notice" role="alert"><div class="ep">Ep</div><h1>${escapeHtml(title)}</h1>${lines.map(line => `<p>${escapeHtml(line)}</p>`).join("")}${detail ? `<details><summary>技術細節</summary><code>${escapeHtml(detail)}</code></details>` : ""}</main>`;
    }
    document.addEventListener("error", e => {
      const img = e.target;
      if (!img || img.tagName !== "IMG") return;
      if (!$("pageBody") || !$("pageBody").contains(img)) { img.remove(); return; }
      img.replaceWith(missingImage(img.alt));
    }, true);
    load().catch(err => showNotice("讀不到日記資料", [
      "index.html 必須和 data、assets 資料夾放在一起。如果是從壓縮檔開啟，請先完整解壓縮，再開啟裡面的 index.html。",
      "檔案都在卻仍然看到這個畫面，請重新執行 download_episode_diaries.py。",
    ], err && err.message));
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
    print("正在登入 Episode", flush=True)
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


def run_cli(command) -> None:
    """Run a command, reporting expected problems as one readable line."""
    try:
        command()
    except ReaderError as exc:
        raise SystemExit(f"錯誤：{exc}")
    except requests.HTTPError as exc:
        raise SystemExit(f"Episode 回應錯誤（HTTP {exc.response.status_code}）：{exc.response.url}")
    except requests.exceptions.JSONDecodeError:
        raise SystemExit("Episode 回傳了無法解析的內容，網站可能正在維護，請稍後再試。")
    except requests.RequestException as exc:
        raise SystemExit(f"連線 Episode 失敗，請檢查網路後再試一次。（{type(exc).__name__}）")


if __name__ == "__main__":
    run_cli(main)
