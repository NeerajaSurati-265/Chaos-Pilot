# Build from the shopease/ directory:  docker build -f loadgen/Dockerfile .
ARG BASE_IMAGE=python:3.11-slim
FROM ${BASE_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

COPY loadgen/requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt \
    && useradd --create-home --uid 10001 shopper \
    && mkdir -p /results && chown shopper /results

WORKDIR /loadgen
COPY loadgen/journey.py loadgen/locustfile.py loadgen/entrypoint.sh ./
RUN chmod 0755 entrypoint.sh

USER shopper
ENTRYPOINT ["/loadgen/entrypoint.sh"]
