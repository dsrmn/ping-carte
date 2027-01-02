"""Foto piccola della carta da mettere in cima agli avvisi.

Telegram non lascia scegliere la grandezza di una foto nei messaggi con tabelle:
la allarga quanto il messaggio. Perciò la carta va al centro di una striscia
larga e bassa, con la carta stessa sfocata come sfondo."""
import io

import requests

try:
    from PIL import Image, ImageEnhance, ImageFilter, ImageOps
except ImportError:      # senza Pillow gli avvisi partono lo stesso, senza foto in cima
    Image = None

WIDTH, HEIGHT, MARGIN = 900, 300, 12


def compose_strip(data):
    card = Image.open(io.BytesIO(data)).convert("RGB")
    strip = ImageOps.fit(card, (WIDTH, HEIGHT)).filter(ImageFilter.GaussianBlur(28))
    strip = ImageEnhance.Brightness(strip).enhance(0.55)
    card = ImageOps.contain(card, (WIDTH, HEIGHT - 2 * MARGIN))
    strip.paste(card, ((WIDTH - card.width) // 2, MARGIN))
    out = io.BytesIO()
    strip.save(out, "JPEG", quality=90)
    return out.getvalue()


def card_strip(url):
    """La striscia in JPEG, o None se l'immagine manca o non si scarica: una
    foto non deve mai fermare un avviso."""
    if not url or Image is None:
        return None
    try:
        resp = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        return compose_strip(resp.content)
    except Exception as e:
        print(f"  ! Foto della carta non disponibile: {str(e)[:120]}")
        return None
