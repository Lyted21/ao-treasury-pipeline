"""
config.py - the settings every module reads, as `config.X`.

Two layers, put together here:

  rules.py            the engine: accounts, tolerances, behaviour switches,
                      keyword and statement rules. Shared by every company.

  profiles/<name>.py  one bookkeeping office's data: its SUPPLIERS base and
                      the COMPANIES it keeps the books for (NIF, bank
                      accounts, one-off page corrections...). Only
                      profiles/demo.py is public, and it is fictional; every
                      other profile is git-ignored.

The profile comes from the PIPELINE_PROFILE environment variable (default:
demo). The company inside it from --company, through use_company(); until a
CLI calls it, the profile's DEFAULT_COMPANY (else its first) is active.
"""
import importlib.util
import os
import re
from pathlib import Path

from rules import *  # noqa: F401,F403 - re-exported: modules read config.X

PROFILE_DIR = Path(__file__).resolve().parent / "profiles"

# What a company may set, and the value when it does not. Every switch puts
# ALL of these back, so nothing leaks from the previous company.
COMPANY_DEFAULTS = {
    "OUR_NIF": "",
    "OUR_NAME": "",
    "BANK_MAP": {},
    "ACCOUNT_NUMBERS": {},
    "DEFAULT_COST_CENTRE": "",
    "PAGE_CORRECTIONS": {},
    "CHECK_LATER": {},
    "ACCOUNT_REMAP": {},
    "REMAP_KEEP_WORDS": set(),
    "STATEMENT_RULES": STATEMENT_RULES,          # rules.py's, unless replaced
    "STATEMENT_PINS": {},
    "STATEMENT_CORRECTIONS": {},
    "OWN_DOC_SERIES": None,
}


def _load_profile(name: str):
    path = PROFILE_DIR / f"{name}.py"
    if not path.is_file():
        found = ", ".join(sorted(p.stem for p in PROFILE_DIR.glob("*.py")))
        raise SystemExit(f"PIPELINE_PROFILE '{name}' nao existe em profiles/ ({found})")
    spec = importlib.util.spec_from_file_location(f"profiles.{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PROFILE = os.environ.get("PIPELINE_PROFILE", "demo")
_profile = _load_profile(PROFILE)
SUPPLIERS = _profile.SUPPLIERS
COMPANIES = _profile.COMPANIES
COMPANY = None
# Author of the comments written into the xlsx cells (blue NIF, notes...).
COMMENT_AUTHOR = getattr(_profile, "COMMENT_AUTHOR", "pipeline")


def use_company(name: str):
    """Switch every company-specific setting. Call it right after parsing the
    command line, before reading or classifying anything."""
    key = next((k for k in COMPANIES if k.lower() == (name or "").lower()), None)
    if key is None:
        raise SystemExit(f"--company '{name}' desconhecida ({', '.join(COMPANIES)})")
    unknown = set(COMPANIES[key]) - set(COMPANY_DEFAULTS)
    if unknown:
        raise SystemExit(f"profiles/{PROFILE}.py, empresa {key}: chaves desconhecidas "
                         f"{sorted(unknown)}")
    global COMPANY
    COMPANY = key
    g = globals()
    for attr, default in COMPANY_DEFAULTS.items():
        g[attr] = COMPANIES[key].get(attr, default)


use_company(getattr(_profile, "DEFAULT_COMPANY", None) or next(iter(COMPANIES)))


def page_fix(origin: str, month: str = None) -> dict:
    """The PAGE_CORRECTIONS entry for one page: 'month/file#page' first, then
    the bare 'file#page'."""
    if month:
        fix = PAGE_CORRECTIONS.get(f"{month}/{origin}")
        if fix is not None:
            return fix
    return PAGE_CORRECTIONS.get(origin, {})


def is_own_document(number, description="") -> bool:
    """A document WE issued (sales invoice, receipt, or the customer's payment
    advice quoting one), by the company's own document series."""
    if not OWN_DOC_SERIES:
        return False
    text = re.sub(r"\s+", "", f"{number or ''} {description or ''}").upper()
    return re.search(OWN_DOC_SERIES, text) is not None
