"""Manda su Telegram tre messaggi di prova nel nuovo formato (solo su richiesta)."""
import json
import os
import sys

from monitor import format_cheap_table, format_deals_rich
from telegram_bot import Telegram

d = json.load(open("prova_dati.json", encoding="utf-8"))
tg = Telegram(os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"])
buttons = [("✅ Comprata (prova)", "x:prova"), ("🔕 Silenzia (prova)", "x:prova")]
note = "<p>🧪 Messaggio di prova</p>"
messages = [
    ("scheda", note + format_deals_rich("Nobleman of Crossout", d["one"], d["pop"]["Nobleman of Crossout"], 10), buttons),
    ("tabella", note + format_deals_rich("Blue-Eyes White Dragon", d["many"], d["pop"]["Blue-Eyes White Dragon"], 10), buttons),
    ("riepilogo", note + format_cheap_table({x["alert_key"]: x for x in d["cheap"]})[0], None),
]
failed = False
for name, content, b in messages:
    ok = tg.send_rich(content, b)
    failed |= not ok
    print(f"::{'notice' if ok else 'error'} title={name}::" + ("inviato" if ok else str(getattr(tg, "last_error", "errore di rete"))))
sys.exit(failed)
