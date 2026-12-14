FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_MODE=cloud \
    SNAPPY_DATA_DIR=/app/data

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libjpeg62-turbo \
    zlib1g \
    && rm -rf /var/lib/apt/lists/*

COPY mysite/requirements.txt /app/mysite/requirements.txt
RUN pip install --no-cache-dir -r /app/mysite/requirements.txt

COPY mysite /app/mysite
WORKDIR /app/mysite

RUN mkdir -p /app/data && python manage.py collectstatic --noinput

EXPOSE 8000

CMD ["sh", "-c", "python manage.py migrate --noinput && gunicorn mysite.wsgi:application --bind 0.0.0.0:8000 --workers 3 --timeout 120"]
