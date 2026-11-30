FROM python:3.12-alpine

# tzdata so quiet hours and timestamps follow the TZ you set in docker-compose
RUN apk add --no-cache tzdata

WORKDIR /app
COPY app.py notify.py history.py scenes.py ./
COPY static ./static

ENV DATA_DIR=/data PORT=8080 PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD wget -qO- http://127.0.0.1:8080/health || exit 1
CMD ["python", "app.py"]
