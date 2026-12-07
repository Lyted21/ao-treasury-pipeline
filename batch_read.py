"""
batch_read.py — read invoice pages through the Message Batches API: half price,
answers within 24 hours (usually under one).

    python batch_read.py send invoices/4.Abr/*.pdf [--dry-run]
    python batch_read.py status
    python batch_read.py collect [--wait]

send      rasterizes every page, skips pages already in the cache (or already
          sent and not yet collected) and sends the rest. Jobs are split so
          each stays well under the API's 256 MB limit.
collect   writes every answer into output/extraction_cache.json exactly as a
          page-by-page read would. Afterwards main.py / reconcile.py take
          every page from the cache and pay nothing.

The job ids and page names live in output/pending_batches.json. That file
holds no invoice content.
"""
import argparse
import base64
import json
import os
import sys
import time
from datetime import datetime

from anthropic import Anthropic, AuthenticationError, PermissionDeniedError

import config
import extract

STATE_PATH = os.path.join("output", "pending_batches.json")
MAX_LOT_BYTES = 150_000_000      # base64 payload per job; the API takes 256 MB
UPLOAD_TIMEOUT = 1800            # seconds: a 150 MB upload on a slow line


def _load_state() -> dict:
    if not os.path.exists(STATE_PATH):
        return {"lotes": []}
    with open(STATE_PATH, encoding="utf-8") as f:
        return json.load(f)


def _save_state(state: dict):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def _client() -> Anthropic:
    return Anthropic(api_key=extract.get_api_key(), max_retries=5)


def _short(path: str) -> str:
    """'invoices/4.Abr/bank03.pdf' -> '4.Abr/bank03.pdf' (bank03.pdf repeats every month)."""
    parts = os.path.normpath(path).split(os.sep)
    return "/".join(parts[-2:])


def _send_lot(client, requests: list, pages: dict, state: dict, dry_run: bool, size: int):
    n = len(state["lotes"]) + 1
    print(f"  lote com {len(requests)} pagina(s), {size / 1e6:.0f} MB", end="")
    if dry_run:
        print("  (simulacao: nao enviado)")
        return
    print(" - a enviar...", flush=True)
    batch = client.with_options(timeout=UPLOAD_TIMEOUT).messages.batches.create(requests=requests)
    state["lotes"].append({
        "id": batch.id,
        "modelo": extract.MODEL,
        "enviado": datetime.now().isoformat(timespec="seconds"),
        "paginas": pages,
    })
    _save_state(state)        # saved per job: a failure later loses nothing sent
    print(f"    enviado: {batch.id}")


def cmd_send(pdfs: list, dry_run: bool):
    cache = extract._load_cache()
    state = _load_state()
    pending = {cid for lot in state["lotes"] for cid in lot["paginas"]}
    client = None if dry_run else _client()

    requests, pages, size = [], {}, 0
    total, in_cache, in_flight, dupes, sent = 0, 0, 0, 0, 0
    for pdf in pdfs:
        for i, img in enumerate(extract.pdf_to_images(pdf), start=1):
            total += 1
            label = f"{_short(pdf)}#p{i}"
            key = extract._cache_key(img)          # "<model>:<hash>"
            cid = key.split(":", 1)[1]
            if key in cache:
                in_cache += 1
                continue
            if cid in pending:
                in_flight += 1
                continue
            if cid in pages:                      # the same scan twice in this run
                dupes += 1
                print(f"  {label} e igual a {pages[cid]} - so vai uma vez")
                continue
            b64 = base64.standard_b64encode(img).decode()
            if size and size + len(b64) > MAX_LOT_BYTES:
                _send_lot(client, requests, pages, state, dry_run, size)
                sent += len(requests)
                requests, pages, size = [], {}, 0
            requests.append({"custom_id": cid, "params": extract.request_params(b64)})
            pages[cid] = label
            size += len(b64)
    if requests:
        _send_lot(client, requests, pages, state, dry_run, size)
        sent += len(requests)

    print(f"\n{total} pagina(s): {in_cache} ja na cache, {in_flight} ja enviada(s) "
          f"e por recolher, {dupes} repetida(s), {sent} "
          f"{'a enviar (simulacao)' if dry_run else 'enviada(s)'}.")
    if sent and not dry_run:
        print("Recolha com:  python batch_read.py collect   (ou 'status' para ver o progresso)")


def cmd_status():
    state = _load_state()
    if not state["lotes"]:
        print("Nao ha lotes por recolher.")
        return
    client = _client()
    for lot in state["lotes"]:
        b = client.messages.batches.retrieve(lot["id"])
        c = b.request_counts
        print(f"{lot['id']}  enviado {lot['enviado']}  {b.processing_status}: "
              f"{c.succeeded} lidas, {c.processing} em curso, {c.errored} com erro, "
              f"{c.expired} expiradas, {c.canceled} canceladas")


def cmd_collect(wait: bool):
    state = _load_state()
    if not state["lotes"]:
        print("Nao ha lotes por recolher.")
        return
    client = _client()

    while True:
        open_lots = []
        for lot in state["lotes"]:
            b = client.messages.batches.retrieve(lot["id"])
            if b.processing_status != "ended":
                open_lots.append(lot)
                continue
            _collect_lot(client, lot)
            state["lotes"] = [l for l in state["lotes"] if l["id"] != lot["id"]]
            _save_state(state)
        if not open_lots:
            print("\nTudo recolhido. Agora corra main.py como de costume: "
                  "as paginas vem da cache.")
            return
        print(f"{len(open_lots)} lote(s) ainda em curso.", end=" ")
        if not wait:
            print("Volte a correr 'collect' mais tarde.")
            return
        print("Espero 60s...", flush=True)
        time.sleep(60)


def _collect_lot(client, lot: dict):
    cache = extract._load_cache()     # fresh: main.py may have run in between
    model = lot["modelo"]
    ok, failed = 0, []
    for r in client.messages.batches.results(lot["id"]):
        label = lot["paginas"].get(r.custom_id, r.custom_id)
        if r.result.type != "succeeded":
            failed.append(f"{label}: {r.result.type}")
            continue
        try:
            d = extract.answer_from_message(r.result.message)
            inv = extract.invoice_from_answer(d, label)
        except (json.JSONDecodeError, ValueError) as e:
            failed.append(f"{label}: resposta ilegivel ({e})")
            continue
        cache[f"{model}:{r.custom_id}"] = extract._to_dict(inv)
        ok += 1
    extract._save_cache(cache)
    print(f"{lot['id']}: {ok} pagina(s) guardada(s) na cache")
    for f in failed:
        print(f"  FALHOU {f}")
    if failed:
        print("  -> estas paginas serao lidas uma a uma (preco normal) "
              "quando correr main.py, ou envie-as de novo com 'send'.")


def main():
    ap = argparse.ArgumentParser(description="Leitura de facturas em lote (metade do preco).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("send", help="envia as paginas que ainda nao estao na cache")
    s.add_argument("pdfs", nargs="+")
    s.add_argument("--dry-run", action="store_true",
                   help="prepara os lotes e mostra o tamanho, sem enviar nada")
    sub.add_parser("status", help="progresso dos lotes enviados")
    c = sub.add_parser("collect", help="guarda as respostas na cache")
    c.add_argument("--wait", action="store_true",
                   help="fica a espera ate todos os lotes terminarem")
    ap.add_argument("--company", default=config.COMPANY,
                    help=f"empresa ({', '.join(config.COMPANIES)}); por omissao {config.COMPANY}")
    args = ap.parse_args()
    config.use_company(args.company)

    try:
        if args.cmd == "send":
            missing = [p for p in args.pdfs if not os.path.exists(p)]
            if missing:
                sys.exit(f"Ficheiro(s) nao encontrado(s): {', '.join(missing)}")
            cmd_send(args.pdfs, args.dry_run)
        elif args.cmd == "status":
            cmd_status()
        else:
            cmd_collect(args.wait)
    except (AuthenticationError, PermissionDeniedError) as e:
        sys.exit(f"\nChave API recusada ({type(e).__name__}). Verifique api_key.txt.")


if __name__ == "__main__":
    main()
