import os, time, json, sqlite3, asyncio, logging
from contextlib import asynccontextmanager
from typing import Any
import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("ck-wingo")

API_URL = os.getenv("CK_API_URL", "https://draw.ar-lottery01.com/WinGo/WinGo_1M/GetHistoryIssuePage.json")
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
DB_PATH = os.getenv("DB_PATH", "/data/ck_wingo.sqlite3")
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "30"))
ALLOWED_ORIGINS = [x.strip() for x in os.getenv("ALLOWED_ORIGINS", "*").split(",") if x.strip()]

def connect():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    c = sqlite3.connect(DB_PATH)
    c.execute("""CREATE TABLE IF NOT EXISTS history(
        issue TEXT PRIMARY KEY, number INTEGER NOT NULL, size TEXT NOT NULL,
        color TEXT, saved_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    c.execute("CREATE TABLE IF NOT EXISTS subscribers(chat_id INTEGER PRIMARY KEY)")
    c.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
    c.commit()
    return c

def parse_payload(j: dict[str, Any]):
    d = j.get("data") or {}
    arr = d if isinstance(d, list) else (
        d.get("list") or d.get("records") or d.get("data") or j.get("list") or []
    )
    out = []
    if isinstance(arr, list):
        for x in arr:
            try:
                issue = str(x.get("issueNumber") or x.get("issue") or x.get("period") or "")
                n = int(x.get("number"))
                if issue and 0 <= n <= 9:
                    out.append({"issue": issue, "number": n,
                                "size": "BIG" if n >= 5 else "SMALL",
                                "color": str(x.get("color") or "")})
            except (ValueError, TypeError, AttributeError):
                pass
    return out

async def fetch_results(client: httpx.AsyncClient):
    headers = {"Accept":"application/json", "User-Agent":"Mozilla/5.0",
               "Referer":"https://cklottery.club/"}
    best = []
    for params in ({"pageNo":1,"pageSize":100},{"page":1,"limit":100},
                   {"page":1,"pageSize":100},{}):
        try:
            r = await client.get(API_URL, params={**params, "_":int(time.time()*1000)},
                                 headers=headers, timeout=18)
            r.raise_for_status()
            parsed = parse_payload(r.json())
            if len(parsed) > len(best):
                best = parsed
            if len(best) >= 100:
                break
        except Exception as e:
            log.warning("CK API attempt failed: %s", e)
    # unique issue IDs, newest-first as supplied by upstream
    seen, unique = set(), []
    for x in best:
        if x["issue"] not in seen:
            unique.append(x); seen.add(x["issue"])
    if not unique:
        raise RuntimeError("Could not parse results from configured CK API endpoint")
    return unique[:100]

def save_results(rows):
    c = connect()
    old = c.execute("SELECT issue FROM history ORDER BY rowid DESC LIMIT 1").fetchone()
    old_issue = old[0] if old else None
    for x in reversed(rows):
        c.execute("INSERT OR IGNORE INTO history(issue,number,size,color) VALUES(?,?,?,?)",
                  (x["issue"],x["number"],x["size"],x["color"]))
    c.execute("DELETE FROM history WHERE issue NOT IN (SELECT issue FROM history ORDER BY rowid DESC LIMIT 100)")
    c.commit()
    hist = c.execute("SELECT issue,number,size,color FROM history ORDER BY rowid DESC LIMIT 100").fetchall()
    c.close()
    return old_issue, [{"issue":a,"number":b,"size":d,"color":e} for a,b,d,e in hist]

def get_subscribers():
    c=connect()
    out=[x[0] for x in c.execute("SELECT chat_id FROM subscribers").fetchall()]
    c.close()
    return out

async def tg_call(client, method, payload):
    if not BOT_TOKEN:
        return None
    url=f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    r=await client.post(url,json=payload,timeout=25)
    r.raise_for_status()
    data=r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {data}")
    return data.get("result")

async def telegram_updates(client):
    if not BOT_TOKEN:
        return
    c=connect()
    row=c.execute("SELECT value FROM settings WHERE key='tg_offset'").fetchone()
    offset=int(row[0]) if row else None
    c.close()
    try:
        updates=await tg_call(client,"getUpdates",{"timeout":0,"offset":offset,"allowed_updates":["message"]})
        for u in updates or []:
            msg=u.get("message") or {}
            chat=(msg.get("chat") or {}).get("id")
            text=(msg.get("text") or "").strip().split()[0].lower() if msg.get("text") else ""
            if chat:
                if text in ("/start","/help"):
                    answer=("CK Wingo 1 MIN Bot\\n/latest - နောက်ဆုံး Result\\n"
                            "/history - နောက်ဆုံး ၁၀၀ ခု\\n/stats - BIG/SMALL စာရင်း\\n"
                            "/subscribe - Result အသစ် အသိပေးရန်\\n/unsubscribe - ပိတ်ရန်")
                elif text=="/subscribe":
                    c=connect(); c.execute("INSERT OR IGNORE INTO subscribers VALUES(?)",(chat,)); c.commit(); c.close()
                    answer="Subscribe လုပ်ပြီးပါပြီ။ Result အသစ်ရောက်တိုင်း ပို့ပေးပါမယ်။"
                elif text=="/unsubscribe":
                    c=connect(); c.execute("DELETE FROM subscribers WHERE chat_id=?",(chat,)); c.commit(); c.close()
                    answer="အသိပေးချက် ပိတ်ပြီးပါပြီ။"
                elif text=="/latest":
                    c=connect(); x=c.execute("SELECT issue,number,size,color FROM history ORDER BY rowid DESC LIMIT 1").fetchone(); c.close()
                    answer=("လက်ရှိ Result မရှိသေးပါ။" if not x else
                            f"CK Wingo 1 MIN\\nIssue: {x[0]}\\nResult: {x[1]}\\n{ x[2] }")
                elif text=="/history":
                    c=connect(); xs=c.execute("SELECT issue,number,size FROM history ORDER BY rowid DESC LIMIT 100").fetchall(); c.close()
                    answer="History: "+str(len(xs))+"/100\\n"+"\\n".join(f"{a} | {b} | {d}" for a,b,d in xs)
                elif text=="/stats":
                    c=connect(); xs=[x[0] for x in c.execute("SELECT number FROM history").fetchall()]; c.close()
                    b=sum(n>=5 for n in xs); s=len(xs)-b
                    answer=(f"History {len(xs)}/100\\nBIG {b} ({b/len(xs)*100:.1f}%)\\nSMALL {s} ({s/len(xs)*100:.1f}%)"
                            if xs else "Result မရှိသေးပါ။")
                else:
                    answer="အသုံးပြုရန် /start ကိုနှိပ်ပါ။"
                await tg_call(client,"sendMessage",{"chat_id":chat,"text":answer})
            c=connect(); c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('tg_offset',?)",(str(u["update_id"]+1),)); c.commit(); c.close()
    except Exception as e:
        log.warning("Telegram update polling: %s",e)

async def worker(app):
    async with httpx.AsyncClient() as client:
        while True:
            try:
                rows=await fetch_results(client)
                old,hist=save_results(rows)
                newest=rows[0]
                if old is not None and newest["issue"] != old:
                    msg=(f"🔔 CK Wingo 1 MIN Result အသစ်\\nIssue: {newest['issue']}\\n"
                         f"Result: {newest['number']}\\nBIG / SMALL: {newest['size']}")
                    for chat in get_subscribers():
                        try: await tg_call(client,"sendMessage",{"chat_id":chat,"text":msg})
                        except Exception as e: log.warning("Telegram notify failed: %s",e)
            except Exception as e:
                log.warning("CK result polling failed: %s",e)
            await telegram_updates(client)
            await asyncio.sleep(POLL_SECONDS)

@asynccontextmanager
async def lifespan(app: FastAPI):
    connect()
    task=asyncio.create_task(worker(app))
    yield
    task.cancel()
    try: await task
    except asyncio.CancelledError: pass

app=FastAPI(title="CK Wingo 1 MIN API",lifespan=lifespan)
app.add_middleware(CORSMiddleware,allow_origins=["*"] if "*" in ALLOWED_ORIGINS else ALLOWED_ORIGINS,
                   allow_credentials=False,allow_methods=["GET","POST","OPTIONS"],allow_headers=["*"])

@app.get("/")
async def root():
    return {"service":"CK Wingo 1 MIN API","status":"running","endpoints":["/api/latest","/api/history","/api/stats","/health"]}

@app.get("/health")
async def health():
    return {"ok":True,"telegram_configured":bool(BOT_TOKEN)}

@app.get("/api/latest")
async def latest():
    c=connect(); x=c.execute("SELECT issue,number,size,color FROM history ORDER BY rowid DESC LIMIT 1").fetchone(); c.close()
    if not x: raise HTTPException(503,"No results stored yet")
    return {"issue":x[0],"number":x[1],"size":x[2],"color":x[3]}

@app.get("/api/history")
async def history():
    c=connect(); xs=c.execute("SELECT issue,number,size,color FROM history ORDER BY rowid DESC LIMIT 100").fetchall(); c.close()
    return {"count":len(xs),"target":100,"results":[{"issue":a,"number":b,"size":d,"color":e} for a,b,d,e in xs]}

@app.get("/api/stats")
async def stats():
    c=connect(); xs=[x[0] for x in c.execute("SELECT number FROM history ORDER BY rowid DESC LIMIT 100").fetchall()]; c.close()
    b=sum(n>=5 for n in xs); s=len(xs)-b
    return {"count":len(xs),"big":b,"small":s,"big_percent":round(b/len(xs)*100,1) if xs else 0,
            "small_percent":round(s/len(xs)*100,1) if xs else 0,
            "frequency":{str(n):xs.count(n) for n in range(10)}}
