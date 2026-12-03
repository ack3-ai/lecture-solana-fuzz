"""Mainnet addresses and fork setup shared by the two fork tests."""
import os
from pathlib import Path
from typing import Any

import pytest
from wake_sol import Account, Pubkey, random, svm

from pytypes.buyback import PROGRAM_ID

ROOT = Path(__file__).resolve().parents[1]
SO = ROOT / "target/deploy/buyback.so"
SOL = 1_000_000_000  # lamports
USDC_UNIT = 1_000_000  # raw units per USDC
USDC = Pubkey("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
WSOL = Pubkey("So11111111111111111111111111111111111111112")

# Orca v2 SOL/USDC pool on mainnet.
ORCA = Pubkey("9W959DqEETiGZocYWCQPaJ6sBmUzgfxXfqGeTEdp3aQP")
POOL = Pubkey("EGZ7tiLeH62TPV1gL8WwbXGzEPa9zmcpVnnkPKKnrE2U")
POOL_AUTHORITY = Pubkey("JU8kmKzDHF9sXWsnoznaFDFezLsE5uomX2JkRMbmsQP")
WSOL_RESERVE = Pubkey("ANP74VNsHwSrq9uUSjiSNyNWvf6ZPrKTmE4gHoNd13Lg")
USDC_RESERVE = Pubkey("75HgnSvXbWKZBpZHveX68ZzAhDqMzNDS29X6BGLtxMo1")
LP_MINT = Pubkey("APDFRM3HMr8CAGXwKHiu2f5ePSpaiEJhaURwhsRrUUt9")
FEE_ACCOUNT = Pubkey("8JnSiuvQq3BVuCU3n4DrSTw9chBSPvEMswrhtifVkr1o")

# The pool accounts every `Buyback.buyback` passes on to Orca. Typed `Any` so that `**ORCA_POOL`
# type-checks against the builder's keyword arguments.
ORCA_POOL: dict[str, Any] = dict(
    orca_program=ORCA, pool=POOL, pool_authority=POOL_AUTHORITY, pool_wsol=WSOL_RESERVE,
    pool_usdc=USDC_RESERVE, pool_lp_mint=LP_MINT, pool_fee=FEE_ACCOUNT,
)

# True: pin mainnet state in CACHE. The first run records every account it reads there, and
# later runs read the same snapshot (offline when ALCHEMY_API is unset). Delete the folder to
# record a fresh snapshot. False: read live mainnet state on every run.
CACHE = ROOT / "fork-cache"
USE_CACHE = True


def alchemy_api():
    return os.environ.get("ALCHEMY_API", "").strip().strip("\"'")


def alchemy_url():
    key = alchemy_api()
    return key if key.startswith("http") else f"https://solana-mainnet.g.alchemy.com/v2/{key}"


def on_mainnet_fork(tmp_path, run):
    """Fork mainnet with the buyback program excluded, then call `run()`.

    `exclude=[PROGRAM_ID]` keeps the program off the fork, so the local build runs in its
    place. Wake.sol puts the RPC URL in its errors. They are re-raised with the key removed.
    The key is never held in an argument or local variable here, because pytest can print
    those in tracebacks.
    """
    recorded = USE_CACHE and CACHE.is_dir() and any(CACHE.iterdir())
    if alchemy_api().startswith("op://"):
        pytest.fail("ALCHEMY_API is a 1Password reference. Run under `op run --env-file .env --`.")
    if not alchemy_api() and not recorded:
        pytest.skip("Set ALCHEMY_API in .env to run the mainnet fork tests.")
    try:
        if not alchemy_api():
            svm.fork(cache=str(CACHE), offline=True, exclude=[PROGRAM_ID])
        else:
            # With USE_CACHE, cached accounts are read first and only misses are fetched.
            cache = CACHE if USE_CACHE else tmp_path / "fork-cache"
            svm.fork(alchemy_url(), cache=str(cache), exclude=[PROGRAM_ID])
        run()
    except AssertionError:
        raise
    except Exception as error:
        message = f"{type(error).__name__}: {error}".replace(alchemy_api(), "<ALCHEMY_API>")
        raise RuntimeError(message) from None


def named_account(name, lamports=0):
    """An account whose keypair comes from `name`, so its address is the same on every run
    and a recorded fork cache already contains it. The fuzz RNG is left untouched."""
    state = random.getstate()
    random.seed(f"wake-sol-lab:{name}")
    try:
        account = Account.new()
    finally:
        random.setstate(state)
    account.label = name
    if lamports:
        svm.airdrop(account, lamports)
    return account


def deal_usdc(account, amount):
    """Set a USDC account's balance directly, like Foundry's `deal`. USDC cannot be minted on
    a fork, because Circle holds the mint authority."""
    data = bytearray(account.data)
    data[64:72] = amount.to_bytes(8, "little")
    svm.set_account(account, lamports=account.lamports, owner=account.owner, data=bytes(data),
                    rent_epoch=account.rent_epoch)


def balance(token_account):
    """The `amount` field of an SPL token account."""
    return int.from_bytes(token_account.data[64:72], "little")
