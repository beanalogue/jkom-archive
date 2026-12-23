#!/usr/bin/env python3
"""batch_runner.py 자동 안전장치 단위 테스트 (실제 유료·무료 API 호출 0건).

검증 범위
  - 레이아웃 지문(layout_signature): 토큰·최빈값·전환 감지·jsonl 기록·시드
  - 품질 게이트(PASS / needs_check): 페이지 글자 수(예외 포함)·빈 페이지 비율·대체문자 비율
    ·오디오 2종·review_candidates 경고·기존 text_only 면제
  - 격리(quarantine) 흐름 + build_site 공개 목록 제외·잔재 정리
  - 가드(무료기간·API 키·모델 화이트리스트)·락·대상 선정·드라이런 상태 기록

실행: python3 scripts/test_batch_guards.py   (전부 PASS면 exit 0)
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SCRIPTS_DIR = Path(__file__).resolve().parent
BASE = SCRIPTS_DIR.parent
sys.path.insert(0, str(SCRIPTS_DIR))

import batch_runner as br  # noqa: E402
import build_site  # noqa: E402
import process_one as po  # noqa: E402
import upstage_guard as g  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
TESTS: list[tuple[str, callable]] = []
STATS = {"tests": 0, "checks": 0, "checks_passed": 0, "fails": []}


def test(name):
    def deco(fn):
        TESTS.append((name, fn))
        return fn
    return deco


def check(cond, label, detail=""):
    STATS["checks"] += 1
    if cond:
        STATS["checks_passed"] += 1
        print(f"    ✔ {label}")
    else:
        msg = f"{label}" + (f" — {detail}" if detail else "")
        STATS["fails"].append(msg)
        print(f"    ✘ FAIL {msg}")
    return bool(cond)


# --------------------------------------------------------------------------- #
# 합성 아카이브
# --------------------------------------------------------------------------- #
def make_archive(aid="1963_1_1_92", *, n_pages=4, page_chars=None, kind="article",
                 modern_len=None, replace_restored=0, review_candidates=20,
                 audio_mode="ok", audio_dir=None, bands=None, script="vertical",
                 direction="right-to-left", year=1963, vol=1, no=1, number="92"):
    page_chars = list(page_chars) if page_chars is not None else [600] * n_pages
    n_pages = len(page_chars)
    ocr = "\n".join(f"=== page {i} ===\n[HEADER] 1-12\n" + "가" * n for i, n in enumerate(page_chars, 1))
    restored_total = sum(page_chars)
    restored = "나" * restored_total + "\ufffd" * replace_restored
    modern = "다" * (modern_len if modern_len is not None else restored_total)
    page_layouts = []
    for i in range(1, n_pages + 1):
        b = (bands[i - 1] if bands else 3)
        page_layouts.append({
            "page": i,
            "layout": {"script": script, "band_count": b, "reading_direction": direction,
                       "bands": [], "model_order_matches_coordinate_order": True,
                       "coordinate_reorder_applied": False},
            "element_count": 10, "word_count": 100,
        })
    if audio_mode == "text_only":
        audio = {"narration": None, "dialogue": None}
    else:
        audio = {
            "narration": {"file": f"audio/{aid}_narration.mp3", "duration_sec": 100.0,
                          "bytes": 100000, "decode_errors": 0, "checks_passed": True,
                          "long_silences_ge_2s": 0},
            "dialogue": {"file": f"audio/{aid}_dialogue.mp3", "duration_sec": 180.0,
                         "bytes": 200000, "decode_errors": 0, "checks_passed": True,
                         "long_silences_ge_2s": 0},
        }
        if audio_mode == "missing_dialogue":
            audio["dialogue"] = None
        elif audio_mode == "decode_errors":
            audio["dialogue"]["decode_errors"] = 2
        elif audio_mode == "short":
            audio["narration"]["duration_sec"] = 15.0
        elif audio_mode == "checks_failed":
            audio["narration"]["checks_passed"] = False
    if audio_dir is not None and audio_mode == "ok":
        audio_dir = Path(audio_dir)
        audio_dir.mkdir(parents=True, exist_ok=True)
        for key in ("narration", "dialogue"):
            (audio_dir / f"{aid}_{key}.mp3").write_bytes(b"ID3" + b"0" * 1000)
    return {
        "schema": "old-paper-archive/v1",
        "generated_at_kst": "2026-12-22T23:00:00+09:00",
        "review_notice": "원문 판독·번역·음성은 AI 초안으로 검수 전입니다.",
        "article": {"id": aid, "number": str(number), "year": year, "volume": vol, "issue": no,
                    "issue_month": "May 1963", "title": "테스트 논문", "authors": "홍길동",
                    "journal": "대한한의학회지", "pdf_filename": "1_1_12.pdf",
                    "pdf_url": "https://www.jkom.org/upload/1_1_12.pdf",
                    "article_url": f"https://www.jkom.org/journal/view.php?number={number}",
                    "pages": n_pages, "kind": kind},
        "source_pdf": {"bytes": 1000, "sha256": "abc", "page_count": n_pages,
                       "public_rehost": False},
        "pages": page_layouts,
        "elements": [],
        "texts": {"ocr_markdown_raw": "", "ocr_reading_order": ocr,
                  "restored_original": restored, "modern_translation": modern},
        "summary": "요약 " * 20,
        "scripts": {"podcast_title": "테스트", "narration": "나레이션", "dialogue": [],
                    "dialogue_text": ""},
        "audio": audio,
        "ocr_corrections": [],
        "review_candidates": [{"location": f"p{i}", "issue": "판독", "detail": "확인"}
                              for i in range(review_candidates)],
        "processing": {},
    }


# --------------------------------------------------------------------------- #
# 1) 레이아웃 지문
# --------------------------------------------------------------------------- #
@test("layout_signature: 토큰 규칙 (v3_rtl / h2_ltr / 4+띠 / 1띠)")
def test_signature_tokens():
    check(br.page_layout_token("vertical", 3) == "v3_rtl", "vertical 3띠 → v3_rtl")
    check(br.page_layout_token("horizontal", 2) == "h2_ltr", "horizontal 2띠 → h2_ltr")
    check(br.page_layout_token("vertical", 4) == "v4+_rtl", "vertical 4띠 → v4+_rtl", br.page_layout_token("vertical", 4))
    check(br.page_layout_token("vertical", 7, "right-to-left") == "v4+_rtl", "vertical 7띠 → 4+ 버킷")
    check(br.page_layout_token("horizontal", 1, "left-to-right") == "h1_ltr", "horizontal 1띠 → h1_ltr")
    check(br.page_layout_token("vertical", 3, "ltr") == "v3_ltr", "명시 방향 우선")
    check(br.page_layout_token("unknown", 0) == "u1_?", "unknown → u1_?")


@test("layout_signature: 페이지 혼합 → 최빈값(동률이면 첫 페이지)")
def test_signature_mode():
    sig = br.layout_signature_from_pages([{"script": "vertical", "band_count": b} for b in (4, 3, 3, 3)])
    check(sig["signature"] == "v3_rtl", "4/3/3/3띠 → v3_rtl", sig)
    check(sig["detail"] == "v4+_rtl/v3_rtl/v3_rtl/v3_rtl", "detail 토큰 나열", sig["detail"])
    sig2 = br.layout_signature_from_pages([{"script": "vertical", "band_count": 5},
                                           {"script": "vertical", "band_count": 3}])
    check(sig2["signature"] == "v4+_rtl", "동률(4+ vs 3) → 첫 페이지 우선", sig2["signature"])
    sig3 = br.layout_signature_from_pages([{"script": "horizontal", "band_count": 2},
                                           {"script": "horizontal", "band_count": 2}])
    check(sig3["signature"] == "h2_ltr", "가로 2띠 2쪽 → h2_ltr")
    check(br.layout_signature_from_pages([])["signature"] == "unknown", "빈 페이지 목록 → unknown")


@test("layout_signature: archive JSON · layout_analysis 양식에서 계산")
def test_signature_sources():
    arch = make_archive(bands=[4, 3, 3, 3])
    sig = br.layout_signature_from_archive(arch)
    check(sig["signature"] == "v3_rtl", "archive.pages[].layout → v3_rtl", sig)
    layout_analysis = {"pages": [{"orientation": {"script": "horizontal"}, "band_count": 2},
                                 {"orientation": {"script": "horizontal"}, "band_count": 2}]}
    sig2 = br.layout_signature_from_layout_analysis(layout_analysis)
    check(sig2["signature"] == "h2_ltr", "layout_analysis.pages → h2_ltr", sig2)
    # 실제 아카이브 4편에서 계산되는 지문 (기존 데이터 회귀 확인)
    a99 = json.loads((BASE / "data/articles/1963_1_1_99.json").read_text(encoding="utf-8"))
    a98 = json.loads((BASE / "data/articles/1963_1_1_98.json").read_text(encoding="utf-8"))
    check(br.layout_signature_from_archive(a99)["signature"] == "v3_rtl", "실제 99번 → v3_rtl")
    check(br.layout_signature_from_archive(a98)["signature"] == "v3_rtl", "실제 98번 → v3_rtl")


@test("layout_signature: 형식 전환 감지 → logs/layout_shifts.jsonl 기록 + 누적 건수")
def test_layout_shift():
    with tempfile.TemporaryDirectory() as td:
        shifts = Path(td) / "layout_shifts.jsonl"
        state = {"last_layout_signature": "v3_rtl", "layout_shifts_count": 0}
        s1, r1 = br.register_layout_signature(state, shifts, "1963_1_2_5", 1963, 1, 2, "v3_rtl", "v3_rtl")
        check((s1, r1) == (False, None), "같은 지문 → 전환 아님")
        check(not shifts.exists(), "같은 지문 → jsonl 미생성")
        s2, r2 = br.register_layout_signature(state, shifts, "1964_2_1_10", 1964, 2, 1, "h2_ltr", "h2_ltr/h2_ltr")
        check(s2 is True, "다른 지문 → 전환 감지")
        check(state["layout_shifts_count"] == 1, "누적 건수 1")
        check(state["last_layout_signature"] == "h2_ltr", "직전 지문 갱신")
        check(state["last_article_id"] == "1964_2_1_10", "last_article_id 갱신")
        lines = [json.loads(x) for x in shifts.read_text(encoding="utf-8").splitlines() if x.strip()]
        check(len(lines) == 1, "jsonl 1줄 기록")
        rec = lines[0]
        for k in ("article_id", "year", "vol", "no", "prev_sig", "new_sig", "ts"):
            check(k in rec, f"전환 기록 키 존재: {k}")
        check(rec["article_id"] == "1964_2_1_10" and rec["year"] == 1964 and rec["vol"] == 2
              and rec["no"] == 1, "전환 기록 article_id/year/vol/no")
        check(rec["prev_sig"] == "v3_rtl" and rec["new_sig"] == "h2_ltr", "prev/new 지문")
        s3, _ = br.register_layout_signature(state, shifts, "1964_2_1_11", 1964, 2, 1, "h2_ltr", "h2_ltr")
        check(s3 is False and state["layout_shifts_count"] == 1, "새 형식 연속 → 중복 기록 없음")
        s4, r4 = br.register_layout_signature(state, shifts, "1970_3_1_20", 1970, 3, 1, "v2_rtl", "v2_rtl")
        check(s4 is True and state["layout_shifts_count"] == 2, "또 다른 전환 → 누적 2")
        check(r4["prev_sig"] == "h2_ltr" and r4["new_sig"] == "v2_rtl", "두 번째 전환 prev/new")


@test("layout_signature: 첫 실행 시드(최근 done 논문 지문)")
def test_signature_seed():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "articles").mkdir()
        (tmp / "articles/1963_1_1_98.json").write_text(
            json.dumps(make_archive("1963_1_1_98", n_pages=2, bands=[3, 3]), ensure_ascii=False), encoding="utf-8")
        progress = {"articles": [{"id": "1963_1_1_99", "status": "done", "updated_at_kst": "2026-12-22T22:30:00+09:00"},
                                 {"id": "1963_1_1_98", "status": "done", "updated_at_kst": "2026-12-22T22:48:00+09:00"}],
                    "issues": []}
        paths = {"state": tmp / "batch_state.json", "articles": tmp / "articles"}
        st = br.load_state(paths, progress)
        check(st["last_layout_signature"] == "v3_rtl", "시드 지문 v3_rtl", st["last_layout_signature"])
        check(st["last_article_id"] == "1963_1_1_98", "시드 article = 최근 done(98)", st["last_article_id"])


# --------------------------------------------------------------------------- #
# 2) 품질 게이트
# --------------------------------------------------------------------------- #
@test("quality gate: 정상 4쪽 논문 → PASS")
def test_gate_pass():
    arch = make_archive()
    rep = br.evaluate_quality(arch, progress_entry={"status": "done"})
    check(rep["verdict"] == "PASS", "verdict PASS", rep["reasons"])
    check(rep["reasons"] == [], "reasons 없음")
    check(rep["warnings"] == [], "warnings 없음")
    check(rep["metrics"]["page_chars"] == {"1": 600, "2": 600, "3": 600, "4": 600}, "페이지별 추정 글자", rep["metrics"]["page_chars"])
    check(rep["metrics"]["empty_page_ratio"] == 0.0, "빈 페이지 비율 0")
    check(rep["metrics"]["replacement_ratio"] == 0.0, "대체문자 비율 0")
    check(rep["metrics"]["page_chars_threshold"] == 250, "기본 기준 250")


@test("quality gate: 페이지당 복원 글자 수 < 250 → needs_check")
def test_gate_page_chars():
    arch = make_archive(page_chars=[600, 100, 600, 600])
    rep = br.evaluate_quality(arch, progress_entry={"status": "done"})
    check(rep["verdict"] == "needs_check", "needs_check")
    check(any("page_chars_below_min" in r and "p2=100" in r for r in rep["reasons"]),
          "p2=100 사유 기록", rep["reasons"])


@test("quality gate: 1쪽 단신 예외(>=120) · 권두언 예외(>=60)")
def test_gate_single_and_notice():
    single_ok = make_archive(n_pages=1, page_chars=[150])
    rep = br.evaluate_quality(single_ok, progress_entry={"status": "done"})
    check(rep["verdict"] == "PASS", "1쪽 단신 150자 → PASS", rep["reasons"])
    check(rep["metrics"]["page_chars_threshold"] == 120, "1쪽 문헌 기준 120")
    single_bad = make_archive(n_pages=1, page_chars=[100])
    rep2 = br.evaluate_quality(single_bad, progress_entry={"status": "done"})
    check(rep2["verdict"] == "needs_check", "1쪽 단신 100자 → needs_check")
    notice_ok = make_archive(n_pages=1, page_chars=[70], kind="notice")
    rep3 = br.evaluate_quality(notice_ok, progress_entry={"status": "done"})
    check(rep3["verdict"] == "PASS", "1쪽 권두언 70자 → PASS", rep3["reasons"])
    check(rep3["metrics"]["page_chars_threshold"] == 60, "권두언 기준 60")
    notice_bad = make_archive(n_pages=1, page_chars=[50], kind="notice")
    rep4 = br.evaluate_quality(notice_bad, progress_entry={"status": "done"})
    check(rep4["verdict"] == "needs_check", "1쪽 권두언 50자 → needs_check")
    multi_notice = make_archive(n_pages=2, page_chars=[70, 70], kind="notice")
    rep5 = br.evaluate_quality(multi_notice, progress_entry={"status": "done"})
    check(rep5["verdict"] == "needs_check", "여러 쪽 공지에는 60자 예외 미적용")


@test("quality gate: 빈 페이지 비율 (<=0.2 통과 / >0.2 격리 사유)")
def test_gate_empty_ratio():
    arch5 = make_archive(page_chars=[800, 800, 800, 800, 0])
    rep5 = br.evaluate_quality(arch5, progress_entry={"status": "done"})
    check(rep5["metrics"]["empty_page_ratio"] == 0.2, "1/5 빈 페이지 → 0.2", rep5["metrics"]["empty_page_ratio"])
    check(not any("empty_page_ratio_high" in r for r in rep5["reasons"]), "0.2 는 비율 기준 통과")
    check(any("page_chars_below_min" in r for r in rep5["reasons"]), "빈 페이지 자체는 글자 수 기준에 걸림")
    arch4 = make_archive(page_chars=[800, 800, 800, 0])
    rep4 = br.evaluate_quality(arch4, progress_entry={"status": "done"})
    check(rep4["metrics"]["empty_page_ratio"] == 0.25, "1/4 빈 페이지 → 0.25")
    check(any("empty_page_ratio_high" in r for r in rep4["reasons"]), "0.25 > 0.2 → 사유 기록", rep4["reasons"])


@test("quality gate: 대체문자(\\ufffd) 비율 (<=0.02 통과 / >0.02 격리)")
def test_gate_replacement():
    ok = make_archive(replace_restored=64)  # 64 / (2400+2400) ≈ 1.3%
    rep = br.evaluate_quality(ok, progress_entry={"status": "done"})
    check(rep["verdict"] == "PASS", "1.3% → PASS", rep["reasons"])
    bad = make_archive(replace_restored=200)  # ≈ 4.0%
    rep2 = br.evaluate_quality(bad, progress_entry={"status": "done"})
    check(rep2["verdict"] == "needs_check", "4% → needs_check")
    check(any("replacement_char_ratio_high" in r for r in rep2["reasons"]), "사유 기록", rep2["reasons"])


@test("quality gate: 오디오 2종 (누락·디코드 오류·20초 미만·checks_passed·파일 부재)")
def test_gate_audio():
    rep = br.evaluate_quality(make_archive(audio_mode="missing_dialogue"), progress_entry={"status": "done"})
    check(rep["verdict"] == "needs_check" and any("audio_missing:dialogue" in r for r in rep["reasons"]),
          "dialogue 누락 → audio_missing", rep["reasons"])
    rep = br.evaluate_quality(make_archive(audio_mode="decode_errors"), progress_entry={"status": "done"})
    check(rep["verdict"] == "needs_check" and any("audio_decode_errors:dialogue" in r for r in rep["reasons"]),
          "디코드 오류 2 → audio_decode_errors", rep["reasons"])
    rep = br.evaluate_quality(make_archive(audio_mode="short"), progress_entry={"status": "done"})
    check(rep["verdict"] == "needs_check" and any("audio_too_short:narration" in r for r in rep["reasons"]),
          "15초 < 20초 → audio_too_short", rep["reasons"])
    rep = br.evaluate_quality(make_archive(audio_mode="checks_failed"), progress_entry={"status": "done"})
    check(rep["verdict"] == "needs_check" and any("audio_checks_failed:narration" in r for r in rep["reasons"]),
          "checks_passed False → audio_checks_failed", rep["reasons"])
    with tempfile.TemporaryDirectory() as td:
        rep = br.evaluate_quality(make_archive(), progress_entry={"status": "done"}, audio_dir=td)
        check(rep["verdict"] == "needs_check"
              and any("audio_file_missing:narration" in r for r in rep["reasons"])
              and any("audio_file_missing:dialogue" in r for r in rep["reasons"]),
              "audio_dir 에 mp3 파일 없음 → audio_file_missing", rep["reasons"])
        arch = make_archive(audio_dir=td)
        rep2 = br.evaluate_quality(arch, progress_entry={"status": "done"}, audio_dir=td)
        check(rep2["verdict"] == "PASS", "mp3 파일 존재 + 정상 메타 → PASS", rep2["reasons"])


@test("quality gate: review_candidates > 80 → 경고 태그(격리 아님)")
def test_gate_review_candidates():
    rep = br.evaluate_quality(make_archive(review_candidates=80), progress_entry={"status": "done"})
    check(rep["verdict"] == "PASS" and rep["warnings"] == [], "80건 → 경고 없음")
    rep2 = br.evaluate_quality(make_archive(review_candidates=81), progress_entry={"status": "done"})
    check(rep2["verdict"] == "PASS", "81건 → PASS 유지(격리 아님)")
    check(any("review_candidates_high" in w for w in rep2["warnings"]), "경고 태그 review_candidates_high", rep2["warnings"])


@test("quality gate: 기존 text_only(133·230형)는 오디오 심사 면제 → PASS")
def test_gate_text_only_exempt():
    arch = make_archive(audio_mode="text_only")
    rep = br.evaluate_quality(arch, progress_entry={"status": "text_only"})
    check(rep["verdict"] == "PASS", "text_only → PASS", rep["reasons"])
    check("legacy_text_only_audio_exempt" in rep["warnings"], "면제 경고 태그")
    check(rep["metrics"]["audio_exempt_text_only"] is True, "audio_exempt_text_only=True")
    # 실제 133·230 아카이브도 PASS 인지 확인 (공개 유지)
    for aid in ("1963_1_4_133", "1964_2_4_230"):
        a = json.loads((BASE / f"data/articles/{aid}.json").read_text(encoding="utf-8"))
        r = br.evaluate_quality(a, progress_entry={"status": "text_only"})
        check(r["verdict"] == "PASS", f"실제 {aid} text_only → PASS", r["reasons"])
    for aid in ("1963_1_1_99", "1963_1_1_98"):
        a = json.loads((BASE / f"data/articles/{aid}.json").read_text(encoding="utf-8"))
        r = br.evaluate_quality(a, progress_entry={"status": "done"}, audio_dir=BASE / "data/audio")
        check(r["verdict"] == "PASS", f"실제 {aid} done → PASS", r["reasons"])


# --------------------------------------------------------------------------- #
# 3) 격리 · build_site 공개 제외
# --------------------------------------------------------------------------- #
@test("quarantine: data/quarantine/{id}.json 기록 + progress status needs_check")
def test_quarantine_flow():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        for sub in ("data/articles", "data/audio", "data/quarantine", "logs"):
            (tmp / sub).mkdir(parents=True)
        paths = {
            "base": tmp, "scripts": SCRIPTS_DIR,
            "data": tmp / "data", "articles": tmp / "data/articles",
            "audio": tmp / "data/audio", "quarantine": tmp / "data/quarantine",
            "progress": tmp / "data/progress.json", "working": tmp / "working",
            "logs": tmp / "logs", "lock": tmp / "working/.batch.lock",
            "stop": tmp / "working/.batch.stop", "status": tmp / "logs/batch_status.json",
            "state": tmp / "logs/batch_state.json", "shifts": tmp / "logs/layout_shifts.jsonl",
            "failures": tmp / "logs/batch_failures.jsonl", "site": tmp / "site",
        }
        aid = "1963_1_1_92"
        arch = make_archive(aid, page_chars=[600, 100, 600, 600])
        (paths["articles"] / f"{aid}.json").write_text(json.dumps(arch, ensure_ascii=False), encoding="utf-8")
        prog = {"schema": "jkom-archive-progress/v1", "issues": [], "articles": [
            {"id": aid, "year": 1963, "volume": 1, "issue": 1, "number": "92",
             "title": "테스트 논문", "authors": "홍길동", "status": "done", "steps": {}}]}
        paths["progress"].write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")
        report = br.evaluate_quality(arch, article_id=aid, progress_entry={"status": "done"})
        q = br.quarantine_article(aid, report, arch, paths, title="테스트 논문", year=1963, vol=1, no=1,
                                  layout_sig="v3_rtl")
        qf = paths["quarantine"] / f"{aid}.json"
        check(qf.exists(), "quarantine JSON 생성")
        qd = json.loads(qf.read_text(encoding="utf-8"))
        check(qd["verdict"] == "needs_check", "quarantine verdict needs_check")
        check(qd["reasons"] == report["reasons"], "reasons 보존")
        check(qd["article_id"] == aid and qd["layout_signature"] == "v3_rtl", "article_id·지문 기록")
        check("review_steps" in qd and qd["review_steps"], "검토 단계 안내 포함")
        prog2 = json.loads(paths["progress"].read_text(encoding="utf-8"))
        entry = next(a for a in prog2["articles"] if a["id"] == aid)
        check(entry["status"] == "needs_check", "progress status → needs_check")
        check(prog2["stats"]["articles_needs_check"] == 1, "stats.articles_needs_check == 1", prog2["stats"])
        check(prog2["stats"]["articles_done"] == 0, "stats.articles_done 에서 제외")
        arch2 = json.loads((paths["articles"] / f"{aid}.json").read_text(encoding="utf-8"))
        check(arch2["quality_gate"]["verdict"] == "needs_check" and "quarantine" in arch2,
              "아카이브 JSON 에 quality_gate·quarantine 기록")


@test("build_site: 격리 논문 공개 제외 + 잔재 정리 + 정상 논문만 공개")
def test_build_site_excludes_quarantined():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        data = tmp / "data"
        articles = data / "articles"
        audio = data / "audio"
        quarantine = data / "quarantine"
        site = tmp / "site"
        for p in (articles, audio, quarantine, site / "data/articles", site / "data/audio"):
            p.mkdir(parents=True, exist_ok=True)

        good, bad = "1963_1_1_92", "1963_1_1_94"
        for aid in (good, bad):
            a = make_archive(aid, page_chars=[600, 600])
            (articles / f"{aid}.json").write_text(json.dumps(a, ensure_ascii=False), encoding="utf-8")
            for key in ("narration", "dialogue"):
                (audio / f"{aid}_{key}.mp3").write_bytes(b"ID3" + b"0" * 500)
        (quarantine / f"{bad}.json").write_text(json.dumps({
            "schema": "jkom-quarantine/v1", "article_id": bad, "verdict": "needs_check",
            "reasons": ["page_chars_below_min: p2=100 < 250"], "warnings": [],
            "quarantined_at_kst": "2026-12-23T00:00:00+09:00"}), encoding="utf-8")
        # 이전 빌드에 공개됐던 격리 논문 잔재
        (site / "data/articles" / f"{bad}.json").write_text("{}", encoding="utf-8")
        (site / "data/audio" / f"{bad}_narration.mp3").write_bytes(b"old")
        progress = {
            "schema": "jkom-archive-progress/v1",
            "issues": [],
            "articles": [
                {"id": good, "year": 1963, "volume": 1, "issue": 1, "number": "92", "status": "done",
                 "title": "테스트 논문", "authors": "홍길동"},
                {"id": bad, "year": 1963, "volume": 1, "issue": 1, "number": "94", "status": "needs_check",
                 "title": "테스트 논문", "authors": "홍길동"},
            ],
            "stats": {"total_issues": 0, "issues_done": 0, "issues_in_progress": 0, "issues_todo": 0,
                      "articles_done": 1, "articles_text_only": 0, "articles_in_progress": 0,
                      "articles_needs_check": 1, "articles_total": 1},
        }
        (data / "progress.json").write_text(json.dumps(progress, ensure_ascii=False), encoding="utf-8")

        keys = ("DATA", "ARTICLES_DIR", "AUDIO_DIR", "SITE", "SITE_DATA", "PROGRESS_PATH",
                "QUARANTINE_DIR", "PILOT_ARCHIVE_DIR")
        orig = {k: getattr(build_site, k) for k in keys}
        try:
            build_site.DATA = data
            build_site.ARTICLES_DIR = articles
            build_site.AUDIO_DIR = audio
            build_site.SITE = site
            build_site.SITE_DATA = site / "data"
            build_site.PROGRESS_PATH = data / "progress.json"
            build_site.QUARANTINE_DIR = quarantine
            build_site.PILOT_ARCHIVE_DIR = tmp / "no-pilot"
            idx = build_site.build(verbose=False)
        finally:
            for k, v in orig.items():
                setattr(build_site, k, v)

        ids = [c["id"] for c in idx["articles"]]
        check(ids == [good], "index.json 공개 목록 = 정상 논문 1편만", ids)
        check(idx.get("quarantined_count") == 1, "index.quarantined_count == 1", idx.get("quarantined_count"))
        check(not (site / "data/articles" / f"{bad}.json").exists(), "격리 논문 사이트 JSON 제거")
        check(not (site / "data/audio" / f"{bad}_narration.mp3").exists(), "격리 논문 사이트 오디오 제거")
        check((site / "data/articles" / f"{good}.json").exists(), "정상 논문 사이트 JSON 생성")
        check((site / "data/audio" / f"{good}_narration.mp3").exists(), "정상 논문 사이트 오디오 복사")
        check(build_site.collect_quarantined_ids(progress) == {bad}, "collect_quarantined_ids")
        check(build_site.collect_quarantined_ids({"articles": [{"id": "x", "status": "needs_check"}]}) == {"x"},
              "progress status 만으로도 격리 식별")


# --------------------------------------------------------------------------- #
# 4) 가드 · 락 · 대상 선정 · 드라이런 상태
# --------------------------------------------------------------------------- #
@test("guard: 무료기간 · API 키 · 모델 화이트리스트")
def test_guard():
    orig_key_fn = g.get_api_key
    orig_key_env = os.environ.get("UPSTAGE_API_KEY")
    orig_end = g.FREE_PERIOD_END
    orig_models = set(g.ALLOWED_MODELS)
    try:
        g.get_api_key = lambda: "test-key"
        info = br.check_guard()
        check(info["ok"] is True and info["models"] == ["document-parse", "solar-pro4"], "정상 가드 OK", info)

        def _no_key():
            raise RuntimeError("UPSTAGE_API_KEY is not set in the environment")
        g.get_api_key = _no_key
        try:
            br.check_guard()
            check(False, "키 부재 → GuardBlocked")
        except br.GuardBlocked as exc:
            check("UPSTAGE_API_KEY" in str(exc), "키 부재 → GuardBlocked", str(exc))

        g.get_api_key = orig_key_fn
        g.FREE_PERIOD_END = date(2020, 1, 1)
        try:
            br.check_guard()
            check(False, "무료기간 종료 → GuardBlocked")
        except br.GuardBlocked as exc:
            check("FREE PERIOD" in str(exc), "무료기간 종료 → GuardBlocked", str(exc))
        g.FREE_PERIOD_END = orig_end

        g.ALLOWED_MODELS = {"document-parse", "solar-pro4", "solar-mini"}
        try:
            br.check_guard()
            check(False, "화이트리스트 변조 → GuardBlocked")
        except br.GuardBlocked as exc:
            check("model_whitelist_changed" in str(exc), "화이트리스트 변조 → GuardBlocked", str(exc))
        g.ALLOWED_MODELS = orig_models
        check(g.ALLOWED_MODELS == {"document-parse", "solar-pro4"}, "실제 ALLOWED_MODELS 원복 확인")
    finally:
        g.get_api_key = orig_key_fn
        if orig_key_env is not None:
            os.environ["UPSTAGE_API_KEY"] = orig_key_env
        g.FREE_PERIOD_END = orig_end
        g.ALLOWED_MODELS = orig_models


@test("lock: 중복 실행 차단 · 해제 후 재획득 · 죽은 PID 잔재 회수")
def test_lock():
    with tempfile.TemporaryDirectory() as td:
        lock = Path(td) / "working/.batch.lock"
        me = os.getpid()
        check(br.acquire_lock(lock, pid=me) is True, "첫 획득 성공")
        check(lock.exists(), "락 파일 생성")
        info = br.read_lock(lock)
        check(info and info["pid"] == me and "started_at_kst" in info, "락 내용 pid·시각")
        check(br.acquire_lock(lock, pid=222222) is False, "이미 실행 중(살아있는 PID) → 재획득 거부")
        br.release_lock(lock, pid=222222)
        check(lock.exists(), "다른 PID 의 release 는 락을 지우지 않음")
        br.release_lock(lock, pid=me)
        check(not lock.exists(), "소유 PID release → 락 삭제")
        check(br.acquire_lock(lock, pid=me) is True, "해제 후 재획득 성공")
        br.release_lock(lock, pid=me)
        # 죽은 PID 잔재
        lock.write_text(json.dumps({"pid": 999999, "started_at_kst": "2026-12-22T00:00:00+09:00"}), encoding="utf-8")
        check(br.acquire_lock(lock, pid=me) is True, "죽은 PID 잔재 락 → 회수 후 획득")
        br.release_lock(lock, pid=me)


@test("pick_next_targets: 순서 · notice 제외 · limit · year 필터")
def test_pick_targets():
    progress = {
        "issues": [
            {"id": "1963_1_1", "year": 1963, "volume": 1, "issue": 1, "month": "May 1963", "status": "in_progress"},
            {"id": "1964_2_1", "year": 1964, "volume": 2, "issue": 1, "month": "Jan 1964", "status": "todo"},
        ],
        "articles": [{"id": "1963_1_1_92", "status": "done"}, {"id": "1963_1_1_98", "status": "done"}],
    }
    cache = {
        "1963_1_1": {"year": 1963, "vol": 1, "no": 1, "articles": [
            {"number": "103", "title": "學會發足에 즈음하여(卷頭言)", "authors": "대한한의학회", "kind": "notice"},
            {"number": "100", "title": "離任人事", "authors": "박성수", "kind": "notice"},
            {"number": "92", "title": "학술기사A", "authors": "이학준", "kind": "article"},
            {"number": "91", "title": "학술기사B", "authors": "홍길동", "kind": "article"},
            {"number": "90", "title": "학술기사C", "authors": "홍길동", "kind": "article"},
        ]},
        "1964_2_1": {"year": 1964, "vol": 2, "no": 1, "articles": [
            {"number": "5", "title": "1964 기사", "authors": "김철수", "kind": "article"},
        ]},
    }
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        orig_issue_cache, orig_cand = po.ISSUE_CACHE, po.CANDIDATES_JSON
        try:
            po.ISSUE_CACHE = tmp
            po.CANDIDATES_JSON = tmp / "no_candidates.json"
            for k, v in cache.items():
                (tmp / f"{k}.json").write_text(json.dumps(v, ensure_ascii=False), encoding="utf-8")
            t3 = br.pick_next_targets(progress, limit=3, year=None)
            check([t["id"] for t in t3] == ["1963_1_1_91", "1963_1_1_90", "1964_2_1_5"],
                  "92(이미 done)·98(done)·notice 제외 후 순서대로 3편",
                  [t["id"] for t in t3])
            check(t3[0]["year"] == 1963 and t3[0]["vol"] == 1 and t3[0]["no"] == 1
                  and t3[0]["number"] == "91", "target 필드 year/vol/no/number", t3[0])
            t1964 = br.pick_next_targets(progress, limit=0, year=1964)
            check([t["id"] for t in t1964] == ["1964_2_1_5"], "year=1964 필터", [t["id"] for t in t1964])
            check(br.pick_next_targets(progress, limit=1, year=1963)[0]["id"] == "1963_1_1_91",
                  "limit=1 → 첫 대상 1편")
        finally:
            po.ISSUE_CACHE, po.CANDIDATES_JSON = orig_issue_cache, orig_cand


@test("dry-run/가드차단: 상태 파일 기록 · 락 해제 · API 호출 0건")
def test_dry_run_and_guard_blocked():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "data/articles").mkdir(parents=True)
        (tmp / "data/audio").mkdir(parents=True)
        (tmp / "data/quarantine").mkdir(parents=True)
        (tmp / "working").mkdir(parents=True)
        (tmp / "logs").mkdir(parents=True)
        paths = {
            "base": BASE, "scripts": SCRIPTS_DIR, "data": tmp / "data",
            "articles": tmp / "data/articles", "audio": tmp / "data/audio",
            "quarantine": tmp / "data/quarantine", "progress": tmp / "data/progress.json",
            "working": tmp / "working", "logs": tmp / "logs", "lock": tmp / "working/.batch.lock",
            "stop": tmp / "working/.batch.stop", "status": tmp / "logs/batch_status.json",
            "state": tmp / "logs/batch_state.json", "shifts": tmp / "logs/layout_shifts.jsonl",
            "failures": tmp / "logs/batch_failures.jsonl", "site": tmp / "site",
        }
        real_progress = json.loads((BASE / "data/progress.json").read_text(encoding="utf-8"))
        paths["progress"].write_text(json.dumps(real_progress, ensure_ascii=False), encoding="utf-8")
        # 대상 기대값은 현재 progress 상태에서 pick_next_targets 가 고르는 3편이다.
        # (완료된 논문이 늘어나도 테스트가 깨지지 않게 고정 목록 대신 동일 입력으로 계산한다.)
        expected_targets = [t["id"] for t in br.pick_next_targets(real_progress, limit=3, year=None)][:3]
        args = argparse.Namespace(dry_run=True, limit=3, sleep_sec=0, publish_every=10,
                                  no_publish=False, year=None)

        # --- 1) 정상 드라이런: 대상 3편 선정 + 상태 기록 + 락 해제 ---
        quiet = lambda *a, **k: None  # noqa: E731
        rc = br.run_batch(args, paths=paths, log=quiet)
        check(rc == br.EXIT_OK, "드라이런 exit 0", rc)
        check(not paths["lock"].exists(), "드라이런 후 락 해제")
        st = json.loads(paths["status"].read_text(encoding="utf-8"))
        for k in ("updated_at_kst", "total_done", "total_quarantined", "total_failed",
                  "layout_shifts_count", "last_article_id", "last_layout_signature",
                  "last_publish_at_kst", "stopped_reason"):
            check(k in st, f"batch_status 필수 키: {k}")
        check(st["last_run"]["mode"] == "dry_run", "last_run.mode == dry_run")
        check(st["last_run"]["targets"] == expected_targets,
              "드라이런 대상 3편(pick_next_targets 와 동일·순서 유지)",
              (st["last_run"]["targets"], expected_targets))
        check("dry_run" in (st["stopped_reason"] or ""), "stopped_reason 에 dry_run 기록", st["stopped_reason"])
        check(st["total_done"] == 0 and st["total_quarantined"] == 0 and st["total_failed"] == 0,
              "드라이런은 누적 집계를 바꾸지 않음")
        check(not list((paths["articles"]).glob("*.json")), "드라이런은 아카이브를 만들지 않음")
        check(not list((paths["quarantine"]).glob("*.json")), "드라이런은 격리 파일을 만들지 않음")
        check(st["last_run"]["guard"]["ok"] is True, "가드 확인 기록")

        # --- 2) API 키 부재 → 가드 차단(exit 3) + 사유 기록 + 호출 0건 ---
        saved = os.environ.pop("UPSTAGE_API_KEY", None)
        (tmp / "logs/batch_state.json").unlink(missing_ok=True)
        try:
            rc2 = br.run_batch(args, paths=paths, log=quiet)
        finally:
            if saved is not None:
                os.environ["UPSTAGE_API_KEY"] = saved
        check(rc2 == br.EXIT_GUARD_BLOCKED, "키 부재 → exit 3", rc2)
        st2 = json.loads(paths["status"].read_text(encoding="utf-8"))
        check((st2["stopped_reason"] or "").startswith("guard_blocked"), "stopped_reason guard_blocked",
              st2["stopped_reason"])
        check("UPSTAGE_API_KEY" in st2["stopped_reason"], "사유에 API 키 부재 명시")
        check(st2["total_done"] == 0 and not list((paths["articles"]).glob("*.json")),
              "가드 차단 시 처리 0편(유료 호출 0건)")
        check(not paths["lock"].exists(), "가드 차단 후 락 해제")


# --------------------------------------------------------------------------- #
# 러너
# --------------------------------------------------------------------------- #
@test("reconcile: 수동 재처리로 복구된 논문은 failed 집계에서 제거")
def test_reconcile_failed():
    state = {"failed": {"1963_1_1_92": {"phase": "restore"}, "1963_1_1_94": {"phase": "tts"}},
             "done": {}, "quarantined": {}}
    progress = {"articles": [
        {"id": "1963_1_1_92", "status": "done"},
        {"id": "1963_1_1_94", "status": "in_progress"},
    ]}
    recovered = br.reconcile_failed_with_progress(state, progress)
    check(recovered == ["1963_1_1_92"], "복구된 92번만 제거", recovered)
    check(list(state["failed"].keys()) == ["1963_1_1_94"], "아직 in_progress 인 실패는 유지", state["failed"])
    doc = br.build_status_doc(state, progress)
    check(doc["total_failed"] == 1, "total_failed == 1", doc["total_failed"])


def main() -> int:
    print(f"=== batch_runner 안전장치 단위 테스트 ({len(TESTS)}개 테스트) ===")
    for name, fn in TESTS:
        print(f"\n[TEST] {name}")
        STATS["tests"] += 1
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            import traceback
            STATS["fails"].append(f"{name}: EXCEPTION {exc}")
            print(f"    ✘ EXCEPTION {exc!r}")
            traceback.print_exc()
    print("\n" + "=" * 60)
    if STATS["fails"]:
        print(f"RESULT: FAIL — tests={STATS['tests']} checks={STATS['checks']} "
              f"passed={STATS['checks_passed']} failed={len(STATS['fails'])}")
        for f in STATS["fails"]:
            print("  - " + f)
        return 1
    print(f"RESULT: ALL PASS — tests={STATS['tests']} checks={STATS['checks']} "
          f"passed={STATS['checks_passed']} failed=0")
    return 0


if __name__ == "__main__":
    sys.exit(main())
