FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 \
    TZ=Europe/Stockholm \
    BF_NOTIFY_STATE_DIR=/state \
    BF_NOTIFY_CONFIG=/config/config.json \
    BF_NOTIFY_INTERVAL_MINUTES=60
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY run.py admin.py admin_form.py ./
# The example config; docker-compose mounts ./config over /config.
COPY config.json /config/config.json
USER 1000:1000
# Admin page (only started when ADMIN_PASSWORD is set).
EXPOSE 8080
CMD ["python", "run.py"]
