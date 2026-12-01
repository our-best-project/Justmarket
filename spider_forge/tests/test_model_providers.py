"""模型供應商合規測試：只允許 Google Gemini／Gemma，不得回到中國或中資模型。

全部離線：以假 HTTP 回應取代真實 API，不需要金鑰或 Ollama。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from spider_forge import cli, config
from spider_forge import pipeline as graph
from spider_forge.clients import coder as coder_client
from spider_forge.clients import judge as judge_client
from spider_forge.shared import topic as topic_service

_PACKAGE_DIR = Path(__file__).resolve().parents[1]
_BANNED = re.compile(r"deepseek|kimi|moonshot|qwen|baai|bge-m3", re.IGNORECASE)


def t_default_providers_are_gemini():
    providers = (
        config.GENERATION_PROVIDER,
        config.REPAIR_PROVIDER,
        config.FINAL_REPAIR_PROVIDER,
    )
    cfgs = [coder_client._cfg(p) for p in coder_client.PROVIDERS]
    ok = (
        providers == ("gemini", "gemini", "gemini_final")
        and all("generativelanguage.googleapis.com" in c.base_url for c in cfgs)
        and all(c.api_key_env == "LLM_API_KEY" for c in cfgs)
        and all(c.model.startswith("gemini-") for c in cfgs)
    )
    return ok, f"providers={providers} models={[c.model for c in cfgs]}"


def t_removed_providers_are_rejected():
    rejected = []
    for name in ("deepseek", "kimi", "moonshot"):
        try:
            coder_client._cfg(name)
        except ValueError:
            rejected.append(name)
    return rejected == ["deepseek", "kimi", "moonshot"], f"rejected={rejected}"


def t_coder_model_env_override():
    saved = {k: os.environ.get(k) for k in ("SPIDERFORGE_CODER_MODEL", "SPIDERFORGE_FINAL_CODER_MODEL")}
    os.environ["SPIDERFORGE_CODER_MODEL"] = "gemini-test-flash"
    os.environ["SPIDERFORGE_FINAL_CODER_MODEL"] = "gemini-test-pro"
    try:
        models = (coder_client._cfg("gemini").model, coder_client._cfg("gemini_final").model)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return models == ("gemini-test-flash", "gemini-test-pro"), f"models={models}"


def t_coder_request_omits_temperature_and_uses_openai_endpoint():
    captured = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [{"finish_reason": "stop", "message": {"content": "```python\nx = 1\n```"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            }

    def fake_post(url, *, headers, json, timeout):
        captured.update(url=url, body=json, timeout=timeout, has_auth="Authorization" in headers)
        return FakeResponse()

    saved_key = os.environ.get("LLM_API_KEY")
    os.environ["LLM_API_KEY"] = "fake-key-for-offline-test"
    original = coder_client.requests.post
    coder_client.requests.post = fake_post
    coder_client.drain_usage()
    try:
        text = coder_client.complete("寫程式", provider="gemini")
        usage = coder_client.drain_usage()
    finally:
        coder_client.requests.post = original
        if saved_key is None:
            os.environ.pop("LLM_API_KEY", None)
        else:
            os.environ["LLM_API_KEY"] = saved_key
    body = captured.get("body") or {}
    ok = (
        captured.get("url", "").endswith("/v1beta/openai/chat/completions")
        and "temperature" not in body
        and body.get("model", "").startswith("gemini-")
        and captured.get("timeout", 0) >= 600
        and captured.get("has_auth")
        and coder_client.extract_code(text) == "x = 1"
        and usage and usage[0]["provider"] == "gemini"
    )
    return ok, f"url={captured.get('url')} body_keys={sorted(body)} timeout={captured.get('timeout')}"


def t_route_uses_final_repair_node():
    second = graph.route_after_diagnose({"retry_count": 2, "max_retries": 2})
    provider = graph.route_after_diagnose(
        {"failure_class": "provider_failure", "provider_retry_count": 1, "final_repair_used": True}
    )
    nodes = set(graph.build_pipeline().get_graph().nodes)
    ok = (
        second == "repair_code_final"
        and provider == "repair_code_final"
        and "repair_code_final" in nodes
        and not any("kimi" in n for n in nodes)
    )
    return ok, f"second={second} provider={provider}"


def t_judge_defaults_to_gemma_on_ollama():
    saved = os.environ.pop("SPIDERFORGE_JUDGE_PROVIDER", None)
    try:
        provider = judge_client.judge_provider()
    finally:
        if saved is not None:
            os.environ["SPIDERFORGE_JUDGE_PROVIDER"] = saved
    ok = provider == "ollama" and (
        judge_client.DEFAULT_MODEL == "gemma3:4b"
        or "SPIDERFORGE_JUDGE_MODEL" in os.environ
    )
    return ok, f"provider={provider} model={judge_client.DEFAULT_MODEL}"


def t_judge_gemini_returns_same_shape_as_ollama():
    schema = {
        "type": "object",
        "properties": {"strategy": {"type": "string", "enum": ["api", "dom", "hybrid"]}},
        "required": ["strategy"],
    }
    captured = {}

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {
                "status": "completed",
                "steps": [
                    {"type": "model_output", "content": [{"type": "text", "text": '{"strategy": "dom"}'}]}
                ],
            }

    def fake_post(url, *, headers, json, timeout):
        captured.update(url=url, body=json)
        return FakeResponse()

    saved_key = os.environ.get("LLM_API_KEY")
    os.environ["LLM_API_KEY"] = "fake-key-for-offline-test"
    try:
        result = judge_client._judge_gemini(
            system="只輸出 JSON", user="選策略", schema=schema, model=None,
            timeout_s=30, post_fn=fake_post, sleep_fn=lambda _s: None,
        )
    finally:
        if saved_key is None:
            os.environ.pop("LLM_API_KEY", None)
        else:
            os.environ["LLM_API_KEY"] = saved_key
    body = captured.get("body") or {}
    ok = (
        result == {"strategy": "dom"}
        and captured.get("url", "").endswith("/v1beta/interactions")
        and body.get("response_format", {}).get("schema") == schema
        and "fake-key" not in json.dumps(body)
    )
    return ok, f"result={result} model={body.get('model')}"


def t_judge_rejects_unknown_provider():
    saved = os.environ.get("SPIDERFORGE_JUDGE_PROVIDER")
    os.environ["SPIDERFORGE_JUDGE_PROVIDER"] = "qwen"
    try:
        judge_client.judge_provider()
        ok = False
    except judge_client.JudgeError:
        ok = True
    finally:
        if saved is None:
            os.environ.pop("SPIDERFORGE_JUDGE_PROVIDER", None)
        else:
            os.environ["SPIDERFORGE_JUDGE_PROVIDER"] = saved
    return ok, "unknown judge provider rejected" if ok else "accepted unknown provider"


def t_topic_defaults_are_compliant():
    train_default = cli.build_parser().parse_args(["train-topic", "gold.jsonl"]).model
    prefixed = topic_service.embedding_inputs(["標題\n內文"], train_default)
    legacy = topic_service.embedding_inputs(["標題"], "some-org/legacy-model")
    ok = (
        topic_service.DEFAULT_CONFIG["ollama_model"] == "gemma3:4b"
        and train_default == "intfloat/multilingual-e5-large"
        and prefixed == ["query: 標題\n內文"]
        and topic_service.embedding_inputs(prefixed, train_default) == prefixed
        and legacy == ["標題"]
    )
    return ok, f"train_default={train_default} prefixed={prefixed}"


def t_no_banned_model_names_in_code():
    hits = []
    for path in _PACKAGE_DIR.rglob("*.py"):
        if path.name == Path(__file__).name or "runtime" in path.parts:
            continue
        for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _BANNED.search(line):
                hits.append(f"{path.relative_to(_PACKAGE_DIR)}:{no}")
    return not hits, f"hits={hits[:10]}"


TESTS = [
    t_default_providers_are_gemini,
    t_removed_providers_are_rejected,
    t_coder_model_env_override,
    t_coder_request_omits_temperature_and_uses_openai_endpoint,
    t_route_uses_final_repair_node,
    t_judge_defaults_to_gemma_on_ollama,
    t_judge_gemini_returns_same_shape_as_ollama,
    t_judge_rejects_unknown_provider,
    t_topic_defaults_are_compliant,
    t_no_banned_model_names_in_code,
]
