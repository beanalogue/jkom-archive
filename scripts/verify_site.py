#!/usr/bin/env python3
"""site/ 로컬 서버 렌더링·상호작용 검증 (Playwright chromium).

- 데스크톱 1280×900 · 모바일 390×844
- 콘솔 오류 · 페이지 오류 · 요청 실패 0건
- 대시보드(201호) · 권호 칩 201개 · 논문 목록 4편 · 연도/권호 필터 · 검색 · 빈 상태
- 상세: 탭 전환(복원 원문/현대어 번역/핵심 요약/검수 메모) · 대본 보기 토글 · 오디오 메타데이터 로드·재생 시작
- 스크린샷: shots/desktop_home.png, desktop_article_99.png, mobile_home.png, mobile_article_99.png
- 결과: shots/verify_report.json
"""
from __future__ import annotations

import functools
import http.server
import json
import socketserver
import sys
import threading
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = Path(__file__).resolve().parents[1]
SITE = BASE / "site"
SHOTS = BASE / "shots"
SHOTS.mkdir(exist_ok=True)


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):  # noqa: D401
        pass


def serve_site():
    handler = functools.partial(QuietHandler, directory=str(SITE))
    httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, port


def main():
    httpd, port = serve_site()
    base = f"http://127.0.0.1:{port}"
    report = {"base_url": base, "checks": [], "errors": [], "failed_requests": [], "screenshots": []}
    failures = []

    def check(name, cond, detail=""):
        report["checks"].append({"name": name, "ok": bool(cond), "detail": str(detail)[:300]})
        print(("PASS " if cond else "FAIL ") + name + (f" — {detail}" if detail else ""))
        if not cond:
            failures.append(name)

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])

        # ---------------- desktop ----------------
        ctx = browser.new_context(viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        errors, failed = [], []
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        page.on("requestfailed", lambda r: failed.append(f"{r.url} :: {r.failure}"))

        page.goto(f"{base}/index.html", wait_until="networkidle")
        page.wait_for_selector(".paper-card")

        n_chips = page.locator("#issue-chips .chip").count()
        n_cards = page.locator(".paper-card").count()
        check("desktop: 권·호 칩 201개", n_chips == 201, f"chips={n_chips}")
        check("desktop: 논문 카드 4편", n_cards == 4, f"cards={n_cards}")
        stat_vals = page.locator(".stat-card .value").all_inner_texts()
        check("desktop: 대시보드 통계 카드", len(stat_vals) == 5, stat_vals)
        hero = page.locator(".hero h1").inner_text()
        check("desktop: 히어로 제목", "대한한의학회지" in hero, hero)
        badge = page.locator(".ai-badge").first.inner_text()
        check("desktop: AI 초안 배지", "검수 전" in badge, badge)

        page.screenshot(path=str(SHOTS / "desktop_home.png"), full_page=True)
        report["screenshots"].append("shots/desktop_home.png")

        # 연도·권호 필터
        page.select_option("#filter-year", "1963")
        page.wait_for_timeout(150)
        check("filter: 연도 1963 → 3편", page.locator(".paper-card").count() == 3,
              page.locator("#result-count").inner_text())
        page.select_option("#filter-issue", "1963_1_1")
        page.wait_for_timeout(150)
        check("filter: 1권 1호 → 2편", page.locator(".paper-card").count() == 2,
              page.locator("#result-count").inner_text())
        page.fill("#filter-q", "甘草")
        page.wait_for_timeout(150)
        check("search: '甘草' → 1편", page.locator(".paper-card").count() == 1,
              page.locator("#result-count").inner_text())
        page.fill("#filter-q", "")
        page.select_option("#filter-year", "")
        page.wait_for_timeout(150)
        check("filter 초기화 → 4편", page.locator(".paper-card").count() == 4)

        # 칩 클릭(전산화 전 호 → 빈 상태 안내)
        page.click('#issue-chips .chip[data-issue="1963_1_2"]')
        page.wait_for_timeout(200)
        empty_txt = page.locator(".empty-state").inner_text()
        check("chip: 1권 2호(대기) → 빈 상태 안내", "1963년 1권 2호" in empty_txt and "대기" in empty_txt,
              empty_txt[:120])
        page.click('#issue-chips .chip[data-issue="1963_1_1"]')
        page.wait_for_timeout(200)
        check("chip: 1권 1호 → 2편", page.locator(".paper-card").count() == 2)
        # 필터 초기화 후 상세로
        page.select_option("#filter-year", "")
        page.wait_for_timeout(150)

        page.click('.paper-card[data-id="1963_1_1_99"]')
        page.wait_for_selector(".detail-title")
        page.wait_for_function(
            "Array.from(document.querySelectorAll('audio')).every(a => a.readyState >= 1)",
            timeout=15000)
        check("detail: 제목", "灼藥과 甘草" in page.locator(".detail-title").inner_text(),
              page.locator(".detail-title").inner_text())
        check("detail: jkom.org 원본 링크 버튼",
              page.locator('a.btn-primary[href*="jkom.org"]').count() == 1)
        src_link = page.locator('a.btn-primary').get_attribute("href")
        check("detail: 원본 링크가 jkom.org PDF", src_link == "https://www.jkom.org/upload/1_1_5.pdf", src_link)

        audios = page.evaluate(
            "Array.from(document.querySelectorAll('audio')).map(a => ({src: a.currentSrc, duration: a.duration, ready: a.readyState}))")
        report["desktop_audio"] = audios
        check("detail: 오디오 2개 로드", len(audios) == 2 and all(a["duration"] > 60 for a in audios), audios)

        # 재생 시작 확인 (나레이션 1초)
        play_res = page.evaluate(
            """async () => {
                const a = document.getElementById('audio-narration');
                try { await a.play(); } catch (e) { return {error: String(e)}; }
                await new Promise(r => setTimeout(r, 1200));
                const t = a.currentTime; a.pause();
                return {currentTime: t};
            }""")
        report["desktop_play"] = play_res
        check("detail: 나레이션 재생 시작(currentTime>0)", play_res.get("currentTime", 0) > 0.2, play_res)

        # 탭 전환
        art = json.loads((SITE / "data" / "articles" / "1963_1_1_99.json").read_text(encoding="utf-8"))
        page.click("#tab-translation")
        page.wait_for_timeout(120)
        panel_txt = page.locator("#tab-panel").inner_text()
        snippet = art["texts"]["modern_translation"].strip().split("\n")[0][:20]
        check("tab: 현대어 번역 전환", snippet in panel_txt, snippet)
        page.click("#tab-summary")
        page.wait_for_timeout(120)
        panel_txt = page.locator("#tab-panel").inner_text()
        check("tab: 핵심 요약 전환", art["summary"].strip().split("\n")[0][:20] in panel_txt)
        page.click("#tab-review")
        page.wait_for_timeout(120)
        n_rev = page.locator("#tab-panel .review-list li").count()
        corr_summary = page.locator("#tab-panel details.corrections summary").inner_text()
        check("tab: 검수 메모 전환", n_rev == len(art["review_candidates"]) and "교정 내역" in corr_summary,
              f"items={n_rev}, corr={corr_summary}")
        page.click("#tab-original")
        page.wait_for_timeout(120)
        check("tab: 복원 원문 전환",
              art["texts"]["restored_original"].strip().split("\n")[0][:15] in page.locator("#tab-panel").inner_text())
        active = page.locator(".tab-btn.active").get_attribute("data-tab")
        check("tab: 활성 탭 표시", active == "original", active)

        # 대본 보기 토글
        page.click('.script-toggle[data-script="narration"]')
        page.wait_for_timeout(100)
        check("script: 나레이션 대본 열림",
              page.locator("#script-narration").is_visible()
              and len(page.locator("#script-narration").inner_text()) > 200)
        page.click('.script-toggle[data-script="narration"]')
        page.wait_for_timeout(100)
        check("script: 나레이션 대본 닫힘", not page.locator("#script-narration").is_visible())
        page.click('.script-toggle[data-script="dialogue"]')
        page.wait_for_timeout(100)
        n_turns = page.locator("#script-dialogue .turn").count()
        check("script: 대담 대본 열림(발화 13개)", page.locator("#script-dialogue").is_visible() and n_turns == 13,
              f"turns={n_turns}")
        page.click('.script-toggle[data-script="dialogue"]')

        page.screenshot(path=str(SHOTS / "desktop_article_99.png"), full_page=True)
        report["screenshots"].append("shots/desktop_article_99.png")

        # 뒤로 → 텍스트 전용(시범) 논문
        page.click(".back-link")
        page.wait_for_selector(".paper-card")
        page.click('.paper-card[data-id="1963_1_4_133"]')
        page.wait_for_selector(".audio-empty")
        check("detail: 텍스트 전용 시범 논문 안내", "음성은 아직" in page.locator(".audio-empty").inner_text())
        page.click("#tab-translation")
        page.wait_for_timeout(120)
        check("detail: 시범 논문 탭도 동작", len(page.locator("#tab-panel").inner_text()) > 200)

        report["errors"].extend(errors)
        report["failed_requests"].extend(failed)
        check("desktop: 콘솔 오류 0", len(errors) == 0, errors[:5])
        check("desktop: 요청 실패 0", len(failed) == 0, failed[:5])
        ctx.close()

        # ---------------- mobile ----------------
        ctx2 = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2,
                                   is_mobile=True, has_touch=True)
        mp = ctx2.new_page()
        merrors, mfailed = [], []
        mp.on("console", lambda m: merrors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None)
        mp.on("pageerror", lambda e: merrors.append(f"pageerror: {e}"))
        mp.on("requestfailed", lambda r: mfailed.append(f"{r.url} :: {r.failure}"))

        mp.goto(f"{base}/index.html", wait_until="networkidle")
        mp.wait_for_selector(".paper-card")
        sw = mp.evaluate("document.documentElement.scrollWidth")
        check("mobile: 가로 넘침 없음(홈)", sw <= 391, f"scrollWidth={sw}")
        check("mobile: 카드 4편", mp.locator(".paper-card").count() == 4)
        mp.screenshot(path=str(SHOTS / "mobile_home.png"), full_page=True)
        report["screenshots"].append("shots/mobile_home.png")

        mp.click('.paper-card[data-id="1963_1_1_99"]')
        mp.wait_for_selector(".detail-title")
        mp.wait_for_function(
            "Array.from(document.querySelectorAll('audio')).every(a => a.readyState >= 1)", timeout=15000)
        sw2 = mp.evaluate("document.documentElement.scrollWidth")
        check("mobile: 가로 넘침 없음(상세)", sw2 <= 391, f"scrollWidth={sw2}")
        mp.click("#tab-review")
        mp.wait_for_timeout(120)
        check("mobile: 검수 메모 탭", mp.locator("#tab-panel .review-list li").count() == 20)
        mp.click("#tab-original")
        mp.wait_for_timeout(120)
        mp.screenshot(path=str(SHOTS / "mobile_article_99.png"), full_page=True)
        report["screenshots"].append("shots/mobile_article_99.png")
        check("mobile: 콘솔 오류 0", len(merrors) == 0, merrors[:5])
        check("mobile: 요청 실패 0", len(mfailed) == 0, mfailed[:5])
        ctx2.close()

        browser.close()

    httpd.shutdown()
    report["failures"] = failures
    report["ok"] = len(failures) == 0
    (SHOTS / "verify_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nRESULT: {'ALL PASS' if not failures else 'FAILURES: ' + ', '.join(failures)}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
