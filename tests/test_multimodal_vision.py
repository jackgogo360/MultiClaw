from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from multiclaw.agent.compaction import ContextCompactor, estimate_request_tokens
from multiclaw.agent.multiclaw import MultiClawAgent, _build_tool_result_msg
from multiclaw.config.settings import Settings
from multiclaw.events import EventBus
from multiclaw.llm.multimodal import (
    DEFAULT_VISION_TOKENS_PER_IMAGE,
    hydrate_multimodal_messages,
    load_workspace_image_bytes,
    prune_image_refs,
)
from multiclaw.llm.providers import AnthropicAdapter, OpenAIAdapter
from multiclaw.llm.router import CapabilityTag, ModelRouter
from multiclaw.memory import MemoryEntry
from multiclaw.runtime.inference import InferenceRouter, inference_scope
from multiclaw.secrets.resolver import ResolvedCredentials, SecretBytes
from multiclaw.tenancy import TenantContext
from multiclaw.tools.base import ToolBuilder, ToolExecutionResult, ToolInvocation, ToolStatus
from multiclaw.tools.registry import ToolRegistry
from multiclaw.workflow.models import RecoveryStrategy
from pydantic import BaseModel

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
    b"\x00\x00\x00\rIDATx\xdac\xfc\xcf\xf0\xbf\x1e\x00\x06\x83\x02\x7f\x94\x95\xd7\x90"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _write_shot(workspace: Path, idx: int, payload: bytes | None = None) -> dict:
    raw = payload if payload is not None else PNG_BYTES + bytes([idx % 250])
    shots = workspace / ".multiclaw" / "computer-use" / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(raw).hexdigest()
    rel = f".multiclaw/computer-use/screenshots/{digest}.png"
    (workspace / rel).write_bytes(raw)
    return {
        "type": "image_ref",
        "path": rel,
        "media_type": "image/png",
        "width": 1280,
        "height": 800,
        "sha256": digest,
    }


def test_openai_adapter_hydrates_tool_images_after_contiguous_tool_batch(tmp_path: Path) -> None:
    ref1 = _write_shot(tmp_path, 1)
    ref2 = _write_shot(tmp_path, 2)
    messages = [
        {"role": "user", "content": "check two tabs"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}},
                {"id": "call_2", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}},
            ],
        },
        _build_tool_result_msg("call_1", "First view", image_ref=ref1),
        _build_tool_result_msg("call_2", "Second view", image_ref=ref2),
    ]

    adapter = OpenAIAdapter(api_key="sk-test", base_url="https://api.openai.com/v1")
    req = adapter.build_request("gpt-4o-mini", messages, [], workspace_root=tmp_path)
    out = req["body"]["messages"]

    assert [m["role"] for m in out] == ["user", "assistant", "tool", "tool", "user"]
    assert isinstance(out[2]["content"], str)
    assert isinstance(out[3]["content"], str)
    assert out[2]["tool_call_id"] == "call_1"
    assert out[3]["tool_call_id"] == "call_2"
    obs_blocks = out[4]["content"]
    img_blocks = [b for b in obs_blocks if b.get("type") == "image_url"]
    assert len(img_blocks) == 2
    assert img_blocks[0]["image_url"]["url"].startswith("data:image/png;base64,")


def test_anthropic_adapter_hydrates_image_inside_tool_result_content(tmp_path: Path) -> None:
    ref = _write_shot(tmp_path, 7)
    messages = [
        {"role": "user", "content": "open page"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_a", "type": "function", "function": {"name": "browser_open", "arguments": '{"url":"https://example.com"}'}}
            ],
        },
        _build_tool_result_msg("call_a", "Opened page", image_ref=ref),
    ]

    adapter = AnthropicAdapter(api_key="ant-test", base_url="https://api.anthropic.com")
    req = adapter.build_request("claude-sonnet-4-6", messages, [], workspace_root=tmp_path)
    user_turn = req["body"]["messages"][-1]
    assert user_turn["role"] == "user"
    tool_res = user_turn["content"][0]
    assert tool_res["type"] == "tool_result"
    assert tool_res["tool_use_id"] == "call_a"
    blocks = tool_res["content"]
    assert blocks[0] == {"type": "text", "text": "Opened page"}
    assert blocks[1]["type"] == "image"
    assert blocks[1]["source"]["type"] == "base64"
    assert blocks[1]["source"]["media_type"] == "image/png"
    decoded = base64.b64decode(blocks[1]["source"]["data"])
    assert decoded.startswith(b"\x89PNG\r\n\x1a\n")


def test_sliding_window_keeps_only_last_three_screenshots_and_uses_fixed_token_cost(tmp_path: Path) -> None:
    large_png = PNG_BYTES + b"A" * 200_000
    messages: list[dict] = [{"role": "user", "content": "automate workflow"}]
    for idx in range(6):
        ref = _write_shot(tmp_path, idx + 1, payload=large_png + bytes([idx]))
        messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": f"c{idx}", "type": "function", "function": {"name": "browser_click", "arguments": "{}"}}],
            }
        )
        messages.append(_build_tool_result_msg(f"c{idx}", f"step {idx}", image_ref=ref))

    pruned = prune_image_refs(messages, max_live_images=3)
    live_refs = [
        b
        for m in pruned
        if isinstance(m.get("content"), list)
        for b in m["content"]
        if isinstance(b, dict) and b.get("type") == "image_ref"
    ]
    omitted = [
        b
        for m in pruned
        if isinstance(m.get("content"), list)
        for b in m["content"]
        if isinstance(b, dict) and b.get("type") == "text" and "Earlier screenshot omitted" in b.get("text", "")
    ]
    assert len(live_refs) == 3
    assert len(omitted) == 3

    # Hydrated base64 payload must NOT inflate text token estimates (~1400 fixed per live image).
    est_before = estimate_request_tokens(pruned)
    hydrated_anthropic = hydrate_multimodal_messages(pruned, provider="anthropic", workspace_root=tmp_path, max_live_images=3)
    est_after = estimate_request_tokens(hydrated_anthropic)
    assert abs(est_after - est_before) < 200
    assert est_after >= 3 * DEFAULT_VISION_TOKENS_PER_IMAGE
    assert est_after < 8000


def test_workspace_image_loader_blocks_traversal_and_symlinks(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    shots = workspace / ".multiclaw" / "computer-use" / "screenshots"
    shots.mkdir(parents=True)
    outside = tmp_path / "host_secret.png"
    outside.write_bytes(PNG_BYTES)

    with pytest.raises(ValueError):
        load_workspace_image_bytes(workspace, "../host_secret.png")
    with pytest.raises(ValueError):
        load_workspace_image_bytes(workspace, ".env")
    with pytest.raises(ValueError):
        load_workspace_image_bytes(workspace, "/etc/passwd")

    symlink_shot = shots / "evil.png"
    os.symlink(outside, symlink_shot)
    with pytest.raises(ValueError):
        load_workspace_image_bytes(workspace, ".multiclaw/computer-use/screenshots/evil.png")

    # Hydration degrades safely without leaking host bytes into payload.
    messages = [
        _build_tool_result_msg(
            "c1",
            "captured",
            image_ref={
                "type": "image_ref",
                "path": ".multiclaw/computer-use/screenshots/evil.png",
                "media_type": "image/png",
                "width": 100,
                "height": 100,
                "sha256": hashlib.sha256(PNG_BYTES).hexdigest(),
            },
        )
    ]
    hydrated = hydrate_multimodal_messages(messages, provider="openai", workspace_root=workspace)
    assert "data:image/png;base64" not in json.dumps(hydrated)


@pytest.mark.asyncio
async def test_non_vision_model_strips_images_while_vision_model_hydrates(tmp_path: Path) -> None:
    ref = _write_shot(tmp_path, 3)
    settings = Settings(
        _config_file="/nonexistent",
        llm={
            "default_provider": "openai",
            "default_model": "vision-model",
            "model_providers": {
                "vision-model": "openai",
                "text-only-model": "openai",
            },
            "capability_tags": {
                "vision-model": ["text", "function_calling", "vision"],
                "text-only-model": ["text", "function_calling"],
            },
            "providers": {
                "openai": {"base_url": "https://api.openai.example/v1"},
            },
            "max_retries": 0,
        },
    )

    router = ModelRouter(settings)
    assert router.has_capability("vision-model", CapabilityTag.VISION) is True
    assert router.has_capability("text-only-model", CapabilityTag.VISION) is False

    seen_bodies: list[dict] = []

    class FakeClient:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def post(self, url, *, headers=None, json=None):
            import httpx

            seen_bodies.append(json)
            req = httpx.Request("POST", url)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "done"}}]},
                request=req,
            )

    async def fake_resolve(_provider, _explicit):
        return ResolvedCredentials(
            provider_name="openai",
            source="user",
            base_url="https://api.openai.example/v1",
            api_key=SecretBytes(b"sk-test"),
        )

    inf = InferenceRouter(router, settings=settings, workspace_root=tmp_path)
    ctx = TenantContext(tenant_id="t1", workspace_id="w1", session_id="s1", run_id="r1")

    base_messages = [
        {"role": "user", "content": "look at page"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}}]},
        _build_tool_result_msg("c1", "DOM ok", image_ref=ref),
    ]

    with patch.object(router, "_resolve_credentials", side_effect=fake_resolve), patch("httpx.AsyncClient", FakeClient):
        with inference_scope(ctx, settings=settings, workspace_root=tmp_path):
            await inf.completion("vision-model", json.loads(json.dumps(base_messages)))
            await inf.completion("text-only-model", json.loads(json.dumps(base_messages)))

    assert len(seen_bodies) == 2
    assert "data:image/png;base64" in json.dumps(seen_bodies[0])
    assert "data:image/png;base64" not in json.dumps(seen_bodies[1])
    assert "lacks vision capability" in json.dumps(seen_bodies[1])


class _EmptyToolParams(BaseModel):
    step: int = 1


class _ScreenshotDummyTool(ToolBuilder[_EmptyToolParams]):
    name = "fake_shot"
    description = "Returns fake screenshot ref"
    parameters_schema = _EmptyToolParams
    recovery_strategy = RecoveryStrategy.READ_ONLY_REPLAY
    read_only = True

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace

    def validate(self, params: dict) -> _EmptyToolParams:
        return _EmptyToolParams(**params)

    def build(self, params: _EmptyToolParams) -> ToolInvocation[_EmptyToolParams]:
        ws = self.workspace

        class _Inv(ToolInvocation[_EmptyToolParams]):
            async def execute(self) -> ToolExecutionResult:
                ref = _write_shot(ws, self.params.step, payload=PNG_BYTES + b"Z" * 1024 + bytes([self.params.step]))
                return ToolExecutionResult(
                    status=ToolStatus.SUCCESS,
                    content=f"Captured step {self.params.step} at {ref['path']}",
                    data={"image_ref": ref},
                )

        return _Inv(self.name, params)


@pytest.mark.asyncio
async def test_compactor_bounds_twenty_screenshot_turns_without_persisting_base64(tmp_path: Path) -> None:
    saved_entries: list[MemoryEntry] = []

    class FakeMemory:
        async def save(self, _ctx, entry: MemoryEntry):
            saved_entries.append(entry)

        async def recent(self, _ctx, limit: int = 50, entry_type: str | None = None):
            return []

        async def context(self, _ctx, max_chars: int, limit: int, entry_type: str | None = None):
            return []

    messages: list[dict] = [{"role": "user", "content": "Navigate 20 pages"}]
    for i in range(1, 21):
        ref = _write_shot(tmp_path, i, payload=PNG_BYTES + b"B" * 2048 + bytes([i]))
        messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": f"call_{i}", "type": "function", "function": {"name": "browser_click", "arguments": "{}"}}],
            }
        )
        msg = _build_tool_result_msg(f"call_{i}", f"Step {i} ok", image_ref=ref)
        messages.append(msg)
        await FakeMemory().save(None, MemoryEntry(content=f"Step {i} ok", type="tool_result", session_id="s1"))

    compactor = ContextCompactor(
        10000,
        2000,
        workspace_root=tmp_path,
        max_live_images=3,
        vision_tokens_per_image=1400,
    )
    prepared = await compactor.prepare(messages)
    assert estimate_request_tokens(prepared) + 2000 <= 10000
    live = [
        b
        for m in prepared
        if isinstance(m.get("content"), list)
        for b in m["content"]
        if isinstance(b, dict) and b.get("type") == "image_ref"
    ]
    assert len(live) <= 3
    # Persisted memory entries remain pure lightweight text (zero base64).
    assert all("base64" not in entry.content for entry in saved_entries)
