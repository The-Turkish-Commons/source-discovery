# syntax=docker/dockerfile:1
# Multi-architecture image (linux/amd64, linux/arm64) for running Source Discovery.
#
#   docker build -t source-discovery .
#   docker run --rm -v "$PWD/sd-data:/data" -e SD_CONTACT=https://example.org/contact \
#       source-discovery --profile ai-training evaluate https://example.org/

ARG PYTHON_VERSION=3.12

FROM python:${PYTHON_VERSION}-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY src ./src
# Optional dependencies to include: all (default), lang, extract, pdf, zstd, render, or none.
# For JavaScript pages build with --build-arg EXTRAS=all,render: Chromium is then
# installed too (about 400 MB more). Scanned PDFs are read with Tesseract when the pdf
# extra is included: --build-arg OCR_MODELS="tur eng deu" picks its models, "" none.
ARG EXTRAS=all
RUN if [ "$EXTRAS" = none ] || [ -z "$EXTRAS" ]; then spec=.; else spec=".[$EXTRAS]"; fi \
    && pip wheel --wheel-dir /wheels "$spec"

FROM python:${PYTHON_VERSION}-slim
ARG EXTRAS=all
# Tesseract models for reading scanned PDFs (OCR), with Poppler; empty for none.
ARG OCR_MODELS="eng tur"
LABEL org.opencontainers.image.title="Source Discovery" \
      org.opencontainers.image.description="Discover, verify, evaluate and prioritise sources on the web, with verifiable evidence." \
      org.opencontainers.image.source="https://github.com/The-Turkish-Commons/source-discovery" \
      org.opencontainers.image.licenses="Apache-2.0"
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    SD_WORKSPACE=/data/workspace SD_PROFILE_PATH=/data/profiles \
    PLAYWRIGHT_BROWSERS_PATH=/opt/browsers
RUN --mount=type=bind,from=build,source=/wheels,target=/wheels \
    if [ "$EXTRAS" = none ] || [ -z "$EXTRAS" ]; then spec=source-discovery; else spec="source-discovery[$EXTRAS]"; fi \
    && pip install --no-index --find-links /wheels "$spec" \
    && if [ -n "$OCR_MODELS" ] && python -c "import pypdf" 2>/dev/null; then \
         models=$(for m in $OCR_MODELS; do printf ' tesseract-ocr-%s' "$(echo "$m" | tr '[:upper:]_' '[:lower:]-')"; done) \
         && apt-get update -qq \
         && apt-get install -y -qq --no-install-recommends poppler-utils tesseract-ocr $models \
         && rm -rf /var/lib/apt/lists/*; \
       fi \
    && if python -c "import playwright" 2>/dev/null; then \
         python -m playwright install --with-deps chromium && rm -rf /var/lib/apt/lists/*; \
       fi \
    && useradd --uid 10001 --create-home --home-dir /home/sdisc --shell /usr/sbin/nologin sdisc \
    && mkdir -p /data && chown sdisc:sdisc /data
USER 10001:10001
WORKDIR /data
VOLUME ["/data"]
ENTRYPOINT ["source-discovery"]
CMD ["--help"]
