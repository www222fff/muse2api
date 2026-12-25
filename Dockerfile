FROM python:3.12-slim

# The headless shell is Chromium without the GUI browser layer. For the full
# browser: --build-arg CHROMIUM_PACKAGE=chromium --build-arg CHROMIUM_BIN=/usr/bin/chromium
ARG CHROMIUM_PACKAGE=chromium-headless-shell
# The real binary: /usr/bin/chromium-headless-shell is a wrapper script.
ARG CHROMIUM_BIN=/usr/lib/chromium/chromium-headless-shell

RUN apt-get update \
 && apt-get install -y --no-install-recommends "$CHROMIUM_PACKAGE" fonts-wqy-zenhei ca-certificates tini \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 muse
WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

ENV MUSE2API_HOST=0.0.0.0 \
    MUSE2API_DATA_DIR=/app/data \
    MUSE2API_CHROMIUM_PATH=$CHROMIUM_BIN \
    MUSE2API_BROWSER_SITE_ISOLATION=false

RUN mkdir -p /app/data && chown -R muse:muse /app
USER muse

EXPOSE 18610
# tini reaps the browser's orphaned child processes.
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["muse2api"]
