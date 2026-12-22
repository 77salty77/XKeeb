"""Checks a token must pass before any buy. If a check cannot be completed, the answer is no."""
from __future__ import annotations

from .config import SafetyCfg
from .models import Quote, Snapshot
from .net import HttpError
from .services import WSOL, DexScreener, Jupiter, NoRoute, Rpc, RugCheck, num

# Token-2022 features that let a creator tax, block or seize your tokens.
BAD_EXTENSIONS = {"transferFeeConfig", "permanentDelegate", "transferHook", "nonTransferable",
                  "defaultAccountState", "pausableConfig", "confidentialTransferMint"}


class Unsafe(Exception):
    pass


def check_mint(info: dict | None) -> None:
    if info is None:
        raise Unsafe("not a token address")
    if info.get("mintAuthority"):
        raise Unsafe("creator can still print more tokens")
    if info.get("freezeAuthority"):
        raise Unsafe("creator can freeze your tokens")
    bad = {e.get("extension") for e in info.get("extensions") or []} & BAD_EXTENSIONS
    if bad:
        raise Unsafe(f"dangerous token feature: {', '.join(sorted(bad))}")


def top10_pct(report: dict) -> float:
    """Top holders' share, leaving out pools and lockers, which are not people."""
    known = report.get("knownAccounts") or {}
    skip = {a for a, v in known.items()
            if isinstance(v, dict) and str(v.get("type", "")).upper() in ("AMM", "LOCKER")}
    pcts = [num(h.get("pct")) for h in report.get("topHolders") or []
            if h.get("address") not in skip and h.get("owner") not in skip]
    return sum(sorted(pcts, reverse=True)[:10])


def check_report(report: dict, cfg: SafetyCfg, snap: Snapshot) -> None:
    if report.get("rugged"):
        raise Unsafe("marked as rugged")
    score = report.get("score_normalised")
    if score is None:
        raise Unsafe("RugCheck gave no score")
    if num(score) > cfg.max_rugcheck_score:
        raise Unsafe(f"RugCheck risk {num(score):.0f} above {cfg.max_rugcheck_score:.0f}")
    if not report.get("topHolders"):
        raise Unsafe("holder list unavailable")
    share = top10_pct(report)
    established = (snap.market_cap_usd >= cfg.established_market_cap_usd
                   and snap.age_min >= cfg.established_age_days * 1440)
    if share > (cfg.established_top10_holders_pct if established else cfg.max_top10_holders_pct):
        raise Unsafe(f"top 10 holders own {share:.0f}%")


class Safety:
    def __init__(self, cfg: SafetyCfg, rpc: Rpc, jup: Jupiter, dex: DexScreener, rug: RugCheck):
        self.cfg, self.rpc, self.jup, self.dex, self.rug = cfg, rpc, jup, dex, rug

    async def roundtrip(self, mint: str, lamports: int, max_loss: float = 100) -> Quote:
        """Quote a buy and the sale straight back. Exposes honeypots and thin pools."""
        try:
            buy = await self.jup.order(WSOL, mint, lamports)
            back = await self.jup.order(mint, WSOL, buy.amount_out)
        except NoRoute as e:
            raise Unsafe(f"cannot buy and sell it: {e}") from None
        loss = 100 * (1 - back.amount_out / lamports)
        if loss > min(max_loss, self.cfg.max_roundtrip_loss_pct):
            raise Unsafe(f"buying and selling back loses {loss:.1f}%")
        return buy

    async def check(self, mint: str, lamports: int, new_launch: bool = False,
                    max_loss: float = 100) -> tuple[Snapshot, Quote]:
        try:
            check_mint(await self.rpc.mint_info(mint))
            snap = (await self.dex.snapshots([mint])).get(mint)
            if not snap:
                raise Unsafe("no market data")
            # Bonding-curve launches have no pool yet; the round trip covers them.
            on_curve = new_launch and snap.liquidity_usd is None
            if not on_curve and (snap.liquidity_usd or 0) < self.cfg.min_liquidity_usd:
                raise Unsafe(f"liquidity only ${snap.liquidity_usd or 0:,.0f}")
            try:
                report = await self.rug.report(mint)
            except HttpError as e:
                if e.status == 400:  # its answer for coins it has not looked at yet
                    raise Unsafe("RugCheck has no report on it yet") from None
                raise
            check_report(report, self.cfg, snap)
            return snap, await self.roundtrip(mint, lamports, max_loss)
        except HttpError as e:
            raise Unsafe(f"could not check: {e}") from None
