
[![한국어](https://img.shields.io/badge/한국어-클릭-yellow?style=flat-square)](README.md)
[![English](https://img.shields.io/badge/English-Click-yellow?style=flat-square)](README-en.md)
[![release](https://img.shields.io/github/v/release/honey720/chzzk-vod-downloader-v2?style=flat-square)](https://github.com/honey720/chzzk-vod-downloader-v2/releases)


<p align="center">
  <img src="resources/icon.png" alt="logo" width="128">
</p>

# Chzzk VOD Downloader v2

> Download Chzzk VODs and clips.

![main](docs/images/main-cards-en.png)

---

## ✨ Features

- Downloads as fast as your connection allows.
- Queue up multiple videos and download them in one go.
- Pick the quality you want before downloading.
- Register your cookies to download age-restricted and members-only videos.
- Download only the parts of a video you want.

---

## 💾 Download

Grab the latest build from the [Releases](https://github.com/honey720/chzzk-vod-downloader-v2/releases) page and pick the file for your OS below (`<version>` is the release tag, e.g. `v2.12.0`).

| OS | Support | File to download |
|---|---|---|
| Windows | Windows 10 / 11 (x64) | `CVDv2-<version>-windows-portable.zip` or `CVDv2-<version>-windows.exe` |
| macOS | **Apple Silicon (M1 or later) only — Intel Macs are not supported** | `CVDv2-<version>-macos-arm64.zip` |
| Linux | Ubuntu 22.04 or newer, or equivalent (x64) | `CVDv2-<version>-linux` |

> **Windows**: extract the portable (zip) build first, then run `CVDv2.exe` in the `CVDv2` folder. Settings and logs are kept separately in `data/` inside that folder and do not mix with the .exe version's settings — to carry those over, copy the files in `%APPDATA%\chzzk-vod-downloader-v2` into `data/` yourself. The app does not start from a folder you cannot write to (such as `C:\Program Files`). The single-file .exe build, `CVDv2-<version>-windows.exe`, is published alongside the portable (zip) build — run the downloaded file directly; its settings and logs are saved in `%APPDATA%\chzzk-vod-downloader-v2`.

> On a different setup? You can also run the app from source — see **Developer notes** below.

---

## 🚀 How to Use

New to the app? The [user guide](docs/USAGE-en.md) walks through each screen.

1. **Add videos**
   - Paste a VOD or clip URL into the URL field and press Enter (or click **＋** (Add) on the right) to add it to the queue.
   - You can also drag a video card straight from the Chzzk page, or drop in a whole list of URLs from a text file.

2. **Pick a quality**
   - Click **✎** (Edit) on the card and pick one under **Resolution** in the edit window. If you don't pick one, **Default resolution** in Settings is used (initially Highest).

3. **Sections & save location (optional)**
   - To download only part of a video, click **✂** (Edit sections) on the card and set the sections you want. You can add up to 20, and each one is saved as its own file. Clips don't have this option.
   - Just type digits for a time — they fill in from the right, starting with seconds (`0100` = 1 minute). The frame box next to it takes a frame number.
   - Leave the start or end empty to use the start or end of the video.
   - Change that card's folder under **Save location** in the card edit window. All section files are saved there.
   - Sections and the save location can only be changed before the download starts.

4. **Download**
   - Click **▷** (Download) at the bottom to start. Click it again while downloading to pause all; **■** (Stop) stops the download.

5. **Settings & cookies**
   - Age-restricted and members-only videos can only be downloaded with the cookies of an account that can watch them. Register your cookies on the **Account** tab of **⚙** (Settings).
   - If you change the language, save and then restart the app.

---

<details>
<summary><b>📖 User notes — first launch on macOS · antivirus false positives</b></summary>

#### 🍎 First launch on macOS

The app isn't code-signed, so macOS blocks it with an "unidentified developer" warning the first time you open it. You only need to allow it once. The exact steps vary between macOS versions, so follow Apple's official guide, **[Open a Mac app from an unknown developer](https://support.apple.com/guide/mac-help/open-a-mac-app-from-an-unidentified-developer-mh40616/mac)**. In short:

1. Open `CVDv2.app` and dismiss the warning.
2. Go to **System Settings → Privacy & Security** and click **Open Anyway** next to the CVDv2 entry.

If you prefer the terminal, clearing the quarantine flag also works:

```bash
xattr -dr com.apple.quarantine /Applications/CVDv2.app
```

#### 🛡 Antivirus flags the file

Executables built with Nuitka carry no code signature or reputation data, so some antivirus engines — Windows Defender in particular — often flag them as malicious. This is a false positive caused by how the app is compiled, not actual malware.

- Every release includes a **VirusTotal full-engine scan link** in the release notes, so you can check for yourself.
- The builds have been **verified as harmless by BitDefender Labs**.

</details>

<details>
<summary><b>🛠 Developer notes — running from source · dev scripts · license</b></summary>

#### Running from source

Dependencies are managed with [uv](https://docs.astral.sh/uv/); Python 3.13 or newer is required.

```bash
uv sync                  # install dependencies
uv run python CVDv2.py    # run the app
```

#### Dev scripts

- When reporting a download problem, capture the server responses with `uv run python scripts/capture_playback_debug.py <VOD URL>` and attach the output — cookies and tokens are stripped automatically.
- To download without the GUI: `uv run python scripts/headless_download.py <VOD/clip URL> [--resolution N] [--output PATH] [--timeout SEC] [--section START-END]`
  - Write a section as `HH:MM:SS:FF-HH:MM:SS:FF` (hours:minutes:seconds:frames). You can pass `--section` more than once.

#### License

- This program is distributed under the [GPL-3.0](LICENSE) license.
- Releases bundle an [FFmpeg](https://ffmpeg.org) executable used to remux downloads and cut sections
  — a GPL build shipped with the pip package [imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg) (BSD-2-Clause).
  FFmpeg is a product of the FFmpeg project; its source code is available from the
  [official FFmpeg repository](https://github.com/FFmpeg/FFmpeg) and the respective build providers.

</details>

---

## 💡 Feedback

Found a bug or have a suggestion? Please open an [issue](https://github.com/honey720/chzzk-vod-downloader-v2/issues).

---

## ⚖ Disclaimer

- This is not a stable release yet.
- This is an unofficial tool made by an individual. It is not made, approved or sponsored by NAVER or CHZZK, and it is not affiliated with NAVER or CHZZK.
- "치지직", "CHZZK", "NAVER" and related names and trademarks belong to their respective owners.
- Copyright in downloaded videos belongs to their creators and rights holders. Follow the CHZZK Terms of Service and copyright law. Do not re-upload or redistribute downloaded videos without the rights holder's permission. You are responsible for how you use this program.
- This program is provided "as is", under the disclaimer of warranty in the GPL-3.0 license. See [LICENSE](LICENSE) for details.
