#!/usr/bin/env python3
"""
demo.py - run one fictional month end to end, offline, with no API key.

    python demo.py               read the scans, book them, reconcile the statement
    python demo.py --check   the same, then compare with demo/expected/ (exit 1
                                 if anything changed - the tests use this)
    python demo.py --update  the same, then overwrite demo/expected/
    python demo.py --record      read the 14 scans with the vision model again
                                 (needs an API key, ~0.30 USD) and re-record
                                 demo/model_answers.json

The month (demo/3.Mar/) is the one a bookkeeper gets from a client: a batch of
scanned invoices and the bank statement they were paid from. The real flow
runs two commands, and so does this:

    main.py      invoices_bank01.pdf --bank Bank01   -> the journal
    reconcile.py statement_bank01.pdf --invoices-xlsx  -> the upload sheet

The only step replayed is the model's reading of each page:
demo/model_answers.json holds what the model answered for every page when
the demo was recorded (by file#page). Before running, those answers are put
into the pipeline's own page cache under the keys THIS machine computes for
the pages, so the run goes through the normal cache path. Everything after
the reading - classification, NIF checks, matching, the workbooks - runs live.

Everything lands in output/demo/. Messages are in Portuguese, like the real
pipeline: the people who read them are accountants in Luanda.
"""
import argparse
import csv
import json
import os
import shutil
import sys
from datetime import date

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)
sys.path.insert(0, ROOT)
os.environ["PIPELINE_PROFILE"] = "demo"     # never a real profile, whatever is set

import config          # noqa: E402  (after PIPELINE_PROFILE)
import extract         # noqa: E402

MONTH = "demo/3.Mar"
INVOICES = f"{MONTH}/invoices_bank01.pdf"
STATEMENT = f"{MONTH}/statement_bank01.pdf"
ANSWERS = "demo/model_answers.json"
JOURNAL_TEMPLATE = "demo/templates/journal.xlsx"
UPLOAD_TEMPLATE = "demo/templates/upload.xlsx"
EXPECTED = "demo/expected"
OUT = "output/demo"

JOURNAL = f"{OUT}/read_invoices.xlsx"
UPLOAD = f"{OUT}/upload_filled.xlsx"
# compared with demo/expected/ by --check
CHECKED = ["review.csv", "journal.csv", "upload.csv",
           "reconciliation.csv", "reconciliation_summary.txt"]


def record():
    """Read every page with the model and save the answers by file#page."""
    from anthropic import Anthropic
    client = Anthropic(api_key=extract.get_api_key(), max_retries=5)
    pages = {}
    for i, img in enumerate(extract.pdf_to_images(INVOICES), start=1):
        label = f"{os.path.basename(INVOICES)}#p{i}"
        print(f"  a ler {label} ...")
        pages[label] = extract._to_dict(extract.extract_invoice(img, label, client))
    with open(ANSWERS, "w", encoding="utf-8") as f:
        json.dump({"model": extract.MODEL, "recorded": date.today().isoformat(),
                   "pages": pages}, f, ensure_ascii=False, indent=1)
    print(f"{len(pages)} respostas -> {ANSWERS}")


def seed_cache() -> str:
    """The recorded answers -> a page cache keyed the way this machine renders
    the pages (the key is a hash of the rendered image)."""
    with open(ANSWERS, encoding="utf-8") as f:
        recorded = json.load(f)
    cache = {}
    for i, img in enumerate(extract.pdf_to_images(INVOICES), start=1):
        label = f"{os.path.basename(INVOICES)}#p{i}"
        if label not in recorded["pages"]:
            sys.exit(f"{ANSWERS} nao tem {label}: corre  python demo.py --record")
        cache[extract._cache_key(img)] = recorded["pages"][label]
    path = f"{OUT}/extraction_cache.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)
    print(f"{len(cache)} paginas lidas por {recorded['model']} em {recorded['recorded']} "
          f"(demo/model_answers.json)")
    return path


def run(module, argv):
    """Run a pipeline CLI in this process, as if from the command line."""
    print(f"\n{'=' * 78}\n$ python {module.__name__}.py {' '.join(argv)}\n{'=' * 78}")
    sys.argv = [f"{module.__name__}.py"] + argv
    module.main()


def sheet_to_csv(xlsx, sheet, header_row, max_col, path):
    """A workbook's rows as CSV, so a change shows up as a readable diff."""
    import openpyxl
    wb = openpyxl.load_workbook(xlsx)
    ws = wb[sheet] if sheet else wb.active
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter=";", lineterminator="\n")
        for row in ws.iter_rows(min_row=header_row, max_col=max_col):
            vals = [c.value for c in row]
            if row[0].row > header_row and all(v in (None, "") for v in vals[1:5]):
                continue
            w.writerow(["" if v is None else
                        v.strftime("%Y-%m-%d") if hasattr(v, "strftime") else v
                        for v in vals])
    wb.close()


def same(a, b) -> bool:
    """Equal as text, whatever the line endings or the BOM."""
    def text(p):
        with open(p, encoding="utf-8-sig") as f:
            return f.read().splitlines()
    return os.path.exists(a) and os.path.exists(b) and text(a) == text(b)


def main():
    ap = argparse.ArgumentParser(description="Demo offline: um mes ficticio do inicio ao fim.")
    ap.add_argument("--record", action="store_true",
                    help="le as paginas com o modelo (chave API) e grava as respostas")
    ap.add_argument("--check", action="store_true",
                    help="compara o resultado com demo/expected/")
    ap.add_argument("--update", action="store_true",
                    help="grava o resultado em demo/expected/")
    args = ap.parse_args()

    if args.record:
        record()
    # never compare against last run's files. Files only: a synced folder
    # (OneDrive) can refuse to delete the directory itself.
    os.makedirs(OUT, exist_ok=True)
    for name in os.listdir(OUT):
        path = f"{OUT}/{name}"
        if os.path.isfile(path):
            os.remove(path)
    extract.CACHE_PATH = seed_cache()

    import main as journal_cli
    import reconcile
    journal_cli.TEMPLATE = JOURNAL_TEMPLATE
    journal_cli.OUT_XLSX = JOURNAL
    journal_cli.OUT_REVIEW = f"{OUT}/review.csv"
    journal_cli.OUT_NEW_SUPPLIERS = f"{OUT}/new_suppliers.csv"
    # every page is in the cache, so no key is needed; a page that is not
    # still stops with extract.py's own "no API key" message
    journal_cli.get_api_key = lambda: ""
    reconcile.OUT_XLSX = UPLOAD
    reconcile.OUT_CSV = f"{OUT}/reconciliation.csv"
    reconcile.OUT_TXT = f"{OUT}/reconciliation_summary.txt"

    run(journal_cli, [INVOICES, "--bank", "Bank01"])
    run(reconcile, [STATEMENT, "--invoices-xlsx", JOURNAL, "--upload", UPLOAD_TEMPLATE])

    sheet_to_csv(JOURNAL, None, 1, 22, f"{OUT}/journal.csv")
    sheet_to_csv(UPLOAD, "Extrato_Tesouraria", 4, 21, f"{OUT}/upload.csv")

    print(f"\n{'=' * 78}\nResultado em {OUT}/:")
    for name in sorted(os.listdir(OUT)):
        if name != "extraction_cache.json":
            print(f"   {name}")

    if args.update:
        os.makedirs(EXPECTED, exist_ok=True)
        for name in CHECKED:
            shutil.copy(f"{OUT}/{name}", f"{EXPECTED}/{name}")
        print(f"\n{len(CHECKED)} ficheiros -> {EXPECTED}/")
    if args.check:
        changed = [n for n in CHECKED
                   if not same(f"{OUT}/{n}", f"{EXPECTED}/{n}")]
        if changed:
            print(f"\nDIFERENTE de {EXPECTED}/: {', '.join(changed)}")
            sys.exit(1)
        print(f"\nigual a {EXPECTED}/ ({len(CHECKED)} ficheiros)")


if __name__ == "__main__":
    main()
