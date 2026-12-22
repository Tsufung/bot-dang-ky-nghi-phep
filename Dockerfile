FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/

RUN mkdir -p /app/data/logs

ENV PYTHONUNBUFFERED=1
ENV DB_PATH=/app/data/leave_bot.db
ENV LOG_FILE_PATH=/app/data/logs/leave_bot.log
ENV HEARTBEAT_PATH=/app/data/heartbeat.ts
ENV TIMEZONE=Asia/Ho_Chi_Minh

HEALTHCHECK --interval=60s --timeout=10s --start-period=25s --retries=3 \
  CMD ["python", "-m", "src.healthcheck"]

CMD ["python", "-m", "src.bot"]
