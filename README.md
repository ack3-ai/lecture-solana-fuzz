# Buyback on a mainnet fork with Wake.sol

[src/lib.rs](src/lib.rs) is an Anchor program that holds the owner’s USDC and, when the owner calls `buyback`, swaps all of it for SOL through the live Orca v2 SOL/USDC pool and sends the SOL to a fixed target.

## Set up

You need Python 3.13, `uv`, Rust with a default toolchain (`rustup default stable`) and the Solana SBF tools (`cargo build-sbf`). From the repository root:

```sh
uv sync --python 3.13
cargo build-sbf -- --locked
uv run --no-sync wake-sol gen --target-idl idl --strict
cp .env.example .env
```

In `.env`, set `ALCHEMY_API` to your Alchemy key (or a full Solana RPC URL), or to a 1Password reference such as `op://develop/ALCHEMY_API/credential` so the key never touches disk. Without it the tests are skipped.

## The fork

Wake.sol forks Solana mainnet: the real Orca program, pool and USDC mint are fetched the first time a test touches them, and `exclude=[PROGRAM_ID]` runs your local build of the buyback program in their place. With `USE_CACHE = True` in [tests/helpers.py](tests/helpers.py), the fetched accounts are saved in `fork-cache/` and later runs replay that snapshot, offline when no key is set. Delete the folder to take a fresh snapshot, or set `USE_CACHE = False` to read live state on every run. [Wake.sol forking guide](https://github.com/ack3-ai/wake.sol/blob/76e8931590c67199d2b50c52cf2076f1af29e2a7/docs/13-forking.md)

## Run the tests

Run each test with the command that matches `.env`. With a 1Password reference, `op run` resolves the key for that one command.

Unit test: one buyback, step by step, with the call trace printed.

```sh
# Key in .env
uv run --no-sync --env-file .env python -m pytest -q -s tests/test_fork.py
# 1Password reference in .env
op run --env-file .env -- uv run --no-sync python -m pytest -q -s tests/test_fork.py
```

Fuzz test: random deposits, buybacks, sandwiched buybacks and stranger calls, with every balance checked after each step. Replay a failure with `--seed <hex>` from the output.

```sh
# Key in .env
uv run --no-sync --env-file .env python -m pytest -q tests/test_fork_fuzz.py
# 1Password reference in .env
op run --env-file .env -- uv run --no-sync python -m pytest -q tests/test_fork_fuzz.py
```
