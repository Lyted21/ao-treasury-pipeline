# ao-treasury-pipeline 

**Objective: From a pile of scanned supplier invoices and a bank statement, create a to a ready-to-import
accounting upload file in Microsoft Excel for Microsoft Access, for an accounting office in Luanda, Angola.**

Every month a client sends the office a scanned batch of invoices and documents, plus the statements of its bank accounts. Someone has to read each
document, pick the account in the Angolan chart of accounts (PGC), find the bank
movement that paid it, and type it all into the Excel upload file. This pipeline
does the reading, classifying and matching, and leaves the person with a short
list of real questions and flags invoices that are ambiguous, instead of manual typing.

It is currently being tested on a couple of companies, before it is shipped to the rest of the employees.
This repository is the public version: the engine and the rules are the real ones;
every company, supplier, NIF and bank account in it is invented.

---

## Try it (2 minutes, no API key)

Python 3.12 or newer.

```bash
pip install -r requirements.txt
python demo.py
```

'demo.py' runs one fictional month end to end, exactly like a real one.

```
python main.py      demo/3.Mar/invoices_bank01.pdf --bank Bank01   # 14 scanned pages -> journal
python reconcile.py demo/3.Mar/statement_bank01.pdf --invoices-xlsx …  # statement + journal -> upload
```

The only step not run live is the vision model's reading of each page. What
Claude read from each of the 14 scans was recorded once, in
'demo/model_answers.json', and is replayed through the pipeline's normal page
cache, so the demo needs no key and costs nothing. Everything after that runs
live: classification, NIF checks, matching and the workbooks. Results land in
'output/demo/', and 'python demo.py --check' compares them with
'demo/expected/'. With an API key, 'python demo.py --record' has the model read
the scans again.


> Commands, options and file names are in English, and so are the code and
> comments. What the program writes, on screen and inside its files, is in
> Portuguese: the people who read it are accountants in Luanda.

### What the demo month shows

Each page of 'demo/3.Mar/invoices_bank01.pdf' was built to exercise one rule:

| page | document | what happens |
|---|---|---|
| p1 | hardware store invoice | cement + sand + paint → **7131** construction material; paid by an exact transfer |
| p2 | tool shop | 'balde' (bucket), 'broca' (drill) → **75216** tools |
| p3 | restaurant receipt | "Prego no prato" is a steak, not an iron nail ('prego'); a meal over 10,000 Kz → **75224** |
| p4 | fuel receipt | NIF printed one digit off → corrected, cell marked blue. "Bomba:4 Mangueira:1" (hose) does not turn diesel into material. A cash withdrawal of the same value the next day does **not** pay it |
| p5 | pharmacy | → **7284**, card payment |
| p6 + p7 | two invoices, one supplier | one bank transfer paid both (subset-sum pass); office supplies **75217**, laptop **11512** |
| p8 | mobile operator | "internet movel" → **75220**: was an open question, now a rule |
| p9 | airline | supplier with a fixed account: **75223** whatever the lines say |
| p10 | car workshop | 6.5% withheld at source: the bank paid less than the invoice, and that is explained |
| p11 | unregistered supplier | account from the line keywords, cell marked orange "register this supplier"; paid 1,000 short → tolerance pass, flagged |
| p12 | supermarket | groceries → **7282** |
| p13 | pro-forma | not an accounting document: **4811**, never paired with a payment |
| p14 | delivery note | not an invoice: skipped by a one-page correction, listed as IGNORADA |

The statement adds the bank's own lines: charges (**7671**) and their 14% IVA
(**34513**, checked against the charge before it), salaries (**3612**), a
transfer between own accounts (**4818**), a cash withdrawal (**4511**) and a
payment with no invoice (left in **4811** for a human).

Result: 11 of 13 invoices paired with a movement; the two left over are the two
that should be (the fuel receipt paid in cash, the pro-forma).

----------------------------------------------------------------------------------

## How it works

```
scanned PDF ──► vision model, one page at a time ──► Invoice (supplier, NIF, lines, totals)
                (cached by image hash: a page is paid for once)
                                   │
                                   ▼
               classify.py: each line → account by keyword rules,
               the largest account takes the whole invoice; NIF checks
                                   │
                                   ▼
                         journal (read_invoices.xlsx) + review list (review.csv)

bank statement PDF ──► statement.py: every movement, running balance checked line by line
                                   │
                                   ▼
               match.py: pair invoices with movements, in passes of decreasing certainty:
               pairs the client pointed out → invoice number in the description →
               exact value → value short by a withholding → several invoices
               summing to one payment → small tolerance
                                   │
                                   ▼
               upload workbook (upload_filled.xlsx) + reconciliation report
```

A few principles carry most of the weight:

- **The statement drives the books.** Every bank movement becomes a row, so
  nothing can go missing; a movement with no invoice stays visible in 4811.
  A statement whose running balance does not close is refused outright.
- **Never guess; flag.** A yellow cell is an account to confirm, blue is a value
  the program filled in (not read off the paper), orange is a supplier to
  register. Each comes with a sentence saying why.
- **Ask only questions that matter.** When two words of one line point to two
  accounts, the row is flagged only if the other answer would change where the
  invoice is booked. The answer becomes a rule, and the question never comes back.
- **One invoice, one row.** Lines are classified one by one; the account holding
  the largest value books the whole invoice. Nothing is split.
- **The order of the rules is load-bearing.** 'cao' (dog) matched 'prestaÇÃO',
  'agua' (water) booked a submersible pump as lunch, 'iva' (VAT) would catch an
  employee called Ivan. Each of these cost a misclassified batch once, and each
  now has a test.
- **Cash withdrawals never pay invoices**, even on the exact value. Neither do
  bank charges, salaries or own-account transfers.


## Repository layout

| file | what it does |
|---|---|
| 'extract.py' | reads one page with the vision model (Claude, through the Anthropic API); per-page cache |
| 'batch_read.py' | reads a whole month through the Batches API, at half price |
| 'classify.py' | line → account, invoice → one row; NIF rescue; pro-formas; doubts |
| 'rules.py' | **the business rules**: keyword rules, statement rules, accounts, tolerances |
| 'profiles/demo.py' | the office's data: suppliers and companies (fictional here) |
| 'config.py' | loads 'rules.py' + the profile chosen by 'PIPELINE_PROFILE' |
| 'statement.py' | reads the bank statement PDFs, checks the balances, statement rules |
| 'statement_scan.py' | photocopied statements (no text layer): read by the model, proved by the balances |
| 'match.py' | invoice ↔ movement pairing passes |
| 'main.py' / 'reconcile.py' | the two command-line steps |
| 'write_journal.py' / 'write_upload.py' | the Excel outputs |
| 'unpaid.py' | unpaid and partly paid invoices across months |
| 'anonymise.py' | strips personal data from outputs before they are shared |
| 'demo.py', 'demo/' | the fictional month, its expected results, and the script that generates it |
| 'tests/' | the decided rules as tests, plus the demo month end to end |
| 'tools/scan_public.py' | keeps real client data out of this repository (see below) |

---

## Using it on real data

1. Copy 'profiles/demo.py' to 'profiles/your_office.py' (git-ignored) and fill
   in your suppliers, companies and bank accounts.
2. Put an Anthropic API key in 'api_key.txt' (git-ignored) or 'ANTHROPIC_API_KEY'.
3. 'PIPELINE_PROFILE=your_office python main.py invoices.pdf --bank Bank01'

The rules in 'rules.py' are specific to Angola (PGC accounts, 14% IVA, 6.5%
withholding, NIF formats) and to how one office books things. They are meant
to be read and changed.

---

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```

59 tests: one per pitfall the rules were built around, NIF correction, statement
parsing, the matching passes, profile safety, and the demo month compared line by
line with 'demo/expected/'. GitHub Actions runs them on Linux and Windows.

## Keeping client data out

The real version of this pipeline works on real companies' invoices. This
repository was split from it so that none of that leaves the office:

- real suppliers, NIFs and bank accounts live in a git-ignored profile;
- 'tools/scan_public.py' builds a denylist from that private profile at run time
  (names, NIFs, account numbers, amounts) and refuses any commit that contains
  one, along with API keys and forbidden files; a pre-commit hook runs it, plus
  [gitleaks](https://github.com/gitleaks/gitleaks);
- the demo's invoices are generated by 'demo/make_samples.py', and every page
  says *DOCUMENTO FICTICIO*.

---

## Known limits

- An invoice split over two pages is treated as one when consecutive pages share
  a number; which page carries the total is still an assumption.
- A partial payment is listed as outstanding, but a later payment of the rest is
  not yet paired automatically.
- Some keyword pairs are still open questions, asked on every invoice they
  decide until someone answers (the demo's laptop invoice carries one).

## License

Copyright (c) 2026 Lyted21. All rights reserved.

This code is published to be read. It is not licensed for use, copying,
modification or distribution.
