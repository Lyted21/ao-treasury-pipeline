"""
profiles/demo.py - a FICTIONAL bookkeeping office, for the demo and the tests.

Every name, NIF and account number here is invented. Use it as the template
for a real profile: copy it to profiles/<office>.py (git-ignored) and run
with PIPELINE_PROFILE=<office>.

A profile holds two things:

  SUPPLIERS   the supplier base, shared by all the office's companies.
              Keyed by NIF, and by name fragments for invoices whose NIF
              cannot be read. Several keys may point to the same rule.
  COMPANIES   one dict per company the office keeps the books for. Only the
              keys of config.COMPANY_DEFAULTS are allowed; what is left out
              takes its default.
"""
from rules import STATEMENT_RULES  # noqa: F401 - a company may extend it

# ---------------------------------------------------------------------------
# SUPPLIERS
#   name             legal name, written into the journal
#   default_account  when no keyword decides: an account, or MATERIAL /
#                    MEALS / GROCERIES / PET (resolved in rules.py)
#   movement_type    column G of the journal
#   nif_trusted      the stored NIF replaces a misread one (see classify.py)
#   restaurante      any food line is a meal (75224 / 7282 by value)
#   meal_if_drinks   meat WITH drinks is a meal, meat alone is groceries
#   force_account    the supplier decides, whatever the lines say
#   aviso            note printed on every row of this supplier
# ---------------------------------------------------------------------------
_HARDWARE = {"name": "FERRAGENS SOL NASCENTE, LDA", "default_account": "MATERIAL",
             "movement_type": "COMPRA MATERIAL", "nif_trusted": True}
_TOOLS = {"name": "CASA DAS FERRAMENTAS KILAMBA (SU), LDA", "default_account": "75216",
          "movement_type": "COMPRA", "nif_trusted": True}
_RESTAURANT = {"name": "RESTAURANTE MARGINAL AZUL, LDA", "default_account": "MEALS",
               "movement_type": "OUTROS SERVICOS", "restaurante": True, "nif_trusted": True}
_BUTCHER = {"name": "TALHO E MERCEARIA BOA CARNE, LDA", "default_account": "GROCERIES",
            "movement_type": "COMPRA", "meal_if_drinks": True}
_SUPERMARKET = {"name": "SUPERMERCADO CESTA CHEIA, S.A.", "default_account": "GROCERIES",
                "movement_type": "COMPRA", "nif_trusted": True}
_FUEL = {"name": "POSTO DE COMBUSTIVEL ESTRADA NOVA, LDA", "default_account": "75213",
         "movement_type": "COMBUSTIVEL", "nif_trusted": True}
_PHARMACY = {"name": "FARMACIA BEM ESTAR, LDA", "default_account": "7284",
             "movement_type": "COMPRA"}
_OFFICE = {"name": "PAPELARIA E INFORMATICA LETRA VIVA, LDA", "default_account": "75217",
           "movement_type": "COMPRA"}
_TELECOM = {"name": "REDE MOVEL EXEMPLO, S.A.", "default_account": "75220",
            "movement_type": "OUTROS SERVICOS"}
_AIRLINE = {"name": "LINHAS AEREAS EXEMPLO, S.A.", "force_account": "75223",
            "movement_type": "OUTROS SERVICOS"}
_WORKSHOP = {"name": "OFICINA AUTO RODA VIVA, LDA", "default_account": "75226",
             "movement_type": "OUTROS SERVICOS",
             "aviso": "fornecedor novo - confirmar NIF na AGT"}

SUPPLIERS = {
    "5999100017": _HARDWARE, "FERRAGENS SOL": _HARDWARE,
    "5999200024": _TOOLS, "CASA DAS FERRAMENTAS": _TOOLS,
    "5999300031": _RESTAURANT, "MARGINAL AZUL": _RESTAURANT,
    "5999400048": _BUTCHER, "BOA CARNE": _BUTCHER,
    "5999500055": _SUPERMARKET, "CESTA CHEIA": _SUPERMARKET,
    "5999600062": _FUEL, "ESTRADA NOVA": _FUEL,
    "5999700079": _PHARMACY, "BEM ESTAR": _PHARMACY,
    "5999800086": _OFFICE, "LETRA VIVA": _OFFICE,
    "5999900093": _TELECOM, "REDE MOVEL EXEMPLO": _TELECOM,
    "5998100010": _AIRLINE, "LINHAS AEREAS EXEMPLO": _AIRLINE,
    "5998200027": _WORKSHOP, "RODA VIVA": _WORKSHOP,
}

# ---------------------------------------------------------------------------
# PAGE_CORRECTIONS - one-off fixes to ONE page, by ORIGEM (file#page), checked
# on paper. Not rules: they apply to that page of that file only, and survive
# a rerun.
#   skip         -> the page is not an invoice; shown in review.csv as IGNORADA
#   total_gross, total_net, total_vat -> replace what the model read
#   doc_date     -> replaces the date the model read (YYYY-MM-DD)
#   supplier_nif -> replaces the NIF the model read, before any NIF rescue
#   lines        -> [(description, net amount), ...] read off the paper
#   no_match     -> stays an invoice but never pairs with a bank movement
#   pay_with     -> {"date": "YYYY-MM-DD", "amount": n[, "partial": True]}:
#                   pairs with exactly that movement, before any other pass.
#                   "refund": {"date", "amount"} - an inflow that gave part of
#                   the payment back. "rest": {"amount", "note"} - the
#                   movement also paid a document we have no paper for.
#   note         -> goes to PORQUE_REVER
# The key may carry the month folder ("01.Jan/banco1.pdf#p12"); a bare
# "file#page" key applies to that file name in every month.
# ---------------------------------------------------------------------------
DEMO_PAGE_CORRECTIONS = {
    # the supplier's delivery note was scanned with the invoices: it lists
    # what page 1 invoiced, with no prices. Never booked; review.csv names it.
    "3.Mar/invoices_bank01.pdf#p14": {"skip": "guia de remessa da FT FSN2026/0412 "
                                              "(p1) - nao e factura"},
}

# Booked, but a question is still open: unpaid.py lists them until removed.
DEMO_CHECK_LATER = {}

COMPANIES = {
    "Demo": dict(
        OUR_NIF="5999000003",
        OUR_NAME="CONSTRUTORA EXEMPLO",
        # Account number printed on the statement -> the bank code. The
        # statement decides the account, not the --bank flag.
        ACCOUNT_NUMBERS={
            "00000000010001": "Bank01",
            "00000000010002": "Bank02",
            "00000000020001": "Bank03",
        },
        # bank code -> ledger account (column T = CONTA BANCAX)
        BANK_MAP={
            "Bank01": "43111",
            "Bank02": "43112",
            "Bank03": "43110",
            "CAIXA": "4511",
            "SOCIOS": "3792",   # invoices paid by a partner for the company
        },
        DEFAULT_COST_CENTRE="SEDE",
        PAGE_CORRECTIONS=DEMO_PAGE_CORRECTIONS,
        CHECK_LATER=DEMO_CHECK_LATER,
    ),
}

DEFAULT_COMPANY = "Demo"
