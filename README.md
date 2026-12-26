# MAZARIA Réforme: cull-cow sales app

Sells urgent cull cows from Bergha, Khlot and Mograne to local butchers through sealed bids. It covers the whole process, from the cull decision to the cash in the bank, with the least room for price-fixing or internal corruption.

- **Android app** (this repo builds it on GitHub) for butchers, their pickup employees and farm staff. It shares the pickup person's live location in the background.
- **Web version** of the same screens at `https://reforme.mazaria.app`, for iPhone and PC users (board, supervisor).
- **Server** on the GEX45: `server.py` (API, screens, notifications, 30-second clock) on top of `engine.py` (all business rules, unchanged from the Telegram version).

The server decides what each person sees (cards, buttons, forms), so most changes need **no new app version**.

## 1. Server on the GEX45 (once, ~20 min)

1. DNS at Genious: an `A` record `reforme.mazaria.app` → the GEX45's IP address.
2. On the server (runs as a normal service on `127.0.0.1:8095`, no Docker needed):
   ```
   git clone https://github.com/lmayou/mazaria-cullcow-app /opt/reforme && cd /opt/reforme
   cp -n .env.example .env                 # then put APK_UPLOAD_TOKEN in it
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   mkdir -p data                           # Firebase key goes in data/firebase-service-account.json
   cp reforme.service /etc/systemd/system/ && systemctl daemon-reload && systemctl enable --now reforme
   curl -s localhost:8095/health
   ```
   Updates later: `cd /opt/reforme && git pull && systemctl restart reforme`. Logs: `journalctl -u reforme -f`.
3. Point `reforme.mazaria.app` (HTTPS) to `127.0.0.1:8095` in the reverse proxy already used for the other mazaria.app sites.
4. Create your owner login code: `cd /opt/reforme && .venv/bin/python server.py owner "Ayoub"`.
5. Open `https://reforme.mazaria.app` and type the code. In the menu, set **Today's price per kg** and record each **farm gate** (stand at the gate and tap 📍). Everyone else is added from the app (menu → Add staff / Add a butcher), and each person gets a 6-character code.

(Docker is also possible: `docker compose up -d --build`, port 8080.)

## 2. Android app (GitHub builds it)

Every change pushed to `main` builds a signed APK: **Actions** tab → latest run → artifact, and **Releases**.

Optional GitHub secrets (Settings → Secrets and variables → Actions):

| Secret | What it does |
|---|---|
| `SERVER_URL` | Server address if not `https://reforme.mazaria.app` |
| `APK_UPLOAD_TOKEN` | Same value as in the server's `.env`: each build is published at `https://reforme.mazaria.app/download`, the link you send butchers |
| `GOOGLE_SERVICES_JSON` | Contents of Firebase's `google-services.json`: turns on push notifications |
| `KEYSTORE_PASSWORD` | Lets you remove `android/keystore/password.txt` from the repo (recommended later) |

**Push notifications (Firebase, free):** console.firebase.google.com → new project "MAZARIA" → add an Android app with package `com.mazaria.cullcow` → download `google-services.json` and paste it into the `GOOGLE_SERVICES_JSON` secret. Then Project settings → Service accounts → Generate new private key → save it on the server as `data/firebase-service-account.json`. Without push, the app still refreshes every 30 s while open.

**Signing key:** `android/keystore/` holds the one key all versions are signed with, so updates install over the old app. Keep the repository private. Losing this key means everyone must uninstall and reinstall.

## 3. Installing on phones
- Android: open `https://reforme.mazaria.app/download`, install (allow "install from this source" once), open, type the code.
- iPhone / PC: open `https://reforme.mazaria.app` and type the code (no background location on iPhone).
- Pickup people: allow location **"All the time"** and notifications. Some brands (Xiaomi, Huawei, Oppo) also need battery saving turned off for the app.

## 4. Who does what
| Role | Main screens |
|---|---|
| Butcher | Cows to bid on (DH/kg, sealed), win → confirm, choose who collects, deposit, employees with CIN, claims with photos |
| Pickup employee | Assigned cow, live location (automatic), "slaughtered", death report |
| Farm manager | Post a cull cow (photos/videos), his farms' cows, no-show |
| Vet | Approve/refuse each cow (fitness, no drug withdrawal), check death/seizure evidence |
| Cashier | Expected pickups with ID, weight vs credit, payment + ticket photo, balances, deposit top-ups |
| Guard | Who is coming (name, CIN, plate) → Entered; paid cow → check ear tag → Exited (own farm) |
| Controller | Witness each loading, spot checks (own farms) |
| Supervisor | Cash per cashier, banking, deposits, all reports |
| Board | Read-only: every report, daily cash report, Sunday summary |
| Owner | Everything: butchers, staff, reserves, overrides, claim decisions |

Rules (agreed 8–14 Dec 2026): price per kg live weight on the farm weighbridge; 7+ months pregnant = 40 kg off; arrival within 1.5–2 h; payment before exit; death reported within 1 h of exit = carcass back + refund; seizure claims within 48 h with the abattoir certificate; deposit caps bids and loading; strikes → suspension.

## 5. Tests
```
pip install -r requirements.txt pytest && python -m pytest
```
`test_engine.py`: 19 rule scenarios. `test_server.py`: a full cycle through the API with one account per role.
