"""Section 7: trusted input through xdotool on the browser's display."""
from __future__ import annotations

import asyncio
import re
import subprocess

from .errors import Problem

KEY_RE = re.compile(r"^[A-Za-z0-9_]+(\+[A-Za-z0-9_]+)*$")
BUTTONS = {"left": "1", "middle": "2", "right": "3"}
# Screen points (as fractions) tried during calibration; two must land on the page.
CANDIDATES = ((0.25, 0.35), (0.75, 0.80), (0.50, 0.55), (0.30, 0.75), (0.70, 0.40))


def _has_target(env: dict) -> bool:
    return "screenX" in env or "selector" in env or "x" in env


class Input:
    def __init__(self, browser):
        self.b = browser
        self.lock = asyncio.Lock()  # input is serialised per browser
        self.calib = {}  # windowId -> (ox, oy, sx, sy)
        self.active_tab = None

    def reset(self):
        self.calib.clear()
        self.active_tab = None

    async def xdo(self, *args) -> str:
        proc = await asyncio.create_subprocess_exec(
            "xdotool", *args, env=self.b.x_env(),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, err = await proc.communicate()
        if proc.returncode != 0:
            raise Problem("input_failed", err.decode(errors="replace").strip() or "xdotool failed")
        return out.decode(errors="replace")

    async def handle(self, env: dict) -> dict:
        action = env["type"][len("input."):]
        fn = getattr(self, f"do_{action}", None)
        if fn is None:
            raise Problem("unknown_type", env["type"])
        if not self.b.display:
            raise Problem("browser_not_ready", "the browser has no display yet")
        async with self.lock:
            result = await fn(env)
        return {"type": f"{env['type']}.result", **(result or {})}

    # ---- coordinates ----------------------------------------------------------

    async def _activate(self, tab_id: int):
        reply = await self.b.agent({"type": "ext.call", "api": "tabs.update", "args": [tab_id, {"active": True}]})
        window = (reply.get("result") or {}).get("windowId")
        if window is not None:
            await self.b.agent({"type": "ext.call", "api": "windows.update", "args": [window, {"focused": True}]})
        if self.active_tab != tab_id:
            self.active_tab = tab_id
            await asyncio.sleep(0.2)  # let the newly shown tab paint
        return window

    async def _calibrate(self, tab_id: int):
        """Find screen = offset + scale * client by moving the pointer to known
        screen points and reading clientX/Y of the resulting trusted events."""
        width, height = self.b.screen
        points = []
        for fx, fy in CANDIDATES:
            sx, sy = int(width * fx), int(height * fy)
            probe = asyncio.create_task(self.b.agent(
                {"type": "page.pointer_probe", "tabId": tab_id, "frameId": 0, "settleMs": 150, "timeoutMs": 2500}, 6))
            await asyncio.sleep(0.15)  # let the probe arm its listener
            await self.xdo("mousemove", str(sx + 9), str(sy + 7))
            await asyncio.sleep(0.03)
            await self.xdo("mousemove", str(sx), str(sy))
            try:
                reply = await probe
            except Problem:
                continue  # that point was over an iframe or browser chrome
            points.append((sx, sy, reply["clientX"], reply["clientY"]))
            if len(points) == 2:
                break
        if len(points) < 2:
            raise Problem("calibration_failed",
                          "no trusted pointer events reached the page (privileged page, or the page is covered by frames)")
        (s1x, s1y, c1x, c1y), (s2x, s2y, c2x, c2y) = points
        if abs(c2x - c1x) < 1 or abs(c2y - c1y) < 1:
            raise Problem("calibration_failed", "pointer probes did not differ")
        scale_x = (s2x - s1x) / (c2x - c1x)
        scale_y = (s2y - s1y) / (c2y - c1y)
        if not (0.2 < scale_x < 5 and 0.2 < scale_y < 5):
            raise Problem("calibration_failed", "implausible scale")
        return (s1x - scale_x * c1x, s1y - scale_y * c1y, scale_x, scale_y)

    async def _point(self, env: dict):
        """Resolve a target to screen coordinates."""
        width, height = self.b.screen
        if "screenX" in env:
            try:
                x, y = int(env["screenX"]), int(env["screenY"])
            except (KeyError, TypeError, ValueError):
                raise Problem("bad_request", "screenX and screenY must be numbers") from None
        else:
            tab_id = env.get("tabId")
            if not isinstance(tab_id, int):
                raise Problem("bad_request", "tabId required for selector or x/y targets")
            window = await self._activate(tab_id)
            if "selector" in env:
                rect = await self.b.agent({
                    "type": "page.rect", "tabId": tab_id, "frameId": env.get("frameId", 0),
                    "selector": env["selector"], "scrollIntoView": True,
                    "timeoutMs": env.get("timeoutMs", 10000)}, 15)
                cx = rect["x"] + env["offsetX"] if isinstance(env.get("offsetX"), (int, float)) else rect["cx"]
                cy = rect["y"] + env["offsetY"] if isinstance(env.get("offsetY"), (int, float)) else rect["cy"]
            elif isinstance(env.get("x"), (int, float)) and isinstance(env.get("y"), (int, float)):
                cx, cy = env["x"], env["y"]
            else:
                raise Problem("bad_request", "target needs selector, x/y or screenX/screenY")
            if env.get("recalibrate") or window not in self.calib:
                self.calib[window] = await self._calibrate(tab_id)
            ox, oy, sx, sy = self.calib[window]
            x, y = round(ox + sx * cx), round(oy + sy * cy)
        return max(0, min(width - 1, x)), max(0, min(height - 1, y))

    async def _goto(self, env: dict) -> dict:
        x, y = await self._point(env)
        await self.xdo("mousemove", str(x), str(y))
        await asyncio.sleep(0.03)
        return {"screenX": x, "screenY": y}

    @staticmethod
    def _button(env: dict) -> str:
        button = BUTTONS.get(env.get("button", "left"))
        if not button:
            raise Problem("bad_request", "button must be left, middle or right")
        return button

    # ---- actions --------------------------------------------------------------

    async def do_calibrate(self, env):
        tab_id = env.get("tabId")
        if not isinstance(tab_id, int):
            raise Problem("bad_request", "tabId required")
        window = await self._activate(tab_id)
        self.calib[window] = await self._calibrate(tab_id)
        ox, oy, sx, sy = self.calib[window]
        return {"offsetX": ox, "offsetY": oy, "scaleX": sx, "scaleY": sy}

    async def do_move(self, env):
        return await self._goto(env)

    async def do_click(self, env):
        button = self._button(env)
        count = env.get("count", 1)
        if not isinstance(count, int) or not 1 <= count <= 3:
            raise Problem("bad_request", "count must be 1, 2 or 3")
        pos = await self._goto(env) if _has_target(env) else {}
        await self.xdo("click", "--repeat", str(count), "--delay", "80", button)
        return pos

    async def do_down(self, env):
        button = self._button(env)
        pos = await self._goto(env) if _has_target(env) else {}
        await self.xdo("mousedown", button)
        return pos

    async def do_up(self, env):
        button = self._button(env)
        pos = await self._goto(env) if _has_target(env) else {}
        await self.xdo("mouseup", button)
        return pos

    async def do_type(self, env):
        text = env.get("text")
        if not isinstance(text, str):
            raise Problem("bad_request", "text required")
        delay = env.get("delayMs", 12)
        if isinstance(delay, bool) or not isinstance(delay, (int, float)) or not 0 <= delay <= 2000:
            raise Problem("bad_request", "delayMs must be between 0 and 2000")
        pos = {}
        if _has_target(env):  # click the target first to focus it
            pos = await self._goto(env)
            await self.xdo("click", "1")
            await asyncio.sleep(0.05)
        if text:
            await self.xdo("type", "--delay", str(int(delay)), "--", text)
        return pos

    async def do_key(self, env):
        keys = env.get("keys")
        if isinstance(keys, str):
            keys = [keys]
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and KEY_RE.match(k) for k in keys):
            raise Problem("bad_request", "keys must be xdotool key names such as 'Return' or 'ctrl+a'")
        await self.xdo("key", "--delay", "40", *keys)
        return {}

    async def do_scroll(self, env):
        """dx/dy are wheel notches; positive is right/down."""
        dx, dy = env.get("dx", 0), env.get("dy", 0)
        if not all(isinstance(v, int) and not isinstance(v, bool) and abs(v) <= 200 for v in (dx, dy)):
            raise Problem("bad_request", "dx and dy must be integers (wheel notches)")
        pos = await self._goto(env) if _has_target(env) else {}
        if dy:
            await self.xdo("click", "--repeat", str(abs(dy)), "--delay", "30", "5" if dy > 0 else "4")
        if dx:
            await self.xdo("click", "--repeat", str(abs(dx)), "--delay", "30", "7" if dx > 0 else "6")
        return pos

    async def do_drag(self, env):
        src, dst = env.get("from"), env.get("to")
        if not isinstance(src, dict) or not isinstance(dst, dict):
            raise Problem("bad_request", "from and to targets required")
        inherit = {k: env[k] for k in ("tabId", "frameId") if k in env}
        x1, y1 = await self._point({**inherit, **src})
        x2, y2 = await self._point({**inherit, **dst})
        steps = env.get("steps", 12)
        if not isinstance(steps, int) or not 1 <= steps <= 200:
            raise Problem("bad_request", "steps must be between 1 and 200")
        await self.xdo("mousemove", str(x1), str(y1))
        await self.xdo("mousedown", "1")
        try:
            for i in range(1, steps + 1):
                x = round(x1 + (x2 - x1) * i / steps)
                y = round(y1 + (y2 - y1) * i / steps)
                await self.xdo("mousemove", str(x), str(y))
                await asyncio.sleep(0.015)
        finally:
            await self.xdo("mouseup", "1")
        return {"screenX": x2, "screenY": y2}
