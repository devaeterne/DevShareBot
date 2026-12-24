# Telegram Applicant Admin Panel

Independent, read-only Telethon admin panel for reviewing pending join requests and saving message drafts. It does **not** send messages, approve requests, or schedule campaigns.

## Run on existing Ubuntu VPS

```bash
cd /root/DevShareBot
python3 -m venv admin_panel/.venv
admin_panel/.venv/bin/pip install -r admin_panel/requirements.txt
cp admin_panel/.env.example admin_panel/.env
chmod 600 admin_panel/.env
# Set TG_API_ID and TG_API_HASH in admin_panel/.env
admin_panel/.venv/bin/uvicorn app:app --app-dir admin_panel --host 127.0.0.1 --port 8000
```

Use the already-authorized Telethon session via `TG_SESSION_PATH`. Do not run two Telethon processes against the same session simultaneously. Never commit session files, credentials, applicant exports, or databases.

From your local computer, open an SSH tunnel:

```bash
ssh -N -L 8000:127.0.0.1:8000 root@YOUR_VPS_IP
```

Visit http://localhost:8000. The panel is bound to loopback only and is **not** designed for direct public exposure. Keep SSH access restricted. The applicant table is a local snapshot; sync updates records but does not automatically delete entries no longer pending.

This panel is separate from the existing Docker bot; do not change its compose service.
