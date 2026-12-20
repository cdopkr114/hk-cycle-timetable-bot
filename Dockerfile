FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Hong_Kong

WORKDIR /app

RUN useradd --create-home --shell /bin/bash botuser

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=botuser:botuser . .

RUN mkdir -p /app/data && chown -R botuser:botuser /app/data && chmod 700 /app/data

USER botuser

STOPSIGNAL SIGTERM

CMD ["python", "bot.py"]
