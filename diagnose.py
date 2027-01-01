"""
Diagnosi: perché il bot segnala (o non segnala) un'inserzione.

Per ogni inserzione di Cardtrader delle carte monitorate dice se è
un'occasione e, se no, quale regola l'ha scartata. Non manda messaggi e non
salva nulla.

Uso (anche dal workflow "Diagnosi"):
    python diagnose.py                       # riepilogo su tutte le carte
    python diagnose.py --card "Mirror Force" # dettaglio di una carta

Il riepilogo conta le "occasioni perse": inserzioni almeno X% sotto la
mediana grezza della loro versione (tutte le inserzioni in inglese, senza
filtri) che il bot non segnala, divise per motivo.
"""
import argparse
import os
import statistics
from collections import Counter, defaultdict

from cardtrader_api import CardTraderClient
from monitor import (INDEX_FILE, CONDITION_CLASS, condition_rank, edition_key, is_old_expansion,
                     get_rarity, is_ct_zero, trimmed_median)
from state import CONFIG_FILE, load_json, load_bot_state, effective_discount

REASONS = {
    "valuta": "prezzo non in euro",
    "vacanza": "venditore in vacanza",
    "gradata": "carta gradata",
    "condizione": "condizione sotto il minimo",
    "rarita": "rarità non ammessa (set dopo Abyss Rising)",
    "no_ref_condizione": "troppe poche inserzioni della stessa condizione per avere un riferimento",
    "non_ct_zero": "venditore non CT Zero",
    "paese": "venditore fuori da USA/Canada",
    "risparmio": "risparmio sotto il minimo in euro",
    "sconto": "sconto sotto la soglia rispetto al riferimento del bot",
    "occasione": "OCCASIONE (segnalata)",
}


def find_lang(p):
    for k, v in (p.get("properties_hash") or {}).items():
        if "language" in k.lower():
            return v
    return "?"


def evaluate(bp, exp, products, s):
    """Ritorna una lista di (prezzo, prodotto, motivo, riferimento_bot)."""
    out = []
    need_rarity = not is_old_expansion(exp, {"old_expansion_codes": s["old_codes"],
                                             "old_sets_until": s["old_until"]})
    eligible = []
    ref_only = []
    for p in products:
        pr = p.get("price") or {}
        cents = pr.get("cents")
        if cents is None or pr.get("currency", "EUR") != "EUR":
            out.append((None, p, "valuta", None))
            continue
        price = cents / 100
        if p.get("on_vacation") or (p.get("user") or {}).get("on_vacation"):
            out.append((price, p, "vacanza", None))
            continue
        if p.get("graded"):
            out.append((price, p, "gradata", None))
            continue
        if need_rarity:
            rarity = get_rarity(p) or (bp.get("rarity") or "").lower() or None
            if rarity is None or rarity not in s["rarities"]:
                out.append((price, p, "rarita", None))
                continue
        rank = condition_rank((p.get("properties_hash") or {}).get("condition"))
        if s["min_cond"] is not None and (rank is None or rank > s["min_cond"]):
            out.append((price, p, "condizione", None))
            if CONDITION_CLASS.get((p.get("properties_hash") or {}).get("condition")) in s["ref_only"]:
                ref_only.append((price, p, is_ct_zero(p)))
            continue
        eligible.append((price, p, is_ct_zero(p)))

    by_ed = defaultdict(list)
    for item in eligible:
        by_ed[edition_key(item[1])].append(item)
    for items in by_ed.values():
        overall = (trimmed_median([x for x, _, _ in items], s["trim"])
                   if len(items) >= s["min_listings"] else None)
        by_cls = defaultdict(list)
        for it in items:
            by_cls[CONDITION_CLASS.get((it[1].get("properties_hash") or {}).get("condition"), "?")].append(it)
        refs = {}
        pools = {}   # come nel bot: ogni inserzione si confronta con le ALTRE
        for cls, its in by_cls.items():
            if len(its) >= s["min_listings"]:
                refs[cls] = trimmed_median([x for x, _, _ in its], s["trim"])
                pools[cls] = ([x for x, _, _ in its], 1.0)
        if "NM" in refs:
            for cls, factor in s["fallback"].items():
                if cls in by_cls and cls not in refs:
                    refs[cls] = refs["NM"] * factor
        all_f = {"NM": 1.0, **s["fallback"], **s["ref_only"]}
        missing = [c for c in by_cls if c not in refs and (c == "NM" or c in s["fallback"])]
        if missing:
            ed = edition_key(items[0][1])
            extra = [r for r in ref_only if edition_key(r[1]) == ed]
            norm = [x / all_f[CONDITION_CLASS.get((p.get("properties_hash") or {}).get("condition"), "?")]
                    for x, p, _ in list(items) + extra
                    if CONDITION_CLASS.get((p.get("properties_hash") or {}).get("condition"), "?") in all_f]
            if len(norm) >= s["min_listings"]:
                eq = trimmed_median(norm, s["trim"])
                for cls in missing:
                    refs[cls] = eq * all_f[cls]
                    pools[cls] = (norm, all_f[cls])
            elif ed == "1st":
                pool = list(by_ed.get("unl", [])) + [r for r in ref_only if edition_key(r[1]) == "unl"]
                norm_u = [x / all_f[CONDITION_CLASS.get((p.get("properties_hash") or {}).get("condition"), "?")]
                          for x, p, _ in pool
                          if CONDITION_CLASS.get((p.get("properties_hash") or {}).get("condition"), "?") in all_f]
                if len(norm_u) >= s["min_listings"]:
                    eq = trimmed_median(norm_u, s["trim"])
                    for cls in missing:
                        refs[cls] = eq * all_f[cls]
        if "NM" in by_cls and "NM" not in refs and overall:
            refs["NM"] = overall   # ultima risorsa, come nel bot
            pools["NM"] = ([x for x, _, _ in items], 1.0)
        for price, p, hub in items:
            cls = CONDITION_CLASS.get((p.get("properties_hash") or {}).get("condition"), "?")
            ref = refs.get(cls)
            if cls in pools:
                vals, f = pools[cls]
                rest = list(vals)
                own = price / f if f != 1.0 else price
                if own in rest:
                    rest.remove(own)
                    if len(rest) >= 2:
                        ref = trimmed_median(rest, s["trim"]) * f
            if ref is None:
                out.append((price, p, "no_ref_condizione", None))
            elif s["ct_zero_only"] and not hub:
                out.append((price, p, "non_ct_zero", ref))
            elif s["countries"] and (p.get("user") or {}).get("country_code") not in s["countries"]:
                out.append((price, p, "paese", ref))
            elif ref - price < s["min_saving"]:
                out.append((price, p, "risparmio", ref))
            elif round((1 - price / ref) * 100) < s["discount"]:
                out.append((price, p, "sconto", ref))
            else:
                out.append((price, p, "occasione", ref))
    return out


def compare_endpoints(index, client, n_exp=15):
    """Confronta le inserzioni ricevute per espansione con quelle ricevute
    per singola versione, e due richieste uguali a distanza di qualche
    secondo: serve a capire se Cardtrader manda dati vecchi (cache)."""
    import time
    exps = sorted(index["expansions"].items(), key=lambda kv: -len(kv[1]["blueprints"]))[:n_exp]
    tot_e = tot_b = only_b = only_e = 0
    for exp_id, exp in exps:
        a = client.get_marketplace_products_by_expansion(int(exp_id), language="en")
        time.sleep(3)
        a2 = client.get_marketplace_products_by_expansion(int(exp_id), language="en")
        ids_a = {p["id"] for lst in a.values() for p in lst}
        ids_a2 = {p["id"] for lst in a2.values() for p in lst}
        for bp_id in list(exp["blueprints"])[:3]:
            by_bp = client.get_marketplace_products(int(bp_id), language="en")
            ids_b = {p["id"] for p in by_bp}
            ids_e = {p["id"] for p in a.get(int(bp_id), [])}
            tot_b += len(ids_b); tot_e += len(ids_e)
            only_b += len(ids_b - ids_e); only_e += len(ids_e - ids_b)
        print(f"{exp['name'][:40]:<40} per espansione: {len(ids_a)} (ripetuta: {len(ids_a2)}, diverse: {len(ids_a ^ ids_a2)})")
    print(f"\nSu {len(exps)} espansioni, prime 3 versioni ciascuna:")
    print(f"  inserzioni per versione (richiesta singola): {tot_b}")
    print(f"  inserzioni per versione (dentro la richiesta per espansione): {tot_e}")
    print(f"  presenti SOLO nella richiesta singola: {only_b}")
    print(f"  presenti SOLO nella richiesta per espansione: {only_e}")


def cache_test(index, client):
    """Le espansioni grandi arrivano da una cache? Prova con e senza un
    parametro che cambia a ogni richiesta, a distanza di tempo."""
    import time
    big = sorted(index["expansions"].items(), key=lambda kv: -len(kv[1]["blueprints"]))[:4]
    snap = {}
    for rnd in range(3):
        for exp_id, exp in big:
            plain = client._flatten_products(client._get("/marketplace/products", {"expansion_id": int(exp_id), "language": "en"}))
            bust = client._flatten_products(client._get("/marketplace/products", {"expansion_id": int(exp_id), "language": "en", "_": int(time.time() * 1000)}))
            ip = {p["id"] for l in plain.values() for p in l}
            ib = {p["id"] for l in bust.values() for p in l}
            maxid_p = max(ip) if ip else 0
            maxid_b = max(ib) if ib else 0
            prev = snap.get(exp_id)
            changed = "" if prev is None else f" | rispetto al giro prima: {len(ip ^ prev)} diverse"
            snap[exp_id] = ip
            print(f"giro {rnd} {exp['name'][:30]:<30} normale {len(ip)} (id max {maxid_p}) · anti-cache {len(ib)} (id max {maxid_b}) · diverse {len(ip ^ ib)}{changed}")
        if rnd < 2:
            time.sleep(120)


def speed_test(index, token, rates=(2, 4, 6, 8), seconds=20, fresh_rounds=8):
    """Prova di velocità: a quante richieste al secondo Cardtrader risponde
    senza rifiutare (429)? Poi: i dati di una versione cambiano se la si
    richiede più spesso (quanto è fresca la cache per singola versione)?"""
    import time
    import json as _json
    from concurrent.futures import ThreadPoolExecutor
    bps = [b for e in index["expansions"].values() for b in e["blueprints"]]
    probe = CardTraderClient(token)
    r = probe.session.get("https://api.cardtrader.com/api/v2/marketplace/products",
                          params={"blueprint_id": int(bps[0]), "language": "en"}, timeout=30)
    hdr = {k: v for k, v in r.headers.items() if any(w in k.lower() for w in ("rate", "limit", "retry", "cache", "age"))}
    print(f"Intestazioni utili della risposta (HTTP {r.status_code}): {_json.dumps(hdr) or '{}'}")
    pos = 0
    print("\n== Velocità ==")
    for rate in rates:
        client = CardTraderClient(token, request_delay=1 / rate, parallel=rate)
        n = int(rate * seconds)
        ids = [bps[(pos + i) % len(bps)] for i in range(n)]
        pos += n
        errors = []

        def one(bp):
            try:
                client.get_marketplace_products(int(bp), language="en")
            except Exception as e:
                errors.append(str(e)[:80])
        t = time.monotonic()
        with ThreadPoolExecutor(rate) as ex:
            list(ex.map(one, ids))
        el = time.monotonic() - t
        lat = sorted(client.stats["latency"])
        print(f"{rate}/s chieste: {n} versioni in {el:.1f} s = {n / el:.2f}/s reali · "
              f"429: {client.stats['rate_limited']} · errori server: {client.stats['server_errors']} · "
              f"fallite: {len(errors)} · risposta media {statistics.mean(lat):.2f} s, "
              f"lenta (95%) {lat[int(len(lat) * 0.95)]:.2f} s" + (f" · es. {errors[0]}" if errors else ""))
        time.sleep(12)   # finestra dei 10 secondi del limite generale libera
    fresh_test(index, token, rounds=fresh_rounds)


def fresh_test(index, token, n=30, every=60, rounds=8):
    """Richiede le stesse n versioni (quelle con più inserzioni) ogni `every`
    secondi e scrive quando i dati cambiano: se i cambi arrivano a scatti
    regolari, quello è l'intervallo della cache di Cardtrader."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timezone
    print(f"\n== Freschezza: {n} versioni ogni {every} s per {rounds} giri ==")
    bps = [b for e in index["expansions"].values() for b in e["blueprints"]]
    scan = load_json(os.path.join(os.environ.get("STATE_DIR", "."), "scan_state.json"), {})
    busy = [b for b, _ in sorted(scan.get("count", {}).items(), key=lambda kv: -kv[1])[:n]] or bps[:n]
    client = CardTraderClient(token, request_delay=0.25, parallel=4)

    def snap(b):
        try:
            return {(p.get("id"), (p.get("price") or {}).get("cents"))
                    for p in client.get_marketplace_products(int(b), language="en")}
        except Exception:
            return None
    prev = {}
    for rnd in range(rounds):
        t = time.monotonic()
        with ThreadPoolExecutor(4) as ex:
            snaps = dict(zip(busy, ex.map(snap, busy)))
        stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
        if prev:
            ok = [b for b in snaps if snaps[b] is not None and prev.get(b) is not None]
            changed = [b for b in ok if snaps[b] != prev[b]]
            ids = lambda x: {i for i, _ in x}
            added = sum(len(ids(snaps[b]) - ids(prev[b])) for b in ok)
            gone = sum(len(ids(prev[b]) - ids(snaps[b])) for b in ok)
            repriced = sum(len({i for i, c in snaps[b] if (i, c) not in prev[b] and i in ids(prev[b])}) for b in ok)
            print(f"{stamp} giro {rnd}: {len(changed)}/{len(ok)} versioni cambiate · nuove {added} · "
                  f"sparite {gone} · prezzo cambiato {repriced}")
        else:
            print(f"{stamp} giro 0: {sum(1 for v in snaps.values() if v is not None)} versioni lette")
        prev = snaps
        time.sleep(max(0, every - (time.monotonic() - t)))


def sources_test(index, token, n_exp=40):
    """Per le n_exp espansioni con più versioni in elenco: confronta la risposta
    per singola versione (quella che usa il bot) con quella per espansione,
    tutte e due solo inglese. Quali inserzioni nuove vede una sola delle due?"""
    import random
    from concurrent.futures import ThreadPoolExecutor
    from cardtrader_api import product_language
    client = CardTraderClient(token, request_delay=0.5, parallel=3)   # 2/s: gira insieme al monitor
    exps = sorted(index["expansions"].items(), key=lambda kv: -len(kv[1]["blueprints"]))[:n_exp]
    random.seed(1)
    tot = {"v_new": 0, "e_new": 0, "v_old": 0, "e_old": 0, "prezzo": 0, "uguali": 0, "versioni": 0}
    examples = []
    for exp_id, exp in exps:
        try:
            by_exp = client.get_marketplace_products_by_expansion(int(exp_id), language=None)
        except Exception as e:
            print(f"  espansione {exp['name']}: errore {e}")
            continue
        bps = list(exp["blueprints"])
        def one(b):
            try:
                return b, client.get_marketplace_products(int(b), language=None)
            except Exception:
                return b, None
        with ThreadPoolExecutor(3) as ex:
            per_v = dict(ex.map(one, bps))
        for b in bps:
            if per_v[b] is None:
                continue
            V = {p["id"]: p for p in per_v[b] if product_language(p) == "en"}
            E = {p["id"]: p for p in by_exp.get(int(b), []) if product_language(p) == "en"}
            tot["versioni"] += 1
            mv, me = max(V, default=0), max(E, default=0)
            for i in set(E) - set(V):
                if i > mv:
                    tot["e_new"] += 1
                    p = E[i]
                    examples.append(f"solo per ESPANSIONE (nuova): {exp['blueprints'][b]['name']} ({exp['name']}) "
                                    f"{p['price']['cents'] / 100} € {(p.get('user') or {}).get('username')} "
                                    f"{(p.get('user') or {}).get('country_code')}")
                else:
                    tot["e_old"] += 1
            for i in set(V) - set(E):
                if i > me:
                    tot["v_new"] += 1
                    p = V[i]
                    examples.append(f"solo per VERSIONE (nuova): {exp['blueprints'][b]['name']} ({exp['name']}) "
                                    f"{p['price']['cents'] / 100} € {(p.get('user') or {}).get('username')}")
                else:
                    tot["v_old"] += 1
            for i in set(V) & set(E):
                if V[i]["price"]["cents"] != E[i]["price"]["cents"]:
                    tot["prezzo"] += 1
            if set(V) == set(E):
                tot["uguali"] += 1
    print(f"Versioni confrontate: {tot['versioni']} (identiche: {tot['uguali']})")
    print(f"Inserzioni nuove viste SOLO per espansione: {tot['e_new']} · SOLO per versione: {tot['v_new']}")
    print(f"Inserzioni vecchie presenti solo per espansione: {tot['e_old']} · solo per versione: {tot['v_old']}")
    print(f"Stessa inserzione con prezzo diverso: {tot['prezzo']}")
    for x in examples[:40]:
        print("  " + x)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--card", default="")
    args = ap.parse_args()

    config = load_json(CONFIG_FILE, {})
    index = load_json(INDEX_FILE, {})
    bot_state = load_bot_state()
    s = {
        "discount": effective_discount(config, bot_state),
        "min_saving": config["deal_criteria"].get("min_saving_eur", 0),
        "ct_zero_only": config.get("ct_zero_only", True),
        "countries": set(config.get("deal_seller_countries", [])),
        "min_listings": config.get("min_listings_for_average", 3),
        "old_codes": {c.lower() for c in config.get("old_expansion_codes", [])},
        "old_until": config.get("old_sets_until", "2012-11-03"),
        "fallback": config.get("condition_fallback_factors", {}),
        "ref_only": config.get("reference_only_condition_factors", {}),
        "rarities": {r.lower() for r in config.get("allowed_rarities", [])},
        "trim": config.get("trim_pct", 0.1),
        "min_cond": condition_rank(config.get("min_condition", "Moderately Played")),
    }
    card = args.card.strip().lower()
    language = "en"
    if card.endswith("|tutte"):  # "Nome carta|tutte" = inserzioni in tutte le lingue
        card, language = card[:-len("|tutte")].strip(), None
    client = CardTraderClient(os.environ["CARDTRADER_TOKEN"])
    if card == "velocita":
        speed_test(index, os.environ["CARDTRADER_TOKEN"])
        return
    if card == "freschezza":
        fresh_test(index, os.environ["CARDTRADER_TOKEN"], n=100, every=120, rounds=16)
        return
    if card == "fonti":
        sources_test(index, os.environ["CARDTRADER_TOKEN"])
        return
    if card == "aggira":
        import time
        exps = sorted(index["expansions"].items(), key=lambda kv: -len(kv[1]["blueprints"]))[:40]
        tried = 0
        for exp_id, exp in exps:
            plain = client.get_marketplace_products_by_expansion(int(exp_id), language="en")
            missing = {}
            for bp_id in list(exp["blueprints"])[:6]:
                fresh = {p["id"] for p in client.get_marketplace_products(int(bp_id), language="en")}
                old = {p["id"] for p in plain.get(int(bp_id), [])}
                if fresh - old:
                    missing[int(bp_id)] = fresh - old
            if not missing:
                continue
            want = set().union(*missing.values())
            print(f"\n{exp['name']}: nuove inserzioni assenti nella risposta per espansione: {sorted(want)}")
            variants = {
                "senza lingua": {"expansion_id": int(exp_id)},
                "parametro casuale": {"expansion_id": int(exp_id), "language": "en", "_": int(time.time() * 1000)},
                "foil=false": {"expansion_id": int(exp_id), "language": "en", "foil": "false"},
                "lingua maiuscola": {"expansion_id": int(exp_id), "language": "EN"},
            }
            for label, params in variants.items():
                got = client._flatten_products(client._get("/marketplace/products", params))
                ids = {p["id"] for lst in got.values() for p in lst}
                print(f"  {label:<18} trovate {len(want & ids)}/{len(want)}")
            tried += 1
            if tried >= 4:
                break
        if not tried:
            print("Nessuna differenza trovata tra le due risposte in questo momento.")
        return
    if card.startswith("ritardo:"):
        import time
        bp = int(card.split(":")[1])
        exp_id = next(eid for eid, e in index["expansions"].items() if str(bp) in e["blueprints"])
        fresh = {p["id"] for p in client.get_marketplace_products(bp, language="en")}
        t0 = time.time()
        for i in range(30):
            by_exp = {p["id"] for p in client.get_marketplace_products_by_expansion(int(exp_id), language="en").get(bp, [])}
            by_bp = {p["id"] for p in client.get_marketplace_products(bp, language="en")}
            fresh |= by_bp
            missing = sorted(fresh - by_exp)
            print(f"+{int(time.time() - t0):4d}s  per versione {len(by_bp)} · per espansione {len(by_exp)} · "
                  f"mancano nell'espansione: {missing}", flush=True)
            if not missing and i > 0:
                break
            time.sleep(60)
        return
    if card.startswith("bp:"):
        bp = int(card[3:])
        exp_id = next(eid for eid, e in index["expansions"].items() if str(bp) in e["blueprints"])
        variants = {
            "per versione, en": lambda: client.get_marketplace_products(bp, language="en"),
            "per versione, tutte le lingue": lambda: client.get_marketplace_products(bp, language=None),
            "per espansione, en": lambda: client.get_marketplace_products_by_expansion(int(exp_id), language="en").get(bp, []),
            "per espansione, tutte": lambda: client.get_marketplace_products_by_expansion(int(exp_id), language=None).get(bp, []),
        }
        for label, fn in variants.items():
            prods = fn()
            print(f"\n--- {label}: {len(prods)} inserzioni ---")
            for p in sorted(prods, key=lambda p: (p.get("price") or {}).get("cents", 0)):
                u = p.get("user") or {}
                ph = p.get("properties_hash") or {}
                print(f"  {(p.get('price') or {}).get('cents', 0) / 100:>8} € | {ph.get('condition', '?'):<17} | "
                      f"{find_lang(p)} | {u.get('country_code')} | {u.get('username')} | qty {p.get('quantity')} | "
                      f"vacanza {p.get('on_vacation') or u.get('on_vacation')} | id {p.get('id')}")
        return
    if card == "cache":
        cache_test(index, client)
        return
    if card == "confronto":
        compare_endpoints(index, client)
        return

    lost = Counter()
    examples = defaultdict(list)
    per_bp_counts = []
    shown = 0
    for exp_id, exp in index["expansions"].items():
        bps = {k: v for k, v in exp["blueprints"].items() if not card or v["name"].lower() == card}
        if not bps:
            continue
        try:
            products = client.get_marketplace_products_by_expansion(int(exp_id), language=language)
        except Exception as e:
            print(f"! {exp['name']}: {e}")
            continue
        for bp_id, bp in bps.items():
            plist = products.get(int(bp_id), [])
            per_bp_counts.append(len(plist))
            rows = evaluate(bp, exp, plist, s)
            raw = [r[0] for r in rows if r[0] is not None]
            raw_median = statistics.median(raw) if raw else None
            if card:
                print(f"\n=== {bp['name']} · {exp['name']} · {bp.get('number')} · {bp.get('rarity')} "
                      f"· {len(plist)} inserzioni · mediana grezza {raw_median} ===")
                for price, p, reason, ref in sorted(rows, key=lambda r: r[0] or 0):
                    u = p.get("user") or {}
                    ph = p.get("properties_hash") or {}
                    print(f"  {price:>8} € | rif. bot {ref if ref is None else round(ref, 2)!s:>7} | "
                          f"{ph.get('condition', '?'):<17} | ed. {edition_key(p):<3} | "
                          f"{u.get('country_code', '?')} | CT Zero {'sì' if is_ct_zero(p) else 'no'} | "
                          f"{u.get('username', '?')} | lingua {find_lang(p)} -> {REASONS[reason]}")
                    shown += 1
                continue
            if not raw_median:
                continue
            for price, p, reason, ref in rows:
                if price is None or reason == "occasione":
                    continue
                if price <= raw_median * (1 - s["discount"] / 100) and raw_median - price >= s["min_saving"]:
                    lost[reason] += 1
                    if len(examples[reason]) < 8:
                        ph = p.get("properties_hash") or {}
                        examples[reason].append(
                            f"{bp['name']} · {exp['name']} · {ph.get('condition')} · {price} € "
                            f"(mediana grezza {raw_median} €, rif. bot {None if ref is None else round(ref, 2)}) "
                            f"· {(p.get('user') or {}).get('country_code')} · CT Zero {'sì' if is_ct_zero(p) else 'no'}")

    if per_bp_counts:
        c = Counter(per_bp_counts)
        print(f"\nInserzioni per versione: max {max(per_bp_counts)}, media "
              f"{sum(per_bp_counts) / len(per_bp_counts):.1f}; versioni con esattamente il massimo: {c[max(per_bp_counts)]}")
    if card:
        if not shown:
            print(f"Nessuna versione di «{args.card}» nell'indice.")
        return
    print(f"\n=== Occasioni 'grezze' NON segnalate (≥{s['discount']}% sotto la mediana grezza), per motivo ===")
    for reason, n in lost.most_common():
        print(f"{n:6}  {REASONS[reason]}")
        for e in examples[reason]:
            print(f"        es. {e}")


if __name__ == "__main__":
    main()
