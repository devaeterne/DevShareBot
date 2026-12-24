import csv
import html
import io
import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import timezone
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from telethon import TelegramClient, functions, types, utils

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
DB = ROOT / "applicants.sqlite3"
SESSION = os.getenv("TG_SESSION_PATH", str(ROOT / "user_session"))
GROUP_ID = int(os.getenv("TG_GROUP_ID", "0"))


def connect():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


@asynccontextmanager
async def lifespan(app):
    with connect() as db:
        db.execute("CREATE TABLE IF NOT EXISTS applicants (id INTEGER PRIMARY KEY, name TEXT, username TEXT, applied_at TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS drafts (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL)")
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)


def safe(value):
    return html.escape(str(value or ""), quote=True)


@app.get("/", response_class=HTMLResponse)
def index(q: str = ""):
    with connect() as db:
        count = db.execute("SELECT COUNT(*) FROM applicants").fetchone()[0]
        rows = db.execute(
            "SELECT * FROM applicants WHERE name LIKE ? OR username LIKE ? OR CAST(id AS TEXT) LIKE ? ORDER BY applied_at DESC LIMIT 500",
            (f"%{q}%",) * 3,
        ).fetchall()
        drafts = db.execute("SELECT id,body FROM drafts ORDER BY id DESC LIMIT 5").fetchall()
    table_rows = "".join(
        f"<tr><td>{r['id']}</td><td>{safe(r['name'])}</td><td>{safe(r['username'])}</td><td>{safe(r['applied_at'])}</td></tr>"
        for r in rows
    )
    recent = "".join(f"<p>#{r['id']}: {safe(r['body'][:150])}</p>" for r in drafts)
    return HTMLResponse(f"""<!doctype html><html lang="tr"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Telegram Başvuru Paneli</title>
    <style>body{{font:15px system-ui;background:#101827;color:#eef;margin:0}}
    main{{max-width:1100px;margin:auto;padding:24px}}section{{background:#1b2940;padding:20px;border-radius:12px;margin:18px 0}}
    input,textarea,button{{font:inherit;padding:10px;border-radius:7px}}button{{background:#4078e8;color:white;border:0;cursor:pointer}}
    input,textarea{{background:#111e31;color:white;border:1px solid #566}}table{{border-collapse:collapse;width:100%}}
    td,th{{padding:9px;border-bottom:1px solid #40506a;text-align:left}}a{{color:#a9caff}}
    </style><main><h1>Telegram Başvuru Paneli</h1>
    <p>Grup: {GROUP_ID} · Kayıt: {count} · Mesaj gönderimi kapalı</p>
    <section><form method="post" action="/sync"><button>Başvuruları Telegram'dan yenile</button></form></section>
    <section><h2>Başvurular</h2><form action="/"><input name="q" value="{safe(q)}" placeholder="Ad, kullanıcı adı, ID"><button>Ara</button>
    <a href="/export.csv">CSV indir</a></form><div style="overflow:auto"><table><tr><th>ID</th><th>Ad</th><th>Kullanıcı adı</th><th>Başvuru (UTC)</th></tr>{table_rows}</table></div></section>
    <section><h2>Mesaj taslakları</h2><form method="post" action="/draft">
    <textarea name="body" required maxlength="4096" rows="4" style="width:90%" placeholder="Mesaj taslağı"></textarea>
    <p><button>Taslağı kaydet (gönderme)</button></p></form>{recent}</section></main></html>""")


@app.post("/sync")
async def sync():
    api_id, api_hash = os.getenv("TG_API_ID"), os.getenv("TG_API_HASH")
    if not api_id or not api_hash or not GROUP_ID:
        raise HTTPException(400, "TG_API_ID, TG_API_HASH ve TG_GROUP_ID gerekli")
    records = []
    seen = set()
    async with TelegramClient(SESSION, int(api_id), api_hash) as client:
        if not await client.is_user_authorized():
            raise HTTPException(401, "Telegram oturumu yetkili değil")
        peer = await client.get_input_entity(GROUP_ID)
        offset_date = None
        offset_user = types.InputUserEmpty()
        for _ in range(100):
            result = await client(functions.messages.GetChatInviteImportersRequest(
                peer=peer, requested=True, link=None, q=None,
                offset_date=offset_date, offset_user=offset_user, limit=100))
            if not result.importers:
                break
            users = {u.id: u for u in result.users}
            for item in result.importers:
                if item.user_id in seen:
                    continue
                seen.add(item.user_id)
                user = users.get(item.user_id)
                records.append((item.user_id, utils.get_display_name(user) if user else "",
                                user.username if user else "", item.date.astimezone(timezone.utc).isoformat()))
            last = result.importers[-1]
            if last.user_id not in users:
                break
            offset_date = last.date
            offset_user = utils.get_input_user(users[last.user_id])
    with connect() as db:
        db.executemany(
            "INSERT INTO applicants(id,name,username,applied_at) VALUES(?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name,username=excluded.username,applied_at=excluded.applied_at",
            records)
    return RedirectResponse("/", status_code=303)


@app.get("/export.csv")
def export_csv():
    with connect() as db:
        rows = db.execute("SELECT id,name,username,applied_at FROM applicants ORDER BY applied_at DESC").fetchall()
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(["id", "name", "username", "applied_at"])
    writer.writerows(tuple(r) for r in rows)
    return StreamingResponse(iter([stream.getvalue()]), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": 'attachment; filename="applicants.csv"'})


@app.post("/draft")
def save_draft(body: str = Form(...)):
    with connect() as db:
        db.execute("INSERT INTO drafts(body) VALUES(?)", (body,))
    return RedirectResponse("/", status_code=303)
