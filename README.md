# Keel Finance

A local-first personal finance app. Import statements from your bank, credit cards, and brokerage;
it categorizes spending, finds recurring charges, fees, price hikes and duplicate charges, and
(optionally) asks Claude for a personalized plan to cut back.

Everything runs on your machine. Data lives in `~/.keel-finance/finance.db` and the server only
listens on `127.0.0.1`.

> **Not financial advice.** Keel is a personal tool. Its findings, projections and
> Claude's suggestions are estimates that can be wrong; check them before acting on them.

## Quick start

Runs on Windows, macOS and Linux. You need [uv](https://docs.astral.sh/uv/getting-started/installation/),
which installs the right Python for you.

```bash
uv sync
cp .env.example .env && chmod 600 .env   # then paste your API key into .env (optional, enables Claude)
uv run keel                      # opens http://127.0.0.1:8765
```

On Windows (PowerShell), use `copy .env.example .env` instead of the second line.

Settings are read from `.env` in the project folder, then `~/.keel-finance/.env`. Variables
already set in your shell take precedence over both. `.env` is git-ignored.

Want to try it first? Import the fictional files in `sample_data/` (regenerate with
`uv run python scripts/make_sample_data.py`), or use a throwaway database:
`uv run keel --db /tmp/demo.db`.

## On your phone

Every page works at phone size, with a tab bar at the bottom (Home, Spending, **Didn't buy**,
Net worth, More). To open it from your phone on your home Wi-Fi:

1. Add a passcode to `.env`: `KEEL_PASSCODE=something-long` (6+ characters).
2. Start with `uv run keel --lan` (or set `KEEL_LAN=1`). It prints the address
   to open, like `http://192.168.1.20:8765` (on a Mac, also `http://your-mac.local:8765`).
   If your firewall asks whether to allow incoming connections, allow it.
3. On the phone, open that address, sign in once (it remembers the phone for 90 days), then
   Share → **Add to Home Screen**.

This computer never asks for the passcode. Without one, the app refuses to open to the network.
It's plain HTTP on your home network, so don't use it on public Wi-Fi, and your computer has to
be awake with the app running. To reach it away from home, a private network like Tailscale works:
connect to the computer's Tailscale address directly, not through `tailscale serve`.

## Getting your data in

| Source | What to download | Notes |
|---|---|---|
| Bank / credit card | **QFX/OFX** ("Quicken" / "Money") or **CSV** | QFX also carries balances. CSV column layouts are auto-detected. |
| Card CSVs with positive purchases (Amex, Discover) | CSV | Detected automatically, or choose it on the import form. |
| Brokerage | Positions **CSV** (Symbol / Quantity / Value) or investment **OFX** | Shows holdings, allocation, and gain/loss. |
| PDF statements | Not yet supported | Use the CSV/QFX export next to the PDF. |

Re-importing overlapping date ranges is safe: duplicates are skipped. Each import can be undone.

### Inbox folder

Besides uploading in the browser, you can drop files into `inbox/` in the project folder
(git-ignored; change it with `KEEL_INBOX`). The app creates one subfolder per account:

```
inbox/
  Chase Sapphire/      files here import into "Chase Sapphire" automatically
  statement.qfx        top-level files wait on the Import page for you to pick an account
  _imported/2026-11/   imported files are moved here; files that fail stay where they are
```

The inbox is scanned when the app starts and whenever you click **Scan inbox** on the Import page.
Renaming an account renames its folder. Tip: point your browser's download location at an
account's folder.

### Bank sync (SimpleFIN)

Instead of downloading statements, you can pull transactions automatically through
[SimpleFIN Bridge](https://www.simplefin.org/) (about $15/year, read-only):

1. Sign up for SimpleFIN Bridge and connect your bank and card logins there.
2. Create a setup token for a new app and paste it into **Accounts → Bank sync**.
3. Link each bank account to an app account (an existing one or a new one).

The app checks for new data every 4 hours while it's running (`KEEL_SYNC_HOURS`) and on
**Sync now**. SimpleFIN refreshes from banks about once a day, so expect new transactions within
a day, sometimes sooner. Pending charges show up marked *pending* and update when they post.

Synced transactions are matched against statements you've already imported (same account and
amount, dates within 3 days), so linking an account with history doesn't duplicate it, and
importing a statement later doesn't either. The access key SimpleFIN issues is stored in your
local database; **Disconnect** removes it (also delete the app's token in SimpleFIN Bridge to
revoke it there).

### Investment accounts

Mark brokerage and retirement accounts as **Investment / brokerage**. Nothing inside them counts as
spending or income: buys, sells and fees are "Investment activity", dividends and interest are
"Dividends & Interest" (totaled per account on the Accounts page), and contributions or
withdrawals are "Transfer". Changing an account's type re-categorizes its transactions (your
manual choices are kept). Holdings come from a positions CSV or an OFX/QFX file.

### Crypto wallets

For a hardware wallet or anything else without a feed, use **Net worth → Add crypto wallet** and
enter how many of each coin you hold. The app values them hourly (while running) at Coinbase's
public prices. It downloads Coinbase's full price list, so it never reveals which coins you hold.

## Retirement

**Retirement** projects your savings year by year from today's balances (by tax treatment, from
Net worth) and your actual spending (everyday spending and home projects separately). It runs
2,000 market scenarios in the browser, so sliders update instantly, and shows the chance the money
lasts, affordable spending, and a table of retirement ages. Everything is in today's dollars; taxes
are a simplified estimate. Inputs and the latest results are saved, and Ask Claude can discuss them.

## How categorization works

1. A category you set by hand always wins.
2. **Merchant memory.** When you correct one transaction, all of that merchant's transactions follow, and so do future imports.
3. Your rules, then ~200 built-in rules (whole-word match on the description).
4. Whatever's left: click **Categorize with Claude** (sends only merchant names, a sample
   description with digit runs scrubbed, and typical amounts).

Card payments and transfers between your own accounts are categorized as **Transfer** and
excluded from spending, so card purchases aren't counted twice.

## Finding savings

The **Cut back** page runs these local detectors (no AI):

- recurring charges and subscriptions, with price-increase detection
- fees and interest
- possible duplicate charges
- month-over-month category spikes
- what trimming your biggest discretionary categories is worth
- idle cash in checking

**Generate plan** sends aggregated totals (by month, category, and merchant, plus recurring charges)
to Claude (`claude-opus-5-5`, override with `KEEL_MODEL`) for a ranked, specific savings
plan. Use "Preview exactly what's sent" to see the payload. Set `KEEL_DISABLE_AI=1` to
turn every AI feature off.

## Next steps

The dashboard shows your top three **next steps**, and **More → Next steps** lists them all, grouped
into saving, retirement, and keeping your numbers current. They're worked out locally (no AI) from
your own data every time you open the page, so they change as your situation does:

- pay down a card balance that's charging interest
- build a cash cushion of three months' spending, or put cash beyond six months to work
- raise your savings rate toward 15%, and the biggest single saving the Cut back page found
- move money you've saved toward your goals
- add retirement accounts, notice a year with no contributions, set up the retirement plan, close
  the gap when the plan falls short of your confidence target (retire later or spend less), revisit
  a plan that's months old, and catch-up contributions from age 50
- import recent statements and update stale balances

**Not now** hides a suggestion for a month and **Done** for six months; it comes back if it still
applies. Ask Claude sees the current list too. These are rules of thumb, not personal financial advice.

## Ask Claude

The **Ask Claude** page is a chat about your finances (also reachable from "Discuss this plan with
Claude" on the Cut back page). Each chat starts with a snapshot of your data: totals, categories,
recurring charges, findings, the savings plan, savings goals, balances/holdings, and the last 12
months of transactions (date, account name, merchant, category, amount; no raw statement text or
account numbers). The snapshot is frozen for that chat; if you import more statements, start a new
chat to include them. Chats are saved locally. "See exactly what's sent" shows the full context.

## Admin

**Admin** (in the top menu, or More on a phone) shows where your data lives, which settings files were
loaded, the Claude model, and a **Claude request log**: every request the app sends to Claude (chat
turns, categorization, savings plans) with the full system prompt, messages, reply, token counts and
any error. Click an entry to read it, or open **Raw JSON**. The newest 300 are kept in your local
database; **Clear log** deletes them.

## Backups

Keel copies your database once a day while it runs (and at startup if the last copy is over a day
old) to `backups/` next to the database. It keeps the newest 7 plus one from each of the last 12
months, and checks each copy as it's made. **Admin → Back up now** makes one on demand.

To restore: stop Keel, copy a backup over `finance.db`, and start it again.

The copies sit on the same disk as your data, so they protect against mistakes, not a dead disk. Set
`KEEL_BACKUP_DIR` to an external drive for that. A folder synced to a cloud service works too, but
that puts your financial history on someone else's servers. `KEEL_DISABLE_BACKUP=1` turns backups off.

## Savings goals

The **Savings** page turns money you didn't spend into transfers toward goals (e.g. an emergency
fund and a trip). Each goal can be fed by:

- **A cancelled subscription.** Each time it would have been charged and your imported statements
  show it wasn't, its amount counts as saved. If the merchant charges again, it's flagged.
- **Spending less on a category.** Your usual monthly amount is frozen when you start; each complete
  month you spend under it, the difference counts.
- **Skips ("Didn't buy it?").** On the Dashboard and Savings page, tap a button when you pass on
  something. The buttons come from what you buy often, at your usual price (coffee, dining…), plus
  anything you've logged before; "Something else…" takes any amount and date. Skips go to an
  **Invest what I skip** goal pointed at the brokerage account you deposit into most (change it with
  the goal's Edit). The card shows what's ready to invest and what it could grow to by your planned
  retirement age, using the Retirement page's return assumptions.

"Ready to move" shows what to transfer per goal. Make the transfer in your bank's app; when you
import the statement, transfers matching the amount exactly (for one goal, or the total across goals)
are matched automatically. Others are listed for you to assign or dismiss, and "Mark as moved"
covers transfers you won't import. Set a goal's savings account to recognize deposits into it.

## Development

```bash
uv run pytest            # tests, including a full web smoke test and mocked Claude calls
uv run keel --reload --no-browser
```

Layout: `importers/` (CSV, OFX → `ParsedStatement`), `store.py` (dedup + save), `categorize.py`,
`insights.py` (detectors), `analytics.py` (aggregates), `ai.py` (Claude), `web.py` + `templates/`.

## Roadmap

- Plaid sync: implement a source that returns `ParsedStatement` (use Plaid's `transaction_id` as
  `external_id`); `store.save_statement` handles the rest.
- PDF statement import
- Budgets per category with alerts
- Investment fee analysis (expense ratios) and allocation drift

## Security

See [SECURITY.md](SECURITY.md) for how the app is meant to be run and how to report a vulnerability.

## License

[MIT](LICENSE). Bundled browser libraries keep their own licenses; see
[`src/keel_finance/static/vendor/README.md`](src/keel_finance/static/vendor/README.md).
