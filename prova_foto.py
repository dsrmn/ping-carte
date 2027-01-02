"""Bozza con la foto in cima (solo su richiesta, da non unire)."""
import json
import os
import re
import sys
from urllib.parse import quote

import requests

from monitor import format_deals_rich
from telegram_bot import Telegram

d = json.load(open("prova_dati.json", encoding="utf-8"))
buttons = [("✅ Comprata (prova)", "x:prova"), ("🔕 Silenzia (prova)", "x:prova")]


def small(url, kind):
    url = quote(url, safe="")
    if kind == "striscia":
        return f"https://wsrv.nl/?url={url}&w=900&h=300&fit=contain&cbg=2b3640&output=jpg&q=90"
    return f"https://wsrv.nl/?url={url}&w=140&output=jpg&q=90"


def draft(name, deals, kind, label):
    text = format_deals_rich(name, deals, d["pop"][name], 10)
    text, n = re.subn(r"<details>.*?</details>", "", text)
    assert n == 1
    return f"<p>🧪 {label}</p><img src=\"{small(deals[0]['image'], kind).replace('&', '&amp;')}\"/>{text}"


one, many = ("Nobleman of Crossout", d["one"]), ("Blue-Eyes White Dragon", d["many"])
if sys.argv[1:] == ["immagini"]:
    os.makedirs("img", exist_ok=True)
    for name, deals in (one, many):
        for kind in ("striscia", "mini"):
            r = requests.get(small(deals[0]["image"], kind), timeout=30)
            print(f"::notice::{name} {kind} {r.status_code} {r.headers.get('content-type')} {len(r.content)}")
            open(f"img/{name[:4]}-{kind}.jpg", "wb").write(r.content)
    sys.exit()
tg = Telegram(os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"])
failed = False
for (name, deals), kind, label in ((one, "striscia", "Bozza A, una occasione"), (many, "striscia", "Bozza A, più occasioni"),
                                   (many, "mini", "Bozza B, più occasioni")):
    ok = tg.send_rich(draft(name, deals, kind, label), buttons)
    failed |= not ok
    print(f"::{'notice' if ok else 'error'} title={label}::" + ("inviato" if ok else str(getattr(tg, "last_error", "rete"))))
sys.exit(failed)
