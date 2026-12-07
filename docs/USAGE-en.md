[한국어](USAGE.md)

# Chzzk VOD Downloader v2 — User Guide

This guide walks a first-time user from downloading the app to saving a video. It describes the 2.12.0 screens.

## 1. Get the app

Download the file for your OS from the [Releases](https://github.com/honey720/chzzk-vod-downloader-v2/releases) page. The file list is in the table in the [README](../README-en.md#-download).

On Windows, pick one of the two builds. To keep settings and logs inside the app folder, get the portable (zip) build; to run a single downloaded file directly, get the .exe.

| | portable (zip) (`CVDv2-<version>-windows-portable.zip`) | .exe (`CVDv2-<version>-windows.exe`) |
|---|---|---|
| How to run | Extract it first, then run `CVDv2.exe` in the `CVDv2` folder | Run the downloaded file |
| Settings and logs | `data/` inside that folder | `%APPDATA%\chzzk-vod-downloader-v2` |

- The two builds keep separate settings. To use your .exe settings in the portable (zip) build, copy the files in `%APPDATA%\chzzk-vod-downloader-v2` into `data/` yourself.
- The portable (zip) build does not start from a folder you cannot write to (such as `C:\Program Files`). Extract it to a writable folder such as Documents or the desktop.

If macOS blocks the app on first launch or your antivirus flags the file, see **User notes** in the README.

## 2. Launch and first screen

![First screen](images/main-empty-en.png)

- Top row: the **VOD Download** menu and ⚙ (Settings) on the right
- Second row: the URL field, the save location button (📁) and ＋ (Add)
- Third row: the status filter dropdown (**All** at first), sort and ☑ (Select)
- Bottom row: free space at the save location on the left (plus speed, connections and memory while downloading), ▷ (Download) and ■ (Stop) on the right

## 3. Add videos, pick a resolution, download

https://github.com/user-attachments/assets/6aeac390-000f-4661-aaa8-5d5d78fa208c

1. Paste a Chzzk VOD or clip URL into the URL field and press Enter or click ＋ (Add). You can also drag a video card from the Chzzk page, or text containing URLs, onto the list.
2. Each video gets its own card. A card is saved to the folder shown on the save location button at the time you add it.
3. The resolution comes from **Default resolution** in Settings (initially **Highest**). To change it for one card, pick it in the card edit window (section 4).
4. Click ▷ (Download) at the bottom. Cards are downloaded one at a time, from the top.

Hover over a card to show its buttons in the top-right corner.

| Card state | Buttons |
|---|---|
| Waiting | ✎ Edit · ✂ Edit sections · ✕ Delete |
| Downloading · Paused | ‖ Pause · ▷ Resume · ✕ Delete |
| Finished | 📁 Open directory · ✕ Delete |
| Failed | ↻ Retry · ✕ Delete |

Press Ctrl+Z (⌘+Z on macOS) to bring back a deleted card.

## 4. Edit a card — file name, resolution, save location

https://github.com/user-attachments/assets/75871608-ef69-43cb-aabe-636925413626

Click ✎ (Edit) on a waiting card, or double-click the card, to open the edit window.

- **File name**: change the file name for this card only. The initial name comes from the **File name template** (section 7).
- **Resolution**: pick the resolution to download. Each one shows its estimated size.
- **Sections**: the list of sections to download. **Edit sections…** opens the section editor (section 5).
- **Save location**: **Browse…** changes this card's folder. **Default location** goes back to the save location button's default.

Changes apply only when you click **Save**. You can edit a card only before it starts (while it is waiting).

## 5. Download sections (✂)

To download only part of a video, click ✂ (Edit sections) on a waiting card. Clips don't have this button.

https://github.com/user-attachments/assets/a824a034-11dc-4e3a-b585-31497ce9bec8

- Click **+ Add section** to add a row, enter the start and end times, then click **OK**. Just type digits — they fill in from the right, starting with seconds (`0100` = 1 minute).
- To set a frame too, type `.` to move to the frame field next to it.
- Leave the start or end empty to use the start or end of the video.
- You can add up to 20 sections, and each one is saved as its own file. To reorder, drag ⠿ on the left of a row.

## 6. Status filters, pause, retry

https://github.com/user-attachments/assets/92a0291b-13b2-496f-960c-ef8b4dc7fdac

- **To show cards in one state only**: open the dropdown in the third row and pick Waiting, In progress, Paused, Finished or Failed. The number next to each name is the card count.
- **To show every card again**: pick **All** in the dropdown. While a filter is on, the dropdown text is shown in the accent color. Adding cards does not change the filter, so if a new card does not show up, pick **All**.
- **To pause**: while downloading, click ‖ (Pause all) at the bottom. Click it again to resume. The ‖ on a card does the same.
- **To download a failed card again**: fix the cause shown on the card first, then click ↻ (Retry). ↻ only puts the card back into the waiting state. If a download is in progress, the card is downloaded when its turn comes, in on-screen order along with the other waiting cards; otherwise, start again with ▷.
- **To stop downloading**: click ■ (Stop). If a download is in progress, the app asks first.

## 7. Settings

Click ⚙ (Settings, Ctrl+,) to open the settings window. It has five tabs: General, Download, Display, Account and Advanced. Changes apply when you click **Save**.

![Settings — General](images/settings-general-en.png)

- **General**: **Language** changes after you restart the app. **Theme** can be System, Dark or Light. **After Download** can put the computer to sleep or shut it down when downloads finish.

![Settings — Download](images/settings-download-en.png)

- **Download**: **Default save location** is the folder the save location button shows each time the app starts. Left empty (**Default location**), it uses the system Downloads folder. Folders you add to **Favorites** appear in the save location button's menu.
- **File name template**: the file name pattern for new cards. The buttons below it (+ Title, + Resolution, …) insert tokens, and **Preview** shows the result.

| Button | Token | Value |
|---|---|---|
| Title | `{title}` | The video's original title |
| Resolution | `{resolution}` | The chosen resolution, like 1080p |
| Live date | `{live_date}` | The day the stream went live |
| Date added | `{added_date}` | The day the video was added to the list |
| Video ID | `{video_id}` | The number at the end of the video address |
| Channel | `{channel}` | The channel name |

The initial template is `{video_id} {channel} {title} {resolution}`. Characters that can't be used in a file name (`\ / : * ? " < > |`) are not allowed.

- **Display**: turn smaller thumbnails and the tint on finished and failed cards on or off.
- **Account**: where you enter cookies (section 9).

## 8. Open the logs and settings folders — when reporting a problem

![Settings — Advanced](images/settings-advanced-en.png)

On the **Advanced** tab, click **Open** next to **Logs Folder** or **Settings Folder** to open that folder. When you report a problem on [Issues](https://github.com/honey720/chzzk-vod-downloader-v2/issues), please include:

- The version, copied with **Copy** next to **Version**
- The log file after reproducing the problem. Turn on **Detailed logs** and try again if more detail is needed
- Open the log before posting it and remove anything you don't want others to see (folder names and so on)

## 9. Troubleshooting

![Settings — Account](images/settings-account-en.png)

- **"This video requires viewing permission" or "Channel membership required"**: the video can only be watched while logged in. Enter the cookies of an account that can watch it in the `NID_AUT` and `NID_SES` fields on the **Account** tab in Settings. The **Help** button on the same tab explains how to get the values. The app only downloads videos your own account can watch.
- Cookies work like your login. Don't show them to anyone or attach them to a problem report.
- **The card shows why it failed**: for network, disk space or save folder problems, the message on the card tells you what to do. Fix it, then click ↻ (Retry). If a download is in progress, the card is downloaded when its turn comes; otherwise, start again with ▷ (section 6).
- If it still fails, report it with the log as in section 8.

## Disclaimer

- This is an unofficial tool made by an individual. It is not made, approved or sponsored by NAVER or CHZZK, and it is not affiliated with NAVER or CHZZK.
- "치지직", "CHZZK", "NAVER" and related names and trademarks belong to their respective owners.
- Copyright in downloaded videos belongs to their creators and rights holders. Follow the CHZZK Terms of Service and copyright law. Do not re-upload or redistribute downloaded videos without the rights holder's permission. You are responsible for how you use this program.
- This program is provided "as is", under the disclaimer of warranty in the GPL-3.0 license. See [LICENSE](../LICENSE) for details.
