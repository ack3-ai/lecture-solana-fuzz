"""Buyback on a mainnet fork: the live Orca v2 pool and the local program build.

Opt-in. Set ALCHEMY_API in .env (the API key, or a full Solana RPC URL), then run

    uv run --no-sync --env-file .env python -m pytest -q -s tests/test_fork.py
"""
from typing import Any

from wake_sol import Account, AnchorError, must_fail, svm

from helpers import (
    ORCA, ORCA_POOL, POOL, SO, SOL, USDC, USDC_RESERVE, USDC_UNIT, WSOL, WSOL_RESERVE,
    balance, deal_usdc, named_account, on_mainnet_fork,
)
from pytypes.buyback import PROGRAM_ID, Buyback

DEPOSIT = 5_000 * USDC_UNIT  # Buys about 75 SOL from the ~17k SOL pool


def test_buyback_on_mainnet_fork(tmp_path):
    def run():
        svm.add_program_from_file(PROGRAM_ID, str(SO))
        config, _ = Account.find_program_address([b"buyback"], PROGRAM_ID)
        config.label = "config"
        owner = named_account("owner", 10 * SOL)
        target = named_account("target")
        owner.tx(Buyback.initialize(target.pubkey, owner=owner, config=config))

        # The owner's USDC, the treasury's USDC (owned by the config PDA), the target's wSOL.
        owner.tx(
            svm.token.create_ata(owner, owner, USDC),
            svm.token.create_ata(owner, config, USDC),
            svm.token.create_ata(owner, target, WSOL),
        )
        owner_usdc = Account(svm.token.ata_address(owner, USDC))
        treasury_usdc = Account(svm.token.ata_address(config, USDC))
        target_wsol = Account(svm.token.ata_address(target, WSOL))

        deal_usdc(owner_usdc, DEPOSIT)
        owner.tx(Buyback.deposit(DEPOSIT, owner=owner, config=config, owner_usdc=owner_usdc,
                                 treasury_usdc=treasury_usdc, usdc_mint=USDC))

        accounts: dict[str, Any] = dict(
            owner=owner, config=config, target=target, treasury_usdc=treasury_usdc,
            target_wsol=target_wsol, **ORCA_POOL,
        )

        # Only the owner can buy back.
        mallory = named_account("mallory", SOL)
        as_mallory: dict[str, Any] = {**accounts, "owner": mallory}
        with must_fail(AnchorError.ConstraintHasOne):
            mallory.tx(Buyback.buyback(0, **as_mallory))

        # Preview the fill without changing state: `buyback` returns the lamports it sends.
        expected = owner.simulate(Buyback.buyback(0, **accounts)).return_value
        # Raw balances to whole tokens first: USDC has 6 decimals, SOL has 9.
        usdc, sol = balance(Account(USDC_RESERVE)) / USDC_UNIT, balance(Account(WSOL_RESERVE)) / SOL
        print(f"preview: {expected / SOL:.4f} SOL for {DEPOSIT / USDC_UNIT:.2f} USDC")
        print(f"pool price before: {usdc / sol:.4f} USDC/SOL")

        # A minimum one lamport above what the pool pays fails.
        with must_fail(Buyback.BelowMinOut):
            owner.tx(Buyback.buyback(expected + 1, **accounts))

        # With a minimum 2% below the preview, the SOL goes to the target and the treasury empties.
        usdc_before = balance(Account(USDC_RESERVE))
        receipt = owner.tx(Buyback.buyback(expected * 98 // 100, **accounts))
        print(receipt.call_trace)

        spent = balance(Account(USDC_RESERVE)) - usdc_before
        received = balance(target_wsol)
        usdc, sol = balance(Account(USDC_RESERVE)) / USDC_UNIT, balance(Account(WSOL_RESERVE)) / SOL
        print(f"live: {spent / USDC_UNIT:.2f} USDC -> {received / SOL:.4f} SOL to the target")
        print(f"pool price after: {usdc / sol:.4f} USDC/SOL")
        assert any(ix.program_id == ORCA for ix in receipt.call_trace[0].inner)
        assert received == expected
        # Orca rounds the input down to what the curve can price exactly. The dust stays.
        assert balance(treasury_usdc) == DEPOSIT - spent < 10
        # The pool and Orca came from mainnet. The program did not.
        forked = {account.pubkey for account in svm.forked_accounts()}
        assert {ORCA, POOL, USDC, USDC_RESERVE} <= forked

    on_mainnet_fork(tmp_path, run)
