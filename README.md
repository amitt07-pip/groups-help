# groups-help

Telegram control bot that drives several userbot accounts (Telethon). On `/post`, every logged-in account sends one random text ad to a group you own, `GAP_SECONDS` (default 60) apart, then the round stops.

## Setup

```bash
cd /root && git clone https://github.com/amitt07-pip/groups-help && cd groups-help
python3 -m venv venv && venv/bin/pip install -r requirements.txt
cp .env.example .env   # fill BOT_TOKEN, API_ID, API_HASH, ADMIN_IDS
cp groupshelp.service /etc/systemd/system/ && systemctl daemon-reload && systemctl enable --now groupshelp
journalctl -u groupshelp -f
```

## Use (only in the control chat `CONTROL_CHAT_ID`, silent everywhere else)

`/post` is free for everyone in the control chat; all other commands are admins only.

Make the bot **admin in the control chat** (so it sees replies and can delete login codes/passwords).

1. `/addaccount` – the bot sends a QR code; scan it with the account (Telegram app → Settings → Devices → Link Desktop Device). It refreshes by itself for 5 minutes. If the account has 2FA, reply with the password (the bot deletes it). The QR is deleted once used.
2. `/addad` – reply with the ad text (formatting kept).
3. Add the bot as admin to the target group, then `/addgroup <chat id>` in the control chat. The bot must be admin there; it detects the group owner itself and shows it in `/groups` (the owner gets no bot commands unless in `ADMIN_IDS`). Accounts that aren't members join via the bot's invite link. After saving, the bot leaves the group so members don't see it (for private groups the online accounts join first; accounts added later must join themselves). On every restart the bot also leaves any saved group it is still in.
4. `/post` – tap the group button (topic groups then show General + each open topic); progress is shown live.

Also: `/accounts`, `/delaccount <id>`, `/ads`, `/delad <id>`, `/groups`, `/delgroup <id>`, `/cancel`.

## Keeping accounts healthy

- Use real, aged accounts with 2FA; log each in once and keep the session.
- The bot obeys Telegram's flood waits; an account that gets `PeerFlood` is skipped – rest it.
- Session strings are stored in `groupshelp.db` (file mode 600). Keep it private; anyone with it controls those accounts.
