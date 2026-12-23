#!/usr/bin/env bash
# Finds newest qrbot.zip in Downloads/Telegram or current folder, updates code (keeps .env), restarts via Docker if available.
set -e
ZIP=$(ls -t ~/storage/downloads/Telegram/qrbot.zip ~/storage/downloads/qrbot.zip ./qrbot.zip 2>/dev/null | head -1 || true)
if [ -n "$ZIP" ]; then unzip -o "$ZIP" -x ".env" >/dev/null && echo "Updated from $ZIP (.env kept)"; fi
echo "Railway: push this folder / redeploy. Local: python -m app.main"
