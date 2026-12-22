# JKOM 구논문 디지털 아카이브

대한한의학회지(Journal of Korean Medicine, JKOM) 구논문을 제1권 1호부터 순차 전산화하는 공개 아카이브 — **원문 복원 · 현대어 번역 · 1인 해설 · 2인 라디오 대담** (S&R Lab · Stress & Resilience Lab, Dong-eui University).

- **라이브 사이트**: https://beanalogue.github.io/jkom-archive/
- 수록 논문 목록·진행률은 `data/index.json`, 논문별 데이터는 `data/articles/{id}.json`, 음성은 `data/audio/` 에 있습니다.
- 원본 PDF는 포함하지 않으며 각 논문의 `jkom.org` 원본 링크만 제공합니다.
- 원문 판독·번역·음성은 **AI 초안으로 검수 전**입니다.
- 파이프라인 스크립트와 원본 데이터, 정적 템플릿(`site_template/`)은 `automation` 브랜치에 있습니다.

## 사이트 구성 (`main`)
- `index.html` — OG/Twitter 메타(`assets/og-cover.png`, 1200×630) · Google Fonts `Noto Serif KR` + 로컬 `Pretendard` · 헤더/푸터
- `styles.css` — 한지(`#FBF9F4`) · 묵색(`#1C1917`) · 딥틸(`#0F766E`) · 낙관 주홍(`#B44332`) 에디토리얼 아카이브 디자인
- `app.js` — 해시 라우팅 SPA
  - 히어로·실시간 아카이브 현황 카드, 핵심 지표 시각화 스트립(전체 진행률 · 연대별 공개 편수 SVG 막대 · 총 오디오 재생 시간)
  - 연대별 권·호 히트맵/타일 지도(201호, 호버 툴팁, 클릭 시 해당 호 필터로 이동)
  - 연대별 섹션 → 권/호 묶음 카드 그리드, 검색·빠른 필터(전체/오디오 완비/텍스트 전용/검수 메모/연대)·`카드형/목차형` 보기 토글
  - 논문 상세: 커스텀 오디오 플레이어(재생/일시정지·탐색·배속 1.0×~2.0×·시간·펄스), `복원 원문 / 현대어 번역 / 핵심 요약 / 검수 메모` 탭 + `나란히 대조` 보기, 복사 버튼·토스트, `jkom.org` 원문 링크
- `favicon.svg` — 낙관 `典` 심볼 · `assets/og-cover.png` — SNS 미리보기 이미지
- `fonts/` — Pretendard woff2 4종

## 템플릿 동기화 (`automation` 브랜치)
`build_site.py` 는 매 빌드마다 `site_template/`(index.html·styles.css·app.js·favicon.svg·assets·fonts)을 `site/` 로 복사하므로, 미니PC 배치가 `build_site.py` + `publish_site.sh` 로 다시 빌드·배포해도 새 디자인이 그대로 유지됩니다. `publish_site.sh` 는 배포 전에 `deploy`(main)·`deploy-src`(automation)를 `origin` 위로 `rebase --autostash` 한 뒤 배포합니다.
