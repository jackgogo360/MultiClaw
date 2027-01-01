from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
import fnmatch
import os
from pathlib import Path
import shutil
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

from multiclaw.computer.artifacts import ComputerArtifactStore
from multiclaw.computer.models import (
    ComputerPolicyError,
    ComputerRuntimeUnavailableError,
    SavedArtifact,
    redact_computer_text,
    wrap_untrusted_content,
)
from multiclaw.tools.network_policy import NetworkPolicy, NetworkPolicyError

DEFAULT_BLOCKED_DOMAINS: tuple[str, ...] = ("169.254.169.254", "localhost", "*.local")


def _normalize_host(host: str) -> str:
    return host.strip().lower().rstrip(".")


def match_domain_pattern(host: str, pattern: str) -> bool:
    normalized_host = _normalize_host(host)
    normalized_pattern = _normalize_host(pattern)
    if not normalized_host or not normalized_pattern:
        return False
    if normalized_pattern.startswith("*."):
        suffix = normalized_pattern[2:]
        return normalized_host == suffix or normalized_host.endswith(f".{suffix}")
    return normalized_host == normalized_pattern or fnmatch.fnmatchcase(
        normalized_host, normalized_pattern
    )


class BrowserUrlPolicy:
    """Enforce NetworkPolicy SSRF protection plus domain block/allow lists for HTTP and WebSocket."""

    def __init__(
        self,
        *,
        allowed_domains: Sequence[str] = (),
        blocked_domains: Sequence[str] = DEFAULT_BLOCKED_DOMAINS,
        allow_private_networks: bool = False,
    ) -> None:
        self.allowed_domains = tuple(_normalize_host(d) for d in allowed_domains if d.strip())
        self.blocked_domains = tuple(_normalize_host(d) for d in blocked_domains if d.strip())
        self.allow_private_networks = bool(allow_private_networks)
        self._network_policy = NetworkPolicy(allow_private_networks=self.allow_private_networks)

    def _check_domain_rules(self, host: str) -> None:
        for pattern in self.blocked_domains:
            if match_domain_pattern(host, pattern):
                raise ComputerPolicyError(f"domain {host!r} is blocked by browser policy")
        if self.allowed_domains and not any(
            match_domain_pattern(host, pattern) for pattern in self.allowed_domains
        ):
            raise ComputerPolicyError(f"domain {host!r} is not in allowed_domains")

    def validate_http_url(self, raw_url: str) -> str:
        text = (raw_url or "").strip()
        if not text:
            raise ComputerPolicyError("URL is required")
        if text.lower().startswith(("file:", "ftp:", "javascript:", "data:", "vbscript:", "blob:")):
            raise ComputerPolicyError(f"blocked URL scheme in {text.split(':', 1)[0]!r}")
        try:
            normalized = self._network_policy.validate_url(text)
        except NetworkPolicyError as exc:
            raise ComputerPolicyError(str(exc)) from exc
        parsed = urlsplit(normalized)
        host = parsed.hostname or ""
        self._check_domain_rules(host)
        return normalized

    def validate_subrequest_url(self, raw_url: str) -> str:
        lower = (raw_url or "").strip().lower()
        # Allow benign synthetic URLs used internally by Chromium documents.
        if lower in {"about:blank"} or lower.startswith("data:image/"):
            return raw_url
        return self.validate_http_url(raw_url)

    def validate_ws_url(self, raw_url: str) -> str:
        text = (raw_url or "").strip()
        parsed = urlsplit(text)
        scheme = parsed.scheme.lower()
        if scheme not in {"ws", "wss"}:
            raise ComputerPolicyError("unsupported WebSocket URL scheme")
        mapped_scheme = "https" if scheme == "wss" else "http"
        mapped_url = urlunsplit((mapped_scheme, parsed.netloc, parsed.path, parsed.query, ""))
        self.validate_http_url(mapped_url)
        return text


@dataclass(frozen=True, slots=True)
class BrowserElementInfo:
    ref: str
    role: str
    name: str
    selector: str
    value: str = ""
    href: str = ""
    masked: bool = False


@dataclass(frozen=True, slots=True)
class BrowserDriverSnapshot:
    url: str
    title: str
    text: str
    elements: tuple[BrowserElementInfo, ...]
    screenshot_png: bytes
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class BrowserObservation:
    url: str
    title: str
    snapshot_text: str
    elements: tuple[BrowserElementInfo, ...]
    artifact: SavedArtifact
    action: str

    def format_tool_output(self, *, secrets: Sequence[str] = ()) -> str:
        header = (
            f"Browser action={self.action} url={self.url} title={self.title!r} "
            f"screenshot={self.artifact.rel_path} ({self.artifact.width}x{self.artifact.height})"
        )
        lines = [header]
        if self.elements:
            elem_lines = []
            for item in self.elements[:50]:
                desc = f"[{item.ref}] {item.role}"
                if item.name:
                    desc += f" {item.name!r}"
                if item.masked:
                    desc += " [MASKED]"
                elif item.value:
                    desc += f" value={item.value!r}"
                if item.href:
                    desc += f" -> {item.href}"
                elem_lines.append(desc)
            lines.append("Interactive elements:\n" + "\n".join(elem_lines))
        body = redact_computer_text(self.snapshot_text[:8000], secrets=secrets)
        lines.append(wrap_untrusted_content(body, tag="UNTRUSTED_PAGE_CONTENT"))
        return redact_computer_text("\n".join(lines), secrets=secrets)


class BrowserDriverProtocol(Protocol):
    async def start(
        self,
        *,
        viewport_width: int,
        viewport_height: int,
        url_policy: BrowserUrlPolicy,
        executable_path: str | None = None,
        allow_downloads: bool = True,
        on_download: Callable[[str, bytes], Awaitable[None]] | None = None,
    ) -> None: ...

    async def goto(self, url: str) -> BrowserDriverSnapshot: ...

    async def snapshot(self) -> BrowserDriverSnapshot: ...

    async def click(
        self,
        *,
        element_ref: str | None = None,
        selector: str | None = None,
        button: str = "left",
    ) -> BrowserDriverSnapshot: ...

    async def type_text(
        self,
        *,
        element_ref: str | None = None,
        selector: str | None = None,
        text: str,
        submit: bool = False,
        secret_mask: bool = False,
    ) -> BrowserDriverSnapshot: ...

    async def scroll(self, *, direction: str = "down", amount: int = 500) -> BrowserDriverSnapshot: ...

    async def wait(
        self,
        *,
        timeout_ms: int = 1000,
        selector: str | None = None,
    ) -> BrowserDriverSnapshot: ...

    async def close(self) -> None: ...


_DOM_EXTRACT_JS = """() => {
  const candidates = Array.from(document.querySelectorAll(
    'a[href], button, input, textarea, select, [role="button"], [role="link"], [role="textbox"], [role="checkbox"], [role="tab"]'
  ));
  const elements = [];
  let idx = 1;
  for (const el of candidates) {
    if (elements.length >= 80) break;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 && rect.height <= 0 && el.tagName.toLowerCase() !== 'input') continue;
    const ref = 'e' + idx++;
    el.setAttribute('data-mc-ref', ref);
    const tag = el.tagName.toLowerCase();
    const inputType = (el.getAttribute('type') || '').toLowerCase();
    const isPassword = inputType === 'password' || el.getAttribute('data-mc-masked') === '1';
    const role = el.getAttribute('role') || (tag === 'a' ? 'link' : (tag === 'input' ? (inputType || 'textbox') : tag));
    const name = (
      el.getAttribute('aria-label') ||
      el.getAttribute('placeholder') ||
      el.innerText ||
      el.getAttribute('name') ||
      ''
    ).trim().slice(0, 120);
    let value = '';
    if (!isPassword && ('value' in el) && typeof el.value === 'string') {
      value = el.value.slice(0, 80);
    }
    const href = tag === 'a' ? (el.getAttribute('href') || '').slice(0, 200) : '';
    elements.push({
      ref,
      role,
      name,
      selector: `[data-mc-ref="${ref}"]`,
      value,
      href,
      masked: isPassword,
    });
  }
  const text = (document.body ? document.body.innerText : '') || '';
  return {
    title: document.title || '',
    url: window.location.href || '',
    text: text.slice(0, 12000),
    elements,
  };
}"""

_MASK_INPUTS_JS = """() => {
  const masked = [];
  for (const el of document.querySelectorAll('input[type="password"], input[data-mc-masked="1"], textarea[data-mc-masked="1"]')) {
    const prevType = el.getAttribute('type');
    const prevValue = el.value || '';
    masked.push({ el, prevType, prevValue });
    if (prevValue) {
      el.value = '*'.repeat(Math.min(prevValue.length, 12));
    }
  }
  return masked.length;
}"""


class PlaywrightBrowserDriver:
    """Stateful headless Playwright browser driver with strict route & WebSocket filtering."""

    def __init__(self) -> None:
        self._pw_cm: Any = None
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._viewport_width = 1280
        self._viewport_height = 800
        self._url_policy: BrowserUrlPolicy | None = None
        self._on_download: Callable[[str, bytes], Awaitable[None]] | None = None
        self._elements_by_ref: dict[str, BrowserElementInfo] = {}

    @staticmethod
    def _resolve_browser_executable(configured: str | None) -> str | None:
        if configured:
            if not Path(configured).exists():
                raise ComputerRuntimeUnavailableError(
                    f"configured browser_executable_path not found: {configured}"
                )
            return configured
        for candidate in (
            os.environ.get("MULTICLAW_BROWSER_EXECUTABLE"),
            "/usr/bin/google-chrome",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            shutil.which("google-chrome"),
            shutil.which("chromium"),
        ):
            if candidate and Path(candidate).exists():
                return candidate
        return None

    async def start(
        self,
        *,
        viewport_width: int,
        viewport_height: int,
        url_policy: BrowserUrlPolicy,
        executable_path: str | None = None,
        allow_downloads: bool = True,
        on_download: Callable[[str, bytes], Awaitable[None]] | None = None,
    ) -> None:
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise ComputerRuntimeUnavailableError(
                "playwright package is not installed; browser mode unavailable"
            ) from exc

        self._viewport_width = viewport_width
        self._viewport_height = viewport_height
        self._url_policy = url_policy
        self._on_download = on_download

        self._pw_cm = async_playwright()
        self._pw = await self._pw_cm.start()
        launch_kwargs: dict[str, Any] = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-dev-shm-usage"],
        }
        resolved_exe = self._resolve_browser_executable(executable_path)
        if resolved_exe:
            launch_kwargs["executable_path"] = resolved_exe
        self._browser = await self._pw.chromium.launch(**launch_kwargs)
        self._context = await self._browser.new_context(
            viewport={"width": viewport_width, "height": viewport_height},
            accept_downloads=allow_downloads,
        )

        async def _route_http(route: Any) -> None:
            try:
                url_policy.validate_subrequest_url(route.request.url)
            except ComputerPolicyError:
                await route.abort("blockedbyclient")
                return
            await route.continue_()

        await self._context.route("**/*", _route_http)

        if hasattr(self._context, "route_web_socket"):
            async def _route_ws(ws: Any) -> None:
                try:
                    url_policy.validate_ws_url(ws.url)
                except ComputerPolicyError:
                    await ws.close()
                    return
                server = ws.connect_to_server()
                ws.on_message(lambda msg: server.send(msg))
                server.on_message(lambda msg: ws.send(msg))

            await self._context.route_web_socket("**/*", _route_ws)

        self._page = await self._context.new_page()
        if allow_downloads and on_download is not None:
            async def _handle_download(download: Any) -> None:
                temp_path = await download.path()
                if temp_path:
                    data = Path(temp_path).read_bytes()
                    await on_download(download.suggested_filename or "download.bin", data)

            self._page.on("download", lambda dl: asyncio.create_task(_handle_download(dl)))

    async def _capture_snapshot(self) -> BrowserDriverSnapshot:
        assert self._page is not None
        # Mask values inside password/secret fields during screenshot capture while restoring safely.
        raw_dom = await self._page.evaluate(_DOM_EXTRACT_JS)
        saved_values: list[tuple[str, str]] = await self._page.evaluate(
            """() => {
              const out = [];
              for (const el of document.querySelectorAll('input[type="password"], input[data-mc-masked="1"], textarea[data-mc-masked="1"]')) {
                const ref = el.getAttribute('data-mc-ref') || '';
                if (ref && el.value) {
                  out.push([ref, el.value]);
                  el.value = '*'.repeat(Math.min(el.value.length, 12));
                }
              }
              return out;
            }"""
        )
        try:
            png_bytes = await self._page.screenshot(type="png", full_page=False)
        finally:
            if saved_values:
                await self._page.evaluate(
                    """(pairs) => {
                      for (const [ref, val] of pairs) {
                        const el = document.querySelector(`[data-mc-ref="${ref}"]`);
                        if (el) el.value = val;
                      }
                    }""",
                    saved_values,
                )

        elements = tuple(
            BrowserElementInfo(
                ref=str(item["ref"]),
                role=str(item.get("role") or "element"),
                name=str(item.get("name") or ""),
                selector=str(item.get("selector") or f'[data-mc-ref="{item["ref"]}"]'),
                value="" if item.get("masked") else str(item.get("value") or ""),
                href=str(item.get("href") or ""),
                masked=bool(item.get("masked")),
            )
            for item in raw_dom.get("elements", [])
        )
        self._elements_by_ref = {el.ref: el for el in elements}
        return BrowserDriverSnapshot(
            url=str(raw_dom.get("url") or self._page.url or ""),
            title=str(raw_dom.get("title") or ""),
            text=str(raw_dom.get("text") or ""),
            elements=elements,
            screenshot_png=png_bytes,
            width=self._viewport_width,
            height=self._viewport_height,
        )

    def _resolve_selector(self, *, element_ref: str | None, selector: str | None) -> str:
        if element_ref:
            info = self._elements_by_ref.get(element_ref)
            if info is not None:
                return info.selector
            return f'[data-mc-ref="{element_ref}"]'
        if selector:
            return selector
        raise ComputerPolicyError("either element_ref or selector is required")

    async def goto(self, url: str) -> BrowserDriverSnapshot:
        assert self._page is not None and self._url_policy is not None
        validated = self._url_policy.validate_http_url(url)
        await self._page.goto(validated, wait_until="domcontentloaded", timeout=30000)
        final_url = self._page.url or validated
        self._url_policy.validate_subrequest_url(final_url)
        return await self._capture_snapshot()

    async def snapshot(self) -> BrowserDriverSnapshot:
        assert self._page is not None
        return await self._capture_snapshot()

    async def click(
        self,
        *,
        element_ref: str | None = None,
        selector: str | None = None,
        button: str = "left",
    ) -> BrowserDriverSnapshot:
        assert self._page is not None
        target = self._resolve_selector(element_ref=element_ref, selector=selector)
        btn = button if button in {"left", "right", "middle"} else "left"
        await self._page.locator(target).first.click(button=btn, timeout=10000)
        await self._page.wait_for_timeout(150)
        if self._url_policy is not None and self._page.url:
            self._url_policy.validate_subrequest_url(self._page.url)
        return await self._capture_snapshot()

    async def type_text(
        self,
        *,
        element_ref: str | None = None,
        selector: str | None = None,
        text: str,
        submit: bool = False,
        secret_mask: bool = False,
    ) -> BrowserDriverSnapshot:
        assert self._page is not None
        target = self._resolve_selector(element_ref=element_ref, selector=selector)
        loc = self._page.locator(target).first
        if secret_mask:
            await loc.evaluate("el => el.setAttribute('data-mc-masked', '1')")
        await loc.fill(text, timeout=10000)
        if submit:
            await loc.press("Enter")
            await self._page.wait_for_timeout(200)
        if self._url_policy is not None and self._page.url:
            self._url_policy.validate_subrequest_url(self._page.url)
        return await self._capture_snapshot()

    async def scroll(self, *, direction: str = "down", amount: int = 500) -> BrowserDriverSnapshot:
        assert self._page is not None
        delta = max(50, min(4000, int(amount)))
        if direction == "up":
            dx, dy = 0, -delta
        elif direction == "left":
            dx, dy = -delta, 0
        elif direction == "right":
            dx, dy = delta, 0
        else:
            dx, dy = 0, delta
        await self._page.mouse.wheel(dx, dy)
        await self._page.wait_for_timeout(100)
        return await self._capture_snapshot()

    async def wait(
        self,
        *,
        timeout_ms: int = 1000,
        selector: str | None = None,
    ) -> BrowserDriverSnapshot:
        assert self._page is not None
        capped = max(50, min(15000, int(timeout_ms)))
        if selector:
            await self._page.locator(selector).first.wait_for(state="visible", timeout=capped)
        else:
            await self._page.wait_for_timeout(capped)
        return await self._capture_snapshot()

    async def close(self) -> None:
        try:
            if self._context is not None:
                await self._context.close()
        finally:
            self._context = None
            try:
                if self._browser is not None:
                    await self._browser.close()
            finally:
                self._browser = None
                if self._pw_cm is not None:
                    await self._pw_cm.__aexit__(None, None, None)
                    self._pw_cm = None
                    self._pw = None
                self._page = None


class BrowserRuntime:
    """Managed stateful browser session scoped to one tenant/workspace/session."""

    def __init__(
        self,
        *,
        artifacts: ComputerArtifactStore,
        url_policy: BrowserUrlPolicy,
        driver: BrowserDriverProtocol | None = None,
        viewport_width: int = 1280,
        viewport_height: int = 800,
        executable_path: str | None = None,
        allow_downloads: bool = True,
    ) -> None:
        self.artifacts = artifacts
        self.url_policy = url_policy
        self.driver: BrowserDriverProtocol = driver or PlaywrightBrowserDriver()
        self.viewport_width = viewport_width
        self.viewport_height = viewport_height
        self.executable_path = executable_path
        self.allow_downloads = allow_downloads
        self._started = False
        self._closed = False
        self._lock = asyncio.Lock()
        self.last_url = ""
        self.last_title = ""
        self.last_artifact: SavedArtifact | None = None
        self.last_downloads: list[SavedArtifact] = []

    async def _ensure_started(self) -> None:
        if self._closed:
            raise ComputerPolicyError("browser session has been stopped")
        if self._started:
            return

        async def _on_download(filename: str, payload: bytes) -> None:
            saved = self.artifacts.save_download(filename, payload)
            self.last_downloads.append(saved)

        await self.driver.start(
            viewport_width=self.viewport_width,
            viewport_height=self.viewport_height,
            url_policy=self.url_policy,
            executable_path=self.executable_path,
            allow_downloads=self.allow_downloads,
            on_download=_on_download,
        )
        self._started = True

    def _record_observation(
        self,
        snap: BrowserDriverSnapshot,
        *,
        action: str,
    ) -> BrowserObservation:
        if snap.url:
            self.url_policy.validate_subrequest_url(snap.url)
        artifact = self.artifacts.save_screenshot(
            snap.screenshot_png,
            width=snap.width,
            height=snap.height,
        )
        self.last_url = snap.url
        self.last_title = snap.title
        self.last_artifact = artifact
        return BrowserObservation(
            url=snap.url,
            title=snap.title,
            snapshot_text=snap.text,
            elements=snap.elements,
            artifact=artifact,
            action=action,
        )

    async def open(self, url: str) -> BrowserObservation:
        validated = self.url_policy.validate_http_url(url)
        async with self._lock:
            await self._ensure_started()
            snap = await self.driver.goto(validated)
            return self._record_observation(snap, action="browser_open")

    async def snapshot(self) -> BrowserObservation:
        async with self._lock:
            await self._ensure_started()
            snap = await self.driver.snapshot()
            return self._record_observation(snap, action="browser_snapshot")

    async def click(
        self,
        *,
        element_ref: str | None = None,
        selector: str | None = None,
        button: str = "left",
    ) -> BrowserObservation:
        async with self._lock:
            await self._ensure_started()
            snap = await self.driver.click(
                element_ref=element_ref,
                selector=selector,
                button=button,
            )
            return self._record_observation(snap, action="browser_click")

    async def type_text(
        self,
        *,
        element_ref: str | None = None,
        selector: str | None = None,
        text: str,
        submit: bool = False,
        secret_mask: bool = False,
    ) -> BrowserObservation:
        async with self._lock:
            await self._ensure_started()
            snap = await self.driver.type_text(
                element_ref=element_ref,
                selector=selector,
                text=text,
                submit=submit,
                secret_mask=secret_mask,
            )
            return self._record_observation(snap, action="browser_type")

    async def scroll(self, *, direction: str = "down", amount: int = 500) -> BrowserObservation:
        async with self._lock:
            await self._ensure_started()
            snap = await self.driver.scroll(direction=direction, amount=amount)
            return self._record_observation(snap, action="browser_scroll")

    async def wait(
        self,
        *,
        timeout_ms: int = 1000,
        selector: str | None = None,
    ) -> BrowserObservation:
        async with self._lock:
            await self._ensure_started()
            snap = await self.driver.wait(timeout_ms=timeout_ms, selector=selector)
            return self._record_observation(snap, action="browser_wait")

    async def close(self) -> None:
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._started:
                try:
                    await self.driver.close()
                finally:
                    self._started = False


__all__ = [
    "BrowserDriverProtocol",
    "BrowserDriverSnapshot",
    "BrowserElementInfo",
    "BrowserObservation",
    "BrowserRuntime",
    "BrowserUrlPolicy",
    "DEFAULT_BLOCKED_DOMAINS",
    "PlaywrightBrowserDriver",
    "match_domain_pattern",
]
