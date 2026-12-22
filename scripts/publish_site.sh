#!/usr/bin/env bash
# site/ → beanalogue/jkom-archive 배포 스크립트
#   1) site/ 를 deploy/(main 체크아웃)에 동기화 → 커밋 → push
#   2) scripts/·data/ 를 deploy-src/(automation 체크아웃)에 동기화 → 커밋 → push (실패해도 배포는 계속)
#   3) https://beanalogue.github.io/jkom-archive/ 반영 확인(최대 5분 폴링)
#
# 사용: bash scripts/publish_site.sh [article_id]
#   article_id 를 주면 라이브 data/index.json 에 그 논문이 나타날 때까지 기다린다.
# 종료코드: 0 = push 완료 + 라이브 확인 / 2 = push 는 됐지만 라이브 확인 미완 / 1 = push 실패
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEPLOY="$ROOT/deploy"          # main 브랜치 체크아웃 (사이트 루트)
SRC="$ROOT/deploy-src"         # automation 브랜치 체크아웃 (스크립트·데이터)
ARTICLE="${1:-}"
LIVE_URL="https://beanalogue.github.io/jkom-archive/"
GIT_ID_NAME="beanalogue"
GIT_ID_EMAIL="168263427+beanalogue@users.noreply.github.com"

if [ ! -d "$DEPLOY/.git" ] || [ ! -d "$SRC/.git" ]; then
  echo "[publish] ERROR: deploy/ 또는 deploy-src/ git 체크아웃이 없습니다 ($ROOT)"; exit 1
fi

# ---------- 0) 원격과 동기화 ----------
# 다른 곳(디자인 커밋 등)에서 main/automation 이 앞서 있으면 rebase 후 배포한다.
git -C "$DEPLOY" pull --rebase --autostash -q origin main || {
  echo "[publish] ERROR: deploy(main) 를 origin/main 위로 rebase 하지 못했습니다 — 충돌 확인 진행 필요"; exit 1;
}
git -C "$SRC" pull --rebase --autostash -q origin automation || echo "[publish] WARN: deploy-src(automation) rebase 실패 — automation push 생략될 수 있음"

# ---------- 1) site/ → deploy/ (main) ----------
python3 - "$ROOT/site" "$DEPLOY" <<'PY'
import os, shutil, sys
from pathlib import Path

src, dst = Path(sys.argv[1]), Path(sys.argv[2])
keep = {".git", "README.md"}
# 지워야 할 파일: dst 에는 있지만 src 에 없는 것(keep 제외)
wanted = set()
for p in src.rglob("*"):
    if p.is_file():
        wanted.add(p.relative_to(src).as_posix())
for p in sorted(dst.rglob("*"), reverse=True):
    rel = p.relative_to(dst).as_posix()
    if rel.split("/")[0] in keep:
        continue
    if p.is_file() and rel not in wanted:
        p.unlink()
for p in sorted(dst.rglob("*"), reverse=True):
    rel = p.relative_to(dst).as_posix()
    if rel.split("/")[0] in keep:
        continue
    if p.is_dir() and not any(p.iterdir()):
        p.rmdir()
# 복사
for p in src.rglob("*"):
    rel = p.relative_to(src).as_posix()
    if rel.split("/")[0] in keep:
        continue
    target = dst / rel
    if p.is_dir():
        target.mkdir(parents=True, exist_ok=True)
    elif p.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, target)
print(f"[publish] site -> deploy 동기화 완료 ({len(wanted)} files)")
PY
[ $? -eq 0 ] || { echo "[publish] ERROR: site 동기화 실패"; exit 1; }

cd "$DEPLOY" || exit 1
git config user.name "$GIT_ID_NAME"; git config user.email "$GIT_ID_EMAIL"
git add -A
if git diff --cached --quiet; then
  echo "[publish] main: 변경 없음 (커밋 생략)"
else
  MSG="site: 아카이브 재빌드 $(date '+%Y-%m-%d %H:%M KST')"
  [ -n "$ARTICLE" ] && MSG="archive: add $ARTICLE ($(date '+%Y-%m-%d'))"
  git commit -q -m "$MSG" || { echo "[publish] ERROR: 커밋 실패"; exit 1; }
  echo "[publish] main: 커밋 $(git rev-parse --short HEAD) — $MSG"
  if ! git push -q origin main; then
    echo "[publish] ERROR: main push 실패"; exit 1
  fi
  echo "[publish] main: push 완료"
fi

# ---------- 2) scripts·data → deploy-src (automation) ----------
python3 - "$ROOT" "$SRC" <<'PY'
import shutil, sys
from pathlib import Path
root, dst = Path(sys.argv[1]), Path(sys.argv[2])
pairs = []
for p in (root / "scripts").glob("*.py"):
    pairs.append((p, dst / "scripts" / p.name))
for p in (root / "scripts").glob("*.sh"):
    pairs.append((p, dst / "scripts" / p.name))
for sub in ("articles", "audio"):
    for p in (root / "data" / sub).glob("*"):
        if p.is_file():
            pairs.append((p, dst / "data" / sub / p.name))
# 품질 게이트 격리(needs_check) 기록도 automation 브랜치에 백업한다.
qdir = root / "data" / "quarantine"
if qdir.exists():
    for p in qdir.glob("*.json"):
        pairs.append((p, dst / "data" / "quarantine" / p.name))
pairs.append((root / "data" / "progress.json", dst / "data" / "progress.json"))
# 미니PC 배치 실행 가이드도 스크립트와 함께 동기화
for doc in ("MINIPC_BATCH_RUN.md",):
    p = root / doc
    if p.exists():
        pairs.append((p, dst / doc))
for s, d in pairs:
    d.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(s, d)
print(f"[publish] scripts·data -> deploy-src 동기화 완료 ({len(pairs)} files)")
PY

cd "$SRC" || exit 1
git config user.name "$GIT_ID_NAME"; git config user.email "$GIT_ID_EMAIL"
git add -A
if git diff --cached --quiet; then
  echo "[publish] automation: 변경 없음"
else
  AMSG="data: 갱신 $(date '+%Y-%m-%d %H:%M KST')"
  [ -n "$ARTICLE" ] && AMSG="data: add $ARTICLE ($(date '+%Y-%m-%d'))"
  git commit -q -m "$AMSG" && { git push -q origin automation && echo "[publish] automation: push 완료" || echo "[publish] WARN: automation push 실패(배포와 무관)"; }
fi

# ---------- 3) 라이브 확인 ----------
python3 - "$LIVE_URL" "$ROOT/site/data/index.json" "$ARTICLE" <<'PY'
import json, sys, time, urllib.request
url, local_index, article = sys.argv[1], sys.argv[2], sys.argv[3]
local = json.load(open(local_index, encoding="utf-8"))
want_ts = local.get("generated_at_kst")
def fetch(path):
    req = urllib.request.Request(f"{url}{path}?cb={int(time.time()*1000)}",
                                 headers={"User-Agent": "jkom-archive-publish/1.0", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status, r.read()
for attempt in range(20):  # 20 × 15s = 최대 5분
    try:
        st, body = fetch("data/index.json")
        idx = json.loads(body.decode("utf-8"))
        ids = {a["id"] for a in idx.get("articles", [])}
        live_ts = idx.get("generated_at_kst")
        ok = st == 200 and (article == "" and live_ts == want_ts or live_ts == want_ts and (not article or article in ids))
        if ok:
            pr = idx.get("progress", {})
            print(f"[publish] LIVE OK — {url} (generated_at_kst={live_ts}, 편수={len(ids)}, stats={pr})")
            sys.exit(0)
        state = "index 대기" if live_ts != want_ts else f"{article} 대기"
        print(f"[publish] 라이브 반영 대기 {attempt+1}/20 — {state} (live={live_ts}, want={want_ts})")
    except Exception as e:  # noqa: BLE001
        print(f"[publish] 라이브 확인 시도 {attempt+1}/20 실패: {e}")
    time.sleep(15)
print(f"[publish] PENDING — push 는 완료됐지만 5분 안에 라이브({want_ts}) 반영이 확인되지 않음")
sys.exit(2)
PY
rc=$?
exit $rc
