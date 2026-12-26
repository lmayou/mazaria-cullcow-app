"""Cull-cow sealed-bid sales engine: storage, rules, scoring, collusion flags.

No Telegram code in here, so the rules can be tested on their own and reused
later (web dashboard, BoviSync link, etc.).
"""
import csv
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import statistics
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Africa/Casablanca")

DEFAULTS = dict(
    ref_price_kg=0.0,        # market DH/kg live weight; 0 = no automatic reserve
    reserve_pct=0.90,        # auto reserve (DH/kg) = ref price x this
    confirm_minutes=15,      # winner must confirm within this time
    pickup_hours=2,          # butcher must arrive within this (agreed: 1.5-2 h by health)
    preg_min_months=7,       # pregnant this far or more ...
    preg_deduct_kg=40,       # ... -> this many kg off the weighed weight
    death_window_minutes=60, # death reported within this after leaving the farm -> carcass back, refund
    farms=[],                # [(name, lat, lon)] farm gates, for automatic arrival / carcass-return times
    abattoirs=[],            # [(name, lat, lon)] known slaughter places (optional)
    geofence_m=400,          # "at the farm" / "at the abattoir" radius
    track_gap_minutes=20,    # no position for this long while tracking -> alert
    track_max_hours=8,       # stop tracking this long after the cow left, if nobody closed it
    death_needs_track=False, # True = refund refused when no position was shared after exit
    enforce_credit=True,     # bids / awards / loading limited to the butcher's guarantee deposit
    credit_multiple=1.0,     # credit limit = deposit x this
    default_weight_kg=600,   # used to value a cow when no weight estimate was entered
    topup_grace_minutes=30,  # if the shortfall shows up at/after pickup time, this long to top up
    points_credit=1,         # strike points when a win is cancelled for lack of credit
    claim_window_hours=48,   # seizure claims accepted up to this long after the cow left
    suspend_at=4,            # strike points inside the window -> auto-suspended
    strike_window_days=90,
    points_noshow=2, points_decline=1, points_late=1,
    reliability_floor=0.70,  # worst weighting a bid can get
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS butchers(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, phone TEXT, lang TEXT DEFAULT 'ar',
  tg_id INTEGER UNIQUE, invite_code TEXT UNIQUE, status TEXT DEFAULT 'active',
  created_at TEXT);
CREATE TABLE IF NOT EXISTS lots(
  id INTEGER PRIMARY KEY, tag TEXT, description TEXT, weight_kg REAL,
  reserve REAL, bid_deadline TEXT, pickup_hours REAL, status TEXT DEFAULT 'open', preg_months INTEGER DEFAULT 0,
  created_by TEXT, created_at TEXT, closed_at TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS media(lot_id INTEGER, kind TEXT, file_id TEXT);
CREATE TABLE IF NOT EXISTS invites(lot_id INTEGER, butcher_id INTEGER, sent_at TEXT,
  PRIMARY KEY(lot_id, butcher_id));
CREATE TABLE IF NOT EXISTS bids(
  id INTEGER PRIMARY KEY, lot_id INTEGER, butcher_id INTEGER, amount REAL, created_at TEXT);
CREATE TABLE IF NOT EXISTS awards(
  id INTEGER PRIMARY KEY, lot_id INTEGER, butcher_id INTEGER, amount REAL, effective REAL,
  rank INTEGER, status TEXT, created_at TEXT, confirm_by TEXT, pickup_by TEXT,
  confirmed_at TEXT, picked_at TEXT, paid REAL, late INTEGER DEFAULT 0,
  overdue_notified INTEGER DEFAULT 0, below_reserve INTEGER DEFAULT 0, actor TEXT,
  net_kg REAL, billable_kg REAL, due REAL, exit_at TEXT, ticket TEXT);
CREATE TABLE IF NOT EXISTS claims(
  id INTEGER PRIMARY KEY, lot_id INTEGER, butcher_id INTEGER, amount REAL, reason TEXT,
  status TEXT DEFAULT 'pending', created_by TEXT, created_at TEXT, decided_at TEXT,
  kind TEXT DEFAULT 'other');
CREATE TABLE IF NOT EXISTS strikes(
  id INTEGER PRIMARY KEY, butcher_id INTEGER, lot_id INTEGER, kind TEXT, points INTEGER,
  created_at TEXT);
CREATE TABLE IF NOT EXISTS drivers(
  id INTEGER PRIMARY KEY, butcher_id INTEGER, name TEXT, phone TEXT, lang TEXT DEFAULT 'ar',
  tg_id INTEGER UNIQUE, invite_code TEXT UNIQUE, status TEXT DEFAULT 'active', created_at TEXT);
CREATE TABLE IF NOT EXISTS staff(
  id INTEGER PRIMARY KEY, tg_id INTEGER UNIQUE, name TEXT, role TEXT, farm TEXT, invite_code TEXT UNIQUE,
  status TEXT DEFAULT 'active', created_at TEXT);
CREATE TABLE IF NOT EXISTS cash(
  id INTEGER PRIMARY KEY, ts TEXT, tg_id INTEGER, kind TEXT, lot_id INTEGER, butcher_id INTEGER, amount REAL, ref TEXT);
CREATE TABLE IF NOT EXISTS claim_media(
  id INTEGER PRIMARY KEY, claim_id INTEGER, kind TEXT, file_id TEXT, tg_id INTEGER, ts TEXT);
CREATE TABLE IF NOT EXISTS checks(
  id INTEGER PRIMARY KEY, ts TEXT, tg_id INTEGER, lot_id INTEGER, note TEXT, photo TEXT);
CREATE TABLE IF NOT EXISTS deposits(
  id INTEGER PRIMARY KEY, butcher_id INTEGER, amount REAL, note TEXT, actor TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS pings(
  id INTEGER PRIMARY KEY, award_id INTEGER, lot_id INTEGER, butcher_id INTEGER, lat REAL, lon REAL,
  live INTEGER, ts TEXT);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY, ts TEXT, actor TEXT, action TEXT, payload TEXT, prev TEXT, hash TEXT);
"""


class RuleError(Exception):
    """A business rule refused the action (message is a short code)."""


def parse_when(text, now):
    """'3h' / '45m' = from now; '18:00' or '18h30' = next time that clock time
    comes; '2026-12-07 10:00' = absolute."""
    t = text.strip().lower()
    m = re.fullmatch(r"(\d{1,2})[:h](\d{2})", t)
    if m:
        dt = now.replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
        return dt if dt > now else dt + timedelta(days=1)
    m = re.fullmatch(r"\+?(\d+(?:[.,]\d+)?)\s*h", t)
    if m:
        return now + timedelta(hours=float(m[1].replace(",", ".")))
    m = re.fullmatch(r"\+?(\d+)\s*m(in)?", t)
    if m:
        return now + timedelta(minutes=int(m[1]))
    try:
        dt = datetime.fromisoformat(text.strip())
        return dt if dt.tzinfo else dt.replace(tzinfo=TZ)
    except ValueError:
        raise RuleError("bad_time")


def parse_amount(text):
    t = re.sub(r"[\s,]", "", text.strip().lower()).replace("dh", "").replace("mad", "")
    try:
        v = float(t)
    except ValueError:
        raise RuleError("bad_amount")
    if not (0 < v < 1_000_000):
        raise RuleError("bad_amount")
    return round(v)


def dist_m(lat1, lon1, lat2, lon2):
    r = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def nearest(places, lat, lon):
    """(name, metres) of the closest place, or (None, None)."""
    best = min(((n, dist_m(lat, lon, a, b)) for n, a, b in places), key=lambda x: x[1], default=(None, None))
    return best


def parse_places(text):
    """'bergha:35.1,-6.1;khlot:35.2,-6.0' -> [(name, lat, lon)]"""
    out = []
    for part in filter(None, (text or "").split(";")):
        name, coords = part.split(":")
        lat, lon = coords.split(",")
        out.append((name.strip(), float(lat), float(lon)))
    return out


def parse_cin(text):
    """Moroccan CIN: 1-2 letters then digits, e.g. K123456, AB12345."""
    t = re.sub(r"[\s-]", "", (text or "").upper())
    if not re.fullmatch(r"[A-Z]{1,2}\d{3,7}", t):
        raise RuleError("bad_cin")
    return t


def parse_rate(text):
    """Bid in DH per kg live weight, e.g. '24', '23.5', '24,5 dh'."""
    t = re.sub(r"\s", "", text.strip().lower()).replace(",", ".")
    t = re.sub(r"(dh|mad|/kg|kg)", "", t)
    try:
        v = float(t)
    except ValueError:
        raise RuleError("bad_rate")
    if not (5 <= v <= 300):
        raise RuleError("bad_rate")
    return round(v, 2)


MIGRATIONS = [("lots", "preg_months", "INTEGER DEFAULT 0"), ("awards", "net_kg", "REAL"),
              ("awards", "billable_kg", "REAL"), ("awards", "due", "REAL"), ("awards", "exit_at", "TEXT"),
              ("awards", "ticket", "TEXT"), ("claims", "kind", "TEXT DEFAULT 'other'"),
              ("awards", "arrived_at", "TEXT"), ("awards", "track_end", "TEXT"), ("awards", "track_end_why", "TEXT"),
              ("awards", "last_ping", "TEXT"), ("awards", "gap_notified", "INTEGER DEFAULT 0"),
              ("awards", "slaughter_place", "TEXT"), ("awards", "driver_id", "INTEGER"),
              ("awards", "tracker_tg", "INTEGER"), ("awards", "assigned_at", "TEXT"), ("pings", "tg_id", "INTEGER"),
              ("butchers", "cin", "TEXT"), ("drivers", "cin", "TEXT"), ("drivers", "plate", "TEXT"),
              ("awards", "est_value", "REAL"), ("awards", "gate_in", "TEXT"), ("awards", "override", "TEXT"),
              ("awards", "credit_short", "REAL DEFAULT 0"), ("awards", "topup_by", "TEXT"),
              ("lots", "farm", "TEXT"), ("lots", "bid_minutes", "REAL"), ("lots", "vet_by", "TEXT"),
              ("lots", "vet_at", "TEXT"), ("lots", "vet_reminded", "INTEGER DEFAULT 0"),
              ("awards", "ticket_photo", "TEXT"), ("awards", "cashier_tg", "INTEGER"), ("awards", "guard_exit", "TEXT"),
              ("claims", "vet_status", "TEXT"), ("claims", "vet_note", "TEXT"),
              ("awards", "witness_by", "TEXT"), ("awards", "witness_at", "TEXT")]

ROLES = ("supervisor", "cashier", "manager", "vet", "guard", "controller", "board")


def actor_tg(actor):
    m = re.fullmatch(r"tg:(\d+)", str(actor))
    return int(m[1]) if m else None


class Engine:
    def __init__(self, path=":memory:", cfg=None, clock=None):
        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.clock = clock or (lambda: datetime.now(TZ))
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        for table, col, decl in MIGRATIONS:  # older databases
            if col not in [r[1] for r in self.db.execute(f"PRAGMA table_info({table})")]:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        self.db.commit()

    # ---------- helpers ----------
    def new_code(self):
        """6-character invite code, easy to type (no 0/O, 1/I/L)."""
        alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
        while True:
            c = "".join(secrets.choice(alphabet) for _ in range(6))
            if not any(self.q1(f"SELECT 1 FROM {t} WHERE invite_code=?", c) for t in ("butchers", "drivers", "staff")):
                return c
    def now(self):
        return self.clock()

    def ts(self, dt=None):
        return (dt or self.now()).isoformat(timespec="seconds")

    def q(self, sql, *a):
        return self.db.execute(sql, a).fetchall()

    def q1(self, sql, *a):
        return self.db.execute(sql, a).fetchone()

    def x(self, sql, *a):
        cur = self.db.execute(sql, a)
        self.db.commit()
        return cur.lastrowid

    @staticmethod
    def dt(s):
        return datetime.fromisoformat(s) if s else None

    # ---------- tamper-evident audit log ----------
    def _hash(self, prev, ts, actor, action, body):
        return hashlib.sha256(f"{prev}|{ts}|{actor}|{action}|{body}".encode()).hexdigest()

    def audit(self, actor, action, **payload):
        last = self.q1("SELECT hash FROM audit ORDER BY id DESC LIMIT 1")
        prev = last["hash"] if last else "GENESIS"
        ts = self.ts()
        body = json.dumps(payload, sort_keys=True, default=str)
        h = self._hash(prev, ts, str(actor), action, body)
        self.x("INSERT INTO audit(ts,actor,action,payload,prev,hash) VALUES(?,?,?,?,?,?)",
               ts, str(actor), action, body, prev, h)
        return h

    def audit_head(self):
        r = self.q1("SELECT hash FROM audit ORDER BY id DESC LIMIT 1")
        return r["hash"][:12] if r else "-"

    def verify_audit(self):
        prev, n = "GENESIS", 0
        for r in self.q("SELECT * FROM audit ORDER BY id"):
            if r["prev"] != prev or r["hash"] != self._hash(prev, r["ts"], r["actor"], r["action"], r["payload"]):
                return False, r["id"]
            prev, n = r["hash"], n + 1
        return True, n

    # ---------- butchers ----------
    def add_butcher(self, name, phone="", lang="ar", actor="owner", cin=None):
        cin = parse_cin(cin) if cin else None
        code = self.new_code()
        bid = self.x("INSERT INTO butchers(name,phone,lang,invite_code,created_at,cin) VALUES(?,?,?,?,?,?)",
                     name.strip(), phone.strip(), lang if lang in ("ar", "fr") else "ar", code, self.ts(), cin)
        self.audit(actor, "add_butcher", id=bid, name=name, phone=phone, cin=cin)
        return bid, code

    def link_butcher(self, code, tg_id):
        b = self.q1("SELECT * FROM butchers WHERE invite_code=?", code)
        if not b or self.butcher_by_tg(tg_id) or self.driver_by_tg(tg_id) or self.staff_by_tg(tg_id):
            return None
        self.x("UPDATE butchers SET tg_id=?, invite_code=NULL WHERE id=?", tg_id, b["id"])
        self.audit(f"tg:{tg_id}", "link_butcher", id=b["id"])
        return self.butcher(b["id"])

    def butcher(self, bid):
        return self.q1("SELECT * FROM butchers WHERE id=?", bid)

    def butcher_by_tg(self, tg_id):
        return self.q1("SELECT * FROM butchers WHERE tg_id=?", tg_id)

    def butchers(self):
        return self.q("SELECT * FROM butchers ORDER BY id")

    def set_status(self, bid, status, actor):
        self.x("UPDATE butchers SET status=? WHERE id=?", status, bid)
        if status == "active":  # a reactivation clears strikes so they start fresh
            self.x("UPDATE strikes SET points=0 WHERE butcher_id=?", bid)
        self.audit(actor, "butcher_status", id=bid, status=status)

    # ---------- MAZARIA staff roles ----------
    def add_staff(self, role, name, farm=None, actor="owner"):
        if role not in ROLES:
            raise RuleError("bad_role")
        code = self.new_code()
        sid = self.x("INSERT INTO staff(name,role,farm,invite_code,created_at) VALUES(?,?,?,?,?)",
                     name.strip(), role, ",".join(f.strip() for f in (farm or "").lower().split(",") if f.strip()) or None,
                     code, self.ts())
        self.audit(actor, "add_staff", id=sid, role=role, name=name, farm=farm)
        return sid, code

    def link_staff(self, code, tg_id):
        st = self.q1("SELECT * FROM staff WHERE invite_code=?", code)
        if not st or self.staff_by_tg(tg_id) or self.butcher_by_tg(tg_id) or self.driver_by_tg(tg_id):
            return None
        self.x("UPDATE staff SET tg_id=?, invite_code=NULL WHERE id=?", tg_id, st["id"])
        self.audit(f"tg:{tg_id}", "link_staff", id=st["id"])
        return self.q1("SELECT * FROM staff WHERE id=?", st["id"])

    def staff_by_tg(self, tg_id):
        return self.q1("SELECT * FROM staff WHERE tg_id=? AND status='active'", tg_id)

    def staff_list(self):
        return self.q("SELECT * FROM staff ORDER BY role, id")

    def set_staff(self, sid, actor, status=None, role=None, farm=None):
        if role and role not in ROLES:
            raise RuleError("bad_role")
        if status:
            self.x("UPDATE staff SET status=? WHERE id=?", status, sid)
        if role:
            self.x("UPDATE staff SET role=? WHERE id=?", role, sid)
        if farm is not None:
            self.x("UPDATE staff SET farm=? WHERE id=?", farm.lower() or None, sid)
        self.audit(actor, "staff_change", id=sid, status=status, role=role, farm=farm)

    def staff_tg(self, roles, farm=None):
        out = set()
        for r in self.q("SELECT * FROM staff WHERE status='active' AND tg_id IS NOT NULL"):
            farms = [f.strip() for f in (r["farm"] or "").split(",") if f.strip()]
            if r["role"] in roles and (farm is None or not farms or farm in farms):
                out.add(r["tg_id"])
        return out

    def staff_name(self, tg_id):
        r = self.q1("SELECT name FROM staff WHERE tg_id=?", tg_id)
        return r["name"] if r else str(tg_id)

    # ---------- vet gate: fit for slaughter, no drug withdrawal ----------
    def vet_decide(self, lid, ok, actor, note=""):
        lot = self.lot(lid)
        if not lot or lot["status"] != "pending_vet":
            raise RuleError("not_pending")
        if ok:
            dl = self.now() + timedelta(minutes=lot["bid_minutes"] or 60)  # bidding time counts from publication
            self.x("UPDATE lots SET status='open', bid_deadline=?, vet_by=?, vet_at=? WHERE id=?",
                   self.ts(dl), str(actor), self.ts(), lid)
        else:
            self.x("UPDATE lots SET status='rejected', vet_by=?, vet_at=?, note=? WHERE id=?",
                   str(actor), self.ts(), note, lid)
        self.audit(actor, "vet_" + ("ok" if ok else "reject"), lot=lid, note=note)
        return self.lot(lid)

    def vet_overdue(self, minutes=20):
        out = []
        for l in self.q("SELECT * FROM lots WHERE status='pending_vet' AND vet_reminded=0"):
            if self.now() - self.dt(l["created_at"]) > timedelta(minutes=minutes):
                self.x("UPDATE lots SET vet_reminded=1 WHERE id=?", l["id"])
                out.append(l)
        return out

    # ---------- gate exit, ticket photo, carcass check, spot checks ----------
    def guard_exit(self, lid, actor):
        a = self.q1("SELECT * FROM awards WHERE lot_id=? AND status='picked'", lid)
        if not a or a["guard_exit"]:
            raise RuleError("not_released")
        self.x("UPDATE awards SET guard_exit=?, exit_at=? WHERE id=?", self.ts(), self.ts(), a["id"])
        self.audit(actor, "gate_exit", lot=lid)
        return self.q1("SELECT * FROM awards WHERE id=?", a["id"])

    def witness(self, lid, actor):
        """Controller on the ground confirms he saw the weighing/loading of this cow."""
        a = self.q1("SELECT * FROM awards WHERE lot_id=? AND status='picked'", lid)
        if not a or a["witness_by"]:
            raise RuleError("cannot_witness")
        self.x("UPDATE awards SET witness_by=?, witness_at=? WHERE id=?", str(actor), self.ts(), a["id"])
        self.audit(actor, "witness", lot=lid)
        return self.q1("SELECT * FROM awards WHERE id=?", a["id"])

    def attach_ticket(self, lid, file_id, actor):
        self.x("UPDATE awards SET ticket_photo=? WHERE lot_id=? AND status='picked'", file_id, lid)
        self.audit(actor, "ticket_photo", lot=lid)

    def add_butcher_claim(self, lid, bid, kind, amount, reason, actor):
        """Butcher's own claim, e.g. parts seized by the abattoir vet. Evidence is attached after."""
        a = self.q1("SELECT * FROM awards WHERE lot_id=? AND status='picked'", lid)
        if not a or a["butcher_id"] != bid:
            raise RuleError("not_yours")
        if self.now() > self.dt(a["exit_at"]) + timedelta(hours=self.cfg["claim_window_hours"]):
            raise RuleError("too_late")
        if not (0 < amount <= (a["paid"] or 0)):
            raise RuleError("bad_amount")
        cid = self.x("INSERT INTO claims(lot_id,butcher_id,amount,reason,created_by,created_at,kind) VALUES(?,?,?,?,?,?,?)",
                     lid, bid, amount, reason, str(actor), self.ts(), kind)
        self.audit(actor, "butcher_claim", id=cid, lot=lid, kind=kind, amount=amount, reason=reason)
        return cid

    def add_claim_media(self, cid, kind, file_id, actor):
        self.x("INSERT INTO claim_media(claim_id,kind,file_id,tg_id,ts) VALUES(?,?,?,?,?)",
               cid, kind, file_id, actor_tg(actor), self.ts())
        self.audit(actor, "claim_evidence", id=cid, kind=kind)

    def claim_media(self, cid):
        return self.q("SELECT * FROM claim_media WHERE claim_id=? ORDER BY id", cid)

    def vet_check_claim(self, cid, ok, note, actor):
        c = self.q1("SELECT * FROM claims WHERE id=?", cid)
        if not c or c["status"] != "pending":
            raise RuleError("no_claim")
        self.x("UPDATE claims SET vet_status=?, vet_note=? WHERE id=?", "ok" if ok else "refused", note, cid)
        self.audit(actor, "vet_claim", id=cid, ok=ok, note=note)
        return self.q1("SELECT * FROM claims WHERE id=?", cid)

    def add_check(self, lid, note, photo, actor):
        cid = self.x("INSERT INTO checks(ts,tg_id,lot_id,note,photo) VALUES(?,?,?,?,?)",
                     self.ts(), actor_tg(actor), lid, note, photo)
        self.audit(actor, "spot_check", lot=lid, note=note)
        return cid

    # ---------- cash ledger (who holds the money) ----------
    def cash_add(self, tg_id, kind, amount, lot=None, butcher=None, ref=""):
        if tg_id is None:
            return
        self.x("INSERT INTO cash(ts,tg_id,kind,lot_id,butcher_id,amount,ref) VALUES(?,?,?,?,?,?,?)",
               self.ts(), tg_id, kind, lot, butcher, amount, ref)

    def bank(self, cashier_tg, amount, ref, actor):
        if not self.staff_by_tg(cashier_tg):
            raise RuleError("not_staff")
        self.cash_add(cashier_tg, "banked", -abs(amount), None, None, ref)
        self.audit(actor, "banked", cashier=cashier_tg, amount=amount, ref=ref)

    def cash_report(self, day=None):
        day = day or self.now().date().isoformat()
        rows = {}
        for r in self.q("SELECT * FROM cash"):
            d = rows.setdefault(r["tg_id"], dict(name=self.staff_name(r["tg_id"]), sale=0, balance=0, deposit=0,
                                                 deposit_out=0, banked=0, on_hand=0))
            d["on_hand"] += r["amount"]
            if r["ts"].startswith(day):
                d[r["kind"]] += r["amount"]
        sold = self.q("SELECT * FROM awards WHERE status='picked' AND picked_at LIKE ?", day + "%")
        return dict(day=day, people=rows, cows=len(sold), kg=sum(a["billable_kg"] or 0 for a in sold),
                    due=sum(a["due"] or 0 for a in sold), paid=sum(a["paid"] or 0 for a in sold),
                    short=sum(max(0, (a["due"] or 0) - (a["paid"] or 0)) for a in sold),
                    no_ticket=[a["lot_id"] for a in sold if not a["ticket_photo"]],
                    no_exit=[a["lot_id"] for a in sold if not a["guard_exit"]],
                    no_witness=[a["lot_id"] for a in sold if not a["witness_by"]])

    # ---------- butcher's pickup staff ----------
    def add_driver(self, butcher_id, name, phone="", actor=None, cin=None, plate=""):
        b = self.butcher(butcher_id)
        cin = parse_cin(cin)  # mandatory: the guard checks it at the gate
        code = self.new_code()
        did = self.x("INSERT INTO drivers(butcher_id,name,phone,lang,invite_code,created_at,cin,plate) "
                     "VALUES(?,?,?,?,?,?,?,?)", butcher_id, name.strip(), phone.strip(), b["lang"], code, self.ts(),
                     cin, (plate or "").strip().upper())
        self.audit(actor or f"butcher:{butcher_id}", "add_driver", id=did, butcher=butcher_id, name=name, phone=phone,
                   cin=cin, plate=plate)
        return did, code

    def link_driver(self, code, tg_id):
        d = self.q1("SELECT * FROM drivers WHERE invite_code=?", code)
        if not d or self.butcher_by_tg(tg_id) or self.driver_by_tg(tg_id) or self.staff_by_tg(tg_id):
            return None
        self.x("UPDATE drivers SET tg_id=?, invite_code=NULL WHERE id=?", tg_id, d["id"])
        self.audit(f"tg:{tg_id}", "link_driver", id=d["id"])
        return self.driver(d["id"])

    def driver(self, did):
        return self.q1("SELECT * FROM drivers WHERE id=?", did)

    def driver_by_tg(self, tg_id):
        return self.q1("SELECT * FROM drivers WHERE tg_id=?", tg_id)

    def drivers(self, butcher_id=None, ready=False):
        sql, args = "SELECT * FROM drivers WHERE 1=1", []
        if butcher_id is not None:
            sql += " AND butcher_id=?"
            args.append(butcher_id)
        if ready:
            sql += " AND status='active' AND tg_id IS NOT NULL"
        return self.q(sql + " ORDER BY id", *args)

    def set_driver_status(self, did, status, actor):
        self.x("UPDATE drivers SET status=? WHERE id=?", status, did)
        self.audit(actor, "driver_status", id=did, status=status)

    def assign_pickup(self, lid, butcher_id, driver_id=None):
        """Butcher names who comes to collect: himself (None) or one of his staff.
        That person receives the instructions and must share his location."""
        a = self.current_award(lid)
        if not a or a["butcher_id"] != butcher_id or a["status"] != "confirmed":
            raise RuleError("cannot_assign")
        if driver_id:
            d = self.driver(driver_id)
            if not d or d["butcher_id"] != butcher_id or d["status"] != "active" or not d["tg_id"]:
                raise RuleError("bad_driver")
            tg = d["tg_id"]
        else:
            tg = self.butcher(butcher_id)["tg_id"]
        self.x("UPDATE awards SET driver_id=?, tracker_tg=?, assigned_at=?, last_ping=NULL, gap_notified=0 "
               "WHERE id=?", driver_id, tg, self.ts(), a["id"])
        self.audit(f"butcher:{butcher_id}", "assign_pickup", lot=lid, driver=driver_id)
        return self.q1("SELECT * FROM awards WHERE id=?", a["id"])

    def carrier(self, a):
        """(name, phone, lang) of whoever does this pickup."""
        c = self.carrier_id(a)
        return c["name"], c["phone"], c["lang"]

    def carrier_id(self, a):
        """Identity the guard checks: name, phone, CIN, plate."""
        if a["driver_id"]:
            d = self.driver(a["driver_id"])
            return dict(name=d["name"], phone=d["phone"], lang=d["lang"], cin=d["cin"], plate=d["plate"])
        b = self.butcher(a["butcher_id"])
        return dict(name=b["name"], phone=b["phone"], lang=b["lang"], cin=b["cin"], plate=None)

    def gate_in(self, lid, actor):
        a = self.current_award(lid)
        if not a or a["status"] != "confirmed":
            raise RuleError("no_award")
        self.x("UPDATE awards SET gate_in=? WHERE id=? AND gate_in IS NULL", self.ts(), a["id"])
        if not a["arrived_at"]:
            self.x("UPDATE awards SET arrived_at=? WHERE id=?", self.ts(), a["id"])
        self.audit(actor, "gate_in", lot=lid)
        return self.q1("SELECT * FROM awards WHERE id=?", a["id"])

    # ---------- guarantee deposit / credit ----------
    def deposit_add(self, bid, amount, note, actor):
        self.x("INSERT INTO deposits(butcher_id,amount,note,actor,ts) VALUES(?,?,?,?,?)",
               bid, amount, note, str(actor), self.ts())
        if actor_tg(actor) and self.staff_by_tg(actor_tg(actor)):  # cash handled by a cashier/supervisor
            self.cash_add(actor_tg(actor), "deposit" if amount > 0 else "deposit_out", amount, None, bid, note)
        self.audit(actor, "deposit", butcher=bid, amount=amount, note=note)
        return self.deposit(bid)

    def deposit(self, bid):
        return self.q1("SELECT COALESCE(SUM(amount),0) s FROM deposits WHERE butcher_id=?", bid)["s"]

    def est_value(self, lot, rate):
        kg = (lot["weight_kg"] or self.cfg["default_weight_kg"]) - self.deduct_kg(lot)
        return round(rate * kg)

    def unpaid(self, bid):
        r = self.q1("SELECT COALESCE(SUM(due-paid),0) s FROM awards WHERE butcher_id=? AND status='picked' AND due>paid",
                    bid)
        return r["s"]

    def exposure(self, bid, exclude_lot=None):
        """Money at risk with this butcher: cows won but not yet out + unpaid balances."""
        open_ = self.q1("SELECT COALESCE(SUM(est_value),0) s FROM awards WHERE butcher_id=? AND status IN "
                        "('pending','confirmed') AND lot_id!=?", bid, exclude_lot or -1)["s"]
        return open_ + self.unpaid(bid)

    def available(self, bid, exclude_lot=None):
        return round(self.deposit(bid) * self.cfg["credit_multiple"] - self.exposure(bid, exclude_lot))

    def max_rate(self, bid, lot):
        kg = (lot["weight_kg"] or self.cfg["default_weight_kg"]) - self.deduct_kg(lot)
        return max(0, math.floor(self.available(bid, lot["id"]) / kg * 2) / 2)  # to 0.5 DH/kg

    def covered(self, bid, lot, rate):
        return not self.cfg["enforce_credit"] or self.est_value(lot, rate) <= self.available(bid, lot["id"])

    def allow_over_credit(self, lid, actor, reason):
        a = self.current_award(lid)
        if not a:
            raise RuleError("no_award")
        self.x("UPDATE awards SET override=?, credit_short=0, topup_by=NULL WHERE id=?", reason, a["id"])
        self.audit(actor, "allow_over_credit", lot=lid, reason=reason)

    def weigh(self, lid, net_kg):
        """Check at the weighbridge, before loading: amount due vs the butcher's credit."""
        a = self.current_award(lid)
        if not a:
            raise RuleError("no_award")
        lot = self.lot(lid)
        billable = net_kg - self.deduct_kg(lot)
        due = round(a["amount"] * billable)
        avail = self.available(a["butcher_id"], lid)
        ok = not self.cfg["enforce_credit"] or due <= avail or bool(a["override"])
        self.x("UPDATE awards SET est_value=? WHERE id=?", due, a["id"])  # real value from now on
        return dict(award=a, billable=billable, due=due, available=avail, ok=ok, short=max(0, due - avail))

    def coverage(self, bid):
        """Open wins (oldest first) with the part the deposit does NOT cover."""
        budget = self.deposit(bid) * self.cfg["credit_multiple"] - self.unpaid(bid)
        out = []
        for a in self.q("SELECT * FROM awards WHERE butcher_id=? AND status IN ('pending','confirmed') ORDER BY id", bid):
            if a["override"]:
                out.append((a, 0))
                continue
            budget -= a["est_value"] or 0
            out.append((a, round(min(a["est_value"] or 0, max(0, -budget)))))
        return out

    def check_credit(self):
        """Detect wins no longer covered (another win, deposit used, unpaid balance,
        heavier than estimated). Returns events: ('short', award, amount),
        ('covered', award, 0). A topup deadline is set at pickup time."""
        if not self.cfg["enforce_credit"]:
            return []
        events = []
        bids = {r["butcher_id"] for r in self.q("SELECT butcher_id FROM awards WHERE status IN ('pending','confirmed')")}
        for bid in bids:
            for a, short in self.coverage(bid):
                if short > 0 and short != (a["credit_short"] or 0):
                    tb = a["topup_by"]
                    if not tb:
                        grace = self.now() + timedelta(minutes=self.cfg["topup_grace_minutes"])
                        tb = self.ts(max(self.dt(a["pickup_by"]), grace))
                    self.x("UPDATE awards SET credit_short=?, topup_by=? WHERE id=?", short, tb, a["id"])
                    self.audit("system", "credit_short", lot=a["lot_id"], butcher=bid, short=short, topup_by=tb)
                    events.append(("short", self.q1("SELECT * FROM awards WHERE id=?", a["id"]), short))
                elif short == 0 and (a["credit_short"] or 0) > 0:
                    self.x("UPDATE awards SET credit_short=0, topup_by=NULL WHERE id=?", a["id"])
                    self.audit("system", "credit_covered", lot=a["lot_id"], butcher=bid)
                    events.append(("covered", a, 0))
        return events

    def expired_topups(self):
        """Wins still not covered at the topup deadline: cancelled, next bidder gets it."""
        out = []
        for a in self.q("SELECT * FROM awards WHERE status IN ('pending','confirmed') AND credit_short>0 "
                        "AND topup_by IS NOT NULL AND override IS NULL"):
            if self.dt(a["topup_by"]) < self.now():
                self.x("UPDATE awards SET status='credit_cancelled' WHERE id=?", a["id"])
                self.audit("system", "credit_cancelled", lot=a["lot_id"], butcher=a["butcher_id"], short=a["credit_short"])
                suspended = self.add_strike(a["butcher_id"], a["lot_id"], "credit")
                out.append((a, self._award_next(a["lot_id"]), suspended))
        return out

    def add_payment(self, lid, amount, actor):
        a = self.q1("SELECT * FROM awards WHERE lot_id=? AND status='picked'", lid)
        if not a:
            raise RuleError("not_sold")
        self.x("UPDATE awards SET paid=paid+? WHERE id=?", amount, a["id"])
        self.cash_add(actor_tg(actor), "balance", amount, lid, a["butcher_id"])
        self.audit(actor, "payment", lot=lid, amount=amount)
        return self.q1("SELECT * FROM awards WHERE id=?", a["id"])

    def strike_points(self, bid):
        since = self.ts(self.now() - timedelta(days=self.cfg["strike_window_days"]))
        r = self.q1("SELECT COALESCE(SUM(points),0) p FROM strikes WHERE butcher_id=? AND created_at>=?", bid, since)
        return r["p"]

    def eligible(self, b):
        return b["status"] == "active" and b["tg_id"] and self.strike_points(b["id"]) < self.cfg["suspend_at"]

    def eligible_butchers(self):
        return [b for b in self.butchers() if self.eligible(b)]

    def add_strike(self, bid, lot_id, kind):
        pts = self.cfg[f"points_{kind}"]
        before = self.strike_points(bid)
        self.x("INSERT INTO strikes(butcher_id,lot_id,kind,points,created_at) VALUES(?,?,?,?,?)",
               bid, lot_id, kind, pts, self.ts())
        self.audit("system", "strike", butcher=bid, lot=lot_id, kind=kind, points=pts)
        return before < self.cfg["suspend_at"] <= before + pts  # True = just got suspended

    # ---------- lots ----------
    def create_lot(self, tag, description, weight_kg, bid_deadline, pickup_hours, media, actor, reserve=None,
                   preg_months=0, farm=None, needs_vet=False):
        if bid_deadline <= self.now():
            raise RuleError("deadline_past")
        if not media:
            raise RuleError("no_media")
        if reserve is None and self.cfg["ref_price_kg"] > 0:
            reserve = round(self.cfg["ref_price_kg"] * self.cfg["reserve_pct"], 1)
        lid = self.x("INSERT INTO lots(tag,description,weight_kg,reserve,bid_deadline,pickup_hours,created_by,"
                     "created_at,preg_months) VALUES(?,?,?,?,?,?,?,?,?)", tag, description, weight_kg, reserve,
                     self.ts(bid_deadline), pickup_hours or self.cfg["pickup_hours"], str(actor), self.ts(),
                     int(preg_months or 0))
        self.x("UPDATE lots SET farm=?, bid_minutes=?, status=? WHERE id=?", farm,
               (bid_deadline - self.now()).total_seconds() / 60, "pending_vet" if needs_vet else "open", lid)
        for kind, fid in media:
            self.x("INSERT INTO media VALUES(?,?,?)", lid, kind, fid)
        self.audit(actor, "create_lot", lot=lid, tag=tag, weight=weight_kg, reserve=reserve, preg=preg_months,
                   deadline=self.ts(bid_deadline), media=len(media))
        return lid

    def lot(self, lid):
        return self.q1("SELECT * FROM lots WHERE id=?", lid)

    def deduct_kg(self, lot):
        return self.cfg["preg_deduct_kg"] if (lot["preg_months"] or 0) >= self.cfg["preg_min_months"] else 0

    def media(self, lid):
        return [(r["kind"], r["file_id"]) for r in self.q("SELECT * FROM media WHERE lot_id=?", lid)]

    def open_lots(self):
        return self.q("SELECT * FROM lots WHERE status='open' ORDER BY bid_deadline")

    def active_lots(self):
        return self.q("SELECT * FROM lots WHERE status IN ('pending_vet','open','awarded','no_sale') ORDER BY id DESC LIMIT 30")

    def set_reserve(self, lid, amount, actor):
        lot = self.lot(lid)
        if not lot or lot["status"] != "open":
            raise RuleError("not_open")
        self.x("UPDATE lots SET reserve=? WHERE id=?", amount, lid)
        self.audit(actor, "set_reserve", lot=lid, reserve=amount)

    def cancel_lot(self, lid, actor, reason):
        self.x("UPDATE lots SET status='cancelled', note=? WHERE id=?", reason, lid)
        self.x("UPDATE awards SET status='cancelled' WHERE lot_id=? AND status IN ('pending','confirmed')", lid)
        self.audit(actor, "cancel_lot", lot=lid, reason=reason)

    def record_invite(self, lid, bid):
        self.x("INSERT OR IGNORE INTO invites VALUES(?,?,?)", lid, bid, self.ts())

    # ---------- sealed bids ----------
    def place_bid(self, lid, bid, amount):
        lot, b = self.lot(lid), self.butcher(bid)
        if not lot or lot["status"] != "open" or self.now() >= self.dt(lot["bid_deadline"]):
            raise RuleError("closed")
        if not b or not self.eligible(b):
            raise RuleError("not_eligible")
        if not self.covered(bid, lot, amount):
            raise RuleError("credit")
        self.x("INSERT INTO bids(lot_id,butcher_id,amount,created_at) VALUES(?,?,?,?)", lid, bid, amount, self.ts())
        self.audit(f"butcher:{bid}", "bid", lot=lid, amount=amount)

    def latest_bids(self, lid):
        return self.q("SELECT b.* FROM bids b JOIN (SELECT butcher_id, MAX(id) mid FROM bids WHERE lot_id=?"
                      " GROUP BY butcher_id) t ON b.id=t.mid", lid)

    def own_bid(self, lid, bid):
        r = self.q1("SELECT amount FROM bids WHERE lot_id=? AND butcher_id=? ORDER BY id DESC LIMIT 1", lid, bid)
        return r["amount"] if r else None

    def refunds(self, lid, bid, include_death=True):
        extra = "" if include_death else " AND kind!='death' AND NOT (kind='seizure' AND vet_status='ok')"
        r = self.q1("SELECT COALESCE(SUM(amount),0) s FROM claims WHERE lot_id=? AND butcher_id=? AND status='approved'"
                    + extra, lid, bid)
        return r["s"]

    def reliability(self, bid):
        """Share of a promised price that this butcher actually leaves us with,
        over the last 20 awards. Starts at 1.0 (two virtual clean deals)."""
        total, n = 2.0, 2
        for r in self.q("SELECT * FROM awards WHERE butcher_id=? AND status IN ('picked','no_show','declined','timeout',"
                        "'credit_cancelled')"
                        " ORDER BY id DESC LIMIT 20", bid):
            if r["status"] == "picked":
                # a death inside the agreed window is our risk, not the butcher's behaviour
                net = (r["paid"] or 0) - self.refunds(r["lot_id"], bid, include_death=False)
                total += max(0.0, min(1.0, net / r["due"])) if r["due"] else 1.0
            else:
                total += 0.5
            n += 1
        return max(self.cfg["reliability_floor"], min(1.0, total / n))

    def ranking(self, lid):
        lot = self.lot(lid)
        rows = []
        for r in self.latest_bids(lid):
            rel = self.reliability(r["butcher_id"])
            rows.append(dict(butcher_id=r["butcher_id"], name=self.butcher(r["butcher_id"])["name"],
                             amount=r["amount"], reliability=rel, effective=round(r["amount"] * rel, 2),
                             at=r["created_at"],
                             meets_reserve=lot["reserve"] is None or r["amount"] >= lot["reserve"],
                             covered=self.covered(r["butcher_id"], lot, r["amount"])))
        rows.sort(key=lambda d: (-d["effective"], d["at"]))
        for i, d in enumerate(rows, 1):
            d["rank"] = i
        return rows

    # ---------- closing & awarding ----------
    def due_lots(self):
        return [l for l in self.open_lots() if self.dt(l["bid_deadline"]) <= self.now()]

    def _award_next(self, lid, allow_below_reserve=False, actor="system"):
        lot = self.lot(lid)
        tried = {r["butcher_id"] for r in self.q("SELECT butcher_id FROM awards WHERE lot_id=?", lid)}
        for d in self.ranking(lid):
            b = self.butcher(d["butcher_id"])
            if d["butcher_id"] in tried or not self.eligible(b):
                continue
            if not d["meets_reserve"] and not allow_below_reserve:
                continue
            if not d["covered"]:  # deposit no longer covers it (won something else meanwhile)
                self.audit(actor, "skip_credit", lot=lid, butcher=d["butcher_id"])
                continue
            now = self.now()
            aid = self.x("INSERT INTO awards(lot_id,butcher_id,amount,effective,rank,status,created_at,confirm_by,"
                         "pickup_by,below_reserve,actor) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                         lid, d["butcher_id"], d["amount"], d["effective"], d["rank"], "pending", self.ts(),
                         self.ts(now + timedelta(minutes=self.cfg["confirm_minutes"])),
                         self.ts(now + timedelta(hours=lot["pickup_hours"])),
                         0 if d["meets_reserve"] else 1, str(actor))
            self.x("UPDATE awards SET est_value=? WHERE id=?", self.est_value(lot, d["amount"]), aid)
            self.x("UPDATE lots SET status='awarded' WHERE id=?", lid)
            self.audit(actor, "award", lot=lid, butcher=d["butcher_id"], amount=d["amount"], rank=d["rank"],
                       below_reserve=not d["meets_reserve"])
            return self.q1("SELECT * FROM awards WHERE id=?", aid)
        self.x("UPDATE lots SET status='no_sale' WHERE id=?", lid)
        self.audit(actor, "no_sale", lot=lid)
        return None

    def close_lot(self, lid, actor="system"):
        lot = self.lot(lid)
        if not lot or lot["status"] != "open":
            return None
        self.x("UPDATE lots SET closed_at=? WHERE id=?", self.ts(), lid)
        ranking = self.ranking(lid)
        self.audit(actor, "close", lot=lid, bids=[(d["butcher_id"], d["amount"]) for d in ranking])
        award = self._award_next(lid, actor=actor) if ranking else None
        if not ranking:
            self.x("UPDATE lots SET status='no_sale', note='no bids' WHERE id=?", lid)
        status = "awarded" if award else ("no_sale" if ranking else "no_bids")
        return dict(status=status, ranking=ranking, award=award, lot=self.lot(lid))

    def force_award(self, lid, actor, reason):
        lot = self.lot(lid)
        if not lot or lot["status"] != "no_sale":
            raise RuleError("not_no_sale")
        a = self._award_next(lid, allow_below_reserve=True, actor=actor)
        if not a:
            raise RuleError("no_bidder")
        self.audit(actor, "force_award", lot=lid, reason=reason)
        return a

    def current_award(self, lid):
        return self.q1("SELECT * FROM awards WHERE lot_id=? AND status IN ('pending','confirmed') ORDER BY id DESC LIMIT 1",
                       lid)

    def confirm_award(self, lid, bid):
        a = self.current_award(lid)
        if not a or a["butcher_id"] != bid or a["status"] != "pending" or self.now() > self.dt(a["confirm_by"]):
            raise RuleError("cannot_confirm")
        self.x("UPDATE awards SET status='confirmed', confirmed_at=?, tracker_tg=?, assigned_at=? WHERE id=?",
               self.ts(), self.butcher(bid)["tg_id"], self.ts(), a["id"])
        self.audit(f"butcher:{bid}", "confirm", lot=lid)
        return self.q1("SELECT * FROM awards WHERE id=?", a["id"])

    def decline_award(self, lid, bid, kind="declined"):
        a = self.current_award(lid)
        if not a or a["butcher_id"] != bid or a["status"] != "pending":
            raise RuleError("cannot_decline")
        self.x("UPDATE awards SET status=? WHERE id=?", kind, a["id"])
        suspended = self.add_strike(bid, lid, "decline")
        return self._award_next(lid), suspended

    def expired_awards(self):
        return [a for a in self.q("SELECT * FROM awards WHERE status='pending'")
                if self.dt(a["confirm_by"]) < self.now()]

    def overdue_pickups(self):
        out = []
        for a in self.q("SELECT * FROM awards WHERE status='confirmed' AND overdue_notified=0"):
            if self.dt(a["pickup_by"]) < self.now():
                self.x("UPDATE awards SET overdue_notified=1 WHERE id=?", a["id"])
                out.append(a)
        return out

    def mark_picked(self, lid, net_kg, paid, actor, ticket=None, exit_at=None):
        """Cow weighed on the farm weighbridge, paid and leaving. Amount due =
        bid DH/kg x (net kg - pregnancy deduction)."""
        a = self.current_award(lid)
        if not a:
            raise RuleError("no_award")
        if not (50 <= net_kg <= 1500):
            raise RuleError("bad_weight")
        lot = self.lot(lid)
        exit_at = exit_at or self.now()
        w = self.weigh(lid, net_kg)
        if not w["ok"]:
            raise RuleError("over_credit")
        billable, due = w["billable"], w["due"]
        late = (self.dt(a["arrived_at"]) or exit_at) > self.dt(a["pickup_by"])
        self.x("UPDATE awards SET status='picked', picked_at=?, paid=?, late=?, net_kg=?, billable_kg=?, due=?,"
               " exit_at=?, ticket=? WHERE id=?", self.ts(), paid, int(late), net_kg, billable, due,
               self.ts(exit_at), ticket, a["id"])
        self.x("UPDATE lots SET status='sold' WHERE id=?", lid)
        suspended = self.add_strike(a["butcher_id"], lid, "late") if late else False
        self.x("UPDATE awards SET cashier_tg=? WHERE id=?", actor_tg(actor), a["id"])
        self.cash_add(actor_tg(actor), "sale", paid, lid, a["butcher_id"], ticket or "")
        discount = max(0, due - paid)
        self.audit(actor, "picked", lot=lid, butcher=a["butcher_id"], rate=a["amount"], net_kg=net_kg,
                   billable_kg=billable, due=due, paid=paid, discount=discount, late=late, ticket=ticket)
        return dict(award=a, late=late, discount=discount, suspended=suspended, due=due, billable=billable,
                    deduct=self.deduct_kg(lot))

    def report_death(self, lid, call_at, actor):
        """Butcher phoned that the cow died. Inside the agreed window after leaving
        the farm -> carcass comes back and a full-refund claim goes to the owner.
        Later -> rejected automatically, the butcher carries the loss."""
        a = self.q1("SELECT * FROM awards WHERE lot_id=? AND status='picked'", lid)
        if not a or not a["exit_at"]:
            raise RuleError("not_sold")
        minutes = (call_at - self.dt(a["exit_at"])).total_seconds() / 60
        if minutes < 0:
            raise RuleError("call_before_exit")
        tracked = self.q1("SELECT COUNT(*) c FROM pings WHERE award_id=? AND ts>=? AND ts<=?",
                          a["id"], a["exit_at"], self.ts(call_at))["c"]
        ok = minutes <= self.cfg["death_window_minutes"] and (tracked > 0 or not self.cfg["death_needs_track"])
        cid = self.x("INSERT INTO claims(lot_id,butcher_id,amount,reason,status,created_by,created_at,kind,decided_at)"
                     " VALUES(?,?,?,?,?,?,?,?,?)", lid, a["butcher_id"], a["paid"],
                     f"death reported {minutes:.0f} min after exit, {tracked} position(s) shared",
                     "pending" if ok else "rejected", str(actor),
                     self.ts(), "death", None if ok else self.ts())
        self.audit(actor, "death_report", lot=lid, butcher=a["butcher_id"], minutes=round(minutes), accepted=ok,
                   positions=tracked)
        return dict(claim_id=cid, minutes=round(minutes), within=ok, award=a, positions=tracked,
                    late=minutes > self.cfg["death_window_minutes"])

    # ---------- location tracking: confirm -> farm -> slaughter / carcass back ----------
    def tracking_award(self, tg_id):
        """The award whose trip this Telegram user (butcher or his driver) is on right now."""
        for a in self.q("SELECT * FROM awards WHERE tracker_tg=? AND status IN ('confirmed','picked') "
                        "AND track_end IS NULL ORDER BY id DESC", tg_id):
            if a["status"] == "picked" and a["exit_at"] and \
                    self.now() > self.dt(a["exit_at"]) + timedelta(hours=self.cfg["track_max_hours"]):
                self.end_track(a["id"], "timeout")
                continue
            return a
        return None

    def end_track(self, award_id, why):
        self.x("UPDATE awards SET track_end=?, track_end_why=? WHERE id=? AND track_end IS NULL",
               self.ts(), why, award_id)
        self.audit("system", "track_end", award=award_id, why=why)

    def add_ping(self, tg_id, lat, lon, live):
        """Store a position; returns (award, event). Events: 'arrived' at a farm
        before pickup, 'returned' to a farm after a death report."""
        a = self.tracking_award(tg_id)
        if not a:
            return None, None
        bid = a["butcher_id"]
        self.x("INSERT INTO pings(award_id,lot_id,butcher_id,lat,lon,live,ts,tg_id) VALUES(?,?,?,?,?,?,?,?)",
               a["id"], a["lot_id"], bid, lat, lon, int(live), self.ts(), tg_id)
        self.x("UPDATE awards SET last_ping=?, gap_notified=0 WHERE id=?", self.ts(), a["id"])
        farm, d = nearest(self.cfg["farms"], lat, lon)
        at_farm = farm is not None and d <= self.cfg["geofence_m"]
        event = None
        if at_farm and a["status"] == "confirmed" and not a["arrived_at"]:
            self.x("UPDATE awards SET arrived_at=? WHERE id=?", self.ts(), a["id"])
            self.audit(f"tg:{tg_id}", "arrived", lot=a["lot_id"], farm=farm, driver=a["driver_id"])
            event = "arrived"
        elif at_farm and a["status"] == "picked" and self.q1(
                "SELECT 1 FROM claims WHERE lot_id=? AND kind='death' AND status='pending'", a["lot_id"]):
            self.end_track(a["id"], "carcass_returned")
            event = "returned"
        return self.q1("SELECT * FROM awards WHERE id=?", a["id"]), event

    def mark_slaughtered(self, lid, actor):
        a = self.q1("SELECT * FROM awards WHERE lot_id=? AND status='picked'", lid)
        if not a:
            raise RuleError("not_sold")
        last = self.q1("SELECT * FROM pings WHERE award_id=? ORDER BY id DESC LIMIT 1", a["id"])
        place = None
        if last:
            name, d = nearest(self.cfg["abattoirs"], last["lat"], last["lon"])
            place = f"{name} ({d:.0f} m)" if name else f"{last['lat']:.5f},{last['lon']:.5f}"
        self.x("UPDATE awards SET slaughter_place=? WHERE id=?", place, a["id"])
        self.end_track(a["id"], "slaughtered")
        self.audit(actor, "slaughtered", lot=lid, place=place)
        return dict(award=a, place=place, last=last)

    def tracking_gaps(self):
        """Trips where the butcher stopped sharing (or never started)."""
        out = []
        gap = timedelta(minutes=self.cfg["track_gap_minutes"])
        for a in self.q("SELECT * FROM awards WHERE status IN ('confirmed','picked') AND track_end IS NULL "
                        "AND gap_notified=0"):
            since = self.dt(a["last_ping"] or a["assigned_at"] or a["confirmed_at"])
            if since and self.now() - since > gap and a["tracker_tg"] and self.tracking_award(a["tracker_tg"]):
                self.x("UPDATE awards SET gap_notified=1 WHERE id=?", a["id"])
                out.append((a, a["last_ping"] is None))
        return out

    def track_summary(self, lid):
        a = self.q1("SELECT * FROM awards WHERE lot_id=? AND status IN ('confirmed','picked') ORDER BY id DESC LIMIT 1",
                    lid)
        if not a:
            raise RuleError("no_award")
        pts = self.q("SELECT * FROM pings WHERE award_id=? ORDER BY id", a["id"])
        far = 0
        for p in pts:
            _, d = nearest(self.cfg["farms"], p["lat"], p["lon"])
            far = max(far, d or 0)
        step = max(1, len(pts) // 9)
        way = [pts[i] for i in range(0, len(pts), step)][-10:]
        url = ("https://www.google.com/maps/dir/" + "/".join(f"{p['lat']:.5f},{p['lon']:.5f}" for p in way)) if pts else None
        return dict(award=a, points=len(pts), first=pts[0]["ts"] if pts else None, last=pts[-1] if pts else None,
                    live=any(p["live"] for p in pts), max_from_farm_km=round(far / 1000, 1), url=url)

    def mark_noshow(self, lid, actor):
        a = self.current_award(lid)
        if not a:
            raise RuleError("no_award")
        self.x("UPDATE awards SET status='no_show' WHERE id=?", a["id"])
        self.audit(actor, "no_show", lot=lid, butcher=a["butcher_id"])
        suspended = self.add_strike(a["butcher_id"], lid, "noshow")
        return a, self._award_next(lid), suspended

    # ---------- claims / refunds ----------
    def add_claim(self, lid, amount, reason, actor):
        a = self.q1("SELECT * FROM awards WHERE lot_id=? AND status='picked'", lid)
        if not a:
            raise RuleError("not_sold")
        cid = self.x("INSERT INTO claims(lot_id,butcher_id,amount,reason,created_by,created_at) VALUES(?,?,?,?,?,?)",
                     lid, a["butcher_id"], amount, reason, str(actor), self.ts())
        self.audit(actor, "claim", id=cid, lot=lid, butcher=a["butcher_id"], amount=amount, reason=reason)
        return cid

    def decide_claim(self, cid, approve, actor):
        c = self.q1("SELECT * FROM claims WHERE id=?", cid)
        if not c or c["status"] != "pending":
            raise RuleError("no_claim")
        st = "approved" if approve else "rejected"
        self.x("UPDATE claims SET status=?, decided_at=? WHERE id=?", st, self.ts(), cid)
        self.audit(actor, "claim_" + st, id=cid)
        return c

    def pending_claims(self):
        return self.q("SELECT * FROM claims WHERE status='pending' ORDER BY id")

    # ---------- butcher scorecard ----------
    def scorecard(self):
        out = []
        for b in self.butchers():
            i = b["id"]
            invited = self.q1("SELECT COUNT(*) c FROM invites WHERE butcher_id=?", i)["c"]
            bid_lots = self.q1("SELECT COUNT(DISTINCT lot_id) c FROM bids WHERE butcher_id=?", i)["c"]
            aw = self.q("SELECT a.*, l.weight_kg FROM awards a JOIN lots l ON l.id=a.lot_id WHERE a.butcher_id=?", i)
            picked = [a for a in aw if a["status"] == "picked"]
            noshow = sum(a["status"] == "no_show" for a in aw)
            declined = sum(a["status"] in ("declined", "timeout", "credit_cancelled") for a in aw)
            late = sum(a["late"] for a in picked)
            claims = self.q("SELECT * FROM claims WHERE butcher_id=?", i)
            refunds = sum(c["amount"] for c in claims if c["status"] == "approved")
            deaths = sum(c["kind"] == "death" and c["status"] == "approved" for c in claims)
            seizures = sum(c["kind"] == "seizure" for c in claims)
            promised = sum(a["due"] or 0 for a in picked)
            gross = sum(a["paid"] or 0 for a in picked)
            net = gross - refunds
            kg = sum(a["billable_kg"] or 0 for a in picked if a["billable_kg"])
            net_kg_lots = sum((a["paid"] or 0) - self.refunds(a["lot_id"], i) for a in picked if a["billable_kg"])
            done = len(picked) + noshow
            tracked = sum(1 for a in picked if self.q1(
                "SELECT 1 FROM pings WHERE award_id=? AND ts>=?", a["id"], a["exit_at"] or ""))
            out.append(dict(
                id=i, name=b["name"], status=b["status"] if self.eligible(b) or b["status"] != "active"
                else ("not linked" if not b["tg_id"] else "suspended (strikes)"),
                invited=invited, bid_on=bid_lots,
                participation=round(100 * bid_lots / invited) if invited else None,
                wins=len(aw), picked=len(picked), no_shows=noshow, declines=declined,
                on_time_pct=round(100 * (len(picked) - late) / done) if done else None,
                claims=len(claims), deaths=deaths, seizures=seizures, refunds=refunds, gross=gross, net=net,
                realization_pct=round(100 * net / promised) if promised else None,
                net_per_kg=round(net_kg_lots / kg, 1) if kg else None,
                tracked_pct=round(100 * tracked / len(picked)) if picked else None,
                deposit=self.deposit(i), unpaid=self.unpaid(i), available=self.available(i),
                strikes=self.strike_points(i), reliability=round(self.reliability(i), 2)))
        return out

    # ---------- collusion / corruption flags ----------
    def flags(self, window=10):
        out = []
        closed = self.q("SELECT * FROM lots WHERE status IN ('awarded','sold','no_sale') ORDER BY id DESC LIMIT ?",
                        window * 2)
        recent, older = closed[:window], closed[window:]
        bids = {l["id"]: sorted((r["amount"] for r in self.latest_bids(l["id"])), reverse=True) for l in closed}

        def avg_n(ls):
            return statistics.mean(len(bids[l["id"]]) for l in ls) if ls else None

        a, b = avg_n(recent), avg_n(older)
        if a is not None and b and a < 0.7 * b:
            out.append(f"Participation drop: {a:.1f} bids/lot on the last {len(recent)} lots vs {b:.1f} before. "
                       "Butchers may be sharing out lots instead of competing.")
        thin = [l["id"] for l in recent if len(bids[l["id"]]) <= 1]
        if recent and len(thin) / len(recent) >= 0.4:
            out.append(f"Thin competition: {len(thin)}/{len(recent)} recent lots had 0-1 bid ({thin}).")

        ratios = [bids[l["id"]][1] / bids[l["id"]][0] for l in recent if len(bids[l["id"]]) >= 2]
        if len(ratios) >= 3 and statistics.median(ratios) < 0.85:
            out.append(f"Cover bidding pattern: the runner-up typically bids only {statistics.median(ratios):.0%} "
                       "of the winner. Losing bids look token rather than real.")

        ident = [l["id"] for l in recent if bids[l["id"]] and len(bids[l["id"]]) != len(set(bids[l["id"]]))]
        if ident:
            out.append(f"Identical bids from different butchers on lots {ident}.")

        wins = []
        for l in reversed(recent):  # chronological
            w = self.q1("SELECT * FROM awards WHERE lot_id=? ORDER BY id LIMIT 1", l["id"])
            if w:
                wins.append((l, w))
        near = [l["id"] for l, w in wins if l["reserve"] and 1.0 <= w["amount"] / l["reserve"] <= 1.05]
        with_res = [1 for l, w in wins if l["reserve"]]
        if len(near) >= 3 and len(near) / len(with_res) >= 0.5:
            out.append(f"Winning bids land just above the secret reserve price per kg (lots {near}). "
                       "Possible reserve leak; check who knows the reserves.")

        seq = [w["butcher_id"] for _, w in wins]
        if len(seq) >= 6 and len(set(seq)) >= 3 and all(x != y for x, y in zip(seq, seq[1:])):
            out.append("Winners take turns: no butcher won two lots in a row over the last "
                       f"{len(seq)} sales. Classic bid-rotation signature.")

        def per_kg(ls):
            v = [w["amount"] for l in ls
                 for w in [self.q1("SELECT * FROM awards WHERE lot_id=? AND status='picked'", l["id"])] if w]
            return statistics.mean(v) if len(v) >= 3 else None

        pr, po = per_kg(recent), per_kg(older)
        if pr and po and pr < 0.9 * po:
            out.append(f"Winning price down {1 - pr / po:.0%} ({po:.1f} -> {pr:.1f} DH/kg). "
                       "Check against the market before accepting.")

        disc = self.q("SELECT a.*, b.name FROM awards a JOIN butchers b ON b.id=a.butcher_id "
                      "WHERE a.status='picked' AND a.paid < a.due ORDER BY a.id DESC LIMIT 20")
        if disc:
            out.append("Price cut at the gate on lots " + ", ".join(
                f"#{d['lot_id']} ({d['name']} -{d['due'] - d['paid']:.0f} DH)" for d in disc) +
                ". Each cut needs a reason from whoever recorded the pickup.")

        blind = self.q("SELECT lot_id FROM claims WHERE kind='death' AND reason LIKE '%, 0 position(s)%' "
                       "ORDER BY id DESC LIMIT 10")
        if blind:
            out.append("Death reported with no location shared after exit: lots " +
                       ", ".join(f"#{r['lot_id']}" for r in blind) + ".")
        off = self.q("SELECT a.lot_id, a.slaughter_place FROM awards a WHERE a.track_end_why='slaughtered' "
                     "AND a.slaughter_place IS NOT NULL ORDER BY a.id DESC LIMIT 20")
        if self.cfg["abattoirs"]:
            odd = [r["lot_id"] for r in off if "(" not in r["slaughter_place"] or
                   float(r["slaughter_place"].split("(")[1].split(" ")[0]) > 2 * self.cfg["geofence_m"]]
            if odd:
                out.append(f"Marked slaughtered away from any known abattoir: lots {odd}. Was the cow resold alive?")
        below = self.q("SELECT lot_id, actor FROM awards WHERE below_reserve=1 ORDER BY id DESC LIMIT 10")
        if below:
            out.append("Sold below reserve by override: " + ", ".join(f"#{r['lot_id']}" for r in below) + ".")

        for s in self.scorecard():
            if s["picked"] >= 3 and s["deaths"] / s["picked"] > 0.15 or s["deaths"] >= 3:
                out.append(f"{s['name']}: {s['deaths']} accepted death returns out of {s['picked']} cows collected. "
                           "Well above normal; check whether healthy cows are being returned.")
            if s["seizures"] >= 3 and s["picked"] and s["seizures"] / s["picked"] > 0.2:
                out.append(f"{s['name']}: seizure claims on {s['seizures']} of {s['picked']} cows. Check the abattoir "
                           "certificates directly with the abattoir vet.")
            mine = self.q("SELECT lot_id, amount FROM bids b WHERE butcher_id=? AND id IN "
                          "(SELECT MAX(id) FROM bids GROUP BY lot_id, butcher_id)", s["id"])
            rs = []
            for m in mine:
                top = bids.get(m["lot_id"]) or [r["amount"] for r in self.latest_bids(m["lot_id"])]
                if top and max(top) > 0:
                    rs.append(m["amount"] / max(top))
            if len(rs) >= 5 and s["wins"] == 0 and statistics.median(rs) < 0.85:
                out.append(f"{s['name']} bids often ({len(rs)} lots) but always far below the winner "
                           f"(median {statistics.median(rs):.0%}): possible cover bidder.")
        return out

    # ---------- export ----------
    def export_csv(self, folder):
        os.makedirs(folder, exist_ok=True)
        paths = []
        for name, sql in [("lots", "SELECT * FROM lots"), ("bids", "SELECT * FROM bids"),
                          ("awards", "SELECT * FROM awards"), ("claims", "SELECT * FROM claims"),
                          ("strikes", "SELECT * FROM strikes"), ("deposits", "SELECT * FROM deposits"),
                          ("cash", "SELECT * FROM cash"), ("claim_media", "SELECT * FROM claim_media"), ("checks", "SELECT * FROM checks"),
                          ("staff", "SELECT id,name,role,farm,status FROM staff")]:
            rows = self.q(sql)
            p = os.path.join(folder, f"{name}.csv")
            with open(p, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if rows:
                    w.writerow(rows[0].keys())
                    w.writerows([tuple(r) for r in rows])
            paths.append(p)
        sc = self.scorecard()
        p = os.path.join(folder, "scorecard.csv")
        with open(p, "w", newline="", encoding="utf-8") as f:
            if sc:
                w = csv.DictWriter(f, fieldnames=list(sc[0].keys()))
                w.writeheader()
                w.writerows(sc)
        paths.append(p)
        return paths
