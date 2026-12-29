#!/usr/bin/env python3
"""JKOM 구논문 아카이브 — 무토큰 고속 순차 배치 러너 + 자동 안전장치 3종.

피클(스파크) 크레딧을 쓰지 않고 미니PC/백그라운드에서 논문을 1편씩
`process_one.py` 단계별 파이프라인(parse → restore → translate → scripts → tts → archive)으로
처리한다. 10편마다 묶어서 `build_site.py` + `publish_site.sh` 로 공개 배포한다.

자동 안전장치 3종
  1) 레이아웃 지문 감지 (`layout_signature`)
     - 페이지별 (세로/가로)·띠(단) 수(1/2/3/4+)·읽기방향(rtl/ltr)을 한 토큰으로 요약
       (예: `v3_rtl` = 세로 3띠 우→좌, `h2_ltr` = 가로 2띠 좌→우).
     - 논문의 대표 지문 = 페이지 토큰들의 최빈값(동률이면 첫 페이지).
     - 직전 정상 처리 논문의 지문과 달라지면 `logs/layout_shifts.jsonl` 에
       {article_id, year, vol, no, prev_sig, new_sig, ts} 를 자동 기록하고
       `logs/batch_status.json` 의 `layout_shifts_count` 를 올린다.
  2) 품질 게이트 격리 (`needs_check`) — 아카이브 공개 직전 판정
     - 페이지당 복원 글자 수(공백 제외, 추정) >= 250  (예외: 1쪽 단신 120, 1쪽 권두언·공지 60)
     - 결손 띠 복구 후에도 빈 페이지(복원 글자 < 40) 비율 <= 0.2
     - 대체문자(\\ufffd 등) 비율 <= 0.02  (restored_original + modern_translation 기준)
     - 오디오 2종(narration, dialogue) 모두 존재 · 디코드 오류 0 · 길이 >= 20초 · 파일 존재
     - review_candidates > 80 이면 경고 태그(격리는 하지 않음)
     - 불합격(needs_check) 논문은 `data/quarantine/{id}.json` 에 격리하고
       progress.json status 를 `needs_check` 로 바꾼다. `build_site.py` 는 이런 논문을
       공개 목록(site/data/index.json)에 넣지 않는다. 다음 논문은 계속 진행한다.
     - 기존 텍스트 전용 시범 연결분(text_only: 133·230)은 오디오 심사를 면제한다.
  3) 10편 묶음 배포 + 일일 요약(09:00·21:00 예약 작업이 `logs/batch_status.json` 만 읽음)

실행 예
  python3 scripts/batch_runner.py --dry-run --limit 3
  nohup python3 -u scripts/batch_runner.py --publish-every 10 --sleep-sec 2.5 \
      > logs/batch_nohup.log 2>&1 &
  python3 scripts/batch_runner.py --year 1963 --limit 5 --no-publish

종료코드: 0 정상 완료/드라이런 · 1 치명적 오류 · 2 이미 실행 중(락) · 3 가드 차단(유료 호출 0)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
SCRIPTS_DIR = Path(__file__).resolve().parent
BASE = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

# --------------------------------------------------------------------------- #
# 안전장치 기준값 (문서화용 상수 — 테스트가 직접 참조)
# --------------------------------------------------------------------------- #
EXPECTED_ALLOWED_MODELS = {"document-parse", "solar-pro4"}
MIN_PAGE_CHARS = 250              # 일반 다쪽 논문: 페이지당 복원 글자 수(공백 제외)
MIN_PAGE_CHARS_SINGLE = 120       # 예외 1: 1쪽 단신(단일 페이지 논문)
MIN_PAGE_CHARS_NOTICE = 60        # 예외 2: 1쪽 권두언·공지(kind=notice)
EMPTY_PAGE_CHARS = 40             # 복원 글자 추정치가 이 값 미만이면 '빈 페이지'
MAX_EMPTY_PAGE_RATIO = 0.2        # 빈 페이지 비율 상한
MAX_REPLACEMENT_RATIO = 0.02      # 대체문자 비율 상한
MIN_AUDIO_SEC = 20.0              # 오디오 2종 최소 길이(초)
REVIEW_CANDIDATES_WARN = 80       # 검수 유의점 과다 경고 기준(격리 아님)
PHASES = ["parse", "restore", "translate", "scripts", "tts", "archive"]
PHASE_TIMEOUT_SEC = 1800          # 단계(subprocess)당 타임아웃
BUILD_TIMEOUT_SEC = 180
PUBLISH_TIMEOUT_SEC = 420         # publish_site.sh 최대 5분 폴링 + 여유

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_LOCKED = 2
EXIT_GUARD_BLOCKED = 3

_PAGE_MARK_RE = re.compile(r"^\s*===\s*page\s+(\d+)\s*===\s*$")
_STRUCT_LINE_RE = re.compile(r"^\s*\[(HEADER|FOOTER)\]")


# --------------------------------------------------------------------------- #
# 공통 유틸
# --------------------------------------------------------------------------- #
def now_kst() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


def load_json(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save_json(path: Path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def append_jsonl(path: Path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")


def default_paths() -> dict:
    base = BASE
    data = base / "data"
    return {
        "base": base,
        "scripts": SCRIPTS_DIR,
        "data": data,
        "articles": data / "articles",
        "audio": data / "audio",
        "quarantine": data / "quarantine",
        "progress": data / "progress.json",
        "working": base / "working",
        "logs": base / "logs",
        "lock": base / "working" / ".batch.lock",
        "stop": base / "working" / ".batch.stop",
        "status": base / "logs" / "batch_status.json",
        "state": base / "logs" / "batch_state.json",
        "shifts": base / "logs" / "layout_shifts.jsonl",
        "failures": base / "logs" / "batch_failures.jsonl",
        "site": base / "site",
    }


# --------------------------------------------------------------------------- #
# 1) 레이아웃 지문 (layout_signature)
# --------------------------------------------------------------------------- #
def _band_bucket(n) -> str:
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = 0
    if n <= 1:
        return "1"
    if n == 2:
        return "2"
    if n == 3:
        return "3"
    return "4+"


def page_layout_token(script: str | None, band_count, reading_direction: str | None = None) -> str:
    """페이지 1장 → 지문 토큰. 예: vertical/3 → `v3_rtl`, horizontal/2 → `h2_ltr`."""
    s = (script or "").strip().lower()
    if s == "vertical":
        o, d = "v", "rtl"
    elif s == "horizontal":
        o, d = "h", "ltr"
    else:
        o, d = "u", "?"
    rd = (reading_direction or "").strip().lower()
    if rd in ("right-to-left", "rtl"):
        d = "rtl"
    elif rd in ("left-to-right", "ltr"):
        d = "ltr"
    return f"{o}{_band_bucket(band_count)}_{d}"


def layout_signature_from_pages(pages: list[dict]) -> dict:
    """정규화된 페이지 목록([{script, band_count, reading_direction}]) → 논문 대표 지문.

    대표 지문 = 페이지 토큰의 최빈값(동률이면 먼저 나온 페이지 토큰).
    """
    tokens = [page_layout_token(p.get("script"), p.get("band_count"), p.get("reading_direction"))
              for p in pages]
    if not tokens:
        return {"signature": "unknown", "detail": "", "tokens": [], "page_count": 0}
    counts: dict[str, int] = {}
    order: list[str] = []
    for t in tokens:
        if t not in counts:
            counts[t] = 0
            order.append(t)
        counts[t] += 1
    best = max(order, key=lambda t: (counts[t], -order.index(t)))
    return {"signature": best, "detail": "/".join(tokens), "tokens": tokens, "page_count": len(tokens)}


def layout_signature_from_layout_analysis(layout_result: dict) -> dict:
    """layout.py `analyze_parse()` 출력(layout_analysis.json) → 지문."""
    pages = []
    for pg in layout_result.get("pages", []) or []:
        orient = pg.get("orientation") or {}
        script = orient.get("script")
        direction = "right-to-left" if script == "vertical" else (
            "left-to-right" if script == "horizontal" else None)
        pages.append({"script": script, "band_count": pg.get("band_count"),
                      "reading_direction": direction})
    return layout_signature_from_pages(pages)


def layout_signature_from_archive(archive: dict) -> dict:
    """아카이브 JSON(data/articles/{id}.json)의 pages[].layout → 지문."""
    pages = []
    for pg in archive.get("pages", []) or []:
        lay = pg.get("layout") or {}
        pages.append({"script": lay.get("script"), "band_count": lay.get("band_count"),
                      "reading_direction": lay.get("reading_direction")})
    return layout_signature_from_pages(pages)


def register_layout_signature(state: dict, shifts_path: Path, article_id: str, year: int,
                              vol: int, no: int, sig: str, detail: str | None = None,
                              title: str | None = None) -> tuple[bool, dict | None]:
    """직전 정상 처리 논문 지문과 비교 → 다르면 layout_shifts.jsonl 기록 + 누적 건수 증가.

    지문은 처리 완료된 논문마다 갱신한다(같은 새 형식이 이어질 때 전환을 매번 중복 기록하지 않음).
    반환: (shifted, record|None)
    """
    prev = state.get("last_layout_signature")
    shifted = bool(prev) and prev != sig
    rec = None
    if shifted:
        rec = {
            "article_id": article_id,
            "year": int(year),
            "vol": int(vol),
            "no": int(no),
            "prev_sig": prev,
            "new_sig": sig,
            "ts": now_kst(),
        }
        if detail:
            rec["detail"] = detail
        if title:
            rec["title"] = title
        append_jsonl(shifts_path, rec)
        state["layout_shifts_count"] = int(state.get("layout_shifts_count", 0)) + 1
    state["last_layout_signature"] = sig
    state["last_article_id"] = article_id
    if detail:
        state["last_layout_detail"] = detail
    return shifted, rec


# --------------------------------------------------------------------------- #
# 2) 품질 게이트 (PASS / needs_check)
# --------------------------------------------------------------------------- #
def _nonspace_len(s: str | None) -> int:
    return len("".join((s or "").split()))


def _bad_char_count(text: str | None) -> int:
    """대체문자(\\ufffd, \\ufffc) + 제어문자(줄바꿈·탭 제외) 개수."""
    n = 0
    for ch in (text or ""):
        o = ord(ch)
        if ch == "\ufffd" or ch == "\ufffc":
            n += 1
        elif (o < 32 and ch not in "\n\r\t") or (0x7F <= o <= 0x9F):
            n += 1
    return n


def per_page_text_chars(archive: dict) -> dict[int, int]:
    """ocr_reading_order 의 `=== page N ===` 구획별 글자 수(공백 제외, HEADER/FOOTER 줄 제외)."""
    texts = archive.get("texts") or {}
    ocr = texts.get("ocr_reading_order") or ""
    page_chars: dict[int, int] = {}
    cur: int | None = None
    buf: list[str] = []

    def flush():
        if cur is not None:
            page_chars[cur] = _nonspace_len("\n".join(buf))

    for ln in ocr.splitlines():
        m = _PAGE_MARK_RE.match(ln)
        if m:
            flush()
            cur = int(m.group(1))
            buf = []
            continue
        if _STRUCT_LINE_RE.match(ln):
            continue
        if cur is None:
            continue
        buf.append(ln)
    flush()
    if not page_chars:
        n_pages = len(archive.get("pages") or []) or 1
        share = _nonspace_len(ocr) // n_pages
        page_chars = {i + 1: share for i in range(n_pages)}
    return page_chars


def _page_ids(archive: dict) -> list[int]:
    ids = [int(p.get("page")) for p in (archive.get("pages") or []) if p.get("page") is not None]
    if ids:
        return ids
    return sorted(per_page_text_chars(archive).keys()) or [1]


def estimate_restored_page_chars(archive: dict) -> tuple[dict[int, int], dict[int, int]]:
    """페이지별 복원 글자 수 추정치(공백 제외)와 OCR 글자 수.

    `restored_original` 은 페이지 표시가 없으므로(clean_page_markers 제거),
    페이지별 OCR 글자 수 비율로 나눠 배분한다. OCR 이 통째로 비어 있는 페이지는 0 이 되고,
    그대로 빈 페이지·페이지당 최소 글자 기준에 걸린다.
    """
    ocr_chars = per_page_text_chars(archive)
    restored_total = _nonspace_len((archive.get("texts") or {}).get("restored_original") or "")
    total_ocr = sum(ocr_chars.values())
    est: dict[int, int] = {}
    for pid in _page_ids(archive):
        oc = int(ocr_chars.get(pid, 0) or 0)
        if total_ocr > 0:
            est[pid] = int(round(restored_total * oc / total_ocr))
        else:
            est[pid] = 0
    return est, ocr_chars


def evaluate_quality(archive: dict, *, article_id: str | None = None,
                     progress_entry: dict | None = None,
                     audio_dir: Path | str | None = None) -> dict:
    """아카이브 1편 → 품질 게이트 판정 report (verdict: PASS | needs_check)."""
    article = archive.get("article") or {}
    aid = article_id or article.get("id") or "unknown"
    pages_meta = archive.get("pages") or []
    n_pages = len(pages_meta) or 1
    kind = (article.get("kind") or (progress_entry or {}).get("kind") or "article")
    status = (progress_entry or {}).get("status") or archive.get("status") or ""
    reasons: list[str] = []
    warnings: list[str] = []

    # ---- 페이지당 복원 글자 수 (예외 기준 포함) -------------------------------
    est_chars, ocr_chars = estimate_restored_page_chars(archive)
    exception_applied = None
    if n_pages == 1 and kind == "notice":
        min_page_chars = MIN_PAGE_CHARS_NOTICE
        exception_applied = f"notice_single_page>={MIN_PAGE_CHARS_NOTICE}"
    elif n_pages == 1:
        min_page_chars = MIN_PAGE_CHARS_SINGLE
        exception_applied = f"single_page>={MIN_PAGE_CHARS_SINGLE}"
    else:
        min_page_chars = MIN_PAGE_CHARS
    below = {pid: ch for pid, ch in est_chars.items() if ch < min_page_chars}
    if below:
        detail = ", ".join(f"p{pid}={ch}" for pid, ch in below.items())
        reasons.append(f"page_chars_below_min: {detail} < {min_page_chars}")

    # ---- 빈 페이지 비율 -------------------------------------------------------
    empty_pages = sorted(pid for pid, ch in est_chars.items() if ch < EMPTY_PAGE_CHARS)
    empty_ratio = round(len(empty_pages) / max(1, n_pages), 4)
    if empty_ratio > MAX_EMPTY_PAGE_RATIO:
        reasons.append(f"empty_page_ratio_high: {empty_ratio:.2f} > {MAX_EMPTY_PAGE_RATIO} "
                       f"(empty_pages={empty_pages})")

    # ---- 대체문자 비율 --------------------------------------------------------
    texts = archive.get("texts") or {}
    combined = (texts.get("restored_original") or "") + "\n" + (texts.get("modern_translation") or "")
    total_chars = _nonspace_len(combined)
    bad_chars = _bad_char_count(combined)
    rep_ratio = (bad_chars / total_chars) if total_chars else 1.0
    if rep_ratio > MAX_REPLACEMENT_RATIO:
        reasons.append(f"replacement_char_ratio_high: {rep_ratio:.4f} > {MAX_REPLACEMENT_RATIO} "
                       f"(bad={bad_chars}, total={total_chars})")

    # ---- 오디오 2종 -----------------------------------------------------------
    audio_block = archive.get("audio") or {}
    is_text_only = (status == "text_only")
    audio_metrics: dict = {}
    if is_text_only:
        warnings.append("legacy_text_only_audio_exempt")
    else:
        for key in ("narration", "dialogue"):
            a = audio_block.get(key)
            if not isinstance(a, dict):
                reasons.append(f"audio_missing:{key}")
                audio_metrics[key] = None
                continue
            dur = a.get("duration_sec")
            dec = a.get("decode_errors")
            audio_metrics[key] = {
                "duration_sec": dur, "decode_errors": dec,
                "checks_passed": a.get("checks_passed"), "bytes": a.get("bytes"),
            }
            try:
                dur_ok = dur is not None and float(dur) >= MIN_AUDIO_SEC
            except (TypeError, ValueError):
                dur_ok = False
            if not dur_ok:
                reasons.append(f"audio_too_short:{key} ({dur}s < {MIN_AUDIO_SEC}s)")
            try:
                dec_ok = dec is not None and int(dec) == 0
            except (TypeError, ValueError):
                dec_ok = False
            if not dec_ok:
                reasons.append(f"audio_decode_errors:{key} (decode_errors={dec})")
            if a.get("checks_passed") is False:
                reasons.append(f"audio_checks_failed:{key}")
            if audio_dir is not None:
                fp = Path(audio_dir) / f"{aid}_{key}.mp3"
                if not fp.exists() or fp.stat().st_size == 0:
                    reasons.append(f"audio_file_missing:{key} ({fp.name})")

    # ---- review_candidates 경고 태그 -----------------------------------------
    rc = archive.get("review_candidates") or []
    if len(rc) > REVIEW_CANDIDATES_WARN:
        warnings.append(f"review_candidates_high: {len(rc)} > {REVIEW_CANDIDATES_WARN}")

    report = {
        "schema": "jkom-quality-gate/v1",
        "article_id": aid,
        "verdict": "needs_check" if reasons else "PASS",
        "reasons": reasons,
        "warnings": warnings,
        "metrics": {
            "page_count": n_pages,
            "page_chars": {str(k): v for k, v in sorted(est_chars.items())},
            "ocr_page_chars": {str(k): v for k, v in sorted(ocr_chars.items())},
            "min_page_chars": min(est_chars.values()) if est_chars else 0,
            "page_chars_threshold": min_page_chars,
            "exception_applied": exception_applied,
            "empty_pages": empty_pages,
            "empty_page_ratio": empty_ratio,
            "replacement_chars": bad_chars,
            "replacement_ratio": round(rep_ratio, 6),
            "review_candidates": len(rc),
            "audio": audio_metrics,
            "audio_exempt_text_only": is_text_only,
        },
        "thresholds": {
            "min_page_chars": MIN_PAGE_CHARS,
            "min_page_chars_single": MIN_PAGE_CHARS_SINGLE,
            "min_page_chars_notice": MIN_PAGE_CHARS_NOTICE,
            "empty_page_chars": EMPTY_PAGE_CHARS,
            "max_empty_page_ratio": MAX_EMPTY_PAGE_RATIO,
            "max_replacement_ratio": MAX_REPLACEMENT_RATIO,
            "min_audio_sec": MIN_AUDIO_SEC,
            "review_candidates_warn": REVIEW_CANDIDATES_WARN,
        },
        "checked_at_kst": now_kst(),
    }
    return report


def attach_quality_to_archive(archive_path: Path, report: dict, quarantine: dict | None = None) -> None:
    """data/articles/{id}.json 에 quality_gate(및 quarantine) 블록 기록."""
    archive_path = Path(archive_path)
    arch = load_json(archive_path)
    arch["quality_gate"] = {
        "verdict": report["verdict"],
        "reasons": report["reasons"],
        "warnings": report["warnings"],
        "metrics": report["metrics"],
        "checked_at_kst": report["checked_at_kst"],
    }
    if quarantine is not None:
        arch["quarantine"] = {
            "verdict": "needs_check",
            "reasons": report["reasons"],
            "quarantined_at_kst": quarantine.get("quarantined_at_kst"),
            "quarantine_file": f"data/quarantine/{report['article_id']}.json",
        }
    save_json(archive_path, arch)


def set_progress_status(progress_path: Path, article_id: str, status: str,
                        extra: dict | None = None) -> dict:
    """progress.json 의 논문 status 갱신 + 통계 재계산."""
    progress_path = Path(progress_path)
    prog = load_json(progress_path)
    for a in prog.get("articles", []):
        if a.get("id") == article_id:
            a["status"] = status
            a["updated_at_kst"] = now_kst()
            if extra:
                a.update(extra)
            break
    try:
        import process_one as po  # 지연 import (테스트 환경에서도 의존성 최소화)
        po.recompute_progress(prog)
    except Exception:  # noqa: BLE001
        prog["updated_at_kst"] = now_kst()
    save_json(progress_path, prog)
    return prog


def quarantine_article(aid: str, report: dict, archive: dict, paths: dict, *,
                       title: str | None = None, year=None, vol=None, no=None,
                       layout_sig: str | None = None) -> dict:
    """needs_check 논문을 data/quarantine/{id}.json 으로 격리하고 progress status 도 바꾼다."""
    qdir = Path(paths["quarantine"])
    qdir.mkdir(parents=True, exist_ok=True)
    art = archive.get("article") or {}
    rec = {
        "schema": "jkom-quarantine/v1",
        "article_id": aid,
        "verdict": "needs_check",
        "reasons": report["reasons"],
        "warnings": report["warnings"],
        "metrics": report["metrics"],
        "title": art.get("title", title or ""),
        "authors": art.get("authors", ""),
        "year": art.get("year", year),
        "volume": art.get("volume", vol),
        "issue": art.get("issue", no),
        "number": art.get("number"),
        "layout_signature": layout_sig,
        "archive_json": f"data/articles/{aid}.json",
        "audio_files": [f"data/audio/{aid}_narration.mp3", f"data/audio/{aid}_dialogue.mp3"],
        "quarantined_at_kst": now_kst(),
        "review_steps": [
            f"1) data/quarantine/{aid}.json 의 reasons·metrics 확인",
            f"2) 원본 대조: working/{aid}/layout_analysis.json · solar_restore.json · OCR 원문",
            "3) 수정·재처리: python3 scripts/process_one.py --year Y --vol V --no N --article A --force",
            "4) 승격(공개): data/quarantine/{id}.json 삭제 + progress.json status 를 done 으로"
            " 되돌린 뒤 python3 scripts/build_site.py && bash scripts/publish_site.sh",
        ],
    }
    save_json(qdir / f"{aid}.json", rec)
    quarantine = {"verdict": "needs_check", "reasons": report["reasons"],
                  "quarantined_at_kst": rec["quarantined_at_kst"]}
    attach_quality_to_archive(Path(paths["articles"]) / f"{aid}.json", report, quarantine=quarantine)
    set_progress_status(paths["progress"], aid, "needs_check", {
        "quarantined_at_kst": rec["quarantined_at_kst"],
        "quarantine_reasons": report["reasons"],
        "quarantine_warnings": report["warnings"],
        "quality_verdict": "needs_check",
    })
    return rec


# --------------------------------------------------------------------------- #
# 가드 · 락
# --------------------------------------------------------------------------- #
class GuardBlocked(RuntimeError):
    """무료기간 종료 · API 키 부재 · 모델 화이트리스트 변조 — 유료·무료 호출 0건으로 종료."""


def check_guard() -> dict:
    """upstage_guard.assert_free_period() (<= 2027-03-31 KST) + get_api_key() + 화이트리스트 확인."""
    import upstage_guard as g
    try:
        models = set(getattr(g, "ALLOWED_MODELS", set()))
        if models != EXPECTED_ALLOWED_MODELS:
            raise GuardBlocked(
                f"model_whitelist_changed: {sorted(models)} != {sorted(EXPECTED_ALLOWED_MODELS)}")
        for m in ("document-parse", "solar-pro4"):
            g.assert_model(m)
        now = g.assert_free_period()
    except GuardBlocked:
        raise
    except Exception as exc:  # noqa: BLE001
        raise GuardBlocked(str(exc)) from exc
    try:
        g.get_api_key()
    except Exception as exc:  # noqa: BLE001
        raise GuardBlocked(f"UPSTAGE_API_KEY unavailable: {exc}") from exc
    return {
        "ok": True,
        "now_kst": now.isoformat(),
        "free_period_until": str(getattr(g, "FREE_PERIOD_END", "")),
        "models": sorted(models),
        "api_key_set": True,
    }


def read_lock(lock_path: Path) -> dict | None:
    try:
        return json.loads(Path(lock_path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:  # noqa: BLE001
        return False


def acquire_lock(lock_path: Path, pid: int | None = None) -> bool:
    """단일 실행 락. 이미 살아 있는 프로세스가 잡고 있으면 False. 죽은 PID 의 잔재 락은 회수."""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid() if pid is None else int(pid)
    for _ in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"pid": pid, "started_at_kst": now_kst()}, fh, ensure_ascii=False)
            return True
        except FileExistsError:
            info = read_lock(lock_path) or {}
            other = info.get("pid")
            if other is not None and _pid_alive(other):
                return False
            # 죽은 프로세스의 낡은 락 → 회수 후 재시도
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass
    return False


def release_lock(lock_path: Path, pid: int | None = None) -> None:
    lock_path = Path(lock_path)
    pid = os.getpid() if pid is None else int(pid)
    info = read_lock(lock_path)
    if info and int(info.get("pid", -1)) == pid:
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass


# --------------------------------------------------------------------------- #
# 대상 선정
# --------------------------------------------------------------------------- #
def pick_next_targets(progress: dict, limit: int = 0, year: int | None = None) -> list[dict]:
    """연도·권·호·게재번호 순으로 아직 처리되지 않은 학술 논문(article)을 최대 limit 편 고른다.

    - progress.json 에 이미 있는 논문(완료·text_only·needs_check·in_progress 포함)은 건너뛴다.
    - notice(공지·권두언·인사 등)는 건너뛴다.
    - 네트워크 호출 없음(캐시·후보 목록만 사용).
    """
    import process_one as po
    skip = {a["id"] for a in progress.get("articles", [])}
    targets: list[dict] = []
    for iss in progress.get("issues", []):
        if year is not None and int(iss["year"]) != int(year):
            continue
        try:
            arts = po.ensure_issue_articles(int(iss["year"]), int(iss["volume"]), int(iss["issue"]),
                                            iss.get("month", ""), allow_fetch=False)
        except Exception:  # noqa: BLE001
            continue
        for a in arts:
            number = str(a["number"])
            aid = f"{iss['year']}_{iss['volume']}_{iss['issue']}_{number}"
            if aid in skip:
                continue
            kind = a.get("kind") or po.classify_kind(a.get("title", ""), a.get("authors", ""))
            if kind == "notice":
                continue
            targets.append({
                "id": aid, "year": int(iss["year"]), "vol": int(iss["volume"]),
                "no": int(iss["issue"]), "number": number,
                "title": a.get("title", ""), "authors": a.get("authors", ""), "kind": kind,
            })
            skip.add(aid)
            if limit and len(targets) >= limit:
                return targets
    return targets


# --------------------------------------------------------------------------- #
# 상태 · 요약 파일 (logs/batch_status.json)
# --------------------------------------------------------------------------- #
def _seed_last_signature(paths: dict, progress: dict) -> dict:
    """첫 실행 시 직전 정상 처리(done) 논문의 지문을 아카이브에서 찾아 시드한다."""
    done = [a for a in progress.get("articles", []) if a.get("status") == "done"]
    done.sort(key=lambda a: a.get("updated_at_kst", ""), reverse=True)
    for a in done:
        p = Path(paths["articles"]) / f"{a['id']}.json"
        if not p.exists():
            continue
        try:
            sig = layout_signature_from_archive(load_json(p))
        except Exception:  # noqa: BLE001
            continue
        if sig.get("signature") and sig["signature"] != "unknown":
            return {"last_layout_signature": sig["signature"],
                    "last_layout_detail": sig.get("detail"),
                    "last_article_id": a["id"]}
    return {}


def load_state(paths: dict, progress: dict) -> dict:
    sp = Path(paths["state"])
    if sp.exists():
        state = load_json(sp)
    else:
        state = {
            "schema": "jkom-batch-state/v1",
            "created_at_kst": now_kst(),
            "updated_at_kst": now_kst(),
            "last_layout_signature": None,
            "last_layout_detail": None,
            "last_article_id": None,
            "layout_shifts_count": 0,
            "last_publish_at_kst": None,
            "pending_since_publish": 0,
            "published_batches_count": 0,
            "done": {},
            "quarantined": {},
            "failed": {},
            "publish_history": [],
            "last_run": None,
            "stopped_reason": None,
        }
        state.update(_seed_last_signature(paths, progress))
    for k, v in (("done", {}), ("quarantined", {}), ("failed", {}), ("publish_history", [])):
        state.setdefault(k, v)
    return state


def reconcile_failed_with_progress(state: dict, progress: dict) -> list[str]:
    """수동 재처리 등으로 progress 가 done/text_only/needs_check 가 된 논문은 failed 집계에서 뺀다."""
    status = {a.get("id"): a.get("status") for a in progress.get("articles", [])}
    recovered = []
    for aid in list(state.get("failed", {}).keys()):
        if status.get(aid) in ("done", "text_only", "needs_check"):
            state["failed"].pop(aid, None)
            recovered.append(aid)
    return recovered


def build_status_doc(state: dict, progress: dict | None = None) -> dict:
    """피클 일일 점검이 이 JSON 하나만 읽고 바로 보고할 수 있는 요약 문서."""
    quarantined = []
    for aid, q in state.get("quarantined", {}).items():
        quarantined.append({
            "article_id": aid, "title": q.get("title", ""), "year": q.get("year"),
            "volume": q.get("volume"), "issue": q.get("issue"), "number": q.get("number"),
            "reasons": q.get("reasons", []), "warnings": q.get("warnings", []),
            "quarantined_at_kst": q.get("quarantined_at_kst"),
        })
    failed = []
    for aid, f in state.get("failed", {}).items():
        failed.append({
            "article_id": aid, "title": f.get("title", ""), "phase": f.get("phase"),
            "returncode": f.get("returncode"), "ts": f.get("ts"),
            "log": f.get("log"),
        })
    done_recent = sorted(state.get("done", {}).values(),
                         key=lambda d: d.get("processed_at_kst", ""), reverse=True)[:10]
    doc = {
        "schema": "jkom-batch-status/v1",
        "updated_at_kst": now_kst(),
        # ---- 일일 점검 필수 필드 ----
        "total_done": len(state.get("done", {})),
        "total_quarantined": len(state.get("quarantined", {})),
        "total_failed": len(state.get("failed", {})),
        "layout_shifts_count": int(state.get("layout_shifts_count", 0)),
        "last_article_id": state.get("last_article_id"),
        "last_layout_signature": state.get("last_layout_signature"),
        "last_publish_at_kst": state.get("last_publish_at_kst"),
        "stopped_reason": state.get("stopped_reason"),
        # ---- 보조 정보 ----
        "pending_since_publish": state.get("pending_since_publish", 0),
        "published_batches_count": state.get("published_batches_count", 0),
        "last_publish_result": (state.get("publish_history") or [None])[-1],
        "last_layout_detail": state.get("last_layout_detail"),
        "archive_stats": (progress or {}).get("stats", {}),
        "quarantined": quarantined,
        "failed": failed,
        "layout_shifts": [
            {k: r.get(k) for k in ("article_id", "year", "vol", "no", "prev_sig", "new_sig", "ts")}
            for r in (state.get("layout_shifts_recent") or [])[-10:]
        ],
        "done_recent": done_recent,
        "last_run": state.get("last_run"),
    }
    return doc


def write_status(paths: dict, state: dict, progress: dict | None = None) -> dict:
    state["updated_at_kst"] = now_kst()
    save_json(paths["state"], state)
    doc = build_status_doc(state, progress)
    save_json(paths["status"], doc)
    return doc


def _refresh_shifts_recent(state: dict, paths: dict, max_items: int = 10) -> None:
    """layout_shifts.jsonl 마지막 max_items 줄을 상태 문서용으로 읽는다."""
    p = Path(paths["shifts"])
    if not p.exists():
        state["layout_shifts_recent"] = []
        return
    lines = [ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    recent = []
    for ln in lines[-max_items:]:
        try:
            recent.append(json.loads(ln))
        except Exception:  # noqa: BLE001
            continue
    state["layout_shifts_recent"] = recent


# --------------------------------------------------------------------------- #
# 1편 처리 (process_one.py 단계별 재사용 + 1회 재시도)
# --------------------------------------------------------------------------- #
def _run_phase(paths: dict, t: dict, phase: str, timeout: int, log) -> int:
    cmd = [sys.executable, str(Path(paths["scripts"]) / "process_one.py"),
           "--year", str(t["year"]), "--vol", str(t["vol"]), "--no", str(t["no"]),
           "--article", str(t["number"]), "--up-to", phase, "--no-build"]
    t0 = time.time()
    try:
        r = subprocess.run(cmd, cwd=str(paths["base"]), capture_output=True, text=True,
                           timeout=timeout)
        rc, out = r.returncode, (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired as exc:
        rc = 124
        o = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        e = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        out = o + e + f"\n[TIMEOUT after {timeout}s]"
    elapsed = time.time() - t0
    outpath = Path(paths["logs"]) / f"batch_phase_{t['id']}_{phase}.log"
    outpath.parent.mkdir(parents=True, exist_ok=True)
    outpath.write_text(f"$ {' '.join(cmd)}\n[exit={rc}] elapsed={elapsed:.1f}s\n{out}",
                       encoding="utf-8")
    log(f"    · {t['id']} {phase}: exit={rc} ({elapsed:.0f}s)")
    return rc


def process_target(paths: dict, t: dict, log, timeout: int = PHASE_TIMEOUT_SEC) -> tuple[bool, str | None, int]:
    """parse → restore → translate → scripts → tts → archive 순서로 subprocess 실행.

    실패한 단계는 같은 단계를 최대 1회 재시도(이미 끝난 단계의 중간 산출물은 process_one 이 재사용).
    반환: (ok, failed_phase, returncode)
    """
    for phase in PHASES:
        rc = _run_phase(paths, t, phase, timeout, log)
        if rc == 0:
            continue
        log(f"  ⚠️ {t['id']} {phase} 실패(exit={rc}) → 같은 단계 1회 재시도")
        rc2 = _run_phase(paths, t, phase, timeout, log)
        if rc2 != 0:
            return False, phase, rc2
    return True, None, 0


def record_failure(paths: dict, state: dict, t: dict, phase: str, rc: int) -> dict:
    proc_log = Path(paths["logs"]) / f"process_{t['id']}.log"
    tail = []
    if proc_log.exists():
        tail = proc_log.read_text(encoding="utf-8", errors="ignore").splitlines()[-15:]
    rec = {
        "ts": now_kst(),
        "article_id": t["id"],
        "year": t["year"], "vol": t["vol"], "no": t["no"], "number": t["number"],
        "title": t.get("title", ""),
        "phase": phase,
        "attempts": 2,
        "status": "failed_retry",
        "returncode": rc,
        "log": f"logs/process_{t['id']}.log",
        "log_tail": tail,
    }
    append_jsonl(Path(paths["failures"]), rec)
    state.setdefault("failed", {})[t["id"]] = rec
    # progress 에는 이미 in_progress 로 남아 있다 → 다음 배치 대상에서 제외되고, 수동 재처리 대상이 된다.
    try:
        prog = load_json(paths["progress"])
        if any(a.get("id") == t["id"] for a in prog.get("articles", [])):
            set_progress_status(paths["progress"], t["id"], "in_progress", {
                "batch_failure": {"phase": phase, "returncode": rc, "ts": rec["ts"],
                                  "attempts": 2, "status": "failed_retry"},
            })
    except Exception:  # noqa: BLE001
        pass
    return rec


# --------------------------------------------------------------------------- #
# 묶음 빌드·배포
# --------------------------------------------------------------------------- #
def run_build_and_publish(paths: dict, log, timeout: int = PUBLISH_TIMEOUT_SEC) -> dict:
    """build_site.py → publish_site.sh (라이브 반영 확인 포함)."""
    t0 = now_kst()
    try:
        b = subprocess.run([sys.executable, str(Path(paths["scripts"]) / "build_site.py")],
                           cwd=str(paths["base"]), capture_output=True, text=True,
                           timeout=BUILD_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        return {"at_kst": t0, "ok": False, "stage": "build_site", "exit": 124,
                "state": "TIMEOUT", "tail": ""}
    if b.returncode != 0:
        return {"at_kst": t0, "ok": False, "stage": "build_site", "exit": b.returncode,
                "state": "FAILED", "tail": ((b.stdout or "") + (b.stderr or ""))[-800:]}
    try:
        p = subprocess.run(["bash", str(Path(paths["scripts"]) / "publish_site.sh")],
                           cwd=str(paths["base"]), capture_output=True, text=True,
                           timeout=timeout)
        rc = p.returncode
        tail = ((p.stdout or "") + (p.stderr or ""))[-1200:]
    except subprocess.TimeoutExpired:
        rc, tail = 124, f"[TIMEOUT after {timeout}s]"
    state_str = "LIVE_OK" if rc == 0 else ("PENDING" if rc == 2 else "FAILED")
    log(f"  🚀 묶음 배포: {state_str} (publish exit={rc})")
    return {"at_kst": t0, "ok": rc == 0, "stage": "publish_site", "exit": rc,
            "state": state_str, "tail": tail}


def _do_publish(paths: dict, state: dict, log, progress: dict) -> None:
    res = run_build_and_publish(paths, log)
    state["last_publish_at_kst"] = res["at_kst"]
    state.setdefault("publish_history", []).append({
        "at_kst": res["at_kst"], "state": res["state"], "exit": res["exit"],
        "articles_pending": state.get("pending_since_publish", 0),
    })
    state["publish_history"] = state["publish_history"][-20:]
    if res["exit"] in (0, 2):
        # push 는 완료(0=LIVE OK, 2=PAGES 반영 지연) → 묶음 카운터 초기화
        state["pending_since_publish"] = 0
        if res["exit"] == 0:
            state["published_batches_count"] = int(state.get("published_batches_count", 0)) + 1
    write_status(paths, state, progress)


# --------------------------------------------------------------------------- #
# 메인 배치
# --------------------------------------------------------------------------- #
def run_batch(args, paths: dict | None = None, log=print) -> int:
    paths = paths or default_paths()
    for key in ("logs", "working", "data", "quarantine"):
        Path(paths[key]).mkdir(parents=True, exist_ok=True)

    run_info = {
        "started_at_kst": now_kst(),
        "mode": "dry_run" if args.dry_run else "run",
        "limit": args.limit, "sleep_sec": args.sleep_sec,
        "publish_every": args.publish_every, "no_publish": bool(args.no_publish),
        "year": args.year, "targets": [], "processed": [],
    }

    # ---------- 단일 실행 락 ----------
    if not acquire_lock(paths["lock"]):
        info = read_lock(paths["lock"])
        log(f"🔒 이미 실행 중입니다 — lock={paths['lock']} info={info} → 즉시 종료")
        return EXIT_LOCKED
    log(f"🔒 락 획득: {paths['lock']} (pid={os.getpid()})")

    try:
        progress = load_json(paths["progress"])
        state = load_state(paths, progress)
        reconcile_failed_with_progress(state, progress)

        # ---------- 가드 (무료기간·키·모델 화이트리스트) ----------
        try:
            ginfo = check_guard()
            run_info["guard"] = ginfo
            log(f"🛡️ guard OK — 무료기간({ginfo['free_period_until']}) · models={ginfo['models']}")
        except GuardBlocked as exc:
            reason = f"guard_blocked: {exc}"
            log(f"🛡️ {reason} — API 호출 0건으로 안전 종료")
            state["stopped_reason"] = reason
            run_info.update({"finished_at_kst": now_kst(), "stop": reason})
            state["last_run"] = run_info
            write_status(paths, state, progress)
            return EXIT_GUARD_BLOCKED

        # ---------- 대상 선정 ----------
        targets = pick_next_targets(progress, limit=args.limit, year=args.year)
        run_info["targets"] = [t["id"] for t in targets]
        run_info["targets_planned"] = len(targets)

        if args.dry_run:
            log(f"🎯 dry-run 대상 {len(targets)}편 (API 호출 없음):")
            for i, t in enumerate(targets, 1):
                log(f"   {i}. {t['id']} 「{t['title']}」 {t['authors']}")
            reason = f"dry_run: {len(targets)} targets selected, no API calls"
            state["stopped_reason"] = reason
            run_info.update({"finished_at_kst": now_kst(), "stop": reason})
            state["last_run"] = run_info
            doc = write_status(paths, state, progress)
            log(f"💾 {paths['status']} 기록 완료 "
                f"(total_done={doc['total_done']}, quarantined={doc['total_quarantined']}, "
                f"failed={doc['total_failed']}, shifts={doc['layout_shifts_count']})")
            return EXIT_OK

        if not targets:
            reason = "no_targets_left"
            log("🎯 처리할 남은 학술 논문이 없습니다.")
            state["stopped_reason"] = reason
            run_info.update({"finished_at_kst": now_kst(), "stop": reason})
            state["last_run"] = run_info
            write_status(paths, state, progress)
            return EXIT_OK

        log(f"🎯 이번 실행 대상 {len(targets)}편 "
            f"(limit={args.limit or '무제한'}, year={args.year or '전체'}, "
            f"publish_every={args.publish_every}, no_publish={args.no_publish})")
        # 시작 시점 상태 기록(실행 중임을 일일 점검이 알 수 있게: last_run.finished_at_kst 없음)
        state["stopped_reason"] = None
        state["last_run"] = run_info
        write_status(paths, state, progress)

        stop_reason: str | None = None
        processed = 0
        stop_flag = {"signal": False}

        def _on_signal(signum, _frame):
            stop_flag["signal"] = True

        old_handlers = {}
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                old_handlers[sig] = signal.signal(sig, _on_signal)
            except Exception:  # noqa: BLE001
                pass

        try:
            for i, t in enumerate(targets):
                if args.limit and processed >= args.limit:
                    stop_reason = "limit_reached"
                    break
                if Path(paths["stop"]).exists():
                    stop_reason = "stop_file_detected"
                    break
                if stop_flag["signal"]:
                    stop_reason = "signal_received"
                    break
                # 매 편 실행 전 가드 재확인 (유료 전환·기간 만료 시 즉시 중단)
                try:
                    check_guard()
                except GuardBlocked as exc:
                    stop_reason = f"guard_blocked: {exc}"
                    log(f"🛡️ {stop_reason} — 이후 논문 처리 중단(호출 0건)")
                    break

                aid = t["id"]
                log(f"▶️ [{i + 1}/{len(targets)}] {aid} 「{t['title']}」 {t['authors']} 시작 ({now_kst()})")
                ok, phase, rc = process_target(paths, t, log)
                if not ok:
                    rec = record_failure(paths, state, t, phase, rc)
                    log(f"  ❌ {aid} 실패 — phase={phase} exit={rc} → failed_retry 기록 후 다음 편 계속")
                    processed += 1
                    run_info["processed"].append({"id": aid, "verdict": "failed_retry",
                                                  "phase": phase, "returncode": rc})
                    state["stopped_reason"] = None
                    state["last_run"] = run_info
                    write_status(paths, state, progress)
                    if args.sleep_sec > 0 and i + 1 < len(targets):
                        time.sleep(args.sleep_sec)
                    continue

                # ---- PDF 타입 확인 (pdf_type.json) ----
                _pdf_type_path = Path(paths["working"]) / aid / "pdf_type.json"
                _pdf_type = "scan"
                if _pdf_type_path.exists():
                    try:
                        _pdf_type = load_json(_pdf_type_path).get("pdf_type", "scan")
                    except Exception:  # noqa: BLE001
                        pass

                # ---- 아카이브 JSON 로드 · 레이아웃 지문 ----
                archive_path = Path(paths["articles"]) / f"{aid}.json"
                archive = load_json(archive_path)
                sig_info = layout_signature_from_archive(archive)
                shifted, srec = register_layout_signature(
                    state, paths["shifts"], aid, t["year"], t["vol"], t["no"],
                    sig_info["signature"], sig_info.get("detail"), title=t.get("title"))
                if shifted:
                    log(f"  🧭 레이아웃 지문 전환 감지: {srec['prev_sig']} → {srec['new_sig']} "
                        f"(누적 {state['layout_shifts_count']}건) — logs/layout_shifts.jsonl")

                # ---- 품질 게이트 ----
                progress = load_json(paths["progress"])
                prog_entry = next((a for a in progress.get("articles", []) if a.get("id") == aid), None)
                report = evaluate_quality(archive, article_id=aid, progress_entry=prog_entry,
                                          audio_dir=paths["audio"])

                if report["verdict"] == "needs_check":
                    qrec = quarantine_article(
                        aid, report, archive, paths, title=t.get("title"),
                        year=t["year"], vol=t["vol"], no=t["no"],
                        layout_sig=sig_info["signature"])
                    state.setdefault("quarantined", {})[aid] = {
                        "article_id": aid, "title": t.get("title", ""),
                        "year": t["year"], "volume": t["vol"], "issue": t["no"],
                        "number": t["number"], "reasons": report["reasons"],
                        "warnings": report["warnings"], "metrics": report["metrics"],
                        "layout_signature": sig_info["signature"],
                        "quarantined_at_kst": qrec["quarantined_at_kst"],
                    }
                    log(f"  🚧 needs_check 격리: {aid} — {report['reasons']}")
                    verdict = "needs_check"
                else:
                    # 통과 — progress 는 process_one 이 이미 done 으로 기록했다.
                    attach_quality_to_archive(archive_path, report)
                    if prog_entry is not None and prog_entry.get("quality_verdict") != "PASS":
                        progress = set_progress_status(paths["progress"], aid, "done",
                                                       {"quality_verdict": "PASS"})
                    state.setdefault("done", {})[aid] = {
                        "article_id": aid, "title": t.get("title", ""),
                        "year": t["year"], "volume": t["vol"], "issue": t["no"],
                        "number": t["number"], "layout_signature": sig_info["signature"],
                        "warnings": report["warnings"], "processed_at_kst": now_kst(),
                        "pdf_type": _pdf_type,
                    }
                    state["pending_since_publish"] = int(state.get("pending_since_publish", 0)) + 1
                    verdict = "PASS"
                    log(f"  ✅ PASS: {aid} (지문 {sig_info['signature']}, "
                        f"경고 {report['warnings'] or '없음'})")

                progress = load_json(paths["progress"])
                processed += 1
                run_info["processed"].append({
                    "id": aid, "verdict": verdict, "layout_signature": sig_info["signature"],
                    "reasons": report["reasons"], "warnings": report["warnings"],
                    "pdf_type": _pdf_type,
                })
                state["stopped_reason"] = None
                state["last_run"] = run_info
                _refresh_shifts_recent(state, paths)
                write_status(paths, state, progress)

                # ---- 10편 묶음 배포 ----
                if (not args.no_publish) and args.publish_every > 0 \
                        and state.get("pending_since_publish", 0) >= args.publish_every:
                    _do_publish(paths, state, log, progress)

                if args.sleep_sec > 0 and i + 1 < len(targets) and processed < (args.limit or 10 ** 9):
                    time.sleep(args.sleep_sec)
        finally:
            for sig, h in old_handlers.items():
                try:
                    signal.signal(sig, h)
                except Exception:  # noqa: BLE001
                    pass

        if stop_reason is None:
            if args.limit and processed >= args.limit:
                stop_reason = "limit_reached"
            else:
                stop_reason = "no_targets_left"

        # 남은 완료분이 있으면 마지막에 한 번 더 묶음 배포
        progress = load_json(paths["progress"])
        if (not args.no_publish) and state.get("pending_since_publish", 0) > 0:
            _do_publish(paths, state, log, progress)

        state["stopped_reason"] = stop_reason
        run_info.update({"finished_at_kst": now_kst(), "stop": stop_reason})
        state["last_run"] = run_info
        _refresh_shifts_recent(state, paths)
        doc = write_status(paths, state, progress)
        log(f"🏁 배치 종료: {stop_reason} — 이번 실행 처리 {processed}편 · "
            f"누적 완료 {doc['total_done']} · 격리 {doc['total_quarantined']} · "
            f"실패 {doc['total_failed']} · 지문 전환 {doc['layout_shifts_count']}")
        return EXIT_OK
    finally:
        release_lock(paths["lock"])


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="JKOM 구논문 무토큰 순차 배치 러너 (레이아웃 지문 감지 · 품질 게이트 격리 · 묶음 배포)")
    ap.add_argument("--limit", type=int, default=0,
                    help="이번 실행에서 시도할 최대 논문 수 (기본 0=무제한)")
    ap.add_argument("--sleep-sec", type=float, default=2.5,
                    help="논문 사이 대기(초) — jkom.org 요청 매너 간격 (기본 2.5)")
    ap.add_argument("--publish-every", type=int, default=10,
                    help="N편 완료(PASS)마다 build_site+배포 (기본 10, 0=종료 시 한 번만)")
    ap.add_argument("--no-publish", action="store_true", help="빌드·배포를 하지 않음")
    ap.add_argument("--dry-run", action="store_true",
                    help="락·가드·대상 선정·상태 파일 기록만 확인 (API 호출 없음)")
    ap.add_argument("--year", type=int, default=None, help="해당 연도 호만 대상으로 필터")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        return run_batch(args)
    except Exception as exc:  # noqa: BLE001
        print(f"💥 치명적 오류: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
