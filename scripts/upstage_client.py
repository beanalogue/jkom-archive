"""Upstage API 클라이언트 — document-parse(enhanced, 300dpi) + solar-pro4(구조화 JSON).

- 모든 호출은 upstage_guard(모델 화이트리스트 {"document-parse","solar-pro4"} + 무료기간 2027-03-31 KST)를 거친다.
- 키는 환경변수 UPSTAGE_API_KEY 에서만 읽고 값은 출력·저장하지 않는다.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import requests

from upstage_guard import assert_model, assert_free_period, get_api_key

DOC_PARSE_URL = "https://api.upstage.ai/v1/document-digitization"
CHAT_URL = "https://api.upstage.ai/v1/chat/completions"


def document_parse_enhanced(pdf_path: Path, out_dir: Path, timeout: int = 300) -> dict:
    """document-parse enhanced(300dpi) 호출 → 원응답 dict 반환 + 원본 JSON/텍스트 저장."""
    model = assert_model("document-parse")
    now = assert_free_period()
    api_key = get_api_key()
    out_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    with open(pdf_path, "rb") as fh:
        resp = requests.post(
            DOC_PARSE_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            files={"document": (pdf_path.name, fh, "application/pdf")},
            data={
                "model": model,
                "ocr": "force",
                "mode": "enhanced",
                "dpi": "300",
                "output_formats": json.dumps(["markdown", "html", "text"]),
                "coordinates": "true",
                "words": "true",
                "base64_encoding": "[]",
            },
            timeout=timeout,
        )
    elapsed = time.time() - t0
    if resp.status_code != 200:
        (out_dir / "document_parse_error.txt").write_text(
            f"HTTP {resp.status_code}\n{resp.text[:4000]}", encoding="utf-8")
        raise RuntimeError(f"document-parse failed: HTTP {resp.status_code} {resp.text[:400]}")
    data = resp.json()
    data["_meta"] = {
        "requested_model": model,
        "response_model": data.get("model"),
        "mode": "enhanced",
        "dpi": 300,
        "api_url": DOC_PARSE_URL,
        "elapsed_sec": round(elapsed, 2),
        "fetched_at_kst": now.isoformat(),
        "source_pdf_name": pdf_path.name,
    }
    (out_dir / "document_parse_enhanced.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    content = data.get("content", {}) or {}
    for fmt in ("markdown", "html", "text"):
        if content.get(fmt):
            (out_dir / f"document_parse_enhanced.{fmt}").write_text(content[fmt], encoding="utf-8")
    return data


def solar_json(
    system_prompt: str,
    user_prompt: str,
    schema: dict,
    schema_name: str,
    out_raw_path: Path,
    max_tokens: int = 16000,
    temperature: float = 0.2,
    timeout: int = 300,
) -> dict:
    """solar-pro4 구조화 JSON 호출. 반환: {"parsed": ..., "meta": {...}}.

    finish_reason != "stop" 이거나 JSON 파싱 실패 시 RuntimeError.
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
    t0 = time.time()
    resp = requests.post(
        CHAT_URL,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json=payload,
        timeout=timeout,
    )
    elapsed = time.time() - t0
    if resp.status_code != 200:
        out_raw_path.parent.mkdir(parents=True, exist_ok=True)
        out_raw_path.with_suffix(".error.txt").write_text(
            f"HTTP {resp.status_code}\n{resp.text[:4000]}", encoding="utf-8")
        raise RuntimeError(f"solar-pro4 failed: HTTP {resp.status_code} {resp.text[:400]}")
    data = resp.json()
    out_raw_path.parent.mkdir(parents=True, exist_ok=True)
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
    }
    if finish != "stop":
        raise RuntimeError(f"solar-pro4 truncated/failed: finish_reason={finish} usage={data.get('usage')}")
    try:
        parsed = json.loads(content)
    except Exception as exc:  # noqa: BLE001
        out_raw_path.with_suffix(".content.txt").write_text(content, encoding="utf-8")
        raise RuntimeError(f"solar-pro4 JSON parse failed: {exc}") from exc
    return {"parsed": parsed, "meta": meta}


def document_parse_image_enhanced(image_path: Path, out_path: Path, timeout: int = 300) -> dict:
    """document-parse enhanced로 이미지(PNG 크롭) 재판독 — OCR 누락 띠 복구(rescue)용.

    같은 엔드포인트·같은 model(document-parse)로 image/png 파일을 보낸다. 가드 동일.
    """
    model = assert_model("document-parse")
    now = assert_free_period()
    api_key = get_api_key()
    mime = "image/png" if image_path.suffix.lower() == ".png" else "image/jpeg"

    t0 = time.time()
    with open(image_path, "rb") as fh:
        resp = requests.post(
            DOC_PARSE_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            files={"document": (image_path.name, fh, mime)},
            data={
                "model": model,
                "ocr": "force",
                "mode": "enhanced",
                "dpi": "300",
                "output_formats": json.dumps(["markdown", "html", "text"]),
                "coordinates": "true",
                "words": "true",
                "base64_encoding": "[]",
            },
            timeout=timeout,
        )
    elapsed = time.time() - t0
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
