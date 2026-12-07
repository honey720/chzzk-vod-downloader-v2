
[![한국어](https://img.shields.io/badge/한국어-클릭-yellow?style=flat-square)](README.md)
[![English](https://img.shields.io/badge/English-Click-yellow?style=flat-square)](README-en.md)
[![release](https://img.shields.io/github/v/release/honey720/chzzk-vod-downloader-v2?style=flat-square)](https://github.com/honey720/chzzk-vod-downloader-v2/releases)


<p align="center">
  <img src="resources/icon.png" alt="logo" width="128">
</p>

# Chzzk VOD Downloader v2

> Download Chzzk VODs and clips.

https://github.com/user-attachments/assets/c010b7f7-55d2-4b40-b95b-09905f4ac815

*Shown in Korean UI.*

---

## ✨ Features

- Downloads as fast as your connection allows.
- Queue up multiple videos and download them in one go.
- Pick the quality you want before downloading.
- Register your cookies to download age-restricted and members-only videos.
- Download only the parts of a video you want.

---

## 💾 Download

Grab the file for your OS from the [Releases](https://github.com/honey720/chzzk-vod-downloader-v2/releases) page.

| OS | Support | File name ends with |
|---|---|---|
| Windows | Windows 10 / 11 (x64) | `-windows-portable.zip` or `-windows.exe` |
| macOS | **Apple Silicon (M1 or later) only — Intel Macs are not supported** | `-macos-arm64.zip` |
| Linux | Ubuntu 22.04 or newer, or equivalent (x64) | `-linux` |

Example file name: `CVDv2-v2.12.0-windows-portable.zip`

On Windows, pick one of the two.

- **portable (zip)**: extract it and run. Settings and logs stay inside the app folder.
- **.exe**: run the downloaded file directly.

See [section 1 of the user guide](docs/USAGE-en.md#1-get-the-app) for the details. On a different setup? You can also run the app from source — see **Developer notes** below.

---

## 🚀 How to Use

1. Paste a Chzzk VOD or clip URL into the URL field and press Enter. You can also drag a video card from the Chzzk page onto the list.
2. Click **▷** (Download) at the bottom.
3. When it finishes, the bottom bar shows the count, such as "Completed 1". Click **📁** (Open directory) on the card to open the folder.

Quality, sections, save location and cookies are covered screen by screen in the [user guide](docs/USAGE-en.md).

---

<details>
<summary><b>📖 User notes — first launch on macOS · antivirus flags the file</b></summary>

#### 🍎 First launch on macOS

The app isn't signed by Apple, so macOS blocks it with an "unidentified developer" warning the first time you open it. You only need to allow it once. The exact steps vary between macOS versions, so follow Apple's official guide, **[Open a Mac app from an unknown developer](https://support.apple.com/guide/mac-help/open-a-mac-app-from-an-unidentified-developer-mh40616/mac)**. In short:

1. Open `CVDv2.app` and dismiss the warning.
2. Go to **System Settings → Privacy & Security** and click **Open Anyway** next to the CVDv2 entry.

If you prefer the terminal, this one command also works. It removes the mark macOS puts on files downloaded from the internet.

```bash
xattr -dr com.apple.quarantine /Applications/CVDv2.app
```

#### 🛡 Antivirus flags the file

The app's executables are unsigned and not yet downloaded by many people, so some antivirus programs — Windows Defender in particular — often flag them as malicious by mistake. They are not actual malware.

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

- This is an unofficial tool made by an individual. It is not made, approved or sponsored by NAVER or CHZZK, and it is not affiliated with NAVER or CHZZK.
- "치지직", "CHZZK", "NAVER" and related names and trademarks belong to their respective owners.
- Copyright in downloaded videos belongs to their creators and rights holders. Follow the CHZZK Terms of Service and copyright law. Do not re-upload or redistribute downloaded videos without the rights holder's permission. You are responsible for how you use this program.
- This program is provided "as is", under the disclaimer of warranty in the GPL-3.0 license. See [LICENSE](LICENSE) for details.
