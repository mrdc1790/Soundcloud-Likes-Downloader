
FROM node:22-bookworm-slim AS node-runtime

FROM python:3.13-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY downloader_cli.py soundcloud_downloader.py soundcloud_quality.py ./

WORKDIR /library
ENTRYPOINT ["python", "/app/soundcloud_downloader.py", "--output-dir", "/library"]
CMD ["--help"]
