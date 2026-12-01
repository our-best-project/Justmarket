"""強模型 code client：產 code / 修 code（docs/spec/08 §2）。

一般產碼與修復走 Gemini Flash（provider ``gemini``）；重試耗盡前的最後一輪修復走
``gemini_final``（可改指定更強的模型）。兩者都用 Gemini 的 OpenAI 相容端點，
沿用 llm_MMJSUN/client.py 的 OpenAI 相容 + 指數退避重試範式；輸出是
「程式碼字串」不是結構化 JSON，所以走純文字 completion（不強制 json_schema）。

Gemini 3 系列無法關閉 thinking，回應較慢、thinking token 也計入輸出上限，
所以逾時與 max_tokens 都比舊設定寬鬆；temperature 預設不送（Gemini 3 官方建議維持預設值）。

環境變數（皆在 .env）：
  LLM_API_KEY                     Gemini 金鑰（與 topic gate 共用）
  SPIDERFORGE_CODER_MODEL         一般產碼／修復模型（預設 gemini-3.5-flash）
  SPIDERFORGE_FINAL_CODER_MODEL   最後一輪修復模型（預設 gemini-3.8-flash）
  SPIDERFORGE_CODER_BASE_URL      選用；覆寫 OpenAI 相容端點
  SPIDER_FORGE_MAX_COMPLETION_TOKENS  選用；覆寫輸出 token 上限
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

import requests

GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
DEFAULT_CODER_MODEL = "gemini-3.5-flash"
DEFAULT_FINAL_CODER_MODEL = "gemini-3.8-flash"
PROVIDERS = ("gemini", "gemini_final")
# Gemini 3 thinking 無法關閉，長 prompt 全量重寫常需數分鐘 → 每次請求給 10 分鐘。
REQUEST_TIMEOUT = 600
MAX_HTTP_RETRIES = 3


class CoderError(RuntimeError):
    """強模型呼叫失敗（金鑰缺漏、HTTP 錯誤重試耗盡、連線失敗）。"""


# 每次 complete() 成功都記一筆 token 用量；批次服務每站跑完 drain 一次做維運紀錄。
_USAGE: list[dict] = []


def drain_usage() -> list[dict]:
    """取出並清空累積的 token 用量（呼叫端負責在每個工作邊界呼叫）。"""
    global _USAGE
    out, _USAGE = _USAGE, []
    return out


@dataclass
class CoderConfig:
    name: str
    base_url: str
    api_key_env: str
    model: str
    default_temperature: float | None   # None = 不送 temperature，用模型預設
    default_max_tokens: int             # 含 thinking token


def _cfg(provider: str) -> CoderConfig:
    p = provider.lower()
    base_url = os.getenv("SPIDERFORGE_CODER_BASE_URL", GEMINI_OPENAI_BASE_URL)
    if p == "gemini":
        return CoderConfig(
            "gemini",
            base_url,
            "LLM_API_KEY",
            os.getenv("SPIDERFORGE_CODER_MODEL", DEFAULT_CODER_MODEL),
            None,
            16000,
        )
    if p == "gemini_final":
        return CoderConfig(
            "gemini_final",
            base_url,
            "LLM_API_KEY",
            os.getenv("SPIDERFORGE_FINAL_CODER_MODEL", DEFAULT_FINAL_CODER_MODEL),
            None,
            24000,
        )
    raise ValueError(f"未知 provider：{provider}（僅允許 {', '.join(PROVIDERS)}）")


def _load_env() -> None:
    """從 cwd 往上找 .env，只補未設定的變數（同 client.py 規則，容忍 BOM）。"""
    for folder in [Path.cwd(), *Path.cwd().parents]:
        env_file = folder / ".env"
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                os.environ.setdefault(key.strip(), value.strip())
            return


def complete(
    prompt: str,
    *,
    system: str = "",
    provider: str = "gemini",
    temperature: float | None = None,
    timeout_s: int = REQUEST_TIMEOUT,
) -> str:
    """呼叫強模型，回傳純文字輸出。temperature=None 時用該 provider 的預設。"""
    _load_env()
    cfg = _cfg(provider)
    key = os.getenv(cfg.api_key_env)
    if not key:
        raise CoderError(f"{cfg.name} 金鑰缺漏（env {cfg.api_key_env}）")
    temp = cfg.default_temperature if temperature is None else temperature
    max_tokens = int(
        os.getenv("SPIDER_FORGE_MAX_COMPLETION_TOKENS", str(cfg.default_max_tokens))
    )

    messages = ([{"role": "system", "content": system}] if system else []) + [
        {"role": "user", "content": prompt}
    ]
    delay = 5.0
    for attempt in range(MAX_HTTP_RETRIES + 1):
        try:
            resp = requests.post(
                f"{cfg.base_url.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "model": cfg.model,
                    **({} if temp is None else {"temperature": temp}),
                    "max_tokens": max_tokens,
                    "messages": messages,
                },
                timeout=timeout_s,
            )
            resp.raise_for_status()
            data = resp.json()
            usage = data.get("usage", {})
            _USAGE.append({
                "provider": cfg.name,
                "model": cfg.model,
                "prompt_tokens": usage.get("prompt_tokens", 0),
                "completion_tokens": usage.get("completion_tokens", 0),
            })
            choice = data["choices"][0]
            if choice.get("finish_reason") == "length":
                raise CoderError(
                    f"{cfg.name} 輸出達 {max_tokens} token 上限，拒收截斷程式碼"
                )
            content = (choice.get("message") or {}).get("content") or ""
            if not content.strip():
                raise CoderError(f"{cfg.name} 回傳空白內容")
            return content
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else 0
            if status not in (429, 500, 502, 503, 504) or attempt == MAX_HTTP_RETRIES:
                body = e.response.text[:300] if e.response is not None else ""
                raise CoderError(f"{cfg.name} HTTP {status}: {body}") from e
            time.sleep(delay)
            delay *= 2
        except requests.RequestException as e:
            if attempt == MAX_HTTP_RETRIES:
                raise CoderError(f"{cfg.name} 連線失敗：{e}") from e
            time.sleep(delay)
            delay *= 2
    raise CoderError("unreachable")


def extract_code(text: str) -> str:
    """從模型輸出抽出程式碼（優先取 ```python ... ``` 圍欄，無則整段）。"""
    m = re.search(r"```(?:python)?\s*\n(.*?)```", text, re.DOTALL)
    return (m.group(1) if m else text).strip()
