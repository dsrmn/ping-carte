"""
Verifica quotidiana: il bot sta perdendo occasioni?

    python verifica.py foto                      (workflow "Verifica quotidiana")
        Fotografa il mercato: una richiesta per espansione, più una per ogni
        versione con un'occasione non ancora segnalata, per avere lo stesso
        prezzo che vede il bot. Scrive verifica.json.gz. Non manda messaggi e
        non tocca gli stati del bot. Si ferma al primo 429.
    python verifica.py rapporto DATI [STATO]     (senza rete)
        DATI = cartella del ramo "verifica-dati"; STATO = stati più recenti del
        bot (ramo "stato"), per non contare ciò che ha segnalato nel frattempo.
"""
import copy
import gzip
import json
import os
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from cardtrader_api import CardTraderClient
from monitor import (SUSPICIOUS_DISCOUNT, build_settings, check_expansion, find_prop, is_ct_zero, repeat_reason,
                     merge_listings)
from state import TZ, load_json, now, silenced_cards

RATE, MAX_SECONDS, MAX_VERSIONS = 2.5, 8 * 60, 400   # il monitor usa già 6 delle 10 richieste/s
FILE = "verifica.json.gz"


def pack(p):
    pr, u, ph = p.get("price") or {}, p.get("user") or {}, p.get("properties_hash") or {}
    return [p.get("id"), pr.get("cents"), pr.get("currency"), ph.get("condition"),
            find_prop(p, "first_edition", "1st"), u.get("country_code"), is_ct_zero(p), u.get("username"),
            bool(p.get("graded")), bool(p.get("on_vacation") or u.get("on_vacation")), find_prop(p, "rarity")]


def unpack(r):
    pid, cents, cur, cond, first, country, hub, seller, graded, vacation, rarity = r
    props = {"condition": cond}
    if first is not None:
        props["first_edition"] = first
    if rarity is not None:
        props["yugioh_rarity"] = rarity
    return {"id": pid, "price": {"cents": cents, "currency": cur}, "properties_hash": props,
            "user": {"country_code": country, "can_sell_via_hub": hub, "username": seller},
            "graded": graded, "on_vacation": vacation}


def load_states(folder):
    get = lambda name: load_json(os.path.join(folder, name), {})
    bot = get("bot_state.json")
    bot.setdefault("overrides", {})
    notif = load_json("config.json", {}).get("notifications", {})
    return {"renotify_pct": notif.get("renotify_if_cheaper_pct", 10), "cheap_below": notif.get("cheap_below_eur", 1.5), "cooldown": notif.get("card_cooldown_min", 180) * 60, "sent": get("sent_alerts.json"), "history": get("price_history.json"), "bot": bot,
            "pending": get("pending.json"), "scan": get("scan_state.json")}


def find_deals(photo, index, config, st):
    """Tutte le occasioni secondo le regole del bot, come se non ne avesse
    ancora segnalata nessuna."""
    settings, history, out = build_settings(config, st["bot"]), copy.deepcopy(st["history"]), []
    rows = {b: l for by_bp in photo["expansion"].values() for b, l in by_bp.items()}
    for exp in index["expansions"].values():
        products = {}
        for b in exp["blueprints"]:
            listings = [unpack(r) for r in rows.get(b, [])]
            if b in photo["version"]:
                listings = merge_listings([unpack(r) for r in photo["version"][b]], listings)
            products[int(b)] = listings
        for card, deals in check_expansion(exp, products, settings, {}, history, {"listings": 0, "ct_zero": 0}).items():
            out += [dict(x, card=card) for x in deals]
    return out


def status(x, st):
    """Cosa ha fatto il bot di questa occasione."""
    key = x["alert_key"]
    bp_id, pid = key.split(":")
    sent = st["sent"].get(key) or st["sent"].get(f"n:{key}")
    if sent and not sent.get("p") and x["price"] < st["cheap_below"]:
        return "segnalata"   # economica della prima versione: il bot ne registra solo il prezzo
    pend = st["pending"]
    waiting = set(pend.get("cheap", {})) | set(pend.get("repeat", {})) | {
        k for kind in ("held", "wishes", "scarce") for group in pend.get(kind, {}).values() for k in group}
    if sent and sent.get("p"):
        dropped = key not in waiting and repeat_reason(sent, x["price"], st) == "ribasso"
        return "ribasso non segnalato" if dropped else "segnalata"
    if x["card"].lower() in silenced_cards(st["bot"]):
        return "silenziata"
    if key in waiting:
        return "in attesa"
    # avviso recente sulla stessa carta: il bot manda questa a fine attesa
    if time.time() - st["bot"].get("card_last_msg", {}).get(x["card"], 0) < st["cooldown"]:
        return "in attesa"
    if sent:
        return "muta"
    return "appena caricata" if int(pid) > st["scan"].get("maxid", {}).get(bp_id, 0) else "persa"


MISSED = ("persa", "muta", "ribasso non segnalato")


def take_photo():
    index, config = load_json("cards_index.json", {}), load_json("config.json", {})
    st = load_states(os.environ.get("STATE_DIR", "."))
    client = CardTraderClient(os.environ["CARDTRADER_TOKEN"], request_delay=1 / RATE, parallel=4)
    start = time.time()
    photo = {"start": start, "expansion": {}, "version": {}}
    wanted = {b for e in index["expansions"].values() for b in e["blueprints"]}

    def fetch(job):
        kind, i = job
        if client.stats["rate_limited"] or time.time() - start > MAX_SECONDS:
            return
        try:
            if kind == "version":
                photo[kind][i] = [pack(p) for p in client.get_marketplace_products(int(i), language="en")]
            else:
                res = client.get_marketplace_products_by_expansion(int(i), language="en")
                photo[kind][i] = {str(b): [pack(p) for p in l] for b, l in res.items() if str(b) in wanted}
        except Exception as e:
            print(f"  ! {kind} {i}: {str(e)[:80]}")

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(fetch, [("expansion", e) for e in index["expansions"]]))
        todo = sorted({x["alert_key"].split(":")[0] for x in find_deals(photo, index, config, st)
                       if status(x, st) in MISSED})
        list(pool.map(fetch, [("version", b) for b in todo[:MAX_VERSIONS]]))
    photo.update(expansions_total=len(index["expansions"]), versions_wanted=len(todo),
                 rate_limited=client.stats["rate_limited"])
    with gzip.open(FILE, "wt", encoding="utf-8") as f:
        json.dump(photo, f, separators=(",", ":"), ensure_ascii=False)
    print(f"Espansioni {len(photo['expansion'])}/{len(index['expansions'])} · versioni ricontrollate "
          f"{len(photo['version'])}/{len(todo)} · 429: {photo['rate_limited']} · {round(time.time() - start)} s")
    if len(photo["expansion"]) < 0.9 * len(index["expansions"]):
        sys.exit("Fotografia incompleta")


def build_report(photo, index, config, before, after):
    """before = stati al momento della foto, after = stati più recenti."""
    deals = find_deals(photo, index, config, before)
    for x in deals:
        x["status"] = status(x, before)
        if x["status"] in MISSED:
            x["status_now"] = status(x, after)
    missed = [x for x in deals if x["status"] in MISSED and x["status_now"] in MISSED]
    missed.sort(key=lambda x: x["price"] - x["ref"])
    day = (now() - timedelta(days=1)).date()
    sent = [(k, v) for k, v in after["sent"].items() if v.get("n")]
    per_day = Counter(v.get("d") for _, v in sent)
    week = [per_day.get((day - timedelta(days=i)).isoformat(), 0) for i in range(1, 8)]
    saving = [v["p"] / 100 * v["s"] / (100 - v["s"]) for k, v in sent
              if v.get("d") == day.isoformat() and v.get("p") and 0 < (v.get("s") or 0) < 100]
    suspicious = sum(1 for _, v in sent if v.get("d") == day.isoformat() and (v.get("s") or 0) >= SUSPICIOUS_DISCOUNT)
    last = [time.time() - t for t in after["scan"].get("last", {}).values()]
    lines = [
        f"Foto del {datetime.fromtimestamp(photo['start'], TZ).strftime('%d/%m alle %H:%M')}: "
        f"{len(photo['expansion'])}/{photo['expansions_total']} espansioni, "
        f"{len(photo['version'])}/{photo['versions_wanted']} versioni ricontrollate, 429: {photo['rate_limited']}",
        f"Ultimo giro del bot salvato: {after['bot'].get('last_run_at')} · "
        f"versione ferma da più tempo: {round(max(last, default=0) / 60)} min",
        f"Occasioni in vendita: {len(deals)} · " + ", ".join(f"{k} {n}" for k, n in
                                                            Counter(x["status"] for x in deals).most_common()),
        f"Avvisi del {day.strftime('%d/%m')}: {per_day.get(day.isoformat(), 0)} "
        f"(media dei 7 giorni prima: {sum(week) / 7:.0f}) · risparmio da 10 € in su: "
        f"{sum(s >= 10 for s in saving)} · sotto 1 €: {sum(s < 1 for s in saving)} · sospetti: {suspicious}",
        f"OCCASIONI NON SEGNALATE: {len(missed)}",
    ]
    for x in missed[:25]:
        lines.append(f"- {x['card']} · {x['expansion']} · {x['rarity']} · {x['condition']} · {x['price']:.2f} € "
                     f"contro {x['ref']:.2f} € (−{x['discount']}%) · {x['seller']} · {x['status_now']} · {x['url']}")
    return "\n".join(lines), missed


def main():
    if sys.argv[1:2] == ["foto"]:
        return take_photo()
    if sys.argv[1:2] != ["rapporto"] or len(sys.argv) < 3:
        sys.exit(__doc__)
    data = sys.argv[2]
    with gzip.open(os.path.join(data, FILE), "rt", encoding="utf-8") as f:
        photo = json.load(f)
    before = load_states(os.path.join(data, "stato"))
    after = load_states(sys.argv[3]) if len(sys.argv) > 3 else before
    print(build_report(photo, load_json("cards_index.json", {}), load_json("config.json", {}), before, after)[0])


if __name__ == "__main__":
    main()
