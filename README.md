# Episode Diary Offline Reader

把你在 [Episode 陌生人交換日記](https://episode.cc/event/strangers.exchange.diary) 活動中的日記下載成可以離線閱讀的靜態 HTML 閱讀器。

<img src="docs/screenshot.png" alt="Demo screenshot collage of the offline reader" width="900">

這個工具會使用你本機提供的一個帳號登入 Episode，抓取指定的日記頁面、圖片、
留言與回覆，最後產生一份可以直接用瀏覽器打開的本機閱讀器。適合用於個人
備份、回憶整理、或在服務不可用前先保存自己的交換日記。

## Highlights

- 下載單一 Episode 帳號可讀取的 `/read/<author>/<story>` 日記。
- 保存頁面文字、HTML 內容、圖片素材、留言、回覆與頁面 metadata。
- 產生深色、響應式、可搜尋瀏覽的離線 `index.html`，手機與桌機都能讀。
- 一次搜尋所有日記的標題、正文與留言，並標出符合的文字。
- 提問以編號對應原文位置，可以來回跳轉。
- 可把合併後的 archive 拆成「每個帳號/交換對象一份」的獨立閱讀器。
- 預設不追蹤帳密與下載後的私人日記內容，適合整理後發布到 GitHub。

## Requirements

- Python 3.10+
- `requests`

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

## Account Config

先從範例建立自己的本機設定：

```bash
cp account.example.json account.json
```

格式如下：

```json
{
  "event_url": "https://episode.cc/event/example-event",
  "account": "account@example.com",
  "password": "password-or-fbid-token",
  "story_urls": [
    "https://episode.cc/read/author/story-key",
    "https://episode.cc/read/other-author/other-story-key"
  ]
}
```

`story_urls` 可以放多個日記 URL，但只會使用這一個帳號登入與下載。

## Build

下載並產生合併閱讀器：

```bash
python download_episode_diaries.py
```

預設輸出：

```text
offline_reader/
  index.html
  data/
    manifest.json
    app-data.js
    stories/*.json
  assets/
```

打開 `offline_reader/index.html` 就可以離線閱讀。`index.html` 需要和 `data/`、`assets/` 放在一起；
搬到別的裝置時請移動整個資料夾。閱讀時可以用鍵盤 ← → 翻頁。
沒有保存到的圖片不會自動連網載入；若提示附有原網址，可以自己點開。
內嵌的影片、音訊和網頁仍可能連網，若要完全離線閱讀，請先中斷網路。
封面會提供「繼續讀」，讀到哪一頁只記在你自己的瀏覽器裡。

也可以指定設定檔與輸出位置：

```bash
python download_episode_diaries.py --config account.json --out offline_reader
```

## Split Readers

如果想從合併閱讀器整理出目前帳號設定中列出的日記，產生一份更乾淨的獨立
閱讀器：

```bash
python split_offline_readers.py
```

預設輸出：

```text
offline_reader_by_account/
  <account-local-part>/
    index.html
    data/
    assets/
  summary.json
```

資料夾用帳號 `@` 前的部分命名。含有特殊字元或與 `summary.json` 撞名時會加上短代碼。
若兩個帳號的 `@` 前部分完全相同，後做的分冊會取代先做的，請先將舊資料夾改名保留。

新版用分冊中的隱藏檔 `.reader-owner` 核對帳號的 `@` 前部分。請保留這個檔案。
如果舊版分冊沒有這個檔案，或名稱相同但歸屬不同，程式會停止。請先將原資料夾改名備份，再重新執行。
更新分冊和 `summary.json` 失敗時會保留舊版，無法放回原處時會顯示備份位置。
`summary.json` 含有完整帳號，請勿公開分享。

有些 Android 檔案選擇器或 `content://` 開啟方式會讓相對圖片路徑失效。這時
可以把圖片 inline 到 HTML：

```bash
python split_offline_readers.py --config account.json --inline-images
```

這會讓 HTML 變得很大、開啟較慢，只建議在真的需要時使用。

## CI

GitHub Actions 會在 push 與 pull request 時安裝依賴、編譯兩支 Python 腳本並執行測試：

```bash
python -m py_compile download_episode_diaries.py split_offline_readers.py
python -m unittest discover -s tests
```

## Notes

- 感謝陌生人交換筆記的 Host 陌陌舉辦這個活動，讓我能夠回去看好久以前的自己和筆友寫的東西><
- 這個專案是個人 archive 工具，不是 Episode 官方工具
- Episode 頁面與下載內容可能包含私人資料或受著作權保護的內容
- 腳本只使用 `account.json` 登入，不會把帳密寫進產生的 reader data

## License

MIT
