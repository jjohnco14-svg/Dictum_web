# Dictum — Oracle Cloud Free Tier Deployment

No credit card required (GCash virtual Visa works for verification).
Permanent free tier — 2 ARM64 cores, 12GB RAM, 50GB disk, never expires.

---

## Accounts to create first (~30 min total)

### A. Oracle Cloud
1. cloud.oracle.com → Sign Up
2. Home region: **ap-singapore-1** — cannot change later, pick Singapore
3. Payment verification: use GCash virtual Visa (Settings → Profile → Virtual Card)
   Oracle does a $1 hold that reverses in 3-5 days, never charges on free tier
4. Complete email verification and wait for account activation (~5 min)

### B. Turso (persistent database)
1. turso.tech → Sign Up with GitHub
2. Create database → name: `dictum-db` → region: `sin` → Create
3. Click the database → Generate Token → copy token
4. Copy the Database URL: `libsql://dictum-db-yourname.turso.io`
5. Save both values

### C. Google OAuth
1. console.cloud.google.com → New Project → name: `dictum`
2. APIs & Services → OAuth consent screen → External → App name: Dictum → Save
3. Credentials → Create → OAuth 2.0 Client ID → Web application
4. Authorized redirect URIs — you'll add the real URL after you get your cloudflared tunnel
   For now add: `http://localhost:8080/api/auth/google/callback`
5. Copy Client ID and Client Secret

### D. Stripe
1. stripe.com → Create account → stay in Test mode
2. Products → Add product → "Dictum Pro" → $20/month recurring → Save
3. Copy the `price_...` ID
4. Developers → API keys → copy `sk_test_...`

### E. GitHub
1. Create a new private repo named `dictum-web`
2. You'll push the code in Step 2

---

## Step 1 — Push code to GitHub

On your local machine, unzip Dictumc-deploy-final and run:

```bash
cd Dictumc-deploy-final
git init
git add .
git commit -m "initial"
git branch -M main
git remote add origin https://github.com/YOUR_USERNAME/dictum-web.git
git push -u origin main
```

---

## Step 2 — Create the Oracle VM

1. Oracle Console → Compute → Instances → **Create Instance**
2. Name: `dictum-server`
3. Click **Edit** next to Image and shape:
   - Image: **Canonical Ubuntu 22.04**
   - Shape series: **Ampere**
   - Shape: `VM.Standard.A1.Flex`
   - OCPUs: `2` | Memory: `12 GB`
   - Click Select shape
4. Under **Add SSH keys** → **Generate a key pair for me**
   - Download both files — save `ssh-key-XXXXX.key` somewhere safe
5. Boot volume size: `50 GB`
6. Click **Create** — wait ~2 min until status shows **Running**
7. Copy the **Public IP address** from the instance page

---

## Step 3 — Open firewall on Oracle

Oracle has a cloud-level firewall that blocks everything by default.

1. On the instance page, scroll down to **Primary VNIC** → click the **Subnet** link
2. Click **Default Security List**
3. Click **Add Ingress Rules** — add these three rules one at a time:

| Source CIDR | Protocol | Port |
|---|---|---|
| 0.0.0.0/0 | TCP | 80 |
| 0.0.0.0/0 | TCP | 443 |
| 0.0.0.0/0 | TCP | 8080 |

4. Click **Add Ingress Rules** after each one

---

## Step 4 — SSH into the server

**Mac/Linux:**
```bash
chmod 400 ~/Downloads/ssh-key-XXXXX.key
ssh -i ~/Downloads/ssh-key-XXXXX.key ubuntu@YOUR_PUBLIC_IP
```

**Windows PowerShell:**
```powershell
ssh -i C:\Users\YOU\Downloads\ssh-key-XXXXX.key ubuntu@YOUR_PUBLIC_IP
```

You're now inside the Oracle server. All commands from here run on the server.

---

## Step 5 — Clone your code

```bash
git clone https://github.com/YOUR_USERNAME/dictum-web.git
cd dictum-web
```

---

## Step 6 — Run setup

This installs all system packages, Python deps, firewall rules, and the systemd service:

```bash
bash dictum-web/setup.sh
```

Takes about 4-5 minutes. You'll see progress for each step.

---

## Step 7 — Create your .env file

```bash
cp dictum-web/.env.example dictum-web/.env
nano dictum-web/.env
```

You're now in a text editor. Fill in your values:

- `JWT_SECRET` — generate one right now:
  ```bash
  python3 -c "import secrets; print(secrets.token_hex(32))"
  ```
  Copy the output and paste it

- `GOOGLE_CLIENT_ID` — from Step 0C
- `GOOGLE_CLIENT_SECRET` — from Step 0C
- `STRIPE_SECRET_KEY` — from Step 0D
- `STRIPE_PRICE_ID` — from Step 0D
- `TURSO_URL` — from Step 0B
- `TURSO_TOKEN` — from Step 0B
- Leave `APP_BASE_URL` and `STRIPE_WEBHOOK_SECRET` blank for now — you fill these in Step 8

Save and exit: **Ctrl+X** → **Y** → **Enter**

---

## Step 8 — Start the server and get your HTTPS URL

**Start the server:**
```bash
sudo systemctl start dictum
sudo systemctl status dictum
```

You should see `Active: active (running)`. If not, check logs:
```bash
sudo journalctl -u dictum -n 50
```

**Get your public HTTPS URL:**
```bash
cloudflared tunnel --url http://localhost:8080
```

Wait about 10 seconds. It prints something like:
```
+--------------------------------------------------------------------------------------------+
|  Your quick Tunnel has been created! Visit it at (it may take some time to be reachable):  |
|  https://random-words-here.trycloudflare.com                                               |
+--------------------------------------------------------------------------------------------+
```

Copy that URL. **Leave this terminal open** — closing it kills the tunnel.

Open a second SSH session (new terminal window, same SSH command) for the next steps.

---

## Step 9 — Update your config with the real URL

In the second terminal:

```bash
nano /home/ubuntu/dictum-web/dictum-web/.env
```

Update `APP_BASE_URL` with your cloudflared URL:
```
APP_BASE_URL=https://random-words-here.trycloudflare.com
```

Save (Ctrl+X → Y → Enter), then restart:
```bash
sudo systemctl restart dictum
```

---

## Step 10 — Update Google OAuth redirect URI

1. Go back to **console.cloud.google.com**
2. APIs & Services → Credentials → click your OAuth 2.0 Client ID
3. Under **Authorized redirect URIs** → Add URI:
   ```
   https://random-words-here.trycloudflare.com/api/auth/google/callback
   ```
4. Click **Save**

---

## Step 11 — Test Google login

Open `https://random-words-here.trycloudflare.com` in your browser.

Click **Sign in with Google**. It should complete and bring you back to Dictum with your avatar in the top-right corner.

---

## Step 12 — Register Stripe webhook

**Install Stripe CLI on the Oracle server:**
```bash
curl -sL https://github.com/stripe/stripe-cli/releases/latest/download/stripe_linux_arm64.tar.gz \
  | tar -xz -C /tmp
sudo mv /tmp/stripe /usr/local/bin/stripe
```

**Get the webhook secret:**
```bash
stripe login
stripe listen --forward-to https://random-words-here.trycloudflare.com/api/payments/webhook
```

Copy the `whsec_...` it prints.

**Update .env:**
```bash
nano /home/ubuntu/dictum-web/dictum-web/.env
# Add: STRIPE_WEBHOOK_SECRET=whsec_YOUR_SECRET
```

Restart:
```bash
sudo systemctl restart dictum
```

**Register permanently in Stripe Dashboard:**
1. stripe.com → Developers → Webhooks → **Add endpoint**
2. URL: `https://random-words-here.trycloudflare.com/api/payments/webhook`
3. Events:
   - `checkout.session.completed`
   - `customer.subscription.created`
   - `customer.subscription.updated`
   - `customer.subscription.deleted`
   - `invoice.payment_succeeded`
   - `invoice.payment_failed`
4. Click **Add endpoint**
5. Click **Reveal** on the signing secret → copy it
6. Update `.env` with the dashboard secret (different from CLI secret):
   ```bash
   nano dictum-web/.env   # update STRIPE_WEBHOOK_SECRET
   sudo systemctl restart dictum
   ```

---

## Step 13 — Test everything

```bash
# Health check
curl https://random-words-here.trycloudflare.com/api/health
# Should return: {"status":"ok",...}
```

1. **Google login** — Sign in with Google on the landing page
2. **Payment** — Click Upgrade → use test card `4242 4242 4242 4242` exp `12/34` cvv `123`
3. **Data persists** — Save a program, close browser, reopen → still there (Turso)
4. **QEMU** — Generate a program as Pro user, click ARM64 target, click Run

---

## Making the cloudflared tunnel permanent

The `cloudflared tunnel --url` command is temporary — it dies when you close the terminal. To make it survive reboots:

```bash
# Create a tunnel service
sudo tee /etc/systemd/system/cloudflared.service << 'EOF'
[Unit]
Description=Cloudflare Tunnel
After=network.target

[Service]
Type=simple
User=ubuntu
ExecStart=/usr/local/bin/cloudflared tunnel --url http://localhost:8080 --no-autoupdate
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
