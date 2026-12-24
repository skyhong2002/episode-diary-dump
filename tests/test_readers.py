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
                contextlib.redirect_stdout(output):
            downloader.run_cli(module.main)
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

    def test_expected_problems_are_one_line_messages(self):
        with self.assertRaisesRegex(SystemExit, "找不到設定檔 account.json"):
            self.run_tool(downloader)
        self.write_config()
        with self.assertRaises(SystemExit) as failed:
            self.run_tool(downloader, login_code=9)
        self.assertIn("登入失敗", str(failed.exception))
        self.assertNotIn(CONFIG["account"], str(failed.exception))

    def test_server_errors_show_the_status_not_a_network_hint(self):
        def fail():
            raise downloader.requests.HTTPError(response=mock.Mock(status_code=503, url="https://episode.cc/x"))

        with self.assertRaisesRegex(SystemExit, "HTTP 503"):
            downloader.run_cli(fail)


if __name__ == "__main__":
    unittest.main()
