"""Fuzz the buyback contract on a mainnet fork.

The owner deposits and buys back against the live pool. A bot sandwiches some buybacks, and a
stranger calls owner-only instructions. After every flow the invariant compares the owner's
USDC, the treasury and the target's SOL with a Python model.

    uv run --no-sync --env-file .env python -m pytest -q tests/test_fork_fuzz.py
"""
import logging
import struct
from collections import defaultdict
from typing import Any

from wake_sol import (
    TOKEN_PROGRAM_ID, Account, AnchorError, FuzzTest, Instruction, TokenError, flow, invariant,
    must_fail, random, signer, svm, writable,
)

from helpers import (
    FEE_ACCOUNT, LP_MINT, ORCA, ORCA_POOL, POOL, POOL_AUTHORITY, SO, SOL, USDC, USDC_RESERVE,
    USDC_UNIT, WSOL, WSOL_RESERVE, balance, deal_usdc, named_account, on_mainnet_fork,
)
from pytypes.buyback import PROGRAM_ID, Buyback

MAX_TOP_UP = 10_000  # USDC the owner receives before a deposit, at most
MIN_BUYBACK = USDC_UNIT  # matches src/lib.rs
BOT_USDC = 200_000 * USDC_UNIT

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)


def orca_swap(user, source, destination, amount_in, sol_to_usdc):
    """The bot's own trade: Orca v2 (SPL Token Swap) `Swap`, tag 1, with no minimum."""
    reserves = [WSOL_RESERVE, USDC_RESERVE] if sol_to_usdc else [USDC_RESERVE, WSOL_RESERVE]
    accounts = [
        POOL, POOL_AUTHORITY, signer(user), writable(source), writable(reserves[0]),
        writable(reserves[1]), writable(destination), writable(LP_MINT), writable(FEE_ACCOUNT),
        TOKEN_PROGRAM_ID,
    ]
    return Instruction(ORCA, accounts, struct.pack("<BQQ", 1, amount_in, 0))


class BuybackForkFuzz(FuzzTest):
    # Actors
    owner: Account
    target: Account
    bot: Account
    stranger: Account

    # Program and token accounts
    config: Account
    owner_usdc: Account
    treasury_usdc: Account
    target_wsol: Account
    bot_usdc: Account
    bot_wsol: Account
    stranger_usdc: Account

    # Accounts for `Buyback.deposit` and `Buyback.buyback`, signed by the owner
    deposit_accounts: dict[str, Any]
    buyback_accounts: dict[str, Any]

    # Model: the expected raw balance of each token account the contract touches
    token_balance: defaultdict[Account, int]

    def pre_sequence(self):
        """The SVM is wiped before every sequence, so rebuild it all."""
        svm.add_program_from_file(PROGRAM_ID, str(SO))
        self.config, _ = Account.find_program_address([b"buyback"], PROGRAM_ID)
        self.config.label = "config"

        self.owner = named_account("owner", 10 * SOL)
        self.target = named_account("target")
        self.owner.tx(Buyback.initialize(self.target.pubkey, owner=self.owner,
                                         config=self.config))

        self.bot = named_account("bot", SOL)
        self.stranger = named_account("stranger", SOL)
        self.owner.tx(
            svm.token.create_ata(self.owner, self.owner, USDC),
            svm.token.create_ata(self.owner, self.config, USDC),
            svm.token.create_ata(self.owner, self.target, WSOL),
            svm.token.create_ata(self.owner, self.bot, USDC),
            svm.token.create_ata(self.owner, self.bot, WSOL),
            svm.token.create_ata(self.owner, self.stranger, USDC),
        )
        self.owner_usdc = Account(svm.token.ata_address(self.owner, USDC))
        self.treasury_usdc = Account(svm.token.ata_address(self.config, USDC))
        self.target_wsol = Account(svm.token.ata_address(self.target, WSOL))
        self.bot_usdc = Account(svm.token.ata_address(self.bot, USDC))
        self.bot_wsol = Account(svm.token.ata_address(self.bot, WSOL))
        self.stranger_usdc = Account(svm.token.ata_address(self.stranger, USDC))
        deal_usdc(self.bot_usdc, BOT_USDC)

        self.deposit_accounts = dict(
            owner=self.owner, config=self.config, owner_usdc=self.owner_usdc,
            treasury_usdc=self.treasury_usdc, usdc_mint=USDC,
        )
        self.buyback_accounts = dict(
            owner=self.owner, config=self.config, target=self.target,
            treasury_usdc=self.treasury_usdc, target_wsol=self.target_wsol, **ORCA_POOL,
        )

        # Seeded so the invariant checks these accounts from the first flow, before any flow
        # touches them. Another account only needs `+=` to be tracked.
        self.token_balance = defaultdict(int, dict.fromkeys(
            [self.owner_usdc, self.treasury_usdc, self.target_wsol], 0
        ))

    def pre_flow(self, flow):
        svm.expire_blockhash()  # Each flow lands in a new block, so repeats are not duplicates

    @flow()
    def deposit(self) -> str | None:
        # The owner receives more USDC first. USDC cannot be minted on a fork, because Circle
        # holds the mint authority, so the balance is written directly.
        self.token_balance[self.owner_usdc] += random.randint(1, MAX_TOP_UP) * USDC_UNIT
        deal_usdc(self.owner_usdc, self.token_balance[self.owner_usdc])

        # Mostly a random real amount, sometimes an edge case: 0, one raw unit, all, all + 1.
        available = self.token_balance[self.owner_usdc]
        edges = [0, 1, available, available + 1]
        amount = random.choice(edges + [random.randint(1, available)] * 4)
        if amount == 0:
            with must_fail(Buyback.ZeroAmount):
                self.owner.tx(Buyback.deposit(amount, **self.deposit_accounts))
            return "rejected; zero amount"

        if amount > available:
            with must_fail(TokenError.InsufficientFunds):
                self.owner.tx(Buyback.deposit(amount, **self.deposit_accounts))
            return "rejected; insufficient funds"

        self.owner.tx(Buyback.deposit(amount, **self.deposit_accounts))
        self.token_balance[self.owner_usdc] -= amount
        self.token_balance[self.treasury_usdc] += amount
        logger.info(f"Deposited {amount} USDC from wallet to treasury")

    @flow()
    def buyback(self) -> str | None:
        # `buyback` always spends the whole treasury, so the 1 USDC minimum applies to the
        # treasury's balance. Both conditions below fail with NothingToBuy; the separate reasons
        # show in the flow table that each was covered.
        if self.token_balance[self.treasury_usdc] == 0:
            with must_fail(Buyback.NothingToBuy):
                self.owner.tx(Buyback.buyback(0, **self.buyback_accounts))
            return "rejected; the treasury is empty"
        if self.token_balance[self.treasury_usdc] < MIN_BUYBACK:  # Dust, or a 1-unit deposit
            with must_fail(Buyback.NothingToBuy):
                self.owner.tx(Buyback.buyback(0, **self.buyback_accounts))
            return "rejected; the treasury holds less than 1 USDC"

        # Preview the fill without changing state: simulate with no minimum and read the
        # lamports `buyback` returns. Then the outcome is known before the real call.
        expected = self.owner.simulate(Buyback.buyback(0, **self.buyback_accounts)).return_value
        min_sol_out = random.choice([0, expected * 98 // 100, expected, expected + 1])
        if expected < min_sol_out:
            with must_fail(Buyback.BelowMinOut):
                self.owner.tx(Buyback.buyback(min_sol_out, **self.buyback_accounts))
            return "rejected; below the owner's minimum"

        usdc_before, sol_before = balance(Account(USDC_RESERVE)), balance(Account(WSOL_RESERVE))
        self.owner.tx(Buyback.buyback(min_sol_out, **self.buyback_accounts))
        received = sol_before - balance(Account(WSOL_RESERVE))
        assert received == expected
        self.token_balance[self.treasury_usdc] -= balance(Account(USDC_RESERVE)) - usdc_before
        self.token_balance[self.target_wsol] += received
        logger.info(f"Bought back {received} SOL from treasury to target")

    @flow()
    def sandwiched_buyback(self) -> str | None:
        """The owner signs a buyback with a minimum 2% below the preview. A bot buys SOL just
        before it lands and sells just after."""
        if self.token_balance[self.treasury_usdc] < MIN_BUYBACK:
            return "the treasury holds less than 1 USDC"
        preview = self.owner.simulate(Buyback.buyback(0, **self.buyback_accounts)).return_value
        min_sol_out = preview * 98 // 100

        # Each round trip pays Orca's fee twice, so the bot's wallet shrinks over time.
        front_run = min(random.choice([1_000, 20_000, 200_000]) * USDC_UNIT,
                        balance(self.bot_usdc))
        self.bot.tx(orca_swap(self.bot, self.bot_usdc, self.bot_wsol, front_run,
                              sol_to_usdc=False))

        # Preview again at the price the bot left.
        expected = self.owner.simulate(Buyback.buyback(0, **self.buyback_accounts)).return_value
        rejected = expected < min_sol_out  # The bot moved the price too far
        if rejected:
            with must_fail(Buyback.BelowMinOut):
                self.owner.tx(Buyback.buyback(min_sol_out, **self.buyback_accounts))
        else:
            usdc_before = balance(Account(USDC_RESERVE))
            sol_before = balance(Account(WSOL_RESERVE))
            self.owner.tx(Buyback.buyback(min_sol_out, **self.buyback_accounts))
            received = sol_before - balance(Account(WSOL_RESERVE))
            # The property: a sandwich can take at most the owner's 2% allowance.
            assert received == expected >= min_sol_out
            self.token_balance[self.treasury_usdc] -= balance(Account(USDC_RESERVE)) - usdc_before
            self.token_balance[self.target_wsol] += received
            logger.info(f"Bought back {received} SOL from treasury to target")

        # The bot sells its SOL back either way, so the pool returns close to its price.
        self.bot.tx(orca_swap(self.bot, self.bot_wsol, self.bot_usdc, balance(self.bot_wsol),
                              sol_to_usdc=True))
        if rejected:
            return "rejected; nothing moved"

    @flow()
    def stranger_calls_owner_instruction(self):
        """The stranger passes themself as the owner. `has_one = owner` rejects them."""
        deposit_as_stranger: dict[str, Any] = {
            **self.deposit_accounts, "owner": self.stranger, "owner_usdc": self.stranger_usdc,
        }
        buyback_as_stranger: dict[str, Any] = {**self.buyback_accounts, "owner": self.stranger}
        instruction = random.choice([
            Buyback.deposit(1, **deposit_as_stranger),
            Buyback.buyback(0, **buyback_as_stranger),
        ])
        with must_fail(AnchorError.ConstraintHasOne):
            self.stranger.tx(instruction)

    @invariant()
    def balances_match(self):
        for account, expected in self.token_balance.items():
            assert balance(account) == expected, account.pubkey


def test_buyback_sequences_on_mainnet_fork(tmp_path):
    on_mainnet_fork(tmp_path, lambda: BuybackForkFuzz.run(sequences_count=10, flows_count=1000))
