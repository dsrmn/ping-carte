"""Bozza con la foto in cima (solo su richiesta, da non unire)."""
import io
import json
import os
import re
import sys

import requests
from PIL import Image, ImageEnhance, ImageFilter, ImageOps

from monitor import format_deals_rich
from telegram_bot import API

d = json.load(open("prova_dati.json", encoding="utf-8"))
buttons = [("✅ Comprata (prova)", "x:prova"), ("🔕 Silenzia (prova)", "x:prova")]


def small(url, kind):
    """La carta rimpicciolita; "striscia": al centro di uno sfondo largo e basso,
    così Telegram, che allarga le foto al messaggio, la mostra piccola."""
    r = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
    print(f"::notice::{r.status_code} {r.headers.get('content-type')} {len(r.content)}")
    card = Image.open(io.BytesIO(r.content)).convert("RGB")
    print(f"::notice::{card.size}")
    if kind == "mini":
        card.thumbnail((140, 210))
        out = card
    else:
        out = ImageOps.fit(card, (900, 300)).filter(ImageFilter.GaussianBlur(28))
        out = ImageEnhance.Brightness(out).enhance(0.55)
        card = ImageOps.contain(card, (900, 276))
        out.paste(card, ((900 - card.width) // 2, 12))
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def draft(name, deals, label):
    text, n = re.subn(r"<details>.*?</details>", "", format_deals_rich(name, deals, d["pop"][name], 10))
    assert n == 1
    return f"<p>🧪 {label}</p><img src=\"tg://photo?id=carta\"/>{text}"


one, many = ("Nobleman of Crossout", d["one"]), ("Blue-Eyes White Dragon", d["many"])
if sys.argv[1:] == ["immagini"]:
    os.makedirs("img", exist_ok=True)
    for name, deals in (one, many):
        for kind in ("striscia", "mini"):
            open(f"img/{name[:4]}-{kind}.jpg", "wb").write(small(deals[0]["image"], kind))
    sys.exit()
failed = False
markup = {"inline_keyboard": [[{"text": t, "callback_data": c} for t, c in buttons]]}
for (name, deals), kind, label in ((one, "striscia", "Bozza A, una occasione"), (many, "striscia", "Bozza A, più occasioni"),
                                   (many, "mini", "Bozza B, più occasioni")):
    rich = {"html": draft(name, deals, label), "media": [{"id": "carta", "media": {"type": "photo", "media": "attach://foto"}}]}
    r = requests.post(API.format(token=os.environ["TELEGRAM_BOT_TOKEN"], method="sendRichMessage"), timeout=60,
                      data={"chat_id": os.environ["TELEGRAM_CHAT_ID"], "rich_message": json.dumps(rich),
                            "reply_markup": json.dumps(markup)},
                      files={"foto": ("carta.jpg", small(deals[0]["image"], kind), "image/jpeg")})
    failed |= r.status_code != 200
    print(f"::{'notice' if r.ok else 'error'} title={label}::" + ("inviato" if r.ok else r.text[:300]))
sys.exit(failed)
