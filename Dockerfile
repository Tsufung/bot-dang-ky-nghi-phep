FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/

RUN mkdir -p /app/data

ENV PYTHONUNBUFFERED=1
ENV DB_PATH=/app/data/leave_bot.db
ENV TIMEZONE=Asia/Ho_Chi_Minh

CMD ["python", "-m", "src.bot"]
