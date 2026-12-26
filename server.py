"""MAZARIA cull-cow sales server: the API behind the Android app and the web app.

All rules live in engine.py. This file decides who sees what (screens are built
here, "server-driven", so most changes need no new app version), sends
notifications (in-app + Firebase push) and runs the 30-second clock.

Run:   python server.py serve             (port 8080)
       python server.py owner "Ayoub"     (prints the owner's first login code)
"""
import asyncio
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import secrets
import sys
import tempfile
import time
import zipfile
from datetime import timedelta

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from engine import ROLES, Engine, RuleError, parse_amount, parse_places, parse_rate
from texts import tr

def _load_env_file():
    """Read .env next to this file (KEY=value, # comments allowed) without overriding real environment variables."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    for line in open(path, encoding="utf-8"):
        line = line.split(" #")[0].split("\t#")[0].strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env_file()
logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("cullcow")

DATA = os.getenv("DATA_DIR", "data")
MEDIA = os.path.join(DATA, "media")
os.makedirs(MEDIA, exist_ok=True)
HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(HERE, "web")
APK = os.path.join(DATA, "mazaria-cullcow.apk")

E = Engine(os.path.join(DATA, "cullcow.db"), cfg=dict(
    ref_price_kg=float(os.getenv("REF_PRICE_KG", "0")),
    reserve_pct=float(os.getenv("RESERVE_PCT", "0.90")),
    confirm_minutes=int(os.getenv("CONFIRM_MINUTES", "15")),
    pickup_hours=float(os.getenv("PICKUP_HOURS", "2")),
    preg_min_months=int(os.getenv("PREG_MIN_MONTHS", "7")),
    preg_deduct_kg=float(os.getenv("PREG_DEDUCT_KG", "40")),
    death_window_minutes=int(os.getenv("DEATH_WINDOW_MINUTES", "60")),
    farms=parse_places(os.getenv("FARMS", "")),
    abattoirs=parse_places(os.getenv("ABATTOIRS", "")),
    geofence_m=float(os.getenv("GEOFENCE_M", "400")),
    track_gap_minutes=int(os.getenv("TRACK_GAP_MINUTES", "20")),
    track_max_hours=float(os.getenv("TRACK_MAX_HOURS", "8")),
    death_needs_track=os.getenv("DEATH_NEEDS_TRACK", "0") == "1",
    enforce_credit=os.getenv("ENFORCE_CREDIT", "1") == "1",
    credit_multiple=float(os.getenv("CREDIT_MULTIPLE", "1")),
    default_weight_kg=float(os.getenv("DEFAULT_WEIGHT_KG", "600")),
    topup_grace_minutes=int(os.getenv("TOPUP_GRACE_MINUTES", "30")),
))

E.db.executescript("""
CREATE TABLE IF NOT EXISTS accounts(
  id INTEGER PRIMARY KEY, uid INTEGER UNIQUE, kind TEXT, name TEXT, token_hash TEXT UNIQUE, push_token TEXT,
  lang TEXT, created_at TEXT, last_seen TEXT, status TEXT DEFAULT 'active');
CREATE TABLE IF NOT EXISTS owner_invites(code TEXT PRIMARY KEY, name TEXT, used INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS inbox(id INTEGER PRIMARY KEY, uid INTEGER, ts TEXT, text TEXT, lot_id INTEGER,
  seen INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS files(id TEXT PRIMARY KEY, path TEXT, mime TEXT, kind TEXT, uid INTEGER, ts TEXT);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
""")
E.db.commit()


# ---------------------------------------------------------------- settings set in the app (owner)
def _kv(k, v=None):
    if v is None:
        r = E.q1("SELECT v FROM kv WHERE k=?", k)
        return r["v"] if r else None
    E.x("INSERT OR REPLACE INTO kv VALUES(?,?)", k, v)


def load_settings():
    """Price, farm gates and abattoirs live in the database (menu → Settings).
    The .env values are only first-time defaults."""
    if _kv("ref_price_kg") is not None:
        E.cfg["ref_price_kg"] = float(_kv("ref_price_kg"))
    if _kv("reserve_pct") is not None:
        E.cfg["reserve_pct"] = float(_kv("reserve_pct"))
    for key in ("farms", "abattoirs"):
        if _kv(key) is not None:
            E.cfg[key] = [tuple(x) for x in json.loads(_kv(key))]


def save_places(key, places):
    _kv(key, json.dumps([list(p) for p in places]))
    E.cfg[key] = places


def parse_point(text):
    """'35.1234,-6.1234', a Google Maps link (…@35.1,-6.1… or …q=35.1,-6.1…) → (lat, lon)."""
    m = re.search(r"(-?\d{1,2}\.\d+)\s*,\s*(-?\d{1,3}\.\d+)", str(text or ""))
    if not m:
        raise RuleError("Location not understood: use the 📍 button, or paste '35.12345,-6.12345' or a Google Maps link")
    lat, lon = float(m[1]), float(m[2])
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise RuleError("Location out of range")
    return lat, lon


load_settings()


def _secret():
    if os.getenv("APP_SECRET"):
        return os.getenv("APP_SECRET").encode()
    p = os.path.join(DATA, "secret.key")
    if not os.path.exists(p):
        with open(p, "w") as f:
            f.write(secrets.token_hex(32))
    return open(p).read().strip().encode()


SECRET = _secret()


# ---------------------------------------------------------------- helpers
def fmt(v):
    d = E.dt(v) if isinstance(v, str) else v
    return d.strftime("%d/%m %H:%M") if d else "-"


def money(v):
    return f"{v or 0:,.0f}".replace(",", " ")


def rate(v):
    return f"{v:g}"


def H(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Me:
    def __init__(self, acc):
        self.acc, self.uid, self.name = acc, acc["uid"], acc["name"]
        self.role, self.row, self.farms = None, None, []
        if acc["kind"] == "owner":
            self.role = "owner"
        else:
            st = E.staff_by_tg(self.uid)
            b = E.butcher_by_tg(self.uid)
            d = E.driver_by_tg(self.uid)
            if st:
                self.role, self.row = st["role"], st
                self.farms = [f for f in (st["farm"] or "").split(",") if f]
            elif b:
                self.role, self.row = "butcher", b
            elif d:
                self.role, self.row = "driver", d
        default = self.row["lang"] if self.role in ("butcher", "driver") else "en"
        self.lang = acc["lang"] or default

    def t(self, key, **kw):
        return tr(self.lang, key, **kw)

    def has(self, *roles):
        return self.role == "owner" or self.role in roles

    @property
    def actor(self):
        return f"tg:{self.uid}"  # engine actor format (uid of the app account)


def account_by_token(token):
    if not token:
        return None
    return E.q1("SELECT * FROM accounts WHERE token_hash=? AND status='active'", H(token))


def owners():
    return {r["uid"] for r in E.q("SELECT uid FROM accounts WHERE kind='owner' AND status='active'")}


def R(*roles, farm=None):
    return E.staff_tg(roles, farm)


def OPS(farm=None):
    return R("manager", "cashier", "supervisor", farm=farm)


def MONEY():
    return owners() | R("supervisor")


def CONTROL():
    return owners() | R("supervisor", "controller")


def lot_farm(lid):
    lot = E.lot(lid)
    return lot["farm"] if lot else None


def uid_lang(uid):
    acc = E.q1("SELECT * FROM accounts WHERE uid=?", uid)
    return Me(acc).lang if acc else "ar"


# ---------------------------------------------------------------- notifications
PUSHQ: asyncio.Queue = None


def notify(uids, text, lot=None):
    for u in set(uids or ()):
        if u is None:
            continue
        E.x("INSERT INTO inbox(uid,ts,text,lot_id) VALUES(?,?,?,?)", u, E.ts(), text, lot)
        if PUSHQ is not None:
            PUSHQ.put_nowait((u, text, lot))


def tell_butcher(bid, key, lot=None, **kw):
    b = E.butcher(bid)
    if b and b["tg_id"]:
        notify([b["tg_id"]], tr(uid_lang(b["tg_id"]), key, **kw), lot)


def tracker_row(a):
    return E.driver(a["driver_id"]) if a["driver_id"] else E.butcher(a["butcher_id"])


def tell_tracker(a, key, **kw):
    if a["tracker_tg"]:
        notify([a["tracker_tg"]], tr(uid_lang(a["tracker_tg"]), key, **kw), a["lot_id"])


class Push:
    """Firebase Cloud Messaging (HTTP v1). Off unless FCM_SERVICE_ACCOUNT points to the JSON key."""

    def __init__(self):
        self.path = os.getenv("FCM_SERVICE_ACCOUNT")
        self.creds, self.project = None, None
        if self.path and os.path.exists(self.path):
            from google.oauth2 import service_account
            self.creds = service_account.Credentials.from_service_account_file(
                self.path, scopes=["https://www.googleapis.com/auth/firebase.messaging"])
            self.project = json.load(open(self.path))["project_id"]

    @property
    def on(self):
        return self.creds is not None

    def _token(self):
        import google.auth.transport.requests
        if not self.creds.valid:
            self.creds.refresh(google.auth.transport.requests.Request())
        return self.creds.token

    async def send(self, push_token, text, lot):
        import httpx
        tok = await asyncio.to_thread(self._token)
        body = {"message": {"token": push_token, "notification": {"title": "MAZARIA", "body": text[:240]},
                            "data": {"lot": str(lot or "")}, "android": {"priority": "high"}}}
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.post(f"https://fcm.googleapis.com/v1/projects/{self.project}/messages:send",
                             headers={"Authorization": f"Bearer {tok}"}, json=body)
            if r.status_code == 404:  # app uninstalled / token expired
                E.x("UPDATE accounts SET push_token=NULL WHERE push_token=?", push_token)


PUSH = Push()


async def push_worker():
    while True:
        uid, text, lot = await PUSHQ.get()
        if not PUSH.on:
            continue
        acc = E.q1("SELECT push_token FROM accounts WHERE uid=? AND push_token IS NOT NULL", uid)
        if acc:
            try:
                await PUSH.send(acc["push_token"], text, lot)
            except Exception as ex:  # noqa: BLE001
                log.warning("push failed: %s", ex)


# ---------------------------------------------------------------- media
def media_url(file_id, ttl=86400):
    if not file_id or not str(file_id).startswith("m:"):
        return None
    fid = file_id[2:]
    exp = int(time.time()) + ttl
    sig = hmac.new(SECRET, f"{fid}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]
    return f"/media/{fid}?e={exp}&s={sig}"


def media_list(items):
    out = []
    for kind, fid in items:
        u = media_url(fid)
        if u:
            out.append({"kind": kind, "url": u})
    return out


def file_kind(file_id):
    r = E.q1("SELECT kind FROM files WHERE id=?", file_id[2:]) if file_id and file_id.startswith("m:") else None
    return r["kind"] if r else "photo"


# ---------------------------------------------------------------- UI building blocks
def card(cid, title, body="", media=None, actions=None, tone="info"):
    return dict(id=cid, title=title, body=body, media=media or [], actions=actions or [], tone=tone)


def act(action, label, params=None, fields=None, style="primary", confirm=None):
    return dict(action=action, label=label, params=params or {}, fields=fields or [], style=style, confirm=confirm)


def fld(name, label, type="text", required=True, options=None, value=None):
    return dict(name=name, label=label, type=type, required=required, options=options, value=value)


def opts(pairs):
    return [{"value": str(v), "label": str(lab)} for v, lab in pairs]


def report(title, text, media=None):
    return {"report": {"title": title, "text": text, "media": media or []}}


def farm_options():
    return opts((n, n) for n, _, _ in E.cfg["farms"])


# ---------------------------------------------------------------- feed per role
def carrier_label(a):
    c = E.carrier_id(a)
    boss = E.butcher(a["butcher_id"])["name"]
    return c["name"] if not a["driver_id"] else f"{c['name']} ({c['phone'] or 'no phone'}, for {boss})"


def ident_text(a):
    c = E.carrier_id(a)
    boss = E.butcher(a["butcher_id"])["name"]
    return (f"{c['name']}" + (f" (for {boss})" if a["driver_id"] else "") +
            f"\n📞 {c['phone'] or '-'}  🪪 CIN {c['cin'] or 'NOT ON FILE'}  🚚 {c['plate'] or '-'}")


def butcher_cards(me):
    b, cards = me.row, []
    for l in E.open_lots():
        if E.dt(l["bid_deadline"]) <= E.now() or not E.q1(
                "SELECT 1 FROM invites WHERE lot_id=? AND butcher_id=?", l["id"], b["id"]):
            continue
        own = E.own_bid(l["id"], b["id"])
        body = me.t("lot", desc=l["description"], w=f"{l['weight_kg']:.0f} kg" if l["weight_kg"] else "-",
                    bd=fmt(l["bid_deadline"]), ph=f"{l['pickup_hours']:g}", dw=E.cfg["death_window_minutes"],
                    preg=me.t("preg", m=l["preg_months"], kg=f"{E.deduct_kg(l):g}") if E.deduct_kg(l) else "")
        if E.cfg["enforce_credit"]:
            body += me.t("credit_line", av=money(E.available(b["id"], l["id"])), mx=rate(E.max_rate(b["id"], l)))
        if own:
            body += me.t("my_bid", a=rate(own))
        cards.append(card(f"lot{l['id']}", me.t("lot_title", id=l["id"]), body, media_list(E.media(l["id"])),
                          [act("bid", me.t("btn_bid"), {"lot": l["id"]},
                               [fld("rate", me.t("f_rate"), "number", value=own)])], "new"))
    shorts = {a["id"]: s for a, s in E.coverage(b["id"])}
    for a in E.q("SELECT * FROM awards WHERE butcher_id=? AND status IN ('pending','confirmed') ORDER BY id", b["id"]):
        lot = E.lot(a["lot_id"])
        if shorts.get(a["id"]) and a["topup_by"]:
            cards.append(card(f"cs{a['id']}", me.t("credit_short_title", id=a["lot_id"]),
                              me.t("credit_short", id=a["lot_id"], short=money(shorts[a["id"]]), tb=fmt(a["topup_by"])),
                              tone="warn"))
        if a["status"] == "pending":
            est = me.t("est", t=money(a["amount"] * (lot["weight_kg"] - E.deduct_kg(lot)))) if lot["weight_kg"] else ""
            if E.cfg["enforce_credit"]:
                est += me.t("wcredit", av=money(E.available(b["id"])))
            cards.append(card(f"won{a['id']}", me.t("won_title", id=a["lot_id"]),
                              me.t("won", id=a["lot_id"], a=rate(a["amount"]), est=est, cb=fmt(a["confirm_by"]),
                                   pb=fmt(a["pickup_by"])), media_list(E.media(a["lot_id"])),
                              [act("confirm", me.t("btn_ok"), {"lot": a["lot_id"]}),
                               act("decline", me.t("btn_no"), {"lot": a["lot_id"]}, style="danger",
                                   confirm=me.t("btn_no") + "?")], "good"))
        else:
            ds = E.drivers(b["id"], ready=True)
            choices = [("0", me.t("me"))] + [(d["id"], f"{d['name']} · {d['cin']}") for d in ds]
            cur = "0" if not a["driver_id"] else str(a["driver_id"])
            acts = [act("assign", me.t("btn_assign"), {"lot": a["lot_id"]},
                        [fld("who", me.t("f_who"), "select", options=opts(choices), value=cur)])] if ds else []
            cards.append(card(f"pk{a['id']}", me.t("pickup_title", id=a["lot_id"], pb=fmt(a["pickup_by"])),
                              me.t("pickup", who=carrier_label(a)) + "\n\n" + me.t("who"), actions=acts))
    cards += after_pickup_cards(me, E.q("SELECT * FROM awards WHERE butcher_id=? AND status='picked'", b["id"]))
    return cards


def after_pickup_cards(me, awards):
    out = []
    for a in awards:
        if E.now() > E.dt(a["exit_at"]) + timedelta(hours=E.cfg["claim_window_hours"]):
            continue
        acts = []
        if not a["track_end"] and me.uid in (a["tracker_tg"], E.butcher(a["butcher_id"])["tg_id"]):
            acts.append(act("slaughtered", me.t("btn_slaughter"), {"lot": a["lot_id"]}, confirm=me.t("btn_slaughter") + "?"))
        if not E.q1("SELECT 1 FROM claims WHERE lot_id=? AND kind='death'", a["lot_id"]):
            acts.append(act("claim_death", me.t("btn_death"), {"lot": a["lot_id"]},
                            [fld("files", me.t("f_files"), "files", required=False)], style="danger",
                            confirm=me.t("btn_death") + "?"))
        if me.role == "butcher":
            acts.append(act("claim_seizure", me.t("btn_seize"), {"lot": a["lot_id"]},
                            [fld("files", me.t("f_files_cert"), "files"), fld("seized", me.t("f_seized")),
                             fld("amount", me.t("f_amount"), "number")], style="secondary"))
        if acts:
            out.append(card(f"out{a['id']}", me.t("out_title", id=a["lot_id"]), me.t("out"), actions=acts))
    return out


def driver_cards(me):
    cards = []
    d = me.row
    boss = E.butcher(d["butcher_id"])
    for a in E.q("SELECT * FROM awards WHERE driver_id=? AND status='confirmed'", d["id"]):
        lot = E.lot(a["lot_id"])
        cards.append(card(f"da{a['id']}", me.t("d_assigned_title", b=boss["name"], id=a["lot_id"]),
                          me.t("d_assigned", farm=lot["farm"] or "-", pb=fmt(a["pickup_by"]),
                               dw=E.cfg["death_window_minutes"]), media_list(E.media(a["lot_id"])), tone="new"))
    cards += after_pickup_cards(me, E.q("SELECT * FROM awards WHERE driver_id=? AND status='picked'", d["id"]))
    return cards


def staff_cards(me):
    cards, farms = [], me.farms
    mine = (lambda f: not farms or f in farms)
    r = me.role
    if me.has("vet"):
        for l in E.q("SELECT * FROM lots WHERE status='pending_vet' ORDER BY id"):
            cards.append(card(f"vet{l['id']}", f"🩺 Cow #{l['id']} waiting for vet ({l['farm'] or '-'}, tag {l['tag'] or '-'})",
                              f"{l['description']}\nWeight {l['weight_kg'] or '-'} kg · pregnant {l['preg_months']} mo\n"
                              "Fit for slaughter and transport, and no drug withdrawal running?",
                              media_list(E.media(l["id"])),
                              ([act("vet_ok", "✅ Fit, no withdrawal", {"lot": l["id"]}),
                                act("vet_no", "❌ Not fit", {"lot": l["id"]}, [fld("note", "Why", required=False)],
                                    style="danger")] if r == "vet" else [])
                              + ([act("vetok", "Publish without vet", {"lot": l["id"]}, [fld("reason", "Reason")],
                                      style="secondary")] if r == "owner" else []), "warn"))
        for c in E.q("SELECT * FROM claims WHERE status='pending' AND kind IN ('death','seizure') AND vet_status IS NULL"):
            cards.append(card(f"vc{c['id']}", f"🩺 Claim #{c['id']} · {c['kind']} · cow #{c['lot_id']}",
                              f"{E.butcher(c['butcher_id'])['name']} asks {money(c['amount'])} DH\n{c['reason']}",
                              media_list([(m["kind"], m["file_id"]) for m in E.claim_media(c["id"])]),
                              [act("carcass", "✅ Evidence OK", {"claim": c["id"], "verdict": "ok"},
                                   [fld("note", "Note", required=False)]),
                               act("carcass", "❌ Refuse", {"claim": c["id"], "verdict": "no"},
                                   [fld("note", "Note")], style="danger")] if me.has("vet") else [], "warn"))
    if r in ("guard", "owner"):
        for a in E.q("SELECT * FROM awards WHERE status='confirmed' AND gate_in IS NULL"):
            if mine(lot_farm(a["lot_id"])):
                cards.append(card(f"gi{a['id']}", f"🛡 Expected for cow #{a['lot_id']} before {fmt(a['pickup_by'])}",
                                  ident_text(a) + "\nLet in only this person. Check the CIN.",
                                  actions=[act("gate_in", "✅ Entered", {"lot": a["lot_id"]})]))
        for a in E.q("SELECT * FROM awards WHERE status='picked' AND guard_exit IS NULL"):
            lot = E.lot(a["lot_id"])
            if mine(lot["farm"]) and E.now() - E.dt(a["picked_at"]) < timedelta(hours=12):
                cards.append(card(f"gx{a['id']}", f"💵 Cow #{a['lot_id']} paid — may leave",
                                  f"With {carrier_label(a)}\n🔎 Check the ear tag on the truck: "
                                  f"{lot['tag'] or 'NO TAG RECORDED'}",
                                  actions=[act("gate_exit", "🚪 Exited", {"lot": a["lot_id"]})], tone="good"))
    if r in ("cashier", "supervisor", "owner"):
        for a in E.q("SELECT * FROM awards WHERE status='confirmed' ORDER BY pickup_by"):
            lot = E.lot(a["lot_id"])
            b = E.butcher(a["butcher_id"])
            arr = f"arrived {fmt(a['arrived_at'])}" if a["arrived_at"] else f"not arrived (deadline {fmt(a['pickup_by'])})"
            body = (f"{b['name']} · {rate(a['amount'])} DH/kg · {lot['farm'] or '-'} · tag {lot['tag'] or '-'}\n"
                    f"{ident_text(a)}\n{arr}\nCredit available: {money(E.available(b['id'], a['lot_id']))} DH"
                    + (f" · ⚠️ short {money(a['credit_short'])} until {fmt(a['topup_by'])}" if a["credit_short"] else ""))
            cards.append(card(f"ca{a['id']}", f"⚖️ Cow #{a['lot_id']} to weigh and collect", body, actions=[
                act("weigh", "⚖️ Check weight vs credit", {"lot": a["lot_id"]}, [fld("net_kg", "Net kg (weighbridge)", "number")],
                    style="secondary"),
                act("picked", "💵 Paid — record pickup", {"lot": a["lot_id"]},
                    [fld("net_kg", "Net kg (weighbridge)", "number"), fld("paid", "Cash received (DH)", "number"),
                     fld("ticket", "Ticket no."), fld("files", "Photo of the weighbridge ticket", "files")]),
                act("noshow", "🚫 No-show", {"lot": a["lot_id"]}, style="danger",
                    confirm="Record a no-show and offer the cow to the next bidder?")]))
        for a in E.q("SELECT * FROM awards WHERE status='picked' AND due>paid"):
            cards.append(card(f"ub{a['id']}", f"💵 Cow #{a['lot_id']}: {money(a['due'] - a['paid'])} DH still owed",
                              f"{E.butcher(a['butcher_id'])['name']} · due {money(a['due'])} · paid {money(a['paid'])}",
                              actions=[act("payment", "Record balance paid", {"lot": a["lot_id"]},
                                           [fld("amount", "Amount (DH)", "number")])], tone="warn"))
    if r in ("controller", "owner"):
        for a in E.q("SELECT * FROM awards WHERE status='picked' AND witness_by IS NULL"):
            lot = E.lot(a["lot_id"])
            if mine(lot["farm"]) and E.now() - E.dt(a["picked_at"]) < timedelta(hours=24):
                cards.append(card(f"wt{a['id']}", f"👁 Cow #{a['lot_id']} ({lot['farm'] or '-'}, tag {lot['tag'] or '-'})",
                                  f"Weighed {a['net_kg']:g} kg, {money(a['paid'])} DH paid, leaving with {carrier_label(a)}.\n"
                                  "Tap if you saw the weighing and loading yourself.",
                                  media_list([("photo", a["ticket_photo"])]),
                                  [act("witness", "👁 I witnessed it", {"lot": a["lot_id"]}),
                                   act("check", "🔎 Report a problem", {"lot": a["lot_id"]},
                                       [fld("note", "What you saw"), fld("files", "Photo", "files", required=False)],
                                       style="secondary")]))
    if r in ("manager", "owner"):
        for l in E.q("SELECT * FROM lots WHERE status IN ('open','awarded','pending_vet') ORDER BY id DESC"):
            if r == "owner" or mine(l["farm"]):
                a = E.current_award(l["id"])
                st = {"open": f"bidding until {fmt(l['bid_deadline'])}", "pending_vet": "waiting for vet",
                      "awarded": f"{E.butcher(a['butcher_id'])['name']} · {a['status']}" if a else "awarded"}[l["status"]]
                acts = []
                if r == "owner" and l["status"] in ("open", "pending_vet"):
                    acts = [act("reserve", "🔒 Set reserve", {"lot": l["id"]},
                                [fld("rate", "DH/kg", "number", value=l["reserve"])], style="secondary"),
                            act("cancel_lot", "Cancel", {"lot": l["id"]}, [fld("reason", "Reason")], style="danger")]
                if r == "owner" and a and a["status"] == "confirmed":
                    acts.append(act("allow", "Allow above credit", {"lot": l["id"]}, [fld("reason", "Reason")],
                                    style="secondary"))
                bids = f" · {len(E.latest_bids(l['id']))} bid(s)" if r == "owner" and l["status"] == "open" else ""
                res = f" · reserve {rate(l['reserve'])}" if r == "owner" and l["reserve"] else ""
                cards.append(card(f"ml{l['id']}", f"🐄 #{l['id']} {l['farm'] or '-'} · tag {l['tag'] or '-'}",
                                  f"{st}{bids}{res}\n{l['description']}", media_list(E.media(l["id"])[:1]), acts))
    if r == "owner":
        at = _kv("ref_price_at")
        if not E.cfg["ref_price_kg"] or (at and E.now() - E.dt(at) > timedelta(days=7)):
            cards.insert(0, card("price", "💲 Update the reference price per kg",
                                 f"Current: {rate(E.cfg['ref_price_kg']) + ' DH/kg, set ' + fmt(at) if E.cfg['ref_price_kg'] else 'not set'}"
                                 "\nIt sets the automatic minimum price of new cows.",
                                 actions=[act("set_price", "Update", fields=[
                                     fld("price", "DH/kg (live weight)", "number", value=E.cfg["ref_price_kg"] or None)])],
                                 tone="warn"))
        if not E.cfg["farms"]:
            cards.insert(0, card("gates", "📍 Record the farm gates",
                                 "Needed for automatic arrival times and carcass returns. Stand at each gate and tap 📍.",
                                 actions=[act("set_place", "Record a gate", {"kind": "farm"}, [
                                     fld("name", "Farm", "select", options=opts([(f, f) for f in ("bergha", "khlot", "mograne")])),
                                     fld("where", "Location", "location")])], tone="warn"))
        for l in E.q("SELECT * FROM lots WHERE status='no_sale' AND closed_at>=?", E.ts(E.now() - timedelta(days=3))):
            if E.latest_bids(l["id"]):
                cards.insert(0, card(f"ns{l['id']}", f"⚠️ Cow #{l['id']}: no bid above reserve",
                                     ranking_text(dict(lot=l, ranking=E.ranking(l["id"]))),
                                     actions=[act("accept", "Sell to best bid anyway", {"lot": l["id"]},
                                                  [fld("reason", "Reason")])], tone="warn"))
        for c in E.pending_claims():
            vet = c["vet_status"] or "not checked"
            cards.insert(0, card(f"cl{c['id']}", f"🧾 Claim #{c['id']} · {c['kind']} · cow #{c['lot_id']}",
                                 f"{E.butcher(c['butcher_id'])['name']} asks {money(c['amount'])} DH\n{c['reason']}\n"
                                 f"Vet: {vet}{' — ' + c['vet_note'] if c['vet_note'] else ''}",
                                 media_list([(m["kind"], m["file_id"]) for m in E.claim_media(c["id"])]),
                                 [act("approve", "Approve refund", {"claim": c["id"]},
                                      confirm=None if c["vet_status"] == "ok" or c["kind"] not in ("death", "seizure")
                                      else "The vet has not confirmed. Approve anyway?"),
                                  act("reject", "Reject", {"claim": c["id"]}, style="danger")], "warn"))
    return cards


def menu_for(me):
    r, m = me.role, []
    if r == "butcher":
        m += [dict(action="credit", label=me.t("m_credit")), dict(action="my_drivers", label=me.t("m_drivers")),
              dict(action="add_driver", label=me.t("m_add_driver"),
                   fields=[fld("name", me.t("f_name")), fld("phone", me.t("f_phone")), fld("cin", me.t("f_cin")),
                           fld("plate", me.t("f_plate"), required=False)])]
    if me.has("manager", "vet"):
        choices = me.farms or [n for n, _, _ in E.cfg["farms"]]
        m.append(dict(action="new_lot", label="➕ Post a cull cow", fields=[
            fld("files", "Photos / videos of the cow", "files"), fld("tag", "Ear tag"),
            fld("desc", "Description for butchers (age, condition, reason)", "textarea"),
            fld("weight", "Estimated live weight (kg)", "number", required=False),
            fld("preg", "Months pregnant (0 if open)", "number", value=0),
            fld("farm", "Farm", "select", options=opts((c, c) for c in choices), value=choices[0] if choices else None)
            if choices else fld("farm", "Farm", required=False),
            fld("bid_minutes", "Bidding time (minutes, from publication)", "number", value=45),
            fld("pickup_hours", "Butcher must arrive within (hours)", "number", value=E.cfg["pickup_hours"])]
            + ([fld("reserve", "Secret reserve DH/kg (empty = automatic)", "number", required=False)]
               if r == "owner" else [])))
    if me.has("manager", "cashier", "vet", "supervisor"):
        m.append(dict(action="death_report", label="☠️ Butcher phoned: cow died", fields=[
            fld("lot", "Cow #", "number"), fld("hhmm", "Time of the call (HH:MM)")]))
    if me.has("cashier", "supervisor"):
        m.append(dict(action="deposit", label="💳 Record a deposit top-up", fields=[
            fld("butcher", "Butcher", "select", options=opts((b["id"], b["name"]) for b in E.butchers())),
            fld("amount", "Amount (DH" + (", negative = returned/used)" if me.has("supervisor") else ")"), "number"),
            fld("note", "Note (cash / cheque no.)")]))
    if me.has("supervisor"):
        m += [dict(action="cash", label="💰 Cash per cashier", fields=[fld("day", "Day (YYYY-MM-DD, empty = today)",
                                                                           required=False)]),
              dict(action="banked", label="🏦 Record cash banked", fields=[
                  fld("cashier", "From", "select", options=opts(
                      (s["tg_id"], s["name"]) for s in E.staff_list() if s["tg_id"] and s["role"] in ("cashier", "supervisor"))),
                  fld("amount", "Amount (DH)", "number"), fld("ref", "Bank slip reference")])]
    if me.has("controller", "supervisor"):
        m.append(dict(action="check", label="🔎 Spot check", fields=[fld("lot", "Cow #", "number"),
                                                                     fld("note", "What you saw"),
                                                                     fld("files", "Photo", "files", required=False)]))
    if me.has("supervisor", "controller", "board"):
        m += [dict(action=a, label=lab) for a, lab in [
            ("lots", "🐄 Cows"), ("scorecard", "📊 Butcher scorecard"), ("flags", "🚩 Warning signs"),
            ("credits", "💳 Deposits and money at risk"), ("claims", "🧾 Claims"), ("butchers", "🔪 Butchers"),
            ("drivers", "👷 Pickup employees"), ("verify", "🔐 Check records"), ("export", "⬇️ Export CSV")]]
        m.append(dict(action="lot", label="🔍 One cow in detail", fields=[fld("lot", "Cow #", "number")]))
        m.append(dict(action="track", label="📍 Pickup route", fields=[fld("lot", "Cow #", "number")]))
    if me.has("supervisor", "board"):
        m.append(dict(action="staff", label="👥 Staff"))
        m.append(dict(action="settings", label="⚙️ Settings"))
        if r == "board":
            m.append(dict(action="cash", label="💰 Cash per cashier", fields=[fld("day", "Day (YYYY-MM-DD)", required=False)]))
    if r == "owner":
        m += [dict(action="add_butcher", label="➕ Add a butcher", fields=[
                  fld("name", "Name"), fld("phone", "Phone"), fld("cin", "CIN (if he collects himself)", required=False),
                  fld("lang", "Language", "select", options=opts([("ar", "Darija"), ("fr", "Français")]), value="ar")]),
              dict(action="add_staff", label="➕ Add staff / board", fields=[
                  fld("role", "Role", "select", options=opts((x, x) for x in ROLES)), fld("name", "Name"),
                  fld("farms", "Farms (e.g. bergha,khlot — empty = all)", required=False)]),
              dict(action="butcher_status", label="⛔ Suspend / reactivate a butcher", fields=[
                  fld("butcher", "Butcher", "select", options=opts((b["id"], b["name"]) for b in E.butchers())),
                  fld("status", "Status", "select", options=opts([("suspended", "Suspend"), ("active", "Reactivate")]))]),
              dict(action="staff_change", label="👥 Change / remove staff", fields=[
                  fld("staff", "Person", "select", options=opts((s["id"], f"{s['name']} · {s['role']}") for s in E.staff_list())),
                  fld("op", "Change", "select", options=opts([("remove", "Remove access")] + [(x, "Role: " + x) for x in ROLES])),
                  fld("farms", "Farms (empty = keep)", required=False)]),
              dict(action="driver_block", label="🚫 Block / unblock a pickup employee", fields=[
                  fld("driver", "Employee", "select", options=opts((d["id"], f"{d['name']} ({E.butcher(d['butcher_id'])['name']})")
                                                                  for d in E.drivers())),
                  fld("status", "Status", "select", options=opts([("blocked", "Block"), ("active", "Unblock")]))]),
              dict(action="roles", label="👥 Roles & people"),
              dict(action="add_planned", label="➕ Create codes for everyone planned (staff & board)"),
              dict(action="invite_codes", label="🔑 Unused invite codes"),
              dict(action="set_price", label="💲 Today's price per kg", fields=[
                  fld("price", "Reference live-weight price (DH/kg)", "number", value=E.cfg["ref_price_kg"] or None),
                  fld("pct", "Automatic minimum price (% of it)", "number", required=False,
                      value=round(E.cfg["reserve_pct"] * 100))]),
              dict(action="set_place", label="📍 Set a farm gate / abattoir", fields=[
                  fld("kind", "What", "select", options=opts([("farm", "Farm gate"), ("abattoir", "Abattoir")]), value="farm"),
                  fld("name", "Name (e.g. bergha)"),
                  fld("where", "Location: stand there and tap 📍, or paste coordinates / Google Maps link", "location")]),
              dict(action="remove_place", label="🗑 Remove a farm / abattoir", fields=[
                  fld("place", "Which one", "select", options=opts(
                      [(f"farm:{n}", f"🏠 {n} (farm gate)") for n, _, _ in E.cfg["farms"]] +
                      [(f"abattoir:{n}", f"🔪 {n} (abattoir)") for n, _, _ in E.cfg["abattoirs"]]))]),
              dict(action="settings_owner", label="⚙️ Settings")]
    m.append(dict(action="language", label="🌐 Language / اللغة", fields=[
        fld("lang", "", "select", options=opts([("ar", "الدارجة"), ("fr", "Français"), ("en", "English")]), value=me.lang)]))
    return m


def build_feed(me):
    if me.role == "butcher":
        cards = butcher_cards(me)
    elif me.role == "driver":
        cards = driver_cards(me)
    elif me.role:
        cards = staff_cards(me)
    else:
        cards = []
    tr_award = E.tracking_award(me.uid)
    inbox = [dict(id=r["id"], ts=fmt(r["ts"]), text=r["text"], lot=r["lot_id"], seen=bool(r["seen"]))
             for r in E.q("SELECT * FROM inbox WHERE uid=? ORDER BY id DESC LIMIT 40", me.uid)]
    welcome = ""
    if me.role == "butcher":
        welcome = me.t("welcome", name=me.row["name"])
    elif me.role == "driver":
        welcome = me.t("d_welcome", name=me.row["name"], b=E.butcher(me.row["butcher_id"])["name"])
    return dict(me=dict(name=me.name, role=me.role, lang=me.lang, farms=me.farms), welcome=welcome, cards=cards,
                menu=menu_for(me), inbox=inbox, unread=sum(1 for i in inbox if not i["seen"]),
                tracking=dict(active=bool(tr_award), lot=tr_award["lot_id"] if tr_award else None,
                              text=me.t("track_on", id=tr_award["lot_id"]) if tr_award and me.role in ("butcher", "driver")
                              else (f"📍 Sharing location for cow #{tr_award['lot_id']}" if tr_award else "")),
                push=PUSH.on, poll=30)


# ---------------------------------------------------------------- shared flows (ported from the bot)
def ranking_text(r):
    lot = r["lot"]
    lines = [f"Cow #{lot['id']} ({lot['tag'] or '-'}) — {len(r['ranking'])} bid(s), reserve "
             f"{rate(lot['reserve']) + ' DH/kg' if lot['reserve'] else 'none'}"]
    for d in r["ranking"]:
        lines.append(f"{d['rank']}. {d['name']}: {rate(d['amount'])} DH/kg (counted {rate(d['effective'])}, "
                     f"rel {d['reliability']:.2f}){'' if d['meets_reserve'] else '  < reserve'}"
                     f"{'' if d['covered'] else '  ✗ deposit too low'}")
    return "\n".join(lines)


def send_win(a):
    tell_butcher(a["butcher_id"], "won_title", a["lot_id"], id=a["lot_id"])


def after_award(lid, nxt):
    if nxt:
        send_win(nxt)
        notify(owners(), f"➡️ Cow #{lid} offered to next bidder {E.butcher(nxt['butcher_id'])['name']} at "
                         f"{rate(nxt['amount'])} DH/kg.", lid)
    else:
        notify(owners() | OPS(), f"⚠️ Cow #{lid}: no remaining bidder above reserve. NO SALE.", lid)


def handle_close(r):
    lot, lid = r["lot"], r["lot"]["id"]
    text = "🔔 " + ranking_text(r) + f"\naudit {E.audit_head()}"
    if r["status"] == "awarded":
        a = r["award"]
        name = E.butcher(a["butcher_id"])["name"]
        notify(CONTROL(), text + f"\n🏆 Offered to {name}, must confirm by {fmt(a['confirm_by'])}.", lid)
        notify(OPS(lot["farm"]), f"🔔 Cow #{lid} awarded to {name} at {rate(a['amount'])} DH/kg. "
                                 f"Arrival before {fmt(a['pickup_by'])}.", lid)
        send_win(a)
    elif r["status"] == "no_sale":
        notify(CONTROL(), text + "\n⚠️ All bids below reserve.", lid)
        notify(OPS(lot["farm"]), f"Cow #{lid}: no sale, owner reviewing.", lid)
    else:
        notify(owners() | OPS(lot["farm"]), f"Cow #{lid}: closed with NO bids.", lid)
    winner = r["award"]["butcher_id"] if r["award"] else None
    for d in r["ranking"]:
        if d["butcher_id"] != winner:
            tell_butcher(d["butcher_id"], "lost", lid, id=lid)


def publish(lid):
    lot = E.lot(lid)
    n = 0
    for b in E.eligible_butchers():
        E.record_invite(lid, b["id"])
        tell_butcher(b["id"], "new_lot_push", lid, id=lid, bd=fmt(lot["bid_deadline"]))
        n += 1
    return n


def announce_pickup(a):
    lot = E.lot(a["lot_id"])
    notify(OPS(lot["farm"]), f"🪪 Cow #{a['lot_id']} will be collected by {ident_text(a)}\n"
                             f"Arrive by {fmt(a['pickup_by'])}.", a["lot_id"])
    notify(R("guard", farm=lot["farm"]), f"🛡 Expected for cow #{a['lot_id']} before {fmt(a['pickup_by'])}: "
                                         f"{ident_text(a)}", a["lot_id"])
    tell_tracker(a, "track_on", id=a["lot_id"])


def death_text(lid, r):
    who = E.butcher(r["award"]["butcher_id"])["name"]
    trk = f" {r['positions']} position(s) shared since exit" + ("" if r["positions"] else " ⚠️ NO TRACKING")
    if r["within"]:
        return (f"☠️ Cow #{lid}: {who} reported death {r['minutes']} min after exit (within "
                f"{E.cfg['death_window_minutes']} min). Carcass must come back. Refund claim #{r['claim_id']} of "
                f"{money(r['award']['paid'])} DH waiting for the vet, then the owner." + trk)
    why = (f"past the {E.cfg['death_window_minutes']} min limit" if r["late"]
           else "no location was shared after exit (required)")
    return f"Cow #{lid}: {who} reported death {r['minutes']} min after exit, {why}. Rejected automatically." + trk


def announce_death(lid, r, reporter):
    msg = death_text(lid, r)
    notify(CONTROL() - {reporter}, msg, lid)
    if r["within"]:
        notify(R("vet") - {reporter}, msg + "\n🩺 Inspect the carcass when it is back (card in your app).", lid)


# ---------------------------------------------------------------- actions
ACTIONS = {}


def action(name, *roles):
    def deco(fn):
        ACTIONS[name] = (roles, fn)
        return fn
    return deco


def P(p, key, cast=str, required=True):
    v = p.get(key)
    if v in (None, "") and required:
        raise RuleError(f"missing {key}")
    if v in (None, ""):
        return None
    try:
        return cast(v)
    except (ValueError, TypeError):
        raise RuleError(f"bad {key}")


def files_of(p, key="files"):
    out = []
    for fid in p.get(key) or []:
        if isinstance(fid, str) and fid.startswith("m:") and E.q1("SELECT 1 FROM files WHERE id=?", fid[2:]):
            out.append((file_kind(fid), fid))
    return out


# --- butcher / driver
@action("bid", "butcher")
def a_bid(me, p):
    lid = P(p, "lot", int)
    try:
        amount = parse_rate(str(P(p, "rate")))
    except RuleError:
        return {"error": me.t("bad")}
    try:
        E.place_bid(lid, me.row["id"], amount)
    except RuleError as ex:
        if str(ex) == "credit":
            return {"error": me.t("credit", id=lid, av=money(E.available(me.row["id"], lid)),
                                  mx=rate(E.max_rate(me.row["id"], E.lot(lid))))}
        return {"error": me.t("suspended" if str(ex) == "not_eligible" else "closed", id=lid)}
    return {"message": me.t("saved", a=rate(amount), id=lid, bd=fmt(E.lot(lid)["bid_deadline"]))}


@action("confirm", "butcher")
def a_confirm(me, p):
    lid = P(p, "lot", int)
    try:
        a = E.confirm_award(lid, me.row["id"])
    except RuleError:
        return {"error": me.t("closed", id=lid)}
    notify(OPS(lot_farm(lid)), f"👍 {me.row['name']} confirmed cow #{lid} at {rate(a['amount'])} DH/kg. "
                               f"Must arrive before {fmt(a['pickup_by'])}.", lid)
    if not E.drivers(me.row["id"], ready=True):
        announce_pickup(a)
    return {"message": me.t("confirmed", id=lid, pb=fmt(a["pickup_by"]))}


@action("decline", "butcher")
def a_decline(me, p):
    lid = P(p, "lot", int)
    try:
        nxt, susp = E.decline_award(lid, me.row["id"])
    except RuleError:
        return {"error": me.t("closed", id=lid)}
    notify(owners(), f"↩️ {me.row['name']} declined cow #{lid} (+1 strike).", lid)
    after_award(lid, nxt)
    return {"message": me.t("declined", id=lid) + ("\n" + me.t("suspended") if susp else "")}


@action("assign", "butcher")
def a_assign(me, p):
    lid, did = P(p, "lot", int), P(p, "who", int)
    try:
        a = E.assign_pickup(lid, me.row["id"], did or None)
    except RuleError:
        return {"error": me.t("closed", id=lid)}
    if did:
        d = E.driver(did)
        notify([d["tg_id"]], tr(d["lang"], "d_assigned_title", b=me.row["name"], id=lid), lid)
    announce_pickup(a)
    return {"message": me.t("assigned_b", name=E.carrier(a)[0], id=lid)}


def claim_party(me, lid):
    a = E.q1("SELECT * FROM awards WHERE lot_id=? AND status='picked'", lid)
    if not a:
        return None
    if (me.role == "butcher" and a["butcher_id"] == me.row["id"]) or a["tracker_tg"] == me.uid:
        return a
    return None


@action("slaughtered", "butcher", "driver", "manager", "cashier", "vet", "supervisor", "controller")
def a_slaughtered(me, p):
    lid = P(p, "lot", int)
    if me.role in ("butcher", "driver") and not claim_party(me, lid):
        raise RuleError("not_yours")
    r = E.mark_slaughtered(lid, me.actor)
    notify(owners() | OPS(lot_farm(lid)), f"🔪 Cow #{lid} slaughtered ({carrier_label(r['award'])}) at {fmt(E.now())}, "
                                          f"place: {r['place'] or 'no location'}.", lid)
    tell_tracker(r["award"], "track_stop")
    return {"message": "✅"}


@action("claim_death", "butcher", "driver")
def a_claim_death(me, p):
    lid = P(p, "lot", int)
    if not claim_party(me, lid):
        return {"error": me.t("rc_late", id=lid)}
    r = E.report_death(lid, E.now(), me.actor)
    for kind, fid in files_of(p):
        E.add_claim_media(r["claim_id"], kind, fid, me.actor)
    announce_death(lid, r, me.uid)
    key = "rc_death_ok" if r["within"] else "rc_death_late"
    return {"message": me.t(key, id=lid, m=r["minutes"], w=E.cfg["death_window_minutes"])}


@action("claim_seizure", "butcher")
def a_claim_seizure(me, p):
    lid = P(p, "lot", int)
    files = files_of(p)
    if not files:
        return {"error": me.t("rc_need")}
    try:
        amount = parse_amount(str(P(p, "amount")))
        cid = E.add_butcher_claim(lid, me.row["id"], "seizure", amount, P(p, "seized"), me.actor)
    except RuleError as ex:
        return {"error": me.t("rc_late", id=lid) if str(ex) == "too_late" else me.t("rc_need")}
    for kind, fid in files:
        E.add_claim_media(cid, kind, fid, me.actor)
    notify(CONTROL() | R("vet"), f"🧾 Seizure claim #{cid}: {me.row['name']} asks {money(amount)} DH back on cow #{lid} — "
                                 f"{P(p, 'seized')} ({len(files)} file(s)). Vet review card in the app.", lid)
    return {"message": me.t("rc_saved", cid=cid, id=lid, n=len(files))}


@action("credit", "butcher")
def a_credit(me, p):
    b = me.row
    lines = [me.t("credit_info", dep=money(E.deposit(b["id"])), used=money(E.exposure(b["id"])),
                  av=money(E.available(b["id"])))]
    for a, short in E.coverage(b["id"]):
        st = me.t("st_short", short=money(short), tb=fmt(a["topup_by"] or a["pickup_by"])) if short else me.t("st_ok")
        lines.append(me.t("win_line", id=a["lot_id"], v=money(a["est_value"]), st=st))
    return report(me.t("credit_title"), "\n".join(lines))


@action("my_drivers", "butcher")
def a_my_drivers(me, p):
    ds = E.drivers(me.row["id"])
    return report(me.t("m_drivers"), "\n".join(
        f"{d['name']} · {d['phone'] or ''} · {d['cin']} · {d['plate'] or '-'} · "
        f"{'✅' if d['tg_id'] else '⏳ ' + (d['invite_code'] or '')}{' ⛔' if d['status'] != 'active' else ''}"
        for d in ds) or me.t("no_drivers"))


@action("add_driver", "butcher")
def a_add_driver(me, p):
    try:
        did, code = E.add_driver(me.row["id"], P(p, "name"), P(p, "phone", required=False) or "", me.actor,
                                 cin=P(p, "cin"), plate=P(p, "plate", required=False) or "")
    except RuleError:
        return {"error": me.t("bad_cin")}
    d = E.driver(did)
    notify(owners(), f"👷 {me.row['name']} registered pickup employee #{did} {d['name']} · {d['phone'] or '-'} · "
                     f"CIN {d['cin']} · {d['plate'] or 'no plate'}.")
    return report(me.t("m_add_driver"), me.t("driver_added", name=d["name"], code=code))


# --- manager / vet: cows
@action("new_lot", "manager", "vet")
def a_new_lot(me, p):
    media = files_of(p)
    if not media:
        raise RuleError("At least one photo or video is required")
    minutes = P(p, "bid_minutes", float)
    farm = P(p, "farm", required=False)
    if me.farms and farm not in me.farms:
        farm = me.farms[0]
    needs_vet = bool(R("vet")) and me.role != "vet"
    reserve = parse_rate(str(p["reserve"])) if me.role == "owner" and p.get("reserve") not in (None, "") else None
    lid = E.create_lot(P(p, "tag", required=False) or "", P(p, "desc"), P(p, "weight", float, False),
                       E.now() + timedelta(minutes=minutes), P(p, "pickup_hours", float, False), media, me.actor,
                       reserve, P(p, "preg", int, False) or 0, farm, needs_vet)
    lot = E.lot(lid)
    if needs_vet:
        notify(R("vet"), f"🩺 Cow #{lid} ({farm or '-'}) posted by {me.name}: approve or refuse in the app.", lid)
        if me.role != "owner":
            notify(owners(), f"🆕 Cow #{lid} posted by {me.name} (waiting for vet). Reserve "
                             f"{rate(lot['reserve']) + ' DH/kg' if lot['reserve'] else 'NONE'}.", lid)
        return {"message": f"🩺 Cow #{lid} sent to the vet. Butchers get it as soon as it is approved."}
    n = publish(lid)
    if me.role != "owner":
        notify(owners(), f"🆕 Cow #{lid} posted by {me.name}, sent to {n} butcher(s).", lid)
    return {"message": f"📢 Cow #{lid} published to {n} butcher(s)."}


@action("vet_ok", "vet")
def a_vet_ok(me, p):
    lid = P(p, "lot", int)
    lot = E.vet_decide(lid, True, me.actor)
    n = publish(lid)
    notify(owners() | OPS(lot["farm"]), f"🩺 Vet approved cow #{lid}. Sent to {n} butcher(s), bids until "
                                        f"{fmt(lot['bid_deadline'])}.", lid)
    return {"message": f"✅ Cow #{lid} approved and sent to {n} butcher(s)."}


@action("vet_no", "vet")
def a_vet_no(me, p):
    lid = P(p, "lot", int)
    lot = E.vet_decide(lid, False, me.actor, "vet: " + (P(p, "note", required=False) or "not fit"))
    notify(owners() | OPS(lot["farm"]), f"❌ Vet refused cow #{lid} ({lot['tag'] or '-'}): {lot['note']}.", lid)
    return {"message": f"❌ Cow #{lid} refused."}


@action("vetok", "owner-only")
def a_vetok(me, p):
    lid = P(p, "lot", int)
    E.vet_decide(lid, True, me.actor, "owner without vet: " + P(p, "reason"))
    n = publish(lid)
    notify(R("vet", "supervisor", "controller"), f"⚠️ Cow #{lid} published by the owner WITHOUT vet approval: "
                                                 f"{p['reason']}", lid)
    return {"message": f"Published without vet, sent to {n} butcher(s). Logged."}


@action("carcass", "vet")
def a_carcass(me, p):
    cid, verdict = P(p, "claim", int), P(p, "verdict")
    note = P(p, "note", required=False) or "-"
    c = E.vet_check_claim(cid, verdict == "ok", note, me.actor)
    notify(MONEY(), f"🩺 Vet on claim #{cid} (cow #{c['lot_id']}): {'evidence OK' if verdict == 'ok' else 'REFUSED'} "
                    f"— {note}", c["lot_id"])
    return {"message": "Recorded."}


@action("noshow", "manager", "cashier", "supervisor")
def a_noshow(me, p):
    lid = P(p, "lot", int)
    a, nxt, susp = E.mark_noshow(lid, me.actor)
    tell_butcher(a["butcher_id"], "noshow", lid, id=lid)
    if susp:
        tell_butcher(a["butcher_id"], "suspended", lid)
    notify(CONTROL() - {me.uid}, f"🚫 No-show: {E.butcher(a['butcher_id'])['name']} on cow #{lid}.", lid)
    notify(R("guard", farm=lot_farm(lid)), f"⛔ Cow #{lid}: pickup by {carrier_label(a)} CANCELLED.", lid)
    after_award(lid, nxt)
    return {"message": f"No-show recorded for cow #{lid} (+2 strikes)."}


@action("death_report", "manager", "cashier", "vet", "supervisor")
def a_death_report(me, p):
    from engine import parse_when
    lid = P(p, "lot", int)
    call_at = parse_when(P(p, "hhmm"), E.now())
    if call_at > E.now():
        call_at -= timedelta(days=1)
    r = E.report_death(lid, call_at, me.actor)
    announce_death(lid, r, me.uid)
    return {"message": death_text(lid, r)}


# --- cashier
@action("weigh", "cashier", "supervisor")
def a_weigh(me, p):
    lid = P(p, "lot", int)
    w = E.weigh(lid, P(p, "net_kg", float))
    head = f"⚖️ Cow #{lid}: {w['billable']:g} kg billed × {rate(w['award']['amount'])} = {money(w['due'])} DH."
    if w["ok"]:
        return {"message": head + f"\n✅ Within credit. Collect {money(w['due'])} DH, then record the pickup."}
    notify(MONEY(), head + f" Over the butcher's credit by {money(w['short'])} DH.", lid)
    return {"error": head + f"\n⛔ Over the butcher's credit by {money(w['short'])} DH. Do NOT load. The butcher is told "
                            "to top up; record it, then check again. Not topped up in time = sale cancelled."}


@action("picked", "cashier", "supervisor")
def a_picked(me, p):
    lid = P(p, "lot", int)
    net, paid = P(p, "net_kg", float), parse_amount(str(P(p, "paid")))
    ticket = P(p, "ticket")
    photos = files_of(p)
    if not photos:
        raise RuleError("The ticket photo is required")
    try:
        r = E.mark_picked(lid, net, paid, me.actor, ticket)
    except RuleError as ex:
        if str(ex) == "over_credit":
            w = E.weigh(lid, net)
            notify(MONEY(), f"⛔ Cow #{lid}: worth {money(w['due'])} DH but credit is {money(w['available'])}. "
                            "Staff told not to release.", lid)
            return {"error": f"⛔ NOT RECORDED: {money(w['due'])} DH is over the butcher's credit "
                             f"({money(w['available'])}). Do not let the cow out."}
        raise
    E.attach_ticket(lid, photos[0][1], me.actor)
    a = E.q1("SELECT * FROM awards WHERE id=?", r["award"]["id"])
    who = E.butcher(a["butcher_id"])["name"]
    lot = E.lot(lid)
    msg = (f"✅ Cow #{lid} out with {carrier_label(a)}: {net:g} kg" + (f" - {r['deduct']:g} kg pregnancy" if r["deduct"] else "")
           + f" = {r['billable']:g} kg × {rate(a['amount'])} = {money(r['due'])} DH due, {money(paid)} received, ticket {ticket}."
           + (" Arrived late (+1 strike)." if r["late"] else ""))
    alert = msg if not r["discount"] else (f"🚩 SHORT PAYMENT AT GATE: cow #{lid} {who} paid {money(paid)} vs "
                                           f"{money(r['due'])} due (-{money(r['discount'])}). Recorded by {me.name}.")
    notify(MONEY() - {me.uid}, alert, lid)
    notify(R("controller", farm=lot["farm"]), f"👁 Cow #{lid} weighed and paid: please witness (card in the app).", lid)
    notify(R("guard", farm=lot["farm"]), f"💵 Cow #{lid} paid. Check ear tag {lot['tag'] or '-'} and record the exit.", lid)
    tell_tracker(a, "out_title", id=lid)
    if r["suspended"]:
        tell_butcher(a["butcher_id"], "suspended", lid)
    return {"message": msg}


@action("payment", "cashier", "supervisor")
def a_payment(me, p):
    lid = P(p, "lot", int)
    a = E.add_payment(lid, parse_amount(str(P(p, "amount"))), me.actor)
    notify(MONEY() - {me.uid}, f"💵 Cow #{lid}: balance payment, now {money(a['paid'])} of {money(a['due'])} DH.", lid)
    return {"message": f"Payment recorded: {money(a['paid'])} of {money(a['due'])} DH."}


@action("deposit", "cashier", "supervisor")
def a_deposit(me, p):
    bid, amount = P(p, "butcher", int), P(p, "amount", float)
    if amount < 0 and not me.has("supervisor"):
        raise RuleError("Only the supervisor or owner can record money going out of a deposit")
    E.deposit_add(bid, amount, P(p, "note"), me.actor)
    b = E.butcher(bid)
    notify(MONEY() - {me.uid}, f"💳 {me.name} recorded {money(amount)} DH deposit for {b['name']} ({p['note']}).")
    tell_butcher(bid, "credit_info", None, dep=money(E.deposit(bid)), used=money(E.exposure(bid)),
                 av=money(E.available(bid)))
    return {"message": f"💳 {b['name']}: deposit {money(E.deposit(bid))} DH, available {money(E.available(bid))} DH."}


# --- guard / controller
@action("gate_in", "guard", "manager", "cashier")
def a_gate_in(me, p):
    lid = P(p, "lot", int)
    a = E.gate_in(lid, me.actor)
    late = E.dt(a["gate_in"]) > E.dt(a["pickup_by"])
    notify(OPS(lot_farm(lid)), f"🚪 {carrier_label(a)} entered for cow #{lid} at {fmt(a['gate_in'])} "
                               f"({'LATE' if late else 'on time'}).", lid)
    return {"message": f"✅ Entry recorded {fmt(a['gate_in'])}."}


@action("gate_exit", "guard", "manager", "cashier")
def a_gate_exit(me, p):
    lid = P(p, "lot", int)
    a = E.guard_exit(lid, me.actor)
    notify(OPS(lot_farm(lid)), f"🚪 Cow #{lid} left at {fmt(a['guard_exit'])} with {carrier_label(a)}. Death-claim "
                               f"window until {fmt(E.dt(a['guard_exit']) + timedelta(minutes=E.cfg['death_window_minutes']))}.",
           lid)
    return {"message": f"🚪 Exit recorded {fmt(a['guard_exit'])}."}


@action("witness", "controller")
def a_witness(me, p):
    E.witness(P(p, "lot", int), me.actor)
    return {"message": "👁 Recorded."}


@action("check", "controller", "supervisor")
def a_check(me, p):
    lid = P(p, "lot", int)
    photos = files_of(p)
    cid = E.add_check(lid, P(p, "note"), photos[0][1] if photos else None, me.actor)
    notify(owners(), f"🔎 Spot check #{cid} on cow #{lid} by {me.name}: {p['note']}", lid)
    return {"message": f"Spot check #{cid} recorded."}


# --- supervisor
def cash_text(rep_):
    lines = [f"{rep_['day']}: {rep_['cows']} cow(s) out · {rep_['kg']:g} kg · due {money(rep_['due'])} · "
             f"paid {money(rep_['paid'])} · short {money(rep_['short'])}"]
    for _, d in rep_["people"].items():
        lines.append(f"• {d['name']}: sales {money(d['sale'])} · balances {money(d['balance'])} · deposits "
                     f"{money(d['deposit'] + d['deposit_out'])} · banked {money(-d['banked'])} → ON HAND {money(d['on_hand'])}")
    for key, label in [("no_ticket", "No ticket photo"), ("no_exit", "No gate exit"), ("no_witness", "Not witnessed")]:
        if rep_[key] and (key != "no_witness" or R("controller")):
            lines.append(f"⚠️ {label}: cows {rep_[key]}")
    return "\n".join(lines)


@action("cash", "supervisor", "board")
def a_cash(me, p):
    return report("💰 Cash", cash_text(E.cash_report(P(p, "day", required=False))))


@action("banked", "supervisor")
def a_banked(me, p):
    tg, amount, ref = P(p, "cashier", int), parse_amount(str(P(p, "amount"))), P(p, "ref")
    E.bank(tg, amount, ref, me.actor)
    notify(owners() - {me.uid}, f"🏦 {money(amount)} DH banked from {E.staff_name(tg)} (ref {ref}).")
    return {"message": f"🏦 Recorded {money(amount)} DH banked from {E.staff_name(tg)}."}


# --- reports (supervisor, controller, board, owner)
READERS = ("supervisor", "controller", "board")


@action("lots", *READERS)
def a_lots(me, p):
    lines = []
    for l in E.q("SELECT * FROM lots ORDER BY id DESC LIMIT 30"):
        a = E.q1("SELECT * FROM awards WHERE lot_id=? ORDER BY id DESC LIMIT 1", l["id"])
        extra = f" · {E.butcher(a['butcher_id'])['name']} {rate(a['amount'])} DH/kg {a['status']}" if a else ""
        lines.append(f"#{l['id']} {l['status']} · {l['farm'] or '-'} · {l['tag'] or '-'}{extra}")
    return report("🐄 Cows", "\n".join(lines) or "None yet.")


@action("lot", *READERS)
def a_lot(me, p):
    lid = P(p, "lot", int)
    lot = E.lot(lid)
    if not lot:
        raise RuleError("unknown cow")
    hidden = lot["status"] in ("pending_vet", "open") and me.role != "owner"
    res = "🔒 hidden until close" if hidden else (rate(lot["reserve"]) + " DH/kg" if lot["reserve"] else "none")
    txt = (f"Cow #{lid} [{lot['status']}] {lot['farm'] or '-'} · tag {lot['tag'] or '-'}\n{lot['description']}\n"
           f"Weight {lot['weight_kg'] or '-'} kg · pregnant {lot['preg_months']} mo · reserve {res}\n"
           f"Vet: {lot['vet_by'] or '-'} {fmt(lot['vet_at']) if lot['vet_at'] else ''}")
    if lot["status"] in ("open", "pending_vet"):
        txt += f"\n{len(E.latest_bids(lid))} sealed bid(s) — amounts revealed at close."
    else:
        txt += "\n" + ranking_text(dict(lot=lot, ranking=E.ranking(lid))).split("\n", 1)[-1]
        for a in E.q("SELECT * FROM awards WHERE lot_id=? ORDER BY id", lid):
            txt += f"\n→ {E.butcher(a['butcher_id'])['name']} {rate(a['amount'])} DH/kg: {a['status']}"
            if a["paid"] is not None:
                txt += (f", {a['net_kg']:g} kg → billed {a['billable_kg']:g} kg, due {money(a['due'])}, paid "
                        f"{money(a['paid'])}, ticket {a['ticket'] or '-'}, gate in {fmt(a['gate_in'])}, exit "
                        f"{fmt(a['guard_exit'])}, witness {'yes' if a['witness_by'] else 'no'}")
        for c in E.q("SELECT * FROM claims WHERE lot_id=?", lid):
            txt += f"\n🧾 claim #{c['id']} {c['kind']} {money(c['amount'])} DH · {c['status']} · vet {c['vet_status'] or '-'}"
    media = media_list(E.media(lid))
    a = E.q1("SELECT ticket_photo FROM awards WHERE lot_id=? AND ticket_photo IS NOT NULL", lid)
    if a:
        media += media_list([("photo", a["ticket_photo"])])
    return report(f"🔍 Cow #{lid}", txt, media)


@action("scorecard", *READERS)
def a_scorecard(me, p):
    def pc(v, suf=""):
        return "-" if v is None else f"{v}{suf}"
    out = []
    for s in sorted(E.scorecard(), key=lambda s: -(s["net"] or 0)):
        out.append(f"{s['name']} [{s['status']}]\n  bids {s['bid_on']}/{s['invited']} ({pc(s['participation'], '%')}) · won "
                   f"{s['wins']} · collected {s['picked']}\n  no-show {s['no_shows']} · declined {s['declines']} · on-time "
                   f"{pc(s['on_time_pct'], '%')}\n  claims {s['claims']} (deaths {s['deaths']}, seizures {s['seizures']}, "
                   f"-{money(s['refunds'])}) · net {money(s['net'])} · realised {pc(s['realization_pct'], '%')} · net "
                   f"{pc(s['net_per_kg'])} DH/kg\n  deposit {money(s['deposit'])} · unpaid {money(s['unpaid'])} · available "
                   f"{money(s['available'])} · location shared {pc(s['tracked_pct'], '%')} · strikes {s['strikes']} · "
                   f"reliability {s['reliability']}")
    return report("📊 Butcher scorecard", "\n\n".join(out) or "No butchers yet.")


@action("flags", *READERS)
def a_flags(me, p):
    f = E.flags()
    return report("🚩 Warning signs", "\n\n".join("• " + x for x in f) if f else "✅ No collusion or corruption signals.")


@action("credits", *READERS)
def a_credits(me, p):
    return report("💳 Deposits", "\n".join(
        f"{b['name']}: deposit {money(E.deposit(b['id']))} · in use {money(E.exposure(b['id']))} · unpaid "
        f"{money(E.unpaid(b['id']))} · available {money(E.available(b['id']))}" for b in E.butchers()) or "No butchers.")


@action("claims", *READERS)
def a_claims(me, p):
    rows = E.q("SELECT * FROM claims ORDER BY id DESC LIMIT 30")
    return report("🧾 Claims", "\n".join(
        f"#{c['id']} {c['kind']} · cow {c['lot_id']} · {E.butcher(c['butcher_id'])['name']} · {money(c['amount'])} · "
        f"{c['status']} · vet {c['vet_status'] or '-'} · {len(E.claim_media(c['id']))} file(s)" for c in rows) or "None.",
        media_list([(m["kind"], m["file_id"]) for c in rows[:5] for m in E.claim_media(c["id"])]))


@action("butchers", *READERS)
def a_butchers(me, p):
    return report("🔪 Butchers", "\n".join(
        f"#{b['id']} {b['name']} · {b['phone'] or '-'} · CIN {b['cin'] or '-'} · "
        f"{'linked' if b['tg_id'] else 'code ' + (b['invite_code'] or '-')} · {b['status']} · strikes {E.strike_points(b['id'])}"
        for b in E.butchers()) or "None yet.")


@action("drivers", *READERS)
def a_drivers(me, p):
    return report("👷 Pickup employees", "\n".join(
        f"#{d['id']} {d['name']} · {d['phone'] or '-'} · CIN {d['cin']} · {d['plate'] or '-'} · for "
        f"{E.butcher(d['butcher_id'])['name']} · {'linked' if d['tg_id'] else 'not linked'} · {d['status']}"
        for d in E.drivers()) or "None yet.")


@action("staff", "supervisor", "board")
def a_staff(me, p):
    return report("👥 Staff", "\n".join(
        f"#{s['id']} {s['name']} · {s['role']}{' · ' + s['farm'] if s['farm'] else ''} · "
        f"{'linked' if s['tg_id'] else 'code ' + (s['invite_code'] or '-')} · {s['status']}" for s in E.staff_list()))


@action("verify", *READERS)
def a_verify(me, p):
    ok, n = E.verify_audit()
    return report("🔐 Records", f"✅ Intact: {n} entries, head {E.audit_head()}" if ok
                  else f"🚨 BROKEN at entry {n}: records were edited outside the app.")


@action("export", *READERS)
def a_export(me, p):
    exp = int(time.time()) + 600
    sig = hmac.new(SECRET, f"export:{exp}".encode(), hashlib.sha256).hexdigest()[:32]
    return {"download": f"/export.zip?e={exp}&s={sig}", "message": "Download ready (valid 10 minutes)."}


@action("track", "manager", "cashier", "vet", *READERS)
def a_track(me, p):
    lid = P(p, "lot", int)
    s = E.track_summary(lid)
    a = s["award"]
    txt = (f"{carrier_label(a)} · {s['points']} position(s){' (live)' if s['live'] else ''}\n"
           f"Confirmed {fmt(a['confirmed_at'])} · arrived {fmt(a['arrived_at'])} · left {fmt(a['exit_at'])}\n"
           f"Furthest from farm: {s['max_from_farm_km']} km · tracking "
           f"{'ended: ' + a['track_end_why'] if a['track_end'] else 'ON'}"
           f"{' · slaughter place ' + a['slaughter_place'] if a['slaughter_place'] else ''}")
    if s["last"]:
        txt += f"\nLast position {fmt(s['last']['ts'])}\nRoute: {s['url']}"
    return report(f"📍 Cow #{lid}", txt)


# --- owner
@action("reserve", "owner-only")
def a_reserve(me, p):
    E.set_reserve(P(p, "lot", int), parse_rate(str(P(p, "rate"))), me.actor)
    return {"message": "🔒 Reserve updated."}


@action("accept", "owner-only")
def a_accept(me, p):
    a = E.force_award(P(p, "lot", int), me.actor, P(p, "reason"))
    send_win(a)
    return {"message": f"Offered below reserve to {E.butcher(a['butcher_id'])['name']} at {rate(a['amount'])} DH/kg."}


@action("cancel_lot", "owner-only")
def a_cancel(me, p):
    E.cancel_lot(P(p, "lot", int), me.actor, P(p, "reason"))
    return {"message": "Cancelled."}


@action("allow", "owner-only")
def a_allow(me, p):
    lid = P(p, "lot", int)
    E.allow_over_credit(lid, me.actor, P(p, "reason"))
    notify(OPS(lot_farm(lid)), f"✅ Cow #{lid}: owner allowed release above credit.", lid)
    return {"message": "Allowed."}


@action("approve", "owner-only")
def a_approve(me, p):
    c = E.decide_claim(P(p, "claim", int), True, me.actor)
    tell_butcher(c["butcher_id"], "rc_saved", c["lot_id"], cid=c["id"], id=c["lot_id"], n="✓")
    return {"message": f"Claim #{c['id']} approved."}


@action("reject", "owner-only")
def a_reject(me, p):
    c = E.decide_claim(P(p, "claim", int), False, me.actor)
    return {"message": f"Claim #{c['id']} rejected."}


@action("add_butcher", "owner-only")
def a_add_butcher(me, p):
    bid, code = E.add_butcher(P(p, "name"), P(p, "phone", required=False) or "", P(p, "lang", required=False) or "ar",
                              me.actor, P(p, "cin", required=False))
    return report("➕ Butcher added", f"#{bid} {p['name']}\nInvite code: {code}\nHe installs the app (or opens "
                  f"{PUBLIC() or 'the web address'}/join) and types this code.\n"
                  + ("⚠️ No bids possible until a deposit is recorded." if E.cfg["enforce_credit"] else ""))


@action("add_staff", "owner-only")
def a_add_staff(me, p):
    sid, code = E.add_staff(P(p, "role"), P(p, "name"), P(p, "farms", required=False), me.actor)
    return report("➕ Staff added", f"{p['name']} as {p['role']} (#{sid})\nInvite code: {code}")


@action("butcher_status", "owner-only")
def a_butcher_status(me, p):
    E.set_status(P(p, "butcher", int), P(p, "status"), me.actor)
    return {"message": "Updated."}


@action("staff_change", "owner-only")
def a_staff_change(me, p):
    sid, op = P(p, "staff", int), P(p, "op")
    if op == "remove":
        E.set_staff(sid, me.actor, status="removed")
    else:
        E.set_staff(sid, me.actor, role=op, farm=P(p, "farms", required=False))
    return {"message": "Updated."}


@action("driver_block", "owner-only")
def a_driver_block(me, p):
    E.set_driver_status(P(p, "driver", int), P(p, "status"), me.actor)
    return {"message": "Updated."}


@action("invite_codes", "owner-only")
def a_invite_codes(me, p):
    lines = [f"Butcher {b['name']}: {b['invite_code']}" for b in E.butchers() if b["invite_code"]]
    lines += [f"{s['role']} {s['name']}: {s['invite_code']}" for s in E.staff_list() if s["invite_code"]]
    lines += [f"Employee {d['name']} ({E.butcher(d['butcher_id'])['name']}): {d['invite_code']}"
              for d in E.drivers() if d["invite_code"]]
    return report("🔑 Unused invite codes", "\n".join(lines) or "All codes used.")


def settings_text():
    price = E.cfg["ref_price_kg"]
    when = _kv("ref_price_at")
    lines = [f"Reference price: {rate(price) + ' DH/kg' if price else 'NOT SET'}"
             + (f" (set {fmt(when)})" if when else ""),
             f"Automatic minimum price: {round(E.cfg['reserve_pct'] * 100)}% of it"
             + (f" = {rate(round(price * E.cfg['reserve_pct'], 1))} DH/kg" if price else ""),
             "", "Farm gates:"]
    lines += [f"• {n}: {a:.5f}, {b:.5f}" for n, a, b in E.cfg["farms"]] or ["• none yet"]
    lines += ["", "Abattoirs:"] + ([f"• {n}: {a:.5f}, {b:.5f}" for n, a, b in E.cfg["abattoirs"]] or ["• none"])
    return "\n".join(lines)


@action("settings", "supervisor", "board")
def a_settings(me, p):
    return report("⚙️ Settings", settings_text())


@action("settings_owner", "owner-only")
def a_settings_owner(me, p):
    return report("⚙️ Settings", settings_text())


ROLE_INFO = [
    ("owner", "Owner", "Everything: butchers, staff, secret minimum prices, overrides, refund decisions, settings."),
    ("supervisor", "Supervisor (money)", "Cash held by each cashier, banking, deposits in and out, all reports and alerts. "
     "Cannot set prices, override sales, approve refunds or add butchers."),
    ("cashier", "Cashier", "Weight vs butcher credit before loading, payment, weighbridge ticket photo, balances, deposit "
     "top-ups (in only). Never sees minimum prices or losing bids."),
    ("manager", "Farm manager", "Posts cull cows for his farm(s), reports no-shows and deaths, sees his farms' cows."),
    ("vet", "Vet", "Approves or refuses every cow before butchers see it (fit for slaughter, no drug withdrawal); checks "
     "returned carcasses and seizure certificates before any refund."),
    ("guard", "Gate guard", "Sees who is coming (name, CIN, plate), records entry; checks the ear tag on the truck and records "
     "exit. Own farm only, never prices."),
    ("controller", "Controller", "Independent witness of weighing and loading, spot checks with photos, reads all reports. "
     "Changes nothing. Own farm(s)."),
    ("board", "Board (read-only)", "Every report and record, daily cash report, Sunday summary. Changes nothing."),
]

# names agreed for each role (8–14 Dec 2026); farms as used in the app
PLANNED = [
    ("supervisor", "Khawla", ""),
    ("cashier", "Omar Radi", ""),
    ("manager", "Daoud", "bergha,khlot"),
    ("manager", "Brahim Ghramez", "bergha,khlot"),
    ("manager", "Rachid Jellali", "mograne"),
    ("vet", "Dr Ben Fettah", ""),
    ("controller", "Zakaria", "bergha,khlot"),
    ("controller", "Abdeltif Sghir", "mograne"),
    ("board", "Lalla Fadoua", ""),
    ("board", "Moulay Youssef", ""),
    ("board", "Lalla Houda", ""),
]


def _norm(x):
    return re.sub(r"[^a-z]", "", (x or "").lower())


def staff_status(name, role):
    for st in E.staff_list():
        if _norm(st["name"]) == _norm(name) and st["status"] == "active":
            state = "✅ in the app" if st["tg_id"] else f"⏳ code {st['invite_code']} not used yet"
            return state + ("" if st["role"] == role else f" (currently as {st['role']})")
    return "➖ not added yet"


@action("roles", "owner-only")
def a_roles(me, p):
    out = []
    for role, title, desc in ROLE_INFO:
        out.append(f"■ {title}\n{desc}")
        if role == "owner":
            out.append(f"   • {me.name} ✅")
        names = [(n, f) for r, n, f in PLANNED if r == role]
        extra = [st for st in E.staff_list() if st["role"] == role and st["status"] == "active"
                 and _norm(st["name"]) not in {_norm(n) for n, _ in names}]
        for n, f in names:
            out.append(f"   • {n}{' (' + f + ')' if f else ''} — {staff_status(n, role)}")
        for st in extra:
            out.append(f"   • {st['name']}{' (' + st['farm'] + ')' if st['farm'] else ''} — "
                       f"{'✅ in the app' if st['tg_id'] else '⏳ code ' + (st['invite_code'] or '-')}")
        if role == "guard" and not extra:
            out.append("   • names still to come (one per farm gate)")
        out.append("")
    out.append("Butchers and their pickup employees are listed under 🔪 Butchers and 👷 Pickup employees.")
    return report("👥 Roles & people", "\n".join(out))


@action("add_planned", "owner-only")
def a_add_planned(me, p):
    lines = []
    for role, name, farms in PLANNED:
        if staff_status(name, role).startswith("➖"):
            sid, code = E.add_staff(role, name, farms, me.actor)
            lines.append(f"{name} ({role}{', ' + farms if farms else ''}): {code}")
    return report("🔑 Codes created", "\n".join(lines) + "\n\nSend each person their code. They open "
                  f"{PUBLIC() or 'the app'} (or install the app from /download) and type it." if lines
                  else "Everyone planned is already added. Unused codes: menu → 🔑 Unused invite codes.")


@action("set_price", "owner-only")
def a_set_price(me, p):
    price = parse_rate(str(P(p, "price")))
    old = E.cfg["ref_price_kg"]
    _kv("ref_price_kg", str(price))
    _kv("ref_price_at", E.ts())
    E.cfg["ref_price_kg"] = price
    if p.get("pct") not in (None, ""):
        pct = P(p, "pct", float)
        if not 50 <= pct <= 100:
            raise RuleError("Minimum price must be between 50 and 100 % of the reference price")
        _kv("reserve_pct", str(pct / 100))
        E.cfg["reserve_pct"] = pct / 100
    E.audit(me.actor, "set_ref_price", old=old, new=price, pct=E.cfg["reserve_pct"])
    return {"message": f"Reference price {rate(price)} DH/kg. New cows get a minimum of "
                       f"{rate(round(price * E.cfg['reserve_pct'], 1))} DH/kg (cows already open keep theirs)."}


@action("set_place", "owner-only")
def a_set_place(me, p):
    key = "abattoirs" if P(p, "kind") == "abattoir" else "farms"
    name = re.sub(r"[^a-z0-9_-]", "", P(p, "name").strip().lower().replace(" ", "-"))
    if not name:
        raise RuleError("Name needed (e.g. bergha)")
    lat, lon = parse_point(P(p, "where"))
    places = [x for x in E.cfg[key] if x[0] != name] + [(name, lat, lon)]
    save_places(key, places)
    E.audit(me.actor, "set_place", kind=key, name=name, lat=lat, lon=lon)
    return {"message": f"✅ {name}: {lat:.5f}, {lon:.5f} saved."}


@action("remove_place", "owner-only")
def a_remove_place(me, p):
    kind, _, name = P(p, "place").partition(":")
    if not name:
        raise RuleError("Nothing to remove")
    key = "abattoirs" if kind == "abattoir" else "farms"
    save_places(key, [x for x in E.cfg[key] if x[0] != name])
    E.audit(me.actor, "remove_place", kind=key, name=name)
    return {"message": f"Removed {name}."}


@action("language", *ROLES, "butcher", "driver")
def a_language(me, p):
    lang = P(p, "lang")
    if lang in ("ar", "fr", "en"):
        E.x("UPDATE accounts SET lang=? WHERE uid=?", lang, me.uid)
    return {"message": "✅"}


# ---------------------------------------------------------------- clock
def tick():
    for lot in E.due_lots():
        r = E.close_lot(lot["id"])
        if r:
            handle_close(r)
    for a in E.expired_awards():
        nxt, susp = E.decline_award(a["lot_id"], a["butcher_id"], "timeout")
        tell_butcher(a["butcher_id"], "timeout", a["lot_id"], id=a["lot_id"])
        if susp:
            tell_butcher(a["butcher_id"], "suspended", a["lot_id"])
        notify(owners(), f"⌛ {E.butcher(a['butcher_id'])['name']} did not confirm cow #{a['lot_id']} (+1 strike).", a["lot_id"])
        after_award(a["lot_id"], nxt)
    for lot in E.vet_overdue():
        notify(owners() | R("vet"), f"🩺 Cow #{lot['id']} has waited 20 min for the vet.", lot["id"])
    for kind, a, short in E.check_credit():
        b = E.butcher(a["butcher_id"])
        if kind == "short":
            tell_butcher(b["id"], "credit_short", a["lot_id"], id=a["lot_id"], short=money(short), tb=fmt(a["topup_by"]))
            notify(owners() | OPS(), f"💳 {b['name']}: deposit no longer covers cow #{a['lot_id']} (short {money(short)} DH). "
                                     f"Top-up needed before {fmt(a['topup_by'])}, else the sale is cancelled.", a["lot_id"])
        else:
            tell_butcher(b["id"], "credit_ok", a["lot_id"], id=a["lot_id"])
            notify(owners() | OPS(), f"💳 {b['name']}: cow #{a['lot_id']} covered again.", a["lot_id"])
    for a, nxt, susp in E.expired_topups():
        b = E.butcher(a["butcher_id"])
        tell_butcher(b["id"], "credit_cancel", a["lot_id"], id=a["lot_id"], short=money(a["credit_short"]))
        notify(owners() | OPS(), f"❌ Cow #{a['lot_id']}: {b['name']}'s win cancelled, deposit still short.", a["lot_id"])
        notify(R("guard", farm=lot_farm(a["lot_id"])), f"⛔ Cow #{a['lot_id']}: pickup by {carrier_label(a)} CANCELLED.",
               a["lot_id"])
        after_award(a["lot_id"], nxt)
    for a, never in E.tracking_gaps():
        tell_tracker(a, "track_gap", id=a["lot_id"])
        notify(owners() | OPS(), f"📍 Cow #{a['lot_id']}: {carrier_label(a)} " +
               ("has not shared a location since being assigned." if never else
                f"stopped sharing location (last {fmt(a['last_ping'])})."), a["lot_id"])
    for a in E.overdue_pickups():
        notify(owners() | OPS(), f"🚨 Cow #{a['lot_id']}: {E.butcher(a['butcher_id'])['name']} is past the arrival "
                                 f"deadline ({fmt(a['pickup_by'])}).", a["lot_id"])
    now = E.now()
    today = now.date().isoformat()
    if now.hour >= 20 and kv("daily") != today:
        kv("daily", today)
        notify(MONEY() | R("board"), "💰 " + cash_text(E.cash_report()))
        if now.weekday() == 6:
            notify(CONTROL() | R("board"), weekly_text())


def kv(k, v=None):
    return _kv(k, v)


def weekly_text():
    since = E.ts(E.now() - timedelta(days=7))
    sold = E.q("SELECT * FROM awards WHERE status='picked' AND picked_at>=?", since)
    kg = sum(a["billable_kg"] or 0 for a in sold)
    paid = sum(a["paid"] or 0 for a in sold)
    refunds = E.q1("SELECT COALESCE(SUM(amount),0) s FROM claims WHERE status='approved' AND decided_at>=?", since)["s"]
    f = E.flags()
    ok, n = E.verify_audit()
    return (f"📅 Week: {len(sold)} cow(s) · {kg:g} kg · {money(paid)} DH paid · refunds {money(refunds)} · net "
            f"{money(paid - refunds)} DH" + (f" · {(paid - refunds) / kg:.1f} DH/kg" if kg else "") +
            ("\n🚩 " + " | ".join(f) if f else "\n✅ No warning signs.") + f"\nRecords intact: {'yes' if ok else 'NO'} ({n})")


# ---------------------------------------------------------------- HTTP
app = FastAPI(title="MAZARIA cull-cow")


def PUBLIC():
    return os.getenv("PUBLIC_URL", "").rstrip("/")


@app.middleware("http")
async def cors(request: Request, call_next):
    # the Android app loads its screens from inside the app and calls this server
    if request.method == "OPTIONS":
        resp = JSONResponse({})
    else:
        resp = await call_next(request)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp


def me_from(request: Request):
    auth = request.headers.get("authorization", "")
    acc = account_by_token(auth[7:] if auth.lower().startswith("bearer ") else None)
    if not acc:
        raise HTTPException(401, "login required")
    E.x("UPDATE accounts SET last_seen=? WHERE id=?", E.ts(), acc["id"])
    m = Me(acc)
    if not m.role:
        raise HTTPException(403, "access removed")
    return m


@app.post("/api/join")
async def api_join(request: Request):
    body = await request.json()
    code = re.sub(r"\s", "", str(body.get("code", ""))).upper()
    uid = 7_000_000_000 + secrets.randbelow(999_999_999)
    kind, name = None, None
    inv = E.q1("SELECT * FROM owner_invites WHERE code=? AND used=0", code)
    if inv:
        E.x("UPDATE owner_invites SET used=1 WHERE code=?", code)
        kind, name = "owner", inv["name"]
    else:
        for fn, k in ((E.link_butcher, "butcher"), (E.link_driver, "driver"), (E.link_staff, "staff")):
            row = fn(code, uid)
            if row:
                kind, name = k, row["name"]
                break
    if not kind:
        return JSONResponse({"error": "Code not valid or already used / الكود ماشي صحيح / Code invalide"}, 400)
    token = secrets.token_urlsafe(32)
    E.x("INSERT INTO accounts(uid,kind,name,token_hash,created_at,last_seen) VALUES(?,?,?,?,?,?)",
        uid, kind, name, H(token), E.ts(), E.ts())
    E.audit(f"tg:{uid}", "app_join", kind=kind, name=name, device=str(body.get("device", ""))[:80])
    if kind != "owner":
        notify(owners(), f"✅ {name} ({kind}) joined the app.")
    return {"token": token}


@app.get("/api/feed")
async def api_feed(request: Request):
    return build_feed(me_from(request))


@app.post("/api/seen")
async def api_seen(request: Request):
    me = me_from(request)
    E.x("UPDATE inbox SET seen=1 WHERE uid=?", me.uid)
    return {"ok": True}


@app.post("/api/push-token")
async def api_push_token(request: Request):
    me = me_from(request)
    tok = (await request.json()).get("token")
    E.x("UPDATE accounts SET push_token=? WHERE uid=?", tok, me.uid)
    return {"ok": True}


@app.post("/api/action")
async def api_action(request: Request):
    me = me_from(request)
    body = await request.json()
    name, params = body.get("action"), body.get("params") or {}
    if name not in ACTIONS:
        raise HTTPException(404, "unknown action")
    roles, fn = ACTIONS[name]
    allowed = (me.role == "owner") if roles == ("owner-only",) else me.has(*roles)
    if not allowed:
        raise HTTPException(403, "not allowed for your role")
    try:
        res = fn(me, params) or {}
    except RuleError as ex:
        res = {"error": str(ex).replace("_", " ")}
    except Exception as ex:  # noqa: BLE001
        log.exception("action %s failed", name)
        res = {"error": f"Error: {ex}"}
    res.setdefault("refresh", True)
    return res


@app.post("/api/upload")
async def api_upload(request: Request, file: UploadFile = File(...)):
    me = me_from(request)
    fid = secrets.token_urlsafe(16)
    mime = file.content_type or mimetypes.guess_type(file.filename or "")[0] or "application/octet-stream"
    ext = mimetypes.guess_extension(mime) or os.path.splitext(file.filename or "")[1] or ""
    path = os.path.join(MEDIA, fid + ext)
    size = 0
    with open(path, "wb") as f:
        while chunk := await file.read(1 << 20):
            size += len(chunk)
            if size > 80 << 20:
                f.close()
                os.remove(path)
                raise HTTPException(413, "file too large (max 80 MB)")
            f.write(chunk)
    kind = "photo" if mime.startswith("image/") else "video" if mime.startswith("video/") else "document"
    E.x("INSERT INTO files VALUES(?,?,?,?,?,?)", fid, path, mime, kind, me.uid, E.ts())
    return {"id": "m:" + fid, "kind": kind, "url": media_url("m:" + fid)}


@app.post("/api/ping")
async def api_ping(request: Request):
    me = me_from(request)
    pts = await request.json()
    pts = pts if isinstance(pts, list) else [pts]
    events = []
    for pt in pts[-50:]:
        a, ev = E.add_ping(me.uid, float(pt["lat"]), float(pt["lon"]), True)
        if not a:
            return {"tracking": False}
        if ev == "arrived":
            late = E.now() > E.dt(a["pickup_by"])
            notify(OPS(lot_farm(a["lot_id"])) | R("guard", farm=lot_farm(a["lot_id"])),
                   f"🚚 {carrier_label(a)} arrived at the farm for cow #{a['lot_id']} at {fmt(E.now())} "
                   f"({'LATE' if late else 'on time'}).", a["lot_id"])
        elif ev == "returned":
            notify(owners() | OPS() | R("vet"), f"☠️ Carcass of cow #{a['lot_id']} is back at the farm. Vet: inspect it.",
                   a["lot_id"])
            tell_tracker(a, "track_stop")
        events.append(ev)
    return {"tracking": bool(E.tracking_award(me.uid)), "events": [e for e in events if e]}


@app.get("/media/{fid}")
async def media(fid: str, e: int, s: str):
    good = hmac.new(SECRET, f"{fid}:{e}".encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(good, s) or e < time.time():
        raise HTTPException(403, "link expired")
    r = E.q1("SELECT * FROM files WHERE id=?", fid)
    if not r:
        raise HTTPException(404)
    return FileResponse(r["path"], media_type=r["mime"])


@app.get("/export.zip")
async def export_zip(e: int, s: str):
    good = hmac.new(SECRET, f"export:{e}".encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(good, s) or e < time.time():
        raise HTTPException(403, "link expired")
    tmp = tempfile.mkdtemp()
    zpath = os.path.join(tmp, "cullcow-export.zip")
    with zipfile.ZipFile(zpath, "w") as z:
        for p_ in E.export_csv(tmp):
            z.write(p_, os.path.basename(p_))
    return FileResponse(zpath, filename="cullcow-export.zip")


@app.post("/api/admin/apk")
async def upload_apk(request: Request, file: UploadFile = File(...)):
    tok = os.getenv("APK_UPLOAD_TOKEN")
    if not tok or not hmac.compare_digest(request.headers.get("x-upload-token", ""), tok):
        raise HTTPException(403)
    with open(APK + ".part", "wb") as f:
        while chunk := await file.read(1 << 20):
            f.write(chunk)
    os.replace(APK + ".part", APK)
    kv("apk_version", request.headers.get("x-app-version", E.ts()))
    return {"ok": True}


@app.get("/download")
async def download():
    if not os.path.exists(APK):
        return HTMLResponse("The Android app is not uploaded yet.", 404)
    return FileResponse(APK, filename="mazaria-cullcow.apk", media_type="application/vnd.android.package-archive")


@app.get("/api/config")
async def config():
    return {"apk": os.path.exists(APK), "apk_version": kv("apk_version"), "push": PUSH.on}


@app.get("/join")
async def join_page(code: str = ""):
    return RedirectResponse(f"/?code={code}" if code else "/")


@app.get("/health")
async def health():
    return {"ok": True, "time": E.ts()}


if os.path.isdir(WEB):
    app.mount("/", StaticFiles(directory=WEB, html=True), name="web")


@app.on_event("startup")
async def startup():
    global PUSHQ
    PUSHQ = asyncio.Queue()
    asyncio.create_task(push_worker())

    async def clock():
        while True:
            try:
                tick()
            except Exception:  # noqa: BLE001
                log.exception("tick failed")
            await asyncio.sleep(30)
    asyncio.create_task(clock())
    log.info("cull-cow server up · push %s · %d farms", "ON" if PUSH.on else "off", len(E.cfg["farms"]))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "owner":
        code = E.new_code()
        E.x("INSERT INTO owner_invites(code,name) VALUES(?,?)", code, " ".join(sys.argv[2:]) or "Owner")
        print(f"Owner login code: {code}")
    else:
        import uvicorn
        uvicorn.run(app, host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8095")))
