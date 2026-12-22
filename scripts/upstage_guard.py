"""Upstage 호출 가드 — 모델 화이트리스트 + 무료 기간 가드.

- 허용 모델: {"document-parse", "solar-pro4"} 외에는 호출 즉시 에러.
- 무료 기간: 2027-03-31 (KST) 이하만 허용.
- 유료 API(Claude/Anthropic 등) 호출 금지 — 이 모듈을 거치는 Upstage 두 모델만 사용.
"""
import datetime
import os
from zoneinfo import ZoneInfo

ALLOWED_MODELS = {"document-parse", "solar-pro4"}
FREE_PERIOD_END = datetime.date(2027, 3, 31)  # KST 기준 포함
KST = ZoneInfo("Asia/Seoul")


def assert_model(model: str) -> str:
    if model not in ALLOWED_MODELS:
        raise RuntimeError(
            f"[MODEL WHITELIST BLOCKED] '{model}' is not allowed. Allowed: {sorted(ALLOWED_MODELS)}"
        )
    return model


def assert_free_period() -> datetime.datetime:
    now = datetime.datetime.now(KST)
    if now.date() > FREE_PERIOD_END:
        raise RuntimeError(
            f"[FREE PERIOD GUARD BLOCKED] now={now.isoformat()} > end={FREE_PERIOD_END}"
        )
    return now


def get_api_key() -> str:
    key = os.environ.get("UPSTAGE_API_KEY", "")
    if not key:
        raise RuntimeError("UPSTAGE_API_KEY is not set in the environment")
    return key
