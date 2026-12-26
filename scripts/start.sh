#!/bin/sh
# The migrate runs only when the database belongs to the same version of Brightbean,
# so it can only touch the gateway's own tables. Until then every call answers
# 503 brightbean_changed: a stopped container would look like a plain 404.
(
  until python manage.py check_brightbean && python manage.py migrate gateway --noinput; do
    sleep 30
  done
  exec python manage.py prune_sign_ins --every 900
) &
exec gunicorn gateway.wsgi:application --bind 0.0.0.0:8000 --workers 1 --threads 16 --timeout 60
