"""Tests for WebSearchTool."""
import pytest
from multiclaw.tools.web_search import WebSearchParams, WebSearchToolBuilder


class TestWebSearchTool:
    @pytest.mark.asyncio
    async def test_web_search_rejects_empty_query(self):
        builder = WebSearchToolBuilder()
        result = await builder.build(
            builder.validate({"query": ""})
        ).execute()
        assert result.status == "error"
        assert "empty" in result.content.lower()

    @pytest.mark.asyncio
    async def test_web_search_returns_error_for_unknown_engine(self):
        # Unknown fallbacks keep the test hermetic (no network, deterministic).
        builder = WebSearchToolBuilder(fallback_engines=["also-unknown"])
        result = await builder.build(
            builder.validate({"query": "test", "engine": "nonexistent"})
        ).execute()
        assert result.status == "error"

    @pytest.mark.asyncio
    async def test_web_search_default_engine_is_duckduckgo(self):
        builder = WebSearchToolBuilder()
        assert builder.engine == "duckduckgo"

    @pytest.mark.asyncio
    async def test_web_search_accepts_all_known_engines(self):
        for engine in ["duckduckgo", "bing", "baidu"]:
            builder = WebSearchToolBuilder(engine=engine)
            assert builder.engine == engine

    @pytest.mark.asyncio
    async def test_web_search_falls_back_when_valid_primary_engine_fails(self, monkeypatch):
        builder = WebSearchToolBuilder(engine="duckduckgo", fallback_engines=["bing"])
        invocation = builder.build(builder.validate({"query": "test"}))

        class FailingPrimary:
            def search(self, query: str, max_results: int = 5) -> dict:
                del query, max_results
                return {"engine": "duckduckgo", "results": [], "error": "rate limited"}

        class WorkingFallback:
            def search(self, query: str, max_results: int = 5) -> dict:
                del max_results
                return {
                    "engine": "bing",
                    "results": [
                        {
                            "position": 1,
                            "title": f"Result for {query}",
                            "url": "https://example.com",
                            "snippet": "Example snippet",
                        }
                    ],
                }

        monkeypatch.setattr(
            invocation,
            "_get_engine",
            lambda name: FailingPrimary() if name == "duckduckgo" else WorkingFallback(),
        )
        result = await invocation.execute()
        assert result.status == "success"
        assert result.data["engine"] == "bing"
