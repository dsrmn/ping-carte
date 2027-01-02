"""
Esegue UNA scansione dei prezzi Cardtrader per la lista di carte Yu-Gi-Oh!
e notifica su Telegram le occasioni trovate. Pensato per essere lanciato
da GitHub Actions ogni 20 minuti circa (vedi .github/workflows/monitor.yml).

PREZZO DI RIFERIMENTO di ogni versione di carta:
  - mediana delle inserzioni attuali (tolti gli estremi, config: trim_pct),
    considerando tutti i venditori che rispettano i filtri;
  - se c'è abbastanza storico (config: price_history.min_days_for_reference
    giorni negli ultimi 30) si usa il PIÙ BASSO tra la mediana attuale e la
    mediana storica: così un rialzo improvviso non crea false occasioni.

OCCASIONE: inserzione di un venditore CT Zero (config: ct_zero_only) che costa
  - almeno discount_below_average_pct% meno del riferimento, e
  - almeno min_saving_eur in meno (evita "occasioni" da pochi centesimi).
Un'inserzione già notificata viene segnalata di nuovo solo se il prezzo
scende di almeno notifications.renotify_if_cheaper_pct%, o se è ancora in
vendita dopo notifications.repeat_after_days giorni (tabella, una volta al giorno).

Una volta al giorno (dopo daily_summary.hour) arriva un riepilogo con le
carte salite o scese di più nell'ultima settimana.

Variabili d'ambiente: CARDTRADER_TOKEN, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
Opzioni: --dry-run  stampa i messaggi nel log senza mandarli né salvare nulla
"""
import html
import os
import signal
import statistics
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta

from cardtrader_api import CardTraderClient
from foto import card_strip

from state import (CONFIG_FILE, BOT_STATE_FILE, SENT_ALERTS_FILE, HISTORY_FILE, SCAN_STATE_FILE, TZ,
                   PENDING_FILE, PURCHASES_FILE, WISHLIST_FILE, silenced_cards,
                   now, today, load_json, save_json, load_bot_state, load_sent_alerts,
                   load_wishlist, prune_sent_alerts, effective_discount, alerts_of_day)
from telegram_bot import PHOTO_TAG, Telegram, process_commands

INDEX_FILE = "cards_index.json"
INDEX_VERSION = 4
STATS_FILE = "format_library_stats.json"

CONDITION_ORDER = ["Mint", "Near Mint", "Slightly Played", "Moderately Played", "Played", "Poor"]
CONDITION_SHORT = {"Mint": "M", "Near Mint": "NM", "Slightly Played": "SP",
                   "Moderately Played": "MP", "Played": "PL", "Poor": "PO"}
MAX_LISTINGS_PER_MESSAGE = 5
MAX_SEND_FAILS = 3  # invii Telegram rifiutati di fila dopo cui si aspetta il prossimo invio
SUSPICIOUS_DISCOUNT = 80  # oltre questo sconto il riferimento è probabilmente falsato
# Emoji della condizione nei messaggi
CONDITION_EMOJI = {"Mint": "✅", "Near Mint": "✅", "Slightly Played": "🟢", "Moderately Played": "🟠"}
# Classi di condizione con riferimento separato: una MP si confronta con le MP
CONDITION_CLASS = {"Mint": "NM", "Near Mint": "NM", "Slightly Played": "SP",
                   "Moderately Played": "MP", "Played": "PL", "Poor": "PO"}


def condition_rank(condition_name):
    try:
        return CONDITION_ORDER.index(condition_name)
    except ValueError:
        return None


def trimmed_median(values, trim_pct):
    """Mediana dopo aver tolto trim_pct dei valori più bassi e più alti.
    Con un numero pari di valori prende il più basso dei due centrali
    (median_low): così un'inserzione a prezzo assurdo non gonfia il
    riferimento quando le inserzioni sono poche."""
    sorted_vals = sorted(values)
    n = len(sorted_vals)
    k = int(n * trim_pct)
    trimmed = sorted_vals[k:n - k] if n - 2 * k >= 1 else sorted_vals
    return statistics.median_low(trimmed)


def find_prop(product, *needles):
    props = product.get("properties_hash", {}) or {}
    for key, value in props.items():
        if any(n in key.lower() for n in needles):
            return value
    return None


def get_rarity(product):
    value = find_prop(product, "rarity")
    return str(value).strip().lower() if value else None


def is_ct_zero(product):
    """Il venditore spedisce tramite CT Zero (hub di Cardtrader)."""
    user = product.get("user") or {}
    for obj in (user, product):
        for key in ("can_sell_via_hub", "ct_zero", "hub"):
            if obj.get(key) is True:
                return True
    return False


def eur(value):
    return f"{value:.2f} €".replace(".", ",")


def flag(country_code):
    if not country_code or len(country_code) != 2 or not country_code.isalpha():
        return ""
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in country_code.upper())


# ---------------------------------------------------------------------------
# Storico prezzi
# ---------------------------------------------------------------------------

def history_reference(series, min_days):
    """Mediana delle mediane giornaliere degli ultimi 30 giorni (oggi escluso)."""
    limit = (now() - timedelta(days=30)).date().isoformat()
    d = today()
    vals = [c for day, c in series.items() if limit <= day < d]
    if len(vals) < min_days:
        return None
    return statistics.median(vals) / 100


def value_days_ago(series, days):
    """Mediana registrata circa `days` giorni fa (tolleranza ±1 giorno)."""
    for delta in (days, days + 1, days - 1):
        day = (now() - timedelta(days=delta)).date().isoformat()
        if day in series:
            return series[day] / 100
    return None


def prune_history(history, keep_days):
    limit = (now() - timedelta(days=keep_days)).date().isoformat()
    for bp_id in list(history):
        history[bp_id] = {d: c for d, c in history[bp_id].items() if d >= limit}
        if not history[bp_id]:
            del history[bp_id]


# ---------------------------------------------------------------------------
# Scansione
# ---------------------------------------------------------------------------

def edition_key(product):
    fe = find_prop(product, "first_edition", "1st")
    if fe is True or str(fe).lower() in ("true", "1", "yes"):
        return "1st"
    if fe is False or str(fe).lower() in ("false", "0", "no"):
        return "unl"
    return "?"


def repeat_reason(previous, price, settings):
    """Un'inserzione già segnalata torna per due motivi soli: "ribasso" (prezzo
    sceso almeno di renotify_pct% rispetto all'ultimo messaggio; 1 centesimo
    non conta, è il cambio del dollaro) o "ancora" (più di repeat_days giorni
    interi dal messaggio; le economiche solo con repeat_cheap). None: niente."""
    prev_cents, cents = previous.get("p"), int(round(price * 100))
    if not prev_cents:
        return None
    if prev_cents - cents >= 2 and cents <= prev_cents * (1 - settings["renotify_pct"] / 100):
        return "ribasso"
    days = settings.get("repeat_days", 0)
    if days and (price >= settings.get("cheap_below", 0) or settings.get("repeat_cheap")):
        if (previous.get("d") or today()) < (now() - timedelta(days=days)).date().isoformat():
            return "ancora"
    return None


def deals_for_group(bp_id, bp, exp, edition, eligible, settings, sent_alerts, history, d, near,
                    ref_only=(), unlimited_pool=(), new_after=None, scarce=None):
    """Occasioni tra le inserzioni di UNA versione e UNA edizione.

    Riferimento per classe di condizione (NM, SP, MP): un'inserzione MP si
    confronta con la mediana delle MP. Se di quella condizione ci sono troppe
    poche inserzioni, si usa la mediana di tutte le condizioni, ma solo per
    le inserzioni Near Mint/Mint (per una MP sarebbe un confronto falsato)."""
    found = []
    if not eligible:
        return found
    base = f"{bp_id}:{edition}" if edition != "?" else bp_id

    def reference(items, key):
        current = trimmed_median([x for x, _, _ in items], settings["trim_pct"])
        series = history.setdefault(key, {})
        if d not in series:  # una registrazione al giorno (la prima del giorno)
            series[d] = int(round(current * 100))
        hist_ref = history_reference(series, settings["min_history_days"])
        ref = min(current, hist_ref) if hist_ref else current
        return ref, bool(hist_ref) and hist_ref < current, hist_ref, current

    # Per confrontare un'inserzione con le ALTRE (senza il suo prezzo, che con
    # poche copie abbassa la mediana proprio quando è conveniente):
    # classe -> (valori della base di calcolo, fattore di condizione, storico)
    pools = {}
    overall = reference(eligible, base) if len(eligible) >= settings["min_listings"] else None
    by_class = {}
    for item in eligible:
        cls = CONDITION_CLASS.get((item[1].get("properties_hash") or {}).get("condition"), "?")
        by_class.setdefault(cls, []).append(item)
    refs = {}
    todays = {}  # classe -> riferimento dalle sole inserzioni di oggi, quando lo storico lo abbassa
    for cls, items in by_class.items():
        if len(items) >= settings["min_listings"]:
            ref, from_hist, hist_ref, current = reference(items, f"{base}:{cls}")
            todays[cls] = current
            refs[cls] = (ref, from_hist, len(items), cls)
            pools[cls] = ([x for x, _, _ in items], 1.0, hist_ref)
    # NM con troppe poche copie: NON la mediana grezza di tutte le condizioni
    # (fatta quasi solo di SP/MP, quindi troppo bassa per una NM: una Moray of
    # Greed NM a 5,75 € contro SP a 7,11 € risultava solo −19%), ma il
    # riferimento "equivalente NM" qui sotto, che riporta ogni condizione a NM.
    # SP/MP con troppe poche copie: riferimento stimato dalle Near Mint, ridotto
    # di una percentuale fissa (config: condition_fallback_factors)
    factors = settings.get("fallback_factors", {})
    if "NM" in refs:
        nm_ref, nm_hist, nm_n, _ = refs["NM"]
        for cls, factor in factors.items():
            if cls in by_class and cls not in refs:
                refs[cls] = (nm_ref * factor, nm_hist, nm_n, f"stimata da NM −{round((1 - factor) * 100)}%")
                todays[cls] = todays["NM"] * factor
    # Ultima possibilità: poche copie per ogni condizione e nessuna base NM.
    # Si usano TUTTE le copie dell'edizione, riportate a "equivalente NM"
    # (prezzo / fattore della loro condizione), e si torna alla condizione
    # dell'inserzione col suo fattore.
    missing = [c for c in by_class if c not in refs and (c == "NM" or c in factors)]
    if missing:
        all_f = {"NM": 1.0, **factors, **settings.get("ref_only_factors", {})}
        norm = [x / all_f[CONDITION_CLASS.get((p.get("properties_hash") or {}).get("condition"), "?")]
                for x, p, _ in list(eligible) + list(ref_only)
                if CONDITION_CLASS.get((p.get("properties_hash") or {}).get("condition"), "?") in all_f]
        if len(norm) >= settings["min_listings"]:
            nm_equiv = trimmed_median(norm, settings["trim_pct"])
            for cls in missing:
                f = all_f[cls]
                note = "stimata da tutte le condizioni" + (f" (−{round((1 - f) * 100)}%)" if f < 1 else "")
                refs[cls] = (nm_equiv * f, False, len(norm), note)
                pools[cls] = (norm, f, None)
        elif edition == "1st" and unlimited_pool:
            # 1ª edizione con troppe poche copie: si confronta con le Unlimited
            # della stessa versione (di solito la 1ª edizione vale almeno quanto
            # la Unlimited, quindi il confronto è prudente)
            norm_u = [x / all_f[CONDITION_CLASS.get((p.get("properties_hash") or {}).get("condition"), "?")]
                      for x, p, _ in unlimited_pool
                      if CONDITION_CLASS.get((p.get("properties_hash") or {}).get("condition"), "?") in all_f]
            if len(norm_u) >= settings["min_listings"]:
                nm_equiv = trimmed_median(norm_u, settings["trim_pct"])
                for cls in missing:
                    f = all_f[cls]
                    note = "stimata dalle Unlimited" + (f" (−{round((1 - f) * 100)}%)" if f < 1 else "")
                    refs[cls] = (nm_equiv * f, False, len(norm_u), note)

    if "NM" in by_class and "NM" not in refs and overall:
        # ultima risorsa (es. condizioni non riconosciute): la mediana grezza
        refs["NM"] = (overall[0], overall[1], len(eligible), None)
        pools["NM"] = ([x for x, _, _ in eligible], 1.0, overall[2])
        todays["NM"] = overall[3]

    for price, p, hub in eligible:
        cls = CONDITION_CLASS.get((p.get("properties_hash") or {}).get("condition"), "?")
        if cls not in refs:
            # Troppe poche inserzioni per un prezzo di riferimento: niente
            # sconto da calcolare, ma una copia appena caricata si segnala lo stesso
            if scarce is not None:
                item = new_scarce_listing(price, p, hub, bp_id, bp, exp, base, cls, len(eligible),
                                          settings, sent_alerts, history, new_after)
                if item:
                    scarce.append(item)
            continue
        ref, from_hist, n_ref, ref_cls = refs[cls]
        ref_today = todays.get(cls, ref)
        if cls in pools:
            vals, f, hist_ref = pools[cls]
            rest = list(vals)
            own = price / f if f != 1.0 else price
            if own in rest:
                rest.remove(own)
                if len(rest) >= 2:
                    current = trimmed_median(rest, settings["trim_pct"]) * f
                    ref = min(current, hist_ref) if hist_ref else current
                    from_hist = bool(hist_ref) and hist_ref < current
                    ref_today = current
        if settings["ct_zero_only"] and not hub:
            continue
        if settings["deal_countries"] and (p.get("user") or {}).get("country_code") not in settings["deal_countries"]:
            continue
        # Prezzo salito di recente: rispetto alle ultime settimane non è
        # un'occasione, ma rispetto alle inserzioni di oggi sì. Si segnala con
        # una nota (config: rising_prices), tranne le carte economiche.
        usual_ref = None
        if (settings.get("rising_enabled") and from_hist and price >= settings.get("cheap_below", 0)
                and round((1 - price / ref) * 100) < settings["discount"]
                and round((1 - price / ref_today) * 100) >= settings["discount"]):
            usual_ref, ref, from_hist = ref, ref_today, False
        if ref - price < settings["min_saving"]:
            continue
        discount = round((1 - price / ref) * 100)
        if discount < settings["discount"]:
            if discount >= settings["near_min"]:
                near.append({"name": bp["name"], "expansion": exp["name"], "rarity": bp.get("rarity"),
                             "price": price, "ref": round(ref, 2), "discount": discount,
                             "condition": CONDITION_SHORT.get((p.get("properties_hash") or {}).get("condition"), "?"),
                             "url": f"https://www.cardtrader.com/en/cards/{bp_id}"})
            continue
        alert_key = f"{bp_id}:{p.get('id')}"
        # già avvisata come copia nuova di una carta con poche inserzioni: si
        # riavvisa solo se il prezzo scende, come per le occasioni
        previous = sent_alerts.get(alert_key) or sent_alerts.get(f"n:{alert_key}")
        if previous is not None and not previous.get("p"):
            # Avviso della prima versione del bot (fino al 20/11/2026), salvato
            # senza prezzo: senza un prezzo da confrontare l'inserzione restava
            # muta anche dopo un ribasso. Ora torna a valere come nuova. Quelle
            # economiche sono centinaia: si registra solo il prezzo di oggi, e
            # si riavvisa se scende.
            if price < settings.get("cheap_below", 0):
                previous["p"] = int(round(price * 100))
                continue
            previous = None
        cheaper_than = reason = None
        if previous is not None:
            reason = repeat_reason(previous, price, settings)
            if reason is None:
                continue
            cheaper_than = previous["p"] / 100 if reason == "ribasso" else None
        found.append(listing_info(p, price, bp_id, bp, exp) | {
            "ref": round(ref, 2),
            "ref_is_history": from_hist,
            "usual_ref": round(usual_ref, 2) if usual_ref else None,
            "ref_condition": ref_cls,
            "discount": discount,
            "n_listings": n_ref,
            "cheaper_than": cheaper_than,
            "repeat": reason == "ancora",
            "alert_key": alert_key,
        })
    return found


def new_scarce_listing(price, p, hub, bp_id, bp, exp, base, cls, n_listings, settings, sent_alerts,
                       history, new_after):
    """Copia appena caricata di una versione con poche o nessun'altra
    inserzione (nessun prezzo di riferimento possibile). Stessi filtri delle
    occasioni (CT Zero, paesi), più: deve essere nuova rispetto all'ultimo
    controllo e non già segnalata."""
    if not settings.get("scarce_enabled", True) or new_after is None:
        return None
    pid = p.get("id")
    if not isinstance(pid, int) or pid <= new_after:
        return None
    if settings["ct_zero_only"] and not hub:
        return None
    if settings["deal_countries"] and (p.get("user") or {}).get("country_code") not in settings["deal_countries"]:
        return None
    if price < settings.get("scarce_min_price", 0):
        return None
    alert_key = f"n:{bp_id}:{pid}"
    if alert_key in sent_alerts:
        return None
    # ultimo prezzo noto (storico degli ultimi 30 giorni), se c'è
    series = history.get(f"{base}:{cls}") or history.get(base) or {}
    known = history_reference(series, 1) if series else None
    return listing_info(p, price, bp_id, bp, exp) | {
        "alert_key": alert_key, "n_listings": n_listings, "known_ref": known,
        "new": True, "cheaper_than": None,
    }


def listing_info(p, price, bp_id, bp, exp):
    user = p.get("user") or {}
    rarity = find_prop(p, "rarity") or bp.get("rarity")
    return {
        "price": price,
        "expansion": exp["name"],
        "set_code": exp.get("code"),
        "number": bp.get("number"),
        "rarity": str(rarity) if rarity else None,
        "condition": (p.get("properties_hash") or {}).get("condition"),
        "first_edition": find_prop(p, "first_edition", "1st"),
        "seller": user.get("username", "?"),
        "country": user.get("country_code"),
        "url": f"https://www.cardtrader.com/en/cards/{bp_id}",
        "image": bp.get("image"),
    }


def wishlist_hits(bp_id, bp, exp, eligible, settings, wishlist, sent_alerts):
    """Inserzioni sotto il prezzo obiettivo della lista desideri."""
    w = wishlist.get(bp["name"].lower())
    if not w:
        return []
    hits = []
    for price, p, hub in eligible:
        if price > w["max"]:
            continue
        if settings["ct_zero_only"] and not hub:
            continue
        if settings["deal_countries"] and (p.get("user") or {}).get("country_code") not in settings["deal_countries"]:
            continue
        key = f"w:{bp_id}:{p.get('id')}"
        previous = sent_alerts.get(key)
        cheaper_than = reason = None
        if previous is not None:
            reason = repeat_reason(previous, price, settings)
            if reason is None:
                continue
            cheaper_than = previous["p"] / 100 if reason == "ribasso" else None
        hits.append(listing_info(p, price, bp_id, bp, exp) | {
            "target": w["max"], "cheaper_than": cheaper_than, "alert_key": key, "discount": 0})
    return hits


def is_old_expansion(exp, settings):
    """Set uscito fino ad Abyss Rising incluso: lì vanno bene tutte le rarità.
    Vale la data di uscita (da YGOPRODeck, salvata nell'indice) e, in più,
    l'elenco manuale old_expansion_codes."""
    if exp.get("code", "") in settings["old_expansion_codes"]:
        return True
    release = exp.get("release")
    return bool(release) and release[:10] <= settings.get("old_sets_until", "2012-11-03")


def check_expansion(exp, products_by_bp, settings, sent_alerts, history, stats, wishlist=None,
                    new_after=None):
    """Ritorna {nome carta: [occasioni]} per una espansione e aggiorna lo storico.
    Le quasi occasioni finiscono in stats["near"], i desideri in stats["wishes"]."""
    found = {}
    stats.setdefault("near", [])
    stats.setdefault("wishes", {})
    stats.setdefault("scarce", {})
    require_rarity_filter = not is_old_expansion(exp, settings)
    d = today()

    for bp_id, bp in exp["blueprints"].items():
        eligible = []
        ref_only = []
        for p in products_by_bp.get(int(bp_id), []):
            price_info = p.get("price", {}) or {}
            cents = price_info.get("cents")
            # prezzo mancante, zero o non numerico: inserzione scartata (una
            # copia a 0 € non è un'occasione vera e falserebbe la media)
            if (not isinstance(cents, (int, float)) or isinstance(cents, bool) or cents <= 0
                    or price_info.get("currency", "EUR") != "EUR"):
                continue
            if p.get("on_vacation") or (p.get("user") or {}).get("on_vacation"):
                continue
            if p.get("graded"):  # carte gradate: prezzi a parte
                continue
            if settings["countries"] and (p.get("user") or {}).get("country_code") not in settings["countries"]:
                continue
            if require_rarity_filter:
                rarity = get_rarity(p) or (bp.get("rarity") or "").lower() or None
                if rarity is None or rarity not in settings["allowed_rarities"]:
                    continue
            if settings["min_condition_rank"] is not None:
                cond = (p.get("properties_hash") or {}).get("condition")
                rank = condition_rank(cond)
                if rank is None or rank > settings["min_condition_rank"]:
                    # Played/Poor: mai segnalate, ma utili come informazione
                    # sul prezzo quando le altre copie sono poche
                    if CONDITION_CLASS.get(cond) in settings.get("ref_only_factors", {}):
                        ref_only.append((cents / 100.0, p, is_ct_zero(p)))
                    continue
            hub = is_ct_zero(p)
            stats["listings"] += 1
            stats["ct_zero"] += hub
            eligible.append((cents / 100.0, p, hub))

        # Prima edizione e Unlimited hanno prezzi molto diversi: riferimento separato
        by_edition = {}
        for item in eligible:
            by_edition.setdefault(edition_key(item[1]), []).append(item)
        ref_only_by_ed = {}
        for item in ref_only:
            ref_only_by_ed.setdefault(edition_key(item[1]), []).append(item)
        for edition, items in by_edition.items():
            unl_pool = (by_edition.get("unl", []) + ref_only_by_ed.get("unl", [])) if edition == "1st" else []
            scarce = []
            deals = deals_for_group(bp_id, bp, exp, edition, items, settings, sent_alerts, history, d,
                                    stats["near"], ref_only_by_ed.get(edition, []), unl_pool,
                                    new_after, scarce)
            if deals:
                found.setdefault(bp["name"], []).extend(deals)
            if scarce:
                stats["scarce"].setdefault(bp["name"], []).extend(scarce)
        hits = wishlist_hits(bp_id, bp, exp, eligible, settings, wishlist or {}, sent_alerts)
        if hits:
            stats["wishes"].setdefault(bp["name"], []).extend(hits)
    return found


# ---------------------------------------------------------------------------
# Messaggi
# ---------------------------------------------------------------------------

def details_line(d):
    parts = []
    if d["condition"]:
        parts.append(f"{d['condition']} ({CONDITION_SHORT.get(d['condition'], '?')})")
    fe = d["first_edition"]
    if fe is True or str(fe).lower() in ("true", "1", "yes"):
        parts.append("1ª edizione")
    elif fe is False or str(fe).lower() in ("false", "0", "no"):
        parts.append("Unlimited")
    parts.append("CT Zero")
    return " · ".join(parts)


def is_big(d, big_saving):
    """Occasione grossa: risparmio di almeno big_saving euro (e sconto non sospetto)."""
    return bool(big_saving) and d["discount"] < SUSPICIOUS_DISCOUNT and d["ref"] - d["price"] >= big_saving


def format_message(card_name, deals, popularity, big_saving=0):
    deals = sorted(deals, key=lambda d: (d["discount"] >= SUSPICIOUS_DISCOUNT, -d["discount"]))
    n = len(deals)
    best = deals[0]
    big = any(is_big(d, big_saving) for d in deals)
    title = f"{'🔥' if big else '🃏'} <b>{html.escape(card_name)}</b>"
    if popularity:
        title += "  ⭐ " + " · ".join(f"n° {rank} in {fmt}" for fmt, rank in popularity)
    lines = [title,
             f"{n} occasion{'e' if n == 1 else 'i'} · la migliore a <b>{eur(best['price'])}</b> (−{best['discount']}%)"]
    for d in deals[:MAX_LISTINGS_PER_MESSAGE]:
        edition = " · ".join(html.escape(x) for x in (d["expansion"], d["number"], d["rarity"]) if x)
        rc = d.get("ref_condition") or ""
        if rc.startswith("stimata dalle Unlimited"):
            ref_note = f"poche copie in 1ª edizione: rif. {rc}"
        elif rc.startswith("stimata da tutte"):
            ref_note = f"poche copie per condizione: rif. {rc}"
        elif rc.startswith("stimata"):
            ref_note = f"poche copie {CONDITION_SHORT.get(d['condition'], '')}: rif. {rc}"
        else:
            cond = f" {rc}" if rc else ""
            ref_note = (f"media{cond} ultime settimane" if d["ref_is_history"]
                        else f"mediana{cond} su {d['n_listings']} inserzioni")
        lines += ["", f"💰 <b>{eur(d['price'])}</b> invece di {eur(d['ref'])} (−{d['discount']}%) · {ref_note}"]
        if is_big(d, big_saving):
            lines.append(f"🔥 Risparmi {eur(d['ref'] - d['price'])}")
        if d.get("usual_ref"):
            lines.append(f"📈 Prezzo salito di recente: nelle ultime settimane valeva circa {eur(d['usual_ref'])}")
        if d.get("new"):
            lines.append("🆕 Appena messa in vendita")
        if d["discount"] >= SUSPICIOUS_DISCOUNT:
            lines.append("⚠️ Sconto sospetto: forse la mediana è falsata da inserzioni a prezzo esagerato, controlla")
        if d["cheaper_than"]:
            lines.append(f"⬇️ Ribassata: prima era {eur(d['cheaper_than'])}")
        lines.append(f"📦 {edition}")
        lines.append(f"{CONDITION_EMOJI.get(d['condition'], '✅')} {html.escape(details_line(d))}")
        country = d.get("country") or ""
        lines.append(f"👤 {html.escape(str(d['seller']))} {flag(country)} {html.escape(country)}".rstrip())
        lines.append(f"🔗 <a href=\"{html.escape(d['url'], quote=True)}\">Apri su Cardtrader</a>")
    if n > MAX_LISTINGS_PER_MESSAGE:
        lines += ["", f"…e altre {n - MAX_LISTINGS_PER_MESSAGE} inserzioni"]
    return "\n".join(lines)


def alert_record(x, card, discount):
    """Riga di sent_alerts: prezzo, data, carta, sconto, condizione, edizione,
    venditore (gli ultimi servono al pulsante ✅ per registrare l'acquisto)."""
    fe = x.get("first_edition")
    fe = True if fe is True or str(fe).lower() in ("true", "1", "yes") else (
        False if fe is False or str(fe).lower() in ("false", "0", "no") else None)
    return {"p": int(round(x["price"] * 100)), "d": today(), "n": card, "s": discount,
            "c": CONDITION_SHORT.get(x.get("condition"), x.get("condition")), "fe": fe, "sl": x.get("seller")}


def deal_buttons(x):
    """Pulsanti sotto il messaggio: comprata (inserzione migliore) e silenzia la carta."""
    parts = x["alert_key"].split(":")
    bp_id, pid = parts[-2], parts[-1]
    return [("✅ Comprata", f"b:{bp_id}:{pid}"), ("🔕 Silenzia 7 gg", f"m:{bp_id}")]


def clean_pending(pending, seen_ids, nowt, max_hours):
    """Toglie dalle occasioni in attesa quelle vendute (versione ricontrollata
    in questo giro e inserzione sparita) e quelle troppo vecchie."""
    def keep(key, x):
        parts = key.split(":")
        bp_id, pid = parts[-2], parts[-1]
        if bp_id in seen_ids and pid not in seen_ids[bp_id]:
            return False
        return nowt - x.get("_t", nowt) <= max_hours * 3600
    for kind in ("cheap", "repeat"):
        pending[kind] = {k: x for k, x in pending.get(kind, {}).items() if keep(k, x)}
    for kind in ("held", "wishes", "scarce"):
        group = pending.setdefault(kind, {})
        for card in list(group):
            group[card] = {k: x for k, x in group[card].items() if keep(k, x)}
            if not group[card]:
                del group[card]


def plan_notifications(deals_by_card, pending, bot_state, notif, big_saving, nowt, routes=None):
    """Decide cosa mandare subito. Ritorna {carta: [occasioni]} da mandare ora;
    il resto va in pending:
      - occasioni già segnalate e ancora in vendita -> tabella una volta al giorno;
      - occasioni sotto cheap_below_eur (non 🔥) -> riepilogo carte economiche;
      - carte già avvisate da meno di card_cooldown_min minuti -> trattenute e
        mandate tutte insieme a fine attesa (le 🔥 partono comunque subito);
      - carte silenziate con 🔕 -> ignorate.
    routes (facoltativo, un Counter) conta dove è finita ogni occasione trovata,
    per il riepilogo nel log del giro."""
    routes = Counter() if routes is None else routes
    cheap_below = notif.get("cheap_below_eur", 1.5)
    cooldown = notif.get("card_cooldown_min", 180) * 60
    silenced = silenced_cards(bot_state)
    last_msg = bot_state.get("card_last_msg", {})
    plan = {}
    for card, deals in deals_by_card.items():
        if card.lower() in silenced:
            routes["silenziate"] += len(deals)
            continue
        in_cooldown = card in last_msg and nowt - last_msg[card] < cooldown
        for x in deals:
            x["card"], x["_t"] = card, int(nowt)
            key = x["alert_key"]
            pending.setdefault("repeat", {}).pop(key, None)
            if x.get("repeat"):
                pending["repeat"][key] = x
                routes["ancora"] += 1
            elif is_big(x, big_saving):
                plan.setdefault(card, []).append(x)
                routes["subito"] += 1
            elif x["price"] < cheap_below:
                old = pending["cheap"].get(key)
                if old is None or x["price"] < old["price"]:
                    pending["cheap"][key] = x
                routes["economiche"] += 1
            elif in_cooldown and not x.get("cheaper_than"):
                # i ribassi di un'inserzione già segnalata partono comunque subito
                pending["held"].setdefault(card, {}).setdefault(key, x)
                routes["trattenute"] += 1
            else:
                plan.setdefault(card, []).append(x)
                routes["subito"] += 1
    # carte con occasioni trattenute e attesa finita: si mandano insieme
    for card, held in list(pending["held"].items()):
        if card.lower() in silenced:
            continue
        # (🔥 e ribassi finiscono qui solo se un invio precedente non è riuscito:
        # partono subito anche durante l'attesa, come la prima volta)
        urgent = any(is_big(x, big_saving) or x.get("cheaper_than") for x in held.values())
        if card not in last_msg or nowt - last_msg[card] >= cooldown or card in plan or urgent:
            known = {x["alert_key"] for x in plan.get(card, [])}
            plan.setdefault(card, []).extend(x for k, x in held.items() if k not in known)
    return plan


def card_version(x):
    """Versione in breve per le tabelle: sigla del set e numero (es. TLM-038).
    Se il numero ha già la sigla resta com'è; senza sigla, il nome del set."""
    number, code = str(x.get("number") or ""), str(x.get("set_code") or "").upper()
    if "-" in number:
        return number
    return f"{code}-{number}" if code and number else code or x["expansion"]


def edition_label(x):
    return {"1st": "1ª ed.", "unl": "Unl."}.get(
        edition_key({"properties_hash": {"first_edition": x.get("first_edition")}}), "")


def reference_note(d):
    rc = d.get("ref_condition") or ""
    if rc.startswith("stimata"):
        return f"poche copie simili, valore {rc}"
    cond = f" {rc}" if rc else ""
    return (f"media{cond} delle ultime settimane" if d["ref_is_history"]
            else f"mediana{cond} su {d['n_listings']} inserzioni")


def deal_marks(d, big_saving=0):
    """[(simbolo, spiegazione)] delle particolarità di un'occasione."""
    marks = []
    if is_big(d, big_saving):
        marks.append(("🔥", f"Risparmi almeno {big_saving:g} €"))
    if d.get("new"):
        marks.append(("🆕", "Appena messa in vendita"))
    if d.get("usual_ref"):
        marks.append(("📈", "Prezzo salito di recente"))
    if d.get("cheaper_than"):
        marks.append(("⬇️", "Ribassata"))
    if d["discount"] >= SUSPICIOUS_DISCOUNT:
        marks.append(("⚠️", "Sconto sospetto, controlla"))
    return marks


def format_deals_rich(card_name, deals, popularity, big_saving=0, photo=False):
    """Avviso strutturato: una scheda se l'occasione è una sola, una tabella se
    sono di più. Con photo la foto piccola (foto.py, caricata con il messaggio)
    sta in cima; senza, l'immagine della carta sta in una parte da aprire."""
    esc = lambda v: html.escape(str(v))
    deals = sorted(deals, key=lambda d: (d["discount"] >= SUSPICIOUS_DISCOUNT, -d["discount"]))
    icon = "🔥" if any(is_big(d, big_saving) for d in deals) else "🃏"
    parts = [PHOTO_TAG] if photo else []
    parts.append(f"<h3>{icon} {esc(card_name)}</h3>")
    rank = "⭐ " + " · ".join(f"n° {r} in {fmt}" for fmt, r in popularity) if popularity else ""
    # "1-Day Ready" è un'etichetta di Cardtrader in coda al nome: qui occupa solo spazio
    seller = lambda d: f"{flag(d.get('country') or '')}\u00a0{esc(str(d['seller']).removesuffix(' 1-Day Ready'))}".strip()
    if len(deals) == 1:
        d = deals[0]
        if rank:
            parts.append(f"<p>{rank}</p>")
        rows = [("Prezzo", f"<b>{eur(d['price'])}</b> (−{d['discount']}%)"), ("Valore", eur(d["ref"])),
                ("Risparmi", eur(d["ref"] - d["price"]))]
        if d.get("usual_ref"):
            rows.append(("Prima valeva", f"circa {eur(d['usual_ref'])} 📈"))
        if d.get("cheaper_than"):
            rows.append(("Prima costava", f"{eur(d['cheaper_than'])} ⬇️"))
        rows += [("Set", esc(d["expansion"])),
                 ("Versione", " · ".join(esc(v) for v in (d.get("number"), d.get("rarity")) if v)),
                 ("Stato", " · ".join(v for v in (esc(d.get("condition") or "?"), edition_label(d)) if v)),
                 ("Venditore", seller(d))]
        parts.append("<table bordered striped>" + "".join(
            f"<tr><td align=\"left\">{name}</td><td align=\"left\">{value}</td></tr>"
            for name, value in rows if value) + "</table>")
        notes = [f"{s} {t}" for s, t in deal_marks(d) if s in "🆕⚠️"]
        if notes:
            parts.append(f"<p>{' · '.join(notes)}</p>")
        parts.append(f"<p><a href=\"{html.escape(d['url'], quote=True)}\">Apri su Cardtrader</a></p>")
        foot = f"Confronto: {esc(reference_note(d))}"
    else:
        parts.append(f"<p>{len(deals)} occasioni, la migliore a <b>{eur(deals[0]['price'])}</b> "
                     f"(−{deals[0]['discount']}%)</p>")
        if rank:
            parts.append(f"<p>{rank}</p>")
        body, legend = [], {}
        for d in deals:
            marks = deal_marks(d, big_saving)
            legend.update(marks)
            state = "\u00a0".join(v for v in (CONDITION_SHORT.get(d.get("condition"), "?"), edition_label(d)) if v)
            body.append(
                f"<tr><td align=\"left\"><a href=\"{html.escape(d['url'], quote=True)}\">{esc(card_version(d)).replace('-', chr(0x2011))}</a> "
                f"{state}{' ' + ''.join(s for s, _ in marks) if marks else ''}</td>"
                f"<td align=\"right\"><b>{eur(d['price'])}</b> −{d['discount']}%</td>"
                f"<td align=\"right\">{eur(d['ref'])}</td><td align=\"left\">{seller(d)}</td></tr>")
        parts.append("<table bordered striped compact><tr>" + "".join(
            f"<th align=\"{a}\">{t}</th>" for t, a in (("Versione", "left"), ("Prezzo", "right"),
                                                     ("Valore", "right"), ("Venditore", "left")))
                     + "</tr>" + "".join(body) + "</table>")
        foot = " · ".join(f"{s} {t}" for s, t in legend.items())
    if deals[0].get("image") and not photo:
        parts.append(f"<details><summary>Mostra la carta</summary>"
                     f"<img src=\"{html.escape(deals[0]['image'], quote=True)}\"/></details>")
    if foot:
        parts.append(f"<footer>{foot}</footer>")
    return "".join(parts).replace(" €", "\u00a0€")


TABLE_MAX_ROWS = 120      # limiti di Telegram: 500 blocchi (righe comprese) e 32768 caratteri
TABLE_MAX_CHARS = 30000


def format_cheap_table(cheap, heading="🪙 Carte economiche"):
    """Le occasioni sulle carte economiche come tabella vera di Telegram,
    dagli sconti più alti. Le copie della stessa versione nello stesso stato
    stanno in una riga sola, con tutti i prezzi. Poche colonne e strette, per
    leggerla anche dal telefono. Ritorna (html, chiavi entrate)."""
    groups = {}
    for key, x in sorted(cheap.items(), key=lambda kv: (kv[1]["price"], kv[0])):
        label = " ".join(filter(None, [card_version(x), CONDITION_SHORT.get(x.get("condition"), "?"), edition_label(x)]))
        groups.setdefault((x["card"], label, key.split(":")[0]), []).append((key, x))
    looks = Counter((card, label) for card, label, _ in groups)
    best = {}                                       # versioni diverse della stessa carta: righe vicine
    for (card, _, _), copies in groups.items():
        best[card] = max(best.get(card, 0), copies[0][1]["discount"])
    rows = sorted(groups.items(), key=lambda kv: (-best[kv[0][0]], kv[0][0], -kv[1][0][1]["discount"], kv[0]))
    title = f"{heading} · {len(cheap)} occasion{'e' if len(cheap) == 1 else 'i'}"
    head = ("<table bordered striped compact><tr><th align=\"left\">Carta</th><th align=\"left\">Versione</th>"
            "<th align=\"right\">Prezzo</th><th align=\"right\">Valore</th><th align=\"right\">Sconto</th></tr>")
    body, keys, size = [], [], len(head) + 200
    for (card, label, _), copies in rows:
        x = copies[0][1]                            # la più economica
        if looks[card, label] > 1 and x.get("rarity"):  # stesso numero, rarità diverse
            label += f" {x['rarity']}"
        name = html.escape(card) + (f" ({len(copies)} copie)" if len(copies) > 1 else "")
        prices = [f"<a href=\"{html.escape(c['url'], quote=True)}\">{eur(c['price'])}</a>" for _, c in copies[1:]]
        prices = " · ".join([f"<b>{eur(x['price'])}</b>", *prices])
        row = (f"<tr><td align=\"left\"><a href=\"{html.escape(x['url'], quote=True)}\">{name}</a></td>"
               f"<td align=\"left\">{html.escape(label).replace("-", chr(0x2011))}</td>"
               f"<td align=\"right\">{prices}</td><td align=\"right\">{eur(x['ref'])}</td>"
               f"<td align=\"right\">−{x['discount']}%</td></tr>")
        if len(body) >= TABLE_MAX_ROWS or size + len(row) > TABLE_MAX_CHARS:
            break
        body.append(row)
        keys.extend(k for k, _ in copies)
        size += len(row)
    rest = f"<p>…e altre {len(cheap) - len(keys)} nel prossimo messaggio</p>" if len(keys) < len(cheap) else ""
    return f"<p><b>{title}</b></p>{head}{''.join(body)}</table>{rest}".replace(" €", "\u00a0€"), keys


def format_cheap_digest(cheap, heading="🪙 Carte economiche"):
    """Un messaggio con le occasioni sulle carte economiche, una riga per carta.
    Ritorna (testo, chiavi delle occasioni entrate nel messaggio)."""
    by_card = {}
    for key, x in cheap.items():
        by_card.setdefault(x["card"], []).append((key, x))
    rows = sorted(by_card.items(), key=lambda kv: -max(x["discount"] for _, x in kv[1]))
    n_all = len(cheap)
    icon, name = heading.split(" ", 1)
    head = (f"{icon} <b>{name}</b> · {n_all} occasion{'e' if n_all == 1 else 'i'} "
            f"su {len(by_card)} cart{'a' if len(by_card) == 1 else 'e'}")
    lines, keys = [head], []
    for i, (card, xs) in enumerate(rows):
        xs.sort(key=lambda kx: -kx[1]["discount"])
        x = xs[0][1]
        more = f" (+{len(xs) - 1})" if len(xs) > 1 else ""
        line = (f"• <a href=\"{html.escape(x['url'], quote=True)}\">{html.escape(card)}</a> "
                f"{eur(x['price'])} invece di {eur(x['ref'])} (−{x['discount']}%) · "
                f"{html.escape(x['expansion'])} · {CONDITION_SHORT.get(x.get('condition'), '?')}{more}")
        if len("\n".join(lines + [line])) > 3850:
            lines.append(f"…e altre {len(rows) - i} carte nel prossimo messaggio")
            break
        lines.append(line)
        keys.extend(k for k, _ in xs)
    return "\n".join(lines), keys


def format_scarce_message(card_name, items, popularity=None):
    """Copie appena caricate di carte con poche o nessun'altra inserzione."""
    items = sorted(items, key=lambda x: x["price"])
    title = f"🆕 <b>{html.escape(card_name)}</b>"
    if popularity:
        title += "  ⭐ " + " · ".join(f"n° {rank} in {fmt}" for fmt, rank in popularity)
    others = items[0]["n_listings"] - 1
    lines = [title, "Appena caricata · " + ("nessun'altra copia in vendita" if others <= 0 else
             f"solo {others} altr{'a copia' if others == 1 else 'e copie'} in vendita") +
             ": nessun prezzo medio da confrontare"]
    for x in items[:MAX_LISTINGS_PER_MESSAGE]:
        edition = " · ".join(html.escape(v) for v in (x["expansion"], x["number"], x["rarity"]) if v)
        line = f"💰 <b>{eur(x['price'])}</b>"
        if x.get("known_ref"):
            diff = round((1 - x["price"] / x["known_ref"]) * 100)
            line += (f" · ultimo prezzo noto {eur(x['known_ref'])} "
                     + (f"(−{diff}%)" if diff > 0 else f"(+{-diff}%)" if diff < 0 else "(uguale)"))
        lines += ["", line, f"📦 {edition}",
                  f"{CONDITION_EMOJI.get(x['condition'], '✅')} {html.escape(details_line(x))}"]
        country = x.get("country") or ""
        lines.append(f"👤 {html.escape(str(x['seller']))} {flag(country)} {html.escape(country)}".rstrip())
        lines.append(f"🔗 <a href=\"{html.escape(x['url'], quote=True)}\">Apri su Cardtrader</a>")
    if len(items) > MAX_LISTINGS_PER_MESSAGE:
        lines += ["", f"…e altre {len(items) - MAX_LISTINGS_PER_MESSAGE} inserzioni"]
    return "\n".join(lines)


def format_wish_message(card_name, hits):
    hits = sorted(hits, key=lambda h: h["price"])
    lines = [f"🎯 <b>Desiderio: {html.escape(card_name)}</b>",
             f"In vendita a <b>{eur(hits[0]['price'])}</b> · il tuo obiettivo era {eur(hits[0]['target'])}"]
    for h in hits[:MAX_LISTINGS_PER_MESSAGE]:
        edition = " · ".join(html.escape(x) for x in (h["expansion"], h["number"], h["rarity"]) if x)
        lines += ["", f"💰 <b>{eur(h['price'])}</b>" + ("  🆕 appena messa in vendita" if h.get("new") else "")]
        if h["cheaper_than"]:
            lines.append(f"⬇️ Ribassata: prima era {eur(h['cheaper_than'])}")
        lines.append(f"📦 {edition}")
        lines.append(f"{CONDITION_EMOJI.get(h['condition'], '✅')} {html.escape(details_line(h))}")
        country = h.get("country") or ""
        lines.append(f"👤 {html.escape(str(h['seller']))} {flag(country)} {html.escape(country)}".rstrip())
        lines.append(f"🔗 <a href=\"{html.escape(h['url'], quote=True)}\">Apri su Cardtrader</a>")
    if len(hits) > MAX_LISTINGS_PER_MESSAGE:
        lines += ["", f"…e altre {len(hits) - MAX_LISTINGS_PER_MESSAGE} inserzioni"]
    lines += ["", "Per toglierla: /nonvoglio " + html.escape(card_name)]
    return "\n".join(lines)


def near_deals_section(near, cfg, settings):
    if not near:
        return []
    best = {}
    for n in near:  # una riga per carta/espansione: la migliore
        k = (n["name"], n["expansion"])
        if k not in best or n["discount"] > best[k]["discount"]:
            best[k] = n
    rows = sorted(best.values(), key=lambda n: -n["discount"])[:cfg.get("max_lines", 10)]
    lines = ["", f"👀 <b>Quasi occasioni</b> (sconto {settings['near_min']}–{settings['discount'] - 1}%, ancora in vendita)"]
    for n in rows:
        label = " · ".join(html.escape(x) for x in (n["name"], n["expansion"], n["rarity"], n["condition"]) if x)
        lines.append(f"• <a href=\"{html.escape(n['url'], quote=True)}\">{label}</a>: "
                     f"{eur(n['price'])} invece di {eur(n['ref'])} (−{n['discount']}%)")
    return lines


# Telegram rifiuta i messaggi oltre 4096 caratteri: il riepilogo resta sotto
# (contando anche i tag HTML, quindi con margine)
SUMMARY_MAX_CHARS = 4000


def build_daily_summary(index, history, sent_alerts, cfg, near=None, settings=None):
    """Come _summary_text, ma se il messaggio è troppo lungo per Telegram
    accorcia le liste (salite, discese, quasi occasioni) una riga alla volta.
    Prima un riepilogo troppo lungo veniva rifiutato e riprovato a vuoto a
    ogni giro fino a mezzanotte."""
    short_cfg = dict(cfg)
    short_cfg["max_lines"] = cfg.get("max_lines", 10)
    text = _summary_text(index, history, sent_alerts, short_cfg, near, settings)
    while len(text) > SUMMARY_MAX_CHARS and short_cfg["max_lines"] > 1:
        short_cfg["max_lines"] -= 1
        text = _summary_text(index, history, sent_alerts, short_cfg, near, settings)
    return text


def _summary_text(index, history, sent_alerts, cfg, near=None, settings=None):
    """Carte salite/scese di più rispetto a 7 giorni fa + occasioni del giorno."""
    d = today()
    moves = []
    labels = {}
    for exp in index["expansions"].values():
        for bp_id, bp in exp["blueprints"].items():
            labels[bp_id] = " · ".join(x for x in (bp["name"], exp["name"], bp.get("rarity")) if x)
    ed_label = {"1st": "1ª ed.", "unl": "Unlimited"}
    for key, series in history.items():
        parts = key.split(":")
        if len(parts) > 2:  # serie per condizione: nel riepilogo usiamo quella complessiva
            continue
        bp_id, edition = parts[0], (parts[1] if len(parts) > 1 else "")
        if bp_id not in labels or d not in series:
            continue
        cur = series[d] / 100
        old = value_days_ago(series, 7)
        if old is None or max(cur, old) < cfg["min_reference_eur"]:
            continue
        change = round((cur / old - 1) * 100)
        if abs(change) >= cfg["move_pct"]:
            label = labels[bp_id] + (f" · {ed_label[edition]}" if edition in ed_label else "")
            moves.append((change, label, old, cur))
    deals_today, others_today = alerts_of_day(sent_alerts, d)
    lines = [f"📊 <b>Riepilogo del {now().strftime('%d/%m')}</b>",
             f"Occasioni notificate oggi: {len(deals_today)} (dettagli con /oggi)"
             + (f" · desideri e copie nuove: {len(others_today)}" if others_today else "")]
    near_lines = near_deals_section(near or [], cfg, settings) if settings else []
    if not moves:
        has_week = any(value_days_ago(s, 7) is not None for s in history.values())
        if has_week:
            lines.append(f"Nessuna carta salita o scesa di più del {cfg['move_pct']}% in una settimana.")
        else:
            lines.append("Il confronto con la settimana scorsa partirà quando avrò 7 giorni di prezzi.")
        return "\n".join(lines + near_lines)
    ups = sorted([m for m in moves if m[0] > 0], key=lambda m: -m[0])[:cfg["max_lines"]]
    downs = sorted([m for m in moves if m[0] < 0], key=lambda m: m[0])[:cfg["max_lines"]]
    if ups:
        lines += ["", "📈 <b>In salita</b> (rispetto a 7 giorni fa)"]
        lines += [f"• {html.escape(l)}: {eur(o)} → {eur(c)} (+{ch}%)" for ch, l, o, c in ups]
    if downs:
        lines += ["", "📉 <b>In discesa</b>"]
        lines += [f"• {html.escape(l)}: {eur(o)} → {eur(c)} ({ch}%)" for ch, l, o, c in downs]
    return "\n".join(lines + near_lines)


def request_interval(scan_cfg):
    """Secondi tra l'inizio di due richieste: da requests_per_second se c'è,
    altrimenti dal vecchio request_interval_s."""
    rps = scan_cfg.get("requests_per_second")
    if rps:
        return 1.0 / max(min(float(rps), 9.5), 0.1)   # mai oltre il limite di 10/s
    return float(scan_cfg.get("request_interval_s", 1.05))


def scan_budget(scan_cfg, start_ts):
    """Secondi di controllo in questo giro. Con seconds_per_run "auto" il giro
    dura fino a poco dopo il prossimo quarto d'ora, quando cron-job.org ha già
    lanciato il giro dopo: quello parte appena questo finisce, senza tempi morti."""
    spr = scan_cfg.get("seconds_per_run", 660)
    if spr != "auto":
        return float(spr)
    every = scan_cfg.get("auto_every_min", 15) * 60
    after = scan_cfg.get("auto_end_after_boundary_s", 70)
    next_boundary = (int(start_ts) // every + 1) * every
    return float(min(max(next_boundary + after - start_ts, 240), every + after))


WRONG_PRICE_RATIO = 20


def wrong_price(in_version, in_expansion):
    """La stessa inserzione costa molto di più nella risposta per versione."""
    a, b = (((p or {}).get("price") or {}).get("cents") for p in (in_version, in_expansion))
    return (isinstance(a, (int, float)) and isinstance(b, (int, float))
            and b > 0 and a >= b * WRONG_PRICE_RATIO)


def merge_listings(per_version, per_expansion):
    """Unisce le due risposte di Cardtrader per la stessa versione. Le due
    hanno cache separate, aggiornate in momenti diversi: a volte una vede
    un'inserzione appena caricata che l'altra non ha ancora (Brain Control TLM
    di Oneuptcg, 01/01/2027: c'era solo nella risposta per espansione).
    - inserzioni della risposta per versione: sempre tenute, con il loro
      prezzo (i prezzi delle due risposte differiscono spesso, e non si sa
      quale sia quello attuale: meglio non inventare occasioni);
    - inserzioni solo nella risposta per espansione: tenute se più recenti
      (numero più alto) di tutte quelle della risposta per versione, cioè
      caricate dopo; quelle più vecchie sono di solito copie già vendute.
    - inserzioni che nella risposta per versione costano almeno WRONG_PRICE_RATIO
      volte quella per espansione: scartate. Dal 30/12/2026 succede con tutte
      le copie di un venditore (LITTLESPECTACLES, circa 100 volte): falsavano
      mediane e storico (Enemy Controller DR2 da 23 € a 1.971 €).
    Misura del 01/01 su 1698 versioni: 16 inserzioni nuove viste solo per
    espansione, 2 solo per versione."""
    if not per_expansion:
        return per_version
    V = {p.get("id"): p for p in per_version}
    E = {p.get("id"): p for p in per_expansion}
    ids_v = [i for i in V if isinstance(i, int)]
    mv = max(ids_v, default=0)
    out = [p for p in per_version if not wrong_price(p, E.get(p.get("id")))]
    for i, p in E.items():
        if i not in V and isinstance(i, int) and i > mv:
            out.append(p)
    return out


class ExpansionSnapshots:
    """Risposta per espansione: chiesta una volta per giro per ogni espansione,
    dalla prima versione che ne ha bisogno. Le altre versioni non la aspettano:
    se non è ancora pronta usano solo la propria risposta."""

    def __init__(self, client):
        self.client = client
        self.lock = threading.Lock()
        self.data = {}          # exp_id -> {bp_id: [inserzioni inglesi]} oppure None
        self.started = set()
        self.requests = self.errors = self.extra = 0

    def get(self, exp_id):
        with self.lock:
            if exp_id in self.data:
                return self.data[exp_id]
            if exp_id in self.started:
                return None
            self.started.add(exp_id)
        try:
            res = self.client.get_marketplace_products_by_expansion(int(exp_id), language="en")
        except Exception as e:
            print(f"  (risposta per espansione {exp_id} non disponibile: {e})")
            res = None
        with self.lock:
            self.requests += 1
            self.errors += res is None
            self.data[exp_id] = res
        return res


def fetch_in_order(client, queue, workers, out_of_time, snapshots=None):
    """Scarica le inserzioni delle versioni in coda e le restituisce nello
    stesso ordine: (exp_id, bp_id, inserzioni, errore). Con workers > 1 più
    richieste sono in corso insieme (il ritmo lo tiene il client). Smette di
    chiederne di nuove quando out_of_time() è vero. Con snapshots unisce anche
    la risposta per espansione (vedi merge_listings)."""
    def fetch(exp_id, bp_id):
        products = client.get_marketplace_products(int(bp_id), language="en")
        if snapshots is not None:
            snap = snapshots.get(exp_id)
            if snap:
                merged = merge_listings(products, snap.get(int(bp_id), []))
                if len(merged) > len(products):
                    with snapshots.lock:
                        snapshots.extra += len(merged) - len(products)
                products = merged
        return products
    if workers <= 1:
        for exp_id, bp_id in queue:
            if out_of_time():
                return
            try:
                yield exp_id, bp_id, fetch(exp_id, bp_id), None
            except Exception as e:
                yield exp_id, bp_id, None, e
        return
    from collections import deque
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(max_workers=workers)
    pending_f = deque()
    it = iter(queue)
    try:
        while True:
            while len(pending_f) < workers * 2 and not out_of_time():
                nxt = next(it, None)
                if nxt is None:
                    break
                pending_f.append((nxt[0], nxt[1], pool.submit(fetch, nxt[0], nxt[1])))
            if not pending_f:
                return
            exp_id, bp_id, fut = pending_f.popleft()
            try:
                yield exp_id, bp_id, fut.result(), None
            except Exception as e:
                yield exp_id, bp_id, None, e
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def group_by_card(queue, expansions, n_this_run):
    """Tra le versioni che entrano in questo giro mette vicine quelle della
    stessa carta (nell'ordine della più urgente), così le occasioni di una carta
    partono insieme in un solo messaggio. Il resto della coda resta com'è."""
    head, tail = queue[:n_this_run], queue[n_this_run:]
    groups = {}
    for exp_id, bp_id in head:
        groups.setdefault(expansions[exp_id]["blueprints"][bp_id]["name"], []).append((exp_id, bp_id))
    return [x for g in groups.values() for x in g] + tail


def scan_queue(index, scan_state, popularity, wishlist, cfg, low_value_eur=0.0):
    """Ordine in cui controllare le versioni in questo giro.

    Se il giro non fa in tempo a controllare tutte le versioni si parte da
    quelle "più in
    ritardo", pesando il ritardo per importanza:
      - lista desideri e carte più giocate contano di più;
      - le versioni dove compaiono spesso inserzioni nuove contano di più;
      - contano meno quelle che l'ultima volta non avevano inserzioni e
        quelle che valgono così poco da non poter dare un'occasione
        (sotto low_value_eur), tranne la lista desideri.
    Le versioni mai controllate vanno per prime."""
    nowt = time.time()
    weights = cfg.get("weights", {})
    w_wish, w_top, w_mid, w_rest = (weights.get("wishlist", 4), weights.get("top50", 3),
                                    weights.get("top150", 2), weights.get("other", 1))
    w_empty = weights.get("no_listings_factor", 0.25)
    w_low = weights.get("low_value_factor", 0.15)
    w_act_max = weights.get("activity_max_bonus", 2.0)
    vals, acts = scan_state.get("val", {}), scan_state.get("act", {})
    items = []
    for exp_id, exp in index["expansions"].items():
        for bp_id, bp in exp["blueprints"].items():
            last = scan_state["last"].get(bp_id)
            if last is None:
                items.append((float("inf"), exp_id, bp_id))
                continue
            name = bp["name"]
            rank = best_rank(popularity, name)
            wished = name.lower() in wishlist
            w = (w_wish if wished else w_top if rank <= 50
                 else w_mid if rank <= 150 else w_rest)
            if scan_state["count"].get(bp_id, 1) == 0:
                w *= w_empty
            elif not wished and bp_id in vals and vals[bp_id] < low_value_eur:
                w *= w_low
            # inserzioni nuove all'ora (media mobile): fino a +200% di priorità
            w *= 1 + min(acts.get(bp_id, 0.0) * 4, w_act_max)
            items.append(((nowt - last) * w, exp_id, bp_id))
    items.sort(key=lambda x: -x[0])
    return [(e, b) for _, e, b in items]


def update_scan_state(scan_state, bp_id, products, nowt):
    """Dopo aver controllato una versione: numero di inserzioni, valore
    indicativo (75° percentile dei prezzi, o il massimo se sono poche),
    inserzioni nuove all'ora (dagli id più alti di quelli già visti)."""
    prev_last = scan_state["last"].get(bp_id)
    # solo prezzi in euro validi: un prezzo mancante (None) faceva fallire il giro
    prices = sorted(c / 100 for c in ((p.get("price") or {}).get("cents") for p in products
                                      if (p.get("price") or {}).get("currency", "EUR") == "EUR")
                    if isinstance(c, (int, float)) and not isinstance(c, bool) and c > 0)
    ids = [p.get("id") for p in products if isinstance(p.get("id"), int)]
    st_val, st_max, st_act = (scan_state.setdefault("val", {}), scan_state.setdefault("maxid", {}),
                              scan_state.setdefault("act", {}))
    if prices:
        st_val[bp_id] = round(prices[-1] if len(prices) < 4 else prices[int(len(prices) * 0.75)], 2)
    else:
        st_val.pop(bp_id, None)
    if ids:
        prev_max = st_max.get(bp_id)
        if prev_max is not None and prev_last:
            new = sum(1 for i in ids if i > prev_max)
            hours = max((nowt - prev_last) / 3600, 0.05)
            st_act[bp_id] = round(0.7 * st_act.get(bp_id, 0.0) + 0.3 * new / hours, 3)
        st_max[bp_id] = max(ids + ([prev_max] if prev_max else []))
    scan_state["last"][bp_id] = int(nowt)
    scan_state["count"][bp_id] = len(products)


def load_popularity():
    """{nome carta: [(formato, posizione), ...]} per le carte nelle prime top_n
    posizioni di ogni formato di Format Library."""
    stats = load_json(STATS_FILE, {})
    formats = stats.get("formats")
    if formats is None and "ranking" in stats:  # vecchio file con un solo formato
        formats = {stats.get("format", "Edison"): {"ranking": stats["ranking"], "top_n": 200}}
    pop = {}
    for fmt, st in (formats or {}).items():
        for i, r in enumerate(st.get("ranking", [])[:st.get("top_n", 200)], 1):
            pop.setdefault(r["name"], []).append((fmt, i))
    return pop


def best_rank(popularity, card):
    return min((rank for _, rank in popularity.get(card, [])), default=9999)


# ---------------------------------------------------------------------------
# Salute del bot
# ---------------------------------------------------------------------------

def health_messages(bot_state, cfg):
    """Avvisi da mandare all'inizio del giro: bot rimasto fermo, token in scadenza."""
    msgs = []
    last = bot_state.get("last_run_at")
    if last:
        last_dt = datetime.fromisoformat(last)
        gap = (now() - last_dt).total_seconds() / 60
        if gap > cfg.get("max_gap_minutes", 60):
            hours = f"{int(gap // 60)} h {int(gap % 60)} min" if gap >= 60 else f"{int(gap)} min"
            msgs.append(f"⚠️ <b>Il bot è rimasto fermo per {hours}</b>, dalle "
                        f"{last_dt.astimezone(TZ).strftime('%H:%M del %d/%m')} a ora. "
                        "Se succede spesso, controlla il job su cron-job.org.")
    exp = bot_state.get("cron_token_expires")
    if exp and bot_state.get("last_token_warning") != today():
        days = (datetime.fromisoformat(exp).date() - now().date()).days
        if days <= cfg.get("token_warning_days", 7):
            when = "è scaduto" if days < 0 else ("scade oggi" if days == 0 else f"scade tra {days} giorni")
            msgs.append(f"🔑 <b>Il token GitHub di cron-job.org {when}</b> ({exp}). Creane uno nuovo su "
                        "github.com/settings/personal-access-tokens, mettilo come password su cron-job.org, "
                        "poi scrivimi /scadenza con la nuova data.")
            bot_state["_token_warning_pending"] = True
    return msgs


class Notifier:
    """Manda le notifiche man mano che il giro trova le occasioni."""

    def __init__(self, tg, config, bot_state, sent_alerts, pending, popularity, dry_run):
        self.tg, self.config, self.bot_state = tg, config, bot_state
        self.sent_alerts, self.pending, self.popularity, self.dry_run = sent_alerts, pending, popularity, dry_run
        self.notif = config.get("notifications", {})
        self.max_msgs = self.notif.get("max_messages_per_run", 30)
        self.big_saving = config["deal_criteria"].get("big_saving_eur", 0)
        self.msgs = self.total = self.found = self.fails = 0
        self.routes = Counter()   # dove sono finite le occasioni trovate (solo per il log)
        self.limit_said = False

    def _room(self):
        if self.msgs < self.max_msgs:
            return True
        if not self.limit_said:
            print(f"  Limite di {self.max_msgs} messaggi raggiunto: il resto al prossimo giro.")
            self.limit_said = True
        return False

    def _send(self, text, image_url=None, buttons=None, rich=None):
        # prima il formato strutturato con la foto in cima, poi senza foto; se
        # Telegram lo rifiuta, lo stesso avviso come testo. rich(con_foto) -> html
        ok = False
        if rich:
            photo = None if self.dry_run else card_strip(image_url)
            kind = "con foto"
            ok = bool(photo) and self.tg.send_rich(rich(True), buttons, photo)
            if not ok:
                kind = "strutturati"
                ok = self.tg.send_rich(rich(False), buttons)
            kind = kind if ok else "testo"
            formats = self.pending.setdefault("last_formats", {})
            formats[kind] = int(time.time())
        ok = ok or self.tg.send(text, image_url=image_url, buttons=buttons)
        self.fails = 0 if ok else self.fails + 1
        if ok:
            self.msgs += 1
            if not self.dry_run:
                time.sleep(1)  # Telegram: al massimo ~1 messaggio al secondo nella stessa chat
        return ok

    def flush(self, deals_by_card, wishes, scarce):
        self.found += sum(len(v) for v in deals_by_card.values())
        if self.bot_state["paused"]:
            return
        sa, popularity = self.sent_alerts, self.popularity
        self.fails = 0
        # Desideri e copie nuove rimasti fuori da un invio precedente (limite di
        # messaggi o Telegram che rifiuta) si uniscono a quelli appena trovati
        wishes, scarce = self._with_pending("wishes", wishes), self._with_pending("scarce", scarce)
        # Prima la lista desideri
        for card, hits in sorted(wishes.items()):
            best = sorted(hits, key=lambda h: h["price"])[0]
            if not self._can_send() or not self._send(format_wish_message(card, hits), best.get("image"),
                                                      deal_buttons(best)):
                self._keep("wishes", card, hits)
                continue
            for h in hits:
                sa[h["alert_key"]] = alert_record(h, card, 0)
            print(f"  -> Desiderio notificato: {card} ({len(hits)})")
        # Poi le copie appena caricate di carte con poche/nessun'altra inserzione
        silenced = silenced_cards(self.bot_state)
        for card, items in sorted(scarce.items(), key=lambda kv: best_rank(popularity, kv[0])):
            items = [x for x in items if "w" + x["alert_key"][1:] not in sa]
            if card.lower() in silenced or not items:
                continue
            best = min(items, key=lambda x: x["price"])
            if not self._can_send() or not self._send(format_scarce_message(card, items, popularity.get(card)),
                                                      best.get("image"), deal_buttons(best)):
                self._keep("scarce", card, items)
                continue
            for x in items:
                sa[x["alert_key"]] = alert_record(x, card, 0)
            self.total += len(items)
            print(f"  -> Nuovo caricamento (poche inserzioni): {card} ({len(items)})")
        # Infine le occasioni: subito, nel riepilogo economiche o trattenute
        big_saving = self.big_saving
        plan = plan_notifications(deals_by_card, self.pending, self.bot_state, self.notif, big_saving, time.time(),
                                  self.routes)

        def priority(kv):
            # prima le occasioni 🔥 (risparmio più alto), poi gli sconti "credibili"
            # più alti, in fondo quelli sospetti
            big = max((x["ref"] - x["price"] for x in kv[1] if is_big(x, big_saving)), default=None)
            if big is not None:
                return (0, -big, best_rank(popularity, kv[0]))
            best = max((x["discount"] for x in kv[1] if x["discount"] < SUSPICIOUS_DISCOUNT), default=None)
            if best is None:
                return (2, 0, best_rank(popularity, kv[0]))
            return (1, -best, best_rank(popularity, kv[0]))
        for card, deals in sorted(plan.items(), key=priority):
            if not self._can_send():
                self._keep("held", card, deals)
                continue
            # più di MAX_LISTINGS_PER_MESSAGE occasioni: più messaggi di fila, così
            # nessuna aspetta la fine dell'attesa per carta
            ordered = sorted(deals, key=lambda x: (x["discount"] >= SUSPICIOUS_DISCOUNT, -x["discount"]))
            self.pending["held"].pop(card, None)
            while ordered:
                shown = ordered[:MAX_LISTINGS_PER_MESSAGE]
                if not self._can_send() or not self._send(
                        format_message(card, shown, popularity.get(card), big_saving),
                        shown[0].get("image"), deal_buttons(shown[0]),
                        rich=lambda photo, shown=shown: format_deals_rich(
                            card, shown, popularity.get(card), big_saving, photo)):
                    print("  Messaggio non partito: verrà ritentato più avanti.")
                    self._keep("held", card, ordered)
                    break
                ordered = ordered[MAX_LISTINGS_PER_MESSAGE:]
                for x in shown:
                    sa[x["alert_key"]] = alert_record(x, card, x["discount"])
                self.bot_state.setdefault("card_last_msg", {})[card] = int(time.time())
                self.total += len(shown)
                print(f"  -> Notificata: {card} ({len(shown)})")

    def _can_send(self):
        """C'è ancora posto nel giro e Telegram non sta rifiutando tutto. Un
        rifiuto isolato non ferma gli altri messaggi; dopo MAX_SEND_FAILS di
        fila si smette e si riprova al prossimo invio."""
        return self.fails < MAX_SEND_FAILS and self._room()

    def _keep(self, kind, card, items):
        """Mette in attesa quello che non è partito (limite di messaggi del
        giro o Telegram che rifiuta) invece di perderlo. Vendute e troppo
        vecchie le toglie clean_pending come le altre attese."""
        group = self.pending.setdefault(kind, {}).setdefault(card, {})
        for x in items:
            x.setdefault("_t", int(time.time()))
            group.setdefault(x["alert_key"], x)

    def _with_pending(self, kind, found):
        """{carta: [inserzioni]} unendo quelle in attesa a quelle nuove (se la
        stessa inserzione c'è in entrambe vale la più recente)."""
        merged = {card: dict(items) for card, items in self.pending.get(kind, {}).items()}
        self.pending[kind] = {}
        for card, items in found.items():
            merged.setdefault(card, {}).update((x["alert_key"], x) for x in items)
        return {card: list(items.values()) for card, items in merged.items() if items}

    def digest(self):
        """Riepilogo delle carte economiche, al massimo ogni cheap_digest_every_min,
        e una volta al giorno (dalle repeat_hour) quello delle occasioni già
        segnalate più di repeat_after_days giorni fa e ancora in vendita."""
        pending, notif = self.pending, self.notif
        # carte silenziate con 🔕 dopo che le loro occasioni erano già in attesa:
        # non devono arrivare nemmeno nei riepiloghi
        silenced = silenced_cards(self.bot_state)
        for kind in ("cheap", "repeat"):
            pending[kind] = {k: x for k, x in pending.get(kind, {}).items()
                             if str(x.get("card", "")).lower() not in silenced}
        every = notif.get("cheap_digest_every_min", 120) * 60
        if time.time() - (pending.get("last_digest") or 0) >= every and self._tables("cheap", "🪙 Carte economiche"):
            pending["last_digest"] = int(time.time())
        if now().hour >= notif.get("repeat_hour", 9) and pending.get("last_repeat") != today():
            heading = f"🔁 Ancora in vendita dopo {notif.get('repeat_after_days', 7)} giorni"
            if self._tables("repeat", heading):
                pending["last_repeat"] = today()

    def _tables(self, kind, heading):
        """Manda in tabella le occasioni in attesa di quel tipo. Se non ci stanno
        in un messaggio se ne mandano fino a 3; il resto aspetta il prossimo
        riepilogo. True se ne è partito almeno uno."""
        pending, sent_any = self.pending, False
        for _ in range(3):
            # stesso limite di messaggi per giro delle altre notifiche
            if not pending[kind] or not self._room():
                break
            table, keys = format_cheap_table(pending[kind], heading)
            pending["last_digest_format"] = "tabella"
            if not self.tg.send_rich(table):
                # tabella rifiutata da Telegram: lo stesso riepilogo come testo
                text, keys = format_cheap_digest(pending[kind], heading)
                pending["last_digest_format"] = "testo"
                if not self.tg.send(text):
                    break
            self.msgs += 1
            sent_any = True
            for key in keys:
                x = pending[kind].pop(key)
                self.sent_alerts[key] = alert_record(x, x["card"], x["discount"])
            self.total += len(keys)
            print(f"  -> {heading}: {len(keys)} occasioni")
            if not self.dry_run:
                time.sleep(1)
        return sent_any


ROUTE_LABELS = (
    ("subito", "da mandare subito"),
    ("economiche", "nel riepilogo carte economiche"),
    ("ancora", "già segnalate da più di {days} giorni, nella tabella del mattino"),
    ("trattenute", "trattenute per l'attesa sulla carta"),
    ("silenziate", "di carte silenziate"),
)


def routes_note(routes, days=7):
    """" · di cui: 3 da mandare subito, 160 già segnalate ..." per il log del
    giro. Prima il log diceva "mandate subito" anche quando nessuna partiva,
    perché quasi tutte erano già segnalate e aspettavano la tabella del mattino."""
    parts = [f"{routes[k]} {label.format(days=days)}" for k, label in ROUTE_LABELS if routes.get(k)]
    return f" · di cui: {', '.join(parts)}" if parts else ""


def build_settings(config, bot_state):
    """Le regole delle occasioni, lette da config.json e dai comandi Telegram."""
    notif, ph = config.get("notifications", {}), config.get("price_history", {})
    return {
        "discount": effective_discount(config, bot_state),
        "min_saving": config["deal_criteria"].get("min_saving_eur", 0),
        "ct_zero_only": config.get("ct_zero_only", True),
        "min_listings": config.get("min_listings_for_average", 3),
        "countries": set(config.get("allowed_seller_countries", [])),
        # Paesi dei venditori da SEGNALARE (il riferimento usa comunque tutti i Paesi sopra)
        "deal_countries": set(config.get("deal_seller_countries", [])),
        "old_expansion_codes": {c.strip().lower() for c in config.get("old_expansion_codes", [])},
        "old_sets_until": config.get("old_sets_until", "2012-11-03"),
        "allowed_rarities": {r.strip().lower() for r in config.get("allowed_rarities", [])},
        "trim_pct": config.get("trim_pct", 0.1),
        "min_condition_rank": condition_rank(config.get("min_condition", "Moderately Played")),
        "min_history_days": ph.get("min_days_for_reference", 7),
        "renotify_pct": notif.get("renotify_if_cheaper_pct", 10),
        "repeat_days": notif.get("repeat_after_days", 7),
        "repeat_cheap": notif.get("repeat_cheap", False),
        "rising_enabled": config.get("rising_prices", {}).get("enabled", True),
        "cheap_below": notif.get("cheap_below_eur", 1.5),
        "scarce_enabled": config.get("new_uploads", {}).get("few_listings", True),
        "scarce_min_price": config.get("new_uploads", {}).get("min_price_eur", 0),
        "near_min": config.get("daily_summary", {}).get("near_deal_min_pct", 20),
        "fallback_factors": config.get("condition_fallback_factors", {}),
        "ref_only_factors": config.get("reference_only_condition_factors", {}),
    }


def main():
    dry_run = "--dry-run" in sys.argv
    ct_token = os.environ.get("CARDTRADER_TOKEN")
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID")
    required = [("CARDTRADER_TOKEN", ct_token)]
    if not dry_run:
        required += [("TELEGRAM_BOT_TOKEN", tg_token), ("TELEGRAM_CHAT_ID", tg_chat)]
    missing_env = [n for n, v in required if not v]
    if missing_env:
        sys.exit(f"Errore: variabili d'ambiente mancanti: {', '.join(missing_env)}")

    config = load_json(CONFIG_FILE, None)
    if config is None:
        sys.exit("config.json non trovato!")
    index = load_json(INDEX_FILE, None)
    if not isinstance(index, dict) or index.get("version") != INDEX_VERSION:
        sys.exit("cards_index.json mancante o nel formato vecchio: esegui build_card_index.py")

    bot_state = load_bot_state()
    sent_alerts = load_sent_alerts()
    wishlist = load_wishlist()
    scan_state = load_json(SCAN_STATE_FILE, {})
    scan_state.setdefault("last", {})
    scan_state.setdefault("count", {})
    scan_cfg = config.get("scan", {})
    pending = load_json(PENDING_FILE, {})
    pending.setdefault("cheap", {})
    pending.setdefault("held", {})
    seen_ids = {}  # versione controllata in questo giro -> id delle inserzioni attuali
    history = load_json(HISTORY_FILE, {})
    tg = Telegram(tg_token, tg_chat, dry_run)
    notif = config.get("notifications", {})
    ph = config.get("price_history", {})

    settings = build_settings(config, bot_state)

    for msg in health_messages(bot_state, config.get("health", {})):
        if tg.send(msg) and bot_state.pop("_token_warning_pending", False):
            bot_state["last_token_warning"] = today()
    bot_state.pop("_token_warning_pending", None)

    popularity = load_popularity()

    # Carte aggiunte con /aggiungi ma non trovate su Cardtrader
    missing = [m for m in index.get("missing", []) if m not in bot_state.get("reported_missing", [])]
    if missing and not bot_state["paused"]:
        if tg.send("⚠️ Non trovo su Cardtrader queste carte (controlla il nome inglese esatto):\n"
                   + "\n".join(f"• {html.escape(m)}" for m in missing)):
            bot_state.setdefault("reported_missing", []).extend(missing)

    interval = request_interval(scan_cfg)
    workers = max(1, int(scan_cfg.get("parallel_requests", 1)))
    client = CardTraderClient(ct_token, request_delay=interval, parallel=workers)
    expansions = index["expansions"]
    n_bp = sum(len(e["blueprints"]) for e in expansions.values())
    start = time.time()
    budget = scan_budget(scan_cfg, start)
    # Sotto questo valore un'inserzione non può essere un'occasione: servirebbe
    # uno sconto di almeno min_saving € che sia anche ≥ sconto minimo (con margine)
    low_value = 0.8 * settings["min_saving"] / max(settings["discount"] / 100, 0.01)
    queue = scan_queue(index, scan_state, popularity, wishlist, scan_cfg, low_value)
    n_est = int(budget / max(interval, 0.01))
    queue = group_by_card(queue, expansions, n_est)
    print(f"[{now().strftime('%Y-%m-%d %H:%M:%S')}] Controllo carta per carta: {n_bp} versioni in elenco, "
          f"circa {min(n_est, n_bp)} in questo giro ({round(budget)} s, {1 / interval:.1f} richieste/s, "
          f"{workers} in parallelo)"
          f" · sconto minimo {settings['discount']}% · solo CT Zero: {settings['ct_zero_only']}"
          f"{' · IN PAUSA' if bot_state['paused'] else ''}")

    stats = {"listings": 0, "ct_zero": 0, "near": [], "wishes": {}, "scarce": {}}
    notifier = Notifier(tg, config, bot_state, sent_alerts, pending, popularity, dry_run)
    purchases = load_json(PURCHASES_FILE, [])
    poll_every = notif.get("telegram_poll_seconds", 30)
    last_poll = time.time()
    checked = 0
    def save_all(success):
        """Salva gli stati. Anche se il giro si interrompe a metà: i messaggi
        già mandati restano segnati e non arrivano doppi al giro dopo."""
        prune_history(history, ph.get("keep_days", 60))
        save_json(HISTORY_FILE, history, compact=True)
        save_json(SENT_ALERTS_FILE, prune_sent_alerts(sent_alerts, notif.get("forget_after_days", 60)), indent=0)
        # attese per carta già finite: non servono più
        bot_state["card_last_msg"] = {c: t for c, t in bot_state.get("card_last_msg", {}).items()
                                      if time.time() - t < 2 * 86400}
        if success:
            bot_state["last_run_at"] = now().isoformat(timespec="seconds")
            bot_state["failures_in_a_row"] = 0
        save_json(BOT_STATE_FILE, bot_state)
        save_json(SCAN_STATE_FILE, scan_state, compact=True)
        save_json(PENDING_FILE, pending, compact=True)
        save_json(WISHLIST_FILE, wishlist)
        save_json(PURCHASES_FILE, purchases)

    def stop_on_sigterm(signum, frame):
        raise SystemExit(f"Giro interrotto (segnale {signum})")
    signal.signal(signal.SIGTERM, stop_on_sigterm)
    try:
        buf, buf_card = {}, None
        errors_in_a_row = 0

        def flush_buf():
            if buf or stats["wishes"] or stats["scarce"]:
                notifier.flush(dict(buf), stats["wishes"], stats["scarce"])
                buf.clear()
                stats["wishes"], stats["scarce"] = {}, {}

        pos = -1
        snapshots = ExpansionSnapshots(client) if scan_cfg.get("expansion_snapshots", True) else None
        stream = fetch_in_order(client, queue, workers, lambda: time.time() - start > budget, snapshots)
        for exp_id, bp_id, products, err in stream:
            pos += 1
            exp = expansions[exp_id]
            card_name = exp["blueprints"][bp_id]["name"]
            if card_name != buf_card:
                flush_buf()
                buf_card = card_name
            if err is not None:
                e = err
                print(f"  ! Errore inserzioni {exp['blueprints'][bp_id]['name']} ({exp['name']}): {e}")
                errors_in_a_row += 1
                if errors_in_a_row >= 15:
                    # token scaduto o Cardtrader giù: meglio fallire (arriva l'avviso
                    # su Telegram) che girare a vuoto risultando "riuscito"
                    raise SystemExit(f"Cardtrader non risponde: {errors_in_a_row} errori di fila ({e})")
                continue
            errors_in_a_row = 0
            checked += 1
            prev_max = scan_state.get("maxid", {}).get(bp_id)
            # "nuova" = id più alto di quelli visti all'ultimo controllo; se la
            # versione era già stata controllata senza inserzioni, ogni copia è nuova
            new_after = prev_max if prev_max is not None else (0 if bp_id in scan_state["last"] else None)
            seen_ids[bp_id] = {str(p.get("id")) for p in products}
            update_scan_state(scan_state, bp_id, products, time.time())
            one = dict(exp, blueprints={bp_id: exp["blueprints"][bp_id]})
            found = check_expansion(one, {int(bp_id): products}, settings, sent_alerts, history, stats, wishlist,
                                    new_after)
            for card, deals in found.items():
                for x in deals:
                    # 🆕 = comparsa dopo l'ultimo controllo di questa versione
                    pid = x["alert_key"].rsplit(":", 1)[-1]
                    x["new"] = new_after is not None and pid.isdigit() and int(pid) > new_after
            for card, hits in stats["wishes"].items():
                for x in hits:
                    pid = x["alert_key"].rsplit(":", 1)[-1]
                    x.setdefault("new", new_after is not None and pid.isdigit() and int(pid) > new_after)
            # Si manda appena finite le versioni di questa carta (in coda sono una
            # dopo l'altra): un messaggio per carta, senza aspettare la fine del giro
            for card, deals in found.items():
                buf.setdefault(card, []).extend(deals)
            # ultima versione di questa carta in coda: si manda subito
            nxt = queue[pos + 1] if pos + 1 < len(queue) else None
            if nxt is None or expansions[nxt[0]]["blueprints"][nxt[1]]["name"] != card_name:
                flush_buf()
            # Comandi e pulsanti Telegram anche durante il giro, non solo all'inizio
            if not dry_run and time.time() - last_poll >= poll_every:
                last_poll = time.time()
                if process_commands(tg, config, bot_state, sent_alerts, wishlist, purchases):
                    save_json(CONFIG_FILE, config)
        flush_buf()
        never = sum(1 for e in expansions.values() for b in e["blueprints"] if b not in scan_state["last"])
        # le versioni tolte dalla lista carte non contano più (e si tolgono dallo stato)
        in_index = {b for e in expansions.values() for b in e["blueprints"]}
        for k in ("last", "count", "maxid", "val", "act"):
            if isinstance(scan_state.get(k), dict):
                scan_state[k] = {b: v for b, v in scan_state[k].items() if b in in_index}
        ages = [time.time() - t for t in scan_state["last"].values()]
        print(f"Versioni controllate in questo giro: {checked}/{n_bp} · mai controllate: {never} · "
              f"ultimo controllo più vecchio: {int(max(ages) / 60) if ages else 0} min fa")
        cs = getattr(client, "stats", None)
        if cs and cs.get("requests"):
            lat = sorted(cs["latency"])
            print(f"Richieste a Cardtrader: {cs['requests']} in {round(time.time() - start)} s "
                  f"({cs['requests'] / max(time.time() - start, 1):.2f}/s) · rifiutate per troppe richieste (429): "
                  f"{cs['rate_limited']} · errori del server: {cs['server_errors']} · "
                  f"risposta media {statistics.mean(lat):.2f} s, lenta (95%) {lat[int(len(lat) * 0.95)]:.2f} s")
        if snapshots is not None and snapshots.requests:
            print(f"Risposte per espansione: {snapshots.requests} (non disponibili: {snapshots.errors}) · "
                  f"inserzioni in più trovate solo lì: {snapshots.extra}")

        clean_pending(pending, seen_ids, time.time(), notif.get("pending_max_hours", 24))
        print(f"Inserzioni idonee: {stats['listings']}, di cui CT Zero: {stats['ct_zero']}")
        if settings["ct_zero_only"] and stats["listings"] and not stats["ct_zero"]:
            print("ATTENZIONE: nessuna inserzione riconosciuta come CT Zero: controlla is_ct_zero() "
                  "con i campi stampati sopra.")

        print(f"Occasioni trovate in questo giro: {notifier.found}{routes_note(notifier.routes, notif.get("repeat_after_days", 7))}")
        if bot_state["paused"]:
            print("Bot in pausa: nessuna notifica inviata.")
        else:
            # occasioni trattenute la cui attesa è finita durante il giro
            notifier.flush({}, {}, {})
            notifier.digest()

            summary_cfg = config.get("daily_summary", {})
            if (summary_cfg and bot_state.get("last_summary_date") != today()
                    and now().hour >= summary_cfg.get("hour", 20)):
                if tg.send(build_daily_summary(index, history, sent_alerts, summary_cfg, stats["near"], settings)):
                    bot_state["last_summary_date"] = today()
                    print("  -> Inviato il riepilogo giornaliero")

    except BaseException:
        if "stream" in locals():
            stream.close()   # niente altre richieste in parallelo dopo l'interruzione
        if not dry_run:
            print("Giro interrotto: salvo comunque gli stati.")
            save_all(False)
        raise
    if not dry_run:
        save_all(True)
    print(f"Scansione completata in {round(time.time() - start)}s. "
          f"Messaggi: {notifier.msgs}, occasioni notificate: {notifier.total}.")


if __name__ == "__main__":
    main()
