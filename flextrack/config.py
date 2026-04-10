"""
config.py — FlexTrack configuration.

Config lives in ~/.flextrack/config.toml and is loaded once at startup.
If the file doesn't exist, it is created with sensible defaults.

Access config anywhere via:
    from flextrack.config import config
    year = config.plan_year_start.year

The Config class is a plain namespace — no magic, no dependency injection.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path


# Default data directory
DEFAULT_DIR = Path("~/.flextrack").expanduser()

# Default config file path
DEFAULT_CONFIG_PATH = DEFAULT_DIR / "config.toml"

DEFAULT_TOML = """\
[flextrack]
db_path = "~/.flextrack/flextrack.db"
blob_dir = "~/.flextrack/blobs"

[fsa]
plan_year_start = "{year}-01-01"
annual_election = 3050.00
administrator = "American Fidelity"

[family]
claimants = ["Gunther, Susanna", "Gunther, Nicholas", "Gunther, John"]
default_claimant = "Gunther, Susanna"
"""


@dataclass
class Config:
    """All FlexTrack configuration values, with defaults."""
    db_path: Path          = field(default_factory=lambda: DEFAULT_DIR / "flextrack.db")
    blob_dir: Path         = field(default_factory=lambda: DEFAULT_DIR / "blobs")
    plan_year_start: date  = field(default_factory=lambda: date(date.today().year, 1, 1))
    annual_election: Decimal = field(default_factory=lambda: Decimal("3050.00"))
    administrator: str     = "American Fidelity"
    claimants: list[str]   = field(default_factory=list)
    default_claimant: str  = ""


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> Config:
    """
    Load config from TOML file. Creates the file with defaults if absent.

    Python 3.11+ has tomllib in stdlib; earlier versions need tomli installed.
    """
    config_path = Path(config_path).expanduser()

    # Create default config if missing
    if not config_path.exists():
        config_path.parent.mkdir(parents=True, exist_ok=True)
        default = DEFAULT_TOML.format(year=date.today().year)
        config_path.write_text(default, encoding="utf-8")

    # Load TOML
    if sys.version_info >= (3, 11):
        import tomllib
        with open(config_path, "rb") as f:
            raw = tomllib.load(f)
    else:
        try:
            import tomli as tomllib  # type: ignore
            with open(config_path, "rb") as f:
                raw = tomllib.load(f)
        except ImportError:
            raise ImportError(
                "Python < 3.11 requires the 'tomli' package.\n"
                "Install it with:  pip install tomli"
            )

    ft  = raw.get("flextrack", {})
    fsa = raw.get("fsa", {})
    fam = raw.get("family", {})

    def _date(s: str) -> date:
        return date.fromisoformat(s)

    return Config(
        db_path=Path(ft.get("db_path", str(DEFAULT_DIR / "flextrack.db"))).expanduser(),
        blob_dir=Path(ft.get("blob_dir", str(DEFAULT_DIR / "blobs"))).expanduser(),
        plan_year_start=_date(fsa.get("plan_year_start",
                                      f"{date.today().year}-01-01")),
        annual_election=Decimal(str(fsa.get("annual_election", "3050.00"))),
        administrator=fsa.get("administrator", "American Fidelity"),
        claimants=fam.get("claimants", []),
        default_claimant=fam.get("default_claimant", ""),
    )


# Module-level singleton — loaded on first import of this module.
# CLI commands import `config` and use it directly.
config = load_config()
