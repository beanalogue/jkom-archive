"""Upstage API 클라이언트 — document-parse(enhanced, 300dpi) + solar-pro4(구조화 JSON).

- 모든 호출은 upstage_guard(모델 화이트리스트 {"document-parse","solar-pro4"} + 무료기간 2027-03-31 KST)를 거친다.
- 키는 환경변수 UPSTAGE_API_KEY 에서만 읽고 값은 출력·저장하지 않는다.
- 일시적 네트워크 오류(ReadTimeout·ConnectionError·429/5xx)는 지수 백오프로 재시도한다.
  · solar-pro4: 요청당 `max_retries` 회 재시도(기본 3회, 총 최대 4회 시도) — 대기 5s → 15s → 45s.
  · document-parse: `max_retries` 회 재시도(기본 2회) — 대기 10s → 30s.
- finish_reason=length(출력 토큰 상한 도달)는 `SolarLengthExceeded` 로 알린다 → 호출자가 더 작은 청크로 분할 재시도.
- JSON 파싱은 코드펜스/접두·접미 잡문/제어문자(줄바꿈 포함)를 정리해 파싱하고, 실패하면 같은 요청을 재시도한다.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import requests

from upstage_guard import assert_model, assert_free_period, get_api_key

DOC_PARSE_URL = "https://api.upstage.ai/v1/document-digitization"
CHAT_URL = "https://api.upstage.ai/v1/chat/completions"

# --- 재시도 정책 ---------------------------------------------------------------
SOLAR_MAX_RETRIES = 4          # 첫 호출 후 재시도 최대 4회 (총 최대 5회 시도; SolarParseError 1회 보강)
SOLAR_RETRY_BACKOFF_BASE = 5.0  # 지수 백오프: 5s → 15s → 45s
DOC_PARSE_MAX_RETRIES = 2      # document-parse 재시도 최대 2회
DOC_PARSE_RETRY_BACKOFF_BASE = 10.0  # 10s → 30s
RETRYABLE_HTTP = {429, 500, 502, 503, 504}

_TRANSIENT_EXC = (
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
)

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.S)


class SolarLengthExceeded(RuntimeError):
    """solar-pro4 출력이 max_tokens 에 도달(finish_reason=length). 호출자는 더 작은 입력으로 쪼개 재시도한다."""

    def __init__(self, message: str, usage: dict | None = None, finish_reason: str | None = "length"):
        super().__init__(message)
        self.usage = usage
        self.finish_reason = finish_reason


class SolarParseError(RuntimeError):
    """solar-pro4 응답 content 가 JSON 으로 파싱되지 않음(재요청 후에도 실패)."""


def _backoff_sleep(attempt: int, base: float) -> None:
    """attempt=0(첫 실패 후) base, attempt=1 base*3, attempt=2 base*9 ..."""
    time.sleep(base * (3 ** attempt))


def _repair_truncated_json(c: str) -> str | None:
    """미완성 JSON 문자열을 닫힌 형태로 복구 시도.

    Unterminated string / 열린 괄호 등 절단 케이스 한정.
    복구 불필요(이미 유효) 또는 복구 불가 시 None 반환.
    """
    stack: list[str] = []
    in_string = False
    escape = False
    for ch in c:
        if escape:
            escape = False
            continue
        if ch == "\\" and in_string:
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
        elif not in_string:
            if ch in "{[":
                stack.append("}" if ch == "{" else "]")
            elif ch in "}]":
                if stack:
                    stack.pop()
    if not in_string and not stack:
        return None  # 이미 구조적으로 완성됨
    repaired = c
    if in_string:
        repaired += '"'
    for closer in reversed(stack):
        repaired += closer
    return repaired


def parse_json_content(content: str):
    """모델 응답 문자열 → JSON 객체.

    1) 그대로 json.loads → 2) 앞뒤 공백/BOM 제거 → 3) ```json 코드펜스 제거 →
    4) 제어문자(리터럴 줄바꿈 등) 허용 파싱 → 5) 첫 '{' ~ 마지막 '}' 구간만 추출 →
    6) 절단된 JSON 복구(Unterminated string 대응).
    """
    if content is None or not str(content).strip():
        raise ValueError("empty content")
    c = str(content).strip().lstrip("\ufeff")
    candidates = [c]
    m = _FENCE_RE.search(c)
    if m:
        candidates.append(m.group(1).strip())
    i, j = c.find("{"), c.rfind("}")
    if i != -1 and j > i:
        candidates.append(c[i:j + 1])
    # 6) 절단 복구 후보 추가
    repaired = _repair_truncated_json(c)
    if repaired and repaired not in candidates:
        candidates.append(repaired)
    last_exc: Exception | None = None
    for cand in candidates:
        for strict in (True, False):
            try:
                return json.loads(cand, strict=strict)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
    raise ValueError(f"invalid JSON content: {last_exc}")


def document_parse_enhanced(pdf_path: Path, out_dir: Path, timeout: int = 300,
                            max_retries: int = DOC_PARSE_MAX_RETRIES) -> dict:
    """document-parse enhanced(300dpi) 호출 → 원응답 dict 반환 + 원본 JSON/텍스트 저장.

    ReadTimeout·연결 오류는 지수 백오프로 재시도한다(파일은 시도마다 새로 연다).
    """
    model = assert_model("document-parse")
    now = assert_free_period()
    api_key = get_api_key()
    out_dir.mkdir(parents=True, exist_ok=True)

    data = {
        "model": model,
        "ocr": "force",
        "mode": "enhanced",
        "dpi": "300",
        "output_formats": json.dumps(["markdown", "html", "text"]),
        "coordinates": "true",
        "words": "true",
        "base64_encoding": "[]",
    }
    resp = None
    t0 = time.time()
    for attempt in range(max_retries + 1):
        try:
            with open(pdf_path, "rb") as fh:
                resp = requests.post(
                    DOC_PARSE_URL,
                    headers={"Authorization": f"Bearer {api_key}"},
                    files={"document": (pdf_path.name, fh, "application/pdf")},
                    data=data,
                    timeout=timeout,
                )
            break
        except _TRANSIENT_EXC as exc:
            if attempt >= max_retries:
                raise
            time.sleep(DOC_PARSE_RETRY_BACKOFF_BASE * (3 ** attempt))
            resp = None
    elapsed = time.time() - t0
    if resp is None:
        raise RuntimeError("document-parse failed: no response")
    if resp.status_code != 200:
        (out_dir / "document_parse_error.txt").write_text(
            f"HTTP {resp.status_code}\n{resp.text[:4000]}", encoding="utf-8")
        raise RuntimeError(f"document-parse failed: HTTP {resp.status_code} {resp.text[:400]}")
    result = resp.json()
    result["_meta"] = {
        "requested_model": model,
        "response_model": result.get("model"),
        "mode": "enhanced",
        "dpi": 300,
        "api_url": DOC_PARSE_URL,
        "elapsed_sec": round(elapsed, 2),
        "fetched_at_kst": now.isoformat(),
        "source_pdf_name": pdf_path.name,
    }
    (out_dir / "document_parse_enhanced.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    content = result.get("content", {}) or {}
    for fmt in ("markdown", "html", "text"):
        if content.get(fmt):
            (out_dir / f"document_parse_enhanced.{fmt}").write_text(content[fmt], encoding="utf-8")
    return result


def solar_json(
    system_prompt: str,
    user_prompt: str,
    schema: dict,
    schema_name: str,
    out_raw_path: Path,
    max_tokens: int = 16000,
    temperature: float = 0.2,
    timeout: int = 300,
    max_retries: int = SOLAR_MAX_RETRIES,
) -> dict:
    """solar-pro4 구조화 JSON 호출. 반환: {"parsed": ..., "meta": {...}}.

    - ReadTimeout·ConnectionError·HTTP 429/5xx → 지수 백오프 재시도(최대 max_retries 회).
    - finish_reason=length → SolarLengthExceeded (재시도하지 않음; 호출자가 입력을 쪼갠다).
    - JSON 파싱 실패 → 코드펜스/잡문 정리 후 파싱, 그래도 실패하면 같은 요청을 재시도.
    """
    model = assert_model("solar-pro4")
    now = assert_free_period()
    api_key = get_api_key()

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": schema_name, "strict": True, "schema": schema},
        },
    }
    out_raw_path = Path(out_raw_path)
    out_raw_path.parent.mkdir(parents=True, exist_ok=True)

    last_err: Exception | None = None
    attempts_made = 0
    for attempt in range(max_retries + 1):
        attempts_made = attempt + 1
        t0 = time.time()
        try:
            resp = requests.post(
                CHAT_URL,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=payload,
                timeout=timeout,
            )
        except _TRANSIENT_EXC as exc:
            last_err = exc
            if attempt >= max_retries:
                break
            _backoff_sleep(attempt, SOLAR_RETRY_BACKOFF_BASE)
            continue
        elapsed = time.time() - t0
        if resp.status_code != 200:
            out_raw_path.with_suffix(".error.txt").write_text(
                f"HTTP {resp.status_code}\n{resp.text[:4000]}", encoding="utf-8")
            if resp.status_code in RETRYABLE_HTTP and attempt < max_retries:
                last_err = RuntimeError(f"solar-pro4 failed: HTTP {resp.status_code} {resp.text[:400]}")
                _backoff_sleep(attempt, SOLAR_RETRY_BACKOFF_BASE)
                continue
            raise RuntimeError(f"solar-pro4 failed: HTTP {resp.status_code} {resp.text[:400]}")
        data = resp.json()
        out_raw_path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

        choice = data["choices"][0]
        finish = choice.get("finish_reason")
        content = choice["message"]["content"]
        meta = {
            "requested_model": model,
            "response_model": data.get("model"),
            "api_url": CHAT_URL,
            "elapsed_sec": round(elapsed, 2),
            "fetched_at_kst": now.isoformat(),
            "finish_reason": finish,
            "usage": data.get("usage"),
            "max_tokens": max_tokens,
            "schema_name": schema_name,
            "attempts": attempts_made,
        }
        if finish == "length":
            raise SolarLengthExceeded(
                f"solar-pro4 truncated/failed: finish_reason={finish} usage={data.get('usage')}",
                usage=data.get("usage"), finish_reason=finish)
        if finish != "stop":
            raise RuntimeError(f"solar-pro4 truncated/failed: finish_reason={finish} usage={data.get('usage')}")
        try:
            parsed = parse_json_content(content)
        except Exception as exc:  # noqa: BLE001
            out_raw_path.with_suffix(".content.txt").write_text(content, encoding="utf-8")
            last_err = SolarParseError(f"solar-pro4 JSON parse failed: {exc}")
            if attempt >= max_retries:
                raise last_err from exc
            _backoff_sleep(attempt, SOLAR_RETRY_BACKOFF_BASE)
            continue
        return {"parsed": parsed, "meta": meta}

    if isinstance(last_err, SolarParseError):
        raise last_err
    raise RuntimeError(
        f"solar-pro4 retries exhausted ({attempts_made} attempts): {last_err}") from last_err


def _solar_text_simple(
    system_prompt: str,
    user_prompt: str,
    response_path: Path,
    max_tokens: int = 800,
    temperature: float = 0.3,
    timeout: int = 300,
    max_retries: int = SOLAR_MAX_RETRIES,
) -> dict:
    """solar-pro4 일반 텍스트 응답 (JSON 스키마 없음). 반환: {"response": str, "meta": {...}}."""
    model = assert_model("solar-pro4")
    now = assert_free_period()
    api_key = get_api_key()

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    response_path = Path(response_path)
    response_path.parent.mkdir(parents=True, exist_ok=True)

    last_err: Exception | None = None
    attempts_made = 0
    for attempt in range(max_retries + 1):
        attempts_made = attempt + 1
        t0 = time.time()
        try:
            resp = requests.post(
                CHAT_URL,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=payload,
                timeout=timeout,
            )
        except _TRANSIENT_EXC as exc:
            last_err = exc
            if attempt >= max_retries:
                break
            _backoff_sleep(attempt, SOLAR_RETRY_BACKOFF_BASE)
            continue
        elapsed = time.time() - t0
        if resp.status_code != 200:
            response_path.with_suffix(".error.txt").write_text(
                f"HTTP {resp.status_code}\n{resp.text[:4000]}", encoding="utf-8")
            if resp.status_code in RETRYABLE_HTTP and attempt < max_retries:
                last_err = RuntimeError(f"solar-pro4 failed: HTTP {resp.status_code}")
                _backoff_sleep(attempt, SOLAR_RETRY_BACKOFF_BASE)
                continue
            raise RuntimeError(f"solar-pro4 failed: HTTP {resp.status_code} {resp.text[:400]}")
        data = resp.json()
        response_path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

        choice = data["choices"][0]
        finish = choice.get("finish_reason")
        content = choice["message"]["content"]
        meta = {
            "requested_model": model,
            "response_model": data.get("model"),
            "api_url": CHAT_URL,
            "elapsed_sec": round(elapsed, 2),
            "fetched_at_kst": now.isoformat(),
            "finish_reason": finish,
            "usage": data.get("usage"),
            "max_tokens": max_tokens,
            "attempts": attempts_made,
        }
        if finish not in ("stop", "length"):
            raise RuntimeError(f"solar-pro4 truncated/failed: finish_reason={finish}")
        return {"response": content.strip(), "meta": meta}

    if last_err:
        raise RuntimeError(f"solar-pro4 retries exhausted ({attempts_made} attempts): {last_err}") from last_err
    raise RuntimeError(f"solar-pro4 retries exhausted ({attempts_made} attempts)")


def document_parse_image_enhanced(image_path: Path, out_path: Path, timeout: int = 300,
                                  max_retries: int = DOC_PARSE_MAX_RETRIES) -> dict:
    """document-parse enhanced로 이미지(PNG 크롭) 재판독 — OCR 누락 띠 복구(rescue)용.

    같은 엔드포인트·같은 model(document-parse)로 image/png 파일을 보낸다. 가드 동일.
    """
    model = assert_model("document-parse")
    now = assert_free_period()
    api_key = get_api_key()
    mime = "image/png" if image_path.suffix.lower() == ".png" else "image/jpeg"

    form = {
        "model": model,
        "ocr": "force",
        "mode": "enhanced",
        "dpi": "300",
        "output_formats": json.dumps(["markdown", "html", "text"]),
        "coordinates": "true",
        "words": "true",
        "base64_encoding": "[]",
    }
    resp = None
    t0 = time.time()
    for attempt in range(max_retries + 1):
        try:
            with open(image_path, "rb") as fh:
                resp = requests.post(
                    DOC_PARSE_URL,
                    headers={"Authorization": f"Bearer {api_key}"},
                    files={"document": (image_path.name, fh, mime)},
                    data=form,
                    timeout=timeout,
                )
            break
        except _TRANSIENT_EXC:
            if attempt >= max_retries:
                raise
            time.sleep(DOC_PARSE_RETRY_BACKOFF_BASE * (3 ** attempt))
            resp = None
    elapsed = time.time() - t0
    if resp is None:
        raise RuntimeError("document-parse(image) failed: no response")
    if resp.status_code != 200:
        raise RuntimeError(f"document-parse(image) failed: HTTP {resp.status_code} {resp.text[:400]}")
    data = resp.json()
    data["_meta"] = {
        "requested_model": model,
        "response_model": data.get("model"),
        "mode": "enhanced",
        "dpi": 300,
        "api_url": DOC_PARSE_URL,
        "elapsed_sec": round(elapsed, 2),
        "fetched_at_kst": now.isoformat(),
        "source_image_name": image_path.name,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return data
