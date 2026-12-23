#!/usr/bin/env python3
"""JKOM restore 청크 분할 · 재시도 · JSON 파싱 재요청 · TTS 보완 단위 테스트 (실제 API 호출 0건).

검증 범위
  - split_ocr_chunks: 짧은 원문=1청크(기존 동일) · 페이지 경계 분할 · 한 페이지 초과 분할 · 줄/문자 경계 분할
  - merge_restore_results: original_corrected 병합(page 표시 제거) · 교정/검수 배열 병합 · usage/elapsed 합산
  - upstage_client.solar_json: ReadTimeout 지수 백오프 재시도 · finish_reason=length → SolarLengthExceeded
    · JSON 코드펜스/잡문 정리 파싱 · 파싱 실패 재요청 · HTTP 5xx 재시도 / 4xx 즉시 실패
  - step_restore: 긴 원문 청크 호출 · finish_reason=length 시 더 작게 분할 재시도 · 청크 캐시 재사용
  - compress_dialogue_by_pair_selection: 압축 후 대담이 너무 짧아지지 않게(≥1,000자) 블록 보충
  - step_tts: 검증 불합격(checks_passed=False) 캐시는 재사용하지 않고 재합성

실행: python3 scripts/test_restore_chunking.py   (전부 PASS면 exit 0)
"""
from __future__ import annotations

import json
import logging
import sys
import tempfile
from pathlib import Path

import requests

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

import process_one as po  # noqa: E402
import tts_engine  # noqa: E402
import upstage_client as uc  # noqa: E402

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


def _quiet_log():
    log = logging.getLogger("test_restore_chunking")
    log.handlers.clear()
    log.addHandler(logging.NullHandler())
    log.propagate = False
    return log


def _meta():
    return {"number": "139", "year": 1963, "volume": 1, "issue": 5,
            "title": "테스트 논문", "authors": "홍길동", "pdf_filename": "1_5_10.pdf",
            "pdf_url": "https://www.jkom.org/upload/1_5_10.pdf"}


def _page_text(page_no: int, body: str) -> str:
    return f"=== page {page_no} ===\n[HEADER] 1-5\n{body}\n[FOOTER] -{page_no}-"


def _content_lines(chunks: list[str]) -> list[str]:
    out = []
    for ch in chunks:
        for ln in ch.splitlines():
            if not ln.strip():
                continue
            if po._PAGE_MARK_LINE_RE.match(ln):
                continue
            out.append(ln)
    return out


# --------------------------------------------------------------------------- #
# 1) split_ocr_chunks
# --------------------------------------------------------------------------- #
@test("split_ocr_chunks: 짧은 원문은 그대로 1청크")
def test_split_single():
    txt = _page_text(1, "가" * 500 + "\n" + "나" * 400)
    chunks = po.split_ocr_chunks(txt, max_chars=2400)
    check(len(chunks) == 1, "2400자 이하 → 1청크", len(chunks))
    check(chunks[0] == txt, "원문 그대로 보존")


@test("split_ocr_chunks: 여러 페이지 → 페이지 경계로 묶고 max_chars 이하")
def test_split_multipage():
    pages = [_page_text(i, f"제{i}쪽 본문 " + ("다" * 700)) for i in range(1, 6)]
    txt = "\n\n".join(pages)
    chunks = po.split_ocr_chunks(txt, max_chars=2400)
    check(len(chunks) >= 2, "긴 원문 → 2청크 이상", len(chunks))
    check(all(len(c) <= 2400 for c in chunks), "모든 청크 ≤ 2400자", [len(c) for c in chunks])
    for i, c in enumerate(chunks, 1):
        check(c.lstrip().startswith("=== page "), f"청크{i} 페이지 표시로 시작", c[:30])
    check(_content_lines(chunks) == _content_lines([txt]), "본문 줄 순서·내용 손실 없음")
    marks = [ln for c in chunks for ln in c.splitlines() if po._PAGE_MARK_LINE_RE.match(ln)]
    check([m for m in marks] == [f"=== page {i} ===" for i in range(1, 6)], "페이지 표시 보존", marks)


@test("split_ocr_chunks: 한 페이지가 max_chars 초과 → 페이지 안에서 문단 경계로 분할")
def test_split_big_page():
    paras = [f"문단{i} " + ("라" * 600) for i in range(1, 6)]
    txt = _page_text(1, "\n\n".join(paras)) + "\n\n" + _page_text(2, "둘째쪽 " + "마" * 300)
    chunks = po.split_ocr_chunks(txt, max_chars=1600)
    check(len(chunks) >= 3, "1쪽 분할 + 2쪽 → 3청크 이상", len(chunks))
    check(all(len(c) <= 1600 for c in chunks), "모든 청크 ≤ 1600자", [len(c) for c in chunks])
    check(all(c.splitlines()[0] == "=== page 1 ===" or c.splitlines()[0] == "=== page 2 ==="
              for c in chunks), "각 청크 첫 줄은 페이지 표시")
    check(_content_lines(chunks) == _content_lines([txt]), "본문 줄 보존")
    n_p1 = sum(1 for c in chunks if c.splitlines()[0] == "=== page 1 ===")
    check(n_p1 >= 2, "1쪽이 여러 청크로 쪼개짐", n_p1)


@test("split_ocr_chunks: 빈 줄 없는 한 덩어리 본문도 문자 경계로 분할(손실 0)")
def test_split_giant_paragraph():
    body = "".join(f"{i:04d}문장입니다. " for i in range(200))  # 약 2,600자, 빈 줄 없음
    txt = _page_text(3, body)
    chunks = po.split_ocr_chunks(txt, max_chars=900)
    check(len(chunks) >= 3, "긴 한 줄 → 여러 청크", len(chunks))
    check(all(len(c) <= 900 for c in chunks), "모든 청크 ≤ 900자", [len(c) for c in chunks])
    check(all(c.splitlines()[0] == "=== page 3 ===" for c in chunks), "각 조각에 페이지 표시")
    check(" ".join(_content_lines(chunks)).replace(" ", "") == " ".join(_content_lines([txt])).replace(" ", ""),
          "문자 손실·중복 없음")


# --------------------------------------------------------------------------- #
# 2) merge_restore_results
# --------------------------------------------------------------------------- #
@test("merge_restore_results: 본문 합치기(page 표시 제거) · 배열 병합 · usage/elapsed 합산")
def test_merge_results():
    results = [
        {"analysis": {"original_corrected": "=== page 1 ===\n첫째 청크 본문",
                      "ocr_corrections": [{"ocr": "a", "corrected": "b", "reason": "r1"}],
                      "review_candidates": [{"location": "p1", "issue": "i1", "detail": "d1"}]},
         "meta": {"response_model": "solar-pro4", "elapsed_sec": 11.5,
                  "usage": {"prompt_tokens": 100, "completion_tokens": 200, "total_tokens": 300},
                  "finish_reason": "stop", "max_tokens": 16000, "attempts": 1}},
        {"analysis": {"original_corrected": "=== page 2 ===\n둘째 청크 본문",
                      "ocr_corrections": [{"ocr": "c", "corrected": "d", "reason": "r2"}],
                      "review_candidates": []},
         "meta": {"response_model": "solar-pro4", "elapsed_sec": 8.25,
                  "usage": {"prompt_tokens": 50, "completion_tokens": 70, "total_tokens": 120},
                  "finish_reason": "stop", "max_tokens": 16000, "attempts": 2}},
    ]
    merged = po.merge_restore_results(results)
    a, m = merged["analysis"], merged["meta"]
    check(a["original_corrected"] == "첫째 청크 본문\n\n둘째 청크 본문", "본문 병합 + page 표시 제거",
          repr(a["original_corrected"]))
    check(len(a["ocr_corrections"]) == 2 and len(a["review_candidates"]) == 1, "교정·검수 배열 병합")
    check(m["usage"]["prompt_tokens"] == 150 and m["usage"]["completion_tokens"] == 270
          and m["usage"]["total_tokens"] == 420, "usage 합산", m["usage"])
    check(m["elapsed_sec"] == 19.75, "elapsed 합산", m["elapsed_sec"])
    check(m["finish_reason"] == "stop" and m["chunks"] == 2, "finish_reason·chunks")
    check(m["attempts"] == 3, "attempts 합산", m["attempts"])
    check(len(m["chunk_meta"]) == 2, "chunk_meta 기록")
    check(m["max_tokens"] == 16000 and m["response_model"] == "solar-pro4", "단일 호출과 같은 meta 키 유지")


# --------------------------------------------------------------------------- #
# 3) upstage_client.solar_json 재시도·파싱
# --------------------------------------------------------------------------- #
class _FakeResp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text or json.dumps(payload or {})

    def json(self):
        return self._payload


def _chat_ok(content: str, finish="stop", usage=None):
    return _FakeResp(200, {
        "model": "solar-pro4",
        "choices": [{"finish_reason": finish, "message": {"content": content}}],
        "usage": usage or {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    })


def _with_fake_api(fake_post, fn):
    """solar_json 를 실제 네트워크 없이 실행: requests.post·sleep·키 조회를 대체."""
    orig_post, orig_sleep, orig_key = uc.requests.post, uc.time.sleep, uc.get_api_key
    slept: list[float] = []
    calls: list[dict] = []

    def _post(url, **kwargs):
        calls.append(kwargs)
        return fake_post(len(calls), kwargs)

    uc.requests.post = _post
    uc.time.sleep = lambda s: slept.append(s)
    uc.get_api_key = lambda: "test-key"
    try:
        return fn(calls, slept)
    finally:
        uc.requests.post, uc.time.sleep, uc.get_api_key = orig_post, orig_sleep, orig_key


@test("solar_json: ReadTimeout → 지수 백오프 재시도(최대 3회) 후 성공")
def test_solar_retry_timeout():
    with tempfile.TemporaryDirectory() as td:
        raw = Path(td) / "raw.json"
        state = {"n": 0}

        def fake(_i, _kw):
            state["n"] += 1
            if state["n"] <= 3:
                raise requests.exceptions.ReadTimeout("Read timed out. (read timeout=300)")
            return _chat_ok(json.dumps({"ok": True}))

        def run(calls, slept):
            return uc.solar_json("sys", "user", {"type": "object"}, "t", raw), slept

        res, slept = _with_fake_api(fake, run)
        check(res["parsed"] == {"ok": True}, "3회 타임아웃 후 4번째 성공")
        check(res["meta"]["attempts"] == 4, "attempts=4 기록", res["meta"]["attempts"])
        check(len(res["meta"]) > 0 and res["meta"]["finish_reason"] == "stop", "meta 정상")
        check(slept == [5.0, 15.0, 45.0], "백오프 5s → 15s → 45s", slept)


@test("solar_json: ReadTimeout 백오프 지연값(5→15→45)과 소진 시 RuntimeError")
def test_solar_backoff_and_exhaust():
    with tempfile.TemporaryDirectory() as td:
        raw = Path(td) / "raw.json"
        slept_rec: list[float] = []

        def fake(_i, _kw):
            raise requests.exceptions.ReadTimeout("timeout")

        orig_post, orig_sleep, orig_key = uc.requests.post, uc.time.sleep, uc.get_api_key
        uc.requests.post = lambda url, **kw: fake(0, kw)
        uc.time.sleep = lambda s: slept_rec.append(s)
        uc.get_api_key = lambda: "test-key"
        try:
            try:
                uc.solar_json("sys", "user", {"type": "object"}, "t", raw)
                check(False, "타임아웃 소진 → RuntimeError")
            except RuntimeError as exc:
                check("retries exhausted" in str(exc) and "4 attempts" in str(exc),
                      "재시도 소진 메시지(4 attempts)", str(exc))
            check(slept_rec == [5.0, 15.0, 45.0], "지수 백오프 5s → 15s → 45s", slept_rec)
        finally:
            uc.requests.post, uc.time.sleep, uc.get_api_key = orig_post, orig_sleep, orig_key


@test("solar_json: finish_reason=length → SolarLengthExceeded(재시도 안 함)")
def test_solar_length():
    with tempfile.TemporaryDirectory() as td:
        raw = Path(td) / "raw.json"
        usage = {"prompt_tokens": 6571, "completion_tokens": 16000, "total_tokens": 22571}

        def fake(i, _kw):
            return _chat_ok('{"partial": ', finish="length", usage=usage)

        def run(calls, slept):
            try:
                uc.solar_json("sys", "user", {"type": "object"}, "t", raw)
                return None, len(calls), slept
            except uc.SolarLengthExceeded as exc:
                return exc, len(calls), slept

        exc, n_calls, slept = _with_fake_api(fake, run)
        check(isinstance(exc, uc.SolarLengthExceeded), "SolarLengthExceeded 예외")
        check(n_calls == 1 and slept == [], "재시도 없이 즉시 예외(호출 1회)", (n_calls, slept))
        check(exc.usage and exc.usage["completion_tokens"] == 16000, "usage 보존")


@test("solar_json: JSON 코드펜스·잡문 정리 후 파싱(1회 호출)")
def test_solar_parse_lenient():
    with tempfile.TemporaryDirectory() as td:
        raw = Path(td) / "raw.json"
        content = '다음은 결과입니다.\n```json\n{"original_corrected": "본문", "ocr_corrections": [], "review_candidates": []}\n```\n이상입니다.'

        def fake(_i, _kw):
            return _chat_ok(content)

        def run(calls, slept):
            return uc.solar_json("sys", "user", {"type": "object"}, "t", raw), len(calls)

        res, n = _with_fake_api(fake, run)
        check(res["parsed"]["original_corrected"] == "본문", "코드펜스·잡문 제거 후 파싱")
        check(n == 1, "정리 파싱 성공 → 재요청 없음", n)


@test("solar_json: JSON 파싱 실패 → 같은 요청 재요청 후 성공")
def test_solar_parse_retry():
    with tempfile.TemporaryDirectory() as td:
        raw = Path(td) / "raw.json"
        seq = {"n": 0}

        def fake(_i, _kw):
            seq["n"] += 1
            if seq["n"] == 1:
                return _chat_ok('{"original_corrected": "끝나지 않은 문자열')  # "Unterminated string"
            return _chat_ok(json.dumps({"original_corrected": "둘째 응답", "ocr_corrections": [],
                                        "review_candidates": []}))

        def run(calls, slept):
            return uc.solar_json("sys", "user", {"type": "object"}, "t", raw), calls

        res, calls = _with_fake_api(fake, run)
        check(res["parsed"]["original_corrected"] == "둘째 응답", "재요청 응답 파싱")
        check(len(calls) == 2, "파싱 실패 1회 → 재요청 1회", len(calls))
        check(res["meta"]["attempts"] == 2, "attempts=2", res["meta"]["attempts"])


@test("solar_json: HTTP 5xx 재시도 · 4xx 즉시 실패")
def test_solar_http_retry():
    with tempfile.TemporaryDirectory() as td:
        raw = Path(td) / "raw.json"
        seq = {"n": 0}

        def fake_5xx(_i, _kw):
            seq["n"] += 1
            if seq["n"] == 1:
                return _FakeResp(503, text="service unavailable")
            return _chat_ok(json.dumps({"ok": 1}))

        def run(calls, slept):
            return uc.solar_json("sys", "user", {"type": "object"}, "t", raw), len(calls)

        res, n = _with_fake_api(fake_5xx, run)
        check(res["parsed"] == {"ok": 1} and n == 2, "503 1회 후 재시도 성공", n)

        def fake_400(_i, _kw):
            return _FakeResp(400, text="bad request")

        def run400(calls, slept):
            try:
                uc.solar_json("sys", "user", {"type": "object"}, "t", raw)
                return None, len(calls)
            except RuntimeError as exc:
                return exc, len(calls)

        exc, n400 = _with_fake_api(fake_400, run400)
        check(isinstance(exc, RuntimeError) and "HTTP 400" in str(exc), "400 → RuntimeError")
        check(n400 == 1, "400 은 재시도 없이 1회", n400)


# --------------------------------------------------------------------------- #
# 4) step_restore 청크 분할 경로
# --------------------------------------------------------------------------- #
def _long_ocr(pages=4, per_page=1500) -> str:
    return "\n\n".join(_page_text(p, ("본문" + str(p) + " ") + "가" * per_page) for p in range(1, pages + 1))


@test("step_restore: 긴 원문 → 청크별 호출 · 병합 저장 · 청크 캐시 · 재실행 시 캐시 재사용")
def test_step_restore_chunked():
    with tempfile.TemporaryDirectory() as td:
        workdir = Path(td)
        ocr_text = _long_ocr(pages=4, per_page=1500)  # 약 6,000자 → 3청크
        (workdir / "ocr_reading_order.txt").write_text(ocr_text, encoding="utf-8")
        chunks = po.split_ocr_chunks(ocr_text, po.RESTORE_CHUNK_MAX_CHARS)
        check(len(chunks) >= 2, "테스트 원문이 여러 청크", len(chunks))
        calls: list[dict] = []
        orig = uc.solar_json
        orig_logs = po.LOGS

        def fake(system, user, schema, name, raw_path, **kw):
            calls.append({"system": system, "user": user, "raw_path": str(raw_path), **kw})
            # 청크 프롬프트에서 원문 부분을 그대로 복원 결과로 돌려준다.
            body = user.split("(전체 원문을 나눈 일부입니다)\n")[1].split("\n\n위 청크 원문만")[0]
            return {"parsed": {"original_corrected": body,
                               "ocr_corrections": [{"ocr": "가", "corrected": "각", "reason": "t"}],
                               "review_candidates": [{"location": "p", "issue": "i", "detail": "d"}]},
                    "meta": {"response_model": "solar-pro4", "elapsed_sec": 12.3,
                             "usage": {"prompt_tokens": 100, "completion_tokens": 200, "total_tokens": 300},
                             "finish_reason": "stop", "max_tokens": 16000, "attempts": 1}}

        uc.solar_json = fake
        po.LOGS = workdir / "logs"
        try:
            log = _quiet_log()
            restore = po.step_restore(_meta(), workdir, log, page_count=4)
            check(len(calls) == len(chunks), f"청크 수({len(chunks)})만큼 호출", len(calls))
            check(all("청크 " in c["user"] and "일부입니다" in c["user"] for c in calls), "청크 안내 프롬프트")
            check(all(c["system"] == po.RESTORE_CHUNK_SYSTEM for c in calls), "청크용 시스템 프롬프트")
            check(all(c["max_tokens"] == po.RESTORE_CHUNK_MAX_TOKENS for c in calls), "max_tokens 전달")
            check(all(c["timeout"] == po.RESTORE_CHUNK_TIMEOUT_SEC for c in calls), "청크 타임아웃 전달")
            pack = json.loads((workdir / "solar_restore.json").read_text(encoding="utf-8"))
            check(pack["chunks"] == len(chunks), "solar_restore.json chunks 기록")
            check(pack["analysis"]["original_corrected"] == restore["original_corrected"], "복원 본문 저장")
            check(len(pack["analysis"]["ocr_corrections"]) == len(chunks), "교정 배열 병합")
            check(len(pack["analysis"]["review_candidates"]) == len(chunks), "검수 배열 병합")
            check(pack["meta"]["chunks"] == len(chunks)
                  and pack["meta"]["usage"]["total_tokens"] == 300 * len(chunks)
                  and abs(pack["meta"]["elapsed_sec"] - 12.3 * len(chunks)) < 0.01,
                  "meta usage·elapsed 합산", pack["meta"].get("usage"))
            check(len(list(workdir.glob("solar_restore_chunk_*.json"))) == len(chunks), "청크 캐시 파일 저장")
            # 재실행(크래시 후 재개 시나리오): 캐시로 API 재호출 0건
            calls.clear()
            restore2 = po.step_restore(_meta(), workdir, log, page_count=4)
            check(len(calls) == 0, "재실행 시 청크 캐시 재사용(API 0건)", len(calls))
            check(restore2["original_corrected"] == restore["original_corrected"], "같은 복원 본문")
            api_log = (workdir / "logs" / "api_calls.jsonl").read_text(encoding="utf-8")
            check("analyze.restore.chunk" in api_log and "analyze.restore\"" in api_log, "API 로그 기록")
        finally:
            uc.solar_json = orig
            po.LOGS = orig_logs


@test("step_restore: finish_reason=length → 더 작은 청크로 분할 재시도해 완주")
def test_step_restore_length_split():
    with tempfile.TemporaryDirectory() as td:
        workdir = Path(td)
        ocr_text = _long_ocr(pages=4, per_page=1500)
        (workdir / "ocr_reading_order.txt").write_text(ocr_text, encoding="utf-8")
        orig = uc.solar_json
        orig_logs = po.LOGS
        state = {"length_raised": 0, "failed_sizes": [], "ok_sizes": []}

        def fake(system, user, schema, name, raw_path, **kw):
            body = user.split("(전체 원문을 나눈 일부입니다)\n")[1].split("\n\n위 청크 원문만")[0]
            # 1,500자보다 큰 청크는 매번 length 초과로 실패시킨다(실제 모델의 finish_reason=length 재현).
            if len(body) > 1500:
                state["length_raised"] += 1
                state["failed_sizes"].append(len(body))
                raise uc.SolarLengthExceeded("finish_reason=length",
                                             usage={"completion_tokens": 16000})
            state["ok_sizes"].append(len(body))
            return {"parsed": {"original_corrected": body, "ocr_corrections": [],
                               "review_candidates": []},
                    "meta": {"response_model": "solar-pro4", "elapsed_sec": 5.0,
                             "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
                             "finish_reason": "stop", "max_tokens": 16000, "attempts": 1}}

        uc.solar_json = fake
        po.LOGS = workdir / "logs"
        try:
            log = _quiet_log()
            restore = po.step_restore(_meta(), workdir, log, page_count=4)
            check(state["length_raised"] == 4, "1,545자 청크 4개 모두 length 초과 발생", state["length_raised"])
            check(all(s == 1545 for s in state["failed_sizes"]), "첫 시도 입력은 모두 1,545자", state["failed_sizes"])
            check(max(state["ok_sizes"]) <= 1000, "분할 재시도 후 모든 호출 입력 ≤ 1,000자",
                  max(state["ok_sizes"]))
            check(sum(state["ok_sizes"]) >= 4 * 1500, "분할 조각을 합치면 원래 원문 이상", sum(state["ok_sizes"]))
            check(len(restore["original_corrected"]) > 1000, "복원 본문 생성")
            pack = json.loads((workdir / "solar_restore.json").read_text(encoding="utf-8"))
            check(pack["analysis"]["original_corrected"] == restore["original_corrected"], "병합 저장")
            check(len(restore["review_candidates"]) == 0, "검수 배열 유지")
            api_log = (workdir / "logs" / "api_calls.jsonl").read_text(encoding="utf-8")
            check("analyze.restore.length_split" in api_log, "length_split 로그 기록")
        finally:
            uc.solar_json = orig
            po.LOGS = orig_logs


@test("step_restore: JSON 파싱 실패(SolarParseError) → 더 작은 청크로 분할 재시도해 완주")
def test_step_restore_parse_split():
    with tempfile.TemporaryDirectory() as td:
        workdir = Path(td)
        ocr_text = _long_ocr(pages=4, per_page=1500)
        (workdir / "ocr_reading_order.txt").write_text(ocr_text, encoding="utf-8")
        orig = uc.solar_json
        orig_logs = po.LOGS
        state = {"parse_raised": 0, "failed_sizes": [], "ok_sizes": []}

        def fake(system, user, schema, name, raw_path, **kw):
            body = user.split("(전체 원문을 나눈 일부입니다)\n")[1].split("\n\n위 청크 원문만")[0]
            # 1,000자보다 큰 청크는 매번 "Unterminated string" 파싱 실패(145번 청크3 상황)로 실패시킨다.
            if len(body) > 1000:
                state["parse_raised"] += 1
                state["failed_sizes"].append(len(body))
                raise uc.SolarParseError(
                    'solar-pro4 JSON parse failed: invalid JSON content: Unterminated string starting at: line 2 column 25')
            state["ok_sizes"].append(len(body))
            return {"parsed": {"original_corrected": body, "ocr_corrections": [],
                               "review_candidates": []},
                    "meta": {"response_model": "solar-pro4", "elapsed_sec": 4.0,
                             "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
                             "finish_reason": "stop", "max_tokens": 16000, "attempts": 4}}

        uc.solar_json = fake
        po.LOGS = workdir / "logs"
        try:
            log = _quiet_log()
            restore = po.step_restore(_meta(), workdir, log, page_count=4)
            check(state["parse_raised"] == 4, "1,545자 청크 4개 모두 파싱 실패 재현", state["parse_raised"])
            check(max(state["ok_sizes"]) <= 1000, "분할 재시도 후 모든 호출 입력 ≤ 1,000자",
                  max(state["ok_sizes"]))
            check(sum(state["ok_sizes"]) >= 4 * 1500, "분할 조각을 합치면 원래 원문 이상", sum(state["ok_sizes"]))
            check(len(restore["original_corrected"]) > 1000, "복원 본문 생성")
            pack = json.loads((workdir / "solar_restore.json").read_text(encoding="utf-8"))
            check(pack["analysis"]["original_corrected"] == restore["original_corrected"], "병합 저장")
            api_log = (workdir / "logs" / "api_calls.jsonl").read_text(encoding="utf-8")
            check("analyze.restore.parse_split" in api_log, "parse_split 로그 기록")
        finally:
            uc.solar_json = orig
            po.LOGS = orig_logs


@test("step_restore: 짧은 원문은 기존 단일 호출 경로 그대로")
def test_step_restore_single():
    with tempfile.TemporaryDirectory() as td:
        workdir = Path(td)
        ocr_text = _page_text(1, "짧은 본문 " + "가" * 300)
        (workdir / "ocr_reading_order.txt").write_text(ocr_text, encoding="utf-8")
        calls: list[dict] = []
        orig = uc.solar_json
        orig_logs = po.LOGS

        def fake(system, user, schema, name, raw_path, **kw):
            calls.append({"system": system, "user": user, "raw_path": str(raw_path), **kw})
            return {"parsed": {"original_corrected": "=== page 1 ===\n교정 본문",
                               "ocr_corrections": [], "review_candidates": []},
                    "meta": {"response_model": "solar-pro4", "elapsed_sec": 3.2,
                             "usage": {"prompt_tokens": 50, "completion_tokens": 60, "total_tokens": 110},
                             "finish_reason": "stop", "max_tokens": 16000, "attempts": 1}}

        uc.solar_json = fake
        po.LOGS = workdir / "logs"
        try:
            log = _quiet_log()
            restore = po.step_restore(_meta(), workdir, log, page_count=1)
            check(len(calls) == 1, "단일 호출 1회", len(calls))
            check(calls[0]["system"] == po.RESTORE_SYSTEM, "기존 시스템 프롬프트 유지")
            check("좌표 기반 읽기순서로 복원한 것" in calls[0]["user"], "기존 사용자 프롬프트 유지")
            check(calls[0]["timeout"] == po.RESTORE_SINGLE_TIMEOUT_SEC, "단일 타임아웃 전달")
            check(calls[0]["raw_path"].endswith("solar_restore_raw.json"), "기존 원본 파일명 유지")
            check(restore["original_corrected"] == "교정 본문", "page 표시 제거")
            pack = json.loads((workdir / "solar_restore.json").read_text(encoding="utf-8"))
            check(pack["analysis"]["original_corrected"] == "교정 본문" and "chunks" not in pack,
                  "단일 경로 산출물 구조 유지")
        finally:
            uc.solar_json = orig
            po.LOGS = orig_logs


# --------------------------------------------------------------------------- #
# 5) 대담 압축 보완 (1963_1_5_140 TTS 실패 원인)
# --------------------------------------------------------------------------- #
def _make_dialogue_turns(n_blocks=10, host_len=90, expert_len=320):
    """진행자·전문가 교대 19발화(마지막 블록은 진행자 1발화) — 140번 유사 구조."""
    turns = []
    for b in range(n_blocks):
        host = f"진행자{b} 질문입니다. " + "가" * max(0, host_len - len(f"진행자{b} 질문입니다. "))
        turns.append({"speaker": "진행자", "text": host})
        if b < n_blocks - 1:
            exp = f"전문가{b} 답변입니다. " + "나" * max(0, expert_len - len(f"전문가{b} 답변입니다. "))
            turns.append({"speaker": "전문가", "text": exp})
    return turns


@test("compress_dialogue: 압축 후 대담이 너무 짧으면(≤803자) 목표 1,000자 이상으로 블록 보충")
def test_compress_min_length():
    with tempfile.TemporaryDirectory() as td:
        workdir = Path(td)
        turns = _make_dialogue_turns()
        orig_chars = sum(len(t["text"]) for t in turns)
        check(orig_chars > 1450, "원본 대담이 max_chars 초과(압축 발동 조건)", orig_chars)
        orig = uc.solar_json

        def fake(system, user, schema, name, raw_path, **kw):
            return {"parsed": {"picked": [0]}, "meta": {"response_model": "solar-pro4",
                                                        "elapsed_sec": 1.0, "usage": None,
                                                        "finish_reason": "stop", "max_tokens": 2000,
                                                        "attempts": 1}}

        uc.solar_json = fake
        try:
            log = _quiet_log()
            new_turns, rec = po.compress_dialogue_by_pair_selection(workdir, log, turns)
            new_chars = sum(len(t["text"]) for t in new_turns)
            check(rec.get("applied") is True, "압축 적용")
            check(new_chars <= 1450, "상한 1,450자 이하 유지", new_chars)
            check(new_chars >= po.DIALOGUE_MIN_TARGET_CHARS,
                  "하한 목표 1,000자 이상(구버전 800자 기준이면 803자에서 멈춤)", new_chars)
            check(len(new_turns) > 5, "블록 보충으로 발화 수 증가", len(new_turns))
            check(new_turns[0]["text"] == turns[0]["text"] and new_turns[-1]["text"] == turns[-1]["text"],
                  "도입·마무리 블록 유지")
        finally:
            uc.solar_json = orig


# --------------------------------------------------------------------------- #
# 6) step_tts: 검증 불합격 캐시 재사용 금지
# --------------------------------------------------------------------------- #
def _write_scripts(workdir: Path):
    po.save_json(workdir / "scripts.json", {
        "narration_script": "이 논문은 산부인과 질환에 대한 임상적 고찰입니다. " + "가" * 300,
        "dialogue_script": [{"speaker": "진행자", "text": "질문입니다. " + "나" * 100},
                            {"speaker": "전문가", "text": "답변입니다. " + "다" * 100}],
    })


@test("step_tts: checks_passed=False 로 저장된 기존 오디오는 재사용하지 않고 재합성")
def test_tts_no_reuse_failed_cache():
    with tempfile.TemporaryDirectory() as td:
        workdir = Path(td)
        _write_scripts(workdir)
        # 나레이션은 통과 캐시 → 재사용, 대담은 불합격 캐시(140번 상황) → 재합성해야 한다
        (workdir / "narration.mp3").write_bytes(b"ID3" + b"0" * 2000)
        po.save_json(workdir / "narration_meta.json",
                     {"voice": "ko-KR-HyunsuMultilingualNeural", "duration_sec": 120.24, "bytes": 720000,
                      "decode_errors": 0, "long_silences_ge_2s": [], "checks_passed": True})
        (workdir / "dialogue.mp3").write_bytes(b"ID3" + b"0" * 2000)
        po.save_json(workdir / "dialogue_meta.json",
                     {"voices": {"진행자": "ko-KR-SunHiNeural", "전문가": "ko-KR-InJoonNeural"},
                      "turn_count": 5, "gap_sec": 0.35, "duration_sec": 119.35, "bytes": 716000,
                      "decode_errors": 0, "long_silences_ge_2s": [], "checks_passed": False})
        calls = {"narration": 0, "dialogue": 0}
        orig_n, orig_d = tts_engine.synthesize_narration, tts_engine.synthesize_dialogue

        def fake_narr(text, out_path, **kw):
            calls["narration"] += 1
            Path(out_path).write_bytes(b"ID3" + b"0" * 2000)
            return {"voice": tts_engine.NARRATION_VOICE, "elapsed_sec": 1.0, "duration_sec": 120.24,
                    "bytes": 720000, "decode_errors": 0, "long_silences_ge_2s": [], "checks_passed": True}

        def fake_dial(turns, out_path, **kw):
            calls["dialogue"] += 1
            Path(out_path).write_bytes(b"ID3" + b"0" * 2000)
            return {"voices": tts_engine.DIALOGUE_VOICES, "turn_count": len(turns), "gap_sec": 0.35,
                    "elapsed_sec": 1.0, "duration_sec": 148.2, "bytes": 800000,
                    "decode_errors": 0, "long_silences_ge_2s": [], "checks_passed": True}

        tts_engine.synthesize_narration, tts_engine.synthesize_dialogue = fake_narr, fake_dial
        try:
            log = _quiet_log()
            res = po.step_tts(workdir, log)
            check(calls["narration"] == 0, "통과 캐시 나레이션은 재사용(재합성 0)", calls)
            check(calls["dialogue"] == 1, "불합격 캐시 대담은 재합성(1회)", calls)
            check(res["dialogue"]["checks_passed"] is True and res["dialogue"]["duration_sec"] == 148.2,
                  "재합성 대담 검증 통과")
            meta2 = json.loads((workdir / "dialogue_meta.json").read_text(encoding="utf-8"))
            check(meta2["checks_passed"] is True and meta2["duration_sec"] == 148.2,
                  "새 메타데이터로 갱신")
            check(res["narration"]["in_target_range"] is True, "나레이션 목표 범위 표시 유지")
        finally:
            tts_engine.synthesize_narration, tts_engine.synthesize_dialogue = orig_n, orig_d


@test("step_tts: 통과 캐시는 둘 다 재사용(합성 0회)")
def test_tts_reuse_ok_cache():
    with tempfile.TemporaryDirectory() as td:
        workdir = Path(td)
        _write_scripts(workdir)
        for key, dur in (("narration", 120.24), ("dialogue", 148.2)):
            (workdir / f"{key}.mp3").write_bytes(b"ID3" + b"0" * 2000)
            po.save_json(workdir / f"{key}_meta.json",
                         {"voice": "v", "duration_sec": dur, "bytes": 100000, "decode_errors": 0,
                          "long_silences_ge_2s": [], "checks_passed": True, "voices": {},
                          "turn_count": 12, "gap_sec": 0.35})
        calls = {"n": 0}
        orig_n, orig_d = tts_engine.synthesize_narration, tts_engine.synthesize_dialogue
        tts_engine.synthesize_narration = lambda *a, **k: calls.__setitem__("n", calls["n"] + 1)
        tts_engine.synthesize_dialogue = lambda *a, **k: calls.__setitem__("n", calls["n"] + 1)
        try:
            log = _quiet_log()
            res = po.step_tts(workdir, log)
            check(calls["n"] == 0, "둘 다 캐시 재사용(합성 0회)", calls)
            check(res["narration"]["checks_passed"] and res["dialogue"]["checks_passed"], "검증 통과 반환")
        finally:
            tts_engine.synthesize_narration, tts_engine.synthesize_dialogue = orig_n, orig_d


def main() -> int:
    print(f"=== restore 청크·재시도·TTS 단위 테스트 ({len(TESTS)}개 테스트) ===")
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
