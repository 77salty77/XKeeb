"""Settings: config.toml for behaviour, environment / .env for secrets."""
from __future__ import annotations

import dataclasses
import os
import tomllib
import typing
from dataclasses import dataclass, field
from pathlib import Path

LAMPORTS = 1_000_000_000
LIVE_PHRASE = "I ACCEPT LOSSES"


class ConfigError(Exception):
    pass


@dataclass
class Exits:
    stop_loss_pct: float = 20
    take_profit_pct: float = 40
    take_profit_fraction: float = 0.5
    trail_pct: float = 20
    max_hold_min: float = 60


@dataclass
class Risk:
    paper_bankroll_sol: float = 10.0
    # The bot picks every size from its balance. The *_sol amounts are ceilings it cannot raise.
    auto_size: bool = True
    trade_pct: float = 10
    max_trade_pct: float = 40
    max_exposure_pct: float = 70
    daily_loss_pct: float = 30
    max_fee_pct: float = 6      # a trade so small that fees take more than this is not worth it
    trade_sol: float = 0.10
    max_trade_sol: float = 0.20
    max_open_positions: int = 5
    max_exposure_sol: float = 0.50
    reserve_sol: float = 0.05
    daily_loss_sol: float = 0.30
    total_loss_sol: float = 1.00
    reentry_cooldown_min: float = 60
    slippage_bps: int = 300
    # What paper trades are charged so results are not flattering.
    paper_slippage_pct: float = 1.5
    network_fee_sol: float = 0.0005
    token_account_rent_sol: float = 0.00204


@dataclass
class SafetyCfg:
    min_liquidity_usd: float = 15000
    max_rugcheck_score: float = 40
    max_top10_holders_pct: float = 35
    # Big old coins sit in exchange wallets, which look like a few giant holders.
    established_market_cap_usd: float = 50_000_000
    established_age_days: float = 180
    established_top10_holders_pct: float = 60
    max_roundtrip_loss_pct: float = 8


@dataclass
class Learning:
    live_min_trades: int = 100
    mute_after_trades: int = 12
    window: int = 40
    # Replay past ideas this often. A strategy that loses there stops buying. 0 turns it off.
    backtest_every_h: float = 12


@dataclass
class Leader:
    name: str = ""
    address: str = ""


@dataclass
class Copy:
    enabled: bool = True
    size_factor: float = 1.0
    max_delay_s: float = 45
    max_chase_pct: float = 12
    min_leader_sol: float = 0.25
    poll_s: float = 4
    require_vet: bool = True
    vet_transactions: int = 300
    leaders: list[Leader] = field(default_factory=list)
    exits: Exits = field(default_factory=lambda: Exits(25, 60, 0.5, 25, 720))


@dataclass
class Snipe:
    enabled: bool = True
    size_factor: float = 0.5
    delay_s: float = 60
    max_creator_buy_sol: float = 3.0
    min_buys_m5: int = 40
    min_buy_ratio: float = 0.55
    min_market_cap_usd: float = 3000
    max_market_cap_usd: float = 40000
    exits: Exits = field(default_factory=lambda: Exits(30, 80, 0.5, 30, 30))


@dataclass
class Scalp:
    enabled: bool = True
    size_factor: float = 1.0
    poll_s: float = 20
    watch: list[str] = field(default_factory=list)
    min_liquidity_usd: float = 30000
    min_volume_m5_usd: float = 15000
    min_txns_m5: int = 60
    min_buy_ratio: float = 0.58
    min_change_m5_pct: float = 2
    max_change_m5_pct: float = 15
    min_age_min: float = 30
    exits: Exits = field(default_factory=lambda: Exits(8, 12, 0.5, 6, 15))


@dataclass
class Social:
    enabled: bool = False
    size_factor: float = 0.75
    accounts: list[str] = field(default_factory=list)
    poll_s: float = 60
    max_posts_per_day: int = 300
    exits: Exits = field(default_factory=lambda: Exits(20, 40, 0.5, 20, 60))


@dataclass
class News:
    enabled: bool = True
    size_factor: float = 0.75
    poll_s: float = 60
    max_age_min: float = 10
    feeds: list[str] = field(default_factory=list)
    keywords: dict[str, str] = field(default_factory=dict)
    exits: Exits = field(default_factory=lambda: Exits(12, 20, 0.5, 10, 60))


@dataclass
class Jarvis:
    enabled: bool = True
    port: int = 8777
    open_browser: bool = True
    call_me: str = "boss"
    fomo_wallet: str = ""   # public address only, watched but never traded


@dataclass
class Radar:
    enabled: bool = True
    every_min: float = 60
    stories: str = "stories.toml"
    coins_per_story: int = 3


@dataclass
class Config:
    mode: str = "paper"
    database: str = "memebot.db"
    exit_poll_s: float = 5
    risk: Risk = field(default_factory=Risk)
    safety: SafetyCfg = field(default_factory=SafetyCfg)
    learning: Learning = field(default_factory=Learning)
    copy: Copy = field(default_factory=Copy)
    snipe: Snipe = field(default_factory=Snipe)
    scalp: Scalp = field(default_factory=Scalp)
    social: Social = field(default_factory=Social)
    news: News = field(default_factory=News)
    jarvis: Jarvis = field(default_factory=Jarvis)
    radar: Radar = field(default_factory=Radar)

    @property
    def live(self) -> bool:
        return self.mode == "live"

    def strategy(self, name: str):
        return getattr(self, name)


@dataclass(repr=False)
class Secrets:
    """repr is disabled so a stray log line can never print a key."""
    jupiter_key: str = ""
    rpc_url: str = "https://api.mainnet-beta.solana.com"
    x_bearer: str = ""
    private_key: str = ""
    live_confirm: str = ""


def _merge(obj, data: dict, path: str):
    hints = typing.get_type_hints(type(obj))
    for key, value in data.items():
        where = f"{path}{key}"
        if key not in hints:
            raise ConfigError(f"unknown setting '{where}' (typo?)")
        current = getattr(obj, key)
        if dataclasses.is_dataclass(current):
            if not isinstance(value, dict):
                raise ConfigError(f"'{where}' must be a [section]")
            _merge(current, value, where + ".")
        elif hints[key] == list[Leader]:
            setattr(obj, key, [_merge(Leader(), item, where + ".") for item in value])
        else:
            number = isinstance(current, (int, float)) and not isinstance(current, bool)
            if number:
                ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            else:
                ok = isinstance(value, type(current))
            if not ok:
                raise ConfigError(f"'{where}' has the wrong type: {value!r}")
            setattr(obj, key, value)
    return obj


def validate(cfg: Config) -> Config:
    if cfg.mode not in ("paper", "live"):
        raise ConfigError("mode must be 'paper' or 'live'")
    r = cfg.risk
    for name in ("trade_sol", "max_trade_sol", "max_exposure_sol", "daily_loss_sol",
                 "total_loss_sol", "max_open_positions"):
        if getattr(r, name) <= 0:
            raise ConfigError(f"risk.{name} must be above 0")
    if r.trade_sol > r.max_trade_sol:
        raise ConfigError("risk.trade_sol cannot be above risk.max_trade_sol")
    for name in ("trade_pct", "max_trade_pct", "max_exposure_pct", "daily_loss_pct", "max_fee_pct"):
        if not 0 < getattr(r, name) <= 100:
            raise ConfigError(f"risk.{name} must be 0-100")
    if cfg.learning.backtest_every_h and cfg.learning.backtest_every_h < 1:
        raise ConfigError("learning.backtest_every_h must be 0 or at least 1")
    if cfg.radar.every_min < 10:
        raise ConfigError("radar.every_min cannot be below 10")
    if r.reserve_sol < 0:
        raise ConfigError("risk.reserve_sol cannot be negative")
    for name in ("copy", "snipe", "scalp", "social", "news"):
        ex = cfg.strategy(name).exits
        if not 0 < ex.stop_loss_pct < 100 or not 0 < ex.trail_pct < 100:
            raise ConfigError(f"{name}.exits stop_loss_pct and trail_pct must be 0-100")
        if not 0 < ex.take_profit_fraction <= 1 or ex.take_profit_pct <= 0 or ex.max_hold_min <= 0:
            raise ConfigError(f"{name}.exits take-profit / max_hold_min values are invalid")
    return cfg


def load_config(path: str | Path = "config.toml") -> Config:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"{path} not found. Run: cp config.example.toml {path}")
    try:
        data = tomllib.loads(path.read_text("utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from None
    return validate(_merge(Config(), data, ""))


def load_secrets(env_file: str | Path = ".env") -> Secrets:
    values: dict[str, str] = {}
    p = Path(env_file)
    if p.exists():
        for line in p.read_text("utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip().strip("'\"")

    def get(name: str, default: str = "") -> str:
        return os.environ.get(name) or values.get(name) or default

    return Secrets(get("JUPITER_API_KEY"), get("SOLANA_RPC_URL", Secrets.rpc_url),
                   get("X_BEARER_TOKEN"), get("SOLANA_PRIVATE_KEY"), get("LIVE_CONFIRM"))


def check_live(secrets: Secrets) -> None:
    if not secrets.private_key:
        raise ConfigError("live mode needs SOLANA_PRIVATE_KEY in .env")
    if secrets.live_confirm != LIVE_PHRASE:
        raise ConfigError(f"live mode needs LIVE_CONFIRM={LIVE_PHRASE} in .env")
