#!/bin/zsh
# Tier-1 daily goal keeper (>=1 PR a day in a flagship repo). Scheduled by ~/Library/LaunchAgents/com.stanleyshen.osc-tier1.plist
export PATH="$HOME/oss-contrib/.tools/node_modules/.bin:/opt/homebrew/bin:/usr/local/bin:$HOME/.nvm/versions/node/v22.23.3/bin:$HOME/.local/bin:$HOME/.cargo/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export PYTHONPATH="$HOME/oss-contrib"
export HOME="$HOME"
cd "$HOME/oss-contrib" || exit 1
"$HOME/oss-contrib/.venv/bin/python" -m osc.pause --gate || exit 0   # "Pause builds" on the dashboard: skip this run
mkdir -p logs
exec /usr/bin/caffeinate -i -s "$HOME/oss-contrib/.venv/bin/python" -m osc.tier1 >> "logs/daily-$(date +%Y-%m-%d).log" 2>&1
