#!/usr/bin/env python3
"""Run HA websocket commands inside the HA container: script <base64(json list of {type,**payload})>."""
import asyncio, base64, json, os, sys

async def main():
    import aiohttp
    token = os.environ.get("HA_TOKEN", "")
    cmds = json.loads(base64.b64decode(sys.argv[1]).decode("utf-8"))
    async with aiohttp.ClientSession() as sess:
        async with sess.ws_connect("http://127.0.0.1:8123/api/websocket", max_msg_size=0) as ws:
            msg = await ws.receive_json()
            assert msg.get("type") == "auth_required", msg
            await ws.send_json({"type": "auth", "access_token": token})
            msg = await ws.receive_json()
            if msg.get("type") != "auth_ok":
                print("AUTH_FAIL", msg)
                return 2
            for i, cmd in enumerate(cmds, 1):
                await ws.send_json(cmd)
                while True:
                    resp = await ws.receive_json()
                    if resp.get("id") == i:
                        print("=== CMD", i, cmd.get("type"))
                        print(json.dumps(resp, ensure_ascii=False)[:6000])
                        break
                    # ignore events
    return 0

if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
