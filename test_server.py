"""Full cycle through the HTTP API, one account per role (no network, fake clock)."""
import os
import shutil
import tempfile
from datetime import timedelta

TMP = tempfile.mkdtemp()
os.environ.update(DATA_DIR=TMP, REF_PRICE_KG="20", FARMS="bergha:35.0,-6.0;khlot:35.1,-6.1;mograne:35.2,-6.2")

from fastapi.testclient import TestClient  # noqa: E402

import server  # noqa: E402

E = server.E
clock = [E.now()]
E.clock = lambda: clock[0]
C = TestClient(server.app)


def join(code):
    r = C.post("/api/join", json={"code": code})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def do(h, action, **params):
    r = C.post("/api/action", headers=h, json={"action": action, "params": params})
    assert r.status_code == 200, (action, r.status_code, r.text)
    return r.json()


def feed(h):
    r = C.get("/api/feed", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def code_in(res):
    import re
    return re.search(r"\b([A-Z2-9]{6})\b", res["report"]["text"])[1]


def upload(h, name="cow.jpg", data=b"\xff\xd8fakejpeg", mime="image/jpeg"):
    r = C.post("/api/upload", headers=h, files={"file": (name, data, mime)})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_full_cycle():
    code = E.new_code()
    E.x("INSERT INTO owner_invites(code,name) VALUES(?,?)", code, "Ayoub")
    O = join(code)
    assert feed(O)["me"]["role"] == "owner"
    people = {}
    for role, name, farms in [("supervisor", "Khawla", ""), ("cashier", "Omar Radi", ""),
                              ("manager", "Daoud", "bergha,khlot"), ("vet", "Dr Ben Fettah", ""),
                              ("guard", "Gate Khlot", "khlot"), ("controller", "Zakaria", "bergha,khlot"),
                              ("board", "Lalla Fadoua", "")]:
        people[role] = join(code_in(do(O, "add_staff", role=role, name=name, farms=farms)))
        assert feed(people[role])["me"]["role"] == role
    # roles screen (owner only) lists people agreed for each role and who is already in the app
    txt = do(O, "roles")["report"]["text"]
    assert "Khawla" in txt and "✅ in the app" in txt and "Rachid Jellali (mograne) — ➖ not added yet" in txt
    assert C.post("/api/action", headers=people["supervisor"], json={"action": "roles", "params": {}}).status_code == 403
    rep = do(O, "add_planned")["report"]["text"]
    assert "Rachid Jellali (manager, mograne)" in rep and "Khawla" not in rep        # already added above
    assert "Everyone planned" in do(O, "add_planned")["report"]["text"]
    # butcher + deposit + driver
    B = join(code_in(do(O, "add_butcher", name="Hassan", phone="0600", cin="K11111", lang="ar")))
    assert "مرحبا" in feed(B)["welcome"]
    bid_id = E.butchers()[0]["id"]
    do(people["cashier"], "deposit", butcher=bid_id, amount=20000, note="cash")
    r = do(B, "add_driver", name="Said", phone="0611", cin="kb 22222", plate="8724-a-60")
    D = join(code_in(r))
    assert feed(D)["me"]["role"] == "driver"
    assert "error" in do(B, "add_driver", name="X", cin="??")
    # owner sets today's price and a farm gate from the app (Google Maps link)
    do(O, "set_price", price="22", pct="90")
    assert not any(c["id"] == "price" for c in feed(O)["cards"])
    do(O, "set_place", kind="farm", name="Mograne", where="https://www.google.com/maps/@35.21234,-6.21234,17z")
    assert ("mograne", 35.21234, -6.21234) in E.cfg["farms"]
    assert "error" in do(O, "set_place", kind="farm", name="x", where="near the well")
    do(O, "set_place", kind="abattoir", name="Larache", where="35.19,-6.15")
    menu = {m["action"]: m for m in feed(O)["menu"]}
    labels = [o["label"] for o in menu["remove_place"]["fields"][0]["options"]]
    assert any("larache (abattoir)" in x for x in labels) and any("mograne (farm gate)" in x for x in labels)
    do(O, "remove_place", place="abattoir:larache")
    assert not E.cfg["abattoirs"] and ("mograne", 35.21234, -6.21234) in E.cfg["farms"]
    assert "22 DH/kg" in do(people["board"], "settings")["report"]["text"]
    assert C.post("/api/action", headers=people["supervisor"], json={"action": "set_price", "params": {"price": 30}}).status_code == 403
    # manager posts -> vet approves -> butcher sees card
    M = people["manager"]
    pic = upload(M)
    res = do(M, "new_lot", files=[pic], tag="FR123", desc="lame, old", weight=500, preg=0, farm="khlot",
             bid_minutes=45, pickup_hours=2)
    assert "vet" in res["message"]
    assert not [c for c in feed(B)["cards"] if c["id"].startswith("lot")]
    V = people["vet"]
    vet_card = [c for c in feed(V)["cards"] if c["id"] == "vet1"][0]
    assert vet_card["media"] and vet_card["media"][0]["url"].startswith("/media/")
    assert C.get(vet_card["media"][0]["url"]).status_code == 200
    assert C.get(vet_card["media"][0]["url"].replace("s=", "s=x")).status_code == 403
    do(V, "vet_ok", lot=1)
    assert E.lot(1)["reserve"] == 19.8                                  # 22 x 90 %
    lot_card = [c for c in feed(B)["cards"] if c["id"] == "lot1"][0]
    assert "20 000" in lot_card["body"]                     # credit line
    assert "max" not in do(B, "bid", lot=1, rate="45").get("message", "")  # 45 x 500 > credit
    assert "24" in do(B, "bid", lot=1, rate="24")["message"]
    # board/supervisor can't act; nobody sees the reserve while open
    assert C.post("/api/action", headers=people["board"], json={"action": "reserve", "params": {"lot": 1, "rate": 30}}).status_code == 403
    assert "hidden" in do(people["supervisor"], "lot", lot=1)["report"]["text"]
    # close -> win -> confirm -> assign driver
    clock[0] += timedelta(minutes=46)
    server.tick()
    won = [c for c in feed(B)["cards"] if c["id"].startswith("won")][0]
    assert won["actions"][0]["action"] == "confirm"
    do(B, "confirm", lot=1)
    pk = [c for c in feed(B)["cards"] if c["id"].startswith("pk")][0]
    did = [o["value"] for o in pk["actions"][0]["fields"][0]["options"] if o["value"] != "0"][0]
    do(B, "assign", lot=1, who=did)
    assert feed(D)["tracking"]["active"] and not feed(B)["tracking"]["active"]
    G = people["guard"]
    gcard = [c for c in feed(G)["cards"] if c["id"].startswith("gi")][0]
    assert "KB22222" in gcard["body"] and "DH" not in gcard["body"]   # guard sees identity, never price
    # driver phone pings: arrival detected by geofence
    r = C.post("/api/ping", headers=D, json=[{"lat": 35.2, "lon": -6.2}, {"lat": 35.1001, "lon": -6.1001}])
    assert "arrived" in r.json()["events"]
    do(G, "gate_in", lot=1)
    K = people["cashier"]
    assert "Within credit" in do(K, "weigh", lot=1, net_kg=500)["message"]
    tk = upload(K, "ticket.jpg")
    assert "error" in do(K, "picked", lot=1, net_kg=500, paid=12000, ticket="571")  # photo missing
    assert "12 000 DH due" in do(K, "picked", lot=1, net_kg=500, paid=12000, ticket="571", files=[tk])["message"]
    assert [c for c in feed(people["controller"])["cards"] if c["id"].startswith("wt")]
    do(people["controller"], "witness", lot=1)
    do(G, "gate_exit", lot=1)
    # seizure claim with evidence -> vet -> owner
    cert = upload(B, "cert.pdf", b"%PDF-1.4 fake", "application/pdf")
    photo = upload(B)
    res = do(B, "claim_seizure", lot=1, files=[photo, cert], seized="الكبدة", amount=2500)
    assert "#1" in res["message"]
    vc = [c for c in feed(V)["cards"] if c["id"].startswith("vc")][0]
    assert len(vc["media"]) == 2
    do(V, "carcass", claim=1, verdict="ok", note="certificate matches")
    do(O, "approve", claim=1)
    assert E.q1("SELECT status FROM claims WHERE id=1")["status"] == "approved"
    # driver slaughtered -> tracking ends
    do(D, "slaughtered", lot=1)
    assert not feed(D)["tracking"]["active"]
    # supervisor cash + banking; board reports
    S = people["supervisor"]
    txt = do(S, "cash")["report"]["text"]
    assert "Omar Radi" in txt and "ON HAND 32 000" in txt, txt
    cashier_uid = E.staff_list()[1]["tg_id"]
    do(S, "banked", cashier=cashier_uid, amount=32000, ref="BMCE-1")
    for a in ["lots", "scorecard", "flags", "credits", "claims", "butchers", "drivers", "verify", "staff", "cash"]:
        assert "report" in do(people["board"], a), a
    assert "Intact" in do(people["board"], "verify")["report"]["text"]
    ex = do(people["board"], "export")
    assert C.get(ex["download"]).status_code == 200
    # inbox got notifications in the right language
    assert any("بقرة جديدة" in i["text"] for i in feed(B)["inbox"])
    assert feed(O)["unread"] > 0
    ok, n = E.verify_audit()
    assert ok
    shutil.rmtree(TMP, ignore_errors=True)
