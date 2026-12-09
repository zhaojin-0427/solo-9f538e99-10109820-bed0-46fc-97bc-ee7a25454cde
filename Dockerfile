FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    PORT=5000 \
    AUTO_RESUME=true \
    RESUME_INTERVAL_MS=0

WORKDIR /app

# 先装依赖，利用层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 应用代码
COPY app.py drill.py ./
COPY templates ./templates
COPY static ./static

RUN mkdir -p /data

EXPOSE 5000
VOLUME ["/data"]

# 演练页为单进程 Flask 内置服务器（引擎状态 + 迁移线程都在进程内），
# 不要用多 worker / 多副本。
CMD ["python", "app.py"]
