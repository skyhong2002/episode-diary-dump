"""End-to-end checks against a fake Episode server. All diary content is fictional."""
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import download_episode_diaries as downloader
import split_offline_readers as splitter

STORY_URL = "https://episode.cc/read/mika/morning"
CONFIG = {
    "event_url": "https://episode.cc/event/demo",
    "account": "demo@example.invalid",
    "password": "not-a-real-password",
    "story_urls": [STORY_URL],
}
BODY = '<p>虛構的一頁 assets/. assets/' + '長' * 120 + '</p><script>window.leaked = 1</script><!-- note --><img src="/img/a.png">'


class FakeResponse:
    ok = True

    def __init__(self, text="", payload=None, content=b""):
        self.text, self.payload, self.content = text, payload, content
        self.headers = {"content-type": "image/png"}

    def json(self):
        return self.payload

    def raise_for_status(self):
        pass


class FakeSession:
    login_code = 0

    def get(self, url, timeout=0):
        if "/read/" in url:
            return FakeResponse('<title>晨光 - Episode</title> SID: "ABC123" if (pPID >= 1)')
        return FakeResponse(content=b"\x89PNG")

    def post(self, url, data=None, timeout=0):
        if url.endswith(("TryLogin", "fbidLogin")):
            return FakeResponse(payload={"CODE": self.login_code})
        return FakeResponse(payload={"UID": "U", "TITLE": f"第 {data['PID']} 篇", "HTMLBODY": BODY, "COMMENTSIZE": 0})


class ReaderTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        for name, value in {"ROOT": self.root, "SOURCE": self.root / "offline_reader", "DEST": self.root / "by_account"}.items():
            patcher = mock.patch.object(splitter, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_tool(self, module, *args, login_code=0):
        session = FakeSession()
        session.login_code = login_code
        output = io.StringIO()
        with mock.patch.object(downloader, "make_session", lambda: session), \
                mock.patch.object(downloader.time, "sleep"), \
                mock.patch.object(sys, "argv", ["tool", *args]), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                downloader.run_cli(module.main)
            finally:
                self.printed = output.getvalue()
        return output.getvalue()

    def write_config(self, **changes):
        (self.root / "account.json").write_text(json.dumps({**CONFIG, **changes}), encoding="utf-8")

    def test_download_then_split_keeps_markup_inside_the_data_block(self):
        self.write_config()
        self.run_tool(downloader)
        source = self.root / "offline_reader"
        self.assertNotIn(CONFIG["password"], (source / "data/app-data.js").read_text(encoding="utf-8"))

        self.run_tool(splitter)
        for index in (source / "index.html", self.root / "by_account/demo/index.html"):
            page = index.read_text(encoding="utf-8")
            # Stop at the first closing tag, as a browser does.
            block = re.search(r"<script>\nwindow\.EPISODE_DIARY_DATA = (.*?)</script>", page, re.S)
            self.assertNotIn("<!--", block.group(1))
            stories = json.loads(block.group(1).rstrip().rstrip(";"))["stories"]
            self.assertIn("<script>window.leaked = 1</script><!-- note -->", stories[0]["pages"][1]["htmlBody"])
            self.assertNotIn(CONFIG["password"], page)

    def test_split_copies_intro_avatar(self):
        self.write_config()
        self.run_tool(downloader)
        source = self.root / "offline_reader"
        manifest = json.loads((source / "data/manifest.json").read_text(encoding="utf-8"))
        manifest["eventIntros"] = [{"author": "主持人", "avatar": "assets/host.png", "text": "虛構介紹"}]
        (source / "data/manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (source / "assets/host.png").write_bytes(b"\x89PNG")
        self.run_tool(splitter)
        self.assertTrue((self.root / "by_account/demo/assets/host.png").exists())

    def split_folders(self):
        return sorted(path.name for path in (self.root / "by_account").iterdir())

    def test_accounts_with_similar_names_keep_their_own_reader(self):
        self.write_config()
        self.run_tool(downloader)
        for account in ("demo.partial", "demo", ".building-demo", "demo"):
            self.write_config(account=f"{account}@example.invalid")
            self.run_tool(splitter)
        self.assertEqual([".building-demo", "demo", "demo.partial", "summary.json"], self.split_folders())
        for name in (".building-demo", "demo", "demo.partial"):
            self.assertTrue((self.root / "by_account" / name / "index.html").exists())

    def test_folder_names_stay_apart_and_inside_the_output_folder(self):
        self.assertEqual(["a.b", "mika-1", "demo"], [splitter.package_slug(name) for name in ("a.b@x", "mika-1@x", "demo")])
        cleaned = [splitter.package_slug(name) for name in ("王@x", "李@x", "mika+1@x", "mika 1@x", ".@x", "..@x", "@x")]
        self.assertEqual(len(cleaned), len(set(cleaned)))
        for slug in cleaned:
            self.assertRegex(slug, r"^(account|mika-1)-[0-9a-f]{8}$")

    def test_reader_name_cannot_replace_summary_or_unrelated_files(self):
        self.write_config(account="summary.json@example.invalid")
        self.run_tool(downloader)
        self.run_tool(splitter)
        dest = self.root / "by_account"
        summary = json.loads((dest / "summary.json").read_text(encoding="utf-8"))
        self.assertTrue((Path(summary["folder"]) / "index.html").is_file())
        self.write_config()
        summary_path = dest / "summary.json"
        summary_path.rename(dest / "saved.json")
        summary_path.mkdir()
        with self.assertRaises(SystemExit):
            self.run_tool(splitter)
        self.assertFalse((dest / "demo").exists())
        summary_path.rmdir()
        (dest / "demo").mkdir()
        other = dest / "demo/notes.txt"
        other.write_text("keep", encoding="utf-8")
        with self.assertRaises(SystemExit):
            self.run_tool(splitter)
        self.assertEqual("keep", other.read_text(encoding="utf-8"))

    def test_failed_split_keeps_the_previous_reader(self):
        self.write_config()
        self.run_tool(downloader)
        self.run_tool(splitter)
        final = self.root / "by_account/demo"
        (final / "keep.txt").write_text("previous", encoding="utf-8")
        rename = Path.rename

        def fail_new(path, target):
            if path.name == "new":
                raise OSError("simulated rename failure")
            return rename(path, target)

        for broken, error in (
            (mock.patch.object(splitter.shutil, "copy2", side_effect=OSError("simulated copy failure")), OSError),
            (mock.patch.object(Path, "rename", fail_new), SystemExit),
        ):
            with broken, self.assertRaises(error):
                self.run_tool(splitter)
            self.assertEqual("previous", (final / "keep.txt").read_text(encoding="utf-8"))
            self.assertEqual(["demo", "summary.json"], self.split_folders())

    def test_split_preserves_legacy_or_different_owner(self):
        self.write_config(account="mika+1@example.invalid")
        self.run_tool(downloader)
        self.run_tool(splitter)
        dest = self.root / "by_account"
        old = dest / "mika-1"
        (dest / splitter.package_slug("mika+1")).rename(old)
        self.write_config(account="mika-1@example.invalid")
        for legacy in (False, True):
            if legacy:
                (old / ".reader-owner").unlink()
            with self.assertRaises(SystemExit):
                self.run_tool(splitter)
            self.assertTrue((old / "index.html").is_file())

    def test_summary_failure_rolls_back_reader(self):
        self.write_config()
        self.run_tool(downloader)
        self.run_tool(splitter)
        dest = self.root / "by_account"
        previous = (dest / "summary.json").read_bytes()
        marker = dest / "demo/keep.txt"
        marker.touch()
        self.write_config(account="demo@second.invalid")
        with mock.patch.object(Path, "replace", side_effect=PermissionError()), self.assertRaises(SystemExit):
            self.run_tool(splitter)
        self.assertTrue(marker.exists())
        self.assertEqual(previous, (dest / "summary.json").read_bytes())
        self.assertEqual(["demo", "summary.json"], self.split_folders())

    def test_split_uses_download_order_without_duplicate_urls(self):
        second = "https://episode.cc/read/xiaohe/orbit"
        self.write_config(story_urls=[STORY_URL, STORY_URL + "?pid=2", second])
        self.run_tool(downloader)
        self.run_tool(splitter)
        manifest = self.root / "by_account/demo/data/manifest.json"
        stories = json.loads(manifest.read_text(encoding="utf-8"))["stories"]
        self.assertEqual([STORY_URL, second], [s["url"] for s in stories])

    def test_previous_reader_is_never_deleted_when_it_cannot_be_put_back(self):
        self.write_config()
        self.run_tool(downloader)
        self.run_tool(splitter)
        rename = Path.rename

        def only_backup_works(path, target):
            if path.name != "demo":
                raise OSError("simulated rename failure")
            return rename(path, target)

        with mock.patch.object(Path, "rename", only_backup_works), self.assertRaises(SystemExit):
            self.run_tool(splitter)
        kept = list((self.root / "by_account").glob(".building-*/previous/index.html"))
        self.assertEqual(1, len(kept))
        self.assertIn(str(kept[0].parent), self.printed)
        self.assertIn(str(kept[0].parent), self.run_tool(splitter))
        self.assertTrue(kept[0].exists())

    def test_failed_install_keeps_backup_if_destination_is_taken(self):
        self.write_config()
        self.run_tool(downloader)
        self.run_tool(splitter)
        rename = Path.rename

        def take_destination(path, target):
            if path.name == "new":
                target.mkdir()
                (target / "other.txt").touch()
            return rename(path, target)

        with mock.patch.object(Path, "rename", take_destination), self.assertRaises(SystemExit):
            self.run_tool(splitter)
        dest = self.root / "by_account"
        self.assertTrue((dest / "demo/other.txt").is_file())
        self.assertTrue(list(dest.glob(".building-*/previous/index.html")))

    def test_split_leaves_out_failures_of_other_diaries(self):
        self.write_config()
        self.run_tool(downloader)
        source = self.root / "offline_reader/data"
        story_file = next((source / "stories").glob("*.json"))
        story = json.loads(story_file.read_text(encoding="utf-8"))
        story["pages"][0]["htmlBody"] += '<img src="/img/own.png">'
        story_file.write_text(json.dumps(story), encoding="utf-8")
        manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
        manifest["assetFailures"] = {
            "https://episode.cc/img/own.png": "own-reason",
            "https://episode.cc/img/own.png.other": "other-reason",
            "https://episode.cc/img/other-diary.png": "other-reason",
        }
        (source / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.run_tool(splitter)
        for name in ("data/manifest.json", "data/app-data.js", "index.html"):
            text = (self.root / "by_account/demo" / name).read_text(encoding="utf-8")
            self.assertIn("own-reason", text)
            self.assertNotIn("other-reason", text)
            self.assertNotIn("other-diary", text)

    def test_unknown_story_reports_and_keeps_existing_output(self):
        self.write_config()
        self.run_tool(downloader)
        self.run_tool(splitter)
        self.write_config(story_urls=["https://episode.cc/read/other/missing"])
        with self.assertRaisesRegex(SystemExit, "合併閱讀器裡沒有這些日記"):
            self.run_tool(splitter)
        self.assertTrue((self.root / "by_account/demo/index.html").exists())

    def test_split_never_copies_files_outside_assets(self):
        paths = list(splitter.iter_asset_paths(["assets/ok.png assets/../../account.json"]))
        self.assertEqual([Path("assets/ok.png")], paths)

    def test_split_skips_assets_linked_outside_the_archive(self):
        self.write_config()
        self.run_tool(downloader)
        image = next((self.root / "offline_reader/assets").glob("*.png"))
        image.unlink()
        image.symlink_to(self.root / "account.json")
        self.run_tool(splitter, "--inline-images")
        self.assertFalse((self.root / "by_account/demo/assets" / image.name).exists())

    def test_expected_problems_are_one_line_messages(self):
        with self.assertRaisesRegex(SystemExit, "找不到設定檔 account.json"):
            self.run_tool(downloader)
        self.write_config()
        with self.assertRaises(SystemExit) as failed:
            self.run_tool(downloader, login_code=9)
        self.assertIn("登入失敗", str(failed.exception))
        self.assertNotIn(CONFIG["account"], str(failed.exception) + self.printed)

    def test_commands_never_print_the_account_or_password(self):
        self.write_config()
        for tool in (downloader, splitter):
            printed = self.run_tool(tool)
            self.assertTrue(printed)
            self.assertNotIn(CONFIG["account"], printed)
            self.assertNotIn(CONFIG["password"], printed)
        self.write_config(account="plainlogin")
        self.assertNotIn("plainlogin", self.run_tool(splitter))
        with mock.patch.object(Path, "rename", side_effect=PermissionError(13, "denied", "by_account/plainlogin")):
            with self.assertRaises(SystemExit) as failed:
                self.run_tool(splitter)
        self.assertNotIn("plainlogin", str(failed.exception) + self.printed)

    def test_server_errors_show_the_status_not_a_network_hint(self):
        def fail():
            raise downloader.requests.HTTPError(response=mock.Mock(status_code=503, url="https://episode.cc/x"))

        with self.assertRaisesRegex(SystemExit, "HTTP 503"):
            downloader.run_cli(fail)


if __name__ == "__main__":
    unittest.main()
