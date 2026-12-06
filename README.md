
[![한국어](https://img.shields.io/badge/한국어-클릭-yellow?style=flat-square)](README.md)
[![English](https://img.shields.io/badge/English-Click-yellow?style=flat-square)](README-en.md)
[![release](https://img.shields.io/github/v/release/honey720/chzzk-vod-downloader-v2?style=flat-square)](https://github.com/honey720/chzzk-vod-downloader-v2/releases)


<p align="center">
  <img src="resources/icon.png" alt="logo" width="128">
</p>

# 치지직 VOD 다운로더 v2

> 치지직 다시보기와 클립을 다운로드하는 프로그램입니다.

![main](docs/images/main-cards-ko.png)

---

## ✨ 특징

- 인터넷 회선이 낼 수 있는 최대 속도로 내려받습니다.
- 여러 영상을 목록에 담아 한 번에 받을 수 있습니다.
- 원하는 화질을 골라서 받을 수 있습니다.
- 쿠키를 등록하면 연령 제한 영상과 멤버십 전용 영상도 받을 수 있습니다.
- 영상에서 원하는 구간만 골라 받을 수 있습니다.

---

## 💾 다운로드

최신 버전은 [Releases](https://github.com/honey720/chzzk-vod-downloader-v2/releases) 페이지에 있습니다. 아래 표에서 내 OS에 맞는 파일을 받으세요. (`<버전>` 자리에는 릴리즈 태그가 들어갑니다. 예: `v2.12.0`)

| OS | 지원 범위 | 받을 파일 |
|---|---|---|
| Windows | Windows 10 / 11 (x64) | `CVDv2-<버전>-windows-portable.zip` 또는 `CVDv2-<버전>-windows.exe` |
| macOS | **Apple Silicon(M1 이상) 전용 — 인텔 맥은 지원하지 않습니다** | `CVDv2-<버전>-macos-arm64.zip` |
| Linux | Ubuntu 22.04 이상 상당 (x64) | `CVDv2-<버전>-linux` |

> **Windows**: portable(zip)은 압축을 먼저 풀고 `CVDv2` 폴더의 `CVDv2.exe`를 실행하세요. 설정과 로그는 그 폴더 안 `data/`에 따로 저장되어 실행 파일 하나짜리(.exe)판 설정과 섞이지 않습니다 — .exe판 설정을 쓰려면 `%APPDATA%\chzzk-vod-downloader-v2` 폴더의 파일을 `data/`에 직접 복사하세요. 쓰기 권한이 없는 폴더(`C:\Program Files` 등)에 풀면 실행되지 않습니다. 실행 파일 하나짜리 .exe판 `CVDv2-<버전>-windows.exe`도 portable(zip)과 함께 냅니다 — 받은 파일을 바로 실행하며, 설정과 로그는 `%APPDATA%\chzzk-vod-downloader-v2`에 저장됩니다.

> 여기에 해당하지 않는 환경이라면 소스에서 직접 실행할 수도 있습니다 — 아래 **개발자 안내**를 펼쳐 보세요.

---

## 🚀 사용법

처음 쓰신다면 화면마다 따라 할 수 있는 [사용 설명서](docs/USAGE.md)를 보세요.

1. **영상 추가**
   - 다시보기나 클립 URL을 주소 칸에 붙여넣고 엔터를 치거나 오른쪽 **＋**(등록) 버튼을 누르면 목록에 추가됩니다.
   - 치지직 페이지의 영상 카드를 끌어다 놓아도 되고, 메모장에 모아 둔 URL 목록을 통째로 끌어와도 됩니다.

2. **화질 선택**
   - 카드의 **✎**(편집) 버튼을 눌러 편집 창의 **해상도**에서 고르세요. 따로 고르지 않으면 설정의 **기본 해상도**(처음 값: 가장 높은 것)로 받습니다.

3. **구간 선택 · 저장 위치 (선택)**
   - 영상의 일부만 받으려면 카드의 **✂**(구간 편집) 버튼을 눌러 받을 구간을 정하세요. 구간은 20개까지 넣을 수 있고, 구간마다 파일 하나로 저장됩니다. 클립에는 구간 기능이 없습니다.
   - 시각은 숫자만 치면 오른쪽(초)부터 채워집니다(예: `0100` = 1분). 옆의 프레임 칸에는 프레임 번호를 넣습니다.
   - 시작이나 끝을 비워 두면 영상의 처음이나 끝으로 정해집니다.
   - 카드 편집 창의 **저장 위치**에서 그 카드의 저장 폴더를 바꿀 수 있습니다. 구간 파일은 모두 이 폴더에 저장됩니다.
   - 구간과 저장 위치는 다운로드를 시작하기 전에만 바꿀 수 있습니다.

4. **다운로드**
   - 아래쪽 **▷**(다운로드) 버튼으로 시작합니다. 받는 중에 다시 누르면 모두 일시정지하고, **■**(중지) 버튼으로 멈춥니다.

5. **설정 · 쿠키 등록**
   - 연령 제한 영상과 멤버십 전용 영상은 해당 계정의 쿠키를 등록해야 받을 수 있습니다. **⚙**(설정)의 **계정** 탭에서 쿠키를 등록하세요.
   - 언어를 바꿨다면 저장한 뒤 프로그램을 다시 시작해야 바뀝니다.

---

<details>
<summary><b>📖 유저 안내 — macOS 첫 실행 · 백신 오탐</b></summary>

#### 🍎 macOS에서 처음 실행할 때

앱에 코드 서명이 없어서 처음 열면 "확인되지 않은 개발자" 경고와 함께 실행이 막힙니다. 처음 한 번만 허용하면 그다음부터는 평소대로 실행됩니다. 절차는 macOS 버전마다 조금씩 다르니 애플 공식 안내 **[알 수 없는 개발자의 Mac 앱 열기](https://support.apple.com/ko-kr/guide/mac-help/mh40616/mac)** 를 따라 주세요. 요약하면:

1. `CVDv2.app`을 실행하고, 경고 창이 뜨면 닫습니다.
2. **시스템 설정 → 개인정보 보호 및 보안**에서 CVDv2 항목 옆의 **확인 없이 열기**를 누릅니다.

터미널이 편하다면 격리 속성을 지우는 방법도 있습니다:

```bash
xattr -dr com.apple.quarantine /Applications/CVDv2.app
```

#### 🛡 백신이 악성 파일로 잡을 때

Nuitka로 컴파일한 실행 파일은 코드 서명과 평판 정보가 없어서, 일부 백신(특히 Windows Defender)이 악성으로 잘못 판정하는 일이 흔합니다. 컴파일 방식 때문에 생기는 오탐이며 실제 악성 코드가 아닙니다.

- 릴리즈마다 **VirusTotal 전체 엔진 검사 링크**를 릴리즈 노트에 첨부하니 직접 확인할 수 있습니다.
- 실행 파일은 **BitDefender Labs에서 안전(무해) 판정**을 받았습니다.

</details>

<details>
<summary><b>🛠 개발자 안내 — 소스에서 실행 · 개발용 스크립트 · 라이선스</b></summary>

#### 소스에서 실행

의존성은 [uv](https://docs.astral.sh/uv/)로 관리하며, Python 3.13 이상이 필요합니다.

```bash
uv sync                  # 의존성 설치
uv run python CVDv2.py    # 앱 실행
```

#### 개발용 스크립트

- 다운로드 문제를 제보할 때는 `uv run python scripts/capture_playback_debug.py <VOD URL>` 로 응답을 캡처해 함께 첨부해 주세요. 쿠키와 토큰은 자동으로 지워집니다.
- GUI 없이 받으려면: `uv run python scripts/headless_download.py <VOD/클립 URL> [--resolution N] [--output PATH] [--timeout SEC] [--section 시작-끝]`
  - 구간은 `HH:MM:SS:FF-HH:MM:SS:FF`(시:분:초:프레임)로 적고, `--section`을 여러 번 줄 수 있습니다.

#### 라이선스

- 이 프로그램은 [GPL-3.0](LICENSE) 라이선스로 배포됩니다.
- 배포본에는 받은 영상의 재포장(remux)과 구간 자르기에 쓰는 [FFmpeg](https://ffmpeg.org) 실행 파일이 들어 있습니다
  — pip 패키지 [imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg)(BSD-2-Clause)가 동봉하는 GPL 빌드 바이너리입니다.
  FFmpeg는 FFmpeg 프로젝트의 저작물이며, 소스 코드는 [FFmpeg 공식 저장소](https://github.com/FFmpeg/FFmpeg)와
  각 빌드 제공처에서 구할 수 있습니다.

</details>

---

## 💡 문의

버그를 발견했거나 제안이 있다면 [Issues](https://github.com/honey720/chzzk-vod-downloader-v2/issues)에 남겨 주세요.

---

## ⚖ 면책

- 아직 안정 버전이 아닙니다.
- 이 프로그램은 개인이 만든 비공식 도구입니다. 네이버 · 치지직(CHZZK)이 만들거나 승인 · 후원한 프로그램이 아니며, 네이버 · 치지직과 관계가 없습니다.
- 「치지직」 · 「CHZZK」 · 「NAVER」 등의 이름과 상표는 각 소유자의 것입니다.
- 받은 영상의 저작권은 창작자와 권리자에게 있습니다. 치지직 이용약관과 저작권법을 지켜 주세요. 받은 영상을 권리자의 허락 없이 다시 올리거나 배포하지 마세요. 이용에 따른 책임은 사용자에게 있습니다.
- 이 프로그램은 「있는 그대로」 제공되며, GPL-3.0 라이선스의 보증 부인 조항을 따릅니다. 자세한 내용은 [LICENSE](LICENSE)를 보세요.
