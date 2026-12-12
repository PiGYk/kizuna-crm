FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update && apt-get install -y \
    libpq-dev \
    gcc \
    libpango-1.0-0 \
    libpangoft2-1.0-0 \
    libpangocairo-1.0-0 \
    libgdk-pixbuf-xlib-2.0-0 \
    libffi-dev \
    shared-mime-info \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock

COPY . .

RUN mkdir -p /app/staticfiles /app/media

RUN chown -R 33:33 /app

# Ревізор 04.12: gunicorn/celery не від root. 33 = www-data = власник bind-mount /opt/kizuna-crm на хості
ENV HOME=/tmp XDG_CACHE_HOME=/tmp/.cache
USER 33:33

EXPOSE 8000
