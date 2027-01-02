"""
Invio dei messaggi e comandi Telegram.

Il bot non è sempre acceso (gira su GitHub Actions ogni 20 minuti), quindi
i comandi vengono letti all'inizio di ogni giro: la risposta può arrivare
dopo qualche minuto. Vengono accettati solo i messaggi dalla chat
TELEGRAM_CHAT_ID.

Comandi:
  /stato               impostazioni attuali e ultime occasioni
  /pausa  /riprendi    ferma o riavvia le notifiche
  /sconto 35           sconto minimo in % (vuoto = torna al valore di config)
  /aggiungi Nome carta aggiunge una carta da monitorare (nome inglese esatto)
  /rimuovi Nome carta  smette di monitorare una carta
  /oggi                le migliori occasioni notificate oggi
  /voglio Nome 15      avvisa quando la carta scende sotto 15 € (lista desideri)
  /nonvoglio Nome      toglie la carta dalla lista desideri
  /desideri            mostra la lista desideri
  /scadenza 2027-11-20 data di scadenza del token di cron-job.org (avviso 7 giorni prima)
  /acquisti            file CSV con gli acquisti segnati con ✅ (formato export Cardtrader)
  /silenziate          carte silenziate con 🔕   ·   /riattiva Nome  per riattivarne una
  /aiuto               questo elenco

Uso dal workflow:  python telegram_bot.py   (elabora i comandi in attesa)
"""
import html
import os
import sys
import time

import requests

import re
from datetime import date

import csv
import json
import io
from datetime import timedelta

from state import (CONFIG_FILE, BOT_STATE_FILE, WISHLIST_FILE, PURCHASES_FILE,
                   load_json, save_json, load_bot_state, load_sent_alerts, load_wishlist,
                   effective_discount, silenced_cards, today, now, alerts_of_day)

INDEX_FILE = "cards_index.json"
SILENCE_DAYS = 7

API = "https://api.telegram.org/bot{token}/{method}"
PHOTO_ID = "carta"
PHOTO_TAG = f"<img src=\"tg://photo?id={PHOTO_ID}\"/>"

HELP = (
    "<b>Comandi disponibili</b>\n"
    "/stato — impostazioni e situazione\n"
    "/pausa — ferma le notifiche\n"
    "/riprendi — riattiva le notifiche\n"
    "/sconto 35 — sconto minimo in % (/sconto da solo = valore predefinito)\n"
    "/aggiungi Nome carta — monitora una carta in più\n"
    "/rimuovi Nome carta — smetti di monitorare una carta\n"
    "/oggi — migliori occasioni di oggi\n"
    "/voglio Nome carta 15 — avvisami quando scende sotto 15 €\n"
    "/nonvoglio Nome carta — toglila dalla lista desideri\n"
    "/desideri — la lista desideri\n"
    "/scadenza 2027-11-20 — scadenza del token di cron-job.org\n"
    "/acquisti — file con gli acquisti segnati con ✅\n"
    "/silenziate — carte silenziate · /riattiva Nome carta\n"
    "/aiuto — questo elenco\n\n"
    "Il bot legge i comandi a ogni giro (ogni 20 minuti circa)."
)


class Telegram:
    def __init__(self, token, chat_id, dry_run=False):
        self.token = token
        self.chat_id = str(chat_id) if chat_id else None
        self.dry_run = dry_run

    def _call(self, method, **payload):
        url = API.format(token=self.token, method=method)
        try:
            resp = requests.post(url, json=payload, timeout=30)
        except requests.ConnectionError:
            # connessione caduta (capita ogni tanto): un secondo tentativo
            time.sleep(2)
            resp = requests.post(url, json=payload, timeout=30)
        return resp

    def send(self, text, image_url=None, buttons=None, _retry=True):
        """True se inviato (o in dry-run). Con image_url Telegram mostra una
        piccola anteprima dell'immagine accanto al testo; buttons è una lista
        di (testo, dati) per i pulsanti sotto il messaggio."""
        if self.dry_run:
            print("----- [dry-run] messaggio Telegram -----\n" + text
                  + (f"\n[immagine: {image_url}]" if image_url else "")
                  + (f"\n[pulsanti: {' | '.join(b[0] for b in buttons)}]" if buttons else "") + "\n")
            return True
        if image_url:
            preview = {"url": image_url, "prefer_small_media": True, "show_above_text": False}
        else:
            preview = {"is_disabled": True}
        extra = {}
        if buttons:
            extra["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]}
        try:
            resp = self._call("sendMessage", chat_id=self.chat_id, text=text,
                              parse_mode="HTML", link_preview_options=preview, **extra)
        except requests.RequestException as e:
            print(f"  ! Errore invio Telegram: {e}")
            return False
        if resp.status_code == 429 and _retry:
            # troppi messaggi: aspetta quanto chiede Telegram (al massimo 60 s) e riprova una volta
            try:
                wait = float(resp.json()["parameters"]["retry_after"])
            except (ValueError, KeyError, TypeError):
                wait = 5
            time.sleep(min(max(wait, 1), 60))
            return self.send(text, image_url, buttons, _retry=False)
        if resp.status_code == 400 and image_url:
            # anteprima rifiutata (es. immagine non raggiungibile): riprova senza
            print(f"  ! Anteprima immagine rifiutata, invio senza: {resp.text[:120]}")
            return self.send(text, buttons=buttons)
        if resp.status_code != 200:
            print(f"  ! Errore invio Telegram: {resp.status_code} {resp.text}")
            return False
        return True

    def send_rich(self, content, buttons=None, photo=None, _retry=True):
        """Messaggio "ricco" (tabelle, titoli: Bot API 10.1, giugno 2026).
        photo: JPEG da caricare, mostrato dove il contenuto ha PHOTO_TAG.
        True se inviato; False se rifiutato, così chi chiama può mandare testo."""
        if self.dry_run:
            print("----- [dry-run] messaggio Telegram con tabella -----\n" + content + "\n")
            return True
        extra = {}
        if buttons:
            extra["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]}
        try:
            if photo:
                rich = {"html": content, "media": [{"id": PHOTO_ID, "media": {"type": "photo", "media": "attach://foto"}}]}
                data = {"chat_id": self.chat_id, "rich_message": json.dumps(rich)}
                data |= {k: json.dumps(v) for k, v in extra.items()}
                resp = requests.post(API.format(token=self.token, method="sendRichMessage"), data=data, timeout=60,
                                     files={"foto": ("carta.jpg", photo, "image/jpeg")})
            else:
                resp = self._call("sendRichMessage", chat_id=self.chat_id, rich_message={"html": content}, **extra)
        except requests.RequestException as e:
            print(f"  ! Errore invio tabella Telegram: {e}")
            return False
        if resp.status_code == 429 and _retry:
            try:
                wait = float(resp.json()["parameters"]["retry_after"])
            except (ValueError, KeyError, TypeError):
                wait = 5
            time.sleep(min(max(wait, 1), 60))
            return self.send_rich(content, buttons, photo, _retry=False)
        if resp.status_code != 200:
            self.last_error = f"{resp.status_code} {resp.text[:300]}"
            print(f"  ! Tabella rifiutata da Telegram: {self.last_error}")
            return False
        return True

    def get_updates(self, offset):
        resp = self._call("getUpdates", offset=offset, timeout=0,
                          allowed_updates=["message", "callback_query"])
        resp.raise_for_status()
        return resp.json().get("result", [])

    def answer_button(self, callback_id, text):
        """Risposta breve al tocco di un pulsante (può fallire se è passato
        troppo tempo: in quel caso basta il messaggio di conferma)."""
        try:
            self._call("answerCallbackQuery", callback_query_id=callback_id, text=text)
        except requests.RequestException:
            pass

    def send_document(self, filename, data: bytes, caption=""):
        if self.dry_run:
            print(f"----- [dry-run] file {filename} ({len(data)} byte) -----")
            return True
        url = API.format(token=self.token, method="sendDocument")
        for attempt in (1, 2):
            try:
                resp = requests.post(url, data={"chat_id": self.chat_id, "caption": caption},
                                     files={"document": (filename, data)}, timeout=60)
            except requests.RequestException as e:
                # connessione caduta o lenta: un secondo tentativo
                print(f"  ! Errore invio file Telegram: {e}")
                if attempt == 1:
                    time.sleep(2)
                    continue
                return False
            if resp.status_code == 429 and attempt == 1:
                # troppi messaggi: aspetta quanto chiede Telegram (al massimo 60 s) e riprova
                try:
                    wait = float(resp.json()["parameters"]["retry_after"])
                except (ValueError, KeyError, TypeError):
                    wait = 5
                time.sleep(min(max(wait, 1), 60))
                continue
            if resp.status_code != 200:
                print(f"  ! Errore invio file Telegram: {resp.status_code} {resp.text[:200]}")
            return resp.status_code == 200
        return False


# ---------------------------------------------------------------------------

def _find_card(name, cards):
    low = name.strip().lower()
    for c in cards:
        if c.lower() == low:
            return c
    return None


def _eur(v):
    return f"{v:.2f} €".replace(".", ",")


def _add_card(name, config):
    """Aggiunge la carta alla lista monitorata (se manca). True se aggiunta."""
    fl = config["format_library"]
    if _find_card(name, config["cards"]):
        return False
    config["cards"].append(name)
    if not _find_card(name, fl["extra_cards"]):
        fl["extra_cards"].append(name)
    fl["excluded_cards"] = [c for c in fl["excluded_cards"] if c.lower() != name.lower()]
    return True


def _coverage():
    """Riga per /stato: quanto sono aggiornati i controlli carta per carta."""
    import time
    from state import SCAN_STATE_FILE
    st = load_json(SCAN_STATE_FILE, {})
    last = st.get("last", {})
    if not last:
        return ""
    ages = sorted((time.time() - t) / 60 for t in last.values())
    in_hour = sum(1 for a in ages if a <= 60)
    return (f"Versioni controllate nell'ultima ora: {in_hour}/{len(ages)} · "
            f"metà delle versioni ha meno di {int(ages[len(ages) // 2])} min\n")


def handle_command(text, config, bot_state, sent_alerts, wishlist=None):
    """Applica un comando e ritorna (risposta, config_cambiata)."""
    parts = text.strip().split(maxsplit=1)
    cmd = parts[0].split("@")[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    fl = config.setdefault("format_library", {})
    fl.setdefault("extra_cards", [])
    fl.setdefault("excluded_cards", [])

    if cmd in ("/start", "/aiuto", "/help"):
        return HELP, False

    if cmd == "/pausa":
        bot_state["paused"] = True
        return "⏸ Notifiche in pausa. Scrivi /riprendi per riattivarle.", False

    if cmd == "/riprendi":
        bot_state["paused"] = False
        return "▶️ Notifiche riattivate.", False

    if cmd == "/sconto":
        if not arg:
            bot_state["overrides"].pop("discount_below_average_pct", None)
            return f"Sconto minimo tornato al valore predefinito: {effective_discount(config, bot_state)}%.", False
        try:
            value = int(arg.rstrip("%"))
            assert 5 <= value <= 90
        except (ValueError, AssertionError):
            return "Scrivi un numero tra 5 e 90, es. /sconto 35", False
        bot_state["overrides"]["discount_below_average_pct"] = value
        return f"✅ Sconto minimo impostato al {value}%.", False

    if wishlist is None:
        wishlist = {}

    if cmd == "/voglio":
        m = re.match(r"^(.*\S)\s+(\d+(?:[.,]\d{1,2})?)\s*€?$", arg)
        if not m:
            return "Scrivi nome inglese e prezzo massimo, es. /voglio Dark Armed Dragon 15", False
        name, price = m.group(1).strip(), float(m.group(2).replace(",", "."))
        if price <= 0:
            # con 0 € l'avviso non arriverebbe mai
            return "Il prezzo massimo deve essere più di 0 €, es. /voglio Dark Armed Dragon 15", False
        name = _find_card(name, config["cards"]) or name
        added = _add_card(name, config)
        wishlist[name.lower()] = {"name": name, "max": price, "since": today()}
        extra = " L'ho aggiunta anche alle carte monitorate: la cerco su Cardtrader al prossimo giro." if added else ""
        return (f"🎯 Ti avviso quando <b>{html.escape(name)}</b> è in vendita a {_eur(price)} o meno "
                f"(CT Zero, qualsiasi versione).{extra}"), added

    if cmd == "/nonvoglio":
        item = wishlist.pop(arg.strip().lower(), None) if arg else None
        if not item:
            return f"«{html.escape(arg)}» non è nella lista desideri. Vedi /desideri", False
        return f"Tolta <b>{html.escape(item['name'])}</b> dalla lista desideri.", False

    if cmd == "/desideri":
        if not wishlist:
            return "La lista desideri è vuota. Aggiungi con /voglio Nome carta 15", False
        lines = ["🎯 <b>Lista desideri</b>"]
        for w in sorted(wishlist.values(), key=lambda w: w["name"]):
            lines.append(f"• {html.escape(w['name'])} — fino a {_eur(w['max'])}")
        return "\n".join(lines), False

    if cmd == "/scadenza":
        try:
            d = date.fromisoformat(arg.strip())
        except ValueError:
            return "Scrivi la data come AAAA-MM-GG, es. /scadenza 2027-11-20", False
        bot_state["cron_token_expires"] = d.isoformat()
        return f"✅ Ti avviso 7 giorni prima del {d.strftime('%d/%m/%Y')}, quando scade il token.", False

    if cmd == "/aggiungi":
        if not arg:
            return "Scrivi il nome inglese della carta, es. /aggiungi Dark Armed Dragon", False
        if not _add_card(arg, config):
            return f"{html.escape(arg)} è già monitorata.", False
        return (f"✅ Aggiunta <b>{html.escape(arg)}</b>. La cerco su Cardtrader al prossimo giro: "
                "se il nome non è esatto te lo dico."), True

    if cmd == "/rimuovi":
        found = _find_card(arg, config["cards"]) if arg else None
        if not found:
            return f"Non trovo «{html.escape(arg)}» tra le carte monitorate.", False
        config["cards"] = [c for c in config["cards"] if c != found]
        fl["extra_cards"] = [c for c in fl["extra_cards"] if c.lower() != found.lower()]
        if not _find_card(found, fl["excluded_cards"]):
            fl["excluded_cards"].append(found)
        return f"🗑 Non monitoro più <b>{html.escape(found)}</b> (anche dopo l'aggiornamento settimanale).", True

    if cmd == "/stato":
        d = today()
        deals_today, others_today = alerts_of_day(sent_alerts, d)
        state = "⏸ in pausa" if bot_state["paused"] else "▶️ attivo"
        return (f"<b>Stato bot Yu-Gi-Oh!</b>\n"
                f"Notifiche: {state}\n"
                f"Carte monitorate: {len(config['cards'])}\n"
                f"Sconto minimo: {effective_discount(config, bot_state)}%\n"
                f"Solo CT Zero: {'sì' if config.get('ct_zero_only', True) else 'no'}\n"
                f"Occasioni notificate oggi: {len(deals_today)}"
                + (f" (più {len(others_today)} desideri e copie nuove)" if others_today else "") + "\n"
                f"Lista desideri: {len(wishlist)} carte\n"
                f"{_coverage()}"
                f"Scadenza token cron-job.org: {bot_state.get('cron_token_expires') or 'non impostata (/scadenza)'}"), False

    if cmd == "/oggi":
        d = today()
        rows, _ = alerts_of_day(sent_alerts, d)
        if not rows:
            return "Oggi nessuna occasione notificata, per ora.", False
        rows.sort(key=lambda v: -(v.get("s") or 0))
        lines = [f"<b>Migliori occasioni di oggi</b> ({len(rows)} in totale)"]
        for v in rows[:10]:
            price = f"{v['p'] / 100:.2f} €".replace(".", ",") if v.get("p") else "?"
            lines.append(f"• {html.escape(v['n'])} — {price} (−{v.get('s', '?')}%)")
        return "\n".join(lines), False

    if cmd == "/silenziate":
        sil = silenced_cards(bot_state)
        if not sil:
            return "Nessuna carta silenziata.", False
        lines = ["🔕 <b>Carte silenziate</b>"]
        for k, until in sorted(sil.items()):
            lines.append(f"• {html.escape(k)} — fino al {date.fromisoformat(until).strftime('%d/%m')}")
        lines.append("\nPer riattivarne una: /riattiva Nome carta")
        return "\n".join(lines), False

    if cmd == "/riattiva":
        if bot_state.get("silenced", {}).pop(arg.strip().lower(), None) is None:
            return f"«{html.escape(arg)}» non è tra le carte silenziate. Vedi /silenziate", False
        return f"🔔 Di nuovo attive le notifiche per <b>{html.escape(arg)}</b>.", False

    return "Comando non riconosciuto. Scrivi /aiuto per l'elenco.", False


# ---------------------------------------------------------------------------
# Pulsanti e acquisti
# ---------------------------------------------------------------------------

CSV_COLUMNS = ["Game", "Set Name", "Item Name", "Rarity", "Condition", "Language", "First Edition",
               "Price in EUR Cents", "Quantity", "Date", "Seller", "Blueprint ID", "Product ID"]


def purchases_csv(purchases):
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=CSV_COLUMNS)
    w.writeheader()
    for p in purchases:
        w.writerow({
            "Game": "Yu-Gi-Oh!", "Set Name": p.get("set", ""), "Item Name": p.get("card", ""),
            "Rarity": p.get("rarity", ""), "Condition": p.get("condition", ""), "Language": "en",
            "First Edition": {True: "true", False: "false"}.get(p.get("first_edition"), ""),
            "Price in EUR Cents": p.get("price_cents", ""), "Quantity": 1, "Date": p.get("date", ""),
            "Seller": p.get("seller", ""), "Blueprint ID": p.get("bp", ""), "Product ID": p.get("pid", ""),
        })
    return out.getvalue().encode("utf-8-sig")


def _bp_info(bp_id):
    idx = load_json(INDEX_FILE, {})
    for exp in idx.get("expansions", {}).values():
        if bp_id in exp["blueprints"]:
            return exp["name"], exp["blueprints"][bp_id]
    return "", {}


def handle_button(data, bot_state, sent_alerts, purchases):
    """Pulsanti: "b:<bp>:<pid>" = comprata, "m:<bp>" = silenzia la carta 7 giorni.
    Ritorna (risposta breve, messaggio di conferma)."""
    kind, _, rest = data.partition(":")
    if kind == "b":
        bp_id, _, pid = rest.partition(":")
        if any(str(p.get("pid")) == pid for p in purchases):
            return "Già segnata", None
        alert = (sent_alerts.get(f"{bp_id}:{pid}") or sent_alerts.get(f"w:{bp_id}:{pid}")
                 or sent_alerts.get(f"n:{bp_id}:{pid}") or {})
        set_name, bp = _bp_info(bp_id)
        card = alert.get("n") or bp.get("name", "?")
        purchases.append({"date": today(), "card": card, "set": set_name, "rarity": bp.get("rarity"),
                          "condition": alert.get("c"), "first_edition": alert.get("fe"),
                          "price_cents": alert.get("p"), "seller": alert.get("sl"),
                          "bp": bp_id, "pid": pid})
        price = f" a {alert['p'] / 100:.2f} €".replace(".", ",") if alert.get("p") else ""
        return "✅ Segnata come comprata", (f"✅ Segnata come comprata: <b>{html.escape(card)}</b>{price}. "
                                            f"Acquisti registrati: {len(purchases)} (/acquisti per il file).")
    if kind == "m":
        _, bp = _bp_info(rest)
        name = bp.get("name")
        if not name:
            return "Carta non trovata", None
        until = (now() + timedelta(days=SILENCE_DAYS)).date().isoformat()
        bot_state.setdefault("silenced", {})[name.lower()] = until
        return "🔕 Silenziata", (f"🔕 <b>{html.escape(name)}</b> silenziata fino al "
                                f"{date.fromisoformat(until).strftime('%d/%m')}. Per riattivarla: /riattiva {html.escape(name)}")
    return "?", None


def process_commands(tg, config, bot_state, sent_alerts, wishlist=None, purchases=None):
    """Legge i messaggi e i tocchi sui pulsanti arrivati dall'ultimo giro.
    Ritorna True se config è cambiato (carte aggiunte/rimosse)."""
    if purchases is None:
        purchases = []
    try:
        updates = tg.get_updates(bot_state["telegram_offset"])
    except Exception as e:
        print(f"  ! Non riesco a leggere i comandi Telegram: {e}")
        return False
    changed = False
    for u in updates:
        bot_state["telegram_offset"] = u["update_id"] + 1
        cb = u.get("callback_query")
        if cb:
            if str(((cb.get("message") or {}).get("chat") or {}).get("id")) != tg.chat_id:
                continue
            print(f"Pulsante: {cb.get('data')}")
            short, confirm = handle_button(cb.get("data", ""), bot_state, sent_alerts, purchases)
            tg.answer_button(cb.get("id"), short)
            if confirm:
                tg.send(confirm)
            continue
        msg = u.get("message") or {}
        text = (msg.get("text") or "").strip()
        if str((msg.get("chat") or {}).get("id")) != tg.chat_id:
            continue  # messaggi da altre chat: ignorati
        if not text.startswith("/"):
            continue
        print(f"Comando ricevuto: {text}")
        if text.split()[0].split("@")[0].lower() == "/acquisti":
            if not purchases:
                tg.send("Nessun acquisto registrato. Usa il pulsante ✅ Comprata sotto le occasioni.")
            else:
                spent = sum(p.get("price_cents") or 0 for p in purchases) / 100
                if not tg.send_document(f"acquisti_ping-carte_{today()}.csv", purchases_csv(purchases),
                                        caption=f"{len(purchases)} acquisti, {spent:.2f} € in tutto. "
                                                "Formato export Cardtrader: importalo nell'archivio carte."):
                    # prima, se il file non partiva, non arrivava nessuna risposta
                    tg.send("⚠️ Non sono riuscito a mandare il file degli acquisti. "
                            "Riprova con /acquisti tra qualche minuto.")
            continue
        reply, cfg_changed = handle_command(text, config, bot_state, sent_alerts, wishlist)
        changed = changed or cfg_changed
        tg.send(reply)
    return changed


def main():
    token, chat_id = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        sys.exit("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID non impostati")
    config = load_json(CONFIG_FILE, None)
    bot_state = load_bot_state()
    sent_alerts = load_sent_alerts()
    wishlist = load_wishlist()
    purchases = load_json(PURCHASES_FILE, [])
    tg = Telegram(token, chat_id)
    if process_commands(tg, config, bot_state, sent_alerts, wishlist, purchases):
        save_json(CONFIG_FILE, config)
    save_json(BOT_STATE_FILE, bot_state)
    save_json(WISHLIST_FILE, wishlist)
    save_json(PURCHASES_FILE, purchases)


if __name__ == "__main__":
    main()
