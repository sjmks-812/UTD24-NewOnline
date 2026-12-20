"""OpenAI-compatible provider support for the LLM client.

Only DeepSeek's official endpoint receives the DeepSeek-only ``thinking``
request field; every other compatible endpoint gets a plain
chat-completions payload with ``response_format`` and ``temperature``.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
import respx

from app.ai.deepseek import DeepSeekClient
from app.ai.errors import LLMError
from app.core.config import Settings

ROOT = Path(__file__).resolve().parents[1]
SETTINGS_JS = ROOT / "app" / "web" / "static" / "settings.js"


def _settings(base_url: str, *, key: str = "sk-test", thinking: bool = False) -> Settings:
    return Settings(
        _env_file=None,
        llm_api_key=key,
        llm_base_url=base_url,
        llm_model="gpt-4o-mini",
        llm_thinking_enabled=thinking,
    )


def _response() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-test",
            "model": "my-service-model",
            "choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3},
        },
    )


def _chat(settings: Settings):
    return asyncio.run(
        DeepSeekClient(settings).chat_json(
            system="system prompt",
            user="user prompt",
            model=settings.llm_model,
            max_tokens=256,
        )
    )


def test_openai_compatible_endpoint_gets_no_deepseek_thinking_field():
    settings = _settings("https://api.openai.com/v1/", thinking=True)
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://api.openai.com/v1/chat/completions").mock(return_value=_response())
        result = _chat(settings)
    assert result.content == '{"ok": true}'
    assert result.prompt_tokens == 12 and result.completion_tokens == 3
    request = route.calls.last.request
    assert request.url == "https://api.openai.com/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer sk-test"
    payload = json.loads(request.content)
    assert "thinking" not in payload  # DeepSeek-only field must not leak to other providers
    assert payload["model"] == "gpt-4o-mini"
    assert payload["messages"] == [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "user prompt"},
    ]
    assert payload["response_format"] == {"type": "json_object"}
    assert payload["temperature"] == 0.2
    assert payload["max_tokens"] == 256


def test_custom_gateway_and_local_ollama_endpoints_use_plain_payload():
    for base in ("https://gateway.example.edu/v1", "http://localhost:11434/v1"):
        settings = _settings(base, key="not-needed", thinking=True)
        with respx.mock(assert_all_called=True) as mock:
            route = mock.post(f"{base}/chat/completions").mock(return_value=_response())
            result = _chat(settings)
        assert result.content == '{"ok": true}'
        payload = json.loads(route.calls.last.request.content)
        assert "thinking" not in payload and "temperature" in payload


def test_deepseek_official_endpoint_keeps_thinking_switch_and_temperature_rules():
    disabled = _settings("https://api.deepseek.com", thinking=False)
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://api.deepseek.com/chat/completions").mock(return_value=_response())
        _chat(disabled)
    payload = json.loads(route.calls.last.request.content)
    assert payload["thinking"] == {"type": "disabled"}
    assert payload["temperature"] == 0.2

    enabled = _settings("https://api.deepseek.com/v1", thinking=True)
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://api.deepseek.com/v1/chat/completions").mock(return_value=_response())
        _chat(enabled)
    payload = json.loads(route.calls.last.request.content)
    assert payload["thinking"] == {"type": "enabled"}
    assert "temperature" not in payload


def test_missing_key_error_is_provider_neutral_and_no_request_is_made():
    settings = _settings("https://api.openai.com/v1", key="")
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post("https://api.openai.com/v1/chat/completions").mock(return_value=_response())
        with pytest.raises(LLMError) as exc_info:
            _chat(settings)
    assert not route.called
    message = str(exc_info.value)
    assert "未配置模型 API Key" in message and "DeepSeek" not in message


_SETTINGS_JS_HARNESS = r"""
// Minimal DOM stub for settings.js: only the provider quick-fill behaviour.
const fs = require("fs");
const assert = require("assert");
const source = fs.readFileSync(process.argv[2], "utf8");

function makeField(initial) {
  return {
    value: initial || "",
    listeners: {},
    focused: false,
    addEventListener(type, fn) { this.listeners[type] = fn; },
    focus() { this.focused = true; }
  };
}
const presets = {
  deepseek: { base: "https://api.deepseek.com", model: "deepseek-flash", input: "2.16", output: "8.64" },
  openai: { base: "https://api.openai.com/v1", model: "gpt-4o-mini", input: "1.08", output: "4.32" },
  custom: { base: "", model: "", input: "", output: "" }
};
const options = Object.keys(presets).map((key) => ({
  value: key,
  getAttribute(name) {
    const map = { "data-base-url": "base", "data-model": "model", "data-input-price": "input", "data-output-price": "output" };
    return map[name] ? presets[key][map[name]] : null;
  }
}));
const provider = {
  options,
  selectedIndex: 0,
  get value() { return options[this.selectedIndex].value; },
  set value(key) { this.selectedIndex = options.findIndex((o) => o.value === key); },
  listeners: {},
  addEventListener(type, fn) { this.listeners[type] = fn; },
  change() { this.listeners.change(); }
};
const fields = {
  "#llm_base_url": makeField("https://api.deepseek.com"),
  "#llm_model": makeField("deepseek-flash"),
  "#llm_input_price_per_million_cny": makeField("2.16"),
  "#llm_output_price_per_million_cny": makeField("8.64")
};
const row = { hidden: true };
const checkbox = { disabled: true };
const form = {
  querySelector(selector) {
    if (selector === "[data-llm-provider]") return provider;
    if (selector === "[data-llm-thinking-row]") return row;
    if (selector === "#llm_thinking_enabled") return checkbox;
    return fields[selector] || null;
  }
};
global.document = { querySelector(selector) { return selector === "[data-llm-form]" ? form : null; } };

eval(source);

// DeepSeek official endpoint (including api.* subdomains) supports thinking.
assert.strictEqual(row.hidden, false);
assert.strictEqual(checkbox.disabled, false);

// OpenAI preset fills primary fields and hides/deactivates thinking.
provider.value = "openai";
provider.change();
assert.strictEqual(fields["#llm_base_url"].value, "https://api.openai.com/v1");
assert.strictEqual(fields["#llm_model"].value, "gpt-4o-mini");
assert.strictEqual(fields["#llm_input_price_per_million_cny"].value, "1.08");
assert.strictEqual(fields["#llm_output_price_per_million_cny"].value, "4.32");
assert.strictEqual(row.hidden, true);
assert.strictEqual(checkbox.disabled, true);

// Custom clears the prefilled values and focuses the endpoint for typing.
provider.value = "custom";
provider.change();
assert.strictEqual(fields["#llm_base_url"].value, "");
assert.strictEqual(fields["#llm_model"].value, "");
assert.strictEqual(fields["#llm_input_price_per_million_cny"].value, "");
assert.strictEqual(fields["#llm_output_price_per_million_cny"].value, "");
assert.strictEqual(fields["#llm_base_url"].focused, true);
assert.strictEqual(row.hidden, true);

// Typing DeepSeek's own host re-enables thinking; lookalike hosts must not.
fields["#llm_base_url"].value = "https://api.deepseek.com";
fields["#llm_base_url"].listeners.input();
assert.strictEqual(row.hidden, false);
assert.strictEqual(checkbox.disabled, false);
fields["#llm_base_url"].value = "https://deepseek.com.evil.example/v1";
fields["#llm_base_url"].listeners.input();
assert.strictEqual(row.hidden, true);
assert.strictEqual(checkbox.disabled, true);
fields["#llm_base_url"].value = "https://notdeepseek.com/v1";
fields["#llm_base_url"].listeners.input();
assert.strictEqual(row.hidden, true);
console.log("settings provider stub ok");
"""


def test_settings_provider_script_behaviour_with_stub_dom(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available")
    harness_path = tmp_path / "settings_stub.cjs"
    harness_path.write_text(_SETTINGS_JS_HARNESS, encoding="utf-8")
    result = subprocess.run(
        [node, str(harness_path), str(SETTINGS_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "settings provider stub ok" in result.stdout
