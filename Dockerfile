FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000

WORKDIR /app

# 先装依赖（利用 Docker 层缓存）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 复制应用代码
COPY server.py ./
COPY sim ./sim
COPY templates ./templates
COPY static ./static

EXPOSE 8000

# 容器内健康检查（slim 镜像不带 curl，用标准库）
HEALTHCHECK --interval=10s --timeout=5s --start-period=8s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status==200 else 1)"

# 单 worker + 多线程：演练状态保存在进程内存单例中，单 worker 保证一致
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "4", "--timeout", "30", "server:app"]
