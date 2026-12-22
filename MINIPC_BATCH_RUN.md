# 미니PC 무토큰 배치 실행 가이드 — JKOM 구논문 순차 전산화

작성: 2026-12-22 KST · 대상: 진료실 N150 미니PC(`beanalogue@100.88.8.7` / 같은 공유기 `192.168.0.36`)
작업 폴더(미니PC 기준): `~/jkom-archive/`

스파크(피클) 크레딧을 쓰지 않고, 미니PC에서 `scripts/batch_runner.py`가 논문을 1편씩
`parse → restore → translate → scripts → tts → archive`로 처리하고, **10편 묶음**마다
`build_site.py` + `publish_site.sh`로 공개 사이트(https://beanalogue.github.io/jkom-archive/)를
갱신한다. 안전장치 3종(레이아웃 지문 감지 · 품질 게이트 격리 `needs_check` · 묶음 배포)이 내장돼 있다.

- API 비용: **0원** — `document-parse`·`solar-pro4`만 사용(무료 기간 2027-03-31 KST, `upstage_guard.py`가 강제).
- 일일 점검: 예약 작업이 `~/jkom-archive/logs/batch_status.json` **1개만 읽고** 완료 수·격리·형식 전환을 보고한다.

---

## 0. 최초 1회 준비 (미니PC)

```bash
ssh beanalogue@100.88.8.7          # 같은 공유기면 192.168.0.36
sudo apt-get update && sudo apt-get install -y ffmpeg git python3-venv   # 이미 있으면 생략

mkdir -p ~/jkom-archive ~/jkom-candidates && cd ~/jkom-archive

# 1) 저장소 두 브랜치 체크아웃 (automation = 스크립트·데이터 원본 / main = 공개 사이트 체크아웃)
git clone -b automation https://github.com/beanalogue/jkom-archive.git deploy-src
git clone -b main       https://github.com/beanalogue/jkom-archive.git deploy

# 2) 루트 작업 폴더에 scripts/·data/ 배치 (publish_site.sh 가 이 폴더를 기준으로 동작)
cp -r deploy-src/scripts deploy-src/data .

# 3) 대상 목록(1963~1978년 후보 45호) — process_one 이 ~/jkom-candidates/ 에서 읽는다
cp deploy-src/data/candidates/jkom_1960_1979_articles.json ~/jkom-candidates/

# 4) 파이썬 의존성 (전용 venv)
python3 -m venv .venv && . .venv/bin/activate
pip install -U pip requests beautifulsoup4 pymupdf numpy edge-tts

# 5) 최초 site 빌드 (deploy/main 에 올릴 공개 사이트 후보)
python3 scripts/build_site.py

# 6) API 키 — 값은 출력·기록하지 않는다(권한 600)
mkdir -p ~/.config/jkom && chmod 700 ~/.config/jkom
read -rsp 'UPSTAGE_API_KEY: ' UPSTAGE_API_KEY \
  && printf '%s' "$UPSTAGE_API_KEY" > ~/.config/jkom/upstage.key \
  && chmod 600 ~/.config/jkom/upstage.key && echo
unset UPSTAGE_API_KEY

# 7) GitHub push 인증 확인 (publish_site.sh 가 main·automation 에 push 한다)
git -C deploy     push --dry-run origin main
git -C deploy-src push --dry-run origin automation
#   인증 오류(403/404)가 나면: gh auth login(또는 fine-grained PAT 를 credential.helper 로 저장) 후 재확인
```

- `scripts/process_one.py`는 대상 목록을 `~/jkom-candidates/jkom_1960_1979_articles.json`에서 읽고,
  실제 호 목록 캐시는 `~/jkom-archive/cache/issues/`에 자동 생성한다(네트워크로 목록을 긁지 않음).
- 스크립트 업데이트를 받을 때: `git -C deploy-src pull origin automation && cp deploy-src/scripts/*.py deploy-src/scripts/*.sh scripts/`
  (자동화 브랜치 `automation`이 스크립트 원본이다).

---

## 1. 실행 — 1줄 명령

### (a) nohup (가장 간단)

```bash
cd ~/jkom-archive && UPSTAGE_API_KEY="$(cat ~/.config/jkom/upstage.key)" \
  nohup .venv/bin/python3 -u scripts/batch_runner.py --publish-every 10 --sleep-sec 2.5 \
  >> logs/batch_nohup.log 2>&1 &
```

### (b) tmux (언제든 화면 다시 붙기)

```bash
tmux new -s jkom
cd ~/jkom-archive && UPSTAGE_API_KEY="$(cat ~/.config/jkom/upstage.key)" \
  .venv/bin/python3 -u scripts/batch_runner.py --publish-every 10 --sleep-sec 2.5 \
  2>&1 | tee -a logs/batch_nohup.log
#   나가기: Ctrl-b → d  /  다시 붙기: tmux attach -t jkom
```

### (c) systemd user service (부팅·로그아웃과 무관하게)

`~/.config/systemd/user/jkom-batch.service`:

```ini
[Unit]
Description=JKOM old-paper archive token-free batch runner
After=network-online.target

[Service]
WorkingDirectory=/home/beanalogue/jkom-archive
EnvironmentFile=/home/beanalogue/.config/jkom/upstage.env
ExecStart=/home/beanalogue/jkom-archive/.venv/bin/python3 -u scripts/batch_runner.py --publish-every 10 --sleep-sec 2.5
Restart=no
StandardOutput=append:/home/beanalogue/jkom-archive/logs/batch_nohup.log
StandardError=append:/home/beanalogue/jkom-archive/logs/batch_nohup.log

[Install]
WantedBy=default.target
```

```bash
# EnvironmentFile 형식: UPSTAGE_API_KEY=...  (chmod 600, 값은 출력 금지)
install -m 600 /dev/null ~/.config/jkom/upstage.env
printf 'UPSTAGE_API_KEY=%s\n' "$(cat ~/.config/jkom/upstage.key)" > ~/.config/jkom/upstage.env
chmod 600 ~/.config/jkom/upstage.env
systemctl --user daemon-reload
systemctl --user enable --now jkom-batch.service
loginctl enable-linger beanalogue        # 로그아웃 후에도 user 서비스 유지
systemctl --user status jkom-batch.service
```

### 옵션

| 옵션 | 기본값 | 설명 |
|---|---|---|
| `--limit N` | `0` (무제한) | 이번 실행에서 시도할 최대 논문 수 |
| `--sleep-sec 2.5` | `2.5` | 논문 사이 대기(초) — jkom.org 요청 매너 간격 |
| `--publish-every 10` | `10` | N편 완료(PASS)마다 `build_site.py` + `publish_site.sh` (종료 시 남은 완료분은 자동 1회 배포) |
| `--no-publish` | off | 빌드·배포 생략(로컬 처리만) |
| `--dry-run` | off | 락·가드·대상 선정·상태 파일 기록만 (API 호출 0건) |
| `--year 1963` | 전체 | 해당 연도 호만 필터 |

종료코드: `0` 정상 완료/드라이런 · `1` 치명적 오류 · `2` 이미 실행 중(락) · `3` 가드 차단(무료기간 종료·키 부재·화이트리스트 변조 → API 호출 0건으로 안전 종료).

---

## 2. 모니터링

```bash
cd ~/jkom-archive
python3 -m json.tool logs/batch_status.json | head -40    # 일일 점검이 읽는 요약 1개
tail -f logs/batch_nohup.log                              # 진행 로그
cat working/.batch.lock                                   # 실행 중이면 PID·시작시각
wc -l logs/layout_shifts.jsonl logs/batch_failures.jsonl  # 형식 전환 / 실패 기록
ls data/quarantine/                                       # 격리(needs_check) 목록
ls data/articles | wc -l                                  # 아카이브 논문 수
python3 scripts/test_batch_guards.py                      # 안전장치 자체 점검(20 tests · 137 checks, API 0건)
```

- `logs/batch_status.json`의 `last_run.finished_at_kst` 가 없으면 **지금 실행 중**.
- `stopped_reason`: `no_targets_left`(남은 대상 없음) · `limit_reached` · `stop_file_detected` · `signal_received` · `guard_blocked: …` · `dry_run: …`
- 개별 단계 로그: `logs/process_<id>.log`(process_one) · `logs/batch_phase_<id>_<단계>.log`(배치가 감싼 실행)
- 실패 기록: `logs/batch_failures.jsonl` (`status: "failed_retry"`, `phase`, `returncode`, `log_tail`)
- 형식 전환 기록: `logs/layout_shifts.jsonl` (`{article_id, year, vol, no, prev_sig, new_sig, ts}`)

---

## 3. 중단 · 재개

```bash
# 우아한 중단: 지금 논문을 끝내고 멈춘다 (다음 루프에서 stop_file_detected)
touch ~/jkom-archive/working/.batch.stop

# 즉시 중단(긴급)
kill "$(python3 -c "import json;print(json.load(open('$HOME/jkom-archive/working/.batch.lock'))['pid'])")"
#   → 다음 실행 때 죽은 PID 잔재 락은 자동 회수된다.

# 재개: stop 파일을 지우고 같은 1줄 명령을 다시 실행 (끝난 단계의 중간 산출물 working/<id>/ 은 재사용)
rm -f ~/jkom-archive/working/.batch.stop
```

- 한 실행이 끝까지 가면 `stopped_reason: "no_targets_left"`로 종료한다(현재 후보 목록 45호 소진 시).
  새 호 목록이 추가되면 같은 명령을 다시 실행하면 이어진다.
- 실패(`failed_retry`) 논문은 `progress.json`에 `in_progress`로 남아 다음 배치 대상에서 자동 제외된다.
  수동 재처리: `cd ~/jkom-archive && UPSTAGE_API_KEY="$(cat ~/.config/jkom/upstage.key)" .venv/bin/python3 scripts/process_one.py --year Y --vol V --no N --article A --force`
  (성공하면 `logs/batch_failures.jsonl` 는 이력으로 남고, 상태 집계는 다음 배치부터 `failed` 에서 빠진다).

---

## 4. `needs_check` 격리 검토 방법

품질 게이트 불합격 논문은 **공개 사이트 목록에서 빠지고** `data/quarantine/{article_id}.json`에 격리된다.
다음 논문은 계속 처리된다.

```bash
cd ~/jkom-archive
ls data/quarantine/
python3 - <<'PY'
import json, pathlib
for p in sorted(pathlib.Path("data/quarantine").glob("*.json")):
    q = json.loads(p.read_text(encoding="utf-8"))
    print(q["article_id"], "|", q["title"], "|", q["reasons"])
PY
```

판정 기준(요약): 페이지당 복원 글자 수(공백 제외 추정) ≥ 250(1쪽 단신 120 · 1쪽 권두언 60 예외),
빈 페이지 비율 ≤ 0.2, 대체문자(`\ufffd` 등) 비율 ≤ 0.02, 오디오 2종 존재·디코드 오류 0·길이 ≥ 20초.
`review_candidates > 80` 은 격리 없이 경고 태그만 붙는다.

검토 후 처리:

1. **원인 확인** — `data/quarantine/{id}.json`의 `reasons`·`metrics`, 원문 대조는 `working/{id}/layout_analysis.json`·`solar_restore.json`·OCR 원문, 사이트 대조는 `data/articles/{id}.json`.
2. **재처리** — 예: OCR 결손이면 `python3 scripts/process_one.py --year Y --vol V --no N --article A --force`
   (수정 후 `python3 scripts/build_site.py` → `bash scripts/publish_site.sh`).
3. **승격(공개)** — 격리 파일 삭제 + `data/progress.json`의 해당 논문 `status`를 `done`으로 되돌린 뒤 `python3 scripts/build_site.py && bash scripts/publish_site.sh`.
   ```bash
   python3 - <<'PY'
   import json, pathlib
   aid = "1963_1_1_92"   # 실제 id
   pathlib.Path(f"data/quarantine/{aid}.json").unlink(missing_ok=True)
   p = pathlib.Path("data/progress.json"); d = json.loads(p.read_text(encoding="utf-8"))
   for a in d["articles"]:
       if a["id"] == aid:
           a["status"] = "done"; a.pop("quarantine_reasons", None); a.pop("quarantine_warnings", None)
   p.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
   print("승격:", aid)
   PY
   python3 scripts/build_site.py && bash scripts/publish_site.sh
   ```

---

## 5. 안전장치 · 경계

- **모델 화이트리스트** `{"document-parse", "solar-pro4"}` — `upstage_guard.assert_model` + 배치 시작 시 화이트리스트 변조 확인. 그 밖의 모델·유료 API 금지.
- **무료기간 가드** — 매 편 실행 전 `assert_free_period()`(≤ 2027-03-31 KST) · `get_api_key()` 재확인. 실패 시 `stopped_reason: guard_blocked: …`, 종료코드 3, API 호출 0건.
- **단일 실행 락** `working/.batch.lock` — 실행 중이면 즉시 종료(exit 2). 죽은 PID 잔재는 자동 회수.
- **레이아웃 지문** — 직전 정상 처리 논문과 다르면 `logs/layout_shifts.jsonl` 기록 + `layout_shifts_count` 누적.
- **품질 게이트** — `needs_check`는 `data/quarantine/` + `progress.json` status `needs_check`; `build_site.py`가 공개 목록·사이트 잔재에서 제외. 기존 텍스트 전용(`text_only`: 133·230)은 오디오 심사 면제로 그대로 공개 유지.
- **원본 PDF·스캔·`working/`·`logs/`·키** — 공개 저장소에 올리지 않는다(`cache/pdfs/` 로컬 전용). `publish_site.sh`는 `site/`(main)와 `scripts/`·`data/`·`data/quarantine/`·`MINIPC_BATCH_RUN.md`(automation)만 동기화한다.

---

## 6. 문제 해결

| 증상 | 확인/조치 |
|---|---|
| exit 2 로 즉시 종료 | 다른 배치가 실행 중 — `cat working/.batch.lock` 으로 PID 확인 |
| exit 3 (`guard_blocked`) | `UPSTAGE_API_KEY` 환경변수 주입 확인 / 2027-03-31 이후면 유료 전환 금지(중단) |
| `publish_site.sh` exit 1 (push 실패) | `git -C deploy push --dry-run origin main` 로 GitHub 인증 확인 |
| `publish_site.sh` exit 2 (PENDING) | push 완료·Pages 반영 지연 — `logs/batch_status.json`의 `last_publish_result.state` 확인, 재push 불필요 |
| `fatal: not a git repository` | `deploy/`·`deploy-src/` 체크아웃 누락 — 0절 1) 재실행 |
| 대상이 `no_targets_left` | 후보 목록(45호) 소진 — 새 연도 목록 추가 후 재실행 |
