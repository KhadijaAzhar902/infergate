FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY pyproject.toml README.md LICENSE infergate.example.toml ./
COPY infergate ./infergate
RUN pip install ".[postgres]" \
 && useradd --system --uid 10001 --create-home infergate \
 && mkdir -p /data && chown infergate /data
USER infergate
ENV INFERGATE_CONFIG=/app/infergate.example.toml \
    INFERGATE_DATABASE_URL=sqlite:////data/infergate.db
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2).status == 200 else 1)"
CMD ["infergate", "serve", "--host", "0.0.0.0", "--port", "8080"]
