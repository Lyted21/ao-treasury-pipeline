"""
Invoices -> bank movements.
"""
from datetime import date

import match
import statement
from classify import build_rows
from conftest import invoice

FUEL = ("POSTO DE COMBUSTIVEL ESTRADA NOVA, LDA", "5999600062")
WORKSHOP = ("OFICINA AUTO RODA VIVA, LDA", "5998200027")


def rows(inv, chart):
    return build_rows(inv, chart, "Bank01", 20)


def mov(day, description, amount):
    return statement.Movement(txn_date=date(2026, 3, day), description=description,
                              montante=amount)


def test_exact_value_pays(chart):
    inv = rows(invoice([("GASOLEO", 30000.0)], supplier=FUEL, vat_rate=0, day=8), chart)
    matched, free_inv, _free_movs = match.match_invoices(
        inv, [mov(9, "Pagamento Posto Estrada Nova", -30000.0)])
    assert [m.method for m in matched] == ["valor"]
    assert free_inv == []


def test_cash_withdrawal_never_pays_an_invoice(chart):
    # same value, next day: still a coincidence, not a payment
    inv = rows(invoice([("GASOLEO", 30000.0)], supplier=FUEL, vat_rate=0, day=8), chart)
    matched, free_inv, free_movs = match.match_invoices(
        inv, [mov(9, "CA-00012345 Balcao Central", -30000.0)])
    assert matched == []
    assert len(free_inv) == 1 and len(free_movs) == 1


def test_retention_explains_a_short_payment(chart):
    inv = rows(invoice([("Mao de obra - revisao", 240000.0)], supplier=WORKSHOP,
                       retention=15600.0, day=16), chart)
    matched, _free_inv, _free_movs = match.match_invoices(
        inv, [mov(18, "Pagamento Oficina Roda Viva", -258000.0)])
    assert [m.method for m in matched] == ["retencao"]


def test_one_transfer_pays_two_invoices_of_one_supplier(chart):
    a = rows(invoice([("Papel A4", 116500.0)], number="FT LV/1", day=10,
                     supplier=("PAPELARIA E INFORMATICA LETRA VIVA, LDA", "5999800086")), chart)
    b = rows(invoice([("Computador portatil", 529500.0)], number="FT LV/2", day=11,
                     supplier=("PAPELARIA E INFORMATICA LETRA VIVA, LDA", "5999800086")), chart)
    total = a[0].cash_out + b[0].cash_out
    matched, free_inv, _free_movs = match.match_invoices(
        a + b, [mov(12, "Pagamento Papelaria Letra Viva", -total)])
    assert [(m.method, len(m.invoices)) for m in matched] == [("soma", 2)]
    assert free_inv == []
