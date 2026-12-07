"""
Profiles: one office's suppliers + its companies; switching company resets
everything, and a typo in a profile is refused, not ignored.
"""
import pytest

import config


def test_demo_profile_is_loaded():
    assert config.PROFILE == "demo"
    assert config.COMPANY == "Demo"
    assert config.BANK_MAP["Bank01"] == "43111"
    assert config.ACCOUNT_NUMBERS["00000000010001"] == "Bank01"


def test_unknown_company_is_refused():
    with pytest.raises(SystemExit, match="desconhecida"):
        config.use_company("Nope")


def test_unknown_profile_key_is_refused(monkeypatch):
    monkeypatch.setitem(config.COMPANIES, "Typo", {"BANKMAP": {}})
    try:
        with pytest.raises(SystemExit, match="chaves desconhecidas"):
            config.use_company("Typo")
    finally:
        config.use_company("Demo")


def test_switching_company_resets_what_it_does_not_set(monkeypatch):
    monkeypatch.setitem(config.COMPANIES, "Other", {"OUR_NAME": "OUTRA"})
    try:
        config.use_company("Other")
        assert config.OUR_NAME == "OUTRA"
        assert config.BANK_MAP == {}            # nothing left over from Demo
        assert config.PAGE_CORRECTIONS == {}
    finally:
        config.use_company("Demo")
    assert config.BANK_MAP["Bank01"] == "43111"


def test_missing_profile_lists_the_available_ones():
    with pytest.raises(SystemExit, match="demo"):
        config._load_profile("does_not_exist")
