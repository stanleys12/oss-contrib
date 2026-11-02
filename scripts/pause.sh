#!/bin/zsh
# Full stop for the OSS contribution engine: kills every engine process and unloads + disables every launchd job.
cd "$HOME/oss-contrib" || exit 1
"$HOME/oss-contrib/.venv/bin/python" -m osc.pause --pause
