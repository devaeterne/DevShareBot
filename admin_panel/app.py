import csv
import html
import io
import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv
from fastapi import FastAPI, Form, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from telethon import TelegramClient, events, functions, types, utils
from telethon.errors import FloodWaitError

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
DB = ROOT / "applicants.sqlite3"
SESSION = os.getenv("TG_SESSION_PATH", str(ROOT / "user_session"))
GROUP_ID = int(os.getenv("TG_GROUP_ID", "0"))
client = None
scheduler = AsyncIOScheduler(timezone="UTC")


def dbconn():
    db = sqlite3.connect(DB)
    db.row_factory = sqlite3.Row
    return db


def esc(value):
    return html.escape(str(value or ""), quote=True)


def setting(db, name, fallback=""):
    row = db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
    return row["value"] if row else fallback


def save_setting(db, name, value):
    db.execute("INSERT INTO settings(name,value) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value", (name, str(value)))


def log(db, user_id, outcome, details):
    db.execute("INSERT INTO history(user_id,outcome,details,created_at) VALUES(?,?,?,?)",
               (user_id, outcome, details[:250], datetime.now(timezone.utc).isoformat()))


async def scheduled_delivery():
    if not client or not client.is_connected():
        return
    with dbconn() as db:
        if setting(db, "enabled", "0") != "1":
            return
        limit = max(1, min(20, int(setting(db, "batch", "15"))))
        draft_id = setting(db, "active_draft")
        draft = db.execute("SELECT body FROM drafts WHERE id=?", (draft_id,)).fetchone()
        if not draft:
            return
        targets = db.execute(
            "SELECT a.id FROM applicants a JOIN consent c ON c.user_id=a.id "
            "WHERE c.active=1 AND NOT EXISTS "
            "(SELECT 1 FROM history h WHERE h.user_id=a.id AND h.outcome='sent' AND h.details=?) "
            "ORDER BY a.applied_at LIMIT ?", (f"draft:{draft_id}", limit)).fetchall()
    for target in targets:
        uid = target["id"]
        try:
            await client.send_message(uid, draft["body"])
            with dbconn() as db:
                log(db, uid, "sent", f"draft:{draft_id}")
        except FloodWaitError as e:
            with dbconn() as db:
                log(db, uid, "flood_wait", f"Telegram requested {e.seconds}s wait; campaign paused")
                save_setting(db, "enabled", "0")
            break
        except Exception as e:
            with dbconn() as db:
                log(db, uid, "failed", type(e).__name__)
            # Never retry failures automatically; they require manual review.


@asynccontextmanager
async def lifespan(app):
    global client
    with dbconn() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS applicants (id INTEGER PRIMARY KEY, name TEXT, username TEXT, applied_at TEXT);
        CREATE TABLE IF NOT EXISTS drafts (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS consent (user_id INTEGER PRIMARY KEY, active INTEGER NOT NULL, received_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS history (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, outcome TEXT, details TEXT, created_at TEXT);
        """)
        # Safety: campaigns remain paused after every restart.
        save_setting(db, "enabled", "0")
    api_id, api_hash = os.getenv("TG_API_ID"), os.getenv("TG_API_HASH")
    if api_id and api_hash:
        client = TelegramClient(SESSION, int(api_id), api_hash)
        await client.connect()
        if not await client.is_user_authorized():
            await client.disconnect()
            client = None
        else:
            @client.on(events.NewMessage(incoming=True))
            async def consent_listener(event):
                if not event.is_private:\n                    return\n                text = (event.raw_text or "").strip().upper()
                if text not in ("ONAY", "İPTAL", "IPTAL"):
                    return
                with dbconn() as db:
                    if text == "ONAY":
                        db.execute("INSERT INTO consent(user_id,active,received_at) VALUES(?,1,?) "
                                   "ON CONFLICT(user_id) DO UPDATE SET active=1,received_at=excluded.received_at",
                                   (event.sender_id, datetime.now(timezone.utc).isoformat()))
                    else:
                        db.execute("UPDATE consent SET active=0 WHERE user_id=?", (event.sender_id,))
    scheduler.add_job(scheduled_delivery, "interval", minutes=15, id="campaign", max_instances=1, coalesce=True)
    scheduler.start()
    yield
    scheduler.shutdown(wait=False)
    if client:
        await client.disconnect()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)


STYLE = """
:root{font-family:Inter,ui-sans-serif,system-ui;color:#e6edf7;background:#0b1120}
*{box-sizing:border-box}body{margin:0}a{color:#9dc1ff;text-decoration:none}
.layout{display:grid;grid-template-columns:230px 1fr;min-height:100vh}
aside{background:#101a2e;border-right:1px solid #253450;padding:28px 20px}
.brand{font-size:20px;font-weight:800;margin-bottom:38px}.brand span{color:#60a5fa}
nav a{display:block;padding:13px 14px;margin:6px 0;border-radius:9px;color:#b6c6dc}
nav a:hover{background:#1d2c46}main{padding:36px;max-width:1500px;width:100%;margin:auto}
h1{font-size:28px;margin:0 0 8px}h2{font-size:17px;margin:0 0 18px}
.muted{color:#91a5c2;font-size:13px}.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:16px;margin:28px 0}
.stat,.panel{background:#142039;border:1px solid #293b58;border-radius:14px;padding:22px}
.stat strong{display:block;font-size:30px;margin-top:10px}.grid{display:grid;grid-template-columns:1.5fr 1fr;gap:18px}
.panel{margin-bottom:18px}input,textarea,select{background:#0d1729;border:1px solid #3a4c68;border-radius:8px;color:#edf3ff;padding:11px;width:100%;font:inherit}
textarea{min-height:125px;resize:vertical}button,.btn{background:#3b82f6;border:0;border-radius:8px;padding:11px 15px;color:white;cursor:pointer;font:inherit;display:inline-block}
button.secondary,.btn.secondary{background:#263a58}button.danger{background:#a93f53}
.actions{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:12px 0}
table{width:100%;border-collapse:collapse;font-size:13px}th{text-align:left;color:#9ab0cd;font-weight:500}td,th{padding:12px 8px;border-bottom:1px solid #283b58}
.scroll{overflow:auto;max-height:550px}.pill{border-radius:99px;background:#213957;padding:5px 9px;font-size:12px}
small{color:#9cb0cc}.hint{background:#1c304b;border-left:3px solid #60a5fa;padding:12px;border-radius:5px;font-size:13px;line-height:1.6}
@media(max-width:900px){.layout{display:block}aside{padding:14px}nav{display:flex;overflow:auto}.stats{grid-template-columns:repeat(2,1fr)}.grid{grid-template-columns:1fr}main{padding:18px}}
"""


@app.get("/", response_class=HTMLResponse)
def index(q: str = ""):
    with dbconn() as db:
        total = db.execute("SELECT COUNT(*) FROM applicants").fetchone()[0]
        consented = db.execute("SELECT COUNT(*) FROM applicants a JOIN consent c ON a.id=c.user_id WHERE c.active=1").fetchone()[0]
        sent = db.execute("SELECT COUNT(*) FROM history WHERE outcome='sent'").fetchone()[0]
        failed = db.execute("SELECT COUNT(*) FROM history WHERE outcome IN ('failed','flood_wait')").fetchone()[0]
        rows = db.execute("SELECT a.*,COALESCE(c.active,0) consent FROM applicants a LEFT JOIN consent c ON a.id=c.user_id "
                          "WHERE a.name LIKE ? OR a.username LIKE ? OR CAST(a.id AS TEXT) LIKE ? "
                          "ORDER BY a.applied_at DESC LIMIT 500", (f"%{q}%",)*3).fetchall()
        drafts = db.execute("SELECT * FROM drafts ORDER BY id DESC LIMIT 25").fetchall()
        history = db.execute("SELECT * FROM history ORDER BY id DESC LIMIT 25").fetchall()
        active = setting(db, "enabled", "0") == "1"
        batch = setting(db, "batch", "15")
        active_draft = setting(db, "active_draft", "")
    rows_html = "".join(f"<tr><td>{r['id']}</td><td>{esc(r['name'])}</td><td>@{esc(r['username'])}</td><td>{esc(r['applied_at'][:16])}</td><td><span class='pill'>{'ONAY' if r['consent'] else 'Bekliyor'}</span></td></tr>" for r in rows)
    options = "".join(f"<option value='{d['id']}' {'selected' if str(d['id'])==active_draft else ''}>#{d['id']} · {esc(d['body'][:65])}</option>" for d in drafts)
    drafts_html = "".join(f"<p><span class='pill'>#{d['id']}</span> {esc(d['body'][:150])}</p>" for d in drafts[:5])
    history_html = "".join(f"<tr><td>{esc(h['created_at'][:16])}</td><td>{h['user_id']}</td><td>{esc(h['outcome'])}</td><td>{esc(h['details'])}</td></tr>" for h in history)
    return HTMLResponse(f"""<!doctype html><html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Telegram Message Center</title><style>{STYLE}</style></head><body><div class="layout">
    <aside><div class="brand">✦ Telegram <span>Center</span></div><nav>
    <a href="#overview">◫ Genel Bakış</a><a href="#applicants">♧ Başvurular</a>
    <a href="#composer">✎ Mesaj Merkezi</a><a href="#schedule">◷ Zamanlama</a><a href="#history">▤ Geçmiş</a>
    </nav><p class="muted">Grup ID<br>{GROUP_ID}</p><p class="muted">SSH tüneli · Yerel erişim</p></aside>
    <main id="overview"><h1>Mesaj Yönetim Merkezi</h1><div class="muted">Telegram başvuru ve izinli mesaj operasyonları</div>
    <div class="stats"><div class="stat">Başvurular<strong>{total}</strong></div><div class="stat">Mesaj izni<strong>{consented}</strong></div>
    <div class="stat">Gönderilen<strong>{sent}</strong></div><div class="stat">Hata<strong>{failed}</strong></div></div>
    <div class="grid"><div>
    <section class="panel" id="applicants"><h2>Başvuru Havuzu</h2>
    <div class="actions"><form method="post" action="/sync"><button>↻ Telegram'dan yenile</button></form>
    <a class="btn secondary" href="/export.csv">CSV dışa aktar</a></div>
    <form action="/" class="actions"><input style="flex:1" name="q" value="{esc(q)}" placeholder="Ad, kullanıcı adı veya ID"><button class="secondary">Ara</button></form>
    <div class="scroll"><table><tr><th>ID</th><th>Ad</th><th>Kullanıcı</th><th>Tarih UTC</th><th>Mesaj izni</th></tr>{rows_html}</table></div>
    </section>
    <section class="panel" id="history"><h2>Gönderim Geçmişi</h2><div class="scroll"><table><tr><th>Tarih UTC</th><th>Kullanıcı ID</th><th>Durum</th><th>Detay</th></tr>{history_html}</table></div></section>
    </div><div>
    <section class="panel" id="composer"><h2>Mesaj Editörü</h2>
    <form method="post" action="/draft"><textarea name="body" required maxlength="4096" placeholder="Yeni mesaj şablonu yaz..."></textarea>
    <div class="actions"><button>Taslağı kaydet</button></div></form>
    <div class="hint">Taslak kaydetmek mesaj göndermez. Kullanıcılar özel sohbette <b>ONAY</b> yazarak izin verir; <b>İPTAL</b> ile geri alır.</div>
    <h2 style="margin-top:24px">Son Taslaklar</h2>{drafts_html}</section>
    <section class="panel"><h2>Test Mesajı</h2><p class="muted">Güvenli test: yalnızca kendi Telegram Kayıtlı Mesajlar sohbetine gönderilir.</p>
    <form method="post" action="/test"><textarea name="body" required maxlength="4096" placeholder="Test mesajı"></textarea>
    <div class="actions"><button>Test gönder</button></div></form></section>
    <section class="panel" id="schedule"><h2>Planlı Gönderim</h2>
    <p class="pill">Durum: {'AKTİF' if active else 'DURDURULDU'}</p>
    <p class="muted">Her 15 dakikada bir, yalnızca özel sohbette ONAY vermiş başvuru sahiplerine.</p>
    <form method="post" action="/campaign"><label>Aktif taslak</label><select name="draft_id" required>{options}</select>
    <p><label>15 dakikalık parti boyutu</label><select name="batch"><option value="15" {'selected' if batch=='15' else ''}>15 kişi</option><option value="20" {'selected' if batch=='20' else ''}>20 kişi</option></select></p>
    <div class="actions"><button name="action" value="save" class="secondary">Ayarları kaydet</button>
    <button name="action" value="start">Başlat</button><button name="action" value="stop" class="danger">Durdur</button></div></form>
    <div class="hint">Telegram gönderimi reddederse tekrar denenmez. FloodWait oluşursa kampanya durdurulur. Uygulama yeniden başlatıldığında kampanya otomatik olarak durur.</div>
    </section></div></div></main></div></body></html>""")


@app.post("/sync")
async def sync():
    if not client:
        raise HTTPException(503, "Telegram oturumu aktif değil")
    if not GROUP_ID:
        raise HTTPException(400, "TG_GROUP_ID gerekli")
    records, seen = [], set()
    peer = await client.get_input_entity(GROUP_ID)
    offset_date, offset_user = None, types.InputUserEmpty()
    for _ in range(100):
        result = await client(functions.messages.GetChatInviteImportersRequest(
            peer=peer, requested=True, link=None, q=None, offset_date=offset_date,
            offset_user=offset_user, limit=100))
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
        offset_date, offset_user = last.date, utils.get_input_user(users[last.user_id])
    with dbconn() as db:
        db.executemany("INSERT INTO applicants(id,name,username,applied_at) VALUES(?,?,?,?) "
                       "ON CONFLICT(id) DO UPDATE SET name=excluded.name,username=excluded.username,applied_at=excluded.applied_at", records)
    return RedirectResponse("/", 303)


@app.post("/draft")
def draft(body: str = Form(...)):
    with dbconn() as db:
        db.execute("INSERT INTO drafts(body) VALUES(?)", (body,))
    return RedirectResponse("/#composer", 303)


@app.post("/test")
async def test(body: str = Form(...)):
    if not client:
        raise HTTPException(503, "Telegram oturumu aktif değil")
    try:
        await client.send_message("me", body)
    except Exception as e:
        raise HTTPException(502, f"Test başarısız: {type(e).__name__}")
    with dbconn() as db:
        log(db, 0, "test", "Saved Messages")
    return RedirectResponse("/#history", 303)


@app.post("/campaign")
def campaign(action: str = Form(...), draft_id: int = Form(...), batch: int = Form(...)):
    if action not in ("save", "start", "stop") or batch not in (15, 20):
        raise HTTPException(400, "Geçersiz ayar")
    with dbconn() as db:
        if not db.execute("SELECT 1 FROM drafts WHERE id=?", (draft_id,)).fetchone():
            raise HTTPException(400, "Taslak bulunamadı")
        save_setting(db, "active_draft", draft_id)
        save_setting(db, "batch", batch)
        if action == "start":
            if not client:
                raise HTTPException(503, "Telegram bağlı değil")
            save_setting(db, "enabled", "1")
        elif action == "stop":
            save_setting(db, "enabled", "0")
    return RedirectResponse("/#schedule", 303)


@app.get("/export.csv")
def export_csv():
    with dbconn() as db:
        rows = db.execute("SELECT id,name,username,applied_at FROM applicants ORDER BY applied_at DESC").fetchall()
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(["id", "name", "username", "applied_at"])
    writer.writerows(tuple(r) for r in rows)
    return StreamingResponse(iter([stream.getvalue()]), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": 'attachment; filename="applicants.csv"'})
