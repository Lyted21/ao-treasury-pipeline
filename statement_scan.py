"""
statement_scan.py - bank statements that are SCANS (no text layer).

Some BAI statements come as photocopies: statement.parse_bai
reads text spans and finds nothing. Each page goes to the vision model, which
returns every row as printed (date, description, debit, credit, balance).

The model can misread a digit. The statement still proves itself: every row's
"Saldo apos movimento" must equal the one before it plus the movement
(statement.check_balances, the same test the text statements pass). A page
whose rows do not chain is read a second time, and the reading that chains
wins. If neither does, the run stops and names the row - a misread statement
never reaches the upload.

Readings are cached like the invoices (output/extraction_cache.json), keyed by
the page image with an "extracto:" prefix, so a page is paid for once.
"""
import base64
import os
import re
import time
from datetime import date, datetime

from anthropic import Anthropic, AuthenticationError, PermissionDeniedError

import extract

PROMPT = """This is one page of a scanned Angolan bank statement (BAI / BAI Directo).

Read the movements table EXACTLY as printed and answer by calling the tool
"registar_extracto". Columns: "Data Mov." | "Data Valor" | "Descritivo" |
"Debito" | "Credito" | "Saldo apos movimento".

RULES:
- One entry per printed row, in the printed order. Do not skip, merge or
  reorder rows. A row whose description wraps onto a second line is ONE row.
- Angolan numbers: "-737 205,49" means -737205.49; "1 859 845,09" means
  1859845.09. The comma is the decimal separator, spaces group thousands.
- "debit" is the amount in the Debito column as a POSITIVE number (drop the
  minus sign), "credit" the amount in the Credito column; the other is null.
- "balance" is the "Saldo apos movimento" of that row.
- "SALDO INICIAL" (first page) and "Transporte"/"A Transportar" (page
  carry-overs) are NOT movements: put them in opening_balance /
  carried_in / carried_out.
- The paper is marked by hand: highlighter, ticks, braces, question marks,
  written notes. IGNORE all handwriting. Read only the printed text. A
  handwritten mark next to a number never changes the number.
- Read every digit of every amount and balance carefully, but silently.
  NEVER guess: if a value is unreadable, put null and say so in "notes".
"""

STATEMENT_TOOL = {
    "name": "registar_extracto",
    "description": "Register the movements printed on one page of a bank statement.",
    "input_schema": {
        "type": "object",
        "properties": {
            "account": {"type": ["string", "null"],
                        "description": "account number as printed, e.g. '123456789 10 001'"},
            "period_from": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
            "period_to": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
            "opening_balance": {"type": ["number", "null"],
                                "description": "SALDO INICIAL, if on this page"},
            "carried_in": {"type": ["number", "null"],
                           "description": "'Transporte' at the top of the page"},
            "carried_out": {"type": ["number", "null"],
                            "description": "'A Transportar' / closing at the bottom"},
            "rows": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "date": {"type": "string", "description": "Data Mov., YYYY-MM-DD"},
                        "value_date": {"type": ["string", "null"]},
                        "description": {"type": "string"},
                        "debit": {"type": ["number", "null"]},
                        "credit": {"type": ["number", "null"]},
                        "balance": {"type": ["number", "null"]},
                    },
                    "required": ["date", "description"],
                },
            },
            "notes": {"type": "string"},
        },
        "required": ["rows"],
    },
}

CACHE_PREFIX = "extracto:"


def _ask(client, img: bytes) -> dict:
    b64 = base64.standard_b64encode(img).decode()
    resp = client.messages.create(
        model=extract.MODEL,
        max_tokens=8000,
        tools=[STATEMENT_TOOL],
        tool_choice={"type": "tool", "name": STATEMENT_TOOL["name"]},
        messages=[{"role": "user", "content": [
            {"type": "image",
             "source": {"type": "base64", "media_type": "image/png", "data": b64}},
            {"type": "text", "text": PROMPT}]}],
    )
    return extract.answer_from_message(resp)


def _date(s):
    try:
        return datetime.strptime((s or "").strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _chains(page: dict, prev_balance) -> list:
    """Rows of one page that do not chain, as 'row n' strings. The first row
    chains from the previous page's last balance, or from SALDO INICIAL."""
    bad = []
    start = page.get("opening_balance")
    if start is None:
        start = page.get("carried_in")
    if start is None:
        start = prev_balance
    for i, r in enumerate(page.get("rows") or [], start=1):
        amt = (r.get("credit") or 0) - (r.get("debit") or 0)
        bal = r.get("balance")
        if bal is None:
            bad.append(f"linha {i}: sem saldo")
        elif start is not None and abs(round(start + amt, 2) - bal) > 0.01:
            bad.append(f"linha {i} ({r.get('date')} {r.get('description', '')[:30]}): "
                       f"{start:,.2f} {amt:+,.2f} = {start + amt:,.2f}, extracto diz {bal:,.2f}")
        if bal is not None:
            start = bal
    co = page.get("carried_out")
    if co is not None and start is not None and abs(co - start) > 0.01:
        bad.append(f"a transportar {co:,.2f} != ultimo saldo {start:,.2f}")
    return bad


def read_pages(path: str) -> list:
    """Every page's reading, from the cache or the model (page by page)."""
    cache = extract._load_cache()
    client = None
    pages, prev = [], None
    for i, img in enumerate(extract.pdf_to_images(path), start=1):
        label = f"{os.path.basename(path)}#p{i}"
        key = CACHE_PREFIX + extract._cache_key(img)
        page = cache.get(key)
        if page is not None:
            print(f"  {label} ja estava lida (cache)")
        else:
            if client is None:
                client = Anthropic(api_key=extract.get_api_key(), max_retries=5)
            readings = []
            for attempt in range(2):        # a second reading if the first does not chain
                print(f"  a ler o extracto {label}" + (" (2a leitura)" if attempt else "") + " ...")
                for tries in range(1, 6):
                    try:
                        readings.append(_ask(client, img))
                        break
                    except (AuthenticationError, PermissionDeniedError) as e:
                        raise SystemExit(f"\nChave API recusada ({type(e).__name__}).")
                    except Exception as e:
                        if tries == 5:
                            raise SystemExit(f"{label}: falhou 5 vezes ({e})")
                        time.sleep(15 * tries)
                if not _chains(readings[-1], prev):
                    break
            page = next((r for r in readings if not _chains(r, prev)), readings[0])
            cache[key] = page
            extract._save_cache(cache)
        page = dict(page)
        page["label"] = label
        pages.append(page)
        last = [r.get("balance") for r in page.get("rows") or [] if r.get("balance") is not None]
        if last:
            prev = last[-1]
    return pages


def _amount_from_balance(movs: list, pages: list):
    """
    BAI prints a long description OVER the Debito column: "Pagamento RUPE REF:
    60030260800393285-62" swallows "-529 100,00", "T T A PNEUS COMERC" eats
    "-3 500,01". The amount is then unreadable on the
    paper itself, but "Saldo apos movimento" is clean. A row that breaks the
    chain takes the amount the balances give (its balance minus the one
    before) when
      - no amount was read at all (the balance is the only reading), or
      - the NEXT row chains from this row's balance (so that balance is right).
    Anything else stays broken and check_balances stops the run.
    Every row changed here is printed: it must be visible in the log.
    """
    opening = next((p.get("opening_balance") for p in pages
                    if p.get("opening_balance") is not None), None)
    for i, m in enumerate(movs):
        prev = movs[i - 1].balance if i else opening
        if prev is None or m.balance is None:
            continue
        if abs(round(prev + m.montante, 2) - m.balance) <= 0.01:
            continue
        nxt = movs[i + 1] if i + 1 < len(movs) else None
        confirmed = (nxt is not None and nxt.balance is not None
                     and abs(round(m.balance + nxt.montante, 2) - nxt.balance) <= 0.01)
        if m.montante == 0 or confirmed:
            new = round(m.balance - prev, 2)
            print(f"  AVISO extracto linha {m.line_no} ({m.txn_date} {m.description[:40]}): "
                  f"valor lido {m.montante:+,.2f} -> {new:+,.2f} tirado do saldo "
                  f"({prev:,.2f} -> {m.balance:,.2f}); a descricao tapa o valor no papel")
            m.montante = new


def _apply_corrections(movs: list, path: str, pages: list):
    """
    config.STATEMENT_CORRECTIONS: a row's date checked on the paper, keyed by
    (month/file#page, date read, amount). The balance chain cannot catch a
    wrong DATE - a "Conta a Ordem - Ferramenta Fita Inox" row was read with
    the date of the row above it.
    Every change is printed.
    """
    fixes = getattr(__import__("config"), "STATEMENT_CORRECTIONS", {}) or {}
    if not fixes:
        return
    month = extract.month_of(path)
    # which page each movement came from, in reading order
    page_of = [p["label"] for p in pages for r in (p.get("rows") or []) if _date(r.get("date"))]
    for m, label in zip(movs, page_of):
        fix = fixes.get((f"{month}/{label}", str(m.txn_date), round(abs(m.montante), 2)))
        if fix and fix.get("date"):
            new = _date(fix["date"])
            print(f"  AVISO extracto {label} linha {m.line_no} ({m.description[:35]} "
                  f"{m.montante:+,.2f}): data {m.txn_date} -> {new} ({fix.get('note', 'papel')})")
            m.txn_date = new


def read(path: str) -> tuple:
    """-> (movements, account digits, problems). Same shape as the text
    readers; statement.read() adds check_balances on top."""
    from statement import Movement
    pages = read_pages(path)
    movs, problems, account = [], [], ""
    prev, line = None, 0
    for page in pages:
        if not account and page.get("account"):
            account = re.sub(r"\D", "", page["account"])
        for p in _chains(page, prev):
            problems.append(f"{page['label']} {p}")
        for r in page.get("rows") or []:
            line += 1
            d = _date(r.get("date"))
            if d is None:
                problems.append(f"{page['label']}: data ilegivel '{r.get('date')}' "
                                f"({r.get('description', '')[:30]})")
                continue
            amt = round((r.get("credit") or 0) - (r.get("debit") or 0), 2)
            # the model sometimes puts invisible joiners (U+2060) inside long references
            desc = re.sub(r"[​-‏⁠-⁯﻿]", "", r.get("description") or "").strip()
            movs.append(Movement(txn_date=d, description=desc,
                                 montante=amt, balance=r.get("balance"), line_no=line))
        last = [r.get("balance") for r in page.get("rows") or [] if r.get("balance") is not None]
        if last:
            prev = last[-1]
    _amount_from_balance(movs, pages)
    _apply_corrections(movs, path, pages)
    first = pages[0] if pages else {}
    if movs and first.get("opening_balance") is not None:
        expect = round(first["opening_balance"] + movs[0].montante, 2)
        if movs[0].balance is not None and abs(expect - movs[0].balance) > 0.01:
            problems.append(f"saldo inicial {first['opening_balance']:,.2f} nao fecha com a 1a linha")
    return movs, account, problems
