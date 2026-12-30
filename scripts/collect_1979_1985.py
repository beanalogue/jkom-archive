#!/usr/bin/env python3
"""JKOM 1979~1985년 권호 순차 수집 스크립트
- jkom.org/upload/{vol}_{no}_{page}.pdf 패턴으로 순차 수집
- 사이트 부하 방지: 요청 간 2초 딜레이
- 빈 파일/404/오류 응답 즉시 skip + 기록
- 호당 대표 1편만 PDF 타입 판별 (detect_pdf_type)
- 최종 candidates JSON 생성: jkom_1979_1985_articles.json
"""

import json
import time
from pathlib import Path
import requests
from datetime import datetime
from zoneinfo import ZoneInfo
import sys
import re

KST = ZoneInfo("Asia/Seoul")
SCRIPTS_DIR = Path(__file__).resolve().parent
BASE = SCRIPTS_DIR.parent
CANDIDATES_FILE = BASE / "data" / "candidates" / "jkom_1979_1985_articles.json"
SKIP_LOG = BASE / "logs" / "jkom_1979_1985_skip.jsonl"

# 1979 = Vol 16, 1980 = Vol 17, ..., 1985 = Vol 22
# 대한한의학회지는 보통 연 4호 (1월, 4월, 7월, 10월 발행)
YEAR_TO_VOL = {
    1979: 16,
    1980: 17,
    1981: 18,
    1982: 19,
    1983: 20,
    1984: 21,
    1985: 22,
}

# 호(no) 번호: 1~4
ISSUES_PER_YEAR = 4

JKOM_BASE = "https://www.jkom.org"
PDF_UPLOAD_BASE = f"{JKOM_BASE}/upload"
REQUEST_DELAY = 2.0  # 사이트 부하 방지

def log_skip(year, vol, no, page_range, reason, details=""):
    """skip 로그 기록."""
    SKIP_LOG.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": datetime.now(KST).isoformat(timespec="seconds"),
        "year": year,
        "vol": vol,
        "no": no,
        "page_range": page_range,
        "reason": reason,
        "details": details,
    }
    with open(SKIP_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

def detect_pdf_type(pdf_bytes):
    """PDF 타입 판별 (스캔본 vs 텍스트레이어).

    반환: "scanned" | "text_layer" | "unknown"
    """
    if not pdf_bytes:
        return "unknown"

    # PDF 스트림에서 텍스트 객체 여부 간편 판별
    # /Font와 /BaseFont가 모두 있으면 텍스트 레이어 가능성 높음
    if b"/Type /Font" in pdf_bytes and b"/BaseFont" in pdf_bytes:
        # 추가 휴리스틱: /Tj (text show) 연산자 확인
        if b"/Tj" in pdf_bytes or b"Tj" in pdf_bytes:
            return "text_layer"

    # /XObject /Image 많으면 스캔본
    if b"/XObject" in pdf_bytes and b"/Image" in pdf_bytes:
        return "scanned"

    # 기본값: 미판별
    return "unknown"

def find_pdf_pages(vol, no):
    """주어진 Vol/No에 대해 가능한 페이지 번호들 찾기.

    jkom.org의 명명 규칙: {vol}_{no}_{page}.pdf
    - page: 1부터 시작, 최대 50페이지 추정
    """
    pages = []

    for page in range(1, 51):  # 최대 50페이지 시도
        filename = f"{vol}_{no}_{page}.pdf"
        url = f"{PDF_UPLOAD_BASE}/{filename}"

        try:
            resp = requests.head(url, timeout=5, allow_redirects=True)
            if resp.status_code == 200:
                size = int(resp.headers.get('content-length', 0))
                if size > 0:
                    pages.append({
                        "page": page,
                        "filename": filename,
                        "url": url,
                        "size": size,
                    })
                else:
                    log_skip(YEAR_TO_VOL.get(vol, '?'), vol, no, f"{page}", "Empty file (0 bytes)", "")
            elif resp.status_code == 404:
                # 연속으로 10개 404 나오면 더 이상 시도하지 않음
                if page > 10 and not pages:
                    break
            else:
                log_skip(YEAR_TO_VOL.get(vol, '?'), vol, no, f"{page}", f"HTTP {resp.status_code}", "")
        except requests.RequestException as e:
            log_skip(YEAR_TO_VOL.get(vol, '?'), vol, no, f"{page}", "Request error", str(e))

        time.sleep(REQUEST_DELAY / 2)  # 요청 간 짧은 딜레이

    return pages

def collect_issue(year, vol, no):
    """호(issue) 수집: 모든 PDF 페이지 찾기."""
    print(f"  🔎 {year} Vol {vol} No {no}...", file=sys.stderr, end=" ", flush=True)

    pages = find_pdf_pages(vol, no)

    if not pages:
        print(f"❌ 없음", file=sys.stderr)
        log_skip(year, vol, no, "all", "No PDFs found", "")
        return None

    print(f"✓ {len(pages)}편", file=sys.stderr, flush=True)

    # 호당 대표 1편만 PDF 타입 판별 (첫 번째 PDF)
    pdf_type = "unknown"
    if pages:
        first_page = pages[0]
        try:
            resp = requests.get(first_page["url"], timeout=10)
            if resp.status_code == 200:
                pdf_type = detect_pdf_type(resp.content)
        except Exception as e:
            log_skip(year, vol, no, f"{first_page['page']}", "PDF type detection error", str(e))

        time.sleep(REQUEST_DELAY)

    # 호 데이터 구성
    articles = []
    for page_info in pages:
        articles.append({
            "number": f"{vol}_{no}_{page_info['page']}",
            "pdf_filename": page_info["filename"],
            "pdf_url": page_info["url"],
            "size_bytes": page_info["size"],
        })

    key = f"{year}_{vol}_{no}"
    return {
        key: {
            "year": year,
            "vol": vol,
            "no": no,
            "articles": articles,
            "pdf_type_representative": pdf_type,
            "count": len(articles),
        }
    }

def collect_all():
    """모든 연도·권호 수집."""
    print(f"📚 JKOM 1979~1985년 수집 시작... ({datetime.now(KST).isoformat(timespec='seconds')})", file=sys.stderr)

    all_data = {}
    total_articles = 0
    total_issues = 0

    for year in sorted(YEAR_TO_VOL.keys()):
        print(f"\n📅 {year}년 처리 중:", file=sys.stderr)
        vol_base = YEAR_TO_VOL[year]

        # 1985년은 3호까지만
        num_issues = 3 if year == 1985 else ISSUES_PER_YEAR

        for no in range(1, num_issues + 1):
            result = collect_issue(year, vol_base, no)
            if result:
                all_data.update(result)
                total_issues += 1
                for key, issue_data in result.items():
                    total_articles += issue_data["count"]
                    print(f"      {key}: {issue_data['pdf_type_representative']}", file=sys.stderr)

            time.sleep(REQUEST_DELAY)

    # 결과 저장
    CANDIDATES_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(CANDIDATES_FILE, "w", encoding="utf-8") as fh:
        json.dump(all_data, fh, ensure_ascii=False, indent=1)

    # 최종 보고
    print(f"\n✅ 수집 완료!", file=sys.stderr)
    print(f"   권호: {total_issues}", file=sys.stderr)
    print(f"   총 편수: {total_articles}", file=sys.stderr)
    print(f"   저장: {CANDIDATES_FILE}", file=sys.stderr)

    # 타입별 집계 (호당 대표 1편 기준)
    scanned_count = sum(1 for v in all_data.values() if v.get("pdf_type_representative") == "scanned")
    text_layer_count = sum(1 for v in all_data.values() if v.get("pdf_type_representative") == "text_layer")
    unknown_count = sum(1 for v in all_data.values() if v.get("pdf_type_representative") == "unknown")

    print(f"\n📊 PDF 타입 분포 (호당 대표 1편 기준):")
    print(f"   스캔본 (OCR+번역+오디오): {scanned_count}호", file=sys.stderr)
    print(f"   텍스트레이어 (요약+오디오): {text_layer_count}호", file=sys.stderr)
    print(f"   미판별 (unknown): {unknown_count}호", file=sys.stderr)

    return total_issues, total_articles

if __name__ == "__main__":
    collect_all()
