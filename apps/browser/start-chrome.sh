#!/bin/sh
# Real Google Chrome, headed on the Xvfb display, with a persistent profile
# (/data/profile is a volume) and DevTools on localhost for Playwright MCP
# and the vault helper. A crash leaves Singleton* locks behind that stop
# the next start — clear them first.
rm -f /data/profile/SingletonLock /data/profile/SingletonSocket /data/profile/SingletonCookie
exec google-chrome-stable \
  --no-sandbox \
  --no-first-run \
  --no-default-browser-check \
  --user-data-dir=/data/profile \
  --remote-debugging-port=9222 \
  --remote-debugging-address=127.0.0.1 \
  --disable-dev-shm-usage \
  --password-store=basic \
  --disable-features=Translate \
  --window-position=0,0 \
  --window-size=1440,900 \
  --start-maximized \
  about:blank
