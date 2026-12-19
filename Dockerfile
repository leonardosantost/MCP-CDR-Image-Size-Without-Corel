FROM ghcr.io/astral-sh/uv:0.13.8 AS uv
FROM python:3.12-slim-trixie

ENV PYTHONUNBUFFERED=1 UV_NO_PROGRESS=1 UV_PYTHON_DOWNLOADS=never \
    HOME=/home/dtf
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       ca-certificates fonts-crosextra-carlito fonts-dejavu-core \
       fonts-liberation libseccomp2 libreoffice-draw-nogui \
       libreoffice-script-provider-python \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 dtf

COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project --no-dev
COPY dtf_mcp dtf_mcp

USER dtf
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/healthz', timeout=2).close()"]
CMD ["/app/.venv/bin/python", "-m", "uvicorn", "dtf_mcp.server:app", "--host", "0.0.0.0", "--port", "8000"]
