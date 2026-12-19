FROM python:3-slim
RUN apt-get update && apt-get install -y --no-install-recommends curl wget && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY deepseek_relay.py .
ENV PANGGIL_KEY=""
ENV LISTEN_PORT=8080
ENV UPSTREAM=https://panggil.net/v1
EXPOSE 8080
# Force rebuild 2026-12-19
CMD ["python3", "deepseek_relay.py"]
