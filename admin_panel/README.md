# Telegram Applicant Admin Panel

Independent Telethon message console: pending join requests, drafts, CSV export, test messages to Saved Messages, consent capture from incoming private messages, and opt-in-only scheduled delivery (15 or 20 recipients per 15-minute interval). It does not approve join requests.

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

Visit http://localhost:8000. The panel is bound to loopback only and is **not** designed for direct public exposure. Keep SSH access restricted. The applicant table is a local snapshot; sync updates records but does not automatically delete entries no longer pending. Consent is granted only when a user sends ONAY in a private Telegram chat with the connected account, and revoked by İPTAL/IPTAL. Do not infer consent from group join requests. Campaigns default to paused after restart. FloodWait pauses campaigns; other failures are logged without automatic retries. The test action sends only to Saved Messages. Keep one Uvicorn worker; do not run a second Telethon client against the same session.

This panel is separate from the existing Docker bot; do not change its compose service.

## Message center v3

The sidebar uses real server-rendered views: Dashboard, Applicants, Composer, Test Center, Campaigns, and History. The Composer accepts optional JPEG/PNG/WEBP attachments (max 10 MiB), stores them in ignored `admin_panel/uploads/` with restrictive permissions, and offers a browser preview. Test sends text or media only to the connected account's Saved Messages. Draft media is also used in explicitly started, opt-in-only campaigns. Campaigns always start paused after a process restart. Use only one Uvicorn worker. Keep access through SSH tunnel only; do not expose this application on a public interface. Uploaded files and SQLite databases must be backed up separately and never committed to the public repository.

If you previously applied a local hotfix to `admin_panel/app.py`, stash that file before pulling the corrected GitHub version: `git stash push -m 'local app hotfix' -- admin_panel/app.py` then `git pull --ff-only origin main`.
