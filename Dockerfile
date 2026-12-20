# The site is static: conversion happens in the visitor's browser.
# This image downloads the pinned, checksum-verified browser runtime and serves it.
FROM python:3.12-slim
WORKDIR /app
COPY scripts/ scripts/
COPY site/ site/
RUN python scripts/fetch_vendor.py
COPY serve.py .
RUN useradd --system --no-create-home web
USER web
ENV HOST=0.0.0.0 PORT=8000
EXPOSE 8000
HEALTHCHECK CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz.json')"
CMD ["python", "serve.py"]
