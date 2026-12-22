# JKOM 구논문 아카이브 — 자동화 파이프라인 (`automation` 브랜치)

공개 사이트는 `main` 브랜치(https://beanalogue.github.io/jkom-archive/)에 있고, 이 브랜치는 사이트를 만드는 파이프라인 스크립트와 원본 데이터를 보관합니다.

## 구성
- `scripts/process_one.py` — 논문 1편 처리: document-parse enhanced(300dpi) + 레이아웃 복원 → solar-pro4 원문 교정·현대어 번역·요약·대본 → edge-tts 1인 나레이션 / 2인 대담 MP3 → `data/articles/{id}.json`·`data/progress.json`
- `scripts/batch_runner.py` — **무토큰 고속 순차 배치 러너**: `process_one.py` 단계별 파이프라인을 1편씩 반복(단일 실행 락 `working/.batch.lock` · 무료기간·키·모델 화이트리스트 가드 · 실패 1회 재시도 → `logs/batch_failures.jsonl`) + 안전장치 3종:
  1. **레이아웃 지문(`layout_signature`)**: 페이지별 세로/가로·띠 수(1/2/3/4+)·읽기방향(rtl/ltr)을 `v3_rtl`·`h2_ltr` 처럼 요약. 직전 정상 처리 논문과 달라지면 `logs/layout_shifts.jsonl`에 `{article_id, year, vol, no, prev_sig, new_sig, ts}` 기록.
  2. **품질 게이트(`needs_check` 격리)**: 페이지당 복원 글자 수 ≥ 250(1쪽 단신 120 · 1쪽 권두언 60 예외), 빈 페이지 비율 ≤ 0.2, 대체문자 비율 ≤ 0.02, 오디오 2종 존재·디코드 오류 0·길이 ≥ 20초, `review_candidates > 80`은 경고 태그. 불합격 논문은 `data/quarantine/{id}.json` + `progress.json` status `needs_check`로 격리하고 `build_site.py` 공개 목록에서 제외(다음 편 계속). 기존 `text_only`(133·230)는 오디오 심사 면제.
  3. **10편 묶음 배포** (`--publish-every 10`) + 상태 요약 `logs/batch_status.json` (일일 점검용: `total_done`, `total_quarantined`, `total_failed`, `layout_shifts_count`, `last_article_id`, `last_layout_signature`, `last_publish_at_kst`, `stopped_reason`).
- `scripts/test_batch_guards.py` — batch_runner 안전장치 단위 테스트(20 tests · 137 checks, API 호출 0건)
- `scripts/build_site.py` — `data/` → `site/data/` 빌드 (공개용 사본에서 로컬 내부경로 제거, 격리 논문 제외 + 잔재 정리) + `site_template/` → `site/` 정적 템플릿 동기화(디자인이 재빌드마다 유지됨)
- `scripts/publish_site.sh` — 원격 동기화(`deploy`/`deploy-src` rebase --autostash) → `site/` → `main` 브랜치 배포 + 라이브 반영 확인 (`scripts/`·`data/`·`data/quarantine/`·`MINIPC_BATCH_RUN.md` → `automation` 동기화)
- `site_template/` — 공개 사이트 정적 템플릿(index.html·styles.css·app.js·favicon.svg·assets/og-cover.png·fonts) — `build_site.py` 가 매 빌드마다 `site/` 로 복사
- `scripts/verify_site.py` — Playwright 로컬 렌더링·오디오 검증
- `scripts/upstage_guard.py` — 모델 화이트리스트 `{document-parse, solar-pro4}` + 무료기간(2027-03-31 KST) 가드
- `MINIPC_BATCH_RUN.md` — 미니PC 무토큰 배치 실행 가이드(1줄 실행 · 모니터링 · 중단/재개 · `needs_check` 격리 검토)
- `data/` — 논문 JSON(`articles/`), MP3(`audio/`), 품질 게이트 격리(`quarantine/`), 진행률(`progress.json`), 대상 목록(`candidates/jkom_1960_1979_articles.json`)

## 경계
- 원본 PDF(`cache/pdfs/`), 스캔 이미지, 작업 산출물(`working/`), 로그·키는 커밋하지 않습니다.
- 유료 API 호출 금지. 모델 화이트리스트 밖 모델은 호출 즉시 차단됩니다.
- `UPSTAGE_API_KEY`는 환경변수로만 주입합니다.

## 실행 예
```bash
python3 scripts/test_batch_guards.py
python3 scripts/batch_runner.py --dry-run --limit 3
python3 -u scripts/batch_runner.py --publish-every 10 --sleep-sec 2.5
```
