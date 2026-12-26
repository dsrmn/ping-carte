"""File di stato del bot. Stanno nella cartella STATE_DIR (variabile
d'ambiente, default: cartella corrente). Nel workflow è la cartella "stato",
cioè il ramo "stato" del repository, che viene sovrascritto a ogni giro con
un solo commit: così la storia di Git non si gonfia.

  bot_state.json      pausa, impostazioni cambiate da Telegram, controlli di salute
  sent_alerts.json    inserzioni già notificate (con prezzo e data)
  price_history.json  una mediana al giorno per ogni versione di carta
  wishlist.json       lista dei desideri con prezzo obiettivo
"""
import json
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Rome")
CONFIG_FILE = "config.json"
STATE_DIR = os.environ.get("STATE_DIR", ".")
BOT_STATE_FILE = os.path.join(STATE_DIR, "bot_state.json")
SENT_ALERTS_FILE = os.path.join(STATE_DIR, "sent_alerts.json")
HISTORY_FILE = os.path.join(STATE_DIR, "price_history.json")
WISHLIST_FILE = os.path.join(STATE_DIR, "wishlist.json")
SCAN_STATE_FILE = os.path.join(STATE_DIR, "scan_state.json")  # quando è stata controllata ogni versione
PENDING_FILE = os.path.join(STATE_DIR, "pending.json")        # occasioni in attesa (economiche / carta in pausa)
PURCHASES_FILE = os.path.join(STATE_DIR, "purchases.json")    # acquisti segnati con il pulsante ✅


def now():
    return datetime.now(TZ)


def today():
    return now().date().isoformat()


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data, indent=2, compact=False):
    # scrive su un file temporaneo e poi lo sostituisce in un colpo solo: se il
    # giro viene interrotto a metà scrittura il file vecchio resta intatto
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        if compact:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        else:
            json.dump(data, f, indent=indent, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def load_bot_state():
    st = load_json(BOT_STATE_FILE, {})
    st.setdefault("paused", False)
    st.setdefault("overrides", {})
    st.setdefault("telegram_offset", 0)
    st.setdefault("last_summary_date", None)
    return st


def silenced_cards(bot_state):
    """{nome minuscolo: data fine} delle carte silenziate ancora attive."""
    d = today()
    return {k: v for k, v in bot_state.get("silenced", {}).items() if v >= d}


def effective_discount(config, bot_state):
    return bot_state["overrides"].get(
        "discount_below_average_pct", config["deal_criteria"]["discount_below_average_pct"])


def load_wishlist():
    """{nome_minuscolo: {"name": nome, "max": prezzo_euro, "since": data}}"""
    return load_json(WISHLIST_FILE, {})


def load_sent_alerts():
    """{chiave: {"p": prezzo_cent, "d": data, "n": carta, "s": sconto%}}.
    Converte il vecchio formato (lista di chiavi)."""
    raw = load_json(SENT_ALERTS_FILE, {})
    if isinstance(raw, list):
        d = today()
        return {k: {"p": None, "d": d} for k in raw}
    return raw


def alerts_of_day(sent, d):
    """(occasioni, altri avvisi) notificati il giorno d. Desideri ("w:...") e
    copie nuove di carte con poche inserzioni ("n:...") hanno sconto 0 e non
    sono occasioni: si contano a parte."""
    deals, others = [], []
    for k, v in sent.items():
        if v.get("d") != d or not v.get("n"):
            continue
        (others if k.startswith(("w:", "n:")) else deals).append(v)
    return deals, others


def prune_sent_alerts(sent, days):
    limit = (now() - timedelta(days=days)).date().isoformat()
    return {k: v for k, v in sent.items() if (v.get("d") or "") >= limit}
