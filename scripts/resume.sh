#!/bin/zsh
# Resume the OSS contribution engine after a pause: re-enables and reloads every com.stanleyshen.osc-* launchd job
# (dashboard included). Pausing (dashboard button or scripts/pause.sh) unloads them all and kills every process.
cd "$HOME/oss-contrib" || exit 1
"$HOME/oss-contrib/.venv/bin/python" -m osc.pause --resume
echo "dashboard: http://localhost:8791"
