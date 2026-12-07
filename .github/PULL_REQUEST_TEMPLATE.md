## 관련 이슈

Closes #

## 변경 내용

<!-- 무엇을 어떻게 바꿨는지 요약 -->

## 검증

- [ ] `uv run ruff check .` 통과
- [ ] `xvfb-run -a uv run pytest` 전체 통과
- [ ] 새 로직에 대한 테스트 추가됨 (core 변경 시)
- [ ] CodeRabbit CLI 리뷰: <판> · 지적 N건(Critical · Major · Minor) · 처리 — 고침 N · 까닭 N
  - 기준 커밋: 

## 아키텍처 체크

- [ ] core → app import 없음 (단방향 의존 유지)
- [ ] view에서 core 직접 호출 없음 (viewmodel 경유)
- [ ] 제안 구역(구조/의존성/플러그인 인터페이스) 변경 없음 — 있다면 승인된 이슈 번호:

## 리뷰어에게

<!-- 판단이 필요했던 지점, 스크린샷(UI 변경 시) 등 -->
