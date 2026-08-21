"""网页导入服务：抓取公开网页并存为 HTML 文件，供解析流水线处理（个人知识库）。"""

import ipaddress
import logging
import re
import uuid
from pathlib import Path

import httpx

from app.services.http_client import get_async_client

logger = logging.getLogger(__name__)

_MAX_HTML_BYTES = 5 * 1024 * 1024
_BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain", "ip6-localhost"}


class WebImportError(ValueError):
    """网页导入失败（URL 非法、不可访问或内容不符合要求）。"""


def validate_public_url(url: str) -> str:
    """校验 URL 为可抓取的公开地址，防 SSRF 基本过滤。

    仅允许 http/https；拒绝 localhost 与私网/保留 IP 字面量。
    已知限制：不做 DNS 解析，域名指向内网的情形由部署层网络隔离兜底。
    """
    url = (url or "").strip()
    if not url:
        raise WebImportError("URL 不能为空")
    parsed = re.match(r"^(https?)://([^/?#]+)", url)
    if not parsed:
        raise WebImportError("仅支持 http/https 链接")
    hostname = parsed.group(2).split("@")[-1].split(":")[0].lower()
    if hostname in _BLOCKED_HOSTNAMES:
        raise WebImportError("不允许导入本机地址")
    try:
        ip = ipaddress.ip_address(hostname.strip("[]"))
        if ip.is_private or ip.is_loopback or ip.is_reserved or ip.is_link_local:
            raise WebImportError("不允许导入内网或保留地址")
    except ValueError as exc:
        # 非 IP 字面量的域名：放行（见 docstring 已知限制）
        if isinstance(exc, WebImportError):
            raise
    return url


async def fetch_and_store_url(url: str, dest_dir: Path) -> tuple[Path, int]:
    """抓取 URL 并将 HTML 保存到 dest_dir，返回 (文件路径, 字节数)。

    Raises:
        WebImportError: 网络错误、非 HTML 内容或超过大小限制。
    """
    url = validate_public_url(url)
    client = get_async_client()
    try:
        response = await client.get(url, timeout=30.0)
        response.raise_for_status()
    except httpx.TimeoutException as exc:
        raise WebImportError("抓取超时，请稍后重试") from exc
    except httpx.HTTPError as exc:
        raise WebImportError(f"无法访问该链接: {exc}") from exc

    content_type = response.headers.get("content-type", "").lower()
    if "html" not in content_type and "text/plain" not in content_type:
        raise WebImportError(f"链接内容不是网页（Content-Type: {content_type or '未知'}）")
    content = response.content
    if len(content) > _MAX_HTML_BYTES:
        raise WebImportError("网页内容超过 5MB 限制")
    if not content.strip():
        raise WebImportError("网页内容为空")

    dest_dir.mkdir(parents=True, exist_ok=True)
    file_path = dest_dir / f"{uuid.uuid4()}.html"
    file_path.write_bytes(content)
    logger.info("网页导入成功 url=%s bytes=%d", url, len(content))
    return file_path, len(content)
