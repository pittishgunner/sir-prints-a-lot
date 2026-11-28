FROM python:3.13-alpine

# tzdata: HA's time zone for the Up next estimate (eta.py; Alpine has no zoneinfo files)
RUN pip install --no-cache-dir "aiohttp>=3.11,<4" "PyMySQL>=1.1,<2" "tzdata>=2024.1"

# Official go2rtc release binary (same project Home Assistant bundles).
# Changing the version? Copy its www/video-rtc.js and www/video-stream.js into app/www/ too.
ADD https://github.com/AlexxIT/go2rtc/releases/download/v1.9.15/go2rtc_linux_amd64 /usr/local/bin/go2rtc
RUN chmod +x /usr/local/bin/go2rtc

# The Supervisor passes the version from config.yaml; shown in the page footer.
ARG BUILD_VERSION
ENV APP_VERSION=${BUILD_VERSION}

COPY app /app

CMD ["python3", "-u", "/app/server.py"]
