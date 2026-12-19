# NEELDESK runbook

Commands: use `.\neeldesk.ps1` (Windows PowerShell) or `./neeldesk.sh` (Linux) wherever `neeldesk` appears.
Windows: if scripts are disabled, prefix with `powershell -ExecutionPolicy Bypass -File`.

## 0. Know the risk

**The most that can be lost is the whole balance the API key can trade.** There are no loss limits by design;
the agent chooses size and leverage up to the exchange maximum. Gaps can fill worse than the stop.

- Use a **dedicated sub-account** with only the money you can afford to lose. Do not run NEELDESK on the same
  account where you trade by hand: in one-way mode a manual position and a bot position on the same symbol
  merge. NEELDESK marks any position or order it did not create (client ID prefix and instance ID) as FOREIGN,
  shows it, counts its exposure, never trades that symbol and never touches it.
- API key: **Futures trading only, Enable Withdrawals OFF, restricted to your server's IP**. `preflight`
  fails when withdrawals are enabled and warns when no IP whitelist is set (demo and testnet cannot report
  restrictions, so there it only warns).
- If the machine is off, asleep or offline, **the agent stops trading but the exchange stops stay in place**.
  Nothing manages the position (no trailing, no take-profit changes) until it is back.

## 1. Choosing where to run

| | VPS (recommended for LIVE) | Home PC |
|---|---|---|
| IP address | static, can be whitelisted | usually changes, **breaks the key's IP whitelist** |
| Uptime | always on | stops when the PC sleeps or reboots |
| Region | pick one Binance Futures serves | depends on your country |

For LIVE use a VPS in a region Binance Futures serves (**not the United States** or another blocked region; HTTP 451
means blocked) and close to Binance's servers (Tokyo, Singapore or Frankfurt are common choices). A home PC is fine
for PAPER and demo.

## 2. Linux VPS (Ubuntu 22.04 / 24.04)

The repository is private; see "Get the code onto your PC or VPS" in README.md for the read-only deploy key that fits a VPS.


```bash
# as a normal user with sudo, not root
sudo apt update && sudo apt install -y git python3.12 python3.12-venv postgresql nodejs npm chrony ufw
git clone https://github.com/mainnetwallet/neeldesk-agent.git neeldesk && cd neeldesk
./neeldesk.sh setup
```

**Time sync.** Signed requests fail when the clock drifts by more than `RECV_WINDOW` (5 s). `chrony` is installed
above: `chronyc tracking` should show an offset well under one second. `preflight` also measures the offset
against Binance's server time.

**Firewall.** Nothing needs to be open to the internet except SSH (and 80/443 if you use Caddy).

```bash
sudo ufw default deny incoming && sudo ufw default allow outgoing
sudo ufw allow OpenSSH
sudo ufw enable
```

**Start at boot and restart after a crash.**

```bash
./neeldesk.sh install-service          # installs a systemd unit; needs sudo
sudo systemctl enable --now neeldesk
journalctl -u neeldesk -f
```

The program also restarts itself after a crash with growing delays (2 s up to 5 min) and alerts on the third crash in a row.
Exit code 3 (another instance is running) and 4 (configuration error) are not restarted.

**Dashboard access.** It listens on `127.0.0.1:8420`. Either use an SSH tunnel, or put Caddy in front:

```
# /etc/caddy/Caddyfile
desk.example.com {
    reverse_proxy 127.0.0.1:8420
}
```

then set `COOKIE_SECURE=true` in `.env` and restart. Never expose port 8420 itself or use plain HTTP over
the internet. Binding `DASHBOARD_HOST` to anything other than loopback is refused unless a password is set.

**File permissions.** `.env` is created with mode 600: `ls -l .env` should show `-rw-------`.

## 3. Windows

```powershell
winget install -e --id Python.Python.3.12
winget install -e --id OpenJS.NodeJS.LTS
winget install -e --id PostgreSQL.PostgreSQL.16
git clone https://github.com/mainnetwallet/neeldesk-agent.git neeldesk
cd neeldesk
powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 setup
powershell -ExecutionPolicy Bypass -File .\neeldesk.ps1 start
```

- **Time sync:** `w32tm /query /status`; if it is not syncing, `w32tm /resync` (Administrator). Settings → Time & language → Sync now.
- **Firewall:** Windows Defender Firewall blocks inbound connections by default; leave it that way. Do not open 8420.
- **Auto-start:** in an Administrator PowerShell, `.\neeldesk.ps1 install-service` creates the scheduled task `NEELDESK`
  (starts at boot, restarts on failure). `schtasks /Run /TN NEELDESK` starts it now; `.\neeldesk.ps1 install-service --uninstall` removes it.
- **Sleep:** set Power & sleep to "Never" while it runs, or accept that it stops managing positions while asleep.
- **`.env` permissions:** `icacls .env /inheritance:r /grant:r "$($env:USERNAME):(R,W)"` leaves only your account with access.
- **Paths with spaces** work; quote them as usual.

## 4. Health check and uptime alert

`GET /api/health` needs no login and returns `{"ok":true,"db":true,"feed_connected":true,"feed_age_s":0.4,"kill":"off","live_on":false,"reconciled":true,...}`.
`ok` is false when the database is unreachable. Check it with `neeldesk status` or from outside:

```bash
curl -fsS http://127.0.0.1:8420/api/health
```

**External uptime alert.** An alert from the machine itself cannot fire when the machine is dead. Add an
external monitor (UptimeRobot, Better Stack, healthchecks.io) that requests the health URL through your HTTPS
address every minute and notifies you by phone. With an SSH-tunnel-only setup, use a cron job that pings
a healthchecks.io URL only when `curl` succeeds and `ok` is true:

```cron
* * * * * curl -fsS --max-time 10 http://127.0.0.1:8420/api/health | grep -q '"ok":true' && curl -fsS https://hc-ping.com/<your-uuid> >/dev/null
```

Telegram alerts (set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_CHAT_IDS`) cover every WARNING and CRITICAL event (a stop that could not
be placed, a close that failed, a missing position, a foreign instance, a margin call, a key with withdrawals enabled, an AI model check
failure, kill-switch activation and result), every trade event, and crash loops. A silent feed shows only on the dashboard, so use the uptime alert for that. Messages from any chat ID not on the list are ignored.

## 5. Backups and restore

Backups are `pg_dump` output, encrypted with AES-256-GCM using a key derived from `BACKUP_PASSPHRASE` (scrypt).
A secrets scan refuses to write a backup that contains an API key or password pattern. Secrets are never stored in the
database, so a backup does not contain credentials. The last `BACKUP_KEEP` (default 14) are kept.

```bash
./neeldesk.sh backup                      # writes backups/neeldesk-YYYYMMDD-HHMMSS-mmm.ndbk
./neeldesk.sh restore backups/FILE.ndbk --into postgresql://user:pass@localhost/neeldesk_check
```

**Test the restore** into a scratch database once after setup and after every upgrade. `restore` decrypts, loads, and
checks the file's checksum and the restored data (row counts per collection against the backup, no book and symbol with two active trades, the unique index present). A wrong passphrase or a damaged
file fails with a clear message and changes nothing. Without `--into` it would overwrite the configured database, so it refuses unless you add `--yes`, and refuses while
NEELDESK is running. Stop NEELDESK first.

**Schedule it.**

```cron
# Linux: every day at 03:15, written by the user that runs NEELDESK
15 3 * * * cd /home/USER/neeldesk && ./neeldesk.sh backup >> logs/backup.log 2>&1
```

```powershell
# Windows (normal PowerShell): every day at 03:15
$a = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$PWD\neeldesk.ps1`" backup" -WorkingDirectory $PWD
$t = New-ScheduledTaskTrigger -Daily -At 3:15am
Register-ScheduledTask -TaskName "NEELDESK backup" -Action $a -Trigger $t
```

Copy the backup folder off the machine (another disk, object storage, `rclone`). Keep `BACKUP_PASSPHRASE` somewhere
other than the same machine: losing it makes every backup unreadable.

## 6. Daily operation

- Open the Desk. A grey panel with an age means that feed is stale; new entries are blocked while data is older than `DATA_MAX_AGE_S`.
- The persistent banner shows LIVE when it is on. The reconciliation ledger (LIVE) must show a difference near zero; a flagged difference means
  trades, fees, funding or transfers do not add up to the exchange equity: investigate before trusting any LIVE figure.
- **Pause** stops new entries and keeps managing positions. **Kill switch** stops entries, switches LIVE off and closes every NEELDESK position with
  reduce-only orders, retrying until the exchange shows each one flat. Its status is saved (`CLOSING`, `FLAT_VERIFIED`, `FAILED_PROTECTED`,
  `FAILED_UNPROTECTED`) and it resumes after a restart. Resetting it needs your password.
- From a terminal, `neeldesk kill` does the same without the dashboard. Telegram `/closeall` asks you to reply `confirm` within 60 seconds.
- Upgrades: `git pull`, `./neeldesk.sh setup` (idempotent: reinstalls locked dependencies, rebuilds the dashboard, applies migrations),
  `./neeldesk.sh restart`, then `preflight`. A code change invalidates the preflight result.

## 7. When something goes wrong

| Symptom | What to do |
|---|---|
| `CRITICAL` alert: protection failed | The position is closed by a reduce-only order automatically. Check the exchange: if `FAILED_UNPROTECTED` appears, close the position by hand on Binance now, then investigate. |
| Kill switch ends `FAILED_UNPROTECTED` | At least one position could not be verified flat. Close it by hand on Binance. |
| HTTP 418/429 | The program backs off. Repeated 418 means an IP ban: stop, wait, look for loops in `logs/`. |
| HTTP 451 | Your server's region is blocked by Binance. Move to a different region. |
| Signature or timestamp errors | Clock drift. Fix time sync (section 2 or 3). |
| Will not start: "already running" (exit 3) | Another instance holds the lock. `neeldesk status`, `neeldesk stop`; after a crash the lock file is released by the OS. |
| Will not start: configuration error (exit 4) | Read the message; `.env` is missing something or binds to a non-loopback address without a password. |
| Database unreachable | `/api/health` shows `ok:false`. Start PostgreSQL. Trading entries are blocked; exchange stops remain. |
| Dashboard login locked | Five wrong passwords in 5 minutes lock the login for 15 minutes. `neeldesk set-password` resets the password. |
| Feed stale | Panels grey with an age. Reconnects are automatic. If it lasts, check the network and Binance status. |

After any outage, on start the program reconciles with the exchange (the exchange is the source of truth), re-attaches stops,
and cleans orphan NEELDESK orders. Positions and orders it did not create are left alone.

## 8. Before LIVE: checklist

1. At least several weeks of PAPER, read the Performance page; compare AGENT with the S0–S4 shadow books after costs and AI cost.
2. Dedicated sub-account, funded with money you accept losing entirely.
3. API key: Futures only, withdrawals off, IP whitelist set to the VPS address.
4. `NEELDESK_ENV=prod`, `ALLOW_LIVE=true`, Telegram and uptime alerts working, backup restored once in a test.
5. `neeldesk preflight` passes (read-only; it never places an order on mainnet).
6. Switch LIVE on in the dashboard; re-enter your password; read the dialog.
7. Start with a first day of watching it. Know where the kill switch is.
