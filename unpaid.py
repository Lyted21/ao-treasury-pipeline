"""
unpaid.py — invoices not fully paid, and salaries not fully paid, as of the
latest month processed.

    python unpaid.py [--folder output] [--output output/unpaid_invoices.xlsx]
    python unpaid.py --company Demo --folder output/Demo
                        --output output/Demo/unpaid_invoices.xlsx

Reads every month folder under --folder ("4.Abr", "9.Set"...) and the batch
folders inside it (Bank01, Bank03, CAIXA...):

  invoices  every invoice of a BANK batch (read_invoices.xlsx of a folder that
            also has upload_filled.xlsx). Cash and socio batches are paid
            when booked, so they never owe anything.
  payments  every upload row of every month with that NIF + FACT_NUM: what the
            bank paid plus the retention held back. Invoices booked in CAIXA or
            SOCIOS count as paid in full.
  salaries  the payroll's net from reconciliation_summary.txt against the rows in
            3612 of that month's uploads, with a running balance (salaries are
            often paid the month after).
  to check  config.CHECK_LATER: booked pages with a question still open
            ("A verificar" sheet).

Rebuilt from scratch on every run: never edit the xlsx by hand, correct the
batches (PAGE_CORRECTIONS) and run again.
"""
import argparse
import csv
import glob
import os
import re
from datetime import datetime

import openpyxl
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

import config

MONTH_DIR = re.compile(r"^(\d{1,2})\.\w+$")
# the sheet name can have spaces ("3.Mar_Empresa_Mapa Remuneracoes_Enviado.xlsx")
NET_RE = re.compile(r"SALARIOS (.+?\.xlsx): .*?liquido(?: da folha)? ([\d,]+\.\d{2})")


def _month_folders(root: str) -> list:
    out = []
    for d in os.listdir(root):
        m = MONTH_DIR.match(d)
        # a month counts only if it holds at least one batch read by main.py
        if m and glob.glob(os.path.join(root, d, "*", "read_invoices.xlsx")):
            out.append((int(m.group(1)), d))
    return [d for _n, d in sorted(out)]


def _rows(path: str) -> list:
    """Rows of the first sheet with 'FACT_NUM' in its header, as dicts."""
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb["Extrato_Tesouraria"] if "Extrato_Tesouraria" in wb.sheetnames else wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    for i, r in enumerate(rows[:8]):
        if r and "FACT_NUM" in r:
            head = [str(h).strip() if h else "" for h in r]
            # not "has a date": an illegible invoice is a row with an amount only
            return [dict(zip(head, x)) for x in rows[i + 1:]
                    if x and any(v not in (None, "") for v in x)]
    return []


def _num(v) -> float:
    try:
        return round(float(v or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _key(nif, num) -> tuple:
    return (str(nif or "").strip(), re.sub(r"\s+", "", str(num or "")).upper())


def _date(v):
    return v.date() if isinstance(v, datetime) else v


def _names(root: str) -> dict:
    """NIF -> supplier name: registered suppliers, then the names read on new ones."""
    names = {}
    for path in glob.glob(os.path.join(root, "*", "*", "new_suppliers*.csv")):
        with open(path, encoding="utf-8-sig") as f:
            for r in csv.DictReader(f, delimiter=";"):
                if r.get("NIF") and r.get("NOME_LIDO"):
                    names.setdefault(r["NIF"].strip(), r["NOME_LIDO"].strip())
    for k, v in config.SUPPLIERS.items():
        if k.isdigit():
            names[k] = v["name"]
    return names


def _unmatched(path: str) -> set:
    """ORIGEM of the invoices reconcile.py could not pair with this statement."""
    if not os.path.exists(path):
        return set()
    with open(path, encoding="utf-8-sig") as f:
        return {r["ORIGEM"] for r in csv.DictReader(f, delimiter=";")
                if r.get("TIPO") == "FACTURA SEM MOVIMENTO"}


def collect(root: str):
    months = _month_folders(root)
    invoices, payments, salaries = [], {}, []
    for month in months:
        net, sheet, paid_3612 = None, "", 0.0
        for batch_dir in sorted(glob.glob(os.path.join(root, month, "*", ""))):
            batch = os.path.basename(os.path.dirname(batch_dir))
            read_path = os.path.join(batch_dir, "read_invoices.xlsx")
            upload_path = os.path.join(batch_dir, "upload_filled.xlsx")
            if not os.path.exists(read_path):
                continue
            # a bank batch is one that was reconciled: CAIXA/SOCIOS have an
            # upload sheet too (08/11), but no statement behind it
            is_bank = os.path.exists(os.path.join(batch_dir, "reconciliation.csv"))
            unmatched = _unmatched(os.path.join(batch_dir, "reconciliation.csv"))
            # retention of each invoice, from the journal: the uploads on the
            # new template (27/11) leave VALOR RET FORN blank
            journal_ret = {}
            for r in _rows(read_path):
                if r.get("FACT_NUM") and _num(r.get("VALOR RET FORN")):
                    journal_ret[_key(r.get("ENTID_NIF"), r.get("FACT_NUM"))] = _num(r.get("VALOR RET FORN"))
            ret_used = set()
            for r in _rows(read_path):
                total = _num(r.get("SAIDA"))
                if total <= 0:
                    continue          # credit notes and blank rows owe nothing
                if config.is_own_document(r.get("FACT_NUM"), r.get("DESCRICAO")):
                    continue          # our own sales document: nothing to pay
                if is_bank:
                    invoices.append({"mes": month, "lote": batch, "row": r, "total": total,
                                     "casada": r.get("ORIGEM") not in unmatched})
                else:
                    # booked in cash/socio: paid in full when it was booked
                    payments.setdefault(_key(r.get("ENTID_NIF"), r.get("FACT_NUM")), []).append(
                        (_date(r.get("DATA")), batch, total, 0.0, month))
            if not is_bank:
                continue
            for r in _rows(upload_path):
                if str(r.get("CONTA") or "") == config.ACC_SALARIES:
                    paid_3612 += _num(r.get("SAIDA"))
                if r.get("FACT_NUM"):
                    key = _key(r.get("ENTID_NIF"), r.get("FACT_NUM"))
                    ret = _num(r.get("VALOR RET FORN"))
                    # once per invoice (the old uploads carried it on PARCIAL
                    # rows too, two invoices paid by one transfer)
                    if not ret and key not in ret_used:
                        ret = journal_ret.get(key, 0.0)
                        ret_used.add(key)
                    payments.setdefault(key, []).append(
                        (_date(r.get("DATA")), batch, _num(r.get("SAIDA")), ret, month))
            summary = os.path.join(batch_dir, "reconciliation_summary.txt")
            if net is None and os.path.exists(summary):
                with open(summary, encoding="utf-8") as f:
                    m = NET_RE.search(f.read())
                if m:
                    sheet, net = m.group(1), _num(m.group(2).replace(",", ""))
        salaries.append({"mes": month, "folha": sheet, "liquido": net,
                         "pago": round(paid_3612, 2)})
    return months, invoices, payments, salaries


def pending(invoices: list, payments: dict) -> list:
    out, seen = [], set()
    for inv in invoices:
        r = inv["row"]
        key = _key(r.get("ENTID_NIF"), r.get("FACT_NUM"))
        if not key[1]:
            # No number: it cannot be followed in the uploads. Paired in its
            # own statement -> paid; otherwise nothing can have paid it.
            if inv["casada"]:
                continue
            key = ("", f"{inv['mes']}/{inv['lote']}/{r.get('ORIGEM')}")
        if key in seen:
            continue          # the same invoice filed in two batches
        seen.add(key)
        # paired or not, every upload row carrying this number counts: that
        # catches partial payments and invoices paid in a later month
        pays = payments.get(key, [])
        paid = round(sum(p[2] + p[3] for p in pays), 2)
        owed = round(inv["total"] - paid, 2)
        if owed <= config.VALUE_TOLERANCE:
            continue
        out.append({**inv, "pago": paid, "falta": owed, "pagamentos": pays,
                    "estado": "PARCIAL" if paid else "SEM PAGAMENTO"})
    return out


def to_check(root: str, months: list, names: dict) -> list:
    """config.CHECK_LATER pages of the months read, with their journal row."""
    out = []
    for key, note in config.CHECK_LATER.items():
        month, _, origin = key.partition("/")
        if month not in months:
            continue
        found = []
        for path in sorted(glob.glob(os.path.join(root, month, "*", "read_invoices.xlsx"))):
            batch = os.path.basename(os.path.dirname(path))
            found += [(batch, r) for r in _rows(path) if r.get("ORIGEM") == origin]
        for batch, r in found or [("", {})]:
            nif = str(r.get("ENTID_NIF") or "")
            out.append([month, batch or None, origin, names.get(nif, ""), nif or None,
                        r.get("FACT_NUM"), _date(r.get("FACT_DATA")), r.get("CONTA"),
                        _num(r.get("SAIDA")) or None,
                        note if found else f"{note} (pagina nao encontrada nos lotes)"])
    return out


def _sheet(ws, header: list, rows: list, money_cols: set, title: str):
    ws.append([title])
    ws["A1"].font = Font(bold=True, size=12)
    ws.append([])
    ws.append(header)
    for c in ws[3]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="305496")
    for r in rows:
        ws.append(r)
    for row in ws.iter_rows(min_row=4):
        for c in row:
            if c.column in money_cols:
                c.number_format = "#,##0.00"
    for i, h in enumerate(header, start=1):
        width = max([len(str(h))] + [len(str(r[i - 1])) for r in rows if r[i - 1] is not None])
        ws.column_dimensions[get_column_letter(i)].width = min(max(width + 2, 10), 60)
    ws.auto_filter.ref = f"A3:{get_column_letter(len(header))}{max(3, len(rows) + 3)}"
    ws.freeze_panes = "A4"


def main():
    ap = argparse.ArgumentParser(description="Facturas e salarios por pagar.")
    ap.add_argument("--folder", default="output", help="pasta com os meses (4.Abr, 9.Set...)")
    ap.add_argument("--output", default=os.path.join("output", "unpaid_invoices.xlsx"))
    ap.add_argument("--company", default=config.COMPANY,
                    help=f"empresa ({', '.join(config.COMPANIES)}); por omissao {config.COMPANY}")
    args = ap.parse_args()
    config.use_company(args.company)

    months, invoices, payments, salaries = collect(args.folder)
    if not months:
        raise SystemExit(f"Nao ha pastas de meses em '{args.folder}'")
    names = _names(args.folder)
    todo = pending(invoices, payments)
    latest = months[-1]
    numbers = [int(MONTH_DIR.match(m).group(1)) for m in months]
    gaps = [n for n in range(numbers[0], numbers[-1]) if n not in numbers]
    gap_note = (f" | meses sem dados em '{args.folder}': "
                f"{', '.join(str(n) for n in gaps)}" if gaps else "")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Facturas"
    header = ["ESTADO", "MES", "LOTE", "ORIGEM", "FORNECEDOR", "NIF", "FACT_NUM", "FACT_DATA",
              "FACT TIPO", "CONTA", "TOTAL_FACTURA", "PAGO", "FALTA", "PAGAMENTOS"]
    rows = []
    for p in sorted(todo, key=lambda p: (p["estado"], -p["falta"])):
        r = p["row"]
        nif = str(r.get("ENTID_NIF") or "")
        pays = "; ".join(f"{d} {b} {v:,.2f}" + (f" (+ret {ret:,.2f})" if ret else "")
                         for d, b, v, ret, _m in p["pagamentos"])
        rows.append([p["estado"], p["mes"], p["lote"], r.get("ORIGEM"), names.get(nif, ""),
                     nif or None, r.get("FACT_NUM"), _date(r.get("FACT_DATA")),
                     r.get("FACT TIPO"), r.get("CONTA"), p["total"], p["pago"],
                     p["falta"], pays or None])
    _sheet(ws, header, rows, {11, 12, 13},
           f"Facturas por pagar ate {latest} (meses lidos: {', '.join(months)}){gap_note}")

    ws2 = wb.create_sheet("Salarios")
    srows, running = [], 0.0
    for s in salaries:
        diff = round((s["liquido"] or 0) - s["pago"], 2) if s["liquido"] is not None else None
        if diff is not None:
            running = round(running + diff, 2)
        estado = ("SEM FOLHA" if diff is None else
                  "PAGO" if abs(diff) <= 1.0 else
                  "POR PAGAR" if diff > 0 else "PAGO A MAIS NO MES")
        srows.append([s["mes"], s["folha"] or None, s["liquido"], s["pago"], diff,
                      running if diff is not None else None, estado])
    _sheet(ws2, ["MES", "FOLHA", "LIQUIDO_FOLHA", "PAGO_3612_NO_MES", "DIFERENCA_MES",
                 "ACUMULADO", "ESTADO"], srows, {3, 4, 5, 6},
           f"Salarios ate {latest}: liquido da folha vs movimentos em "
           f"{config.ACC_SALARIES} (o salario de um mes paga-se muitas vezes no "
           f"seguinte){gap_note}")

    checks = to_check(args.folder, months, names)
    if checks:
        _sheet(wb.create_sheet("A verificar"),
               ["MES", "LOTE", "ORIGEM", "FORNECEDOR", "NIF", "FACT_NUM", "FACT_DATA",
                "CONTA", "VALOR", "NOTA"], checks, {9},
               "Lancadas, mas com uma pergunta em aberto (config.CHECK_LATER)")

    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    wb.save(args.output)

    by_state = {}
    for p in todo:
        n, v = by_state.get(p["estado"], (0, 0.0))
        by_state[p["estado"]] = (n + 1, v + p["falta"])
    print(f"Meses lidos: {', '.join(months)}{gap_note}")
    for st, (n, v) in sorted(by_state.items()):
        print(f"  {st:14} {n:3} factura(s)   faltam {v:,.2f}")
    for s in srows:
        if s[4] is not None and abs(s[4]) > 1.0:
            print(f"  salarios {s[0]}: folha {s[2]:,.2f}, pago em {config.ACC_SALARIES} "
                  f"{s[3]:,.2f}, diferenca {s[4]:+,.2f} (acumulado {s[5]:+,.2f})")
    if checks:
        print(f"  A VERIFICAR    {len(checks):3} pagina(s) com pergunta em aberto")
    print(f"-> {args.output}")


if __name__ == "__main__":
    main()
