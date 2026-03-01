import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

import dns.resolver
import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel
from sqlalchemy import (Boolean, Column, DateTime, Float, ForeignKey,
                        Integer, String, Text, desc, select)
from sqlalchemy.ext.asyncio import (AsyncSession, async_sessionmaker,
                                    create_async_engine)
from sqlalchemy.orm import DeclarativeBase

# ─── 日志 ──────────

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("uptime")

# ─── 数据库 ────────

DB_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./data/uptime.db")
engine = create_async_engine(DB_URL, echo=False)
Session = async_sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class Monitor(Base):
    __tablename__ = "monitors"
    id = Column(Integer, primary_key=True)
    name = Column(String(200), nullable=False)
    type = Column(String(10), nullable=False)   # http tcp ping dns
    target = Column(String(500), nullable=False)
    port = Column(Integer)                       # TCP 用
    dns_type = Column(String(10), default="A")  # DNS 用
    interval = Column(Integer, default=60)       # 秒
    timeout = Column(Integer, default=10)
    max_ms = Column(Integer, default=5000)       # 响应时间阈值
    expected_codes = Column(String(100), default="200,201,204,301,302")
    active = Column(Boolean, default=True)
    status = Column(String(10), default="pending")  # up down pending paused
    uptime = Column(Float, default=100.0)
    last_check = Column(DateTime)
    last_ms = Column(Float)
    webhook_url = Column(String(500))            # 告警 Webhook（可空）
    created_at = Column(DateTime, default=datetime.utcnow)


class Check(Base):
    __tablename__ = "checks"
    id = Column(Integer, primary_key=True)
    monitor_id = Column(Integer, ForeignKey("monitors.id", ondelete="CASCADE"))
    status = Column(String(10))
    ms = Column(Float)
    code = Column(Integer)
    msg = Column(Text)
    at = Column(DateTime, default=datetime.utcnow)


# ─── 检测逻辑 ───────

async def do_http(m: Monitor):
    codes = [int(c) for c in m.expected_codes.split(",") if c.strip()]
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=m.timeout, follow_redirects=True, verify=False) as c:
            r = await c.get(m.target)
        ms = (time.monotonic() - t0) * 1000
        if r.status_code not in codes:
            return "down", ms, r.status_code, f"状态码 {r.status_code}"
        if ms > m.max_ms:
            return "down", ms, r.status_code, f"响应 {ms:.0f}ms 超过阈值"
        return "up", ms, r.status_code, "正常"
    except Exception as e:
        return "down", (time.monotonic() - t0) * 1000, None, str(e)[:200]


async def do_tcp(m: Monitor):
    t0 = time.monotonic()
    try:
        r, w = await asyncio.wait_for(
            asyncio.open_connection(m.target, m.port or 80), timeout=m.timeout)
        ms = (time.monotonic() - t0) * 1000
        w.close(); await w.wait_closed()
        return "up", ms, None, f"端口 {m.port} 开放"
    except asyncio.TimeoutError:
        return "down", (time.monotonic() - t0) * 1000, None, "连接超时"
    except Exception as e:
        return "down", (time.monotonic() - t0) * 1000, None, str(e)[:200]


async def do_ping(m: Monitor):
    t0 = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            "ping", "-c", "3", "-W", str(m.timeout), m.target,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=m.timeout + 5)
        ms = (time.monotonic() - t0) * 1000
        if proc.returncode == 0:
            # 解析平均 RTT
            for line in out.decode().splitlines():
                if "avg" in line or "average" in line:
                    parts = line.split("/")
                    if len(parts) >= 5:
                        try: ms = float(parts[4])
                        except: pass
            return "up", ms, None, "Ping 正常"
        return "down", ms, None, "Ping 失败"
    except Exception as e:
        return "down", (time.monotonic() - t0) * 1000, None, str(e)[:200]


async def do_dns(m: Monitor):
    t0 = time.monotonic()
    try:
        resolver = dns.resolver.Resolver()
        resolver.lifetime = m.timeout
        loop = asyncio.get_event_loop()
        ans = await loop.run_in_executor(None, resolver.resolve, m.target, m.dns_type or "A")
        ms = (time.monotonic() - t0) * 1000
        return "up", ms, None, f"解析成功: {', '.join(str(r) for r in ans)[:100]}"
    except dns.resolver.NXDOMAIN:
        return "down", (time.monotonic() - t0) * 1000, None, "域名不存在"
    except Exception as e:
        return "down", (time.monotonic() - t0) * 1000, None, str(e)[:200]


CHECKERS = {"http": do_http, "tcp": do_tcp, "ping": do_ping, "dns": do_dns}


async def run_monitor(monitor_id: int):
    async with Session() as db:
        m = await db.get(Monitor, monitor_id)
        if not m or not m.active:
            return

        fn = CHECKERS.get(m.type)
        if not fn:
            return
        status, ms, code, msg = await fn(m)

        prev = m.status
        m.status = status
        m.last_check = datetime.utcnow()
        m.last_ms = ms

        # 计算可用率（最近 200 次）
        rows = (await db.execute(
            select(Check).where(Check.monitor_id == m.id)
            .order_by(desc(Check.at)).limit(200)
        )).scalars().all()
        if rows:
            m.uptime = round(sum(1 for r in rows if r.status == "up") / len(rows) * 100, 2)

        db.add(Check(monitor_id=m.id, status=status, ms=ms, code=code, msg=msg))

        # 状态变化时发 Webhook
        if prev != status and m.webhook_url:
            asyncio.create_task(send_webhook(m.webhook_url, m.name, status, msg))

        await db.commit()
        log.info(f"[{m.type.upper()}] {m.name} → {status} {ms:.0f}ms")


async def send_webhook(url: str, name: str, status: str, msg: str):
    payload = {
        "monitor": name,
        "status": status,
        "message": msg,
        "timestamp": datetime.utcnow().isoformat()
    }
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            await c.post(url, json=payload)
    except Exception as e:
        log.warning(f"Webhook 发送失败: {e}")


# ─── 调度器 ────────

scheduler = AsyncIOScheduler()


def schedule(monitor_id: int, interval: int):
    jid = f"m{monitor_id}"
    if scheduler.get_job(jid):
        scheduler.remove_job(jid)
    scheduler.add_job(run_monitor, "interval", seconds=interval,
                      id=jid, args=[monitor_id], max_instances=1, coalesce=True)


def unschedule(monitor_id: int):
    jid = f"m{monitor_id}"
    if scheduler.get_job(jid):
        scheduler.remove_job(jid)


# ─── FastAPI 应用 ───

@asynccontextmanager
async def lifespan(app: FastAPI):
    Path("data").mkdir(exist_ok=True)
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    scheduler.start()
    # 加载已有监控
    async with Session() as db:
        monitors = (await db.execute(select(Monitor).where(Monitor.active == True))).scalars().all()
        for m in monitors:
            schedule(m.id, m.interval)
    log.info(f"✅ Uptime 启动，已加载 {len(monitors)} 个监控")
    yield
    scheduler.shutdown(wait=False)


app = FastAPI(title="Uptime", lifespan=lifespan)

# ─── Schemas ───────

class MonitorIn(BaseModel):
    name: str
    type: str
    target: str
    port: int | None = None
    dns_type: str = "A"
    interval: int = 60
    timeout: int = 10
    max_ms: int = 5000
    expected_codes: str = "200,201,204,301,302"
    webhook_url: str | None = None


def m_to_dict(m: Monitor) -> dict:
    return {
        "id": m.id, "name": m.name, "type": m.type, "target": m.target,
        "port": m.port, "dns_type": m.dns_type, "interval": m.interval,
        "timeout": m.timeout, "max_ms": m.max_ms,
        "expected_codes": m.expected_codes, "active": m.active,
        "status": m.status, "uptime": m.uptime,
        "last_check": m.last_check.isoformat() if m.last_check else None,
        "last_ms": m.last_ms, "webhook_url": m.webhook_url,
        "created_at": m.created_at.isoformat(),
    }


# ─── API 路由 ───────

@app.get("/api/monitors")
async def list_monitors():
    async with Session() as db:
        rows = (await db.execute(select(Monitor).order_by(Monitor.id))).scalars().all()
        return [m_to_dict(m) for m in rows]


@app.post("/api/monitors", status_code=201)
async def create_monitor(data: MonitorIn):
    async with Session() as db:
        m = Monitor(**data.model_dump())
        db.add(m); await db.flush()
        await db.refresh(m)
        await db.commit()
        if m.active:
            schedule(m.id, m.interval)
        return m_to_dict(m)


@app.put("/api/monitors/{mid}")
async def update_monitor(mid: int, data: MonitorIn):
    async with Session() as db:
        m = await db.get(Monitor, mid)
        if not m:
            raise HTTPException(404, "不存在")
        for k, v in data.model_dump().items():
            setattr(m, k, v)
        await db.commit(); await db.refresh(m)
        unschedule(mid)
        if m.active:
            schedule(m.id, m.interval)
        return m_to_dict(m)


@app.delete("/api/monitors/{mid}", status_code=204)
async def delete_monitor(mid: int):
    async with Session() as db:
        m = await db.get(Monitor, mid)
        if not m:
            raise HTTPException(404, "不存在")
        unschedule(mid)
        await db.delete(m); await db.commit()


@app.post("/api/monitors/{mid}/pause")
async def pause_monitor(mid: int):
    async with Session() as db:
        m = await db.get(Monitor, mid)
        if not m:
            raise HTTPException(404, "不存在")
        m.active = False; m.status = "paused"
        await db.commit(); unschedule(mid)
        await db.refresh(m); return m_to_dict(m)


@app.post("/api/monitors/{mid}/resume")
async def resume_monitor(mid: int):
    async with Session() as db:
        m = await db.get(Monitor, mid)
        if not m:
            raise HTTPException(404, "不存在")
        m.active = True; m.status = "pending"
        await db.commit(); schedule(mid, m.interval)
        await db.refresh(m); return m_to_dict(m)


@app.get("/api/monitors/{mid}/checks")
async def get_checks(mid: int, limit: int = 50):
    async with Session() as db:
        if not await db.get(Monitor, mid):
            raise HTTPException(404, "不存在")
        rows = (await db.execute(
            select(Check).where(Check.monitor_id == mid)
            .order_by(desc(Check.at)).limit(min(limit, 500))
        )).scalars().all()
        return [{"id": c.id, "status": c.status, "ms": c.ms,
                 "code": c.code, "msg": c.msg,
                 "at": c.at.isoformat()} for c in rows]


@app.get("/api/monitors/{mid}/uptime")
async def get_uptime(mid: int):
    async with Session() as db:
        if not await db.get(Monitor, mid):
            raise HTTPException(404, "不存在")
        async def calc(since):
            rows = (await db.execute(
                select(Check).where(Check.monitor_id == mid, Check.at >= since)
            )).scalars().all()
            if not rows: return 100.0
            return round(sum(1 for r in rows if r.status == "up") / len(rows) * 100, 2)
        now = datetime.utcnow()
        return {
            "day": await calc(now - timedelta(days=1)),
            "week": await calc(now - timedelta(days=7)),
            "month": await calc(now - timedelta(days=30)),
        }


@app.get("/api/status")
async def api_status():
    """公开状态页数据"""
    async with Session() as db:
        monitors = (await db.execute(select(Monitor).order_by(Monitor.id))).scalars().all()
        items = []
        for m in monitors:
            # 获取近 90 天每日状态
            daily = []
            for i in range(89, -1, -1):
                day = (datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
                       - timedelta(days=i))
                rows = (await db.execute(
                    select(Check).where(
                        Check.monitor_id == m.id,
                        Check.at >= day,
                        Check.at < day + timedelta(days=1)
                    )
                )).scalars().all()
                if not rows:
                    s = "no_data"
                else:
                    ratio = sum(1 for r in rows if r.status == "up") / len(rows)
                    s = "up" if ratio >= 0.99 else ("degraded" if ratio >= 0.5 else "down")
                daily.append({"date": day.date().isoformat(), "s": s})
            items.append({**m_to_dict(m), "daily": daily})
        return {"monitors": items, "at": datetime.utcnow().isoformat()}


@app.get("/health")
async def health():
    return {"ok": True}


# ─── 前端页面 ───────

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Uptime</title>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@300;400;500;600&family=Bebas+Neue&display=swap" rel="stylesheet">
<style>
*{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg:#07090c;--s1:#0e1117;--s2:#161c24;--bd:#1e2530;--bd2:#2d3748;
  --tx:#c9d1d9;--tx2:#6e7f94;--tx3:#3a4455;
  --up:#23d18b;--dn:#ff5f56;--pend:#f0a500;--pause:#4a5568;
  --acc:#00c8ff;
}
html,body{height:100%;background:var(--bg);color:var(--tx);font-family:'IBM Plex Mono',monospace}
/* scanline overlay */
body::after{content:'';position:fixed;inset:0;background:repeating-linear-gradient(0deg,transparent,transparent 2px,rgba(0,0,0,.04) 2px,rgba(0,0,0,.04) 4px);pointer-events:none;z-index:9999}

/* ── layout ── */
.wrap{display:flex;min-height:100vh}
.side{width:200px;background:var(--s1);border-right:1px solid var(--bd);display:flex;flex-direction:column;position:fixed;top:0;left:0;bottom:0}
.logo{padding:28px 20px 24px;border-bottom:1px solid var(--bd)}
.logo-mark{font-family:'Bebas Neue';font-size:28px;letter-spacing:3px;color:var(--acc);line-height:1}
.logo-sub{font-size:9px;color:var(--tx3);letter-spacing:3px;margin-top:3px}
nav{padding:16px 10px;flex:1}
.nav-btn{display:flex;align-items:center;gap:9px;padding:9px 12px;border-radius:5px;color:var(--tx2);font-size:12px;cursor:pointer;border:none;background:none;width:100%;text-align:left;transition:.15s;letter-spacing:.5px}
.nav-btn:hover{background:var(--s2);color:var(--tx)}
.nav-btn.on{background:rgba(0,200,255,.07);color:var(--acc);border:1px solid rgba(0,200,255,.15)}
.nav-btn.on{border:1px solid rgba(0,200,255,.15)}
.side-foot{padding:16px;border-top:1px solid var(--bd);font-size:10px;color:var(--tx3)}
.tick{color:var(--acc);margin-top:3px;font-size:11px}

.main{margin-left:200px;padding:36px 32px;flex:1;max-width:1100px}
.ph{display:flex;align-items:center;justify-content:space-between;margin-bottom:30px}
.ptitle{font-family:'Bebas Neue';font-size:36px;letter-spacing:2px;color:var(--tx)}
.ptitle em{color:var(--acc);font-style:normal}

/* ── stats ── */
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-bottom:26px}
.sc{background:var(--s1);border:1px solid var(--bd);border-radius:8px;padding:18px;position:relative;overflow:hidden}
.sc::before{content:'';position:absolute;bottom:0;left:0;right:0;height:2px;background:var(--c,var(--acc))}
.sc-lbl{font-size:9px;letter-spacing:2px;color:var(--tx3);text-transform:uppercase}
.sc-val{font-family:'Bebas Neue';font-size:40px;letter-spacing:1px;color:var(--c,var(--tx));margin-top:4px;line-height:1}

/* ── buttons ── */
.btn{display:inline-flex;align-items:center;gap:6px;padding:9px 16px;border-radius:5px;font-family:'IBM Plex Mono';font-size:12px;cursor:pointer;transition:.15s;border:1px solid transparent;letter-spacing:.5px}
.btn-primary{background:var(--acc);color:#000;font-weight:600}
.btn-primary:hover{opacity:.85}
.btn-ghost{background:transparent;color:var(--tx2);border-color:var(--bd)}
.btn-ghost:hover{background:var(--s2);color:var(--tx)}
.ibtn{width:28px;height:28px;border-radius:4px;border:1px solid var(--bd);background:transparent;color:var(--tx2);cursor:pointer;font-size:12px;display:flex;align-items:center;justify-content:center;transition:.15s}
.ibtn:hover{background:var(--s2);color:var(--tx);border-color:var(--bd2)}

/* ── monitor list ── */
.ml{display:flex;flex-direction:column;gap:6px}
.mcard{background:var(--s1);border:1px solid var(--bd);border-radius:8px;padding:14px 18px;display:flex;align-items:center;gap:14px;cursor:pointer;transition:.15s;border-left:3px solid var(--c,var(--bd))}
.mcard:hover{background:var(--s2);border-color:var(--bd2)}
.dot{width:9px;height:9px;border-radius:50%;background:var(--c);flex-shrink:0}
.dot.up{box-shadow:0 0 6px var(--up)}
.dot.dn{animation:blink 1.4s infinite}
@keyframes blink{0%,100%{box-shadow:0 0 6px var(--dn)}50%{box-shadow:0 0 14px var(--dn)}}
.minfo{flex:1;min-width:0}
.mname{font-size:13px;font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mmeta{font-size:10px;color:var(--tx3);margin-top:2px}
.mbadge{padding:2px 8px;border-radius:3px;font-size:9px;font-weight:600;letter-spacing:1px;background:var(--s2);border:1px solid var(--bd);color:var(--tx2);flex-shrink:0;text-transform:uppercase}
.mstats{display:flex;gap:20px;flex-shrink:0}
.ms{text-align:right}
.ms-v{font-size:13px;font-weight:500}
.ms-l{font-size:9px;color:var(--tx3);letter-spacing:.5px}
.macts{display:flex;gap:5px;flex-shrink:0}
.empty{text-align:center;padding:80px 20px;color:var(--tx3)}
.empty-ico{font-size:40px;opacity:.2;margin-bottom:14px}
.empty-t{font-family:'Bebas Neue';font-size:22px;color:var(--tx2);letter-spacing:2px;margin-bottom:6px}

/* ── modal ── */
.mo{position:fixed;inset:0;background:rgba(0,0,0,.75);backdrop-filter:blur(6px);z-index:500;display:flex;align-items:center;justify-content:center;padding:20px;opacity:0;pointer-events:none;transition:opacity .2s}
.mo.on{opacity:1;pointer-events:all}
.md{background:var(--s1);border:1px solid var(--bd2);border-radius:10px;width:100%;max-width:520px;max-height:92vh;overflow-y:auto;transform:translateY(16px);transition:transform .2s}
.mo.on .md{transform:none}
.mhd{padding:22px 24px;border-bottom:1px solid var(--bd);display:flex;align-items:center;justify-content:space-between}
.mhd-t{font-family:'Bebas Neue';font-size:22px;letter-spacing:2px;color:var(--tx)}
.mbody{padding:22px 24px}
.mft{padding:14px 24px;border-top:1px solid var(--bd);display:flex;gap:8px;justify-content:flex-end}
.fg{margin-bottom:14px}
.fr{display:grid;grid-template-columns:1fr 1fr;gap:10px}
label{display:block;font-size:9px;letter-spacing:1.5px;color:var(--tx3);text-transform:uppercase;margin-bottom:5px}
input,select,textarea{width:100%;background:var(--bg);border:1px solid var(--bd);border-radius:4px;padding:8px 10px;color:var(--tx);font-family:'IBM Plex Mono';font-size:12px;outline:none;transition:border-color .15s}
input:focus,select:focus{border-color:var(--acc)}
select option{background:var(--s1)}
.fhint{font-size:10px;color:var(--tx3);margin-top:3px}

/* ── detail side panel ── */
.dp{position:fixed;top:0;right:-480px;bottom:0;width:460px;background:var(--s1);border-left:1px solid var(--bd);z-index:300;transition:right .3s cubic-bezier(.4,0,.2,1);display:flex;flex-direction:column}
.dp.on{right:0}
.dph{padding:22px;border-bottom:1px solid var(--bd);display:flex;align-items:flex-start;justify-content:space-between}
.dpb{flex:1;overflow-y:auto;padding:22px}
.ds{margin-bottom:24px}
.ds-t{font-size:9px;letter-spacing:2px;color:var(--tx3);text-transform:uppercase;margin-bottom:10px}
.urow{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-bottom:16px}
.ucard{background:var(--bg);border:1px solid var(--bd);border-radius:6px;padding:12px;text-align:center}
.uval{font-family:'Bebas Neue';font-size:26px;letter-spacing:1px}
.ulbl{font-size:9px;color:var(--tx3);letter-spacing:1px;margin-top:2px}
.chart{height:64px;background:var(--bg);border:1px solid var(--bd);border-radius:6px;overflow:hidden;display:flex;align-items:flex-end;gap:2px;padding:6px}
.bar{flex:1;border-radius:1px;min-height:3px;opacity:.8}
.ci{display:flex;gap:8px;align-items:center;padding:7px 10px;background:var(--bg);border-radius:4px;font-size:11px}
.ci+.ci{margin-top:4px}
.ct{color:var(--tx3);flex-shrink:0;width:130px;font-size:10px}
.cm{flex:1;color:var(--tx2)}
.crt{color:var(--acc);flex-shrink:0;font-size:10px}

/* ── status page ── */
.sp-bar{background:var(--s1);border:1px solid var(--bd);border-radius:8px;padding:18px 20px;margin-bottom:10px}
.sp-top{display:flex;align-items:center;justify-content:space-between;margin-bottom:12px}
.hmap{display:flex;gap:2px;height:22px}
.hd{flex:1;border-radius:2px;background:var(--bd);cursor:default;position:relative}
.hd:hover::after{content:attr(data-t);position:absolute;bottom:calc(100%+5px);left:50%;transform:translateX(-50%);background:var(--s2);border:1px solid var(--bd2);color:var(--tx);font-size:10px;padding:3px 7px;border-radius:3px;white-space:nowrap;z-index:10}
.hd.up{background:var(--up);opacity:.65}
.hd.down{background:var(--dn)}
.hd.degraded{background:var(--pend)}
.hl{display:flex;justify-content:space-between;font-size:9px;color:var(--tx3);margin-top:4px;letter-spacing:.5px}

/* ── alerts ── */
.al{padding:12px 14px;border-radius:6px;border:1px solid var(--bd);margin-bottom:6px;display:flex;gap:10px;align-items:flex-start}
.al.dn{border-left:3px solid var(--dn);background:rgba(255,95,86,.04)}
.al.up{border-left:3px solid var(--up);background:rgba(35,209,139,.04)}
.al-m{flex:1;font-size:12px}
.al-t{font-size:10px;color:var(--tx3);flex-shrink:0}

/* ── toast ── */
.tc{position:fixed;bottom:22px;right:22px;z-index:9000;display:flex;flex-direction:column;gap:6px}
.toast{padding:10px 14px;border-radius:6px;font-size:12px;border:1px solid;max-width:300px;opacity:0;transform:translateX(12px);animation:tin .25s forwards,tout .25s 3s forwards}
.toast.ok{background:rgba(35,209,139,.12);border-color:rgba(35,209,139,.35);color:var(--up)}
.toast.err{background:rgba(255,95,86,.12);border-color:rgba(255,95,86,.35);color:var(--dn)}
.toast.inf{background:rgba(0,200,255,.08);border-color:rgba(0,200,255,.25);color:var(--acc)}
@keyframes tin{to{opacity:1;transform:none}}
@keyframes tout{to{opacity:0;transform:translateX(12px);pointer-events:none}}

.page{display:none}.page.on{display:block}
.spin{display:inline-block;width:12px;height:12px;border:2px solid var(--bd2);border-top-color:var(--acc);border-radius:50%;animation:spin .6s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
@media(max-width:720px){.side{display:none}.main{margin-left:0;padding:20px}.stats{grid-template-columns:1fr 1fr}.mstats{display:none}}
</style>
</head>
<body>
<div class="wrap">
<aside class="side">
  <div class="logo">
    <div class="logo-mark">UPTIME</div>
    <div class="logo-sub">MONITOR SYSTEM</div>
  </div>
  <nav>
    <button class="nav-btn on" onclick="page('dash')" id="nb-dash">▣ 仪表盘</button>
    <button class="nav-btn" onclick="page('status')" id="nb-status">◎ 状态页面</button>
    <button class="nav-btn" onclick="page('alerts')" id="nb-alerts">⚡ 告警记录</button>
  </nav>
  <div class="side-foot">
    <div>AUTO REFRESH 30s</div>
    <div class="tick" id="tick">——:——:——</div>
  </div>
</aside>

<main class="main">
  <!-- Dashboard -->
  <div class="page on" id="pg-dash">
    <div class="ph">
      <div class="ptitle">DASH<em>BOARD</em></div>
      <button class="btn btn-primary" onclick="openAdd()">＋ 添加监控</button>
    </div>
    <div class="stats">
      <div class="sc" style="--c:var(--tx)"><div class="sc-lbl">TOTAL</div><div class="sc-val" id="st-tot">—</div></div>
      <div class="sc" style="--c:var(--up)"><div class="sc-lbl">ONLINE</div><div class="sc-val" id="st-up">—</div></div>
      <div class="sc" style="--c:var(--dn)"><div class="sc-lbl">DOWN</div><div class="sc-val" id="st-dn">—</div></div>
      <div class="sc" style="--c:var(--acc)"><div class="sc-lbl">AVG UPTIME</div><div class="sc-val" id="st-ut" style="font-size:28px;padding-top:8px">—</div></div>
    </div>
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px">
      <span style="font-size:9px;letter-spacing:2px;color:var(--tx3)">MONITORS</span>
      <span id="ld" style="display:none"><span class="spin"></span></span>
    </div>
    <div class="ml" id="mlist"></div>
  </div>

  <!-- Status -->
  <div class="page" id="pg-status">
    <div class="ph">
      <div class="ptitle">STATUS <em>PAGE</em></div>
      <a class="btn btn-ghost" href="/status" target="_blank">↗ 公开链接</a>
    </div>
    <div id="sp-content"></div>
  </div>

  <!-- Alerts -->
  <div class="page" id="pg-alerts">
    <div class="ph"><div class="ptitle">ALERT <em>LOG</em></div></div>
    <div id="al-list"></div>
  </div>
</main>
</div>

<!-- Detail Panel -->
<div class="dp" id="dp">
  <div class="dph">
    <div>
      <div style="font-family:'Bebas Neue';font-size:20px;letter-spacing:2px" id="dp-name">—</div>
      <div style="font-size:10px;color:var(--tx3);margin-top:3px" id="dp-target">—</div>
    </div>
    <div style="display:flex;gap:6px;align-items:center">
      <span id="dp-badge" style="padding:3px 10px;border-radius:20px;font-size:10px;font-weight:700">—</span>
      <button class="ibtn" onclick="closeDP()">✕</button>
    </div>
  </div>
  <div class="dpb" id="dp-body"></div>
</div>

<!-- Add/Edit Modal -->
<div class="mo" id="mo">
  <div class="md">
    <div class="mhd">
      <span class="mhd-t" id="mo-t">ADD MONITOR</span>
      <button class="ibtn" onclick="closeMo()">✕</button>
    </div>
    <div class="mbody">
      <input type="hidden" id="eid">
      <div class="fg"><label>名称</label><input id="f-name" placeholder="My Service"></div>
      <div class="fr">
        <div class="fg"><label>类型</label>
          <select id="f-type" onchange="typeChange()">
            <option value="http">HTTP(s)</option>
            <option value="tcp">TCP 端口</option>
            <option value="ping">Ping</option>
            <option value="dns">DNS</option>
          </select>
        </div>
        <div class="fg" id="fg-port" style="display:none"><label>端口</label><input type="number" id="f-port" placeholder="80"></div>
        <div class="fg" id="fg-dns" style="display:none"><label>DNS 类型</label>
          <select id="f-dns"><option>A</option><option>AAAA</option><option>CNAME</option><option>MX</option><option>TXT</option></select>
        </div>
      </div>
      <div class="fg"><label>目标</label><input id="f-target" placeholder="https://example.com"></div>
      <div class="fr">
        <div class="fg"><label>间隔（秒）</label><input type="number" id="f-interval" value="60"></div>
        <div class="fg"><label>超时（秒）</label><input type="number" id="f-timeout" value="10"></div>
      </div>
      <div class="fr">
        <div class="fg"><label>最大响应时间（ms）</label><input type="number" id="f-maxms" value="5000"></div>
        <div class="fg" id="fg-codes"><label>预期状态码</label><input id="f-codes" value="200,201,204,301,302"></div>
      </div>
      <div class="fg">
        <label>Webhook 告警 URL（可选）</label>
        <input id="f-webhook" placeholder="https://hooks.example.com/...">
        <div class="fhint">状态变化时 POST JSON 通知</div>
      </div>
    </div>
    <div class="mft">
      <button class="btn btn-ghost" onclick="closeMo()">取消</button>
      <button class="btn btn-primary" onclick="save()">保存</button>
    </div>
  </div>
</div>

<div class="tc" id="tc"></div>

<script>
let monitors=[], curDP=null, curPage='dash';

// ── utils ──
const $=id=>document.getElementById(id);
function esc(s){return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}
function ago(iso){
  const s=Math.floor((Date.now()-new Date(iso+(iso.endsWith('Z')?'':'Z')).getTime())/1000);
  if(s<60)return s+'秒';if(s<3600)return Math.floor(s/60)+'分';
  if(s<86400)return Math.floor(s/3600)+'时';return Math.floor(s/86400)+'天';
}
function sc(s){return{up:'var(--up)',down:'var(--dn)',pending:'var(--pend)',paused:'var(--pause)'}[s]||'var(--tx2)'}
function toast(msg,type='inf'){
  const el=document.createElement('div');
  el.className=`toast ${type}`;el.textContent=msg;
  $('tc').appendChild(el);setTimeout(()=>el.remove(),3500);
}
async function api(p,o={}){
  const r=await fetch(p,{headers:{'Content-Type':'application/json'},...o});
  if(r.status===204)return null;
  const d=await r.json();
  if(!r.ok)throw new Error(d.detail||'HTTP '+r.status);
  return d;
}

// ── page nav ──
function page(p){
  document.querySelectorAll('.page').forEach(x=>x.classList.remove('on'));
  document.querySelectorAll('.nav-btn').forEach(x=>x.classList.remove('on'));
  $('pg-'+p).classList.add('on');$('nb-'+p).classList.add('on');
  curPage=p;
  if(p==='status')loadStatus();
  if(p==='alerts')loadAlerts();
}

// ── dashboard ──
async function load(){
  try{
    $('ld').style.display='';
    monitors=await api('/api/monitors');
    const up=monitors.filter(m=>m.status==='up').length;
    const dn=monitors.filter(m=>m.status==='down').length;
    const avgUt=monitors.length?monitors.reduce((a,m)=>a+m.uptime,0)/monitors.length:100;
    $('st-tot').textContent=monitors.length;
    $('st-up').textContent=up;
    $('st-dn').textContent=dn;
    $('st-ut').textContent=avgUt.toFixed(1)+'%';
    renderList();
    $('tick').textContent=new Date().toLocaleTimeString('zh-CN');
  }catch(e){toast('加载失败: '+e.message,'err')}finally{$('ld').style.display='none'}
}

function renderList(){
  if(!monitors.length){
    $('mlist').innerHTML=`<div class="empty"><div class="empty-ico">▣</div><div class="empty-t">NO MONITORS</div><div style="font-size:11px">点击右上角添加第一个监控</div></div>`;
    return;
  }
  $('mlist').innerHTML=monitors.map(m=>`
    <div class="mcard" style="--c:${sc(m.status)}" onclick="openDP(${m.id})">
      <div class="dot ${m.status==='up'?'up':m.status==='down'?'dn':''}" style="background:${sc(m.status)}"></div>
      <div class="minfo">
        <div class="mname">${esc(m.name)}</div>
        <div class="mmeta">${esc(m.target)}${m.last_check?' · '+ago(m.last_check)+'前':''}</div>
      </div>
      <span class="mbadge">${m.type}</span>
      <div class="mstats">
        <div class="ms"><div class="ms-v" style="color:${sc(m.status)}">${m.status==='paused'?'PAUSED':m.status.toUpperCase()}</div><div class="ms-l">STATUS</div></div>
        <div class="ms"><div class="ms-v">${m.last_ms?m.last_ms.toFixed(0)+'ms':'—'}</div><div class="ms-l">LATENCY</div></div>
        <div class="ms"><div class="ms-v">${m.uptime.toFixed(1)}%</div><div class="ms-l">UPTIME</div></div>
      </div>
      <div class="macts" onclick="event.stopPropagation()">
        ${m.active
          ?`<button class="ibtn" title="暂停" onclick="pause(${m.id})">⏸</button>`
          :`<button class="ibtn" title="恢复" onclick="resume(${m.id})">▶</button>`}
        <button class="ibtn" title="编辑" onclick="edit(${m.id})">✎</button>
        <button class="ibtn" title="删除" style="color:var(--dn)" onclick="del(${m.id})">✕</button>
      </div>
    </div>`).join('');
}

// ── CRUD ──
function openAdd(){
  $('eid').value=''; $('mo-t').textContent='ADD MONITOR';
  ['f-name','f-target','f-webhook'].forEach(id=>$(id).value='');
  $('f-type').value='http'; $('f-interval').value=60; $('f-timeout').value=10;
  $('f-maxms').value=5000; $('f-codes').value='200,201,204,301,302';
  $('f-port').value=''; $('f-dns').value='A';
  typeChange(); $('mo').classList.add('on');
}
function edit(id){
  const m=monitors.find(x=>x.id===id); if(!m)return;
  $('eid').value=m.id; $('mo-t').textContent='EDIT MONITOR';
  $('f-name').value=m.name; $('f-type').value=m.type; $('f-target').value=m.target;
  $('f-interval').value=m.interval; $('f-timeout').value=m.timeout;
  $('f-maxms').value=m.max_ms; $('f-codes').value=m.expected_codes;
  $('f-port').value=m.port||''; $('f-dns').value=m.dns_type||'A';
  $('f-webhook').value=m.webhook_url||'';
  typeChange(); $('mo').classList.add('on');
}
function closeMo(){$('mo').classList.remove('on')}
function typeChange(){
  const t=$('f-type').value;
  $('fg-port').style.display=t==='tcp'?'':'none';
  $('fg-dns').style.display=t==='dns'?'':'none';
  $('fg-codes').style.display=t==='http'?'':'none';
  const ph={http:'https://example.com',tcp:'hostname or IP',ping:'8.8.8.8',dns:'example.com'};
  $('f-target').placeholder=ph[t]||'';
}
async function save(){
  const eid=$('eid').value;
  const data={
    name:$('f-name').value.trim(), type:$('f-type').value,
    target:$('f-target').value.trim(),
    port:parseInt($('f-port').value)||null,
    dns_type:$('f-dns').value,
    interval:parseInt($('f-interval').value)||60,
    timeout:parseInt($('f-timeout').value)||10,
    max_ms:parseInt($('f-maxms').value)||5000,
    expected_codes:$('f-codes').value,
    webhook_url:$('f-webhook').value.trim()||null,
  };
  if(!data.name||!data.target){toast('请填写必填项','err');return}
  try{
    if(eid) await api('/api/monitors/'+eid,{method:'PUT',body:JSON.stringify(data)});
    else await api('/api/monitors',{method:'POST',body:JSON.stringify(data)});
    toast(eid?'已更新':'已创建','ok'); closeMo(); load();
  }catch(e){toast('失败: '+e.message,'err')}
}
async function del(id){
  const m=monitors.find(x=>x.id===id);
  if(!m||!confirm(`确认删除「${m.name}」？`))return;
  try{await api('/api/monitors/'+id,{method:'DELETE'});toast('已删除','ok');if(curDP===id)closeDP();load();}
  catch(e){toast(e.message,'err')}
}
async function pause(id){
  try{await api('/api/monitors/'+id+'/pause',{method:'POST'});toast('已暂停','inf');load();}
  catch(e){toast(e.message,'err')}
}
async function resume(id){
  try{await api('/api/monitors/'+id+'/resume',{method:'POST'});toast('已恢复','ok');load();}
  catch(e){toast(e.message,'err')}
}

// ── detail panel ──
async function openDP(id){
  curDP=id;
  const m=monitors.find(x=>x.id===id); if(!m)return;
  $('dp-name').textContent=m.name;
  $('dp-target').textContent=m.target;
  const badge=$('dp-badge');
  badge.textContent=m.status.toUpperCase();
  badge.style.cssText=`background:${sc(m.status)}22;color:${sc(m.status)};border:1px solid ${sc(m.status)}44`;
  $('dp-body').innerHTML='<div style="text-align:center;padding:40px"><span class="spin"></span></div>';
  $('dp').classList.add('on');
  try{
    const [checks,uptime]=await Promise.all([
      api('/api/monitors/'+id+'/checks?limit=50'),
      api('/api/monitors/'+id+'/uptime')
    ]);
    renderDP(m,checks,uptime);
  }catch(e){$('dp-body').innerHTML=`<div style="color:var(--dn)">加载失败</div>`}
}
function renderDP(m,checks,uptime){
  const maxMs=Math.max(...checks.filter(c=>c.ms).map(c=>c.ms),1);
  const bars=checks.slice(0,40).reverse().map(c=>{
    const h=c.ms?Math.max(3,(c.ms/maxMs)*52):3;
    const col=c.status==='up'?'var(--up)':c.status==='down'?'var(--dn)':'var(--pend)';
    return `<div class="bar" style="height:${h}px;background:${col}"></div>`;
  }).join('');
  $('dp-body').innerHTML=`
    <div class="ds">
      <div class="ds-t">UPTIME</div>
      <div class="urow">
        ${[['24H',uptime.day],['7D',uptime.week],['30D',uptime.month]].map(([l,v])=>`
          <div class="ucard">
            <div class="uval" style="color:${v>=99?'var(--up)':v>=90?'var(--pend)':'var(--dn)'}">${v.toFixed(1)}%</div>
            <div class="ulbl">${l}</div>
          </div>`).join('')}
      </div>
    </div>
    <div class="ds">
      <div class="ds-t">LATENCY TREND</div>
      <div class="chart">${bars||'<span style="color:var(--tx3);font-size:11px">暂无数据</span>'}</div>
    </div>
    <div class="ds">
      <div class="ds-t">RECENT CHECKS</div>
      ${checks.slice(0,15).map(c=>`
        <div class="ci">
          <span style="width:8px;height:8px;border-radius:50%;background:${sc(c.status)};flex-shrink:0;display:inline-block"></span>
          <span class="ct">${new Date(c.at+'Z').toLocaleString('zh-CN')}</span>
          <span class="cm">${esc(c.msg||'')}</span>
          <span class="crt">${c.ms?c.ms.toFixed(0)+'ms':'—'}</span>
          ${c.code?`<span style="color:var(--tx3);font-size:10px">${c.code}</span>`:''}
        </div>`).join('') || '<div style="color:var(--tx3);font-size:11px;padding:10px">暂无记录</div>'}
    </div>`;
}
function closeDP(){$('dp').classList.remove('on');curDP=null}

// ── status page ──
async function loadStatus(){
  try{
    const data=await api('/api/status');
    const allOk=data.monitors.every(m=>m.status==='up'||m.status==='paused');
    $('sp-content').innerHTML=`
      <div style="background:${allOk?'rgba(35,209,139,.07)':'rgba(255,95,86,.07)'};border:1px solid ${allOk?'rgba(35,209,139,.25)':'rgba(255,95,86,.25)'};border-radius:8px;padding:18px 22px;margin-bottom:22px;display:flex;align-items:center;gap:14px">
        <div style="width:12px;height:12px;border-radius:50%;background:${allOk?'var(--up)':'var(--dn)'};box-shadow:0 0 8px ${allOk?'var(--up)':'var(--dn)'}"></div>
        <div>
          <div style="font-family:'Bebas Neue';font-size:18px;letter-spacing:1px">${allOk?'ALL SYSTEMS OPERATIONAL':'PARTIAL OUTAGE'}</div>
          <div style="font-size:10px;color:var(--tx3);margin-top:2px">更新于 ${new Date(data.at+'Z').toLocaleString('zh-CN')}</div>
        </div>
      </div>
      ${data.monitors.map(m=>`
        <div class="sp-bar">
          <div class="sp-top">
            <div style="display:flex;align-items:center;gap:9px">
              <div class="dot ${m.status==='up'?'up':m.status==='down'?'dn':''}" style="background:${sc(m.status)}"></div>
              <span style="font-size:14px;font-weight:500">${esc(m.name)}</span>
            </div>
            <span style="padding:2px 10px;border-radius:20px;font-size:10px;font-weight:700;background:${sc(m.status)}22;color:${sc(m.status)}">${m.status.toUpperCase()}</span>
          </div>
          <div class="hmap">
            ${m.daily.map(d=>`<div class="hd ${d.s}" data-t="${d.date}"></div>`).join('')}
          </div>
          <div class="hl"><span>90天前</span><span>可用率 ${m.uptime.toFixed(2)}%</span><span>今日</span></div>
        </div>`).join('')||'<div style="color:var(--tx3);padding:40px;text-align:center">暂无监控数据</div>'}`;
  }catch(e){$('sp-content').innerHTML=`<div style="color:var(--dn)">加载失败: ${e.message}</div>`}
}

// ── alerts (derived from check history) ──
async function loadAlerts(){
  try{
    // 从所有监控的最近记录里找状态变化
    if(!monitors.length) monitors=await api('/api/monitors');
    const events=[];
    for(const m of monitors){
      const checks=await api('/api/monitors/'+m.id+'/checks?limit=100');
      for(let i=0;i<checks.length-1;i++){
        if(checks[i].status!==checks[i+1].status){
          events.push({monitor:m.name,status:checks[i].status,msg:checks[i].msg,at:checks[i].at});
        }
      }
    }
    events.sort((a,b)=>new Date(b.at)-new Date(a.at));
    $('al-list').innerHTML=events.slice(0,60).map(e=>`
      <div class="al ${e.status==='up'?'up':'dn'}">
        <div style="width:7px;height:7px;border-radius:50%;background:${sc(e.status)};flex-shrink:0;margin-top:3px"></div>
        <div class="al-m">
          <strong>${esc(e.monitor)}</strong> — ${e.status==='up'?'服务恢复':'服务宕机'}
          <div style="font-size:10px;color:var(--tx3);margin-top:2px">${esc(e.msg||'')}</div>
        </div>
        <div class="al-t">${ago(e.at)}前</div>
      </div>`).join('')||'<div style="color:var(--tx3);padding:60px;text-align:center;font-size:11px">暂无告警记录</div>';
  }catch(e){$('al-list').innerHTML=`<div style="color:var(--dn)">加载失败</div>`}
}

// ── init ──
load();
setInterval(()=>{ if(curPage==='dash')load(); },30000);
setInterval(()=>$('tick').textContent=new Date().toLocaleTimeString('zh-CN'),1000);
</script>
</body>
</html>"""

STATUS_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Status — Uptime</title>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=Bebas+Neue&display=swap" rel="stylesheet">
<style>
*{box-sizing:border-box;margin:0;padding:0}
:root{--bg:#07090c;--s1:#0e1117;--bd:#1e2530;--tx:#c9d1d9;--tx2:#6e7f94;--tx3:#3a4455;--up:#23d18b;--dn:#ff5f56;--pend:#f0a500;--acc:#00c8ff}
body{background:var(--bg);color:var(--tx);font-family:'IBM Plex Mono',monospace;min-height:100vh}
body::after{content:'';position:fixed;inset:0;background:repeating-linear-gradient(0deg,transparent,transparent 2px,rgba(0,0,0,.04) 2px,rgba(0,0,0,.04) 4px);pointer-events:none}
.wrap{max-width:760px;margin:0 auto;padding:60px 20px;position:relative}
.hd{text-align:center;margin-bottom:50px}
.brand{font-family:'Bebas Neue';font-size:36px;letter-spacing:4px;color:var(--acc)}
.sub{font-size:9px;letter-spacing:3px;color:var(--tx3);margin-top:4px}
.overall{border-radius:8px;padding:20px 24px;margin-bottom:28px;display:flex;align-items:center;gap:14px;border:1px solid}
.pulse{width:14px;height:14px;border-radius:50%;flex-shrink:0;position:relative}
.pulse::after{content:'';position:absolute;inset:-5px;border-radius:50%;border:1.5px solid;animation:pr 2s infinite}
@keyframes pr{0%{opacity:.6;transform:scale(1)}100%{opacity:0;transform:scale(2.2)}}
.ok{background:var(--up)}.ok::after{border-color:var(--up)}
.bad{background:var(--dn)}.bad::after{border-color:var(--dn)}
.ot{font-family:'Bebas Neue';font-size:20px;letter-spacing:2px}
.os{font-size:10px;color:var(--tx3);margin-top:2px}
.card{background:var(--s1);border:1px solid var(--bd);border-radius:8px;padding:18px 20px;margin-bottom:10px}
.ctop{display:flex;align-items:center;justify-content:space-between;margin-bottom:14px}
.cn{display:flex;align-items:center;gap:9px;font-size:14px;font-weight:500}
.dot{width:9px;height:9px;border-radius:50%;flex-shrink:0}
.dot.up{background:var(--up);box-shadow:0 0 6px var(--up)}
.dot.down{background:var(--dn);box-shadow:0 0 8px var(--dn);animation:bk 1.4s infinite}
@keyframes bk{0%,100%{opacity:1}50%{opacity:.3}}
.badge{padding:2px 10px;border-radius:20px;font-size:9px;font-weight:700;letter-spacing:1px}
.hmap{display:flex;gap:2px;height:20px}
.hd2{flex:1;border-radius:2px;background:var(--bd);cursor:default;position:relative}
.hd2:hover::after{content:attr(data-t);position:absolute;bottom:calc(100%+5px);left:50%;transform:translateX(-50%);background:var(--s1);border:1px solid var(--bd);color:var(--tx);font-size:10px;padding:3px 7px;border-radius:3px;white-space:nowrap;z-index:10;pointer-events:none}
.hd2.up{background:var(--up);opacity:.65}
.hd2.down{background:var(--dn)}
.hd2.degraded{background:var(--pend)}
.cl{display:flex;justify-content:space-between;font-size:9px;color:var(--tx3);margin-top:4px;letter-spacing:.5px}
.note{font-size:10px;color:var(--tx3);margin-top:6px}
.ft{text-align:center;margin-top:50px;padding-top:20px;border-top:1px solid var(--bd);font-size:10px;color:var(--tx3)}
.ft a{color:var(--acc);text-decoration:none}
</style>
</head>
<body>
<div class="wrap">
  <div class="hd">
    <div class="brand">UPTIME</div>
    <div class="sub">SERVICE STATUS</div>
  </div>
  <div id="overall"></div>
  <div id="cards"></div>
  <div class="ft">Powered by <a href="/">Uptime Monitor</a> · <span id="upd">—</span></div>
</div>
<script>
function sc(s){return{up:'var(--up)',down:'var(--dn)',pending:'var(--pend)',paused:'var(--tx3)'}[s]||'var(--tx2)'}
function ago(iso){const s=Math.floor((Date.now()-new Date(iso+(iso.endsWith('Z')?'':'Z')).getTime())/1000);if(s<60)return s+'秒';if(s<3600)return Math.floor(s/60)+'分';return Math.floor(s/3600)+'时'}
function esc(s){return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}
async function load(){
  const data=await fetch('/api/status').then(r=>r.json());
  const allOk=data.monitors.every(m=>m.status==='up'||m.status==='paused');
  document.getElementById('overall').innerHTML=`
    <div class="overall" style="background:${allOk?'rgba(35,209,139,.06)':'rgba(255,95,86,.06)'};border-color:${allOk?'rgba(35,209,139,.25)':'rgba(255,95,86,.25)'}">
      <div class="pulse ${allOk?'ok':'bad'}"></div>
      <div><div class="ot">${allOk?'ALL SYSTEMS OPERATIONAL':'PARTIAL OUTAGE'}</div>
        <div class="os">${data.monitors.filter(m=>m.status==='up').length} / ${data.monitors.length} 在线</div></div>
    </div>`;
  document.getElementById('cards').innerHTML=data.monitors.map(m=>`
    <div class="card">
      <div class="ctop">
        <div class="cn">
          <div class="dot ${m.status}"></div>
          <span>${esc(m.name)}</span>
          <span style="font-size:9px;color:var(--tx3);text-transform:uppercase">${m.type}</span>
        </div>
        <span class="badge" style="background:${sc(m.status)}22;color:${sc(m.status)};border:1px solid ${sc(m.status)}44">${m.status.toUpperCase()}</span>
      </div>
      <div class="hmap">${m.daily.map(d=>`<div class="hd2 ${d.s}" data-t="${d.date}"></div>`).join('')}</div>
      <div class="cl"><span>90天前</span><span>${m.uptime.toFixed(2)}% 可用</span><span>今日</span></div>
      <div class="note">${m.last_ms?'延迟 '+m.last_ms.toFixed(0)+'ms · ':''} ${m.last_check?ago(m.last_check)+'前检测':'未检测'}</div>
    </div>`).join('')||'<div style="color:var(--tx3);text-align:center;padding:60px">暂无数据</div>';
  document.getElementById('upd').textContent='更新于 '+new Date(data.at+'Z').toLocaleString('zh-CN');
}
load(); setInterval(load,60000);
</script>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def dashboard():
    return HTMLResponse(DASHBOARD_HTML)


@app.get("/status", response_class=HTMLResponse, include_in_schema=False)
async def status_page():
    return HTMLResponse(STATUS_HTML)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host=os.getenv("HOST", "0.0.0.0"),
                port=int(os.getenv("PORT", 8000)))
