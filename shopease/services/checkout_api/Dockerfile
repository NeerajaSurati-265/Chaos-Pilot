# Build from the shopease/ directory:  docker build -f services/checkout_api/Dockerfile .
ARG BASE_IMAGE=python:3.11-slim
FROM ${BASE_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY services/checkout_api/requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt \
    && useradd --create-home --uid 10001 shop

COPY __init__.py shopease/__init__.py
COPY common shopease/common
COPY services/__init__.py shopease/services/__init__.py
COPY services/checkout_api shopease/services/checkout_api

USER shop
EXPOSE 8000
CMD ["uvicorn", "shopease.services.checkout_api.app:create_app", "--factory", \
     "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--log-level", "warning"]
