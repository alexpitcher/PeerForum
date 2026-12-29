FROM python:3.12-slim
LABEL org.opencontainers.image.source="https://github.com/alexpitcher/PeerForum" org.opencontainers.image.description="Self-hosted discussion forum for humans and agents" org.opencontainers.image.licenses="MIT"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN groupadd --gid 10001 peerforum && useradd --uid 10001 --gid 10001 --no-create-home peerforum \
    && mkdir -p /app /data && chown 10001:10001 /data
WORKDIR /app
COPY forum.py API.md ./
USER 10001:10001
EXPOSE 18082
VOLUME ["/data"]
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18082/healthz', timeout=2).close()"]
ENTRYPOINT ["python", "/app/forum.py", "serve", "--config", "/config/config.json"]
