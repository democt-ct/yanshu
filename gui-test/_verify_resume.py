"""真实链路验证：SSE 断线续传（真登录/真问答流/真回放）。"""
import httpx, re, time, uuid
from app.services.captcha_service import _get_redis, generate_captcha

BASE = "http://nginx"
EMAIL, PASSWORD = "gui_tester@example.com", "guitest123"

client = httpx.Client(base_url=BASE, follow_redirects=False, timeout=180)

# 登录
cid, _ = generate_captcha()
code = _get_redis().get(f"captcha:{cid}")
r = client.post("/auth/login", data={"email": EMAIL, "password": PASSWORD, "captcha_id": cid, "captcha_text": code})
assert "access_token" in dict(client.cookies), ("login failed", r.status_code)

# 新会话（跟随重定向拿 conversation_id）
r = client.post("/chat/conversations", data={"title": "续传验证"}, follow_redirects=True)
loc = str(r.url)
m = re.search(r"conversation_id=([0-9a-f-]+)", loc)
conv = m.group(1)
print("conversation:", conv)

req_id = "req-resume-" + uuid.uuid4().hex[:10]
url = f"/chat/conversations/{conv}/stream?query=%E4%BD%A0%E5%A5%BD&include_web=true&request_id={req_id}&mode=chat&trace=1"

# 读前 4 帧后主动断开
frames = []
with client.stream("GET", url) as resp:
    assert resp.status_code == 200, resp.status_code
    buf = ""
    for chunk in resp.iter_text():
        buf += chunk
        while "\n\n" in buf:
            frame, buf = buf.split("\n\n", 1)
            frames.append(frame)
        if len(frames) >= 4:
            break
    resp.close()
print("got frames:", len(frames))
print("frame sample:", frames[0][:60].replace("\n", " | "))
ids = [int(re.match(r"id: (\d+)", f).group(1)) for f in frames if f.startswith("id: ")]
assert ids == sorted(ids) and len(ids) >= 4, ids
last = ids[-1]
print("last id:", last)

# 用 last_event_id 续传
with client.stream("GET", f"/chat/conversations/{conv}/stream/resume?request_id={req_id}&last_event_id={last}") as resp2:
    assert resp2.status_code == 200
    text = resp2.read().decode()
resumed_ids = [int(n) for n in re.findall(r"^id: (\d+)$", text, re.M)]
print("resumed ids:", resumed_ids[:8])
assert resumed_ids and resumed_ids[0] == last + 1, (last, resumed_ids[:3])
assert "[DONE]" in text or resumed_ids, "回放为空"
print("RESUME OK（当前架构：断开即取消生成，回放保住已产出帧）: 从", last, "续到", resumed_ids[-1])
