FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends \
    tmux git curl wget nano vim htop unzip zip procps iputils-ping dnsutils \
    speedtest-cli nodejs npm build-essential ca-certificates \
    && rm -rf /var/lib/apt/lists/*
ENV HOST=0.0.0.0 WORKDIR=/workspace PYTHONUNBUFFERED=1
WORKDIR /app
COPY cloud_termux.py .
RUN mkdir -p /workspace
EXPOSE 10000
CMD ["python", "cloud_termux.py"]
