#!/bin/sh
# Run on the Pi from the webapp folder:  sudo sh ~/webapp/deploy/install.sh
# - starts the dashboard on boot and restarts it if it crashes (replaces the manual tmux session)
# - installs earlyoom so running out of RAM kills a tag job instead of freezing the Pi
set -e
cd "$(dirname "$0")"

install -m 644 musicsync-webapp.service /etc/systemd/system/musicsync-webapp.service

apt-get install -y earlyoom
# Act when free RAM and free swap both drop below 10%. The tagger worker and its beets children
# set oom_score_adj=1000, so they are picked first; never touch init/systemd/sshd.
cat > /etc/default/earlyoom <<'EOF'
EARLYOOM_ARGS="-m 10 -s 10 -r 3600 --avoid ^(init|systemd|sshd|sshd-session)$"
EOF

# Hand the dashboard over from the manual tmux session to systemd
su pi -c 'tmux kill-session -t webapp' 2>/dev/null || true

systemctl daemon-reload
systemctl enable --now earlyoom
systemctl enable --now musicsync-webapp

echo
systemctl --no-pager --lines=0 status earlyoom musicsync-webapp | grep -E "●|Active:"
echo "Dashboard logs: journalctl -u musicsync-webapp -f"
