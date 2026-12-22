# JKOM 구논문 아카이브 — 자동화 파이프라인 (`automation` 브랜치)

공개 사이트는 `main` 브랜치(https://beanalogue.github.io/jkom-archive/)에 있고, 이 브랜치는 사이트를 만드는 파이프라인 스크립트와 원본 데이터를 보관합니다.

## 구성
- `scripts/process_one.py` — 논문 1편 처리: document-parse enhanced(300dpi) + 레이아웃 복원 → solar-pro4 원문 교정·현대어 번역·요약·대본 → edge-tts 1인 나레이션 / 2인 대담 MP3 → `data/articles/{id}.json`·`data/progress.json`
- `scripts/build_site.py` — `data/` → `site/data/` 빌드 (공개용 사본에서 로컬 내부경로 제거)
- `scripts/publish_site.sh` — `site/` → `main` 브랜치 배포 + 라이브 반영 확인
- `scripts/verify_site.py` — Playwright 로컬 렌더링·오디오 검증
- `scripts/upstage_guard.py` — 모델 화이트리스트 `{document-parse, solar-pro4}` + 무료기간(2027-03-31 KST) 가드
- `data/` — 논문 JSON, MP3, 진행률(`progress.json`)

## 경계
- 원본 PDF(`cache/pdfs/`), 스캔 이미지, 작업 산출물(`working/`), 로그·키는 커밋하지 않습니다.
- 유료 API 호출 금지. 모델 화이트리스트 밖 모델은 호출 즉시 차단됩니다.
- `UPSTAGE_API_KEY`는 환경변수로만 주입합니다.
