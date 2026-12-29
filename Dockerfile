FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_PORT=8090 \
    DB_PATH=/data/tesla_pulse.db \
    TIMEZONE=Asia/Shanghai \
    COLLECTOR_DEFAULT_ENABLED=false

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY backend /app/backend
COPY frontend /app/frontend
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh && mkdir -p /data

EXPOSE 8090

ENTRYPOINT ["/app/entrypoint.sh"]
