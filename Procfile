web: gunicorn config.wsgi --bind 0.0.0.0:${PORT:-8000} --workers ${WEB_CONCURRENCY:-3} --timeout 60
worker: celery -A config worker -l info
beat: celery -A config beat -l info
release: python manage.py migrate --noinput
