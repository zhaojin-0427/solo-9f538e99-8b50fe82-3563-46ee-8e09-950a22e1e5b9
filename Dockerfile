FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    INSPECTION_DB=/data/inspection.db

WORKDIR /app

# 先装依赖（利用层缓存）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用代码
COPY app ./app

# SQLite 数据目录（Compose 绑定挂载 ./data 到此处）
RUN mkdir -p /data

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=6 \
    CMD python -c "import urllib.request; r=urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3); raise SystemExit(0 if r.status==200 else 1)"

# 容器内直接启动；生产可由 Compose 再加 workers，本场景单进程 + SQLite 足够
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
