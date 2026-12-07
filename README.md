
[![한국어](https://img.shields.io/badge/한국어-클릭-yellow?style=flat-square)](README.md)
[![English](https://img.shields.io/badge/English-Click-yellow?style=flat-square)](README-en.md)
[![release](https://img.shields.io/github/v/release/honey720/chzzk-vod-downloader-v2?style=flat-square)](https://github.com/honey720/chzzk-vod-downloader-v2/releases)


<p align="center">
  <img src="resources/icon.png" alt="logo" width="128">
</p>

# 치지직 VOD 다운로더 v2

> 치지직 다시보기와 클립을 다운로드하는 프로그램입니다.

https://github.com/user-attachments/assets/c010b7f7-55d2-4b40-b95b-09905f4ac815

---

## ✨ 특징

- 인터넷 회선이 낼 수 있는 최대 속도로 내려받습니다.
- 여러 영상을 목록에 담아 한 번에 받을 수 있습니다.
- 원하는 화질을 골라서 받을 수 있습니다.
- 쿠키를 등록하면 연령 제한 영상과 멤버십 전용 영상도 받을 수 있습니다.
- 영상에서 원하는 구간만 골라 받을 수 있습니다.

---

## 💾 다운로드

[Releases](https://github.com/honey720/chzzk-vod-downloader-v2/releases) 페이지에서 내 OS에 맞는 파일을 받으세요.

| OS | 지원 범위 | 파일 이름 끝 |
|---|---|---|
| Windows | Windows 10 / 11 (x64) | `-windows-portable.zip` 또는 `-windows.exe` |
| macOS | **Apple Silicon(M1 이상) 전용 — 인텔 맥은 지원하지 않습니다** | `-macos-arm64.zip` |
| Linux | Ubuntu 22.04 이상 상당 (x64) | `-linux` |

파일 이름 예: `CVDv2-v2.12.0-windows-portable.zip`

Windows는 둘 가운데 하나를 받으세요.

- **portable(zip)**: 압축을 풀어 씁니다. 설정과 로그를 프로그램 폴더 안에 둡니다.
- **.exe**: 받은 파일 하나를 바로 실행합니다.

자세한 차이는 [사용 설명서 1절](docs/USAGE.md#1-받기)에 있습니다. 여기에 해당하지 않는 환경이라면 소스에서 직접 실행할 수도 있습니다 — 아래 **개발자 안내**를 펼쳐 보세요.

---

## 🚀 사용법

1. 치지직 다시보기 · 클립 주소를 주소 칸에 붙여 넣고 Enter를 누릅니다. 치지직 페이지의 영상 카드를 목록에 끌어다 놓아도 됩니다.
2. 아래쪽 **▷**(다운로드)를 누릅니다.
3. 다 받으면 아래쪽에 「완료 1」처럼 받은 개수가 보입니다. 카드의 **📁**(다운로드 위치 열기)로 저장 폴더를 엽니다.

화질 · 구간 · 저장 위치 · 쿠키 등록은 [사용 설명서](docs/USAGE.md)에 화면마다 있습니다.

---

<details>
<summary><b>📖 유저 안내 — macOS 첫 실행 · 백신이 잘못 잡을 때</b></summary>

#### 🍎 macOS에서 처음 실행할 때

이 앱은 애플의 서명을 받지 않아서 처음 열면 "확인되지 않은 개발자" 경고와 함께 열리지 않습니다. 처음 한 번만 허용하면 그다음부터는 평소대로 실행됩니다. 절차는 macOS 버전마다 조금씩 다르니 애플 공식 안내 **[알 수 없는 개발자의 Mac 앱 열기](https://support.apple.com/ko-kr/guide/mac-help/mh40616/mac)** 를 따라 주세요. 요약하면:

1. `CVDv2.app`을 실행하고, 경고 창이 뜨면 닫습니다.
2. **시스템 설정 → 개인정보 보호 및 보안**에서 CVDv2 항목 옆의 **확인 없이 열기**를 누릅니다.

터미널이 편하다면 아래 명령 한 줄로도 됩니다. 인터넷에서 받은 파일에 macOS가 붙이는 표시를 지웁니다.

```bash
xattr -dr com.apple.quarantine /Applications/CVDv2.app
```

#### 🛡 백신이 악성 파일로 잡을 때

이 프로그램의 실행 파일은 서명이 없고 내려받은 사람이 많지 않은 파일이라, 일부 백신(특히 Windows Defender)이 악성으로 잘못 잡는 일이 흔합니다. 실제 악성 코드가 아닙니다.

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

- 이 프로그램은 개인이 만든 비공식 도구입니다. 네이버 · 치지직(CHZZK)이 만들거나 승인 · 후원한 프로그램이 아니며, 네이버 · 치지직과 관계가 없습니다.
- 「치지직」 · 「CHZZK」 · 「NAVER」 등의 이름과 상표는 각 소유자의 것입니다.
- 받은 영상의 저작권은 창작자와 권리자에게 있습니다. 치지직 이용약관과 저작권법을 지켜 주세요. 받은 영상을 권리자의 허락 없이 다시 올리거나 배포하지 마세요. 이용에 따른 책임은 사용자에게 있습니다.
- 이 프로그램은 「있는 그대로」 제공되며, GPL-3.0 라이선스의 보증 부인 조항을 따릅니다. 자세한 내용은 [LICENSE](LICENSE)를 보세요.
