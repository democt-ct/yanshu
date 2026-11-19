# 沙箱执行服务：接收主应用提交的 Python 代码，在限额内执行并返回输出。
# 与主应用镜像完全隔离（独立依赖、独立文件系统、无数据库访问）。
FROM python:3.12-slim

RUN sed -i 's|deb.debian.org/debian|mirrors.aliyun.com/debian|g; s|security.debian.org/debian-security|mirrors.aliyun.com/debian-security|g' /etc/apt/sources.list.d/debian.sources \
    && sed -i 's|pypi.org|mirrors.aliyun.com|g' /etc/pip.conf 2>/dev/null || true

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -i https://mirrors.aliyun.com/pypi/simple/ --trusted-host mirrors.aliyun.com -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

# 非 root 运行；图表统一无头后端；缓存目录指向可写 tmpfs（只读 rootfs）
RUN useradd --create-home --shell /usr/sbin/nologin sandbox
# 持久工作区目录：命名卷首次挂载会继承镜像目录的属主，保证非 root 可写（2B）
RUN mkdir -p /workspace && chown -R sandbox:sandbox /workspace
ENV MPLBACKEND=Agg PYTHONDONTWRITEBYTECODE=1 \
    MPLCONFIGDIR=/tmp/sandbox/.mpl XDG_CACHE_HOME=/tmp/sandbox/.cache
USER sandbox
WORKDIR /tmp/sandbox

COPY server.py /opt/sandbox/server.py

EXPOSE 8001

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8001/health', timeout=3)"

CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8001", "--app-dir", "/opt/sandbox"]
