#!/usr/bin/env python3
"""Create a browser, open a page, read its title, block images, take a screenshot.

    BROWSERD_URL=http://localhost:8787 BROWSERD_TOKEN=<app token> python3 examples/quickstart.py
"""
import asyncio
import base64
import json
import os
import uuid

import aiohttp

BASE = os.environ.get("BROWSERD_URL", "http://localhost:8787")
TOKEN = os.environ["BROWSERD_TOKEN"]


class Session:
    def __init__(self, ws):
        self.ws = ws
        self.pending = {}
        self.reader = asyncio.create_task(self._read())

    async def _read(self):
        async for m in self.ws:
            if m.type != aiohttp.WSMsgType.TEXT:
                continue
            msg = json.loads(m.data)
            fut = self.pending.pop(msg.get("id"), None)
            if fut:
                fut.set_result(msg)
            elif msg.get("type") == "ext.event" and "callId" in msg:
                # A blocking webRequest event: cancel image requests, allow the rest.
                details = msg["args"][0]
                result = {"cancel": True} if details.get("type") == "image" else {}
                await self.ws.send_json({"v": 2, "type": "ext.event.reply", "id": uuid.uuid4().hex,
                                         "callId": msg["callId"], "result": result})
            else:
                print("event:", msg.get("type"), msg.get("state", ""))

    async def call(self, kind, **fields):
        mid = uuid.uuid4().hex
        fut = asyncio.get_running_loop().create_future()
        self.pending[mid] = fut
        await self.ws.send_json({"v": 2, "type": kind, "id": mid, **fields})
        reply = await fut
        if reply["type"] == "error":
            raise RuntimeError(f"{kind}: {reply['error']}: {reply.get('detail')}")
        return reply


async def main():
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with aiohttp.ClientSession(headers=headers) as http:
        async with http.post(f"{BASE}/v1/browsers", json={"screen": "1280x800"}) as r:
            r.raise_for_status()
            bid = (await r.json())["browser"]["id"]
        try:
            while True:
                async with http.get(f"{BASE}/v1/browsers/{bid}") as r:
                    state = (await r.json())["browser"]["state"]
                if state == "ready":
                    break
                if state == "crashed":
                    raise RuntimeError("the browser crashed while starting")
                await asyncio.sleep(0.5)

            async with http.ws_connect(f"{BASE}/v1/browsers/{bid}/session", max_msg_size=0) as ws:
                s = Session(ws)
                await s.call("ext.subscribe", api="webRequest.onBeforeRequest", blocking=True,
                             timeoutMs=5000, onTimeout={},
                             args=[{"urls": ["<all_urls>"]}, ["blocking"]])
                tab = (await s.call("tab.open", url="https://example.org"))["tab"]
                title = await s.call("page.eval", tabId=tab["tabId"], code="return document.title")
                print("title:", title["result"])
                text = await s.call("page.text", tabId=tab["tabId"], selector="h1")
                print("h1:", text["text"])
                shot = await s.call("tab.screenshot", tabId=tab["tabId"])
                with open("example.png", "wb") as f:
                    f.write(base64.b64decode(shot["dataB64"]))
                print("wrote example.png")
                s.reader.cancel()
        finally:
            async with http.delete(f"{BASE}/v1/browsers/{bid}"):
                pass


if __name__ == "__main__":
    asyncio.run(main())
