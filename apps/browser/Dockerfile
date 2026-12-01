# Auto-apply browser: a real, headed Google Chrome on a virtual display.
#
#   :9222  Chrome DevTools (localhost only — reached by the two services below)
#   :8931  Playwright MCP over HTTP — the agent's hands (internal network only)
#   :8932  vault helper — types stored secrets into the focused field so the
#          model never sees them (internal network only, shared-key auth)
#   :6080  noVNC — the live view embedded on the Auto Apply page; Caddy
#          serves it at /browser-view/ behind the app's login
#
# The Chrome profile lives in a volume, so site logins (LinkedIn, Workday
# tenants, …) survive restarts the same way they would on a desktop.
FROM node:20-bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:99 \
    SCREEN_GEOMETRY=1440x900x24

RUN printf 'Acquire::Retries "5";\nAcquire::http::Timeout "30";\n' > /etc/apt/apt.conf.d/80-retries

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl gnupg \
      xvfb x11vnc fluxbox novnc websockify supervisor \
      fonts-liberation fonts-dejavu-core fonts-noto-color-emoji xdg-utils \
    && curl -fsSL -o /tmp/chrome.deb \
         https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb \
    && apt-get install -y --no-install-recommends /tmp/chrome.deb \
    && rm -f /tmp/chrome.deb \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/browser
COPY package.json ./
RUN npm install --omit=dev --no-audit --no-fund && npm cache clean --force

COPY supervisord.conf start-chrome.sh vault.mjs ./
RUN chmod +x start-chrome.sh \
    && useradd -m -u 1001 chrome \
    && mkdir -p /data/profile /apply-files /tmp/pw-out \
    && chown -R chrome:chrome /data /apply-files /tmp/pw-out

EXPOSE 6080 8931 8932
CMD ["/usr/bin/supervisord", "-c", "/opt/browser/supervisord.conf"]
