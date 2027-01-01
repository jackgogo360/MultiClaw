#!/usr/bin/env python3
"""Minimal non-privileged Xvfb/fluxbox/xdotool/scrot JSON-over-stdio daemon."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

APP_ALLOWLIST: dict[str, list[str]] = {
    "chromium": ["chromium", "--no-sandbox", "--disable-dev-shm-usage", "about:blank"],
    "firefox": ["firefox", "about:blank"],
    "libreoffice": ["libreoffice", "--norestore"],
    "mousepad": ["mousepad"],
    "xfe": ["xfe"],
}


def _env_with_display() -> dict[str, str]:
    env = dict(os.environ)
    env["DISPLAY"] = ":99"
    return env


def _active_window_title(env: dict[str, str]) -> str:
    try:
        out = subprocess.check_output(
            ["xdotool", "getactivewindow", "getwindowname"],
            env=env,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        )
        return out.decode("utf-8", "replace").strip()
    except Exception:
        return ""


def _capture_screenshot(env: dict[str, str], width: int, height: int) -> dict[str, object]:
    with tempfile.NamedTemporaryFile(dir="/tmp", prefix="shot-", suffix=".png") as tmp:
        subprocess.run(
            ["scrot", "-o", tmp.name],
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5.0,
        )
        data = Path(tmp.name).read_bytes()
    return {
        "ok": True,
        "width": width,
        "height": height,
        "window_title": _active_window_title(env),
        "screenshot_b64": base64.b64encode(data).decode("ascii"),
    }


def _run_action(cmd: dict[str, object], env: dict[str, str]) -> None:
    action = str(cmd.get("action") or "")
    if action in {"left_click", "double_click", "right_click", "move"}:
        x = int(cmd["x"])  # type: ignore[arg-type]
        y = int(cmd["y"])  # type: ignore[arg-type]
        subprocess.run(["xdotool", "mousemove", "--sync", str(x), str(y)], env=env, check=True, timeout=5.0)
        if action == "left_click":
            subprocess.run(["xdotool", "click", "1"], env=env, check=True, timeout=5.0)
        elif action == "right_click":
            subprocess.run(["xdotool", "click", "3"], env=env, check=True, timeout=5.0)
        elif action == "double_click":
            subprocess.run(["xdotool", "click", "--repeat", "2", "--delay", "60", "1"], env=env, check=True, timeout=5.0)
    elif action == "drag":
        sx, sy = int(cmd["x"]), int(cmd["y"])  # type: ignore[arg-type]
        ex, ey = int(cmd["end_x"]), int(cmd["end_y"])  # type: ignore[arg-type]
        subprocess.run(
            [
                "xdotool",
                "mousemove", "--sync", str(sx), str(sy),
                "mousedown", "1",
                "mousemove", "--sync", str(ex), str(ey),
                "mouseup", "1",
            ],
            env=env,
            check=True,
            timeout=8.0,
        )
    elif action == "type":
        text = str(cmd.get("text") or "")
        subprocess.run(["xdotool", "type", "--clearmodifiers", "--delay", "12", "--", text], env=env, check=True, timeout=15.0)
    elif action == "key":
        key = str(cmd.get("key") or "")
        subprocess.run(["xdotool", "key", "--clearmodifiers", key], env=env, check=True, timeout=5.0)
    elif action == "scroll":
        direction = str(cmd.get("direction") or "down")
        amount = max(1, min(20, int(cmd.get("amount") or 3)))  # type: ignore[arg-type]
        if "x" in cmd and "y" in cmd:
            subprocess.run(["xdotool", "mousemove", "--sync", str(int(cmd["x"])), str(int(cmd["y"]))], env=env, check=True, timeout=5.0)  # type: ignore[arg-type]
        button = {"up": "4", "down": "5", "left": "6", "right": "7"}.get(direction, "5")
        subprocess.run(["xdotool", "click", "--repeat", str(amount), button], env=env, check=True, timeout=5.0)
    elif action == "open_app":
        app = str(cmd.get("app") or "")
        argv = APP_ALLOWLIST.get(app)
        if argv is None:
            raise ValueError(f"unsupported app: {app}")
        subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.8)
    else:
        raise ValueError(f"unsupported action: {action}")
    time.sleep(0.15)


def main() -> int:
    width = int(os.environ.get("MULTICLAW_DISPLAY_WIDTH", "1280"))
    height = int(os.environ.get("MULTICLAW_DISPLAY_HEIGHT", "800"))
    os.makedirs("/tmp/xdg", exist_ok=True)
    env = _env_with_display()
    xvfb = subprocess.Popen(
        ["Xvfb", ":99", "-screen", "0", f"{width}x{height}x24", "-nolisten", "tcp"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(0.4)
    wm = subprocess.Popen(["fluxbox"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.3)
    print(json.dumps({"ok": True, "width": width, "height": height}), flush=True)
    try:
        for line in sys.stdin:
            raw = line.strip()
            if not raw:
                continue
            cmd = json.loads(raw)
            op = cmd.get("op")
            if op == "quit":
                break
            try:
                if op == "action":
                    _run_action(cmd, env)
                resp = _capture_screenshot(env, width, height)
            except Exception as exc:
                resp = {"ok": False, "error": str(exc)}
            print(json.dumps(resp, separators=(",", ":")), flush=True)
    finally:
        wm.terminate()
        xvfb.terminate()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
