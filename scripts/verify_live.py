#!/usr/bin/env python3
"""라이브 GitHub Pages 검증 — https://beanalogue.github.io/jkom-archive/

- 데스크톱 1280×900 · 모바일 390×844
- HTTP 200 · 콘솔 오류 0 · 요청 실패 0 · 4xx/5xx 응답 0
- 홈: 칩 201 · 카드 4편 · 통계
- 99번 상세: 제목 · jkom.org 원본 링크 · 1인 나레이션/2인 대담 MP3 로드 + 각각 재생 시작(currentTime>0)
- 스크린샷: shots/live_desktop_home.png, shots/live_desktop_article_99.png,
            shots/live_mobile_home.png, shots/live_mobile_article_99.png
- 결과: shots/verify_live_report.json
"""
from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = Path(__file__).resolve().parents[1]
SHOTS = BASE / "shots"
SHOTS.mkdir(exist_ok=True)
URL = "https://beanalogue.github.io/jkom-archive/"


def main() -> int:
    report = {"url": URL, "checks": [], "http_errors": [], "console_errors": [], "failed_requests": [],
              "screenshots": [], "audio": {}}
    failures = []

    def check(name, cond, detail=""):
        report["checks"].append({"name": name, "ok": bool(cond), "detail": str(detail)[:400]})
        print(("PASS " if cond else "FAIL ") + name + (f" — {detail}" if detail else ""))
        if not cond:
            failures.append(name)

    # 1) HTTP 200
    req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        status = resp.status
        body = resp.read().decode("utf-8", "replace")
    report["http_status"] = status
    check("HTTP 200", status == 200, f"status={status}")
    check("index.html 응답 본문(제목)", "대한한의학회지 구논문 아카이브" in body and "<title>" in body,
          body[body.find("<title>"):body.find("</title>") + 8])

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage",
                                          "--autoplay-policy=no-user-gesture-required"])
        # ---------------- desktop ----------------
        ctx = browser.new_context(viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        errors, failed, http_err = [], [], []
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        media_aborts = []
        audio_resp = []

        def on_fail(r):
            # 미디어는 pause()/요소 제거 시 Chromium이 범위 요청을 ERR_ABORTED로 끊는다(로드·재생은 이미 성공).
            if r.failure == "net::ERR_ABORTED" and r.resource_type == "media":
                media_aborts.append(r.url)
            else:
                failed.append(f"{r.url} :: {r.failure}")

        page.on("requestfailed", on_fail)
        page.on("response", lambda r: (http_err.append(f"{r.status} {r.url}") if r.status >= 400 else None,
                                       audio_resp.append(f"{r.status} {r.url}") if r.request.resource_type == "media" else None))

        resp = page.goto(URL, wait_until="networkidle", timeout=60000)
        report["nav_status"] = resp.status if resp else None
        check("desktop: 내비게이션 200", resp is not None and resp.status == 200, report["nav_status"])
        page.wait_for_selector(".paper-card")

        check("desktop: 권·호 칩 201개", page.locator("#issue-chips .chip").count() == 201,
              f"chips={page.locator('#issue-chips .chip').count()}")
        check("desktop: 논문 카드 4편", page.locator(".paper-card").count() == 4,
              f"cards={page.locator('.paper-card').count()}")
        stat_vals = page.locator(".stat-card .value").all_inner_texts()
        check("desktop: 대시보드 통계 카드 5개", len(stat_vals) == 5, stat_vals)
        hero = page.locator(".hero h1").inner_text()
        check("desktop: 히어로 제목", "대한한의학회지" in hero, hero)
        badge = page.locator(".ai-badge").first.inner_text()
        check("desktop: AI 초안 배지", "검수 전" in badge, badge)
        page.screenshot(path=str(SHOTS / "live_desktop_home.png"), full_page=True)
        report["screenshots"].append("shots/live_desktop_home.png")

        # 99번 상세
        page.click('.paper-card[data-id="1963_1_1_99"]')
        page.wait_for_selector(".detail-title")
        page.wait_for_function(
            "Array.from(document.querySelectorAll('audio')).every(a => a.readyState >= 1)", timeout=20000)
        check("desktop: 99번 상세 hash 이동", "#/article/1963_1_1_99" in page.url, page.url)
        title = page.locator(".detail-title").inner_text()
        check("detail: 제목", "灼藥과 甘草" in title, title)
        src_link = page.locator("a.btn-primary").get_attribute("href")
        check("detail: jkom.org 원본 링크", src_link == "https://www.jkom.org/upload/1_1_5.pdf", src_link)

        audios = page.evaluate(
            "Array.from(document.querySelectorAll('audio')).map(a => ({id: a.id, src: a.currentSrc,"
            " duration: a.duration, ready: a.readyState, error: a.error ? a.error.code : null}))")
        report["audio"]["desktop_load"] = audios
        check("detail: 오디오 2개 로드(나레이션 124.2s·대담 211.99s)",
              len(audios) == 2
              and all(a["error"] is None and a["duration"] > 60 for a in audios)
              and abs(audios[0]["duration"] - 124.2) < 1.0 and abs(audios[1]["duration"] - 211.99) < 1.0,
              audios)

        for el_id, label in (("audio-narration", "1인 설명 나레이션"), ("audio-dialogue", "2인 대담")):
            play_res = page.evaluate(
                """async (id) => {
                    const a = document.getElementById(id);
                    a.currentTime = 0;
                    try { await a.play(); } catch (e) { return {error: String(e)}; }
                    await new Promise(r => setTimeout(r, 1500));
                    const t = a.currentTime; a.pause();
                    return {currentTime: t, src: a.currentSrc};
                }""", el_id)
            report["audio"][el_id] = play_res
            check(f"detail: {label} 재생 시작(currentTime>0.2)", play_res.get("currentTime", 0) > 0.2, play_res)

        # 탭·대본 동작(라이브)
        page.click("#tab-translation")
        page.wait_for_timeout(150)
        check("tab: 현대어 번역 전환", len(page.locator("#tab-panel").inner_text()) > 1000,
              len(page.locator("#tab-panel").inner_text()))
        page.click("#tab-review")
        page.wait_for_timeout(150)
        check("tab: 검수 메모 20건", page.locator("#tab-panel .review-list li").count() == 20,
              page.locator("#tab-panel .review-list li").count())
        page.click("#tab-original")
        page.wait_for_timeout(150)
        page.click('.script-toggle[data-script="dialogue"]')
        page.wait_for_timeout(120)
        check("script: 대담 대본 13발화", page.locator("#script-dialogue .turn").count() == 13,
              page.locator("#script-dialogue .turn").count())
        page.click('.script-toggle[data-script="dialogue"]')

        page.screenshot(path=str(SHOTS / "live_desktop_article_99.png"), full_page=True)
        report["screenshots"].append("shots/live_desktop_article_99.png")

        report["console_errors"].extend(errors)
        report["failed_requests"].extend(failed)
        report["http_errors"].extend(http_err)
        report["audio"]["desktop_responses"] = audio_resp
        report["audio"]["desktop_media_aborts_after_pause"] = media_aborts
        check("desktop: 오디오 응답 200/206", len(audio_resp) >= 2 and all(x.split()[0] in ("200", "206") for x in audio_resp),
              audio_resp[:4])
        check("desktop: 콘솔 오류 0", len(errors) == 0, errors[:5])
        check("desktop: 요청 실패 0(미디어 일시정지 중단 제외)", len(failed) == 0, failed[:5])
        check("desktop: 4xx/5xx 응답 0", len(http_err) == 0, http_err[:5])
        ctx.close()

        # ---------------- mobile ----------------
        ctx2 = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2,
                                   is_mobile=True, has_touch=True)
        mp = ctx2.new_page()
        merrors, mfailed, mhttp = [], [], []
        mp.on("console", lambda m: merrors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None)
        mp.on("pageerror", lambda e: merrors.append(f"pageerror: {e}"))
        mmedia_aborts = []

        def on_mfail(r):
            if r.failure == "net::ERR_ABORTED" and r.resource_type == "media":
                mmedia_aborts.append(r.url)
            else:
                mfailed.append(f"{r.url} :: {r.failure}")

        mp.on("requestfailed", on_mfail)
        mp.on("response", lambda r: mhttp.append(f"{r.status} {r.url}") if r.status >= 400 else None)

        mresp = mp.goto(URL, wait_until="networkidle", timeout=60000)
        check("mobile: 내비게이션 200", mresp is not None and mresp.status == 200,
              mresp.status if mresp else None)
        mp.wait_for_selector(".paper-card")
        sw = mp.evaluate("document.documentElement.scrollWidth")
        check("mobile: 가로 넘침 없음(홈)", sw <= 391, f"scrollWidth={sw}")
        check("mobile: 카드 4편", mp.locator(".paper-card").count() == 4)
        mp.screenshot(path=str(SHOTS / "live_mobile_home.png"), full_page=True)
        report["screenshots"].append("shots/live_mobile_home.png")

        mp.click('.paper-card[data-id="1963_1_1_99"]')
        mp.wait_for_selector(".detail-title")
        mp.wait_for_function(
            "Array.from(document.querySelectorAll('audio')).every(a => a.readyState >= 1)", timeout=20000)
        check("mobile: 99번 상세 hash 이동", "#/article/1963_1_1_99" in mp.url, mp.url)
        sw2 = mp.evaluate("document.documentElement.scrollWidth")
        check("mobile: 가로 넘침 없음(상세)", sw2 <= 391, f"scrollWidth={sw2}")
        maudios = mp.evaluate(
            "Array.from(document.querySelectorAll('audio')).map(a => ({id: a.id, duration: a.duration,"
            " ready: a.readyState, error: a.error ? a.error.code : null}))")
        report["audio"]["mobile_load"] = maudios
        check("mobile: 오디오 2개 로드", len(maudios) == 2 and all(a["error"] is None and a["duration"] > 60 for a in maudios),
              maudios)
        mplay = mp.evaluate(
            """async () => {
                const a = document.getElementById('audio-dialogue');
                try { await a.play(); } catch (e) { return {error: String(e)}; }
                await new Promise(r => setTimeout(r, 1200));
                const t = a.currentTime; a.pause();
                return {currentTime: t};
            }""")
        report["audio"]["mobile_dialogue_play"] = mplay
        check("mobile: 2인 대담 재생 시작", mplay.get("currentTime", 0) > 0.2, mplay)
        mp.click("#tab-review")
        mp.wait_for_timeout(150)
        check("mobile: 검수 메모 탭 20건", mp.locator("#tab-panel .review-list li").count() == 20)
        mp.click("#tab-original")
        mp.wait_for_timeout(150)
        mp.screenshot(path=str(SHOTS / "live_mobile_article_99.png"), full_page=True)
        report["screenshots"].append("shots/live_mobile_article_99.png")
        report["console_errors"].extend(merrors)
        report["failed_requests"].extend(mfailed)
        report["http_errors"].extend(mhttp)
        report["audio"]["mobile_media_aborts_after_pause"] = mmedia_aborts
        check("mobile: 콘솔 오류 0", len(merrors) == 0, merrors[:5])
        check("mobile: 요청 실패 0(미디어 일시정지 중단 제외)", len(mfailed) == 0, mfailed[:5])
        check("mobile: 4xx/5xx 응답 0", len(mhttp) == 0, mhttp[:5])
        ctx2.close()
        browser.close()

    report["failures"] = failures
    report["ok"] = len(failures) == 0
    (SHOTS / "verify_live_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nRESULT: {'ALL PASS' if not failures else 'FAILURES: ' + ', '.join(failures)} "
          f"— checks {sum(1 for c in report['checks'] if c['ok'])}/{len(report['checks'])}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
