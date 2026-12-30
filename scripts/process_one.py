#!/usr/bin/env python3
"""대한한의학회지(JKOM) 구논문 순차 자동화 파이프라인 — 논문 1편 처리기.

흐름 (process_one):
  Step A  document-parse enhanced(300dpi) → 자동 레이아웃 판별 + bbox 좌표 읽기순서 복원
  Step B  solar-pro4(max_tokens 16000) → 원문 교정안·검수 유의점 / 현대어 번역·요약 / 내레이션·대담 대본
  Step C  edge-tts → narration.mp3(1인 설명) · dialogue.mp3(2인 대화, 남·여 2보이스 + 무음 간격)
  Step D  data/articles/{article_id}.json(old-paper-archive/v1 확장) 저장 + data/progress.json 갱신

사용 예:
  python3 scripts/process_one.py --vol 1 --no 1 --article 99
  python3 scripts/process_one.py --next --dry-run
  python3 scripts/process_one.py --status
  python3 scripts/process_one.py --init

가드: 모델 화이트리스트 {"document-parse","solar-pro4"} + 무료 기간 2027-03-31 KST (upstage_guard).
저작권: 원본 PDF 는 cache/pdfs/ 로컬에만 두고 site/(공개 초안)에는 복사하지 않는다.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

import layout as layout_mod  # noqa: E402
import tts_engine  # noqa: E402
import upstage_client  # noqa: E402
from upstage_guard import assert_free_period  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
BASE = Path(__file__).resolve().parents[1]          # work/jkom-archive
WORK = BASE.parent                                   # work
DATA = BASE / "data"
ARTICLES_DIR = DATA / "articles"
AUDIO_DIR = DATA / "audio"
PROGRESS_PATH = DATA / "progress.json"
CACHE = BASE / "cache"
ISSUE_CACHE = CACHE / "issues"
PDF_CACHE = CACHE / "pdfs"
WORKING = BASE / "working"
LOGS = BASE / "logs"

ARCHIVE_INDEX_JSON = WORK / "ocr-voice-bot-src" / "repo" / "data" / "jkom_archive.json"
CANDIDATES_JSON = WORK / "jkom-candidates" / "jkom_1960_1979_articles.json"
CANDIDATES_JSON2 = DATA / "candidates" / "jkom_1979_1985_articles.json"
PILOT_ARCHIVE_DIR = WORK / "old-paper-upstage-pilot" / "out" / "archive"

JKOM_BASE = "https://www.jkom.org"
LIST_URL = f"{JKOM_BASE}/current/index.php"
HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
PDF_DOWNLOAD_RE = re.compile(r'journal_download\(\s*"pdf"\s*,\s*"(\d+)"\s*,\s*"([^"]+)"\s*\)')

REVIEW_NOTICE = "원문 판독·번역·음성은 AI 초안으로 검수 전입니다."
JOURNAL_NAME = "대한한의학회지"

NOTICE_KIND_RE = re.compile(
    r"(公告|公報|通牒|編輯後記|人事|檢定考試|同窓會|學會消息|案內|卷頭言|發刊|離任|式辭|通信)")


# --------------------------------------------------------------------------- #
# 공통 유틸
# --------------------------------------------------------------------------- #
def now_kst() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def append_api_log(entry: dict) -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    with open(LOGS / "api_calls.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def classify_kind(title: str, authors: str) -> str:
    """학술 본문(article) vs 공지·광고·인사(notice) 휴리스틱."""
    t = (title or "").replace(" ", "")
    a = authors or ""
    if "대한한의학회" in a or "編輯室" in a or "편집실" in a:
        return "notice"
    if NOTICE_KIND_RE.search(t):
        return "notice"
    return "article"


# --------------------------------------------------------------------------- #
# 201호 인덱스 · 논문 목록
# --------------------------------------------------------------------------- #
def load_archive_issues() -> list[dict]:
    """jkom_archive.json(201호) → 연도·권·호 오름차순(1963 → 2026) 목록."""
    idx = load_json(ARCHIVE_INDEX_JSON)
    issues = []
    for year_s, vols in idx.items():
        for vol_s, arr in vols.items():
            for it in arr:
                issues.append({
                    "id": f"{int(year_s)}_{int(vol_s)}_{int(it['no'])}",
                    "year": int(year_s),
                    "volume": int(vol_s),
                    "issue": int(it["no"]),
                    "month": it.get("month", ""),
                })
    issues.sort(key=lambda x: (x["year"], x["volume"], x["issue"]))
    return issues


def fetch_article_list_live(year: int, vol: int, no: int) -> list[dict]:
    """jkom.org 호 목록 페이지 파싱 (jkom_crawler.fetch_article_list 규칙과 동일)."""
    resp = requests.get(LIST_URL, params={"year": year, "vol": vol, "no": no},
                        headers=HTTP_HEADERS, timeout=30)
    resp.raise_for_status()
    resp.encoding = "utf-8"  # 구형 페이지 charset 미지정 대응
    html = resp.text
    pdf_map = dict(PDF_DOWNLOAD_RE.findall(html))
    soup = BeautifulSoup(html, "html.parser")
    arts = []
    for title_a in soup.find_all("a", href=re.compile(r"^/journal/view\.php\?number=\d+$")):
        number = title_a["href"].split("number=")[-1]
        title = title_a.get_text(strip=True)
        td = title_a.find_parent("td")
        authors = ""
        if td is not None:
            divs = td.find_all("div", style=re.compile(r"padding-top:\s*2px"))
            if divs:
                authors = divs[0].get_text(strip=True)
        fn = pdf_map.get(number)
        arts.append({
            "number": number, "title": title, "authors": authors,
            "pdf_filename": fn,
            "pdf_url": f"{JKOM_BASE}/upload/{fn}" if fn else None,
            "kind": classify_kind(title, authors),
        })
    return arts


def ensure_issue_articles(year: int, vol: int, no: int, month: str = "",
                          allow_fetch: bool = True) -> list[dict]:
    """호의 논문 목록 — cache/issues 우선, 없으면 jkom_1960_1979_articles.json, 없으면 live 수집."""
    ISSUE_CACHE.mkdir(parents=True, exist_ok=True)
    cpath = ISSUE_CACHE / f"{year}_{vol}_{no}.json"
    if cpath.exists():
        return load_json(cpath)["articles"]

    arts = None
    src = None
    if CANDIDATES_JSON.exists():
        cand = load_json(CANDIDATES_JSON)
        key = f"{year}_{vol}_{no}"
        if key in cand and cand[key].get("articles"):
            arts = cand[key]["articles"]
            src = "jkom_1960_1979_articles.json"
            month = cand[key].get("month", month)
    if arts is None and CANDIDATES_JSON2.exists():
        cand2 = load_json(CANDIDATES_JSON2)
        key = f"{year}_{vol}_{no}"
        if key in cand2 and cand2[key].get("articles"):
            arts = cand2[key]["articles"]
            src = CANDIDATES_JSON2.name
            month = cand2[key].get("month", month)
    if arts is None and allow_fetch:
        arts = fetch_article_list_live(year, vol, no)
        src = "jkom.org live"
    if arts is None:
        raise RuntimeError(f"article list unavailable for {year}_{vol}_{no}")
    for a in arts:
        a.setdefault("kind", classify_kind(a.get("title", ""), a.get("authors", "")))
    save_json(cpath, {"year": year, "vol": vol, "no": no, "month": month,
                      "source": src, "fetched_at_kst": now_kst(), "articles": arts})
    return arts


def issue_articles_total(year: int, vol: int, no: int):
    cpath = ISSUE_CACHE / f"{year}_{vol}_{no}.json"
    if cpath.exists():
        return len(load_json(cpath)["articles"])
    return None


# --------------------------------------------------------------------------- #
# progress.json
# --------------------------------------------------------------------------- #
def recompute_progress(progress: dict) -> dict:
    articles = progress.get("articles", [])
    by_issue: dict[str, list[dict]] = {}
    for a in articles:
        iid = f"{a['year']}_{a['volume']}_{a['issue']}"
        by_issue.setdefault(iid, []).append(a)

    n_done = n_prog = n_todo = 0
    for iss in progress["issues"]:
        lst = by_issue.get(iss["id"], [])
        done_cnt = sum(1 for a in lst if a.get("status") in ("done", "text_only"))
        total = issue_articles_total(iss["year"], iss["volume"], iss["issue"])
        iss["articles_done"] = done_cnt
        iss["articles_total"] = total
        if done_cnt == 0:
            iss["status"] = "todo"
            n_todo += 1
        elif total is not None and done_cnt >= total:
            iss["status"] = "done"
            n_done += 1
        else:
            iss["status"] = "in_progress"
            n_prog += 1

    a_full = sum(1 for a in articles if a.get("status") == "done")
    a_text = sum(1 for a in articles if a.get("status") == "text_only")
    a_prog = sum(1 for a in articles if a.get("status") == "in_progress")
    # 품질 게이트 격리(needs_check)는 공개 목록에서 빠지므로 articles_total 에 넣지 않고 별도 집계한다.
    a_q = sum(1 for a in articles if a.get("status") == "needs_check")
    progress["total_issues"] = len(progress["issues"])
    progress["stats"] = {
        "total_issues": len(progress["issues"]),
        "issues_done": n_done,
        "issues_in_progress": n_prog,
        "issues_todo": n_todo,
        "articles_done": a_full,
        "articles_text_only": a_text,
        "articles_in_progress": a_prog,
        "articles_needs_check": a_q,
        "articles_total": a_full + a_text + a_prog,
    }
    progress["updated_at_kst"] = now_kst()
    return progress


def ensure_progress() -> dict:
    """progress.json 이 없으면 201호 전체 + 시범 파일럿(133·230)으로 초기화."""
    if PROGRESS_PATH.exists():
        return load_json(PROGRESS_PATH)

    issues = load_archive_issues()
    prog = {
        "schema": "jkom-archive-progress/v1",
        "created_at_kst": now_kst(),
        "updated_at_kst": now_kst(),
        "total_issues": len(issues),
        "issues": [{**it, "status": "todo", "articles_done": 0, "articles_total": None}
                   for it in issues],
        "articles": [],
    }

    # 기존 시범(133: 1963 1권4호 / 230: 1964 2권4호) JSON 연결
    if PILOT_ARCHIVE_DIR.exists():
        for p in sorted(PILOT_ARCHIVE_DIR.glob("*.json")):
            if p.name == "index.json":
                continue
            d = load_json(p)
            art = d.get("article", {})
            aid = art.get("id")
            if not aid:
                continue
            try:
                ensure_issue_articles(art["year"], art["volume"], art["issue"])
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] issue list fetch failed for pilot {aid}: {exc}")
            prog["articles"].append({
                "id": aid, "year": art["year"], "volume": art["volume"],
                "issue": art["issue"], "number": str(art.get("number", "")),
                "title": art.get("title", ""), "authors": art.get("authors", ""),
                "pdf_filename": art.get("pdf_filename", ""), "pdf_url": art.get("pdf_url", ""),
                "status": "text_only",
                "steps": {"parse": "done", "analyze": "done", "scripts": "skipped",
                          "tts": "skipped", "archive": "done"},
                "updated_at_kst": d.get("generated_at_kst") or now_kst(),
                "archive_json": f"data/articles/{aid}.json",
                "source": "old-paper-upstage-pilot (시범)",
            })

    recompute_progress(prog)
    save_json(PROGRESS_PATH, prog)
    return prog


def upsert_article_progress(progress: dict, entry: dict) -> None:
    arts = progress.setdefault("articles", [])
    for i, a in enumerate(arts):
        if a["id"] == entry["id"]:
            arts[i] = {**a, **entry}
            break
    else:
        arts.append(entry)
    recompute_progress(progress)
    save_json(PROGRESS_PATH, progress)


# --------------------------------------------------------------------------- #
# solar-pro4 프롬프트 · 스키마
# --------------------------------------------------------------------------- #
RESTORE_SYSTEM = (
    "당신은 1960년대 대한한의학회지(구논문)를 전산화하는 한의학 사료 편집 보조자입니다. "
    "입력은 Upstage document-parse(enhanced, 300dpi) OCR로 뽑아 좌표 기반으로 읽기순서를 복원한 원문이며, "
    "세로쓰기·국한문 혼용 원본이라 오탈자·판독 오류·글자 누락이 있을 수 있습니다. 규칙: "
    "1) 원문에 없는 내용은 절대 지어내지 마십시오. 근거가 약한 판독은 [?]로 표시하고 review_candidates에 적으십시오. "
    "2) original_corrected는 OCR 원문을 문맥·한의학 상식에 비추어 교정한 원문(국한문 원문 표기 유지)이며, "
    "교정한 부분은 ocr_corrections 배열에 모두 기록하십시오(의미 있는 교정만, 최대 40건, 각 항목은 간결하게). "
    "3) review_candidates에는 사람이 꼭 확인할 오탈자·판독 불명·처방 약재명·인용 출처·지면번호 등을 "
    "위치와 함께 적으십시오(최대 20건, 각 항목은 간결하게). "
    "4) '=== page N ===' 와 [HEADER]/[FOOTER] 표시는 OCR 구조 표시이므로 본문에 넣지 마십시오. "
    "5) 원문 전체를 빠짐없이 한 번에 출력하십시오(요약·발췌 금지)."
)

RESTORE_SCHEMA = {
    "type": "object",
    "properties": {
        "original_corrected": {"type": "string",
                               "description": "OCR 원문을 교정한 국한문 원문 전문(문단 구분 포함)"},
        "ocr_corrections": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"ocr": {"type": "string"}, "corrected": {"type": "string"},
                               "reason": {"type": "string"}},
                "required": ["ocr", "corrected", "reason"], "additionalProperties": False,
            },
        },
        "review_candidates": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"location": {"type": "string"}, "issue": {"type": "string"},
                               "detail": {"type": "string"}},
                "required": ["location", "issue", "detail"], "additionalProperties": False,
            },
        },
    },
    "required": ["original_corrected", "ocr_corrections", "review_candidates"],
    "additionalProperties": False,
}

# --- restore 청크 분할 정책 (긴 원문: ReadTimeout·finish_reason=length 방지) -----------
RESTORE_CHUNK_MAX_CHARS = 2400      # 청크당 최대 OCR 글자 수(공백 포함). 6,000자 논문 ≈ 3청크
RESTORE_CHUNK_MIN_CHARS = 600       # finish_reason=length 로 더 쪼갤 때 최소 청크 크기
RESTORE_CHUNK_MAX_DEPTH = 4         # length 초과 시 분할 재시도 최대 깊이
RESTORE_CHUNK_TIMEOUT_SEC = 300     # 청크 1회 solar 호출 타임아웃(초)
RESTORE_SINGLE_TIMEOUT_SEC = 360    # 단일 청크(짧은 원문) 호출 타임아웃(초)
RESTORE_CHUNK_MAX_TOKENS = 16000
ANALYZE_TIMEOUT_SEC = 360           # translate·scripts solar 호출 타임아웃(초) — 긴 논문 대비 여유

RESTORE_CHUNK_SYSTEM = (
    RESTORE_SYSTEM
    + " 6) 이번 입력은 전체 원문의 일부(청크)일 수 있습니다. 그 경우 주어진 청크의 원문만 빠짐없이 교정·출력하고 "
      "다른 청크의 내용을 추측해 덧붙이지 마십시오. ocr_corrections는 최대 40건, review_candidates는 최대 20건을 넘기지 마십시오."
)

TRANSLATE_SYSTEM = (
    "당신은 1960년대 대한한의학회지(구논문) 국한문 원문을 현대 한국어로 번역하는 한의학 번역가입니다. 규칙: "
    "1) 원문의 모든 문단을 빠짐없이 번역하십시오(요약·발췌 금지). 원문에 없는 내용을 지어내지 마십시오. "
    "2) 원문 문단 흐름을 그대로 살리고 의역은 최소화하십시오. 판독이 불확실한 부분은 [?]를 유지하십시오. "
    "3) summary는 핵심 요약 5~10줄(한국어)입니다. "
    "4) 제목·저자·소제목도 자연스러운 현대 한국어로 옮기되 고유명사·처방명·약재명은 한글(한자 병기 가능)로 유지하십시오."
)

TRANSLATE_SCHEMA = {
    "type": "object",
    "properties": {
        "modern_translation": {"type": "string", "description": "현대 한국어 국역 전문"},
        "summary": {"type": "string", "description": "핵심 요약 5~10줄"},
    },
    "required": ["modern_translation", "summary"],
    "additionalProperties": False,
}

SCRIPTS_SYSTEM = (
    "당신은 1960년대 대한한의학회지 구논문을 소개하는 한국어 오디오 콘텐츠 작가입니다. "
    "제공된 현대어 국역과 핵심 요약만을 근거로, 실제 음성 합성(TTS)에 그대로 넣을 대본을 쓰십시오. 규칙: "
    "1) 국역·요약에 없는 사실을 지어내지 마십시오. 모르면 언급하지 말고 생략하십시오. "
    "2) 대본은 한글만 씁니다. 한자어는 읽는 소리대로 한글로 적습니다(예: 灼藥→작약, 甘草→감초, 臟躁症→장조증). "
    "한자·영문 약자·마크다운·이모지·기호(★, →, #, *, [ ] 등)를 쓰지 않습니다. "
    "3) narration_script: 1인 화자가 청취자에게 차분히 설명하는 대본. "
    "분량은 한글 600~800자(공백 포함, 약 1.7~2.3분 분량)로 맞춥니다. 도입 1~2문장, 핵심 내용 4~6문장, 마무리 1문장. "
    "쉬운 현대어로 풀고, 어려운 한의학 용어는 소리 나는 한글 뒤에 짧은 괄호 풀이를 붙입니다(예: 장조증, 즉 히스테리). "
    "'안녕하세요' 같은 인사말·자기소개·과장·추측은 넣지 않습니다. "
    "4) dialogue_script: 라디오 진행자 '진행자'와 한의학 전문가 '전문가' 두 사람의 대담. "
    "발화는 정확히 14~16개(진행자와 전문가가 번갈아 말함), 한 발화는 55~90자(1~2문장)로 씁니다. "
    "전체 한글은 950~1300자(약 2.7~3.8분 분량)로 맞추고, 절대 1400자를 넘기지 마십시오. "
    "진행자가 청취자를 대신해 묻고 전문가가 국역·요약을 근거로 쉽게 답합니다. "
    "인사와 소개로 시작해 3~4개 주제를 오가고 마무리 인사로 끝냅니다. 자연스러운 구어체로 쓰고 같은 말을 반복하지 않습니다. "
    "5) speaker 값은 반드시 '진행자' 또는 '전문가' 중 하나만 씁니다. "
    "6) 괄호 안에는 짧은 풀이만 넣고 괄호 안에 한자를 넣지 않습니다."
)

SCRIPTS_SCHEMA = {
    "type": "object",
    "properties": {
        "podcast_title": {"type": "string", "description": "2인 대담 회차 제목(한국어, 간결)"},
        "narration_script": {"type": "string",
                             "description": "1인 화자 내레이션 대본(한글만, 약 1.5~2.5분)"},
        "dialogue_script": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"speaker": {"type": "string", "enum": ["진행자", "전문가"]},
                               "text": {"type": "string"}},
                "required": ["speaker", "text"], "additionalProperties": False,
            },
        },
    },
    "required": ["podcast_title", "narration_script", "dialogue_script"],
    "additionalProperties": False,
}

HANGUL_FIX_SCHEMA = {
    "type": "object",
    "properties": {
        "narration_script": {"type": "string"},
        "dialogue_script": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"speaker": {"type": "string", "enum": ["진행자", "전문가"]},
                               "text": {"type": "string"}},
                "required": ["speaker", "text"], "additionalProperties": False,
            },
        },
    },
    "required": ["narration_script", "dialogue_script"],
    "additionalProperties": False,
}


def _meta_block(meta: dict, pages: int | None = None) -> str:
    s = (f"[기사 메타데이터]\n- 게재번호: {meta['number']}\n- 연도: {meta['year']}년\n"
         f"- 권호: {meta['volume']}권 {meta['issue']}호\n- 제목: {meta['title']}\n"
         f"- 저자: {meta['authors']}\n- 원본 파일: {meta['pdf_filename']}")
    if pages:
        s += f" ({pages}쪽)"
    return s


# --------------------------------------------------------------------------- #
# 단계별 실행
# --------------------------------------------------------------------------- #
_PAGE_MARK_RE = re.compile(r"^\s*(===\s*page\s*\d+\s*===|\[HEADER\].*|\[FOOTER\].*)\s*$")


def clean_page_markers(text: str) -> str:
    """solar 출력에 섞여 남은 OCR 구조 표시(=== page N ===, [HEADER], [FOOTER]) 줄을 제거한다."""
    lines = [ln for ln in (text or "").splitlines() if not _PAGE_MARK_RE.match(ln)]
    return "\n".join(lines).strip()


def _norm_txt(t: str) -> str:
    return re.sub(r"\s+", "", t or "")


def _dark_bands(pdf_page, y_lo: float, y_hi: float, min_gap: float = 0.006,
                min_height: float = 0.03) -> list[tuple[float, float]]:
    """페이지 렌더(100dpi 그레이스케일)의 행별 잉크 비율로 텍스트 띠(수평 블록) 구간을 찾는다.

    띠 사이의 빈 간격(min_gap, 페이지높이 0.6% 이상)에서만 분할한다 — 세로쓰기 띠 안의
    1~2px 잔틈(행 사이)으로는 나눠지지 않는다."""
    import numpy as np
    import pymupdf as fitz
    pix = pdf_page.get_pixmap(dpi=100, colorspace=fitz.csGRAY)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    dark = (arr < 128).mean(axis=1) >= 0.01
    H = pix.height
    i0 = max(0, int(y_lo * H))
    i1 = min(H, int(y_hi * H))
    bands = []
    start = last_dark = None
    for i in range(i0, i1):
        if dark[i]:
            if start is None:
                start = i
            last_dark = i
        elif start is not None and (i - last_dark) / H >= min_gap:
            if (last_dark + 1 - start) / H >= min_height:
                bands.append((round(start / H, 3), round((last_dark + 1) / H, 3)))
            start = None
    if start is not None and (last_dark + 1 - start) / H >= min_height:
        bands.append((round(start / H, 3), round((last_dark + 1) / H, 3)))
    return bands


def rescue_missing_bands(parse_data: dict, pdf_path: Path, workdir: Path, log) -> list[dict]:
    """document-parse가 통째로 놓친 가로 띠를 찾아 그 띠만 300dpi로 크롭해 다시 판독·병합한다.

    - 결손 띠 감지: layout.detect_missing_band_regions (엘리먼트가 거의 없는 가로 띠)
    - 띠 분할: 크롭 전 페이지의 행 잉크 비율(_dark_bands)로 잉크 띠를 따로 자른다
      (두 띠를 한 크롭으로 넣으면 아래 띠가 잘려 일부만 판독되는 사례가 있어 띠별 크롭).
    - 좌표: 크롭 정규좌표 → 원래 페이지 정규좌표로 환산. 크롭 안에 있던 기존 엘리먼트는 교체.
    - 중복 정리: 겹치는 위치에서 한 글자가 다른 글자에 포함되면 짧은 쪽을 버린다(제목 중복 등).
    """
    import pymupdf as fitz
    els = parse_data.get("elements", [])
    if not els:
        return []
    pages = sorted(set(e["page"] for e in els))
    doc = fitz.open(str(pdf_path))
    rescues: list[dict] = []
    next_id = max(e["id"] for e in els) + 1

    for p in pages:
        regions = layout_mod.detect_missing_band_regions(els, p)
        if not regions:
            continue
        pg = doc[p - 1]
        W, H = pg.rect.width, pg.rect.height
        zone_lo = max(0.085, min(r[0] for r in regions) - 0.03)
        zone_hi = min(0.945, max(r[1] for r in regions) + 0.03)
        bands = _dark_bands(pg, zone_lo, zone_hi)
        log.info("[A-rescue] p%d 결손 띠 %s → 잉크 띠 %s", p, regions, bands)
        for bi, (by0, by1) in enumerate(bands):
            ya = max(0.08, round(by0 - 0.008, 3))
            yb = min(0.95, round(by1 + 0.008, 3))
            if not any(not (r[1] < ya or r[0] > yb) for r in regions):
                continue
            clip = fitz.Rect(0, H * ya, W, H * yb)
            pix = pg.get_pixmap(dpi=300, clip=clip)
            stamp = f"rescue_p{p}_band{bi}"
            png = workdir / f"{stamp}.png"
            pix.save(str(png))
            outjson = workdir / f"{stamp}_parse.json"
            log.info("    밴드 y %.3f~%.3f 크롭 재판독 (%d×%d px)", ya, yb, pix.width, pix.height)
            rdata = upstage_client.document_parse_image_enhanced(png, outjson)
            append_api_log({"at": now_kst(), "article_dir": workdir.name, "step": "parse.rescue",
                            "model": "document-parse", "response_model": rdata.get("model"),
                            "elapsed_sec": (rdata.get("_meta") or {}).get("elapsed_sec"),
                            "usage": rdata.get("usage")})
            kept = []
            removed = 0
            for e in els:
                if e.get("page") == p:
                    _, ey0, _, ey1 = layout_mod.el_bbox(e)
                    if ya <= (ey0 + ey1) / 2 <= yb:
                        removed += 1
                        continue
                kept.append(e)
            els = kept
            added = 0
            for re_ in rdata.get("elements", []):
                new = json.loads(json.dumps(re_))
                new["id"] = next_id
                next_id += 1
                new["page"] = p
                new["coordinates"] = [
                    {"x": c["x"], "y": round(ya + c["y"] * (yb - ya), 5)} for c in re_["coordinates"]]
                for w in new.get("words") or []:
                    w["coordinates"] = [
                        {"x": c["x"], "y": round(ya + c["y"] * (yb - ya), 5)} for c in w["coordinates"]]
                els.append(new)
                added += 1
            rescues.append({"page": p, "band_y": [ya, yb], "removed_elements": removed,
                            "rescued_elements": added, "file": stamp})

    def _overlap_ratio(a, b):
        ax0, ay0, ax1, ay1 = layout_mod.el_bbox(a)
        bx0, by0, bx1, by1 = layout_mod.el_bbox(b)
        ix = max(0.0, min(ax1, bx1) - max(ax0, bx0))
        iy = max(0.0, min(ay1, by1) - max(ay0, by0))
        inter = ix * iy
        if inter <= 0:
            return 0.0
        amin = max(1e-9, min((ax1 - ax0) * (ay1 - ay0), (bx1 - bx0) * (by1 - by0)))
        return inter / amin

    els_sorted = sorted(els, key=lambda e: -len(_norm_txt(e.get("content", {}).get("text", ""))))
    final = []
    dropped = 0
    for e in els_sorted:
        nt = _norm_txt(e.get("content", {}).get("text", ""))
        dup = False
        if nt:
            for f in final:
                if e.get("page") == f.get("page") and _overlap_ratio(e, f) >= 0.5:
                    ft = _norm_txt(f.get("content", {}).get("text", ""))
                    if ft and (nt in ft or ft in nt):
                        dup = True
                        break
        if dup:
            dropped += 1
            continue
        final.append(e)

    if rescues:
        parse_data["elements"] = sorted(final, key=lambda e: (e["page"], e["id"]))
        parse_data.setdefault("_meta", {})["rescue"] = rescues
        log.info("[A-rescue] 복구 완료: %d개 밴드 · 중복 정리 %d", len(rescues), dropped)
    return rescues


def detect_pdf_type(pdf_path: Path, log) -> tuple[str, dict]:
    """PDF 타입 판별 (텍스트레이어 vs 스캔본).

    반환: ("text_layer", {meta}) | ("scan", {meta})
    - 텍스트레이어: 첫 3페이지 평균 추출 가능 텍스트 >= 50자/페이지
    - 스캔본: 추출 텍스트 < 50자/페이지 (OCR 필수)
    """
    import pymupdf as fitz
    try:
        doc = fitz.open(str(pdf_path))
        total_chars = 0
        sample_pages = min(3, doc.page_count)

        for i in range(sample_pages):
            text = doc[i].get_text()
            total_chars += len(text)

        avg_chars_per_page = total_chars // max(sample_pages, 1)
        pdf_type = "text_layer" if avg_chars_per_page >= 50 else "scan"

        meta = {
            "sample_pages": sample_pages,
            "total_chars_sampled": total_chars,
            "avg_chars_per_page": avg_chars_per_page,
            "pdf_type": pdf_type,
        }
        log.info("[PDF-type] %s: %s (%d자/페이지)", pdf_path.name, pdf_type, avg_chars_per_page)
        return pdf_type, meta
    except Exception as e:
        log.warning("[PDF-type] 판별 실패 %s, 스캔본으로 간주: %s", pdf_path.name, e)
        return "scan", {"error": str(e), "pdf_type": "scan"}


def step_parse(pdf_path: Path, workdir: Path, log) -> dict:
    log.info("[A] document-parse enhanced(300dpi) 호출: %s", pdf_path.name)
    data = upstage_client.document_parse_enhanced(pdf_path, workdir)
    m = data.get("_meta", {})
    append_api_log({"at": now_kst(), "article_dir": workdir.name, "step": "parse",
                    "model": "document-parse", "response_model": m.get("response_model"),
                    "elapsed_sec": m.get("elapsed_sec"), "usage": data.get("usage")})
    rescues = rescue_missing_bands(data, pdf_path, workdir, log)
    save_json(workdir / "document_parse_merged.json", data)
    layout_result = layout_mod.analyze_parse(data)
    layout_result["rescue"] = rescues
    save_json(workdir / "layout_analysis.json", layout_result)
    (workdir / "ocr_reading_order.txt").write_text(layout_result["ocr_reading_order"],
                                                    encoding="utf-8")
    for pg in layout_result["pages"]:
        log.info("    p%s: els=%s words=%s orient=%s(%s) bands=%s order_match=%s",
                 pg["page"], pg["element_count"], pg["word_count"],
                 pg["orientation"]["script"], pg["orientation"].get("decision_basis"),
                 pg["band_count"], pg["model_order_matches_coordinate_order"])
    log.info("    OCR 복원 텍스트 %d자", len(layout_result["ocr_reading_order"]))
    return {"meta": m, "usage": data.get("usage"), "response_model": data.get("model"),
            "rescue": rescues}


_PAGE_MARK_LINE_RE = re.compile(r"^\s*===\s*page\s+\d+\s*===\s*$")


def _split_page_text_by_size(page_text: str, max_chars: int) -> list[str]:
    """한 페이지(=== page N === 시작)를 max_chars 이하 조각으로 나눈다.

    문단(빈 줄) 경계 우선, 문단이 너무 길면 줄 경계, 줄이 너무 길면 문자 경계로 자른다.
    각 조각에는 페이지 표시 줄을 다시 붙여 solar 가 어느 페이지인지 알 수 있게 한다.
    """
    lines = page_text.splitlines()
    marker = lines[0].strip() if lines and _PAGE_MARK_LINE_RE.match(lines[0]) else ""
    body = lines[1:] if marker else lines
    limit = max(200, max_chars - ((len(marker) + 1) if marker else 0))

    # 1) 문단 단위 블록 (빈 줄로 구분)
    blocks: list[str] = []
    cur: list[str] = []
    for ln in body:
        if ln.strip() == "":
            if cur:
                blocks.append("\n".join(cur))
                cur = []
        else:
            cur.append(ln)
    if cur:
        blocks.append("\n".join(cur))

    # 2) 한 블록이 limit 보다 길면 줄 단위로, 한 줄이 limit 보다 길면 문자 단위로 쪼갠다.
    units: list[str] = []
    for b in blocks:
        if len(b) <= limit:
            units.append(b)
            continue
        subs: list[str] = []
        cur_line: list[str] = []
        cur_len = 0
        for ln in b.splitlines():
            if len(ln) > limit:
                if cur_line:
                    subs.append("\n".join(cur_line))
                    cur_line, cur_len = [], 0
                for k in range(0, len(ln), limit):
                    subs.append(ln[k:k + limit])
                continue
            if cur_len + len(ln) + 1 > limit and cur_line:
                subs.append("\n".join(cur_line))
                cur_line, cur_len = [], 0
            cur_line.append(ln)
            cur_len += len(ln) + 1
        if cur_line:
            subs.append("\n".join(cur_line))
        units.extend(subs)

    # 3) 단위들을 그리디로 묶어 limit 이하 조각으로.
    pieces: list[str] = []
    cur_units: list[str] = []
    cur_len = 0
    for u in units:
        add = len(u) + (2 if cur_units else 0)  # 문단 사이 빈 줄
        if cur_units and cur_len + add > limit:
            pieces.append("\n\n".join(cur_units))
            cur_units, cur_len = [u], len(u)
        else:
            cur_units.append(u)
            cur_len += add
    if cur_units:
        pieces.append("\n\n".join(cur_units))

    if marker:
        return [f"{marker}\n{p}" for p in pieces if p.strip()]
    return [p for p in pieces if p.strip()]


def split_ocr_chunks(ocr_text: str, max_chars: int = RESTORE_CHUNK_MAX_CHARS) -> list[str]:
    """OCR 읽기순서 텍스트를 restore 용 청크 목록으로 분할.

    - 페이지 경계(`=== page N ===`)를 우선 존중해 페이지들을 max_chars 이하로 묶는다.
    - 한 페이지가 max_chars 보다 길면 그 페이지 안에서 문단/줄/문자 경계로 쪼갠다.
    - 원문 전체가 max_chars 이하이면 [원문 그대로] 1개(기존 단일 호출과 동일).
    """
    text = ocr_text or ""
    if len(text) <= max_chars:
        return [text]

    blocks: list[str] = []
    cur: list[str] = []
    for ln in text.splitlines():
        if _PAGE_MARK_LINE_RE.match(ln) and cur:
            blocks.append("\n".join(cur).strip("\n"))
            cur = [ln]
        else:
            cur.append(ln)
    if cur:
        blocks.append("\n".join(cur).strip("\n"))

    units: list[str] = []
    for b in blocks:
        if not b.strip():
            continue
        if len(b) <= max_chars:
            units.append(b)
        else:
            units.extend(_split_page_text_by_size(b, max_chars))

    chunks: list[str] = []
    cur_units: list[str] = []
    cur_len = 0
    for u in units:
        add = len(u) + (2 if cur_units else 0)  # 블록 사이 "\n\n"
        if cur_units and cur_len + add > max_chars:
            chunks.append("\n\n".join(cur_units))
            cur_units, cur_len = [u], len(u)
        else:
            cur_units.append(u)
            cur_len += add
    if cur_units:
        chunks.append("\n\n".join(cur_units))
    return chunks


def _sum_usage(usages: list) -> dict | None:
    total: dict = {}
    for u in usages:
        if not isinstance(u, dict):
            continue
        for k, v in u.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                total[k] = total.get(k, 0) + v
    return total or None


def merge_restore_results(results: list[dict]) -> dict:
    """청크별 restore 결과 목록 → 하나의 restore 결과로 병합.

    각 항목: {"analysis": {"original_corrected", "ocr_corrections", "review_candidates"}, "meta": {...}}.
    """
    texts: list[str] = []
    corrections: list = []
    reviews: list = []
    for r in results:
        a = r.get("analysis") or {}
        t = clean_page_markers(a.get("original_corrected") or "")
        if t:
            texts.append(t)
        corrections.extend(a.get("ocr_corrections") or [])
        reviews.extend(a.get("review_candidates") or [])
    merged_analysis = {
        "original_corrected": "\n\n".join(texts),
        "ocr_corrections": corrections,
        "review_candidates": reviews,
    }
    metas = [r.get("meta") or {} for r in results]
    first = dict(metas[0]) if metas else {}
    try:
        elapsed = round(sum(float(m.get("elapsed_sec") or 0) for m in metas), 2)
    except (TypeError, ValueError):
        elapsed = None
    try:
        attempts = sum(int(m.get("attempts") or 1) for m in metas)
    except (TypeError, ValueError):
        attempts = None
    merged_meta = {
        **first,
        "elapsed_sec": elapsed,
        "usage": _sum_usage([m.get("usage") for m in metas]),
        "finish_reason": ("stop" if all(m.get("finish_reason") == "stop" for m in metas)
                          else [m.get("finish_reason") for m in metas]),
        "attempts": attempts,
        "chunks": len(results),
        "chunk_meta": [
            {k: m.get(k) for k in ("response_model", "elapsed_sec", "usage", "finish_reason",
                                   "attempts", "max_tokens")}
            for m in metas
        ],
    }
    return {"analysis": merged_analysis, "meta": merged_meta}


def _restore_chunk_user_prompt(meta: dict, page_count: int, chunk_text: str,
                               idx: int, total: int) -> str:
    return (
        _meta_block(meta, page_count) + "\n\n"
        f"[OCR 추출 원문 — 청크 {idx}/{total}] (전체 원문을 나눈 일부입니다)\n" + chunk_text + "\n\n"
        "위 청크 원문만 빠짐없이 교정해 지정된 JSON 스키마에 맞는 JSON 객체 하나만 출력하십시오. "
        "original_corrected에는 이 청크의 원문만, ocr_corrections·review_candidates에는 이 청크 범위의 항목만 "
        "기록하고, ocr_corrections 최대 40건·review_candidates 최대 20건을 넘기지 마십시오."
    )


def _restore_chunk_cache_path(workdir: Path, chunk_text: str) -> Path:
    digest = hashlib.sha1(chunk_text.encode("utf-8")).hexdigest()[:12]
    return workdir / f"solar_restore_chunk_{digest}.json"


def _restore_one_chunk(meta: dict, page_count: int, chunk_text: str, workdir: Path, log,
                       label: str, idx: int, total: int, depth: int = 0) -> dict:
    """단일 청크 restore 호출. finish_reason=length 면 반으로 쪼개 재귀 재시도.

    성공한 청크 결과는 chunk 텍스트 해시 이름으로 캐시해 타임아웃 후 재실행 때 재사용한다.
    반환: {"analysis": ..., "meta": ...}.
    """
    cache_path = _restore_chunk_cache_path(workdir, chunk_text)
    if cache_path.exists():
        try:
            cached = load_json(cache_path)
            if cached.get("analysis") and cached.get("meta"):
                log.info("    restore 청크 %s 캐시 재사용 (%d자)", label, len(chunk_text))
                return cached
        except Exception:  # noqa: BLE001
            log.warning("    restore 청크 캐시 파일 손상 — 무시하고 재호출: %s", cache_path.name)

    raw_path = workdir / f"solar_restore_raw_chunk_{label.replace('/', '-')}.json"
    user_restore = _restore_chunk_user_prompt(meta, page_count, chunk_text, idx, total)
    try:
        r1 = upstage_client.solar_json(
            RESTORE_CHUNK_SYSTEM, user_restore, RESTORE_SCHEMA, "jkom_restore",
            raw_path, max_tokens=RESTORE_CHUNK_MAX_TOKENS, timeout=RESTORE_CHUNK_TIMEOUT_SEC)
    except (upstage_client.SolarLengthExceeded, upstage_client.SolarParseError) as exc:
        # finish_reason=length 뿐 아니라, 모델이 finish_reason=stop 인데도 JSON을 중간에서 잘라
        # 반환(Unterminated string 등)하는 사례도 같은 논리로 더 작은 청크로 쪼개 재시도한다.
        # (재시도가 모두 파싱 실패하면 solar_json 이 SolarParseError 를 올린다.)
        if len(chunk_text) <= RESTORE_CHUNK_MIN_CHARS or depth >= RESTORE_CHUNK_MAX_DEPTH:
            raise
        is_length = isinstance(exc, upstage_client.SolarLengthExceeded)
        reason = "finish_reason=length" if is_length else "JSON 파싱 실패"
        log.warning("    restore 청크 %s (%d자) %s → 더 작게 분할 재시도 (depth %d)",
                    label, len(chunk_text), reason, depth + 1)
        sub = split_ocr_chunks(chunk_text, max_chars=max(RESTORE_CHUNK_MIN_CHARS, len(chunk_text) // 2))
        if len(sub) <= 1:
            half = max(RESTORE_CHUNK_MIN_CHARS, len(chunk_text) // 2)
            sub = [chunk_text[:half], chunk_text[half:]]
        results = []
        for k, sc in enumerate(sub, 1):
            results.append(_restore_one_chunk(meta, page_count, sc, workdir, log,
                                              f"{label}.{k}", k, len(sub), depth + 1))
        merged = merge_restore_results(results)
        append_api_log({"at": now_kst(), "article_dir": workdir.name,
                        "step": ("analyze.restore.length_split" if is_length else "analyze.restore.parse_split"),
                        "label": label, "from_chars": len(chunk_text), "to_chunks": len(sub),
                        "usage": getattr(exc, "usage", None)})
        save_json(cache_path, merged)
        return merged

    append_api_log({"at": now_kst(), "article_dir": workdir.name, "step": "analyze.restore.chunk",
                    "label": label, "chars": len(chunk_text),
                    "model": "solar-pro4", "response_model": r1["meta"].get("response_model"),
                    "elapsed_sec": r1["meta"].get("elapsed_sec"), "usage": r1["meta"].get("usage"),
                    "finish_reason": r1["meta"].get("finish_reason"),
                    "attempts": r1["meta"].get("attempts")})
    restore = r1["parsed"]
    # solar가 OCR 구조 표시를 본문에 남기는 경우가 있어(지시 위반) 제거한다.
    restore["original_corrected"] = clean_page_markers(restore["original_corrected"])
    pack = {"analysis": restore, "meta": r1["meta"]}
    save_json(cache_path, pack)
    log.info("    restore 청크 %s: %d자 → %d자 · 교정 %d건 · 검수 %d건 · %ss (시도 %s)",
             label, len(chunk_text), len(restore["original_corrected"]),
             len(restore.get("ocr_corrections") or []), len(restore.get("review_candidates") or []),
             r1["meta"].get("elapsed_sec"), r1["meta"].get("attempts"))
    return pack


def step_text_layer_summarize(pdf_path: Path, workdir: Path, log) -> dict:
    """텍스트레이어 PDF용 간단 처리: 원문 추출 + 요약 생성 (OCR/교정 생략).

    - PyMuPDF로 모든 페이지 텍스트 추출
    - solar-pro4로 요약만 생성 (원문 교정·번역 단계 생략)
    - 반환: {"summary": str, "source": "text_layer"}
    """
    import pymupdf as fitz

    log.info("[TEXT-LAYER] PDF에서 텍스트 추출: %s", pdf_path.name)
    try:
        doc = fitz.open(str(pdf_path))
        full_text = ""
        for page_num in range(len(doc)):
            full_text += doc[page_num].get_text() + "\n"
        doc.close()

        full_text = full_text.strip()
        if not full_text:
            log.warning("[TEXT-LAYER] 추출 텍스트 없음, 빈 요약 반환")
            return {"summary": "", "source": "text_layer", "extracted_chars": 0}

        log.info("[TEXT-LAYER] 텍스트 추출 완료: %d자", len(full_text))

        # solar-pro4로 요약 생성 (간단한 요약 프롬프트)
        log.info("[TEXT-LAYER] solar-pro4 요약 생성 중 (입력 %d자)", len(full_text))
        user_prompt = (
            "[원문 — 국한문]\n" + full_text[:8000].strip() + "\n\n"
            "위 내용을 300자 이내 한국어 요약으로 작성하세요."
        )
        # solar-pro4 API 직접 호출 (json_schema 없이 일반 텍스트 응답)
        r = upstage_client._solar_text_simple(
            system_prompt="전문 의학 논문 요약 전문가입니다.",
            user_prompt=user_prompt,
            response_path=workdir / "text_layer_summary_raw.txt",
            max_tokens=800,
            timeout=ANALYZE_TIMEOUT_SEC,
        )
        summary = r.get("response", "").strip()
        if not summary:
            summary = full_text[:300]

        save_json(workdir / "text_layer_analysis.json", {
            "summary": summary,
            "extracted_chars": len(full_text),
            "source": "text_layer",
        })
        log.info("    요약 완료: %d자", len(summary))
        return {"summary": summary, "source": "text_layer", "extracted_chars": len(full_text)}

    except Exception as e:
        log.error("[TEXT-LAYER] 처리 실패: %s", e)
        raise


def _step_text_layer_parse(pdf_path: Path, workdir: Path, log) -> dict:
    """텍스트레이어 PDF → document-parse 호출 없이 중간 산출물 생성.

    ocr_reading_order.txt, layout_analysis.json, document_parse_merged.json(플레이스홀더) 생성.
    반환: layout_result dict (layout_analysis.json 과 동일 구조)
    """
    import pymupdf as fitz

    log.info("[A-TL] 텍스트레이어 직접 추출(PyMuPDF): %s", pdf_path.name)
    doc = fitz.open(str(pdf_path))
    page_count = doc.page_count

    ocr_parts: list[str] = []
    pages_out: list[dict] = []
    for i in range(page_count):
        page_text = doc[i].get_text()
        ocr_parts.append(f"=== page {i + 1} ===\n{page_text}")
        pages_out.append({
            "page": i + 1,
            "element_count": 0,
            "word_count": len(page_text.split()),
            "band_count": 1,
            "bands": [{"band": 1, "y0": 0.0, "y1": 1.0, "element_ids": []}],
            "orientation": {
                "script": "horizontal",
                "decision_basis": "text_layer",
                "col_neighbors_avg": None,
                "row_neighbors_avg": None,
                "element_tall_ratio": None,
            },
            "model_order_matches_coordinate_order": True,
        })
    doc.close()

    ocr_text = "\n".join(ocr_parts)
    (workdir / "ocr_reading_order.txt").write_text(ocr_text, encoding="utf-8")

    layout_result: dict = {
        "schema": "jkom-layout-analysis/v1",
        "source": "text_layer",
        "pages": pages_out,
        "elements": [],
        "ocr_reading_order": ocr_text,
        "ocr_markdown_raw": ocr_text,
        "rescue": [],
    }
    save_json(workdir / "layout_analysis.json", layout_result)

    # document_parse_merged.json 플레이스홀더 — parse_data._meta, parse_data.usage 를 읽는 코드와 호환
    save_json(workdir / "document_parse_merged.json", {
        "model": "text_layer",
        "elements": [],
        "_meta": {
            "source": "text_layer",
            "mode": "text_extraction",
            "dpi": 0,
            "elapsed_sec": 0.0,
            "fetched_at_kst": now_kst(),
            "requested_model": "text_layer",
            "response_model": "text_layer",
        },
    })
    log.info("[A-TL] 완료: %d페이지, ocr_text %d자", page_count, len(ocr_text))
    return layout_result


def _step_text_layer_restore(pdf_path: Path, workdir: Path, log) -> dict:
    """텍스트레이어 PDF → solar_restore.json + analysis.json + analysis_meta.json 생성.

    step_text_layer_summarize()로 요약(Solar API 1회)을 생성하고,
    추출 텍스트를 original_corrected + modern_translation 으로 직접 사용한다.
    text_layer_analysis.json 이 이미 존재하면 API 재호출을 생략한다.
    반환: analysis dict
    """
    _page_re = re.compile(r"=== page \d+ ===\n?")

    # parse 단계에서 생성된 ocr_reading_order.txt 에서 풀 텍스트 추출
    ocr_text = (workdir / "ocr_reading_order.txt").read_text(encoding="utf-8")
    full_text = _page_re.sub("", ocr_text).strip()

    # text_layer_analysis.json 이 이미 있으면 API 재호출 생략
    tl_path = workdir / "text_layer_analysis.json"
    if tl_path.exists():
        tl_data = load_json(tl_path)
        summary = tl_data.get("summary", full_text[:300])
        log.info("[B-1-TL] text_layer_analysis.json 캐시 재사용 (summary %d자)", len(summary))
    else:
        tl_result = step_text_layer_summarize(pdf_path, workdir, log)
        summary = tl_result.get("summary", full_text[:300])

    restore_analysis: dict = {
        "original_corrected": full_text,
        "ocr_corrections": [],
        "review_candidates": [],
    }
    save_json(workdir / "solar_restore.json", {
        "analysis": restore_analysis,
        "meta": {"source": "text_layer", "elapsed_sec": 0.0,
                 "response_model": None, "usage": None, "finish_reason": "text_layer"},
        "source": "text_layer",
    })

    analysis: dict = {
        "original_corrected": full_text,
        "ocr_corrections": [],
        "review_candidates": [],
        "modern_translation": full_text,
        "summary": summary,
    }
    save_json(workdir / "analysis.json", analysis)
    save_json(workdir / "analysis_meta.json", {
        "restore": {"source": "text_layer", "elapsed_sec": 0.0},
        "translate": {"source": "text_layer", "elapsed_sec": 0.0},
        "source": "text_layer",
    })
    log.info("[B-1,2-TL] 완료: original %d자 · summary %d자", len(full_text), len(summary))
    return analysis


def step_restore(meta: dict, workdir: Path, log, page_count: int) -> dict:
    """solar-pro4: ① 원문 교정안·검수 유의점 (긴 원문은 청크 분할 복구)."""
    ocr_text = (workdir / "ocr_reading_order.txt").read_text(encoding="utf-8")
    chunks = split_ocr_chunks(ocr_text, RESTORE_CHUNK_MAX_CHARS)
    if len(chunks) <= 1:
        # 기존 단일 호출 경로 (짧은 원문 — 동작·산출물 이름 동일)
        log.info("[B-1] solar-pro4 원문 교정·검수 유의점 (입력 %d자)", len(ocr_text))
        user_restore = (
            _meta_block(meta, page_count) + "\n\n"
            "[OCR 추출 원문 — 좌표 기반 읽기순서로 복원한 것]\n" + ocr_text + "\n\n"
            "위 원문을 바탕으로 지정된 JSON 스키마에 맞는 JSON 객체 하나만 출력하십시오."
        )
        r1 = upstage_client.solar_json(
            RESTORE_SYSTEM, user_restore, RESTORE_SCHEMA, "jkom_restore",
            workdir / "solar_restore_raw.json", max_tokens=16000,
            timeout=RESTORE_SINGLE_TIMEOUT_SEC)
        append_api_log({"at": now_kst(), "article_dir": workdir.name, "step": "analyze.restore",
                        "model": "solar-pro4", "response_model": r1["meta"].get("response_model"),
                        "elapsed_sec": r1["meta"].get("elapsed_sec"), "usage": r1["meta"].get("usage"),
                        "finish_reason": r1["meta"].get("finish_reason"),
                        "attempts": r1["meta"].get("attempts")})
        restore = r1["parsed"]
        # solar가 OCR 구조 표시를 본문에 남기는 경우가 있어(지시 위반) 제거한다.
        restore["original_corrected"] = clean_page_markers(restore["original_corrected"])
        save_json(workdir / "solar_restore.json", {"analysis": restore, "meta": r1["meta"]})
        log.info("    original_corrected %d자 · 교정 %d건 · 검수 유의점 %d건 · %ss",
                 len(restore["original_corrected"]), len(restore["ocr_corrections"]),
                 len(restore["review_candidates"]), r1["meta"]["elapsed_sec"])
        return restore

    log.info("[B-1] solar-pro4 원문 교정·검수 유의점 — 긴 원문 %d자 → %d청크 분할 복구 (청크≤%d자)",
             len(ocr_text), len(chunks), RESTORE_CHUNK_MAX_CHARS)
    results = []
    for i, ch in enumerate(chunks, 1):
        log.info("    청크 %d/%d (%d자) 시작", i, len(chunks), len(ch))
        results.append(_restore_one_chunk(meta, page_count, ch, workdir, log,
                                          f"{i}/{len(chunks)}", i, len(chunks)))
    merged = merge_restore_results(results)
    restore = merged["analysis"]
    meta_m = merged["meta"]
    # 병합 결과를 단일 호출과 같은 산출물 위치에 저장 (기존 재사용 분기와 호환)
    save_json(workdir / "solar_restore.json",
              {"analysis": restore, "meta": meta_m, "chunks": len(chunks)})
    append_api_log({"at": now_kst(), "article_dir": workdir.name, "step": "analyze.restore",
                    "model": "solar-pro4", "response_model": meta_m.get("response_model"),
                    "elapsed_sec": meta_m.get("elapsed_sec"), "usage": meta_m.get("usage"),
                    "finish_reason": meta_m.get("finish_reason"), "chunks": len(chunks)})
    log.info("    original_corrected %d자 · 교정 %d건 · 검수 유의점 %d건 · %d청크 · %ss",
             len(restore["original_corrected"]), len(restore["ocr_corrections"]),
             len(restore["review_candidates"]), len(chunks), meta_m.get("elapsed_sec"))
    return restore


def _translate_one_chunk(text: str, label: str, meta: dict, page_count: int,
                         workdir: Path, log) -> tuple[dict, dict]:
    """단일 청크 translate 호출. 반환: (tr_dict, r_meta). 필수 필드 없으면 SolarParseError."""
    cache_path = workdir / f"solar_translate_chunk_{label}.json"
    if cache_path.exists():
        try:
            cached = load_json(cache_path)
            if cached.get("analysis", {}).get("summary"):
                log.info("    translate 청크 %s 캐시 재사용", label)
                return cached["analysis"], cached["meta"]
        except Exception:  # noqa: BLE001
            pass
    raw_path = workdir / f"solar_translate_raw_chunk_{label}.json"
    user_prompt = (
        _meta_block(meta, page_count) + "\n\n"
        "[교정 원문 — 국한문 원문]\n" + text + "\n\n"
        "위 원문을 현대 한국어로 빠짐없이 번역하고 핵심 요약을 작성해 지정된 JSON 스키마에 맞는 "
        "JSON 객체 하나만 출력하십시오."
    )
    r = upstage_client.solar_json(
        TRANSLATE_SYSTEM, user_prompt, TRANSLATE_SCHEMA, "jkom_translate",
        raw_path, max_tokens=16000, timeout=ANALYZE_TIMEOUT_SEC)
    tr = r["parsed"]
    if "modern_translation" not in tr:
        raise upstage_client.SolarParseError(
            f"translate 청크 {label} modern_translation 누락: keys={list(tr.keys())}")
    if "summary" not in tr:
        # solar-pro4가 긴 번역 생성 중 토큰 한도로 summary를 출력하지 못한 경우 대체값 사용
        log.warning("    translate 청크 %s summary 누락 → modern_translation[:300] 대체", label)
        tr["summary"] = tr["modern_translation"][:300].strip()
    tr["modern_translation"] = clean_page_markers(tr["modern_translation"])
    save_json(cache_path, {"analysis": tr, "meta": r["meta"]})
    return tr, r["meta"]


def step_translate(meta: dict, workdir: Path, log, page_count: int) -> dict:
    """solar-pro4: ② 현대어 번역·핵심 요약 (교정 원문 기준).

    finish_reason=length 또는 response JSON에 필수 필드(summary) 누락 시
    원문을 단락 경계 기준 2분할하여 각각 번역 후 합산한다.
    """
    restore_pack = load_json(workdir / "solar_restore.json")
    restore = restore_pack["analysis"]
    full_text = restore["original_corrected"]
    log.info("[B-2] solar-pro4 현대어 번역·핵심 요약")
    user_translate = (
        _meta_block(meta, page_count) + "\n\n"
        "[교정 원문 — 국한문 원문]\n" + full_text + "\n\n"
        "위 원문을 현대 한국어로 빠짐없이 번역하고 핵심 요약을 작성해 지정된 JSON 스키마에 맞는 "
        "JSON 객체 하나만 출력하십시오."
    )
    translate_meta = {}
    try:
        r2 = upstage_client.solar_json(
            TRANSLATE_SYSTEM, user_translate, TRANSLATE_SCHEMA, "jkom_translate",
            workdir / "solar_translate_raw.json", max_tokens=16000, timeout=ANALYZE_TIMEOUT_SEC)
        append_api_log({"at": now_kst(), "article_dir": workdir.name, "step": "analyze.translate",
                        "model": "solar-pro4", "response_model": r2["meta"].get("response_model"),
                        "elapsed_sec": r2["meta"].get("elapsed_sec"), "usage": r2["meta"].get("usage"),
                        "finish_reason": r2["meta"].get("finish_reason")})
        tr = r2["parsed"]
        if "modern_translation" not in tr:
            raise upstage_client.SolarParseError(
                f"translate modern_translation 누락: keys={list(tr.keys())}")
        if "summary" not in tr:
            # solar-pro4가 긴 번역 생성 중 토큰 한도로 summary를 출력하지 못한 경우 대체값 사용
            log.warning("[B-2] translate summary 누락 → modern_translation[:300] 대체")
            tr["summary"] = tr["modern_translation"][:300].strip()
        tr["modern_translation"] = clean_page_markers(tr["modern_translation"])
        translate_meta = r2["meta"]
        log.info("    modern_translation %d자 · summary %d자 · %ss",
                 len(tr["modern_translation"]), len(tr["summary"]), r2["meta"]["elapsed_sec"])
        save_json(workdir / "solar_translate.json", {"analysis": tr, "meta": r2["meta"]})
    except (upstage_client.SolarLengthExceeded, upstage_client.SolarParseError) as exc:
        # 텍스트 길이에 따라 N분할 번역 (8,000자/청크 기준, 최대 8분할)
        n = max(2, (len(full_text) + 7999) // 8000)
        n = min(n, 8)
        log.warning("[B-2] 전체 번역 실패(%s, %d자) → %d분할 재시도",
                    type(exc).__name__, len(full_text), n)
        # 단락 경계 기준으로 n등분
        trs: list[dict] = []
        metas_tr: list[dict] = []
        pos = 0
        chunk_size = len(full_text) // n
        for i in range(n):
            if i == n - 1:
                end = len(full_text)
            else:
                target = pos + chunk_size
                sp = full_text.rfind("\n\n", pos + chunk_size // 2,
                                     min(target + 500, len(full_text)))
                if sp == -1 or sp <= pos:
                    sp = full_text.rfind("\n", pos + chunk_size // 2,
                                        min(target + 100, len(full_text)))
                end = sp if (sp != -1 and sp > pos) else target
            chunk = full_text[pos:end].strip()
            pos = end
            if not chunk:
                continue
            label = f"{i + 1}-{n}"
            tr_i, m_i = _translate_one_chunk(chunk, label, meta, page_count, workdir, log)
            trs.append(tr_i)
            metas_tr.append(m_i)
        tr = {
            "modern_translation": "\n\n".join(t["modern_translation"] for t in trs),
            "summary": next((t.get("summary", "") for t in reversed(trs) if t.get("summary")), ""),
        }
        translate_meta = {
            "translate_method": f"chunked_{len(trs)}",
            "chunk_metas": metas_tr,
        }
        append_api_log({"at": now_kst(), "article_dir": workdir.name,
                        "step": "analyze.translate.chunk_split",
                        "from_chars": len(full_text), "to_chunks": len(trs)})
        log.info("    %d분할 번역 완료: modern_translation %d자 · summary %d자",
                 len(trs), len(tr["modern_translation"]), len(tr["summary"]))
        save_json(workdir / "solar_translate.json", {"analysis": tr, "meta": translate_meta})

    analysis = {
        "original_corrected": restore["original_corrected"],
        "ocr_corrections": restore["ocr_corrections"],
        "review_candidates": restore["review_candidates"],
        "modern_translation": tr["modern_translation"],
        "summary": tr["summary"],
    }
    save_json(workdir / "analysis.json", analysis)
    save_json(workdir / "analysis_meta.json", {"restore": restore_pack["meta"], "translate": translate_meta})
    return analysis


def _script_lengths(scripts: dict) -> dict:
    n = len((scripts.get("narration_script") or "").strip())
    dial = scripts.get("dialogue_script") or []
    d_chars = sum(len((t.get("text") or "")) for t in dial)
    return {"narration_chars": n, "dialogue_chars": d_chars, "turns": len(dial)}


def _script_lengths_ok(scripts: dict) -> bool:
    m = _script_lengths(scripts)
    return 480 <= m["narration_chars"] <= 1000 and 820 <= m["dialogue_chars"] <= 1450 and 10 <= m["turns"] <= 22


def trim_narration_to_budget(text: str, budget: int = 850) -> tuple[str, dict]:
    """1인 나레이션이 기준보다 길면 문장 단위로 결정적으로 솎아낸다.

    - 첫 2문장(도입)과 마지막 문장(마무리)은 항상 유지.
    - 가운데 문장은 stride(2, 3, …)마다 하나씩 남겨 예산(850자≈2.3분) 안에 맞춘다.
    (solar-pro4는 분량 지시를 자주 넘겨 쓰므로 분량 보장은 이 경계적 편집으로 한다.)"""
    sents = [x.strip() for x in re.split(r"(?<=[.!?。])\s+", (text or "").strip()) if x.strip()]
    orig = len(text or "")
    if orig <= budget or len(sents) < 4:
        return text, {"applied": False, "original_chars": orig}
    n = len(sents)
    chosen, stride_used = None, None
    for stride in range(2, n):
        idxs = [0, 1] + list(range(2, n - 1, stride)) + [n - 1]
        total = sum(len(sents[i]) for i in idxs) + len(idxs) - 1
        if total <= budget:
            chosen, stride_used = idxs, stride
            break
    if chosen is None:
        chosen = [0]
        total = len(sents[0])
        for i in range(1, n - 1):
            if total + len(sents[i]) + 1 + len(sents[-1]) + 1 <= budget:
                chosen.append(i)
                total += len(sents[i]) + 1
        chosen.append(n - 1)
    chosen = sorted(set(chosen))
    out = " ".join(sents[i] for i in chosen)
    return out, {
        "applied": True, "original_chars": orig, "new_chars": len(out),
        "stride": stride_used, "sentences_kept": len(chosen), "sentences_total": n,
    }


def group_dialogue_blocks(turns: list[dict]) -> list[list[dict]]:
    """대담 발화를 '진행자 질문(+전문가 답변들)' 블록 단위로 묶는다.

    진행자 발화에서 새 블록을 시작하고, 뒤따르는 전문가 발화는 그 블록에 붙인다.
    (홀수 발화로 끝나 마지막 진행자 인사만 남는 경우도 하나의 블록이 된다.)
    """
    blocks: list[list[dict]] = []
    cur: list[dict] | None = None
    for t in turns:
        if t.get("speaker") == "진행자":
            if cur is not None:
                blocks.append(cur)
            cur = [t]
        else:
            if cur is None:
                cur = [t]
            else:
                cur.append(t)
    if cur is not None:
        blocks.append(cur)
    return blocks


DIALOGUE_MAX_TURNS = 22
DIALOGUE_MIN_TARGET_CHARS = 1000   # 2인 대담 최소 길이: 803자≈119초 → 1,000자≈148초 (TTS 검증 120초)
DIALOGUE_MIN_TARGET_TURNS = 10     # _script_lengths_ok(10~22발화)의 하한


def compress_dialogue_by_pair_selection(workdir: Path, log, turns: list[dict],
                                        max_chars: int = 1450) -> tuple[list[dict], dict]:
    """대담이 너무 길면(발화가 많으면) 질문–답변 블록 단위로 핵심만 골라 3~4분 분량으로 재구성한다.

    - 첫 블록(도입)과 마지막 블록(마무리)은 반드시 유지.
    - 가운데 블록은 solar-pro4가 "가장 중요한 주제 k개"의 번호만 고르게 하고(작은 출력),
      실제 편집은 결정적으로 수행해 분량을 보장한다.
    """
    orig_chars = sum(len(t.get("text") or "") for t in turns)
    blocks = group_dialogue_blocks(turns)
    if len(blocks) < 4:
        log.warning("대담 블록이 너무 적어 자동 압축을 건너뜁니다 (turns=%d, blocks=%d)", len(turns), len(blocks))
        return turns, {"applied": False, "reason": "too few blocks"}

    first, last, middle = blocks[0], blocks[-1], blocks[1:-1]
    base_chars = sum(len(t["text"]) for t in first + last)
    avg = sum(len(t["text"]) for blk in middle for t in blk) / max(1, len(middle))
    budget = max_chars - base_chars
    k = int(budget // max(avg, 1)) - 1  # 안전 여유 1블록
    k = max(1, min(k, 6, len(middle)))

    def block_chars(blk):
        return sum(len(t["text"]) for t in blk)

    if k >= len(middle):
        picked_idx = list(range(len(middle)))
        picked_meta = {"method": "all_middle"}
    else:
        sel_schema = {
            "type": "object",
            "properties": {"picked": {"type": "array", "items": {"type": "integer"},
                                      "minItems": k, "maxItems": k}},
            "required": ["picked"], "additionalProperties": False,
        }
        sel_system = (
            "당신은 한국어 팟캐스트 편집자입니다. 아래는 논문 소개 대담의 가운데 질문-답변 블록 목록"
            "(번호 i, 글자수, 질문·답변 앞부분)입니다. "
            f"이 중에서 대담의 핵심 주제를 고르게 다루는 가장 중요한 {k}개 블록을 골라 번호(i) 배열로만 출력하십시오. "
            "도입(첫 블록)과 마무리(마지막 블록)는 이미 포함하기로 했습니다."
        )
        cand = [{"i": j, "chars": block_chars(blk),
                 "q": blk[0]["text"][:60], "a": blk[-1]["text"][:60]}
                for j, blk in enumerate(middle)]
        r = upstage_client.solar_json(
            sel_system, json.dumps(cand, ensure_ascii=False), sel_schema, "jkom_pair_select",
            workdir / "solar_pair_select_raw.json", max_tokens=2000, temperature=0.2)
        append_api_log({"at": now_kst(), "article_dir": workdir.name, "step": "scripts.pair_select",
                        "model": "solar-pro4", "response_model": r["meta"].get("response_model"),
                        "elapsed_sec": r["meta"].get("elapsed_sec"), "usage": r["meta"].get("usage"),
                        "finish_reason": r["meta"].get("finish_reason")})
        raw_picked = r["parsed"].get("picked", [])
        picked_idx = sorted({int(x) for x in raw_picked
                             if isinstance(x, (int, float)) and 0 <= int(x) < len(middle)})
        if not picked_idx:
            step = max(1, len(middle) // k)
            picked_idx = sorted(set(min(len(middle) - 1, j * step) for j in range(k)))
        picked_meta = {"method": "solar_block_selection", "solar_picked": raw_picked}

    def assemble(idx_list):
        flat = []
        for blk in [first] + [middle[j] for j in sorted(idx_list)] + [last]:
            flat.extend(blk)
        return flat

    def _turn_stats(turns_):
        return sum(len(t["text"]) for t in turns_), len(turns_)

    new_turns = assemble(picked_idx)
    # 넘치면(글자수 > max_chars 또는 발화수 > 22) 글자수 큰 블록부터 덜면서 맞춘다
    while len(picked_idx) > 1 and (_turn_stats(new_turns)[0] > max_chars
                                   or _turn_stats(new_turns)[1] > DIALOGUE_MAX_TURNS):
        picked_idx.remove(max(picked_idx, key=lambda j: block_chars(middle[j])))
        new_turns = assemble(picked_idx)
    # 너무 짧으면(TTS 대담 120초 미달) 안 고른 블록을 작은 것부터 보탠다.
    #   목표: 글자수 >= 1,000자(≈148초) · 발화수 <= 22 · 글자수 <= max_chars.
    remaining = [j for j in range(len(middle)) if j not in picked_idx]
    for j in sorted(remaining, key=lambda j: block_chars(middle[j])):
        cur_chars, cur_turns = _turn_stats(new_turns)
        if cur_chars >= DIALOGUE_MIN_TARGET_CHARS and cur_turns >= DIALOGUE_MIN_TARGET_TURNS:
            break
        trial = sorted(picked_idx + [j])
        trial_turns = assemble(trial)
        trial_chars, trial_n_turns = _turn_stats(trial_turns)
        if trial_chars <= max_chars and trial_n_turns <= DIALOGUE_MAX_TURNS:
            picked_idx, new_turns = trial, trial_turns

    rec = {
        "applied": True, **picked_meta,
        "blocks_total": len(blocks), "middle_picked": picked_idx,
        "original_turns": len(turns), "original_chars": orig_chars,
        "new_turns": len(new_turns), "new_chars": sum(len(t["text"]) for t in new_turns),
    }
    log.info("    대담 압축: %d발화/%d자 → %d발화/%d자 (블록 %d개 중 %s 선택)",
             rec["original_turns"], rec["original_chars"], rec["new_turns"], rec["new_chars"],
             len(blocks), picked_idx)
    return new_turns, rec


def step_scripts(meta: dict, workdir: Path, log) -> dict:
    analysis = load_json(workdir / "analysis.json")
    log.info("[B-3] solar-pro4 내레이션·라디오 대담 대본")
    base_user = (
        _meta_block(meta) + "\n\n"
        "[현대어 국역]\n" + analysis["modern_translation"] + "\n\n"
        "[핵심 요약]\n" + analysis["summary"] + "\n\n"
        "위 국역과 요약만을 근거로 1인 내레이션 대본과 진행자·전문가 2인 라디오 대담 대본을 써서 "
        "지정된 JSON 스키마에 맞는 JSON 객체 하나만 출력하십시오. "
        "분량을 반드시 지키십시오: narration_script 한글 600~800자, dialogue_script 전체 한글 950~1300자·14~16발화(절대 1400자 넘기지 말 것)."
    )

    scripts = None
    for attempt in range(1, 2):
        user = base_user
        if attempt > 1 and scripts is not None:
            m = _script_lengths(scripts)
            user = base_user + (
                f"\n\n[수정 요청] 직전 초안은 narration {m['narration_chars']}자, dialogue {m['dialogue_chars']}자·{m['turns']}발화로 "
                "분량 기준에서 벗어났습니다. 내용은 그대로 유지하되 narration_script는 600~800자, "
                "dialogue_script는 정확히 14~16발화·전체 950~1300자(1400자 이하)로 줄이거나 늘려 다시 쓰십시오."
            )
        r = upstage_client.solar_json(
            SCRIPTS_SYSTEM, user, SCRIPTS_SCHEMA, "jkom_scripts",
            workdir / "solar_scripts_raw.json", max_tokens=16000, temperature=0.4,
            timeout=ANALYZE_TIMEOUT_SEC)
        append_api_log({"at": now_kst(), "article_dir": workdir.name,
                        "step": f"scripts.attempt{attempt}",
                        "model": "solar-pro4", "response_model": r["meta"].get("response_model"),
                        "elapsed_sec": r["meta"].get("elapsed_sec"), "usage": r["meta"].get("usage"),
                        "finish_reason": r["meta"].get("finish_reason")})
        scripts = r["parsed"]
        scripts["meta"] = r["meta"]
        m = _script_lengths(scripts)
        log.info("    attempt%d: narration %d자 · dialogue %d발화/%d자 · %ss",
                 attempt, m["narration_chars"], m["turns"], m["dialogue_chars"], r["meta"]["elapsed_sec"])
        if _script_lengths_ok(scripts):
            break

    # 대담이 분량 기준 밖이면(발화가 너무 많으면) 질문–답변 쌍 단위로 핵심만 골라 재구성한다.
    if not _script_lengths_ok(scripts) and (
            _script_lengths(scripts)["dialogue_chars"] > 1450 or _script_lengths(scripts)["turns"] > 22):
        new_turns, rec = compress_dialogue_by_pair_selection(workdir, log, scripts["dialogue_script"])
        if rec.get("applied"):
            scripts["dialogue_script"] = new_turns
            scripts["dialogue_compression"] = rec

    # 1인 나레이션이 기준(1,000자)보다 길면 문장 솎아내기로 예산 안에 맞춘다.
    if _script_lengths(scripts)["narration_chars"] > 1000:
        new_narr, nrec = trim_narration_to_budget(scripts["narration_script"])
        if nrec.get("applied"):
            scripts["narration_script"] = new_narr
            scripts["narration_compression"] = nrec
            log.info("    나레이션 압축: %d자 → %d자 (문장 %d/%d, stride=%s)",
                     nrec["original_chars"], nrec["new_chars"],
                     nrec["sentences_kept"], nrec["sentences_total"], nrec["stride"])

    # TTS용 대본에 한자가 남았으면 소리 나는 한글로 고쳐 다시 받는다.
    narr = scripts["narration_script"]
    dial = scripts["dialogue_script"]
    if tts_engine.has_hanja(narr) or any(tts_engine.has_hanja(t["text"]) for t in dial):
        log.info("    대본에 한자 검출 → 한글 전용 대본으로 보정 호출")
        fix_user = (
            "다음 오디오 대본에서 한자·기호를 모두 읽는 소리대로 한글로 바꿔 지정된 JSON 스키마로 "
            "출력하십시오. 문장 내용은 바꾸지 마십시오.\n\n"
            "[내레이션]\n" + narr + "\n\n[대담]\n" + json.dumps(dial, ensure_ascii=False))
        rf = upstage_client.solar_json(
            SCRIPTS_SYSTEM + " 추가 규칙: 입력에 한자가 있으면 모두 소리 나는 한글로만 바꿔 출력하십시오.",
            fix_user, HANGUL_FIX_SCHEMA, "jkom_scripts_hangul_fix",
            workdir / "solar_scripts_fix_raw.json", max_tokens=8000, temperature=0.1,
            timeout=ANALYZE_TIMEOUT_SEC)
        scripts["narration_script"] = rf["parsed"]["narration_script"]
        scripts["dialogue_script"] = rf["parsed"]["dialogue_script"]
        scripts["hangul_fix"] = rf["meta"]
        append_api_log({"at": now_kst(), "article_dir": workdir.name, "step": "scripts.hangul_fix",
                        "model": "solar-pro4", "response_model": rf["meta"].get("response_model"),
                        "elapsed_sec": rf["meta"].get("elapsed_sec"),
                        "usage": rf["meta"].get("usage"),
                        "finish_reason": rf["meta"].get("finish_reason")})

    m = _script_lengths(scripts)
    scripts["lengths"] = m
    scripts["lengths_ok"] = _script_lengths_ok(scripts)
    log.info("    최종: narration %d자 · dialogue %d발화/%d자 · podcast_title=%s · lengths_ok=%s",
             m["narration_chars"], m["turns"], m["dialogue_chars"],
             scripts.get("podcast_title", ""), scripts["lengths_ok"])
    if not scripts["lengths_ok"]:
        log.warning("대본 분량이 기준 밖입니다 — TTS 검증에서 걸러질 수 있습니다")
    save_json(workdir / "scripts.json", scripts)
    return scripts


def step_tts(workdir: Path, log) -> dict:
    scripts = load_json(workdir / "scripts.json")
    narr_text = scripts["narration_script"]
    dial = scripts["dialogue_script"]

    if tts_engine.has_hanja(narr_text) or any(tts_engine.has_hanja(t["text"]) for t in dial):
        # 한자 감지 → Solar로 한글 변환 후 진행 (기존: raise → 큐 복구 없이 반복 실패 방지)
        log.info("[C-pre] step_tts 단계에서 한자 감지 → 한글 전용 대본으로 보정 호출")
        fix_user = (
            "다음 오디오 대본에서 한자·기호를 모두 읽는 소리대로 한글로 바꿔 지정된 JSON 스키마로 "
            "출력하십시오. 문장 내용은 바꾸지 마십시오.\n\n"
            "[내레이션]\n" + narr_text + "\n\n[대담]\n" + json.dumps(dial, ensure_ascii=False))
        rf = upstage_client.solar_json(
            SCRIPTS_SYSTEM + " 추가 규칙: 입력에 한자가 있으면 모두 소리 나는 한글로만 바꿔 출력하십시오.",
            fix_user, HANGUL_FIX_SCHEMA, "jkom_scripts_hangul_fix",
            workdir / "solar_tts_hangul_fix_raw.json", max_tokens=8000, temperature=0.1,
            timeout=ANALYZE_TIMEOUT_SEC)
        scripts["narration_script"] = rf["parsed"]["narration_script"]
        scripts["dialogue_script"] = rf["parsed"]["dialogue_script"]
        scripts["tts_hangul_fix"] = rf["meta"]
        save_json(workdir / "scripts.json", scripts)
        append_api_log({"at": now_kst(), "article_dir": workdir.name, "step": "tts.hangul_fix",
                        "model": "solar-pro4", "response_model": rf["meta"].get("response_model"),
                        "elapsed_sec": rf["meta"].get("elapsed_sec"),
                        "usage": rf["meta"].get("usage"),
                        "finish_reason": rf["meta"].get("finish_reason")})
        narr_text = scripts["narration_script"]
        dial = scripts["dialogue_script"]

    narr_mp3 = workdir / "narration.mp3"
    narr_meta_path = workdir / "narration_meta.json"
    narr_cached = None
    if narr_meta_path.exists() and narr_mp3.exists():
        try:
            narr_cached = load_json(narr_meta_path)
        except Exception:  # noqa: BLE001
            narr_cached = None
    # 검증 불합격(checks_passed=False) 캐시는 재사용하지 않는다 — 재시도가 같은 실패를 반복하지 않게.
    if narr_cached is not None and narr_cached.get("checks_passed") is True:
        narr_meta = narr_cached
        log.info("[C] 나레이션 기존 합성본 재사용 (%.1fs)", narr_meta["duration_sec"])
    else:
        if narr_cached is not None:
            log.warning("[C] 기존 나레이션 합성본이 검증 불합격(checks_passed=False) → 재합성")
        log.info("[C] edge-tts 나레이션 합성 (%d자, voice=%s)", len(narr_text), tts_engine.NARRATION_VOICE)
        narr_meta = tts_engine.synthesize_narration(narr_text, narr_mp3)
        save_json(narr_meta_path, narr_meta)
        log.info("    narration %.2fs · %d bytes · checks_passed=%s",
                 narr_meta["duration_sec"], narr_meta["bytes"], narr_meta["checks_passed"])

    dial_mp3 = workdir / "dialogue.mp3"
    dial_meta_path = workdir / "dialogue_meta.json"
    dial_cached = None
    if dial_meta_path.exists() and dial_mp3.exists():
        try:
            dial_cached = load_json(dial_meta_path)
        except Exception:  # noqa: BLE001
            dial_cached = None
    if dial_cached is not None and dial_cached.get("checks_passed") is True:
        dial_meta = dial_cached
        log.info("[C] 대담 기존 합성본 재사용 (%.1fs)", dial_meta["duration_sec"])
    else:
        if dial_cached is not None:
            log.warning("[C] 기존 대담 합성본이 검증 불합격(checks_passed=False) → 재합성")
        log.info("[C] edge-tts 2인 대담 합성 (%d발화, voices=%s)", len(dial), tts_engine.DIALOGUE_VOICES)
        dial_meta = tts_engine.synthesize_dialogue(dial, dial_mp3)
        save_json(dial_meta_path, dial_meta)
        log.info("    dialogue %.2fs · %d bytes · %d turns · checks_passed=%s",
                 dial_meta["duration_sec"], dial_meta["bytes"], dial_meta["turn_count"],
                 dial_meta["checks_passed"])

    # 목표 길이 밴드(1인 1.5~2.5분 / 대담 2.5~4분) 안에 있는지 별도 표시 (한국어 edge-tts ≈ 370자/분)
    narr_meta["target_range_sec"] = [85, 160]
    narr_meta["in_target_range"] = 85 <= narr_meta["duration_sec"] <= 160
    dial_meta["target_range_sec"] = [145, 250]
    dial_meta["in_target_range"] = 145 <= dial_meta["duration_sec"] <= 250
    if not narr_meta["checks_passed"] or not dial_meta["checks_passed"]:
        raise RuntimeError(
            f"TTS 검증 실패: narration={narr_meta.get('checks_passed')} dialogue={dial_meta.get('checks_passed')}")
    save_json(narr_meta_path, narr_meta)
    save_json(dial_meta_path, dial_meta)
    return {"narration": narr_meta, "dialogue": dial_meta}


def build_archive_json(article_id: str, meta: dict, issue: dict, workdir: Path,
                       pdf_path: Path, layout_result: dict, analysis: dict, scripts: dict,
                       tts_meta: dict, parse_meta: dict, analysis_meta: dict, log,
                       pdf_type: str = "scan") -> dict:
    # 오디오를 data/audio/ 로 복사 (사이트 빌드가 site/data/audio/ 로 다시 복사)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    narr_dst = AUDIO_DIR / f"{article_id}_narration.mp3"
    dial_dst = AUDIO_DIR / f"{article_id}_dialogue.mp3"
    narr_dst.write_bytes((workdir / "narration.mp3").read_bytes())
    dial_dst.write_bytes((workdir / "dialogue.mp3").read_bytes())

    pages_out = []
    for pg in layout_result["pages"]:
        orient = pg["orientation"]
        pages_out.append({
            "page": pg["page"],
            "layout": {
                "script": orient["script"],
                "reading_direction": "right-to-left" if orient["script"] == "vertical" else "left-to-right",
                "band_count": pg["band_count"],
                "bands": [{"band": b["band"], "y0": b["y0"], "y1": b["y1"],
                           "n_columns": len(b["element_ids"])} for b in pg["bands"]],
                "model_order_matches_coordinate_order": pg["model_order_matches_coordinate_order"],
                "coordinate_reorder_applied": not pg["model_order_matches_coordinate_order"],
                "orientation_evidence": {
                    "col_neighbors_avg": orient.get("col_neighbors_avg"),
                    "row_neighbors_avg": orient.get("row_neighbors_avg"),
                    "element_tall_ratio": orient.get("element_tall_ratio"),
                },
            },
            "element_count": pg["element_count"],
            "word_count": pg["word_count"],
        })

    dialogue_turns = scripts["dialogue_script"]
    dialogue_text = "\n\n".join(f"{t['speaker']}: {t['text']}" for t in dialogue_turns)

    article = {
        "id": article_id,
        "number": str(meta["number"]),
        "year": meta["year"],
        "volume": meta["volume"],
        "issue": meta["issue"],
        "issue_month": issue.get("month", ""),
        "title": meta["title"],
        "authors": meta["authors"],
        "journal": JOURNAL_NAME,
        "pdf_filename": meta["pdf_filename"],
        "pdf_url": meta["pdf_url"],
        "article_url": f"{JKOM_BASE}/journal/view.php?number={meta['number']}",
        "pages": len(pages_out),
        "kind": meta.get("kind", "article"),
    }

    archive = {
        "schema": "old-paper-archive/v1",
        "schema_extension": "jkom-archive/v1 (audio·scripts 추가)",
        "generator": "work/jkom-archive/scripts/process_one.py",
        "generated_at_kst": now_kst(),
        "review_notice": REVIEW_NOTICE,
        "article": article,
        "source_pdf": {
            "file": f"cache/pdfs/{pdf_path.name}",
            "bytes": pdf_path.stat().st_size,
            "sha256": sha256_file(pdf_path),
            "page_count": len(pages_out),
            "pdf_type": pdf_type,
            "public_rehost": False,
            "rights_note": "원본 PDF 파일은 공개 저장소/사이트에 포함하지 않는다. jkom.org 원본 링크만 제공.",
        },
        "pages": pages_out,
        "elements": layout_result["elements"],
        "texts": {
            "ocr_markdown_raw": layout_result["ocr_markdown_raw"],
            "ocr_reading_order": layout_result["ocr_reading_order"],
            "restored_original": analysis["original_corrected"],
            "modern_translation": analysis["modern_translation"],
        },
        "summary": analysis["summary"],
        "scripts": {
            "podcast_title": scripts.get("podcast_title", ""),
            "narration": scripts["narration_script"],
            "dialogue": dialogue_turns,
            "dialogue_text": dialogue_text,
        },
        "audio": {
            "narration": {
                "file": f"audio/{article_id}_narration.mp3",
                "label": "1인 설명 나레이션",
                "voice": tts_meta["narration"]["voice"],
                "duration_sec": tts_meta["narration"]["duration_sec"],
                "bytes": narr_dst.stat().st_size,
                "checks_passed": tts_meta["narration"]["checks_passed"],
                "decode_errors": tts_meta["narration"]["decode_errors"],
                "long_silences_ge_2s": tts_meta["narration"]["long_silences_ge_2s"],
                "in_target_range": tts_meta["narration"].get("in_target_range"),
                "target_range_sec": tts_meta["narration"].get("target_range_sec"),
            },
            "dialogue": {
                "file": f"audio/{article_id}_dialogue.mp3",
                "label": "2인 라디오 대담 팟캐스트",
                "voices": tts_meta["dialogue"]["voices"],
                "turn_count": tts_meta["dialogue"]["turn_count"],
                "gap_sec": tts_meta["dialogue"]["gap_sec"],
                "duration_sec": tts_meta["dialogue"]["duration_sec"],
                "bytes": dial_dst.stat().st_size,
                "checks_passed": tts_meta["dialogue"]["checks_passed"],
                "decode_errors": tts_meta["dialogue"]["decode_errors"],
                "long_silences_ge_2s": tts_meta["dialogue"]["long_silences_ge_2s"],
                "in_target_range": tts_meta["dialogue"].get("in_target_range"),
                "target_range_sec": tts_meta["dialogue"].get("target_range_sec"),
            },
        },
        "ocr_corrections": analysis["ocr_corrections"],
        "review_candidates": analysis["review_candidates"],
        "processing": {
            "document_parse_enhanced": {
                "model": parse_meta.get("response_model"), "mode": "enhanced", "dpi": 300,
                "elapsed_sec": parse_meta.get("elapsed_sec"),
                "usage": layout_result.get("usage"),
                "fetched_at_kst": parse_meta.get("fetched_at_kst"),
            },
            "solar_pro4_restore": {
                "model": analysis_meta["restore"].get("response_model"),
                "elapsed_sec": analysis_meta["restore"].get("elapsed_sec"),
                "usage": analysis_meta["restore"].get("usage"),
                "finish_reason": analysis_meta["restore"].get("finish_reason"),
                "max_tokens": analysis_meta["restore"].get("max_tokens"),
            },
            "solar_pro4_translate": {
                "model": analysis_meta["translate"].get("response_model"),
                "elapsed_sec": analysis_meta["translate"].get("elapsed_sec"),
                "usage": analysis_meta["translate"].get("usage"),
                "finish_reason": analysis_meta["translate"].get("finish_reason"),
                "max_tokens": analysis_meta["translate"].get("max_tokens"),
            },
            "solar_pro4_scripts": {
                "model": scripts["meta"].get("response_model"),
                "elapsed_sec": scripts["meta"].get("elapsed_sec"),
                "usage": scripts["meta"].get("usage"),
                "finish_reason": scripts["meta"].get("finish_reason"),
                "max_tokens": scripts["meta"].get("max_tokens"),
            },
            "tts": {
                "engine": "edge-tts",
                "narration_voice": tts_meta["narration"]["voice"],
                "dialogue_voices": tts_meta["dialogue"]["voices"],
                "narration_elapsed_sec": tts_meta["narration"].get("elapsed_sec"),
                "dialogue_elapsed_sec": tts_meta["dialogue"].get("elapsed_sec"),
            },
        },
        "files": {
            "document_parse_raw": f"working/{article_id}/document_parse_enhanced.json",
            "layout_analysis": f"working/{article_id}/layout_analysis.json",
            "ocr_reading_order": f"working/{article_id}/ocr_reading_order.txt",
            "solar_restore_raw": f"working/{article_id}/solar_restore_raw.json",
            "solar_translate_raw": f"working/{article_id}/solar_translate_raw.json",
            "solar_scripts_raw": f"working/{article_id}/solar_scripts_raw.json",
            "analysis": f"working/{article_id}/analysis.json",
            "scripts": f"working/{article_id}/scripts.json",
        },
    }
    return archive


# --------------------------------------------------------------------------- #
# 논문 1편 전체 처리
# --------------------------------------------------------------------------- #
PHASES = ["parse", "restore", "translate", "scripts", "tts", "archive"]


def process_article(year: int, vol: int, no: int, number: str,
                    force: bool = False, no_build: bool = False,
                    up_to: str = "archive") -> str:
    """논문 1편 처리. up_to 단계까지 실행하고 중간 산출물을 남긴다(재실행 시 이어서 진행)."""
    if up_to not in PHASES:
        raise RuntimeError(f"unknown phase: {up_to}")
    limit = PHASES.index(up_to)

    def want(phase: str) -> bool:
        return PHASES.index(phase) <= limit

    issue_id = f"{year}_{vol}_{no}"
    article_id = f"{year}_{vol}_{no}_{number}"
    WORKING.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    workdir = WORKING / article_id
    workdir.mkdir(parents=True, exist_ok=True)

    log = logging.getLogger(article_id)
    log.setLevel(logging.INFO)
    log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    for h in (logging.FileHandler(LOGS / f"process_{article_id}.log", encoding="utf-8"),
              logging.StreamHandler(sys.stdout)):
        h.setFormatter(fmt)
        log.addHandler(h)

    assert_free_period()
    progress = ensure_progress()
    issue = next((i for i in progress["issues"] if i["id"] == issue_id), None)
    if issue is None:
        raise RuntimeError(f"issue not found in archive index: {issue_id}")

    art_list = ensure_issue_articles(year, vol, no, issue.get("month", ""))
    meta = next((a for a in art_list if str(a["number"]) == str(number)), None)
    if meta is None:
        raise RuntimeError(f"article number {number} not found in issue {issue_id}")
    meta = {**meta, "year": year, "volume": vol, "issue": no}

    log.info("=== %s | %s | %s | %s | up_to=%s ===", article_id, meta["title"], meta["authors"],
             meta["pdf_filename"], up_to)

    # 0) PDF 확보 (로컬 cache/pdfs 전용 — 공개 사이트에 복사하지 않음)
    PDF_CACHE.mkdir(parents=True, exist_ok=True)
    pdf_path = PDF_CACHE / meta["pdf_filename"]
    if not pdf_path.exists() or pdf_path.stat().st_size == 0:
        url = urllib.parse.quote(meta["pdf_url"], safe=":/?&=%+#")
        r = requests.get(url, headers=HTTP_HEADERS, timeout=120)
        r.raise_for_status()
        pdf_path.write_bytes(r.content)
        log.info("PDF 다운로드: %s (%d bytes)", pdf_path.name, pdf_path.stat().st_size)

    # PDF 타입 판별 — 호당 대표 1편만 detect_pdf_type() 호출, 나머지는 호 대표 캐시 재사용
    # (force 시 편 캐시·호 대표 캐시 모두 무시하고 재판별)
    issue_pdf_type_path = ISSUE_CACHE / f"{year}_{vol}_{no}_pdf_type.json"
    pdf_type_path = workdir / "pdf_type.json"
    if pdf_type_path.exists() and not force:
        pdf_type_info = load_json(pdf_type_path)
        pdf_type = pdf_type_info.get("pdf_type", "scan")
        log.info("[0] PDF 타입 (편 캐시): %s", pdf_type)
    elif issue_pdf_type_path.exists() and not force:
        issue_pdf_type_info = load_json(issue_pdf_type_path)
        pdf_type = issue_pdf_type_info.get("pdf_type", "scan")
        save_json(pdf_type_path, {
            "pdf_type": pdf_type,
            "source": "issue_representative",
            "representative_article": issue_pdf_type_info.get("representative_article"),
        })
        log.info("[0] PDF 타입 (호 대표 캐시 재사용): %s → %s", issue_id, pdf_type)
    else:
        pdf_type, pdf_type_meta = detect_pdf_type(pdf_path, log)
        save_json(pdf_type_path, {"pdf_type": pdf_type, **pdf_type_meta})
        if not issue_pdf_type_path.exists():
            save_json(issue_pdf_type_path, {
                "pdf_type": pdf_type,
                "representative_article": article_id,
                "detected_at_kst": now_kst(),
                **pdf_type_meta,
            })
            log.info("[0] PDF 타입 호 대표 캐시 신규: %s → %s", issue_id, pdf_type)

    existing = next((a for a in progress["articles"] if a["id"] == article_id), None)
    preserved_done = bool(existing and existing.get("status") == "done")
    steps = dict(existing.get("steps", {})) if existing else {}

    def touch(status_hint: str = "in_progress") -> None:
        upsert_article_progress(progress, {
            "id": article_id, "year": year, "volume": vol, "issue": no, "number": str(number),
            "title": meta["title"], "authors": meta["authors"], "kind": meta.get("kind", "article"),
            "pdf_filename": meta["pdf_filename"], "pdf_url": meta["pdf_url"],
            "status": "done" if preserved_done else status_hint,
            "steps": steps, "updated_at_kst": now_kst(),
            "archive_json": f"data/articles/{article_id}.json",
        })

    try:
        # ---------- Phase A: parse (document-parse enhanced + 자동 레이아웃 복원) ----------
        merged_json_path = workdir / "document_parse_merged.json"
        raw_json_path = workdir / "document_parse_enhanced.json"
        layout_path = workdir / "layout_analysis.json"
        if (merged_json_path.exists() or raw_json_path.exists()) and layout_path.exists() and not force:
            parse_data = load_json(merged_json_path if merged_json_path.exists() else raw_json_path)
            layout_result = load_json(layout_path)
            log.info("[A] 기존 document-parse 결과 재사용")
        elif pdf_type == "text_layer":
            layout_result = _step_text_layer_parse(pdf_path, workdir, log)
            parse_data = load_json(workdir / "document_parse_merged.json")
        else:
            step_parse(pdf_path, workdir, log)
            parse_data = load_json(merged_json_path)
            layout_result = load_json(layout_path)
        parse_meta = parse_data.get("_meta", {})
        layout_result["usage"] = parse_data.get("usage")
        steps["parse"] = "done"
        touch()
        if not want("restore"):
            return article_id

        # ---------- Phase B-1: restore (원문 교정안·검수 유의점) ----------
        if (workdir / "solar_restore.json").exists() and not force:
            log.info("[B-1] 기존 원문 교정 결과 재사용")
        elif pdf_type == "text_layer":
            _step_text_layer_restore(pdf_path, workdir, log)
        else:
            step_restore(meta, workdir, log, page_count=len(layout_result["pages"]))
        steps["restore"] = "done"
        touch()
        if not want("translate"):
            return article_id

        # ---------- Phase B-2: translate (현대어 번역·핵심 요약) ----------
        if (workdir / "analysis.json").exists() and (workdir / "analysis_meta.json").exists() and not force:
            log.info("[B-2] 기존 현대어 번역 결과 재사용")
        elif pdf_type == "text_layer":
            # _step_text_layer_restore()에서 이미 analysis.json 생성 — 혹시 누락된 경우 보완
            if not (workdir / "analysis.json").exists():
                rp = load_json(workdir / "solar_restore.json")
                r = rp["analysis"]
                tl = workdir / "text_layer_analysis.json"
                summ = load_json(tl)["summary"] if tl.exists() else r["original_corrected"][:300]
                save_json(workdir / "analysis.json",
                          {**r, "modern_translation": r["original_corrected"], "summary": summ})
                save_json(workdir / "analysis_meta.json", {
                    "restore": {"source": "text_layer", "elapsed_sec": 0.0},
                    "translate": {"source": "text_layer", "elapsed_sec": 0.0},
                    "source": "text_layer",
                })
            log.info("[B-2] 텍스트레이어 PDF — 번역 단계 건너뜀")
        else:
            step_translate(meta, workdir, log, page_count=len(layout_result["pages"]))
        steps["translate"] = "done"
        touch()
        if not want("scripts"):
            return article_id

        # ---------- Phase B-3: scripts (내레이션·2인 대담 대본) ----------
        if (workdir / "scripts.json").exists() and not force:
            scripts = load_json(workdir / "scripts.json")
            log.info("[B-3] 기존 대본 재사용")
        else:
            scripts = step_scripts(meta, workdir, log)
        steps["scripts"] = "done"
        touch()
        if not want("tts"):
            return article_id

        # ---------- Phase C: TTS (edge-tts 나레이션 + 2인 대담) ----------
        if force:
            for f in ("narration.mp3", "narration_meta.json", "dialogue.mp3", "dialogue_meta.json"):
                (workdir / f).unlink(missing_ok=True)
        tts_meta = step_tts(workdir, log)
        steps["tts"] = "done"
        touch()
        if not want("archive"):
            return article_id

        # ---------- Phase D: archive JSON + progress + site build ----------
        analysis = load_json(workdir / "analysis.json")
        analysis_meta = load_json(workdir / "analysis_meta.json")
        scripts = load_json(workdir / "scripts.json")
        archive = build_archive_json(article_id, meta, issue, workdir, pdf_path, layout_result,
                                     analysis, scripts, tts_meta, parse_meta, analysis_meta, log,
                                     pdf_type=pdf_type)
        save_json(ARTICLES_DIR / f"{article_id}.json", archive)
        steps["archive"] = "done"
        log.info("[D] data/articles/%s.json 저장 (%d KB)", article_id,
                 (ARTICLES_DIR / f"{article_id}.json").stat().st_size // 1024)

        upsert_article_progress(progress, {
            "id": article_id, "year": year, "volume": vol, "issue": no, "number": str(number),
            "title": meta["title"], "authors": meta["authors"], "kind": meta.get("kind", "article"),
            "pdf_filename": meta["pdf_filename"], "pdf_url": meta["pdf_url"],
            "status": "done", "steps": steps, "updated_at_kst": now_kst(),
            "audio": {
                "narration_sec": tts_meta["narration"]["duration_sec"],
                "dialogue_sec": tts_meta["dialogue"]["duration_sec"],
            },
            "review_candidates_count": len(analysis["review_candidates"]),
            "archive_json": f"data/articles/{article_id}.json",
        })
        log.info("완료: %s (나레이션 %.1fs / 대담 %.1fs)", article_id,
                 tts_meta["narration"]["duration_sec"], tts_meta["dialogue"]["duration_sec"])
    except Exception:
        log.exception("처리 실패: %s (up_to=%s)", article_id, up_to)
        raise

    if not no_build:
        import build_site  # noqa: E402
        build_site.build(verbose=True)
    return article_id


def select_next(progress: dict, any_kind: bool = False):
    """연도·권·호·게재번호 오름차순으로 아직 처리되지 않은 첫 논문 선택 (기본: 학술 본문 우선)."""
    done_ids = {a["id"] for a in progress.get("articles", [])}
    for iss in progress["issues"]:
        try:
            arts = ensure_issue_articles(iss["year"], iss["volume"], iss["issue"], iss.get("month", ""),
                                         allow_fetch=False)
        except Exception:  # noqa: BLE001
            continue
        for a in arts:
            aid = f"{iss['year']}_{iss['volume']}_{iss['issue']}_{a['number']}"
            if aid in done_ids:
                continue
            if not any_kind and a.get("kind") == "notice":
                continue
            return iss["year"], iss["volume"], iss["issue"], str(a["number"])
    return None


def main():
    ap = argparse.ArgumentParser(description="JKOM 구논문 1편 처리 파이프라인")
    ap.add_argument("--year", type=int, help="연도 (같은 권·호가 여러 연도에 있을 때 지정)")
    ap.add_argument("--vol", type=int)
    ap.add_argument("--no", type=int)
    ap.add_argument("--article", help="JKOM 게재번호 (예: 99)")
    ap.add_argument("--next", action="store_true", help="다음 todo 논문 자동 선택")
    ap.add_argument("--any-kind", action="store_true", help="--next 선택 시 공지·광고도 포함")
    ap.add_argument("--dry-run", action="store_true", help="선택 결과만 출력")
    ap.add_argument("--force", action="store_true", help="중간 산출물 무시하고 전체 재실행")
    ap.add_argument("--no-build", action="store_true", help="사이트 빌드 생략")
    ap.add_argument("--up-to", default="archive", choices=PHASES,
                    help="여기 단계까지만 실행(중간 산출물 보존, 재실행 시 이어서 진행)")
    ap.add_argument("--init", action="store_true", help="progress.json 초기화만")
    ap.add_argument("--status", action="store_true", help="진행 현황 출력")
    args = ap.parse_args()

    if args.init:
        p = ensure_progress()
        print(json.dumps(p["stats"], ensure_ascii=False, indent=1))
        return

    if args.status:
        p = ensure_progress()
        recompute_progress(p)
        save_json(PROGRESS_PATH, p)
        print(json.dumps(p["stats"], ensure_ascii=False, indent=1))
        for a in p["articles"]:
            print(f"  - {a['id']} [{a['status']}] {a['title']} / {a['authors']}")
        return

    progress = ensure_progress()

    if args.next:
        picked = select_next(progress, any_kind=args.any_kind)
        if picked is None:
            print("남은 todo 논문이 없습니다.")
            return
        y, v, n, num = picked
        print(f"--next 선택: year={y} vol={v} no={n} article={num}")
        if args.dry_run:
            return
        process_article(y, v, n, num, force=args.force, no_build=args.no_build, up_to=args.up_to)
        return

    if args.vol is None or args.no is None or args.article is None:
        ap.error("--vol --no --article 또는 --next 가 필요합니다")
    cand_issues = [i for i in progress["issues"]
                   if i["volume"] == args.vol and i["issue"] == args.no
                   and (args.year is None or i["year"] == args.year)]
    if not cand_issues:
        ap.error(f"권·호를 찾을 수 없습니다: vol={args.vol} no={args.no} year={args.year}")
    if len(cand_issues) > 1:
        ap.error(f"같은 권·호가 여러 연도에 있습니다({[i['year'] for i in cand_issues]}) — --year 를 지정하세요")
    year = cand_issues[0]["year"]
    if args.dry_run:
        print(f"dry-run: year={year} vol={args.vol} no={args.no} article={args.article}")
        return
    process_article(year, args.vol, args.no, str(args.article),
                    force=args.force, no_build=args.no_build, up_to=args.up_to)


if __name__ == "__main__":
    main()
