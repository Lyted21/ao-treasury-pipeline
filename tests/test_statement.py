"""
The statement proves itself (running balances) and books what the bank's
own wording explains.
"""
import os
from datetime import date

import pytest

import statement
from conftest import ROOT

DEMO_STATEMENT = os.path.join(ROOT, "demo", "3.Mar", "statement_bank01.pdf")


def test_demo_statement_reads_and_balances():
    movs, bank, problems = statement.read(DEMO_STATEMENT)
    assert bank == "Bank01"                      # from the account number printed
    assert problems == []
    assert len(movs) == 20
    assert statement.opening_balance(movs) == 1_250_000.00
    assert movs[-1].balance == 1_577_937.00


def test_a_missing_line_breaks_the_balance_check():
    movs, _bank, _problems = statement.read(DEMO_STATEMENT)
    del movs[5]
    problems = statement.check_balances(movs)
    assert len(problems) == 1 and "faltam movimentos" in problems[0]


@pytest.mark.parametrize("text, value", [
    ("-100 000,00", -100000.00), ("+257 886,36", 257886.36), ("1.234,50", 1234.50),
])
def test_angolan_money_format(text, value):
    assert statement._money(text) == value


def mov(description, amount=-1000.0):
    return statement.Movement(txn_date=date(2026, 3, 2), description=description,
                              montante=amount)


@pytest.mark.parametrize("description, account", [
    ("IVA s/ Comissao", "34513"),
    ("Comissao Transferencia", "7671"),
    ("CA-00012345 Balcao Central", "4511"),
    ("MB-Transf Salario Marco F001", "3612"),
    ("Transfer Conta a Conta", "4818"),
    # "iva" is three letters: a whole word only, or Ivan's salary books as VAT
    ("Transf. para Ivan Domingos", ""),
    ("Pagamento Ferragens Sol Nascente", ""),
])
def test_statement_rules(description, account):
    assert statement.classify_movement(mov(description))[0] == account
