"""判斷模型 client——judge 節點共用（docs/spec/08 §2）。

預設走本地 Ollama：用 JSON-schema `format` 做 constrained decoding，機制性保證合法
JSON（比 prompt 硬要「請回 JSON」可靠）。預設模型 gemma3:4b（Google 開源），
4B 參數量在 8GB 顯卡或純 CPU 筆電都跑得動；純 CPU 速度明顯較慢，逾時給得較寬。

備案：``SPIDERFORGE_JUDGE_PROVIDER=gemini`` 時改走 Gemini Flash-Lite 的
Structured Output（同 clients/topic.py 的 Interactions API 呼叫方式），適用於
本機沒有 Ollama，或 Gemma 判斷品質不佳時。兩種 provider 回傳格式一致：
符合呼叫端 schema 的 dict。

judge 節點（strategy_decision / diagnose_failure）都走這裡；
強模型「產 code / 修 code」走 clients/coder.py。

環境變數：
  SPIDERFORGE_JUDGE_PROVIDER      ollama（預設）| gemini
  OLLAMA_HOST                     預設 http://localhost:11434
  SPIDERFORGE_JUDGE_MODEL         Ollama 模型，預設 gemma3:4b
  SPIDERFORGE_JUDGE_GEMINI_MODEL  Gemini 模型，預設 gemini-3.5-flash-lite
  LLM_API_KEY                     只有 provider=gemini 時需要
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import requests

OLLAMA_URL = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
DEFAULT_MODEL = os.environ.get("SPIDERFORGE_JUDGE_MODEL", "gemma3:4b")
DEFAULT_GEMINI_MODEL = os.environ.get(
    "SPIDERFORGE_JUDGE_GEMINI_MODEL", "gemini-3.5-flash-lite"
)
JUDGE_PROVIDERS = ("ollama", "gemini")
GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
_TRANSIENT_HTTP = {429, 500, 502, 503, 504}


class JudgeError(RuntimeError):
    """判斷模型連線失敗 / 回傳非合法 JSON / 設定錯誤。"""


def judge_provider() -> str:
    """每次呼叫時讀取，讓 .env 或測試可以切換。"""
    provider = os.environ.get("SPIDERFORGE_JUDGE_PROVIDER", "ollama").strip().lower()
    if provider not in JUDGE_PROVIDERS:
        raise JudgeError(
            f"SPIDERFORGE_JUDGE_PROVIDER 只允許 {' / '.join(JUDGE_PROVIDERS)}：{provider!r}"
        )
    return provider


def judge(
    *,
    system: str,
    user: str,
    schema: dict[str, Any],
    model: str | None = None,
    num_ctx: int = 8192,
    timeout_s: int = 300,
) -> dict[str, Any]:
    """呼叫判斷模型，回傳符合 schema 的 dict。

    temperature=0 求判斷可重現（Gemini 3 系列則用模型預設並以 minimal thinking 求快）。
    連線失敗或回傳非法 JSON → 拋 JudgeError（fail-fast，不腦補一個看似合理的結果，
    符合 research-harness 原則）。
    """
    if judge_provider() == "gemini":
        return _judge_gemini(
            system=system, user=user, schema=schema, model=model, timeout_s=timeout_s
        )
    return _judge_ollama(
        system=system,
        user=user,
        schema=schema,
        model=model,
        num_ctx=num_ctx,
        timeout_s=timeout_s,
    )


def _judge_ollama(
    *,
    system: str,
    user: str,
    schema: dict[str, Any],
    model: str | None,
    num_ctx: int,
    timeout_s: int,
) -> dict[str, Any]:
    payload = {
        "model": model or DEFAULT_MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "format": schema,  # ← JSON schema constrained decoding
        "stream": False,
        "options": {"num_ctx": num_ctx, "temperature": 0},
    }
    try:
        resp = requests.post(f"{OLLAMA_URL}/api/chat", json=payload, timeout=timeout_s)
        resp.raise_for_status()
    except requests.RequestException as e:
        raise JudgeError(f"Ollama 連線失敗（{OLLAMA_URL}）：{e}") from e

    content = resp.json().get("message", {}).get("content", "")
    try:
        return json.loads(content)
    except json.JSONDecodeError as e:
        raise JudgeError(f"模型回傳非合法 JSON：{content!r}") from e


def _gemini_output_text(payload: dict) -> str:
    for step in reversed(payload.get("steps") or []):
        if step.get("type") != "model_output":
            continue
        for block in step.get("content") or []:
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                return block["text"]
    raise JudgeError("Gemini 回應缺少 model_output text")


def _judge_gemini(
    *,
    system: str,
    user: str,
    schema: dict[str, Any],
    model: str | None,
    timeout_s: int,
    max_retries: int = 3,
    post_fn=requests.post,
    sleep_fn=time.sleep,
) -> dict[str, Any]:
    from .topic import _load_env

    _load_env()
    api_key = os.getenv("LLM_API_KEY")
    if not api_key:
        raise JudgeError("Gemini 金鑰缺漏（env LLM_API_KEY）")

    body = {
        "model": model or DEFAULT_GEMINI_MODEL,
        # 系統指示與使用者內容合併成單一 input，與 clients/topic.py 一致。
        "input": f"{system}\n\n{user}",
        "store": False,
        "generation_config": {
            "thinking_level": "minimal",
            "max_output_tokens": 2048,
        },
        "response_format": {
            "type": "text",
            "mime_type": "application/json",
            "schema": schema,
        },
    }
    response = None
    delay = 2.0
    for attempt in range(max_retries + 1):
        try:
            response = post_fn(
                GEMINI_API_URL,
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json=body,
                timeout=timeout_s,
            )
            if response.status_code < 400:
                break
            if response.status_code not in _TRANSIENT_HTTP:
                raise JudgeError(
                    f"Gemini judge HTTP {response.status_code}: {response.text[:300]}"
                )
            if attempt == max_retries:
                raise JudgeError(f"Gemini judge HTTP {response.status_code}，重試耗盡")
            sleep_fn(delay)
            delay *= 2
        except requests.RequestException as e:
            if attempt == max_retries:
                raise JudgeError("Gemini judge 連線失敗，重試耗盡") from e
            sleep_fn(delay)
            delay *= 2

    if response is None:
        raise JudgeError("Gemini judge 未回傳 response")
    try:
        payload = response.json()
    except ValueError as e:
        raise JudgeError("Gemini judge 回應不是合法 JSON") from e
    if payload.get("status") != "completed":
        raise JudgeError(f"Gemini judge interaction 未完成：{payload.get('status', 'unknown')}")
    content = _gemini_output_text(payload)
    try:
        result = json.loads(content)
    except json.JSONDecodeError as e:
        raise JudgeError(f"模型回傳非合法 JSON：{content!r}") from e
    if not isinstance(result, dict):
        raise JudgeError(f"模型回傳非 JSON 物件：{content!r}")
    return result
