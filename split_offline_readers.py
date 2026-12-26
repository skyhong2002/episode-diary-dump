#!/usr/bin/env python3
import argparse
import json
import base64
import hashlib
import mimetypes
import re
import shutil
import sys
import tempfile
from copy import deepcopy
from pathlib import Path
from urllib.parse import urljoin

from download_episode_diaries import BASE_URL, ReaderError, clean_comment_date, collect_urls, load_account_config, parse_story_url, run_cli, sanitize_offline_markup, write_reader


ROOT = Path.cwd()
SOURCE = ROOT / "offline_reader"
DEST = ROOT / "offline_reader_by_account"
COMMON_ASSETS = [
]


def normalize_asset_refs(value):
    if isinstance(value, str):
        return sanitize_offline_markup(value.replace("../assets/", "assets/"))
    if isinstance(value, list):
        return [normalize_asset_refs(item) for item in value]
    if isinstance(value, dict):
        return {key: normalize_asset_refs(item) for key, item in value.items()}
    return value


def add_comment_positions(value):
    if isinstance(value, list):
        return [add_comment_positions(item) for item in value]
    if isinstance(value, dict):
        out = {key: add_comment_positions(item) for key, item in value.items()}
        if "tuid" in out and "rx" in out and "position" not in out:
            try:
                rx = float(out["rx"])
            except (TypeError, ValueError):
                rx = None
            out["position"] = {
                "rx": rx,
                "percent": round(rx * 100, 2) if rx is not None else None,
            }
        if "dateText" in out:
            out["dateText"] = clean_comment_date(out["dateText"])
        return out
    return value


def strip_unneeded_payload(value):
    if isinstance(value, list):
        return [strip_unneeded_payload(item) for item in value]
    if isinstance(value, dict):
        return {
            key: strip_unneeded_payload(item)
            for key, item in value.items()
            if key != "rawHtml"
        }
    if isinstance(value, str):
        return re.sub(r'href="assets/[^"]+\.html"', 'href="#"', value)
    return value


def canonical_url(url: str) -> str:
    return parse_story_url(url)[2]


def package_slug(account: str) -> str:
    local = account.split("@", 1)[0]
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", local).strip("-")
    # Reserve the summary file as well as "." and "..".
    if slug == local and slug.strip(".") and slug.lower() != "summary.json":
        return slug
    # Different accounts can look the same once cleaned up, so keep their folders apart.
    return f"{slug.strip('.') or 'account'}-{hashlib.sha1(local.encode('utf-8')).hexdigest()[:8]}"


def iter_asset_paths(stories):
    text = json.dumps(stories, ensure_ascii=False)
    for match in re.finditer(r"assets/([^\"'<>)\s\\]+)", text):
        rel = "assets/" + match.group(1).split("?", 1)[0]
        path = Path(rel)
        if ".." not in path.parts and path.suffix.lower() not in {".html", ".htm"}:
            yield path


def is_file(path: Path) -> bool:
    """Diary text can look like an absurdly long asset path; treat that as missing."""
    try:
        return path.is_file()
    except OSError:
        return False


def write_app_data(out_dir: Path, manifest: dict, stories: list) -> None:
    payload = {"manifest": manifest, "stories": stories}
    (out_dir / "data" / "app-data.js").write_text(
        "window.EPISODE_DIARY_DATA = "
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        + ";\n",
        encoding="utf-8",
    )


def inline_app_data(out_dir: Path) -> None:
    index_path = out_dir / "index.html"
    data_path = out_dir / "data" / "app-data.js"
    marker = '<script src="data/app-data.js"></script>'
    html = index_path.read_text(encoding="utf-8")
    data = data_path.read_text(encoding="utf-8")
    if marker in html:
        # Diary markup may contain "</script>", which would end the inline block early.
        html = html.replace(marker, "<script>\n" + data.replace("</", "<\\/").replace("<!--", "<\\u0021--") + "</script>")
        index_path.write_text(html, encoding="utf-8")


def inline_image_assets(out_dir: Path) -> None:
    index_path = out_dir / "index.html"
    html = index_path.read_text(encoding="utf-8")
    refs = sorted(set(re.findall(r"assets/[^\"'<>)\s\\?]+(?:\?[^\"'<>)\s\\]+)?", html)), key=len, reverse=True)
    replacements = {}
    for ref in refs:
        clean_ref = ref.split("?", 1)[0]
        if ".." in Path(clean_ref).parts:
            continue
        path = out_dir / clean_ref
        suffix = path.suffix.lower()
        if suffix not in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif"} or not is_file(path):
            continue
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        data = base64.b64encode(path.read_bytes()).decode("ascii")
        replacements[ref] = f"data:{mime};base64,{data}"
    for ref, data_uri in replacements.items():
        html = html.replace(ref, data_uri)
    index_path.write_text(html, encoding="utf-8")


def normalize_source_data() -> None:
    manifest_path = SOURCE / "data" / "manifest.json"
    manifest = normalize_asset_refs(json.loads(manifest_path.read_text(encoding="utf-8")))
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    stories = []
    for info in manifest["stories"]:
        path = SOURCE / info["path"]
        story = add_comment_positions(normalize_asset_refs(json.loads(path.read_text(encoding="utf-8"))))
        path.write_text(json.dumps(story, ensure_ascii=False, indent=2), encoding="utf-8")
        stories.append(story)
    write_app_data(SOURCE, manifest, stories)
    write_reader(SOURCE)
    inline_app_data(SOURCE)


def failures_for(stories: list, failures: dict) -> dict:
    """Keep only failed downloads that the given stories refer to."""
    wanted = set()
    for story in stories:
        for page in story["pages"]:
            background = (page.get("style") or {}).get("bg", "")
            extra = [background, f"/Content/storyimage/{background}"] if background else []
            wanted.update(urljoin(BASE_URL, url) for url in collect_urls(page.get("htmlBody", ""), extra))
    return {url: reason for url, reason in failures.items() if url in wanted}


def replace_reader(work_dir: Path, final_dir: Path) -> None:
    """Keep the previous reader until the staged summary is installed too."""
    new_dir = work_dir / "new"
    backup_dir = work_dir / "previous"
    try:
        if final_dir.exists():
            final_dir.rename(backup_dir)
        new_dir.rename(final_dir)
        try:
            (work_dir / "summary.json").replace(DEST / "summary.json")
        except BaseException:
            final_dir.rename(new_dir)
            raise
    except BaseException:
        if backup_dir.exists() and not final_dir.exists():
            backup_dir.rename(final_dir)
        raise


def build_package(account, all_manifest: dict, story_by_url: dict, inline_images: bool = False) -> dict:
    wanted_urls = list(dict.fromkeys(canonical_url(url) for url in account.story_urls))
    missing_urls = [url for url in wanted_urls if url not in story_by_url]
    if missing_urls:
        raise ReaderError(
            "合併閱讀器裡沒有這些日記，請先確認 story_urls。若要重新下載，清單請保留所有想留下的日記，"
            "因為下載會覆寫合併閱讀器：" + "、".join(missing_urls)
        )

    final_dir = DEST / package_slug(account.account)
    # Older versions mapped distinct account names to the same folder. Never
    # infer ownership from the name alone or add a login to the reader data.
    local = account.account.split("@", 1)[0]
    owner = hashlib.sha256(local.encode("utf-8")).hexdigest()
    marker = final_dir / ".reader-owner"
    if final_dir.exists() or final_dir.is_symlink():
        if (final_dir.is_symlink() or not (final_dir / "data/manifest.json").is_file()
                or marker.is_symlink() or not marker.is_file() or marker.read_bytes() != owner.encode("ascii")):
            raise ReaderError("無法確認舊分冊屬於這個帳號，請先將原資料夾改名保留，再重新執行。")
    # Build in a new folder of our own beside the readers and swap at the end, so a
    # failure keeps the old reader and no other account's folder is ever touched.
    work_dir = Path(tempfile.mkdtemp(prefix=".building-", dir=DEST))
    backup_dir = work_dir / "previous"
    installed = False
    try:
        stats = write_package(work_dir / "new", wanted_urls, all_manifest, story_by_url, inline_images)
        summary = {"account": account.account, "folder": str(final_dir), **stats}
        try:
            (work_dir / "new" / marker.name).write_text(owner, encoding="ascii")
            (work_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            replace_reader(work_dir, final_dir)
            installed = True
        except OSError as exc:
            # The original message contains the account-based folder name.
            raise ReaderError(f"無法換上新的閱讀器，請確認輸出資料夾可以寫入。（{exc.strerror or type(exc).__name__}）")
    finally:
        if not installed and backup_dir.exists():
            print(f"無法放回舊的閱讀器，內容仍完整保留在：{backup_dir}", file=sys.stderr)
        else:
            shutil.rmtree(work_dir, ignore_errors=True)
            if work_dir.exists():
                print(f"暫存資料夾沒有清乾淨，可以手動刪除：{work_dir}", file=sys.stderr)
    return summary


def write_package(out_dir: Path, wanted_urls: list, all_manifest: dict, story_by_url: dict, inline_images: bool) -> dict:
    (out_dir / "data" / "stories").mkdir(parents=True)
    (out_dir / "assets").mkdir()

    selected_infos = []
    selected_stories = []
    for url in wanted_urls:
        story = strip_unneeded_payload(deepcopy(story_by_url[url]))
        story_path = f"data/stories/{story['slug']}.json"
        (out_dir / story_path).write_text(json.dumps(story, ensure_ascii=False, indent=2), encoding="utf-8")
        selected_stories.append(story)
        selected_infos.append({
            "slug": story["slug"],
            "title": story["title"],
            "author": story["author"],
            "avatar": story.get("avatar", ""),
            "url": story["url"],
            "sid": story["sid"],
            "tailPid": story.get("tailPid", 0),
            "pageCount": story.get("pageCount", len(story["pages"])),
            "path": story_path,
        })

    manifest = {
        "title": "艾比索交換日記離線閱讀器",
        "sourceEvent": all_manifest.get("sourceEvent", ""),
        "downloadedAt": all_manifest.get("downloadedAt", ""),
        "stories": selected_infos,
        "eventIntros": all_manifest.get("eventIntros", []),
        "assetFailures": failures_for(selected_stories, all_manifest.get("assetFailures", {})),
    }
    (out_dir / "data" / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    write_app_data(out_dir, manifest, selected_stories)
    write_reader(out_dir)
    inline_app_data(out_dir)

    copied_assets = set()
    missing_assets = []
    assets = SOURCE.resolve() / "assets"
    for rel in sorted(set(iter_asset_paths([selected_stories, manifest["eventIntros"]])) | set(COMMON_ASSETS)):
        src = SOURCE / rel
        dst = out_dir / rel
        if is_file(src) and src.resolve().is_relative_to(assets):
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied_assets.add(rel.as_posix())
        else:
            missing_assets.append(rel.as_posix())
    if inline_images:
        inline_image_assets(out_dir)

    return {
        "stories": [story["title"] for story in selected_stories],
        "pages": sum(len(story["pages"]) for story in selected_stories),
        "comments": sum(len(page.get("comments", [])) for story in selected_stories for page in story["pages"]),
        "replies": sum(
            len(comment.get("items", []))
            for story in selected_stories
            for page in story["pages"]
            for comment in page.get("comments", [])
        ),
        "assets": len(copied_assets),
        "missingAssets": missing_assets,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--inline-images",
        action="store_true",
        help="Embed image assets into index.html for Android content:// fallback. This makes files much larger and slower.",
    )
    parser.add_argument("--config", default="account.json")
    args = parser.parse_args()

    if not (SOURCE / "data" / "manifest.json").exists():
        raise SystemExit("錯誤：找不到 offline_reader/data/manifest.json，請先執行 download_episode_diaries.py。")

    normalize_source_data()
    account = load_account_config(ROOT / args.config)
    all_manifest = json.loads((SOURCE / "data" / "manifest.json").read_text(encoding="utf-8"))
    story_by_url = {}
    for info in all_manifest["stories"]:
        story = json.loads((SOURCE / info["path"]).read_text(encoding="utf-8"))
        story_by_url[canonical_url(story["url"])] = story

    DEST.mkdir(exist_ok=True)
    summary_path = DEST / "summary.json"
    if summary_path.is_symlink() or summary_path.is_dir():
        raise ReaderError("summary.json 位置已有連結或資料夾，請先移開再重試。")
    for left in DEST.glob(".building-*/previous"):
        print(f"上次更新中斷，舊的閱讀器仍保留在：{left}", file=sys.stderr)
    summary = build_package(account, all_manifest, story_by_url, args.inline_images)
    # Terminal output may be shared, and the folder name comes from the account.
    print(json.dumps({**{key: value for key, value in summary.items() if key != "account"}, "folder": str(DEST)}, ensure_ascii=False))


if __name__ == "__main__":
    run_cli(main)
