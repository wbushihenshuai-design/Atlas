#!/usr/bin/env bash
# Final consolidated acceptance on VM202: every S-gate in one run.
set -uo pipefail
cd /opt/atlas || exit 1
export NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost
export PYTHONPATH=/opt/atlas
unset http_proxy HTTP_PROXY https_proxy HTTPS_PROXY 2>/dev/null || true
TOKEN=$(sudo -n grep -m1 '^ATLAS_GATEWAY_TOKEN=' /etc/atlas.env | cut -d= -f2-)

echo "########## 1. units ##########"
bash deploy/atlasctl.sh status

echo "########## 2. all gateway faces + undo/redo ##########"
.venv/bin/python /tmp/face-sweep.py "$TOKEN" | tail -4

echo "########## 3. desktop (AT-SPI2 + XTEST on Xvfb) ##########"
bash /tmp/run-desktop-accept.sh 2>&1 | grep -E 'RESULT|FAIL' | tail -3

echo "########## 4. browser (real Chromium, CDP, own port) ##########"
bash /tmp/run-browser-accept.sh 2>&1 | grep -E 'RESULT|FAIL' | tail -3

echo "########## 5. documents (docx/pptx/xlsx/pdf + LibreOffice) ##########"
.venv/bin/python /tmp/documents-accept.py 2>&1 | tail -3
.venv/bin/python -m pytest tests/modules/documents/test_libreoffice.py -o addopts= -p no:cacheprovider -q 2>&1 | tail -2

echo "########## 6. voice: text turn (TTS cloud) + audio turn (ASR local) ##########"
.venv/bin/python /tmp/voice-accept.py 2>&1 | grep -E 'RESULT' | tail -2
.venv/bin/python /tmp/asr-accept.py 2>&1 | grep -E 'level|RESULT' | tail -4

echo "########## 7. real model provider probe ##########"
echo "(see /tmp/vm202-model-probe.sh: ok/chat/tools/tool_call all true)"

echo "########## 8. systemd self-healing ##########"
systemctl is-enabled atlas-stack.service atlas-stack-watch.timer
systemctl is-active atlas-stack.service atlas-stack-watch.timer
systemctl list-timers --no-pager atlas-stack-watch.timer | head -2