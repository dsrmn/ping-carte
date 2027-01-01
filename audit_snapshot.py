"""
Fotografia del mercato per la verifica delle occasioni perse: scarica le
inserzioni in inglese di tutte le versioni monitorate (una richiesta per
espansione) e, per confronto, 250 versioni a campione chieste una per una. Non manda messaggi e non salva stati.
Si ferma al primo 429 per non disturbare il monitor.
"""
import gzip
import json
import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from cardtrader_api import CardTraderClient
from monitor import find_prop, is_ct_zero
from state import load_json

RATE, MAX_SECONDS, SAMPLE = 2.5, 8 * 60, 250  # il monitor usa già 6 delle 10 richieste/s


def row(p):
    pr, u, ph = p.get("price") or {}, p.get("user") or {}, p.get("properties_hash") or {}
    return [p.get("id"), pr.get("cents"), pr.get("currency"), ph.get("condition"),
            find_prop(p, "first_edition", "1st"), u.get("country_code"), is_ct_zero(p), u.get("username"),
            bool(p.get("graded")), bool(p.get("on_vacation") or u.get("on_vacation")),
            find_prop(p, "rarity"), p.get("quantity")]


def main():
    index = load_json("cards_index.json", {})
    scan = load_json(os.path.join(os.environ.get("STATE_DIR", "."), "scan_state.json"), {})
    client = CardTraderClient(os.environ["CARDTRADER_TOKEN"], request_delay=1 / RATE, parallel=4)
    start = time.time()
    out = {"start": start, "version": {}, "expansion": {}}
    wanted = {b for e in index["expansions"].values() for b in e["blueprints"]}

    def stop():
        return client.stats["rate_limited"] > 0 or time.time() - start > MAX_SECONDS

    def one(job):
        if stop():
            return
        kind, i = job
        try:
            if kind == "e":
                res = client.get_marketplace_products_by_expansion(int(i), language="en")
                out["expansion"][i] = [time.time(), {str(b): [row(p) for p in l]
                                                     for b, l in res.items() if str(b) in wanted}]
            else:
                out["version"][i] = [time.time(), [row(p) for p in client.get_marketplace_products(int(i), language="en")]]
        except Exception as e:
            print(f"! {kind} {i}: {str(e)[:80]}")
    count = scan.get("count", {})
    live = sorted(b for b in wanted if count.get(b, 1))
    sample = random.Random(1).sample(live, min(SAMPLE, len(live)))
    jobs = [("e", e) for e in index["expansions"]] + [("v", b) for b in sample]
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(one, jobs))
    with gzip.open("audit.json.gz", "wt", encoding="utf-8") as f:
        json.dump(out, f, separators=(",", ":"), ensure_ascii=False)
    print(f"richieste previste {len(jobs)}, versioni {len(out['version'])}, espansioni {len(out['expansion'])}, "
          f"429 {client.stats['rate_limited']}, {round(time.time() - start)} s")
    if not out["version"]:
        sys.exit("nessun dato")


if __name__ == "__main__":
    main()
