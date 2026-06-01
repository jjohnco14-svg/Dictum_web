#!/bin/bash
# setup.sh — Run this ONCE on a fresh Oracle Cloud Ubuntu 22.04 ARM64 instance
# Usage: bash setup.sh
# Time:  ~5 minutes

set -e  # exit on any error

echo "=== Dictum Oracle Cloud Setup ==="
echo ""

# ── 1. System packages ────────────────────────────────────────────────────
echo "[1/6] Installing system packages..."
sudo apt-get update -qq
sudo apt-get install -y --no-install-recommends \
    python3 python3-pip python3-venv \
    gcc g++ make \
    gcc-aarch64-linux-gnu \
    gcc-riscv64-linux-gnu \
    qemu-user \
    libcurl4-openssl-dev libssl-dev \
    git curl ca-certificates \
    iptables-persistent \
    > /dev/null 2>&1
echo "    done"

# ── 2. Python deps ────────────────────────────────────────────────────────
echo "[2/6] Installing Python dependencies..."
cd /home/ubuntu/dictum-web
pip3 install --break-system-packages -r dictum-web/requirements.txt -q
echo "    done"

# ── 3. Data directory ─────────────────────────────────────────────────────
echo "[3/6] Creating data directory..."
mkdir -p /home/ubuntu/data
chmod 755 /home/ubuntu/data
echo "    done"

# ── 4. Firewall ───────────────────────────────────────────────────────────
echo "[4/6] Opening firewall ports 80, 443, 8080..."
sudo iptables -I INPUT -p tcp --dport 80   -j ACCEPT 2>/dev/null || true
sudo iptables -I INPUT -p tcp --dport 443  -j ACCEPT 2>/dev/null || true
sudo iptables -I INPUT -p tcp --dport 8080 -j ACCEPT 2>/dev/null || true
sudo sh -c "iptables-save > /etc/iptables/rules.v4" 2>/dev/null || true
echo "    done"

# ── 5. Systemd service ────────────────────────────────────────────────────
echo "[5/6] Installing systemd service..."
sudo cp /home/ubuntu/dictum-web/dictum-web/dictum.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable dictum
echo "    done"

# ── 6. cloudflared ───────────────────────────────────────────────────────
echo "[6/6] Installing cloudflared (HTTPS tunnel)..."
curl -sL https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64 \
    -o /tmp/cloudflared
sudo mv /tmp/cloudflared /usr/local/bin/cloudflared
sudo chmod +x /usr/local/bin/cloudflared
echo "    done"

echo ""
echo "=== Setup complete ==="
echo ""
echo "Next steps:"
echo "  1. Edit /home/ubuntu/dictum-web/.env with your real values"
echo "  2. sudo systemctl start dictum"
echo "  3. sudo systemctl status dictum"
echo "  4. cloudflared tunnel --url http://localhost:8080"
echo "     (copy the https://xxxx.trycloudflare.com URL)"
