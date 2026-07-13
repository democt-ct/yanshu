"""batch upload PDFs."""
import asyncio
import os
import sys
from pathlib import Path

import httpx

API_BASE = "http://127.0.0.1:8000"
PDF_DIR = r"D:\zhuomian\研究生\文献"


async def login(client, email, password):
    resp = await client.post(
        f"{API_BASE}/auth/login",
        data={"email": email, "password": password},
    )
    resp.raise_for_status()
    token = None
    for cookie in resp.headers.get_list("set-cookie"):
        if cookie.startswith("access_token="):
            token = cookie.split("access_token=", 1)[1].split(";", 1)[0]
            break
    if not token:
        raise RuntimeError("login failed: no token in cookie")
    print("Login OK")
    return token


async def upload_pdf(client, token, pdf_path):
    headers = {"Authorization": f"Bearer {token}"}
    filename = pdf_path.name
    filesize = pdf_path.stat().st_size
    with open(pdf_path, "rb") as f:
        resp = await client.post(
            f"{API_BASE}/documents/upload",
            headers=headers,
            files={"file": (filename, f, "application/pdf")},
            timeout=120,
        )
    if resp.status_code in (200, 303):
        print(f"  OK {filename} ({int(filesize/1024)} KB)")
        return True
    else:
        print(f"  FAIL {filename} [{resp.status_code}] {resp.text[:200]}")
        return False


async def main():
    email = os.environ.get("LAB_EMAIL")
    password = os.environ.get("LAB_PASSWORD")
    if not email or not password:
        print("need LAB_EMAIL and LAB_PASSWORD env")
        sys.exit(1)

    pdf_dir = Path(PDF_DIR)
    pdfs = sorted(pdf_dir.glob("*.pdf"))
    if not pdfs:
        print(f"no PDF found in {pdf_dir}")
        return

    print(f"Found {len(pdfs)} PDFs")
    async with httpx.AsyncClient() as client:
        token = await login(client, email, password)
        ok = 0
        for pdf in pdfs:
            if await upload_pdf(client, token, pdf):
                ok += 1
            await asyncio.sleep(0.5)
        print(f"Done: {ok}/{len(pdfs)}")


if __name__ == "__main__":
    asyncio.run(main())
