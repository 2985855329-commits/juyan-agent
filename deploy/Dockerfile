FROM python:3.11-slim

WORKDIR /app
COPY . /app

RUN mkdir -p /app/output /app/data/inbox
ENV PYTHONUNBUFFERED=1
ENV JUYANG_HOST=0.0.0.0
ENV JUYANG_PORT=8765
ENV JUYANG_LLM_MODE=mock
ENV JUYANG_DB_PATH=/app/output/juyang.db

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/health', timeout=3)" || exit 1

CMD ["python", "-m", "production.server"]
