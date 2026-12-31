# Craft Anything real server.
# If a prebuilt ./craft-anything-cli exists in the build context it is used
# as-is; otherwise the original CLI is built from source
# (github.com/storytold/craft-anything, MIT OR Apache-2.0).
FROM rust:1-bookworm AS builder
WORKDIR /ctx
COPY . /ctx/
RUN if [ -f /ctx/craft-anything-cli ]; then \
      cp /ctx/craft-anything-cli /usr/local/bin/craft-anything-cli; \
    else \
      git clone --depth 1 https://github.com/storytold/craft-anything.git /src && \
      cd /src && cargo build --release -p craft-anything-cli && \
      cp target/release/craft-anything-cli /usr/local/bin/craft-anything-cli; \
    fi && chmod +x /usr/local/bin/craft-anything-cli

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates git curl chromium && rm -rf /var/lib/apt/lists/*
RUN printf '#!/bin/sh\nexec /usr/bin/chromium --no-sandbox --disable-dev-shm-usage --disable-gpu --no-crashpad "$@"\n' > /usr/local/bin/chromium-wrap && chmod +x /usr/local/bin/chromium-wrap
ENV CRAFT_CHROMIUM=/usr/local/bin/chromium-wrap
WORKDIR /app
COPY --from=builder /usr/local/bin/craft-anything-cli /app/craft-anything-cli
COPY server.py /app/server.py
ENV CRAFT_CLI=/app/craft-anything-cli CRAFT_PROJECTS=/app/projects PORT=8787
EXPOSE 8787
CMD ["python3", "/app/server.py"]
RUN useradd -m app && mkdir -p /app/projects && chown -R app:app /app
USER app
