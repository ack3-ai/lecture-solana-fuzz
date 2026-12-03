use anchor_lang::prelude::*;
use anchor_lang::solana_program::{
    instruction::{AccountMeta, Instruction},
    program::invoke_signed,
};
use anchor_spl::token::{self, Mint, Token, TokenAccount, TransferChecked};

declare_id!("931g7Vh95rMzYinHbNaKP2Mo5DG8z7ZPhjnw8E19iLCo");

const USDC: Pubkey = pubkey!("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v");
const WSOL: Pubkey = pubkey!("So11111111111111111111111111111111111111112");

// Orca v2 SOL/USDC pool. `buyback` only swaps through this pool.
const ORCA: Pubkey = pubkey!("9W959DqEETiGZocYWCQPaJ6sBmUzgfxXfqGeTEdp3aQP");
const POOL: Pubkey = pubkey!("EGZ7tiLeH62TPV1gL8WwbXGzEPa9zmcpVnnkPKKnrE2U");
const POOL_AUTHORITY: Pubkey = pubkey!("JU8kmKzDHF9sXWsnoznaFDFezLsE5uomX2JkRMbmsQP");
const POOL_WSOL: Pubkey = pubkey!("ANP74VNsHwSrq9uUSjiSNyNWvf6ZPrKTmE4gHoNd13Lg");
const POOL_USDC: Pubkey = pubkey!("75HgnSvXbWKZBpZHveX68ZzAhDqMzNDS29X6BGLtxMo1");
const POOL_LP_MINT: Pubkey = pubkey!("APDFRM3HMr8CAGXwKHiu2f5ePSpaiEJhaURwhsRrUUt9");
const POOL_FEE: Pubkey = pubkey!("8JnSiuvQq3BVuCU3n4DrSTw9chBSPvEMswrhtifVkr1o");

const MIN_BUYBACK: u64 = 1_000_000; // 1 USDC. Orca rejects swaps of dust (ZeroTradingTokens).

/// The owner deposits USDC and later buys SOL with all of it. The SOL goes straight to the
/// target. USDC leaves the treasury only as SOL sent to the target, never back to the owner.
#[program]
pub mod buyback {
    use super::*;

    /// Record the owner and the target. It can run once.
    /// In production, restrict this to the upgrade authority so nobody else can claim the
    /// contract between deployment and initialization.
    pub fn initialize(ctx: Context<Initialize>, target: Pubkey) -> Result<()> {
        let config = &mut ctx.accounts.config;
        config.owner = ctx.accounts.owner.key();
        config.target = target;
        config.bump = ctx.bumps.config;
        Ok(())
    }

    /// Move USDC from the owner's wallet into the treasury.
    pub fn deposit(ctx: Context<Deposit>, amount: u64) -> Result<()> {
        require!(amount > 0, BuybackError::ZeroAmount);
        let accounts = ctx.accounts;
        token::transfer_checked(
            CpiContext::new(
                accounts.token_program.to_account_info(),
                TransferChecked {
                    from: accounts.owner_usdc.to_account_info(),
                    mint: accounts.usdc_mint.to_account_info(),
                    to: accounts.treasury_usdc.to_account_info(),
                    authority: accounts.owner.to_account_info(),
                },
            ),
            amount,
            accounts.usdc_mint.decimals,
        )
    }

    /// Swap all the treasury's USDC for SOL through Orca and send the SOL (as wSOL) to the
    /// target. Only the owner can call it. Returns the lamports the target received, so a
    /// client can simulate it to preview the fill.
    pub fn buyback(ctx: Context<Buyback>, min_sol_out: u64) -> Result<u64> {
        let accounts = ctx.accounts;
        let amount_in = accounts.treasury_usdc.amount;
        require!(amount_in >= MIN_BUYBACK, BuybackError::NothingToBuy);

        // Orca v2 (SPL Token Swap) `Swap`: tag 1, amount_in, minimum_amount_out.
        // The minimum is 0 here; the program checks what the target received below.
        let mut data = vec![1u8];
        data.extend_from_slice(&amount_in.to_le_bytes());
        data.extend_from_slice(&0u64.to_le_bytes());
        let swap = Instruction {
            program_id: ORCA,
            accounts: vec![
                AccountMeta::new_readonly(POOL, false),
                AccountMeta::new_readonly(POOL_AUTHORITY, false),
                AccountMeta::new_readonly(accounts.config.key(), true),
                AccountMeta::new(accounts.treasury_usdc.key(), false),
                AccountMeta::new(POOL_USDC, false),
                AccountMeta::new(POOL_WSOL, false),
                AccountMeta::new(accounts.target_wsol.key(), false),
                AccountMeta::new(POOL_LP_MINT, false),
                AccountMeta::new(POOL_FEE, false),
                AccountMeta::new_readonly(token::ID, false),
            ],
            data,
        };
        let bump = [accounts.config.bump];
        let signer_seeds: &[&[&[u8]]] = &[&[b"buyback", &bump]];
        let before = accounts.target_wsol.amount;
        invoke_signed(
            &swap,
            &[
                accounts.pool.to_account_info(),
                accounts.pool_authority.to_account_info(),
                accounts.config.to_account_info(),
                accounts.treasury_usdc.to_account_info(),
                accounts.pool_usdc.to_account_info(),
                accounts.pool_wsol.to_account_info(),
                accounts.target_wsol.to_account_info(),
                accounts.pool_lp_mint.to_account_info(),
                accounts.pool_fee.to_account_info(),
                accounts.token_program.to_account_info(),
            ],
            signer_seeds,
        )?;
        accounts.target_wsol.reload()?;
        let received = accounts.target_wsol.amount - before;
        // The owner sets `min_sol_out` a little below the quote, so a bot that sandwiches the
        // buyback can take at most that much. Only the owner can call `buyback`; a permissionless
        // version would also need an oracle price, because the caller would choose the minimum.
        require!(received >= min_sol_out, BuybackError::BelowMinOut);
        Ok(received)
    }
}

/// The contract's settings. Its PDA also owns the treasury's USDC account and signs for it.
#[account]
#[derive(InitSpace)]
pub struct Config {
    pub owner: Pubkey,
    pub target: Pubkey,
    pub bump: u8,
}

#[derive(Accounts)]
pub struct Initialize<'info> {
    #[account(mut)]
    pub owner: Signer<'info>,
    #[account(init, payer = owner, space = 8 + Config::INIT_SPACE, seeds = [b"buyback"], bump)]
    pub config: Account<'info, Config>,
    pub system_program: Program<'info, System>,
}

#[derive(Accounts)]
pub struct Deposit<'info> {
    pub owner: Signer<'info>,
    #[account(seeds = [b"buyback"], bump = config.bump, has_one = owner)]
    pub config: Account<'info, Config>,
    #[account(mut, associated_token::mint = usdc_mint, associated_token::authority = owner)]
    pub owner_usdc: Account<'info, TokenAccount>,
    #[account(mut, associated_token::mint = usdc_mint, associated_token::authority = config)]
    pub treasury_usdc: Account<'info, TokenAccount>,
    #[account(address = USDC)]
    pub usdc_mint: Account<'info, Mint>,
    pub token_program: Program<'info, Token>,
}

#[derive(Accounts)]
pub struct Buyback<'info> {
    pub owner: Signer<'info>,
    #[account(seeds = [b"buyback"], bump = config.bump, has_one = owner, has_one = target)]
    pub config: Account<'info, Config>,
    /// CHECK: `has_one = target` pins it. It only owns `target_wsol`.
    pub target: UncheckedAccount<'info>,
    #[account(mut, associated_token::mint = USDC, associated_token::authority = config)]
    pub treasury_usdc: Account<'info, TokenAccount>,
    #[account(mut, associated_token::mint = WSOL, associated_token::authority = target)]
    pub target_wsol: Account<'info, TokenAccount>,
    /// CHECK: Pinned to the Orca v2 program.
    #[account(address = ORCA)]
    pub orca_program: UncheckedAccount<'info>,
    /// CHECK: Pinned to the SOL/USDC pool.
    #[account(address = POOL)]
    pub pool: UncheckedAccount<'info>,
    /// CHECK: Pinned. Orca derives and verifies it.
    #[account(address = POOL_AUTHORITY)]
    pub pool_authority: UncheckedAccount<'info>,
    /// CHECK: Pinned pool reserve.
    #[account(mut, address = POOL_WSOL)]
    pub pool_wsol: UncheckedAccount<'info>,
    /// CHECK: Pinned pool reserve.
    #[account(mut, address = POOL_USDC)]
    pub pool_usdc: UncheckedAccount<'info>,
    /// CHECK: Pinned LP mint.
    #[account(mut, address = POOL_LP_MINT)]
    pub pool_lp_mint: UncheckedAccount<'info>,
    /// CHECK: Pinned fee account.
    #[account(mut, address = POOL_FEE)]
    pub pool_fee: UncheckedAccount<'info>,
    pub token_program: Program<'info, Token>,
}

#[error_code]
pub enum BuybackError {
    #[msg("The amount must be greater than zero.")]
    ZeroAmount,
    #[msg("The treasury holds less than 1 USDC.")]
    NothingToBuy,
    #[msg("The swap paid less than the owner's minimum.")]
    BelowMinOut,
}
