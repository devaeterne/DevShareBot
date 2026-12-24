import csv
import asyncio
import html
import io
import logging
import secrets
import shutil
import os
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv
from fastapi import FastAPI, Form, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse, FileResponse
from telethon import TelegramClient, events, functions, types, utils
from telethon.errors import FloodWaitError
from typing import Optional

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
DB = ROOT / "applicants.sqlite3"
SESSION = os.getenv("TG_SESSION_PATH", str(ROOT / "user_session"))
GROUP_ID = int(os.getenv("TG_GROUP_ID", "0"))
client = None
UPLOADS = ROOT / "uploads"
UPLOADS.mkdir(mode=0o700, exist_ok=True)
scheduler = AsyncIOScheduler(timezone="UTC")
delivery_lock = asyncio.Lock()
logger = logging.getLogger('uvicorn.error')
last_delivery_check = None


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


def personalize(body, user):
    first = getattr(user, "first_name", None) or "Merhaba"
    username = getattr(user, "username", None) or ""
    return body.replace("{first_name}", first).replace("{username}", ("@" + username) if username else first)


async def resolve_test_recipient(recipient):
    value = recipient.strip()
    if value.lower() in ("me", "saved", "saved messages"):
        user = await client.get_me()
        return user, "Kayıtlı Mesajlar"
    if re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{4,31}", value):
        user = await client.get_entity(value.lstrip("@"))
    elif re.fullmatch(r"\\+[1-9][0-9]{7,14}", value):
        # get_entity only resolves phone numbers already accessible to this account.
        user = await client.get_entity(value)
    else:
        raise HTTPException(400, "Geçerli @kullanıcıadı veya +ülkekodu ile telefon numarası girin")
    if not isinstance(user, types.User) or getattr(user, "bot", False):
        raise HTTPException(400, "Alıcı bir Telegram kullanıcı hesabı olmalı")
    return user, (user.first_name or user.username or str(user.id))


def log(db, user_id, outcome, details):
    db.execute("INSERT INTO history(user_id,outcome,details,created_at) VALUES(?,?,?,?)",
               (user_id, outcome, details[:250], datetime.now(timezone.utc).isoformat()))


async def scheduled_delivery():
    global last_delivery_check
    if delivery_lock.locked():
        logger.warning('Campaign tick skipped: previous tick still running')
        return
    async with delivery_lock:
        last_delivery_check = datetime.now(timezone.utc)
        logger.info('Campaign tick started at %s', last_delivery_check.isoformat())
        try:
            await _deliver_once()
        except Exception:
            logger.exception('Campaign tick failed unexpectedly')
        finally:
            logger.info('Campaign tick finished')


async def _deliver_once():
    if not client or not client.is_connected():
        logger.warning('Campaign skipped: Telegram disconnected')
        return
    with dbconn() as db:
        if setting(db, "enabled", "0") != "1":
            logger.info("Campaign skipped: disabled")
            return
        now = datetime.now(timezone.utc)
        started = setting(db, "campaign_started_at")
        try:
            started_at = datetime.fromisoformat(started)
            if started_at.tzinfo is None:
                raise ValueError("Timezone missing")
        except (ValueError, TypeError):
            save_setting(db, "enabled", "0")
            logger.error("Campaign disabled: invalid start timestamp")
            return
        if now >= started_at + timedelta(hours=12):
            save_setting(db, "enabled", "0")
            logger.info("Campaign finished: 12-hour window elapsed")
            return
        quarter = (now - timedelta(minutes=15)).isoformat()
        sent_quarter = db.execute(
            "SELECT COUNT(*) FROM delivery_ledger WHERE status IN ('sending','sent','unknown') AND created_at>=?",
            (quarter,)).fetchone()[0]
        limit = max(0, 10 - sent_quarter)
        if not limit:
            logger.info("Campaign skipped: rolling 15-minute cap reached (%d/10)", sent_quarter)
            return
        draft_id = setting(db, "active_draft")
        draft = db.execute("SELECT body,media FROM drafts WHERE id=?", (draft_id,)).fetchone()
        if not draft:
            save_setting(db, "enabled", "0")
            logger.error("Campaign disabled: active draft missing")
            return
        targets = db.execute(
            "SELECT a.id FROM applicants a JOIN consent c ON c.user_id=a.id "
            "WHERE c.active=1 AND NOT EXISTS "
            "(SELECT 1 FROM delivery_ledger l WHERE l.user_id=a.id) "
            "AND NOT EXISTS (SELECT 1 FROM history h WHERE h.user_id=a.id AND h.outcome='sent') "
            "ORDER BY a.applied_at LIMIT ?", (limit,)).fetchall()
        logger.info("Campaign eligible batch=%d rolling_count=%d capacity=%d", len(targets), sent_quarter, limit)
    for target in targets:
        uid = target["id"]
        with dbconn() as db:
            if setting(db, "enabled", "0") != "1":
                break
            consent = db.execute("SELECT active FROM consent WHERE user_id=?", (uid,)).fetchone()
            if not consent or not consent["active"]:
                continue
            try:
                db.execute("INSERT INTO delivery_ledger(user_id,draft_id,status,created_at) VALUES(?,?,'sending',?)",
                           (uid, draft_id, datetime.now(timezone.utc).isoformat()))
            except sqlite3.IntegrityError:
                continue
        try:
            user = await client.get_entity(uid)
            message = personalize(draft["body"], user)
            if draft["media"]:
                await client.send_file(uid, str(UPLOADS / draft["media"]), caption=message)
            else:
                await client.send_message(uid, message)
            with dbconn() as db:
                db.execute("UPDATE delivery_ledger SET status='sent' WHERE user_id=?", (uid,))
                log(db, uid, "sent", f"draft:{draft_id}")
            logger.info("Campaign delivery sent")
        except FloodWaitError as e:
            with dbconn() as db:
                db.execute("UPDATE delivery_ledger SET status='unknown' WHERE user_id=?", (uid,))
                log(db, uid, "flood_wait", f"Telegram requested {e.seconds}s; paused")
                save_setting(db, "enabled", "0")
            logger.error("Campaign paused: Telegram FloodWait %ds", e.seconds)
            break
        except Exception as e:
            with dbconn() as db:
                db.execute("UPDATE delivery_ledger SET status='unknown' WHERE user_id=?", (uid,))
                log(db, uid, "failed", type(e).__name__)
            logger.warning("Campaign delivery unknown: %s", type(e).__name__)
            # Unknown delivery state is never retried automatically.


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
        db.execute("CREATE TABLE IF NOT EXISTS delivery_ledger (user_id INTEGER PRIMARY KEY, draft_id INTEGER NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL)")
        cols = {row[1] for row in db.execute("PRAGMA table_info(drafts)")}
        if "media" not in cols:
            db.execute("ALTER TABLE drafts ADD COLUMN media TEXT")
        # Preserve a manually started campaign across service restarts only while valid.
        if setting(db, "enabled", "0") == "1":
            started = setting(db, "campaign_started_at")
            draft_id = setting(db, "active_draft")
            try:
                started_at = datetime.fromisoformat(started)
                if started_at.tzinfo is None:
                    raise ValueError("Campaign start timestamp lacks timezone")
                valid_window = datetime.now(timezone.utc) < started_at + timedelta(hours=12)
            except (ValueError, TypeError):
                valid_window = False
            valid_draft = bool(draft_id and db.execute(
                "SELECT 1 FROM drafts WHERE id=?", (draft_id,)
            ).fetchone())
            if not valid_window or not valid_draft:
                save_setting(db, "enabled", "0")
                logger.warning("Campaign paused on restart: expired/invalid start or missing draft")
            else:
                logger.info("Campaign state retained across restart; delivery awaits scheduler checks")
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
                if not event.is_private:
                    return
                text = (event.raw_text or "").strip().upper()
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
    logger.info("Campaign scheduler configured: 15-minute interval; next_run=%s", scheduler.get_job("campaign").next_run_time.isoformat())
    yield
    scheduler.shutdown(wait=False)
    if client:
        await client.disconnect()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)


STYLE = """
:root{font-family:Inter,ui-sans-serif,system-ui,-apple-system;color:#e9eef8;background:#090f1c}
*{box-sizing:border-box}body{margin:0}a{text-decoration:none;color:inherit}button,input,select,textarea{font:inherit}
.layout{display:grid;grid-template-columns:252px minmax(0,1fr);min-height:100vh}
aside{background:#101b2e;border-right:1px solid #23344e;padding:28px 16px;position:sticky;top:0;height:100vh}
.brand{font-size:21px;font-weight:800;padding:6px 12px;margin-bottom:35px;letter-spacing:-.6px}.brand span{color:#62a4ff}
.nav a{display:flex;align-items:center;gap:12px;padding:13px 14px;margin:5px 0;border-radius:11px;color:#9fb2cd;font-weight:550;font-size:14px}
.nav a:hover,.nav a.active{background:#223755;color:#fff}.nav a.active{box-shadow:inset 3px 0 #5795ff}
.sidebottom{position:absolute;bottom:25px;left:26px;font-size:12px;color:#849bb8;line-height:1.9}
main{width:100%;max-width:1550px;padding:38px 44px;margin:auto}
.top{display:flex;justify-content:space-between;align-items:center;gap:20px;margin-bottom:30px}
h1{font-size:29px;letter-spacing:-.7px;margin:0 0 8px}h2{font-size:17px;margin:0 0 16px}
.muted{color:#8fa6c6;font-size:13px}.eyebrow{font-size:12px;color:#77abff;font-weight:700;letter-spacing:1.5px;text-transform:uppercase;margin-bottom:8px}
.stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:17px;margin-bottom:24px}
.stat,.panel{background:#14223a;border:1px solid #293c58;border-radius:15px;padding:23px;box-shadow:0 8px 26px #0309161f}
.stat{min-height:135px}.stat strong{display:block;font-size:32px;margin-top:17px;letter-spacing:-1px}.stat .muted{font-weight:550}
.grid{display:grid;grid-template-columns:minmax(0,1.4fr) minmax(300px,1fr);gap:20px}.panel{margin-bottom:20px}
input,textarea,select{background:#0d192c;border:1px solid #3a506e;border-radius:9px;color:#edf3ff;padding:12px;width:100%;outline:none}
input:focus,textarea:focus,select:focus{border-color:#67a4ff}textarea{min-height:160px;resize:vertical;line-height:1.6}
button,.btn{background:#397de7;border:1px solid #4d90f3;border-radius:9px;padding:11px 17px;color:#fff;cursor:pointer;font-weight:650;display:inline-flex;align-items:center;justify-content:center;gap:7px}
button:hover,.btn:hover{filter:brightness(1.12)}.secondary{background:#243957!important;border-color:#395274!important}.danger{background:#913a52!important;border-color:#b45368!important}
.actions{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:15px 0}.actions form{display:flex}
table{width:100%;border-collapse:collapse;font-size:13px}th{text-align:left;color:#8da5c4;font-weight:600;background:#192b44;position:sticky;top:0}
td,th{padding:14px 12px;border-bottom:1px solid #2a3c56}tr:hover td{background:#1b2e48}
.scroll{overflow:auto;max-height:580px}.pill{display:inline-block;border-radius:50px;background:#203b5b;color:#b9d7ff;padding:6px 10px;font-size:12px}
.pill.good{background:#173d39;color:#81e5c7}.pill.warn{background:#4a3424;color:#ffcb87}
.hint{background:#1b304c;border:1px solid #304c6d;padding:15px;border-radius:10px;color:#b5cbe7;font-size:13px;line-height:1.7}
label{display:block;color:#b9c9df;font-size:13px;font-weight:650;margin:16px 0 8px}
.preview{background:#0b192b;border-radius:14px;border:1px solid #344968;padding:20px;margin-top:16px}
.bubble{background:#245b79;max-width:440px;padding:14px 16px;border-radius:15px 15px 15px 4px;white-space:pre-wrap;word-break:break-word;line-height:1.5}
.preview img{max-width:100%;max-height:280px;border-radius:12px;display:block;margin-bottom:12px}
.fileinfo{font-size:12px;color:#96afcd;margin:10px 0}.split{display:grid;grid-template-columns:1.2fr 1fr;gap:22px}
.notice{padding:15px 18px;border:1px solid #355078;border-radius:11px;background:#142c47;color:#c5d7f2;font-size:13px}
.empty{padding:32px;text-align:center;color:#8fa6c6}
@media(max-width:1050px){.stats{grid-template-columns:repeat(2,1fr)}.grid,.split{grid-template-columns:1fr}main{padding:26px}}
@media(max-width:700px){.layout{display:block}aside{height:auto;position:static;padding:12px}.brand{margin:0}.nav{display:flex;overflow:auto}.nav a{white-space:nowrap}.sidebottom{display:none}main{padding:18px}.top{display:block}.stats{gap:9px}.stat{padding:14px}}
"""


@app.get("/", response_class=HTMLResponse)
def index(view: str = "dashboard", q: str = "", status: str = "all", notice: str = ""):
    pages = {"dashboard": "Genel Bakış", "applicants": "Başvuru Yönetimi", "composer": "Mesaj Oluştur", "test": "Test Merkezi", "campaigns": "Kampanya Yönetimi", "history": "Gönderim Geçmişi"}
    if view not in pages:
        raise HTTPException(404, "Sayfa bulunamadı")
    with dbconn() as db:
        total = db.execute("SELECT COUNT(*) FROM applicants").fetchone()[0]
        consented = db.execute("SELECT COUNT(*) FROM applicants a JOIN consent c ON a.id=c.user_id WHERE c.active=1").fetchone()[0]
        sent = db.execute("SELECT COUNT(*) FROM history WHERE outcome='sent'").fetchone()[0]
        failed = db.execute("SELECT COUNT(*) FROM history WHERE outcome IN ('failed','flood_wait')").fetchone()[0]
        rows = db.execute("SELECT a.*,COALESCE(c.active,0) consent FROM applicants a LEFT JOIN consent c ON a.id=c.user_id "
                          "WHERE (a.name LIKE ? OR a.username LIKE ? OR CAST(a.id AS TEXT) LIKE ?) "
                          "AND (?='all' OR (?='consented' AND c.active=1) OR (?='pending' AND COALESCE(c.active,0)=0)) "
                          "ORDER BY a.applied_at DESC LIMIT 500", (f"%{q}%",)*3+(status,status,status)).fetchall()
        drafts = db.execute("SELECT * FROM drafts ORDER BY id DESC LIMIT 50").fetchall()
        history = db.execute("SELECT * FROM history ORDER BY id DESC LIMIT 100").fetchall()
        active = setting(db, "enabled", "0") == "1"
        batch = setting(db, "batch", "10")
        active_draft = setting(db, "active_draft", "")
    def statcard(label, value, symbol):
        return f'<div class="stat"><span class="muted">{symbol} &nbsp; {label}</span><strong>{value}</strong></div>'
    stats = '<div class="stats">' + statcard("Başvurular",total,"◈")+statcard("Mesaj izni",consented,"✓")+statcard("Gönderilen",sent,"↗")+statcard("Hata",failed,"!")+'</div>'
    rows_html = "".join(f"<tr><td>{r['id']}</td><td><b>{esc(r['name'])}</b></td><td>@{esc(r['username'])}</td><td>{esc(r['applied_at'][:16])}</td><td><span class='pill {'good' if r['consent'] else 'warn'}'>{'İzinli' if r['consent'] else 'İzin yok'}</span></td></tr>" for r in rows)
    options = "".join(f"<option value='{d['id']}' {'selected' if str(d['id'])==active_draft else ''}>#{d['id']} · {esc(d['body'][:65])}{' 📎' if d['media'] else ''}</option>" for d in drafts)
    drafts_html = "".join(f"<tr><td>#{d['id']}</td><td>{esc(d['body'][:140])}</td><td>{'📎 Görsel' if d['media'] else 'Metin'}</td><td><a class='btn secondary' href='/?view=test&draft_id={d['id']}'>Test et</a></td></tr>" for d in drafts)
    history_html = "".join(f"<tr><td>{esc(h['created_at'][:16])}</td><td>{h['user_id']}</td><td><span class='pill'>{esc(h['outcome'])}</span></td><td>{esc(h['details'])}</td></tr>" for h in history)
    applicants = f"""<div class="panel"><h2>Başvuru Havuzu</h2><div class="actions">
        <form method="post" action="/sync"><button>↻ Telegram'dan senkronize et</button></form>
        <a class="btn secondary" href="/export.csv">↓ CSV dışa aktar</a></div>
        <form action="/" class="actions"><input type="hidden" name="view" value="applicants">
        <input style="flex:2;min-width:180px" name="q" value="{esc(q)}" placeholder="Ad, kullanıcı adı veya Telegram ID">
        <select style="flex:1;min-width:150px" name="status">
        <option value="all" {'selected' if status=='all' else ''}>Tüm başvurular</option>
        <option value="consented" {'selected' if status=='consented' else ''}>Mesaj izni olanlar</option>
        <option value="pending" {'selected' if status=='pending' else ''}>Mesaj izni olmayanlar</option></select>
        <button class="secondary">Filtrele</button></form>
        <div class="scroll"><table><tr><th>Telegram ID</th><th>Ad</th><th>Kullanıcı</th><th>Tarih (UTC)</th><th>İzin</th></tr>{rows_html}</table></div>
        <p class="muted">En fazla 500 kayıt gösteriliyor. Telegram başvurusu, özel mesaj izni anlamına gelmez.</p></div>"""
    composer = f"""<div class="split"><section class="panel"><h2>Yeni Mesaj Şablonu</h2>
        <form method="post" action="/draft" enctype="multipart/form-data">
        <label>Mesaj metni / görsel açıklaması</label>
        <textarea id="composeBody" name="body" maxlength="4096" placeholder="Merhaba, mesajınızı buraya yazın..." oninput="document.getElementById('liveText').textContent=this.value||'Mesaj önizlemesi burada görünecek.'"></textarea>
        <label>Görsel ekle (isteğe bağlı)</label><input type="file" name="media" accept="image/jpeg,image/png,image/webp" onchange="previewImage(this)">
        <p class="fileinfo">JPG, PNG veya WEBP · en fazla 10 MB · yalnızca yerel depolama</p>
        <div class="actions"><button>✚ Taslağı kaydet</button></div></form></section>
        <section class="panel"><h2>Telegram Önizlemesi</h2><div class="preview">
        <div class="bubble"><img id="liveImage" style="display:none" alt="Yüklenen görselin önizlemesi">
        <span id="liveText">Mesaj önizlemesi burada görünecek.</span></div></div>
        <p class="muted">Önizleme yaklaşık görünümdür; Telegram istemcisinde farklılık gösterebilir.</p>
        <div class="hint">Şablon kaydetmek mesaj göndermez. Görsel ve metin test merkezinde birlikte gönderilebilir.</div></section></div>
        <section class="panel"><h2>Kaydedilmiş Şablonlar</h2><div class="scroll"><table><tr><th>ID</th><th>İçerik</th><th>Tür</th><th>İşlem</th></tr>{drafts_html}</table></div></section>"""
    test = f"""<div class="split"><section class="panel"><h2>Tek Alıcıya Test Mesajı</h2>
        <div class="hint">Alıcı olarak <b>@kullaniciadi</b> veya uluslararası biçimde <b>+382...</b> telefon numarası girin.
        Telefon numarası yalnızca Telegram hesabınızın erişebildiği kişilerde çözümlenebilir.
        Test yalnızca girdiğiniz tek kişiye gönderilir. İlk mesaj için alıcının iznini alın.</div>
        <form method="post" action="/test" enctype="multipart/form-data"
          onsubmit="return confirm('Mesajı yalnızca belirtilen Telegram alıcısına göndermek istiyor musunuz?')">
        <label>Alıcı kullanıcı adı veya telefon</label>
        <input name="recipient" required placeholder="@kullaniciadi veya +382..." autocomplete="off">
        <label>Kaydedilmiş şablon (isteğe bağlı)</label>
        <select name="draft_id"><option value="0">Özel test mesajı</option>{options}</select>
        <label>Özel test metni</label>
        <textarea name="body" maxlength="4096" placeholder="Merhaba {{first_name}}, başvurunuz hakkında bilgi paylaşmak istiyoruz."></textarea>
        <p class="muted">Değişkenler: <b>{{first_name}}</b> (ad), <b>{{username}}</b> (@kullanıcıadı). Şablon seçilirse özel metin yerine şablon kullanılır.</p>
        <label>Özel test görseli (isteğe bağlı)</label><input type="file" name="media" accept="image/jpeg,image/png,image/webp">
        <div class="actions"><button>↗ Belirtilen alıcıya tek test gönder</button></div></form></section>
        <section class="panel"><h2>Örnek Kişiselleştirilmiş Mesaj</h2>
        <div class="preview"><div class="bubble">Merhaba {{first_name}},<br><br>
        Grubumuza yaptığınız başvuruyla ilgili sizinle iletişime geçiyoruz.
        Bilgilendirme mesajlarını almak ister misiniz?<br><br>Teşekkürler.</div></div>
        <p class="muted">Telegram alıcının adını çözümler; değişkenler gönderimden hemen önce doldurulur.</p>
        <div class="notice">Telegram bağlantısı: <b>{'Bağlı' if client and client.is_connected() else 'Bağlı değil'}</b></div></section></div>"""
    campaigns = f"""<div class="split"><section class="panel"><h2>İzinli Mesaj Kampanyası</h2>
        <span class="pill {'good' if active else 'warn'}">{'ÇALIŞIYOR' if active else 'DURDURULDU'}</span>
        <form method="post" action="/campaign"><label>Mesaj şablonu</label><select name="draft_id" required>{options}</select>
        <label>15 dakikalık gönderim üst sınırı</label>
        <select name="batch"><option value="10" selected>10 kişi (sabit)</option></select>
        <div class="actions"><button name="action" value="save" class="secondary">Ayarları kaydet</button>
        <button name="action" value="start">Kampanyayı başlat</button>
        <button name="action" value="stop" class="danger">Durdur</button></div></form>
        </section><section class="panel"><h2>Güvenlik ve İzinler</h2>
        <div class="hint">Yalnızca özel sohbetten <b>ONAY</b> yazmış başvuru sahiplerine gönderim yapılır. Her kullanıcıya toplu kampanyalardan en fazla bir mesaj gönderilir. 15 dakikalık kayan pencerede en fazla 10 mesaj gönderilir. Kampanya başladıktan 12 saat sonra otomatik durur; günlük 50 mesaj sınırı yoktur.
        <b>İPTAL</b> yazanlar çıkarılır. Telegram hız ve spam kontrolleri değişkendir; belirlenen hız güvenli gönderim garantisi değildir.</div>
        <p class="muted">İzinli kullanıcı: {consented} · Her başlatmada gönderim açıkça onaylanmalı.</p>
        <p class="muted">FloodWait durumunda kampanya durur. Başarısız gönderimler otomatik tekrarlanmaz.</p></section></div>"""
    history_page = f"""<section class="panel"><h2>İşlem Günlüğü</h2><div class="scroll"><table><tr><th>Tarih (UTC)</th><th>Kullanıcı</th><th>Sonuç</th><th>Açıklama</th></tr>{history_html}</table></div></section>"""
    dashboard = stats + f"""<div class="grid"><section class="panel"><h2>Operasyon Merkezi</h2>
        <p class="muted">Telegram grubundaki bekleyen başvuruları senkronize edin, izinli alıcılar için mesaj taslağı oluşturun ve göndermeden önce test edin.</p>
        <div class="actions"><a class="btn" href="/?view=composer">✎ Mesaj oluştur</a>
        <a class="btn secondary" href="/?view=applicants">Başvuruları görüntüle</a></div>
        <div class="notice">Kampanya durumu: <b>{'Aktif' if active else 'Kapalı'}</b> · Grup ID: {GROUP_ID}</div></section>
        <section class="panel"><h2>Hızlı İşlemler</h2><div class="actions">
        <form method="post" action="/sync"><button>↻ Başvuruları yenile</button></form>
        <a class="btn secondary" href="/?view=test">Test merkezini aç</a></div>
        <p class="muted">Sonuçlar gerçek SQLite kayıtlarından okunur; demo veri gösterilmez.</p></section></div>
        <section class="panel"><h2>Son Gönderim İşlemleri</h2><div class="scroll"><table><tr><th>Tarih</th><th>Kullanıcı</th><th>Durum</th><th>Detay</th></tr>{history_html[:25000]}</table></div></section>"""
    body = {"dashboard":dashboard,"applicants":applicants,"composer":composer,"test":test,"campaigns":campaigns,"history":history_page}[view]
    menu = [("dashboard","◫","Genel Bakış"),("applicants","♧","Başvurular"),("composer","✎","Mesaj Oluştur"),("test","↗","Test Merkezi"),("campaigns","◷","Kampanyalar"),("history","▤","Gönderim Geçmişi")]
    nav = "".join(f'<a class="{"active" if view==key else ""}" href="/?view={key}"><span>{symbol}</span>{label}</a>' for key,symbol,label in menu)
    alert = f'<div class="notice" style="margin-bottom:20px">{esc(notice)}</div>' if notice else ""
    return HTMLResponse(f"""<!doctype html><html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{pages[view]} · Telegram Center</title><style>{STYLE}</style></head><body>
    <div class="layout"><aside><div class="brand">✦ Telegram <span>Center</span></div>
    <nav class="nav">{nav}</nav><div class="sidebottom">● Yerel SSH erişimi<br>Grup: {GROUP_ID}</div></aside>
    <main><div class="top"><div><div class="eyebrow">TELEGRAM OPERATIONS</div><h1>{pages[view]}</h1>
    <div class="muted">Başvuru ve mesaj operasyonları için kontrol paneli</div></div>
    <span class="pill {'good' if client and client.is_connected() else 'warn'}">{'● Telegram bağlı' if client and client.is_connected() else '○ Bağlantı yok'}</span></div>
    {alert}{body}</main></div>
    <script>
    function previewImage(input){{let img=document.getElementById('liveImage');if(!img)return;
      let f=input.files[0];if(!f){{img.style.display='none';return;}}
      let u=URL.createObjectURL(f);img.onload=()=>URL.revokeObjectURL(u);img.src=u;img.style.display='block';}}
    </script></body></html>""")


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


def save_upload(media: Optional[UploadFile]):
    if not media or not media.filename:
        return None
    allowed = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
    ext = allowed.get(media.content_type)
    if not ext:
        raise HTTPException(400, "Yalnızca JPG, PNG veya WEBP görseller kabul edilir")
    data = media.file.read(10 * 1024 * 1024 + 1)
    if len(data) > 10 * 1024 * 1024:
        raise HTTPException(413, "Görsel 10 MB sınırını aşıyor")
    signatures = {".jpg": data.startswith(b"\xff\xd8\xff"), ".png": data.startswith(b"\x89PNG\r\n\x1a\n"),
                  ".webp": data.startswith(b"RIFF") and data[8:12] == b"WEBP"}
    if not signatures[ext]:
        raise HTTPException(400, "Dosya biçimi geçersiz")
    filename = secrets.token_hex(20) + ext
    destination = UPLOADS / filename
    with destination.open("xb") as out:
        out.write(data)
    destination.chmod(0o600)
    return filename


@app.post("/draft")
def draft(body: str = Form(""), media: Optional[UploadFile] = File(None)):
    if not body.strip() and not (media and media.filename):
        raise HTTPException(400, "Mesaj metni veya görsel gerekli")
    filename = save_upload(media)
    with dbconn() as db:
        db.execute("INSERT INTO drafts(body,media) VALUES(?,?)", (body, filename))
    return RedirectResponse("/?view=composer&notice=Taslak+kaydedildi", 303)


@app.post("/test")
async def test(recipient: str = Form(...), body: str = Form(""), draft_id: int = Form(0),
               media: Optional[UploadFile] = File(None)):
    if not client:
        raise HTTPException(503, "Telegram oturumu aktif değil")
    try:
        user, display_name = await resolve_test_recipient(recipient)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(404, "Alıcı bulunamadı veya hesabınızın erişimi yok")
    filename = None
    if draft_id:
        with dbconn() as db:
            draft_row = db.execute("SELECT body,media FROM drafts WHERE id=?", (draft_id,)).fetchone()
        if not draft_row:
            raise HTTPException(404, "Şablon bulunamadı")
        body, filename = draft_row["body"], draft_row["media"]
    elif media and media.filename:
        filename = save_upload(media)
    if not body.strip() and not filename:
        raise HTTPException(400, "Mesaj metni veya görsel gerekli")
    message = personalize(body, user)
    try:
        if filename:
            await client.send_file(user, str(UPLOADS / filename), caption=message)
        else:
            await client.send_message(user, message)
    except FloodWaitError as e:
        raise HTTPException(429, f"Telegram bekleme istedi: {e.seconds} saniye")
    except Exception as e:
        raise HTTPException(502, f"Test başarısız: {type(e).__name__}")
    with dbconn() as db:
        log(db, user.id, "test", "Single manual test")
    return RedirectResponse("/?view=test&notice=Test+mesajı+gönderildi", 303)


@app.post("/campaign")
def campaign(action: str = Form(...), draft_id: int = Form(0), batch: int = Form(10)):
    if action not in ("save", "start", "stop") or batch != 10:
        raise HTTPException(400, "Geçersiz ayar")
    with dbconn() as db:
        if action == "stop":
            save_setting(db, "enabled", "0")
            return RedirectResponse("/?view=campaigns", 303)
        if not db.execute("SELECT 1 FROM drafts WHERE id=?", (draft_id,)).fetchone():
            raise HTTPException(400, "Taslak bulunamadı")
        save_setting(db, "active_draft", draft_id)
        save_setting(db, "batch", 10)
        if action == "start":
            if not client:
                raise HTTPException(503, "Telegram bağlı değil")
            save_setting(db, "campaign_started_at", datetime.now(timezone.utc).isoformat())
            save_setting(db, "enabled", "1")
            scheduler.add_job(scheduled_delivery, "date", run_date=datetime.now(timezone.utc), id="campaign-immediate", replace_existing=True)
        elif action == "stop":
            save_setting(db, "enabled", "0")
    return RedirectResponse("/?view=campaigns", 303)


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
