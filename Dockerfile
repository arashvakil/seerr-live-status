FROM python:3.13-alpine
RUN apk add --no-cache tzdata && adduser -D -u 1000 app && mkdir /data && chown app /data
COPY live_status.py /app/live_status.py
USER app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
VOLUME /data
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s CMD ["python", "/app/live_status.py", "--healthcheck"]
ENTRYPOINT ["python", "/app/live_status.py"]
