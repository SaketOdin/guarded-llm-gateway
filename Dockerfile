# syntax=docker/dockerfile:1.7
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN useradd --create-home --uid 10001 app
WORKDIR /srv
# Dependencies first (cached layer), then the code: the guard engine (lgr) and the integration.
COPY pyproject.toml README.md ./
COPY guarded_gateway/__init__.py ./guarded_gateway/__init__.py
COPY lgr/__init__.py ./lgr/__init__.py
RUN pip install . && pip uninstall -y guarded-llm-gateway
COPY guarded_gateway ./guarded_gateway
COPY lgr ./lgr
RUN pip install --no-deps .
COPY policies ./policies
COPY config ./config
USER app
EXPOSE 8080
HEALTHCHECK --interval=5s --timeout=3s --retries=10 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8080/healthz').status==200 else 1)"
ENV GG_WORKERS=4
# Prometheus multiprocess mode, for the server only: every worker writes its counters to a shared
# directory (emptied at start so a restart does not resurrect old counts) and /metrics adds them up.
CMD ["sh", "-c", "export PROMETHEUS_MULTIPROC_DIR=/tmp/gg-metrics && rm -rf $PROMETHEUS_MULTIPROC_DIR && mkdir -p $PROMETHEUS_MULTIPROC_DIR && exec uvicorn guarded_gateway.app:app --host 0.0.0.0 --port 8080 --workers ${GG_WORKERS} --no-access-log"]
