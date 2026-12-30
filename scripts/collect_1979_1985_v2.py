#!/usr/bin/env python3
"""JKOM 1979~1985년 순차 수집 스크립트 (v2 - 이중 소스)

두 가지 소스에서 수집:
1. 1979년: upload/{16}_{no}_{page}.pdf (기존 패턴)
2. 1980~1985년: /current/index.php?year=YYYY&vol=X&no=Y (현재 아카이브)
   - 각 호 페이지에서 PDF 링크 추출

호당 대표 1편만 PDF 타입 판별 (detect_pdf_type)
사이트 부하 방지: 요청 간 2초 딜레이
"""

import json
import time
import re
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
import requests
from bs4 import BeautifulSoup
import sys

KST = ZoneInfo("Asia/Seoul")
SCRIPTS_DIR = Path(__file__).resolve().parent
BASE = SCRIPTS_DIR.parent
CANDIDATES_FILE = BASE / "data" / "candidates" / "jkom_1979_1985_articles.json"
SKIP_LOG = BASE / "logs" / "jkom_1979_1985_skip.jsonl"

JKOM_BASE = "https://www.jkom.org"
REQUEST_DELAY = 2.0

# 1980~1985년 아카이브 매핑 (year → vol)
YEAR_TO_VOL_CURRENT = {
    1980: 16,
    1981: 2,
    1982: 3,
    1983: 4,
    1984: 5,
    1985: 6,
}

def log_skip(year, vol, no, reason, details=""):
    """skip 로그 기록."""
    SKIP_LOG.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": datetime.now(KST).isoformat(timespec="seconds"),
        "year": year,
        "vol": vol,
        "no": no,
        "reason": reason,
        "details": details,
    }
    with open(SKIP_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

def detect_pdf_type(pdf_bytes):
    """PDF 타입 판별 (스캔본 vs 텍스트레이어)."""
    if not pdf_bytes:
        return "unknown"

    if b"/Type /Font" in pdf_bytes and b"/BaseFont" in pdf_bytes:
        if b"/Tj" in pdf_bytes or b"Tj" in pdf_bytes:
            return "text_layer"

    if b"/XObject" in pdf_bytes and b"/Image" in pdf_bytes:
        return "scanned"

    return "unknown"

def collect_1979_upload():
    """1979년: upload/{16}_{no}_{page}.pdf 패턴으로 수집."""
    print(f"\n📅 1979년 수집 (upload 패턴)...", file=sys.stderr)

    year_data = {}
    vol = 16
    base_url = f"{JKOM_BASE}/upload"

    # 1979년 1~4호
    for no in range(1, 5):
        print(f"  🔎 1979 Vol {vol} No {no}...", file=sys.stderr, end=" ", flush=True)

        pages = []
        for page in range(1, 51):  # 최대 50페이지
            filename = f"{vol}_{no}_{page}.pdf"
            url = f"{base_url}/{filename}"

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
                elif resp.status_code != 404:
                    log_skip(1979, vol, no, f"HTTP {resp.status_code}", f"page {page}")
            except Exception as e:
                log_skip(1979, vol, no, "Request error", f"page {page}: {str(e)}")

            time.sleep(REQUEST_DELAY / 10)

        if not pages:
            print(f"❌ 없음", file=sys.stderr)
            log_skip(1979, vol, no, "No PDFs found", "")
            continue

        print(f"✓ {len(pages)}편", file=sys.stderr, flush=True)

        # 호당 대표 1편 PDF 타입 판별
        pdf_type = "unknown"
        try:
            resp = requests.get(pages[0]["url"], timeout=10)
            if resp.status_code == 200:
                pdf_type = detect_pdf_type(resp.content)
        except Exception as e:
            log_skip(1979, vol, no, "PDF type error", str(e))

        time.sleep(REQUEST_DELAY)

        # 호 데이터 저장
        articles = []
        for page_info in pages:
            articles.append({
                "number": f"{vol}_{no}_{page_info['page']}",
                "pdf_filename": page_info["filename"],
                "pdf_url": page_info["url"],
                "size_bytes": page_info["size"],
            })

        key = f"1979_{vol}_{no}"
        year_data[key] = {
            "year": 1979,
            "vol": vol,
            "no": no,
            "articles": articles,
            "pdf_type_representative": pdf_type,
            "count": len(articles),
        }

    return year_data

def collect_1980_1985_current():
    """1980~1985년: /current/index.php?year=YYYY&vol=X&no=Y에서 수집."""
    print(f"\n📅 1980~1985년 수집 (현재 아카이브)...", file=sys.stderr)

    year_data = {}

    for year in sorted(YEAR_TO_VOL_CURRENT.keys()):
        vol = YEAR_TO_VOL_CURRENT[year]
        print(f"  📌 {year}년 (Vol {vol})...", file=sys.stderr)

        # 최대 4호 (연 2회 발행이 대부분이므로 no=1,2 먼저 시도)
        for no in range(1, 5):
            print(f"    🔎 No {no}...", file=sys.stderr, end=" ", flush=True)

            url = f"{JKOM_BASE}/current/index.php?year={year}&vol={vol}&no={no}"

            try:
                resp = requests.get(url, timeout=10)
                if resp.status_code != 200:
                    print(f"❌ HTTP {resp.status_code}", file=sys.stderr)
                    log_skip(year, vol, no, f"HTTP {resp.status_code}", "")
                    time.sleep(REQUEST_DELAY)
                    continue

                soup = BeautifulSoup(resp.text, 'html.parser')

                # PDF 링크 추출
                pdf_links = soup.find_all('a', href=True)
                pdfs = [l['href'] for l in pdf_links if 'pdf' in l['href'].lower() or 'upload' in l['href'].lower()]

                if not pdfs:
                    # 발행되지 않은 호
                    print(f"없음", file=sys.stderr)
                    log_skip(year, vol, no, "No PDFs on page", "")
                    time.sleep(REQUEST_DELAY)
                    continue

                # PDF URL 정규화
                articles = []
                for pdf_href in pdfs:
                    if pdf_href.startswith('http'):
                        pdf_url = pdf_href
                    elif pdf_href.startswith('/'):
                        pdf_url = f"{JKOM_BASE}{pdf_href}"
                    else:
                        # 상대 경로 처리
                        pdf_url = f"{JKOM_BASE}/{pdf_href}"

                    articles.append({
                        "number": f"{year}_{vol}_{no}_" + Path(pdf_url).stem,
                        "pdf_filename": Path(pdf_url).name,
                        "pdf_url": pdf_url,
                    })

                if not articles:
                    print(f"❌ 파싱 실패", file=sys.stderr)
                    log_skip(year, vol, no, "PDF parsing failed", "")
                    time.sleep(REQUEST_DELAY)
                    continue

                print(f"✓ {len(articles)}편", file=sys.stderr, flush=True)

                # 호당 대표 1편 PDF 타입 판별
                pdf_type = "unknown"
                try:
                    resp = requests.get(articles[0]["pdf_url"], timeout=10)
                    if resp.status_code == 200:
                        pdf_type = detect_pdf_type(resp.content)
                except Exception as e:
                    log_skip(year, vol, no, "PDF type error", str(e))

                time.sleep(REQUEST_DELAY)

                # 호 데이터 저장
                key = f"{year}_{vol}_{no}"
                year_data[key] = {
                    "year": year,
                    "vol": vol,
                    "no": no,
                    "articles": articles,
                    "pdf_type_representative": pdf_type,
                    "count": len(articles),
                }

            except Exception as e:
                print(f"❌ {e}", file=sys.stderr)
                log_skip(year, vol, no, "Exception", str(e))

            time.sleep(REQUEST_DELAY)

    return year_data

def main():
    """메인 수집 로직."""
    print(f"📚 JKOM 1979~1985년 수집 시작... ({datetime.now(KST).isoformat(timespec='seconds')})", file=sys.stderr)

    all_data = {}
    total_articles = 0
    total_issues = 0

    # 1979년: upload 패턴
    data_1979 = collect_1979_upload()
    all_data.update(data_1979)

    # 1980~1985년: 현재 아카이브
    data_1980_1985 = collect_1980_1985_current()
    all_data.update(data_1980_1985)

    # 통계 계산
    for issue_data in all_data.values():
        total_articles += issue_data["count"]
        total_issues += 1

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
    main()
