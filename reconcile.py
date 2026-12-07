#!/usr/bin/env python3
"""
reconcile.py — bank statement -> the Access upload sheet.

    python reconcile.py EXTRATO_ABRIL.pdf --invoices invoices/
    python reconcile.py EXTRATO_ABRIL.pdf --invoices-xlsx output/read_invoices.xlsx
    python reconcile.py EXTRATO_ABRIL.pdf                 # statement only
    python reconcile.py EXTRATO_ABRIL.pdf --upload Upload_ExtratoTesouV26.3.xlsx
    python reconcile.py EXTRATO_ABRIL.pdf --read-only        # writes nothing
    python reconcile.py bank01.pdf --other-account bank02.pdf   # transfers between our accounts

Every movement on the statement becomes a row, so the sheet is complete by
construction. Charges, internal transfers and cash withdrawals get their
account from the bank's own wording; everything else lands in 4811 waiting
for its invoice, which is what the matching step will fill in.
"""
import argparse
import csv
import os
import sys
from datetime import date, timedelta

import config
import extract
import match
import statement
import write_upload
from model import load_chart

TEMPLATE = write_upload.TEMPLATE
OUT_XLSX = "output/upload_filled.xlsx"
OUT_CSV = "output/reconciliation.csv"
OUT_TXT = "output/reconciliation_summary.txt"


def load_invoice_rows(args, chart, bank, journal):
    """Invoices coming from a journal already made, or read now from the PDFs."""
    if args.invoices_xlsx:
        from load_invoices import load
        invoices = load(args.invoices_xlsx)
        print(f"{len(invoices)} facturas lidas de {args.invoices_xlsx}")
        return invoices
    if not args.invoices:
        return []
    import extract as _extract
    _extract.use_cache(not getattr(args, "no_cache", False))
    from classify import build_rows
    from extract import apply_page_corrections, extract_from_pdf, month_of, sanity_check
    import glob
    target = args.invoices
    pdfs = ([target] if os.path.isfile(target)
            else sorted(glob.glob(os.path.join(target, "*.pdf"))))
    if not pdfs:
        sys.exit(f"Sem PDFs em '{target}'")
    invoices = []
    for p in pdfs:
        print(f"[{os.path.basename(p)}]")
        for inv in apply_page_corrections(extract_from_pdf(p), month_of(p))[0]:
            rs = build_rows(inv, chart, bank, journal)
            problems = sanity_check(inv)
            for r in rs:
                if problems:
                    r.review_reason = " | ".join(
                        filter(None, [r.review_reason, "; ".join(problems)]))
            invoices.extend(rs)
    print(f"{len(invoices)} facturas lidas")
    return invoices


def warn_dates_outside(invoices, movs) -> int:
    """
    An invoice dated outside the statement's own window can never match, so
    it quietly becomes a "factura sem movimento" and looks like a cash
    payment. Page 11 of May was read as 2024-06-10 against a May 2026
    statement: there WAS a movement for its exact value, but the invoice was
    two years away and never became a candidate.

    A misread year is far more likely than a two-year-old invoice being paid
    now, so say so on the row instead of letting it fail in silence.
    """
    if not movs or not invoices:
        return 0
    first = min(m.txn_date for m in movs)
    last = max(m.txn_date for m in movs)
    # match._janela accepts a payment from DIAS_ANTES before the invoice date
    # to DAYS_AFTER after it, so an invoice date can sit anywhere from
    # DIAS_DEPOIS before the payment to DIAS_ANTES after it.
    period_start = first - timedelta(days=config.DAYS_AFTER)
    end_pos = last + timedelta(days=config.DAYS_BEFORE)
    n = 0
    for f in invoices:
        if not f.txn_date or period_start <= f.txn_date <= end_pos:
            continue
        note = (f"data da factura {f.txn_date} esta fora do periodo que este "
                f"extracto consegue emparelhar ({period_start} a {end_pos}) - "
                f"ano mal lido? NUNCA vai emparelhar assim - CONFIRMAR")
        f.review_reason = " | ".join(filter(None, [f.review_reason, note]))
        n += 1
    return n


def write_summary(path, summary):
    """
    The terminal report, as a plain text file.

    It lives apart from the CSV on purpose. The report is columns of aligned
    numbers meant to be READ; a spreadsheet cell destroys that alignment and
    the report destroys the spreadsheet. One file per job.

    Written even when the statement fails to balance, because that is exactly
    the run whose reason you want to read again tomorrow.
    """
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(str(b) for b in summary).strip() + "\n")


def write_reconciliation(path, summary, rows=(), free_invoices=(),
                          first_row=None):
    """The rows to act on: one table, no preamble, straight into Excel."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["TIPO", "LINHA_EXCEL", "ORIGEM", "DATA", "DESCRICAO",
                    "VALOR", "FACTURA", "CONTA", "METODO", "PORQUE_REVER"])
        for i, r in enumerate(rows):
            if r.needs_review:
                w.writerow(["LINHA",
                            "" if first_row is None else first_row + i,
                            r.origin, r.txn_date, r.description,
                            f"{r.cash_out or r.cash_in:,.2f}", r.invoice_number, r.account,
                            r.keywords_used, r.review_reason])
        for leftover_inv in sorted(free_invoices, key=lambda r: (r.txn_date or date.min, r.description)):
            w.writerow(["FACTURA SEM MOVIMENTO", "-", leftover_inv.origin, leftover_inv.txn_date,
                        leftover_inv.description, f"{leftover_inv.cash_out:,.2f}", leftover_inv.invoice_number, leftover_inv.account,
                        "-",
                        "nao encontrei este valor no extracto - paga em caixa, "
                        "noutra conta, ou noutro mes"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("statement_pdf", help="o PDF do extracto bancario")
    ap.add_argument("--bank", dest="bank", default=None,
                    help="so se a conta do extracto nao estiver em config.ACCOUNT_NUMBERS")
    ap.add_argument("--journal", dest="journal", type=int, default=config.DEFAULT_JOURNAL)
    ap.add_argument("--upload", default=TEMPLATE, help="o livro de upload a copiar")
    ap.add_argument("--output", dest="output", default=OUT_XLSX)
    ap.add_argument("--invoices", dest="invoices", default=None,
                    help="pasta (ou pdf) de facturas para ler e emparelhar")
    ap.add_argument("--invoices-xlsx", default=None, dest="invoices_xlsx",
                    help="um diario ja produzido, para emparelhar sem voltar a ler os PDFs")
    ap.add_argument("--no-cache", action="store_true", dest="no_cache",
                    help="ignora a cache das facturas e volta a ler tudo")
    ap.add_argument("--salaries", action="append", default=[], metavar="XLSX",
                    help="folha de salarios do mes (pode repetir): se um conjunto de "
                         "transferencias somar o liquido, vao para 3612")
    ap.add_argument("--other-account", action="append", default=[], metavar="PDF",
                    dest="other_statements",
                    help="extracto de OUTRA conta nossa do mesmo mes (pode repetir): "
                         "as transferencias entre as duas lancam-se uma vez so, no "
                         "extracto que paga, contra a conta do banco que recebe")
    ap.add_argument("--withheld", action="append", default=[], metavar="XLSX",
                    dest="withheld_uploads",
                    help="upload ja feito (outra conta, mes anterior; pode repetir) cujas "
                         "retencoes (6,5%%, IPU) um 'Pagamento RUPE' deste extracto pode pagar")
    ap.add_argument("--until", default=None, dest="until", metavar="YYYY-MM-DD",
                    help="deixa de fora os movimentos depois desta data, quando o "
                         "extracto entra no mes seguinte e esse dia ja vai no "
                         "extracto desse mes")
    ap.add_argument("--read-only", action="store_true", dest="read_only",
                    help="le e valida, nao escreve o livro")
    ap.add_argument("--company", default=config.COMPANY,
                    help=f"empresa ({', '.join(config.COMPANIES)}); por omissao {config.COMPANY}")
    args = ap.parse_args()
    config.use_company(args.company)

    if not os.path.exists(args.statement_pdf):
        sys.exit(f"Nao encontrei '{args.statement_pdf}'")
    if args.journal not in config.JOURNAL_MAP:
        sys.exit(f"--journal {args.journal} desconhecido. Opcoes: {list(config.JOURNAL_MAP)}")

    # Everything the run says goes through diz(): on screen AND into the file,
    # so the two can never drift apart.
    summary = []

    def say(text=""):
        print(text)
        summary.append(text)

    chart = load_chart("chart_of_accounts.txt")
    movs, bank, problems = statement.read(args.statement_pdf, args.bank)

    if not bank:
        sys.exit("Nao sei de que conta e este extracto. Usa --bank Bank01 "
                 "ou acrescenta o numero da conta a config.ACCOUNT_NUMBERS.")

    if not movs:
        sys.exit(f"Nao li nenhum movimento em '{args.statement_pdf}' - este banco "
                 f"tem leitor? ({'; '.join(problems)})")

    opening = statement.opening_balance(movs)
    cash_ins = [m for m in movs if m.montante > 0]
    cash_outs = [m for m in movs if m.montante < 0]

    say(f"\nextracto: {os.path.basename(args.statement_pdf)}")
    say(f"{len(movs)} movimentos  {movs[0].txn_date} a {movs[-1].txn_date}")
    say(f"BANCO_CX={bank} ({config.BANK_MAP.get(bank, '?')})  DIARIO={args.journal}")
    if opening is not None:
        say(f"saldo inicial {opening:>18,.2f}")
    say(f"{len(cash_ins):>3} entradas {sum(m.montante for m in cash_ins):>18,.2f}")
    say(f"{len(cash_outs):>3} saidas   {sum(m.montante for m in cash_outs):>18,.2f}")
    if movs and movs[-1].balance is not None:
        say(f"saldo final   {movs[-1].balance:>18,.2f}")

    # The statement proving itself matters more than anything else here.
    if problems:
        say("\nO EXTRACTO NAO FECHA - nao escrevo nada:")
        for p in problems:
            say(f"   {p}")
        write_summary(OUT_TXT, summary)
        print(f"\n   motivo guardado em {OUT_TXT}")
        sys.exit(1)
    say("\nsaldos conferem de ponta a ponta.")

    # After the balance check, which needs the whole statement.
    if args.until:
        cut = date.fromisoformat(args.until)
        later = [m for m in movs if m.txn_date > cut]
        movs = [m for m in movs if m.txn_date <= cut]
        say(f"\n--until {cut}: {len(later)} movimento(s) deixado(s) de fora, "
            f"ficam no extracto do mes seguinte:")
        for m in later:
            say(f"   {m.txn_date}  {m.montante:>14,.2f}  {m.description[:40]}")
        if movs and movs[-1].balance is not None:
            say(f"saldo final a {cut} {movs[-1].balance:>18,.2f}")

    links = statement.link_vat(movs)
    # A confirmed IVA line is a bank expense that checks out: nothing to flag.
    # Only the ones whose charge was not found reach the review.
    vat_notes = {movs[i]: n for i, (has_charge, n) in links.items() if not has_charge}
    confirmed = sum(1 for has_charge, _n in links.values() if has_charge)
    if links:
        say(f"{len(links)} linhas de IVA bancario, {confirmed} confirmadas "
            f"a {config.BANK_VAT_RATE:g}% do encargo anterior")

    # Transfers between our own accounts (config: INTERNAL_TRANSFER_*). Taken
    # out before salaries and invoices, so nothing else can claim them. The
    # paying side is booked against the receiving bank; the receiving side is
    # left out of this upload - the paying statement's row already books it.
    transfer_rows = []
    for other_pdf in args.other_statements:
        name = os.path.basename(other_pdf)
        if not os.path.exists(other_pdf):
            say(f"\nTRANSFERENCIAS: nao encontrei '{other_pdf}' - ignorei")
            continue
        other_movs, other_bank, other_problems = statement.read(other_pdf, None)
        if other_bank == bank or other_bank not in config.BANK_MAP:
            say(f"\nTRANSFERENCIAS: {name} e da conta '{other_bank}' - preciso de "
                f"outra conta nossa (config.ACCOUNT_NUMBERS) - ignorei")
            continue
        if other_problems:
            say(f"\nTRANSFERENCIAS: {name} nao fecha ({'; '.join(other_problems)}) "
                f"- nao confio nele, ignorei")
            continue
        pairs = statement.find_internal_transfers(movs, other_movs)
        if not pairs:
            say(f"\nTRANSFERENCIAS com {other_bank} ({name}): nenhuma")
            continue
        other_gl = config.BANK_MAP[other_bank]
        say(f"\nTRANSFERENCIAS com {other_bank} ({name}): {len(pairs)}")
        for m, o in pairs:
            seen = f"{o.txn_date} '{o.description[:30]}' {o.montante:+,.2f} em {other_bank}"
            if m.montante < 0:
                r = statement.to_row(m, bank, args.journal, chart, "")
                r.account = other_gl
                r.keywords_used = (f"igual a {seen} -> {other_gl} "
                                   f"(transferencia para {other_bank})")
                r.confidence = 0.9
                r.review_reason = ""
                transfer_rows.append(r)
                say(f"   {m.txn_date}  {m.cash_out:>14,.2f}  {m.description[:30]:<30} "
                    f"-> {other_gl} (sai daqui para {other_bank})")
            else:
                say(f"   {m.txn_date}  {m.cash_in:>14,.2f}  {m.description[:30]:<30} "
                    f"NAO LANCADA: ja vai no extracto de {other_bank} contra "
                    f"{config.BANK_MAP.get(bank, '?')}")
        paired = {m for m, _o in pairs}
        movs = [m for m in movs if m not in paired]

    # Salaries: ONE set of transfers that adds up to the sheet's net total.
    # Taken out of the pool BEFORE the invoice matching, so no invoice of the
    # same value can claim one of them.
    salary_rows = []
    for sheet in args.salaries:
        net, problem = statement.read_salary_net(sheet)
        if net is None:
            say(f"\nSALARIOS: {problem}")
            continue
        found, note = statement.find_salary_payments(movs, net)
        if not found:
            # the statement rule ("salario") may have booked them already
            by_rule = [m for m in movs if m.cash_out > 0
                       and statement.classify_movement(m)[0] == config.ACC_SALARIES]
            if by_rule:
                paid = round(sum(m.cash_out for m in by_rule), 2)
                say(f"\nSALARIOS {os.path.basename(sheet)}: liquido {net:,.2f} - "
                    f"{len(by_rule)} transferencia(s) ja vao para {config.ACC_SALARIES} "
                    f"pela descricao, somam {paid:,.2f} (diferenca {net - paid:+,.2f}; "
                    f"o acumulado mes a mes esta em unpaid.py)")
            else:
                say(f"\nSALARIOS {os.path.basename(sheet)}: liquido {net:,.2f} - {note}. "
                    f"Ficam em {config.ACC_RECLASSIFY}.")
            continue
        for m in found:
            r = statement.to_row(m, bank, args.journal, chart, "")
            r.account = config.ACC_SALARIES
            r.keywords_used = (f"somam o liquido da folha {os.path.basename(sheet)} "
                               f"-> {config.ACC_SALARIES} (salario de empregado)")
            r.confidence = 0.85
            r.review_reason = note
            salary_rows.append(r)
        movs = [m for m in movs if m not in found]
        say(f"\nSALARIOS {os.path.basename(sheet)}: {note} -> "
            f"{len(found)} movimentos em {config.ACC_SALARIES}")

    invoices = load_invoice_rows(args, chart, bank, args.journal)
    # our own sales documents filed with the purchases: they never pay
    # anything, they only confirm an inflow (match.sales_receipts, below)
    own_docs = [i for i in invoices if config.is_own_document(i.invoice_number, i.description)]
    invoices = [i for i in invoices if i not in own_docs]
    outside = warn_dates_outside(invoices, movs)
    if outside:
        say(f"{outside} factura(s) com data fora do periodo do extracto - "
            f"ver PORQUE_REVER (ano mal lido?)")
    matched, free_invoices, m_livres = [], invoices, [m for m in movs if m.cash_out > 0]

    if invoices:
        # the statement's folder is the month of the PAGE_CORRECTIONS keys
        month = extract.month_of(args.statement_pdf)
        matched, free_invoices, m_livres = match.match_invoices(invoices, movs, month)
        suggestions = match.suggest_sums(free_invoices, m_livres)
        rows = match.journal_rows(matched, m_livres, bank, args.journal, chart,
                            vat_notes, suggestions)
        cash_in_rows = [statement.to_row(m, bank, args.journal, chart,
                                          vat_notes.get(m, ""))
                         for m in movs if m.cash_out == 0]
        match.apply_refunds(matched, cash_in_rows)
        rows = sorted(rows + cash_in_rows, key=lambda r: r.txn_date)

        from collections import Counter
        c = Counter(x.method for x in matched)
        n_f = sum(len(x.invoices) for x in matched)
        say(f"\n{n_f} de {len(invoices)} facturas emparelhadas "
            f"({n_f / len(invoices) * 100:.0f}%) em {len(matched)} movimentos")
        for method, n in c.most_common():
            say(f"   {method:<16} {n}")
        say(f"\n   {len(free_invoices)} facturas sem movimento "
            f"(caixa? outra conta? outro mes?)")
        # Printed here and not only in the CSV: the ORIGEM is the one handle on
        # an illegible scan, which has no supplier and no invoice number to
        # look up. With it you go straight to the page.
        for leftover_inv in sorted(free_invoices, key=lambda r: (r.txn_date or date.min, r.description)):
            # str() before :<10 - a date formatted with a format spec goes straight to
            # strftime and would print the '<10' itself
            say(f"      {leftover_inv.origin or '(sem origem)':<30} "
                f"{str(leftover_inv.txn_date or '??'):<10} {leftover_inv.cash_out:>16,.2f}  "
                f"{(leftover_inv.invoice_number or '(sem numero)'):<22} {leftover_inv.description[:34]}")
        say(f"\n   {len(m_livres)} movimentos sem factura")
        if suggestions:
            say(f"\n   {len(suggestions)} movimento(s) sem factura fecham com a SOMA "
                f"de facturas por usar (ate {config.SUM_TOLERANCE:,.0f} de "
                f"diferenca) - nao emparelhei, CONFIRMAR:")
            for mov, findings in suggestions.items():
                say(f"      {mov.txn_date}  {mov.cash_out:>14,.2f}  {mov.description[:40]}")
                for group, diff in findings:
                    say(f"         {match.sum_text(group, diff)}")
    else:
        rows = [statement.to_row(m, bank, args.journal, chart, vat_notes.get(m, ""))
                for m in movs]
        classified = [r for r in rows if r.account != config.ACC_RECLASSIFY]
        say(f"{len(classified)} classificados pela descricao, "
            f"{len(rows) - len(classified)} sem conta\n")

    # State payments (RUPE) of what our invoices withheld: this run's rows
    # first, then the uploads given with --withheld (other bank, last month)
    withheld = [(round(r.supplier_retention_amount, 2), r.supplier_retention_account,
                 f"{r.txn_date} {r.invoice_number or r.description[:25]}",
                 str(r.entity_nif or "").strip())
                for r in rows if r.supplier_retention_amount
                and r.supplier_retention_account in config.TAX_PAID_ACCOUNT]
    for path in args.withheld_uploads:
        if os.path.exists(path) and os.path.abspath(path) != os.path.abspath(args.output):
            withheld += match.withheld_in_upload(
                path, os.path.basename(os.path.dirname(os.path.abspath(path))))
    paid_tax = match.tax_payments(rows, withheld) if withheld else []
    if paid_tax:
        say(f"\nPAGAMENTOS AO ESTADO de retencoes nossas: {len(paid_tax)}")
        for r, acct, ws in paid_tax:
            what = " + ".join(f"{w[0]:,.2f} ({w[2]})" for w in ws)
            r.account = acct
            r.keywords_used = (f"igual a retencao ja lancada em {ws[0][1]} -> {acct} "
                               f"(pagamento ao Estado)")
            r.confidence = 0.85
            r.review_reason = f"paga a retencao de {what}"
            say(f"   {r.txn_date}  {r.cash_out:>14,.2f}  {r.description[:30]:<30} -> {acct}  "
                f"= {what}")

    # movements the client named in their own file (config.STATEMENT_PINS):
    # only rows nothing else booked
    pins = getattr(config, "STATEMENT_PINS", {}) or {}
    pinned = []
    for r in rows:
        key = (bank, str(r.txn_date), round(r.cash_out or 0, 2))
        if r.account == config.ACC_RECLASSIFY and key in pins:
            acct, note = pins[key]
            r.account = acct
            r.keywords_used = f"indicado pelo cliente ({note}) -> {acct}"
            r.confidence = 0.9
            r.review_reason = f"{note} (ficheiro de classificacao do cliente)"
            pinned.append(r)
    if pinned:
        say(f"\nINDICADOS PELO CLIENTE: {len(pinned)}")
        for r in pinned:
            say(f"   {r.txn_date}  {r.cash_out:>14,.2f}  {r.description[:30]:<30} -> {r.account}  "
                f"({r.review_reason.split(' (')[0]})")

    if own_docs:
        n_docs = len(own_docs)
        found = match.sales_receipts(rows, own_docs)
        say(f"\nRECEBIMENTOS DE CLIENTES: {n_docs} documento(s) de venda nossos "
            f"(serie propria), {len(found)} entrada(s) confirmada(s) -> "
            f"{config.ACC_SALES_RECEIPTS}")
        for r, docs, note in found:
            nums = ", ".join(d.invoice_number or d.origin for d in docs)
            r.account = config.ACC_SALES_RECEIPTS
            r.keywords_used = (f"recebimento confirmado por {nums} (documento de venda "
                               f"nosso, nao lancado) -> {config.ACC_SALES_RECEIPTS}")
            r.confidence = 0.9
            r.review_reason = " | ".join(filter(None, [
                f"{note}: {docs[0].cash_out:,.2f} no documento, {r.cash_in:,.2f} recebidos"
                if note else "",
                f"documento(s): {', '.join(d.origin for d in docs)}"]))
            say(f"   {r.txn_date}  {r.cash_in:>14,.2f}  {r.description[:30]:<30} <- {nums}"
                + (f" ({note})" if note else ""))
        for d in own_docs:
            say(f"   sem entrada neste extracto: {d.origin} {d.invoice_number or '(sem numero)'} "
                f"{d.cash_out:,.2f} - documento de venda, nao se lanca")

    rows = sorted(rows + salary_rows + transfer_rows, key=lambda r: r.txn_date)

    if args.read_only:
        say("\n--read-only: nao escrevi o livro.")
        write_summary(OUT_TXT, summary)
        write_reconciliation(OUT_CSV, summary, rows, free_invoices)
        print(f"   resumo        -> {OUT_TXT}")
        print(f"   reconciliacao -> {OUT_CSV}")
        return

    if not os.path.exists(args.upload):
        say(f"\nNao encontrei o livro de upload '{args.upload}'.")
        write_summary(OUT_TXT, summary)
        write_reconciliation(OUT_CSV, summary, rows, free_invoices)
        sys.exit(f"\nNao encontrei o livro de upload '{args.upload}'. "
                 f"Usa --upload <caminho>. (resumo em {OUT_TXT})")

    info = write_upload.write(rows, args.upload, args.output, chart)
    say(f"\n{info['written']} linhas -> {args.output}")
    say(f"   folha '{info['sheet']}', linhas {info['first_row']} "
        f"a {info['last_row']} (a folha Upload calcula-se sozinha)")
    if info["problems"]:
        say(f"\n{len(info['problems'])} problemas a corrigir antes do Access:")
        for p in info["problems"][:15]:
            say(f"   {p}")

    write_summary(OUT_TXT, summary)
    write_reconciliation(OUT_CSV, summary, rows, free_invoices, info["first_row"])
    print(f"   resumo        -> {OUT_TXT}")
    print(f"   reconciliacao -> {OUT_CSV}")


if __name__ == "__main__":
    main()
