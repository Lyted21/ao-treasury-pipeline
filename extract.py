"""
extract.py — turn a scanned invoice (PDF page or image) into an Invoice object.

Uses a vision model, which on your scans (faint thermal receipts, skewed pages,
"PAGO" stamps over the text) is far more reliable than classic OCR.

Requires:  pip install anthropic pymupdf

Your API key: put it in a file called  api_key.txt  next to this script
(just the key, nothing else). Or set the ANTHROPIC_API_KEY environment
variable if you prefer — the file wins if both exist.
"""
import base64
import hashlib
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

import fitz  # pymupdf
from anthropic import Anthropic, AuthenticationError, PermissionDeniedError

import config
from model import Invoice, LineItem

MODEL = "claude-sonnet-4-6"

EXTRACTION_PROMPT = """You are reading a scanned Angolan supplier invoice addressed to <BUYER> (NIF <BUYER_NIF>).

Extract the SUPPLIER's data (not <BUYER>'s — <BUYER> is the buyer).

Answer by calling the tool "registar_factura" with what you read. Do not write
any explanation or working out - put everything in the tool call. If a value is
genuinely unreadable, leave it null and say so in "notes".

The fields:

{
  "supplier_name": string,
  "supplier_nif": string or null,
  "doc_number": string,          // e.g. "FT FA12026/114", "FR VD.2026/359"
  "doc_type": string,            // "FT" = fatura, "FR" = fatura/recibo, "RC" = recibo
  "doc_date": "YYYY-MM-DD",
  "currency": string,            // usually "AKZ"
  "lines": [
    {"description": string, "quantity": number, "unit_price": number,
     "amount": number,           // line total NET of VAT
     "vat_rate": number}         // 14, 7, 5 or 0
  ],
  "vat_summary": [               // the "Resumo IVA" table, if the invoice prints one
    {"rate": number,             // 14, 7, 5 or 0
     "net": number,              // "Valor s/IVA"
     "vat": number,              // "Valor IVA"
     "gross": number}            // "Valor c/IVA"
  ],
  "total_net": number,           // "Mercadoria/Serviços" / incidência
  "total_vat": number,           // "IVA" / "Total IVA"
  "total_gross": number,         // "Total (AKZ)"
  "retention": number,           // "Retenção", 0 if absent
  "paid": boolean,               // true if "PAGO" stamp, or doc_type is FR
  "notes": string                // anything unclear or unreadable
}

CRITICAL RULES:
- THE "RESUMO IVA" TABLE IS THE AUTHORITY. Many Angolan invoices print a small
  table at the foot with one row per VAT rate and the columns
  "Taxa | Valor s/IVA | Valor IVA | Valor c/IVA" (sometimes headed "Quadro
  Resumo de Impostos" with "Incid./Qtd."). When it is there, read EVERY row of
  it into "vat_summary" and take the three totals from it - never from adding
  up the line items, and never by eye. Read every cell carefully, one digit at
  a time, but do that silently: the reasoning must NOT appear in your answer.
  If the table is not there, leave "vat_summary" empty.
- Angolan number format: "56 984,38" and "75.332,00" both mean 56984.38 / 75332.00.
  The comma is the DECIMAL separator. Never mis-parse this.
- If the invoice has SEVERAL VAT RATES, every line must carry its own correct
  vat_rate. Do not average them or collapse them.
- EVERY line MUST carry its own "amount" (the line total, net of VAT). If the
  printed line shows only quantity and unit price, multiply them yourself and
  put the result in "amount". Returning 0 or null for a line whose price is
  printed on the paper is a FAILURE - read it again.
- The line amounts must add up to "total_net". If they do not, you have misread
  a line: re-read it before answering.
- If a value is genuinely unreadable, use null and explain in "notes".
  NEVER guess a number. A flagged blank is fine; a wrong number is not.
- Ignore stamps, handwriting and signatures unless they carry the payment date.
"""



# ---------------------------------------------------------------------------
# The model returns the invoice by CALLING THIS TOOL, not by writing JSON in a
# message. The API validates the shape, so "I'll carefully read each field..."
# can never reach the parser again.
# ---------------------------------------------------------------------------
INVOICE_TOOL = {
    "name": "registar_factura",
    "description": "Register the data read off one scanned supplier invoice.",
    "input_schema": {
        "type": "object",
        "properties": {
            "supplier_name": {"type": "string"},
            "supplier_nif": {"type": ["string", "null"]},
            "doc_number": {"type": "string"},
            "doc_type": {"type": "string",
                         "description": "FT, FR, RC, PP (pro-forma)..."},
            "doc_date": {"type": ["string", "null"],
                         "description": "YYYY-MM-DD"},
            "currency": {"type": "string"},
            "lines": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "description": {"type": "string"},
                        "quantity": {"type": ["number", "null"]},
                        "unit_price": {"type": ["number", "null"]},
                        "amount": {"type": ["number", "null"],
                                   "description": "line total NET of VAT"},
                        "vat_rate": {"type": ["number", "null"]},
                    },
                    "required": ["description"],
                },
            },
            "vat_summary": {
                "type": "array",
                "description": "the Resumo IVA / Quadro Resumo de Impostos table",
                "items": {
                    "type": "object",
                    "properties": {
                        "rate": {"type": "number"},
                        "net": {"type": "number"},
                        "vat": {"type": "number"},
                        "gross": {"type": "number"},
                    },
                    "required": ["rate"],
                },
            },
            "total_net": {"type": ["number", "null"]},
            "total_vat": {"type": ["number", "null"]},
            "total_gross": {"type": ["number", "null"]},
            "retention": {"type": ["number", "null"]},
            "paid": {"type": "boolean"},
            "notes": {"type": "string"},
        },
        "required": ["supplier_name", "doc_number", "lines"],
    },
}


def get_api_key() -> str:
    """
    Find the key without fighting Windows environment variables.
    1. api_key.txt sitting next to this script  (simplest, survives reboots)
    2. the ANTHROPIC_API_KEY environment variable
    """
    key_file = Path(__file__).parent / "api_key.txt"
    if key_file.exists():
        key = key_file.read_text(encoding="utf-8-sig").strip()
        if key:
            return key

    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if key:
        return key

    raise SystemExit(
        "\nNo API key found.\n\n"
        "Easiest fix: create a file called  api_key.txt  in this folder,\n"
        "paste your key into it (just the key, nothing else), and save.\n"
        "Get a key at https://console.anthropic.com\n"
    )


def pdf_to_images(pdf_path: str, dpi: int = 200) -> list:
    """Rasterize each PDF page to PNG bytes."""
    doc = fitz.open(pdf_path)
    pages = []
    for page in doc:
        pix = page.get_pixmap(dpi=dpi)
        pages.append(pix.tobytes("png"))
    doc.close()
    return pages


def _clean_nif(value):
    """'AO5999100017' -> '5999100017'. Only the prefixes in config.NIF_PREFIXES."""
    nif = (value or "").strip().replace(" ", "")
    if not nif:
        return None
    for p in config.NIF_PREFIXES:
        p = p.upper()
        if nif.upper().startswith(p) and len(nif) > len(p):
            return nif[len(p):]
    return nif


def _parse_date(s):
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def _json_slice(raw: str) -> str:
    """Keep only the JSON object, whatever the model put around it."""
    raw = raw.replace("```json", "").replace("```", "").strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        return raw[start:end + 1]
    return raw


def extraction_prompt() -> str:
    """The prompt names the BUYER, so it follows config.use_company()."""
    return (EXTRACTION_PROMPT
            .replace("<BUYER_NIF>", config.OUR_NIF)
            .replace("<BUYER>", config.OUR_NAME))


def request_params(b64: str, prompt: str = None) -> dict:
    """
    The request for one page. Shared by the page-by-page read (_ask) and by
    batch_read.py, so both always send exactly the same thing.
    Asks for the invoice as a TOOL CALL: tool_choice forces the model to answer
    by filling in the schema, so there is no prose to trip over.
    """
    prompt = prompt or extraction_prompt()
    return dict(
        model=MODEL,
        max_tokens=4000,
        tools=[INVOICE_TOOL],
        tool_choice={"type": "tool", "name": INVOICE_TOOL["name"]},
        messages=[{
            "role": "user",
            "content": [
                {"type": "image",
                 "source": {"type": "base64", "media_type": "image/png", "data": b64}},
                {"type": "text", "text": prompt},
            ],
        }],
    )


def answer_from_message(resp) -> dict:
    """The tool call's input. Falls back to reading JSON out of a text reply
    if a future model ever answers that way."""
    for block in resp.content:
        if block.type == "tool_use" and isinstance(block.input, dict):
            return block.input

    raw = "".join(b.text for b in resp.content if b.type == "text")
    return json.loads(_json_slice(raw))


def _ask(client: Anthropic, b64: str, prompt: str) -> dict:
    return answer_from_message(client.messages.create(**request_params(b64, prompt)))


def extract_invoice(image_bytes: bytes, source_file: str, client: Anthropic) -> Invoice:
    """Send one invoice image to the vision model and parse the result."""
    b64 = base64.standard_b64encode(image_bytes).decode()

    try:
        d = _ask(client, b64, extraction_prompt())
    except (json.JSONDecodeError, ValueError) as e:
        raise ValueError(f"Could not read {source_file}: {e}")
    return invoice_from_answer(d, source_file)


def invoice_from_answer(d: dict, source_file: str) -> Invoice:
    """Turn the model's answer into an Invoice: lines, Resumo IVA, totals, NIF."""
    lines = []
    for l in (d.get("lines") or []):
        qty = l.get("quantity") or 1.0
        unit = l.get("unit_price") or 0.0
        amount = l.get("amount") or 0.0
        # the model sometimes returns the line total as null/0 even though the
        # price is printed. Rebuild it instead of booking a worthless row.
        if not amount and unit:
            amount = round(qty * unit, 2)
        lines.append(LineItem(
            description=(l.get("description") or "").strip(),
            quantity=qty,
            unit_price=unit,
            amount=amount,
            vat_rate=l.get("vat_rate") or 0.0,
        ))

    # last resort: one legible line, unreadable amount, but a usable net total
    if lines and not any(l.amount for l in lines) and (d.get("total_net") or 0):
        if len(lines) == 1:
            lines[0].amount = float(d["total_net"])

    summary = []
    for s in (d.get("vat_summary") or []):
        try:
            summary.append({
                "rate": float(s.get("rate") or 0),
                "net": float(s.get("net") or 0),
                "vat": float(s.get("vat") or 0),
                "gross": float(s.get("gross") or 0),
            })
        except (TypeError, ValueError):
            continue

    total_net = d.get("total_net") or 0.0
    total_vat = d.get("total_vat") or 0.0
    total_gross = d.get("total_gross") or 0.0

    # The Resumo IVA table reconciles the invoice with itself, so when it is
    # present it wins over anything else we read.
    if summary:
        s_net = round(sum(s["net"] for s in summary), 2)
        s_vat = round(sum(s["vat"] for s in summary), 2)
        s_gross = round(sum(s["gross"] for s in summary), 2)
        if s_net:
            total_net = s_net
        if s_vat:
            total_vat = s_vat
        if s_gross:
            total_gross = s_gross
    # No summary table: if the totals do not reconcile, the IVA is the value we
    # trust least - two totals are printed big, the IVA often is not.
    elif total_gross and total_net and abs(total_net + total_vat - total_gross) > 1.0:
        total_vat = round(total_gross - total_net, 2)

    return Invoice(
        source_file=source_file,
        supplier_name=(d.get("supplier_name") or "").strip(),
        supplier_nif=_clean_nif(d.get("supplier_nif")),
        doc_number=(d.get("doc_number") or "").strip(),
        doc_type=(d.get("doc_type") or "").strip(),
        doc_date=_parse_date(d.get("doc_date")),
        currency=d.get("currency") or "AKZ",
        lines=lines,
        vat_summary=summary,
        total_net=total_net,
        total_vat=total_vat,
        total_gross=total_gross,
        retention=d.get("retention") or 0.0,
        paid=bool(d.get("paid")),
        notes=d.get("notes") or "",
    )


CACHE_PATH = os.path.join("output", "extraction_cache.json")
_USE_CACHE = True


def use_cache(enabled: bool):
    global _USE_CACHE
    _USE_CACHE = enabled


def _load_cache() -> dict:
    if not _USE_CACHE or not os.path.exists(CACHE_PATH):
        return {}
    try:
        with open(CACHE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}          # a corrupt cache is no reason to stop


def _save_cache(cache: dict):
    if not _USE_CACHE:
        return
    os.makedirs(os.path.dirname(CACHE_PATH) or ".", exist_ok=True)
    tmp = CACHE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)
    os.replace(tmp, CACHE_PATH)     # never leaves the cache half-written


def _cache_key(img: bytes) -> str:
    """
    The page image decides the key. Same scan -> same reading, so a page is
    only paid for ONCE, however many times you run again.
    A new or corrected scan changes the bytes and is read again.
    """
    h = hashlib.sha256(img).hexdigest()[:32]
    return f"{MODEL}:{h}"


def _to_dict(inv: Invoice) -> dict:
    d = dict(inv.__dict__)
    d["lines"] = [dict(l.__dict__) for l in inv.lines]
    d["doc_date"] = inv.doc_date.isoformat() if inv.doc_date else None
    return d


def _from_dict(d: dict) -> Invoice:
    d = dict(d)
    d["lines"] = [LineItem(**l) for l in d.get("lines", [])]
    d["doc_date"] = _parse_date(d.get("doc_date"))
    return Invoice(**d)


def extract_from_pdf(pdf_path: str) -> list:
    """
    Extract EVERY page of a PDF as a separate invoice, riding out server
    trouble. One page that will not go through is skipped and named at the
    end - it never kills the whole batch.
    """
    cache = _load_cache()
    client = None
    invoices, read_count, saved_pages = [], 0, 0

    for i, img in enumerate(pdf_to_images(pdf_path), start=1):
        label = f"{os.path.basename(pdf_path)}#p{i}"
        key = _cache_key(img)

        if key in cache:
            try:
                inv = _from_dict(cache[key])
                inv.source_file = label
                invoices.append(inv)
                saved_pages += 1
                print(f"  {label} ja estava lida (cache)")
                continue
            except (TypeError, KeyError):
                del cache[key]          # formato antigo: le outra vez

        if client is None:                # only ask for the key if it is really needed
            client = Anthropic(api_key=get_api_key(), max_retries=5)
        print(f"  reading {label} ...")
        for attempt in range(1, 6):
            try:
                inv = extract_invoice(img, label, client)
                invoices.append(inv)
                cache[key] = _to_dict(inv)
                _save_cache(cache)       # save after every page: Ctrl-C loses nothing
                read_count += 1
                break
            except (AuthenticationError, PermissionDeniedError) as e:
                # a bad key never recovers: retrying every page only burns hours
                raise SystemExit(
                    f"\nChave API recusada ({type(e).__name__}).\n"
                    "Verifique o ficheiro api_key.txt (so a chave, uma linha, sem aspas)\n"
                    "ou a variavel ANTHROPIC_API_KEY. O que ja foi lido esta na cache.\n")
            except ValueError as e:
                # a formatting problem: waiting a minute does not help it
                print(f"    FALHOU a leitura de {label}: {e}")
                print(f"    -> salta {label}; volta a correr so este ficheiro")
                break
            except Exception as e:
                if attempt == 5:
                    print(f"    FALHOU depois de 5 tentativas: {e}")
                    print(f"    -> salta {label}; volta a correr mais tarde "
                          f"so para este ficheiro")
                    break
                wait = 15 * attempt
                print(f"    erro do servidor (tentativa {attempt}/5) - "
                      f"espero {wait}s e tento de novo...")
                time.sleep(wait)

    if saved_pages:
        print(f"  ({read_count} pagina(s) lida(s), {saved_pages} vinda(s) da cache)")
    return invoices


def month_of(path: str) -> str:
    """'invoices/Demo/4.Abr/bank01.pdf' -> '4.Abr': the month part of a
    correction key. The nearest folder named like '4.Abr' wins, so a deeper
    tree ('Demo/4.Abr/Bancos/Bank03/Documentacao/DC.pdf') works too;
    with none, the PDF's own folder (as before)."""
    parts = os.path.normpath(os.path.abspath(path)).split(os.sep)[:-1]
    for part in reversed(parts):
        if re.fullmatch(r"\d{1,2}\.[A-Za-z]+", part):
            return part
    return parts[-1] if parts else ""


def apply_page_corrections(invoices: list, month: str = None) -> tuple:
    """
    Apply config.PAGE_CORRECTIONS after the read, never inside the cache.
    -> (invoices to book, [(invoice, reason)] of pages that are not invoices)
    """
    kept, ignored = [], []
    for inv in invoices:
        fix = config.page_fix(inv.source_file, month)
        if not fix:
            kept.append(inv)
        elif fix.get("skip"):
            ignored.append((inv, fix["skip"]))
        else:
            for field in ("total_gross", "total_net", "total_vat"):
                if field in fix:
                    setattr(inv, field, fix[field])
            if "doc_date" in fix:
                inv.doc_date = _parse_date(fix["doc_date"])
            if "supplier_nif" in fix:
                inv.supplier_nif = fix["supplier_nif"]
            if "lines" in fix:
                inv.lines = [LineItem(description=d, amount=a) for d, a in fix["lines"]]
            inv._page_note = fix.get("note", "")
            kept.append(inv)
    return kept, ignored


def sanity_check(inv: Invoice) -> list:
    """Arithmetic checks. Catches OCR digit errors before they reach the ledger."""
    problems = []
    if inv.total_gross and inv.total_net:
        expected = inv.total_net + inv.total_vat
        # a retention paid by the client is already out of the printed total
        if (abs(expected - inv.total_gross) > 1.0       # 1 AKZ rounding tolerance
                and abs(expected - (inv.retention or 0.0) - inv.total_gross) > 1.0):
            problems.append(
                f"totals don't add up: {inv.total_net} + {inv.total_vat} "
                f"= {expected} but invoice says {inv.total_gross}")
    # On an "IVA incluido" receipt the printed line prices contain the VAT, so
    # they are MEANT to sum to the gross. That is not a misread - skip it.
    vat_included = "IVA-incluido" in (inv.notes or "")
    if inv.lines and not vat_included:
        line_sum = sum(l.amount for l in inv.lines)
        if inv.total_net and abs(line_sum - inv.total_net) > 1.0:
            problems.append(
                f"line items sum to {line_sum} but net total is {inv.total_net}")
    for s in inv.vat_summary:
        expected = round(s["net"] * s["rate"] / 100.0, 2)
        if s["vat"] and abs(expected - s["vat"]) > 1.0:
            problems.append(
                f"resumo IVA: {s['net']:,.2f} a {s['rate']:g}% dava "
                f"{expected:,.2f} mas a factura diz {s['vat']:,.2f}")
        if s["gross"] and abs(s["net"] + s["vat"] - s["gross"]) > 1.0:
            problems.append(
                f"resumo IVA {s['rate']:g}%: {s['net']:,.2f} + {s['vat']:,.2f} "
                f"!= {s['gross']:,.2f}")
    if not inv.supplier_nif:
        problems.append("supplier NIF not readable")
    if not inv.doc_date:
        problems.append("invoice date not readable")
    return problems
