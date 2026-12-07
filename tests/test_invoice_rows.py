"""
One invoice -> one journal row: the majority account absorbs the invoice,
food is decided by value, pro-formas stay out, doubts are asked.
"""
from classify import build_rows
from conftest import invoice

RESTAURANT = ("RESTAURANTE MARGINAL AZUL, LDA", "5999300031")
TELECOM = ("REDE MOVEL EXEMPLO, S.A.", "5999900093")
FUEL = ("POSTO DE COMBUSTIVEL ESTRADA NOVA, LDA", "5999600062")
GARAGE = ("OFICINA AUTO RODA VIVA, LDA", "5998200027")


def row(inv, chart):
    rows = build_rows(inv, chart, "Bank01", 20)
    assert len(rows) == 1                       # never split
    return rows[0]


def test_largest_account_absorbs_the_invoice(chart):
    r = row(invoice([("Broca SDS 10mm", 7000.0), ("Cimento Portland", 3000.0)]), chart)
    assert r.account == "75216"
    assert r.cash_out == 11400.0                # the whole invoice, IVA included
    assert "absorvido" in r.keywords_used
    assert not r.needs_review


def test_no_majority_is_flagged(chart):
    r = row(invoice([("Broca", 4000.0), ("Cimento", 3000.0), ("Papel A4", 3000.0)]), chart)
    assert r.account == "75216"
    assert "so representa 40%" in r.review_reason


def test_meal_above_threshold_is_representation(chart):
    r = row(invoice([("Prego no prato", 22000.0)], supplier=RESTAURANT, vat_rate=7), chart)
    assert r.account == "75224"


def test_meal_below_threshold_is_staff_food(chart):
    r = row(invoice([("Prego no prato", 5000.0)], supplier=RESTAURANT, vat_rate=7), chart)
    assert r.account == "7282"


def test_meal_near_threshold_asks(chart):
    r = row(invoice([("Prego no prato", 9500.0)], supplier=RESTAURANT, vat_rate=7), chart)
    assert r.account == "7282"
    assert "perto do limite" in r.review_reason


def test_proforma_goes_to_4811_with_g_to_k_blank(chart):
    r = row(invoice([("Varao de aco 12mm", 345000.0)], number="PP FSN2026/0031",
                    doc_type="PP"), chart)
    assert r.account == "4811"
    assert (r.movement_type, r.entity_nif, r.invoice_number,
            r.invoice_date, r.cost_centre) == ("", "", "", None, "")


def test_retention_is_reported_not_subtracted(chart):
    r = row(invoice([("Mao de obra", 240000.0)], retention=15600.0,
                    supplier=("OFICINA AUTO RODA VIVA, LDA", "5998200027")), chart)
    assert r.cash_out == 273600.0
    assert r.supplier_retention_amount == 15600.0


# --- doubts: two words of one line pointing to two accounts ---------------

def test_doubt_that_decides_the_invoice_is_asked(chart):
    # repair service or tyre part? still an open question
    r = row(invoice([("Reparacao de pneu", 8000.0)], supplier=GARAGE), chart)
    assert r.account == "75226"                 # booked by rule order...
    assert "DUVIDA DE CONTA" in r.review_reason  # ...and asked
    assert "'pneu' da 75214" in r.review_reason


def test_doubt_that_cannot_move_the_invoice_is_not_asked(chart):
    # the same line, but too small to change where the invoice goes
    r = row(invoice([("Mao de obra", 90000.0), ("Reparacao de pneu", 8000.0)],
                    supplier=GARAGE), chart)
    assert r.account == "75226"
    assert "DUVIDA" not in r.review_reason


def test_answered_doubt_became_a_rule(chart):
    # asked once ('movel' = furniture vs 'internet'), answered 75220 (04/12)
    r = row(invoice([("Pacote internet movel 30GB", 38000.0), ("Recarga", 10000.0)],
                    supplier=TELECOM), chart)
    assert r.account == "75220"
    assert "DUVIDA" not in r.review_reason


def test_supply_and_install_on_site_is_material(chart):
    r = row(invoice([("Fornecimento e montagem de gradeamento", 400000.0)]), chart)
    assert r.account == "7131"
    assert "DUVIDA" not in r.review_reason


def test_settled_doubt_is_not_asked(chart):
    r = row(invoice([("GASOLEO - Bomba:4 Mangueira:1", 30000.0)], supplier=FUEL,
                    vat_rate=0), chart)
    assert r.account == "75213"
    assert "DUVIDA" not in r.review_reason


def test_disambiguation_rule_is_not_a_doubt(chart):
    # "tinta de agua" covers "agua": a decision, not a question
    r = row(invoice([("Tinta de agua branca 20L", 154000.0)]), chart)
    assert r.account == "7131"
    assert "DUVIDA" not in r.review_reason
