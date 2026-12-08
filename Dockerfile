# Cloud Agent Monitoring - app image.
# Runs the Flask app under gunicorn (single worker => single APScheduler).
# Templates/static come from Frontend/; flat Python modules live in Backend/.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/Backend \
    FLASK_APP=app

WORKDIR /app

# Install deps first for better layer caching.
COPY Backend/requirements.txt Backend/requirements.txt
RUN pip install --no-cache-dir -r Backend/requirements.txt

# App code + templates.
COPY Backend/ Backend/
COPY Frontend/ Frontend/

# Entrypoint: migrations (advisory-locked), seed, then gunicorn. Everything it
# does is an env switch, so one image serves dev, staging, the Zone B pilot and
# both production nodes — see deploy/app-entrypoint.sh.
COPY deploy/app-entrypoint.sh /usr/local/bin/app-entrypoint.sh
RUN chmod +x /usr/local/bin/app-entrypoint.sh

EXPOSE 5000

CMD ["/usr/local/bin/app-entrypoint.sh"]
