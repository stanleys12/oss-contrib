#!/bin/zsh
# PR follow-up (answers review feedback, pushes fixes). Scheduled by ~/Library/LaunchAgents/com.stanleyshen.osc-respond.plist
export PATH="$HOME/oss-contrib/.tools/node_modules/.bin:/opt/homebrew/bin:/usr/local/bin:$HOME/.nvm/versions/node/v22.23.3/bin:$HOME/.local/bin:$HOME/.cargo/bin:/usr/bin:/bin:/usr/sbin:/sbin:/Applications/Docker.app/Contents/Resources/bin"
export PYTHONPATH="$HOME/oss-contrib"
export HOME="$HOME"
cd "$HOME/oss-contrib" || exit 1
"$HOME/oss-contrib/.venv/bin/python" -m osc.pause --gate || exit 0   # "Pause builds" on the dashboard: skip this run
mkdir -p logs
exec /usr/bin/caffeinate -i -s "$HOME/oss-contrib/.venv/bin/python" -m osc.responder >> "logs/respond-$(date +%Y-%m).log" 2>&1
