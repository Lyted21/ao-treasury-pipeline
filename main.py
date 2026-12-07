#!/usr/bin/env python3
"""
main.py — the whole pipeline.

    python main.py invoices/                      # caixa, diario 20 (defaults)
    python main.py invoices/fornecedor.pdf        # just one file (all its pages)
    python main.py "invoices/FT-*.pdf"            # everything matching
    python main.py invoices/ --bank Bank01       # paid from that bank account
    python main.py invoices/ --journal 20
    python main.py --list                         # show the available banks/journals
    python main.py invoices/ --upload Upload_ExtratoTesouV26.3.xlsx
                                                  # escreve direito na folha de upload

Output:
    output/read_invoices.xlsx       your journal, with the new rows appended
    output/review.csv              the rows needing your eyes, and why
"""
import argparse
import glob
import os
import sys

import config
from classify import build_rows, find_supplier_rule
from extract import (apply_page_corrections, extract_from_pdf, get_api_key, month_of,
                     sanity_check)
from model import load_chart
import write_journal

TEMPLATE = "journal_template.xlsx"
OUT_XLSX = "output/read_invoices.xlsx"
OUT_REVIEW = "output/review.csv"


def list_options():
    chart = load_chart("chart_of_accounts.txt")
    print("\nBANCO_CX options (--bank):")
    for code, acct in config.BANK_MAP.items():
        print(f"  {code:<8} -> {acct:<6} {chart.get(acct, '?')}")
    print("\nDIARIO options (--journal):")
    for code, name in config.JOURNAL_MAP.items():
        print(f"  {code:<8} {name}")
    print()


def find_pdfs(target: str) -> list:
    """
    Accept any of:
      invoices/                 every pdf in the folder
      invoices/fornecedor.pdf   just that one file (all of its pages)
      "invoices/FT-*.pdf"       everything matching the pattern
    Every page of every file found is read - a single pdf holding 8 scanned
    invoices still produces 8 invoices.
    """
    if os.path.isfile(target):
        if not target.lower().endswith(".pdf"):
            sys.exit(f"'{target}' is not a PDF.")
        return [target]
    if os.path.isdir(target):
        return sorted(glob.glob(os.path.join(target, "*.pdf")))
    return sorted(p for p in glob.glob(target) if p.lower().endswith(".pdf"))


OUT_NEW_SUPPLIERS = "output/new_suppliers.csv"


def report_new_suppliers(rows):
    """
    Suppliers that are NOT in config.SUPPLIERS. When the line keywords find an
    account it is used, but the supplier still has to be registered: that is
    what protects its NIF from misreads and fixes its name. One line per
    supplier (by NIF, or by name when the NIF was not read). The same notice
    sits on the row itself (orange NIF cell, see write_journal.py).
    """
    import csv
    new = {}
    for r in rows:
        if not (r.unregistered_nif or r.unregistered_name):
            continue
        key = r.unregistered_nif or f"(sem NIF) {r.unregistered_name}"
        d = new.setdefault(key, {"nif": r.unregistered_nif or "(sem NIF)",
                                 "name": r.unregistered_name, "n": 0, "total": 0.0,
                                 "accounts": set(), "origins": []})
        d["n"] += 1
        d["total"] += r.cash_out or 0
        d["accounts"].add(r.account)
        d["origins"].append(r.origin)

    try:
        if not new:
            if os.path.exists(OUT_NEW_SUPPLIERS):
                os.remove(OUT_NEW_SUPPLIERS)      # never leave last run's list behind
            return
        with open(OUT_NEW_SUPPLIERS, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(["NIF", "NOME_LIDO", "FACTURAS", "VALOR", "CONTAS_USADAS",
                        "ORIGEM"])
            for d in sorted(new.values(), key=lambda d: -d["total"]):
                w.writerow([d["nif"], d["name"], d["n"], f"{d['total']:,.2f}",
                            "/".join(sorted(d["accounts"])), ", ".join(d["origins"])])
        saved = f"    -> {OUT_NEW_SUPPLIERS}"
    except PermissionError:
        # The journal is already written; a list open in Excel must not undo that.
        saved = (f"    (nao consegui escrever {OUT_NEW_SUPPLIERS} - esta aberto no "
                 f"Excel? a lista acima e a mesma)")

    print(f"\n{len(new)} FORNECEDOR(ES) NAO REGISTADO(S) - registar em "
          f"config.SUPPLIERS (celula NIF laranja no diario):")
    for d in sorted(new.values(), key=lambda d: -d["total"]):
        accounts = "/".join(sorted(d["accounts"]))
        how = (f"sem conta ({config.ACC_RECLASSIFY}, ver review.csv)"
               if accounts == config.ACC_RECLASSIFY
               else f"conta {accounts} pelas palavras-chave")
        print(f"    {d['nif']:<16} {d['name'][:34]:<34} {d['n']:>2} fact. "
              f"{d['total']:>14,.2f}  {how}")
    print(saved)


# --- the company's list of declared invoices (AGT, "Docto Deteccao Auto") ---
# One row per invoice the suppliers reported to the AGT for the buyer: the NIF
# there is the AGT's, never a misread. When a scanned invoice matches a row,
# that NIF goes on the invoice BEFORE it is classified, so a misread NIF still
# finds its supplier.

def _plain(s) -> str:
    import unicodedata
    s = unicodedata.normalize("NFKD", str(s or ""))
    return "".join(c for c in s if not unicodedata.combining(c)).upper()


def _ref(s) -> str:
    return "".join(str(s or "").upper().split())


def _ref_key(s) -> str:
    """
    The invoice number without its document type, so the list's
    'FR FR2626S2663N/36019' and the scan's 'FR2626S2663N/36019' compare equal,
    as do 'FT-FA 2026A/331' / 'FA 2026A/331' and 'VD-VDN 068/4194' /
    'VDN 068/4194'. A type is only stripped when digits or another type
    follow, so 'FRM 3TH2026/14' keeps its series.
    """
    import re
    types = r"(?:VDN|FR|FT|FA|FG|GF|NC|ND|RC|VD)"
    s = "".join(_plain(s).split())
    while True:
        t = re.sub(rf"^{types}-?(?=\d|{types}-?\d)", "", s)
        if t == s:
            return s
        s = t


def _as_date(v):
    from datetime import date, datetime
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(v).strip(), fmt).date()
        except ValueError:
            pass
    return None


def load_declared(path: str) -> tuple:
    """
    -> (NIF do contribuinte, periodo, [linhas])
    The header row is found by its titles, not by position, so a list with a
    column more or less still reads.
    """
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    buyer = str(rows[0][0] or "").strip() if rows else ""
    period = str(rows[1][0] or "").strip() if len(rows) > 1 else ""
    head_i = next((i for i, r in enumerate(rows)
                   if any(_plain(c) == "NIF" for c in r)
                   and any("NUMERO DO DOCUMENTO" in _plain(c) for c in r)), None)
    if head_i is None:
        sys.exit(f"'{path}': nao encontrei a linha de titulos (NIF / NUMERO DO DOCUMENTO)")
    head = [_plain(c) for c in rows[head_i]]

    def col(*names):
        for n in names:
            for j, h in enumerate(head):
                if h.startswith(n):
                    return j
        sys.exit(f"'{path}': falta a coluna {names[0]}")

    c_nif, c_name, c_type = col("NIF"), col("NOME"), col("TIPO DE DOC")
    c_date, c_num, c_val = col("DATA DO DOC"), col("NUMERO DO DOC"), col("VALOR DO DOC")
    out = []
    for i, r in enumerate(rows[head_i + 1:], start=head_i + 2):
        if not r or not r[c_nif]:
            continue
        try:
            value = round(float(r[c_val]), 2)
        except (TypeError, ValueError):
            continue
        out.append({"line": i, "nif": str(r[c_nif]).strip(), "name": str(r[c_name] or ""),
                    "type": str(r[c_type] or ""), "date": _as_date(r[c_date]),
                    "number": str(r[c_num] or ""), "value": value})
    return buyer, period, out


def match_declared(invs: list, declared: list) -> dict:
    """
    {id(inv): (linha da lista, como)}. Each side pairs once.
      1. same invoice number (document type ignored) and a total within 1%;
      2. same total and same date;
      3. same total, dates at most DECLARED_DAYS apart (a misread day);
      4. same total and the same supplier (NIF read, or the name), any date:
         the scan misread the date (07-01 read as 07-31, 2026 as 2025).
    A total that fits more than one row, or more than one invoice, is left
    alone: a wrong NIF is worse than no NIF.
    """
    from statement import _words
    out, used = {}, set()

    def free(d):
        return id(d) not in used

    def same_value(inv, d, tol=0.01):
        totals = {round(inv.total_gross or 0, 2),
                  round((inv.total_gross or 0) - (inv.retention or 0), 2)}
        return any(abs(t - d["value"]) <= tol for t in totals if t)

    def same_supplier(inv, d):
        if inv.supplier_nif and _ref(inv.supplier_nif) == _ref(d["nif"]):
            return True
        # the supplier we recognise (by a trading name, say a store's) has that NIF
        rule = find_supplier_rule(inv)
        if rule is not None and config.SUPPLIERS.get(_ref(d["nif"])) is rule:
            return True
        a, b = _words(inv.supplier_name or ""), _words(d["name"])
        return bool(a and b) and len(a & b) / min(len(a), len(b)) >= DECLARED_MIN_SHARED

    for inv in invs:
        ref = _ref_key(inv.doc_number)
        if not ref or "UNKNOWN" in ref:
            continue
        ds = [d for d in declared if free(d) and _ref_key(d["number"]) == ref
              and same_value(inv, d, tol=max(1.0, 0.01 * d["value"]))]
        if len(ds) == 1:
            out[id(inv)] = (ds[0], "numero")
            used.add(id(ds[0]))

    def date_ok(days):
        # Value and date say nothing about the supplier: a NIF we have registered
        # is not swapped for another on them alone. A 12,000.00 building
        # materials receipt (NIF fixed on paper) went to a pizzeria's 12,000.00
        # list row two days away and was booked as a meal.
        def fits(i, d):
            nif = _ref(i.supplier_nif or "")
            if nif in config.SUPPLIERS and nif != _ref(d["nif"]):
                return False
            return bool(i.doc_date and d["date"]
                        and abs((d["date"] - i.doc_date).days) <= days)
        return fits

    passes = (("valor+data", date_ok(0)),
              ("valor+data proxima", date_ok(DECLARED_DAYS)),
              ("valor+fornecedor", same_supplier))
    for how, fits in passes:
        for inv in invs:
            if id(inv) in out or not inv.total_gross:
                continue
            ds = [d for d in declared if free(d) and same_value(inv, d) and fits(inv, d)]
            if len(ds) != 1:
                continue
            rivals = [i for i in invs if id(i) not in out
                      and same_value(i, ds[0]) and fits(i, ds[0])]
            if len(rivals) == 1:
                out[id(inv)] = (ds[0], how)
                used.add(id(ds[0]))

    # 5. an invoice with no date or no number read (faded receipt): the exact
    # total, and at least one word of the supplier's name in common with the
    # list row (a faded receipt read "... GROSS" for a supplier the list calls
    # "... GROUP"). Only when exactly one row and one invoice fit.
    def illegible(i):
        return not i.doc_date or not _ref_key(i.doc_number) or "UNKNOWN" in _ref_key(i.doc_number)

    def word_shared(i, d):
        return bool(_words(i.supplier_name or "") & _words(d["name"])) or same_supplier(i, d)

    for inv in invs:
        if id(inv) in out or not inv.total_gross or not illegible(inv):
            continue
        ds = [d for d in declared if free(d) and same_value(inv, d) and word_shared(inv, d)]
        if len(ds) != 1:
            continue
        rivals = [i for i in invs if id(i) not in out and illegible(i)
                  and same_value(i, ds[0]) and word_shared(i, ds[0])]
        if len(rivals) == 1:
            out[id(inv)] = (ds[0], "valor+nome (ilegivel)")
            used.add(id(ds[0]))
    return out


DECLARED_DAYS = 3
DECLARED_MIN_SHARED = 0.6     # share of the shorter name's words, as in the transfers


def _use_list_values(inv, d, how, list_name):
    """
    An invoice paired with a row of the declared list takes the list's number
    and date (user, 08/11: "if you can match an invoice in the list you can
    use its values"). The list is what the supplier declared to the AGT; the
    scan is what we managed to read. What was read is kept in the notes.
    """
    notes = []
    if d["number"] and _ref_key(d["number"]) != _ref_key(inv.doc_number):
        notes.append(f"numero da lista ({list_name} linha {d['line']}, por {how}) "
                     f"- lido '{inv.doc_number or '(nada)'}'")
        inv._number_read = inv.doc_number
        inv.doc_number = d["number"]
    if d["date"] and d["date"] != inv.doc_date:
        notes.append(f"data da lista {d['date']:%d/%m/%Y} - lida "
                     f"'{inv.doc_date or '(nada)'}'")
        inv.doc_date = d["date"]
    if notes:
        print(f"   {inv.source_file:<16} {'; '.join(notes)}")
        inv._list_note = "; ".join(notes)


def declared_sheet(pairs, declared, invoice_rows, names, buyer, list_name,
                   paid_by_bank) -> tuple:
    """The comparison sheet: in both, only in the list, only in the PDF."""
    header = ["ESTADO", "COMO", "ORIGEM", "FORNECEDOR_LIDO", "NIF_NO_DIARIO",
              "FACTURA_LIDA", "DATA_LIDA", "VALOR_LIDO", "CONTA",
              "LINHA_LISTA", "NIF_LISTA", "NOME_LISTA", "FACTURA_LISTA",
              "DATA_LISTA", "VALOR_LISTA", "NOTA"]
    out = []
    if buyer != config.OUR_NIF:
        out.append([f"ATENCAO: lista do contribuinte {buyer}, nao da "
                    f"{config.OUR_NIF} - NIFs NAO usados"] + [""] * (len(header) - 1))
    seen = set()
    for inv, rows in invoice_rows:
        r = rows[0]
        d, how = pairs.get(id(inv), (None, ""))
        note = []
        if d:
            seen.add(id(d))
            if _ref_key(d["number"]) != _ref_key(inv.doc_number):
                note.append("numero diferente do lido")
            if abs(d["value"] - (inv.total_gross or 0)) > 0.01:
                note.append("valor diferente do lido")
            if d["date"] and inv.doc_date and d["date"] != inv.doc_date:
                note.append("data diferente da lida")
            nif_read = getattr(inv, "_nif_read", inv.supplier_nif) or ""
            if _ref(d["nif"]) != _ref(nif_read):
                note.append(f"NIF lido {nif_read or '(nenhum)'}")
        bank = paid_by_bank.get(_ref(r.invoice_number))
        if bank and bank != r.bank_cx:
            note.append(f"ja paga pelo banco {bank} - nao lancada")
        out.append(["NAS DUAS" if d else "SO NO PDF", how, r.origin,
                    names.get(id(inv), ""), r.entity_nif, inv.doc_number,
                    inv.doc_date, inv.total_gross, r.account,
                    d["line"] if d else "", d["nif"] if d else "",
                    d["name"] if d else "", d["number"] if d else "",
                    d["date"] if d else "", d["value"] if d else "",
                    "; ".join(note)])
    by_key = {_ref_key(k): v for k, v in paid_by_bank.items()}
    for d in declared:
        if id(d) in seen:
            continue
        bank = by_key.get(_ref_key(d["number"]))
        out.append(["SO NA LISTA", "", "", "", "", "", "", "", "",
                    d["line"], d["nif"], d["name"], d["number"], d["date"], d["value"],
                    f"paga pelo banco {bank} (emparelhada no extracto)" if bank
                    else "sem factura lida neste lote - falta o papel? outro lote?"])
    return (f"Lista {list_name}"[:31], header, out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("target", nargs="?", default="invoices",
                    help="a folder, ONE pdf file, or a pattern like 'invoices/FT-*.pdf'")
    ap.add_argument("--bank", dest="bank", default=config.DEFAULT_BANK_CX,
                    help="which bank/cash account paid these invoices")
    ap.add_argument("--journal", dest="journal", type=int, default=None,
                    help="which journal to book them in")
    ap.add_argument("--allow-duplicates", action="store_true",
                    help="book invoices even if their FACT_NUM is already in the journal")
    ap.add_argument("--no-cache", action="store_true", dest="no_cache",
                    help="ignora a cache e volta a ler tudo (so se mudares o "
                         "prompt de extraccao)")
    ap.add_argument("--upload", default=None,
                    help="livro de upload do Access: escreve as facturas em "
                         "Extrato_Tesouraria em vez de so o diario")
    ap.add_argument("--paid-by-bank", action="append", default=[], metavar="XLSX",
                    dest="paid_by_bank",
                    help="upload_filled.xlsx de um extracto ja reconciliado (pode "
                         "repetir): as facturas que la estao emparelhadas ja foram "
                         "pagas pelo banco e nao se lancam aqui outra vez")
    ap.add_argument("--declared-list", dest="declared", default=None, metavar="XLSX",
                    help="lista de facturas declaradas da empresa (AGT): o NIF de la "
                         "entra na factura que lhe corresponde, e o diario ganha uma "
                         "folha com o que esta so na lista / so no PDF")
    ap.add_argument("--list", action="store_true", help="show banks/journals and exit")
    ap.add_argument("--company", default=config.COMPANY,
                    help=f"empresa ({', '.join(config.COMPANIES)}); por omissao {config.COMPANY}")
    args = ap.parse_args()
    config.use_company(args.company)
    # a scanned name can carry any character (a Cyrillic letter in bank03.pdf);
    # the Windows console must not crash the run before the journal is written
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except AttributeError:
            pass

    if args.list:
        return list_options()

    if args.bank not in config.BANK_MAP:
        sys.exit(f"Unknown --bank '{args.bank}'. Options: {', '.join(config.BANK_MAP)}")
    if args.journal is None:
        args.journal = config.BANK_JOURNAL.get(args.bank, config.DEFAULT_JOURNAL)
    if args.journal not in config.JOURNAL_MAP:
        sys.exit(f"Unknown --journal '{args.journal}'. Options: {list(config.JOURNAL_MAP)}")
    import extract
    extract.use_cache(not args.no_cache)
    get_api_key()      # fails early with a clear message if the key is missing

    chart = load_chart("chart_of_accounts.txt")
    print(f"{len(chart)} PGC accounts loaded.")
    print(f"Booking to: BANCO_CX={args.bank} ({config.BANK_MAP[args.bank]})  "
          f"DIARIO={args.journal} ({config.JOURNAL_MAP[args.journal]})\n")

    files = find_pdfs(args.target)
    if not files:
        sys.exit(f"No PDFs found for '{args.target}'")
    if len(files) == 1:
        print(f"1 file: {os.path.basename(files[0])} (every page is read)\n")
    else:
        print(f"{len(files)} files to process\n")

    # references already booked, so a 1-character difference can be flagged
    known = write_journal.known_refs_by_supplier(TEMPLATE)

    # read everything first: the declared list pairs invoices one-to-one, so
    # it needs to see all of them before any is classified
    batches, ignored_pages = [], []
    for path in files:
        print(f"[{os.path.basename(path)}]")
        invs, ignored = apply_page_corrections(extract_from_pdf(path), month_of(path))
        batches.append((path, invs))
        ignored_pages.extend(ignored)

    # one invoice split over pages: the last page carries the total (the
    # journal keeps only that one), but the items are on all of them - a
    # hardware invoice had the materials on page 1 and only brushes on page 2.
    # Classify the last page with every page's lines.
    for _p, invs in batches:
        for group in write_journal.split_page_groups(
                invs, lambda i: i.doc_number, lambda i: i.source_file,
                lambda i: i.total_gross):
            group[-1].lines = [ln for inv in group for ln in inv.lines]

    declared, pairs, buyer = [], {}, ""
    if args.declared:
        if not os.path.exists(args.declared):
            sys.exit(f"Nao encontrei a lista '{args.declared}'")
        buyer, period, declared = load_declared(args.declared)
        pairs = match_declared([inv for _p, invs in batches for inv in invs], declared)
        print(f"\nLISTA {os.path.basename(args.declared)} (contribuinte {buyer}, "
              f"periodo {period}): {len(declared)} facturas, {len(pairs)} "
              f"correspondem as lidas")
        if buyer != config.OUR_NIF:
            print(f"   ATENCAO: a lista e do contribuinte {buyer}, nao da "
                  f"{config.OUR_NIF} - NAO uso os NIFs dela (so a folha de comparacao)")
        else:
            for _p, invs in batches:
                for inv in invs:
                    d, how = pairs.get(id(inv), (None, ""))
                    if d and d["nif"] != (inv.supplier_nif or "").strip():
                        print(f"   {inv.source_file:<16} NIF '{inv.supplier_nif or ''}' "
                              f"-> '{d['nif']}' ({d['name'][:30]}, por {how})")
                        inv._declared_note = (
                            f"NIF da lista declarada ({os.path.basename(args.declared)} "
                            f"linha {d['line']}, por {how}) - lido "
                            f"'{inv.supplier_nif or '(nada)'}'")
                        inv._nif_read = inv.supplier_nif
                        inv.supplier_nif = d["nif"]
                    if d:
                        _use_list_values(inv, d, how, os.path.basename(args.declared))
        print()

    all_rows, invoice_rows, names = [], [], {}
    for path, invs in batches:
        print(f"[{os.path.basename(path)}]")
        for inv in invs:
            refs = known.get((inv.supplier_nif or "").strip(), set())
            # build first: it converts "IVA incluido" prices to net, so the
            # arithmetic check below judges the corrected figures
            rows = build_rows(inv, chart, args.bank, args.journal, refs)
            problems = sanity_check(inv)
            if inv.supplier_nif and inv.doc_number:
                booked = next((r.invoice_number for r in rows if r.ref_comment),
                              inv.doc_number)
                known.setdefault(inv.supplier_nif.strip(), set()).add(
                    "".join(booked.upper().split()))
            for r in rows:
                if problems:
                    r.review_reason = " | ".join(
                        filter(None, [r.review_reason, "; ".join(problems)]))
                note = getattr(inv, "_declared_note", "")
                if note:            # blue NIF cell, like any NIF we filled in
                    r.nif_comment = "\n".join(filter(None, [r.nif_comment, note]))
                list_note = getattr(inv, "_list_note", "")
                # the number read, so --paid-by-bank and the duplicate check
                # still find it under the spelling an older upload carries
                r.number_read = getattr(inv, "_number_read", "")
                if list_note:       # blue FACT_NUM cell: number/date from the list
                    r.ref_comment = "\n".join(filter(None, [r.ref_comment, list_note]))
                    r.review_reason = " | ".join(filter(None, [r.review_reason, list_note]))
                page_note = getattr(inv, "_page_note", "")
                if page_note:
                    r.review_reason = " | ".join(filter(None, [r.review_reason, page_note]))
                if config.is_own_document(r.invoice_number, r.description):
                    # our own sales document: never a purchase. reconcile.py
                    # uses it only to confirm the inflow (-> 3731)
                    r.account = config.ACC_SALES_RECEIPTS
                    r.supplier_vat_account = ""
                    r.keywords_used = (f"documento de venda da {config.OUR_NAME} (serie "
                                       f"propria) -> nao e compra, so confirma um "
                                       f"recebimento ({config.ACC_SALES_RECEIPTS})")
                    r.review_reason = ("documento de venda nosso: nao se lanca, confirma "
                                       "a entrada no extracto")
            invoice_rows.append((inv, rows))
            names[id(inv)] = inv.supplier_name
            flag = "  <-- REVIEW" if any(r.needs_review for r in rows) else ""
            print(f"    {inv.supplier_name[:26]:26} {inv.doc_number[:19]:19} "
                  f"{inv.total_gross:>12,.2f} -> {len(rows)} row(s){flag}")
            for r in rows:
                print(f"        CONTA {r.account:<7} :  {r.keywords_used}")
            all_rows.extend(rows)

    paid_by_bank = {}
    for path in args.paid_by_bank:
        if not os.path.exists(path):
            sys.exit(f"Nao encontrei '{path}' (--paid-by-bank)")
        found = write_journal.refs_in_upload(path)
        print(f"{len(found)} facturas ja pagas pelo banco em {path}")
        paid_by_bank.update(found)

    extra = []
    if args.declared:
        name = os.path.splitext(os.path.basename(args.declared))[0]
        extra.append(declared_sheet(pairs, declared, invoice_rows, names, buyer,
                                    name, paid_by_bank))

    # pages that are not invoices: never booked, but named in review.csv
    not_invoices = []
    for inv, why in ignored_pages:
        r = build_rows(inv, chart, args.bank, args.journal)[0]
        r.skip_reason = f"IGNORADA: {why}"
        not_invoices.append(r)

    os.makedirs("output", exist_ok=True)
    written, flagged, skipped, blocked = write_journal.write(
        all_rows + not_invoices, TEMPLATE, OUT_XLSX, OUT_REVIEW, args.allow_duplicates,
        paid_by_bank, extra)
    if args.declared:
        st = [row[0] for row in extra[0][2]]
        print(f"folha '{extra[0][0]}': {st.count('NAS DUAS')} nas duas, "
              f"{st.count('SO NO PDF')} so no PDF, {st.count('SO NA LISTA')} so na lista")

    print(f"\n{written} rows written -> {OUT_XLSX}")
    if skipped:
        print(f"{len(skipped)} NAO LANCADAS (ver review.csv):")
        for r in skipped:
            print(f"    {r.origin:<16} {r.invoice_number:<24} {r.cash_out:>14,.2f}  "
                  f"{r.skip_reason}")
    if blocked:
        print(f"{len(blocked)} NOT BOOKED (value read as zero) - reprocess these:")
        for r in blocked:
            print(f"    {r.invoice_number}  {r.description[:44]}")
    print(f"{flagged} need review -> {OUT_REVIEW}  (yellow CONTA cells)")

    report_new_suppliers(all_rows)

    if args.upload:
        if not os.path.exists(args.upload):
            sys.exit(f"Nao encontrei o livro de upload '{args.upload}'")
        import write_upload
        # only what the journal booked: not the pages skipped as duplicates,
        # as already paid by the bank (--paid-by-bank) or as earlier pages
        left_out = {id(r) for r in list(blocked) + list(skipped)}
        booked = [r for r in all_rows if id(r) not in left_out]
        # a page with no value (terms page, cover sheet) has nothing to book
        empty = [r for r in booked if not (r.cash_out or r.cash_in)]
        booked = [r for r in booked if r.cash_out or r.cash_in]
        for r in empty:
            print(f"   fora do upload (sem valor): {r.origin} {r.description[:50]}")
        for r in booked:
            if r.txn_date is None:
                print(f"   SEM DATA - o Access recusa, completar a mao: {r.origin} "
                      f"{r.cash_out:,.2f} {r.description[:40]}")
        info = write_upload.write(booked, args.upload,
                                  "output/upload_filled.xlsx", chart)
        print(f"\n{info['written']} linhas -> output/upload_filled.xlsx")
        print(f"   folha '{info['sheet']}', linhas {info['first_row']} "
              f"a {info['last_row']}")
        for p in info["problems"][:10]:
            print(f"   {p}")


if __name__ == "__main__":
    main()
