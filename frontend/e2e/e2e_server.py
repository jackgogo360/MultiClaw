"""Self-contained local FastAPI + SPA server for Playwright E2E tests."""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT_DIR / "src"))


def _setup_environment(tmp_dir: Path, port: int) -> None:
    db_path = tmp_dir / "e2e.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"
    keyring = base64.b64encode(
        json.dumps(
            {
                "active_key_version": 1,
                "keys": {"1": base64.b64encode(bytes(range(32))).decode("ascii")},
            }
        ).encode("utf-8")
    ).decode("ascii")

    os.environ["MULTICLAW_APP__DEBUG"] = "true"
    os.environ["MULTICLAW_BREVO__MOCK"] = "true"
    os.environ["MULTICLAW_RESEND__MOCK"] = "true"
    os.environ["MULTICLAW_APP__ALLOWED_ORIGINS"] = json.dumps(
        [f"http://127.0.0.1:{port}", f"http://localhost:{port}"]
    )
    os.environ["MULTICLAW_DATABASE__DRIVER"] = "sqlite"
    os.environ["MULTICLAW_DATABASE__PATH"] = str(db_path)
    os.environ["MULTICLAW_DATABASE__URL"] = db_url
    os.environ["MULTICLAW_WORKSPACE__ROOT"] = str(tmp_dir / "workspaces")
    os.environ["MULTICLAW_GOVERNANCE__SANDBOX__MODE"] = "host_unsafe_dev_only"
    os.environ["MULTICLAW_GOVERNANCE__SANDBOX__UNSAFE_FALLBACK_REQUIRES_DEBUG"] = "true"
    os.environ["MULTICLAW_MCP__ENABLED"] = "false"
    os.environ["MULTICLAW_SKILL__ENABLED"] = "false"
    os.environ["MULTICLAW_AUTH_JWT_SIGNING_KEY"] = "e2e-jwt-signing-key-material-1234567890"
    os.environ["MULTICLAW_SECRETS_KEYRING_B64"] = keyring
    os.environ["MULTICLAW_LLM__DEFAULT_PROVIDER"] = "openai"
    os.environ["MULTICLAW_LLM__DEFAULT_MODEL"] = "gpt-4o-mini"
    os.environ["MULTICLAW_LLM__FALLBACK_MODELS"] = '["claude-3-5-sonnet"]'
    os.environ["MULTICLAW_LLM__MODEL_PROVIDERS"] = (
        '{"gpt-4o-mini":"openai","claude-3-5-sonnet":"anthropic"}'
    )
    os.environ["MULTICLAW_LLM__CAPABILITY_TAGS"] = (
        '{"gpt-4o-mini":["text","tools"],"claude-3-5-sonnet":["text","reasoning"]}'
    )
    os.environ["MULTICLAW_LLM__PROVIDERS__OPENAI__API_KEY"] = "e2e-openai-key"
    os.environ["MULTICLAW_LLM__PROVIDERS__ANTHROPIC__API_KEY"] = "e2e-anthropic-key"
    os.environ["MULTICLAW_SECRETS__ALLOW_PLATFORM_FALLBACK"] = "true"

    from alembic import command
    from multiclaw.cli import alembic_config

    command.upgrade(alembic_config(database_url=db_url), "head")


def _install_fake_llm_router() -> None:
    from multiclaw.llm.providers import LLMResponse, ToolCall
    from multiclaw.llm.router import ModelRouter

    async def fake_stream_completion(self, model, messages, tools=None, **kwargs):
        del self, messages, tools, kwargs
        yield {"type": "token", "content": f"E2E reply using model={model}"}
        yield {
            "type": "usage",
            "usage": {"input_tokens": 12, "output_tokens": 8, "total_tokens": 20},
        }

    async def fake_completion(self, model, messages, tools=None, **kwargs):
        del self, model, kwargs
        tool_names = {
            t.get("function", {}).get("name")
            for t in (tools or [])
            if isinstance(t, dict)
        }
        user_text = ""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                user_text = str(msg.get("content") or "")
                break

        if "submit_plan" in tool_names:
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="call_plan_1",
                        name="submit_plan",
                        arguments={
                            "objective": user_text or "Run E2E plan",
                            "constraints": [],
                            "generation_reason": "E2E requested planning mode",
                            "steps": [
                                {
                                    "logical_step_key": "step_1",
                                    "title": "Execute E2E verification step",
                                    "description": "Perform deterministic E2E plan verification.",
                                    "expected_outcome": "Plan completes cleanly.",
                                    "depends_on": [],
                                    "max_attempts": 1,
                                }
                            ],
                        },
                    )
                ],
                usage={"input_tokens": 10, "output_tokens": 10, "total_tokens": 20},
            )

        if "complete_plan_step" in tool_names:
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="call_step_done",
                        name="complete_plan_step",
                        arguments={
                            "status": "succeeded",
                            "summary": "E2E plan step succeeded.",
                            "evidence": ["e2e-check"],
                        },
                    )
                ],
                usage={"input_tokens": 8, "output_tokens": 6, "total_tokens": 14},
            )

        return LLMResponse(
            content="All E2E plan steps completed.",
            tool_calls=[],
            usage={"input_tokens": 6, "output_tokens": 6, "total_tokens": 12},
        )

    ModelRouter.stream_completion = fake_stream_completion  # type: ignore[method-assign]
    ModelRouter.completion = fake_completion  # type: ignore[method-assign]


def main() -> None:
    port = int(os.environ.get("E2E_PORT", "15899"))
    with tempfile.TemporaryDirectory(prefix="multiclaw-e2e-") as raw_tmp:
        _setup_environment(Path(raw_tmp), port)
        _install_fake_llm_router()

        import uvicorn
        from multiclaw import server

        original_lifespan = server.app.router.lifespan_context

        @asynccontextmanager
        async def e2e_lifespan(app):
            async with original_lifespan(app):
                app.state.auth_forced_code = "123456"
                yield

        server.app.router.lifespan_context = e2e_lifespan
        uvicorn.run(server.app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
