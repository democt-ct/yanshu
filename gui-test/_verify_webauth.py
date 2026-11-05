"""6a-1 冒烟：创建远程登录会话 → 经 nginx WebSocket 收帧。"""
import asyncio, json, httpx, websockets
from app.services.captcha_service import _get_redis, generate_captcha

BASE = "http://nginx"

async def main():
    c = httpx.Client(base_url=BASE, timeout=30)
    cid, _ = generate_captcha()
    code = _get_redis().get(f"captcha:{cid}")
    c.post("/auth/login", data={"email": "gui_tester@example.com", "password": "guitest123",
                                "captcha_id": cid, "captcha_text": code})
    assert "access_token" in dict(c.cookies), "login failed"
    r = c.post("/chat/webauth/session")
    r.raise_for_status()
    sid = r.json()["session_id"]
    print("session:", sid)
    cookie = "; ".join(f"{k}={v}" for k, v in c.cookies.items())
    async with websockets.connect(
        f"ws://nginx/chat/webauth/{sid}", additional_headers={"Cookie": cookie}
    ) as ws:
        frames = 0
        for _ in range(3):
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=40))
            if msg.get("type") == "frame":
                frames += 1
                print("frame:", len(msg["image"]), "b64chars | url:", (msg.get("url") or "")[:60])
        assert frames >= 2, "未收到足够帧"
    print("WEBAUTH OK: 收到", frames, "帧（经 nginx WS）")

asyncio.run(main())
