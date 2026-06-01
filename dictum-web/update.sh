#!/bin/bash
# update.sh — Run this to deploy code changes
# Usage: bash update.sh
# Run from: /home/ubuntu/dictum-web

set -e

echo "Pulling latest code..."
git pull origin main

echo "Updating Python deps..."
pip3 install --break-system-packages -r dictum-web/requirements.txt -q

echo "Restarting server..."
sudo systemctl restart dictum

echo "Done — checking status..."
sleep 2
sudo systemctl status dictum --no-pager | head -10

echo ""
echo "Tail logs with: sudo journalctl -u dictum -f"
