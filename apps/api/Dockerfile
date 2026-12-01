FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # Force a UTF-8 locale so the Claude Code Node.js CLI (and any curl
    # subprocesses it spawns) emit non-ASCII characters (é, ñ, …) correctly
    # through stdout pipes. Without this the slim Python image defaults to
    # the "C" locale and the bytes come back as mojibake.
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PYTHONIOENCODING=utf-8 \
    # Tell Claude Code where to look for its config inside the container.
    # We bind-mount the host's ~/.claude here at runtime.
    CLAUDE_CONFIG_DIR=/root/.claude \
    # apt runs without a terminal — skip the debconf frontend warnings.
    DEBIAN_FRONTEND=noninteractive

WORKDIR /app

# System deps + Node.js 20 (for the Claude Code CLI). The CLI is a Node package,
# so the Python image needs Node too.
# Retry package downloads instead of failing the whole build on one
# dropped connection to the Debian mirror.
RUN printf 'Acquire::Retries "5";\nAcquire::http::Timeout "30";\n' > /etc/apt/apt.conf.d/80-retries

RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential \
      gcc \
      pkg-config \
      default-libmysqlclient-dev \
      curl \
      ca-certificates \
      git \
      gnupg \
      # WeasyPrint runtime (PDF export of generated documents) + fonts.
      libpango-1.0-0 \
      libpangoft2-1.0-0 \
      libharfbuzz-subset0 \
      shared-mime-info \
      fonts-liberation \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# Install Claude Code CLI globally so `claude` is on PATH inside the container.
RUN npm install -g @anthropic-ai/claude-code@latest \
    && npm cache clean --force

COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY . ./

RUN chmod +x /app/scripts/start.sh

EXPOSE 8000

CMD ["/app/scripts/start.sh"]
