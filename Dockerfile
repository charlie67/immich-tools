FROM python:3.13-slim AS base

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data \
    PORT=8765

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY autostack ./autostack

# Test stage: `docker build --target test .` fails if any test fails. Not part of the final image.
FROM base AS test
COPY tests ./tests
RUN python -m unittest discover -s tests -t . -v

# Final image (default target)
FROM base

# Settings, ignore list, forced stacks, run history and the last scan live here
VOLUME /data
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8765\")}/api/health', timeout=4)"

CMD ["sh", "-c", "exec uvicorn autostack.app:app --host 0.0.0.0 --port ${PORT}"]
