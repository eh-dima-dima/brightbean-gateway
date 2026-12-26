# Brightbean's code at a pinned commit, unchanged, with the gateway beside it.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/gateway:/brightbean \
    DJANGO_SETTINGS_MODULE=gateway.settings DJANGO_ENV_FILE=/nonexistent

WORKDIR /gateway
COPY BRIGHTBEAN_VERSION scripts/get_brightbean.py ./
RUN python get_brightbean.py "$(cat BRIGHTBEAN_VERSION)" /brightbean \
    && pip install --no-cache-dir -r /brightbean/requirements/base.txt

COPY manage.py ./
COPY gateway ./gateway
COPY scripts/start.sh ./
RUN useradd --uid 1001 --no-create-home app && mkdir -p /brightbean/media && chown app /brightbean/media
USER app
EXPOSE 8000
CMD ["sh", "start.sh"]
