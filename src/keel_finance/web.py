"""Local web UI (FastAPI + server-rendered Jinja templates + htmx)."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import advice, ai, ailog, backup, dates, analytics, auth, categorize, chat, config, crypto, db, ingest, insights, networth, retire, savings, sync
from .importers import SUPPORTED

HERE = Path(__file__).parent
ACCOUNT_TYPES = [("checking", "Checking"), ("savings", "Savings"), ("credit_card", "Credit card"),
                 ("investment", "Investment / retirement"), ("loan", "Loan / mortgage"),
                 ("property", "Home / vehicle / property"), ("other", "Other")]
PAGE_SIZE = 100

@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    # Pick up anything dropped into the inbox while the app wasn't running.
    with db.session() as conn:
        app.state.startup_scan = ingest.scan(conn)
    # Background jobs: bank sync every few hours, crypto prices hourly. Off in tests.
    tasks = [] if os.environ.get("KEEL_DISABLE_SYNC") else [
        asyncio.create_task(sync.background_loop()), asyncio.create_task(crypto.background_loop())]
    # Daily backups run even with sync off; only an explicit setting (or the test suite) turns them off.
    if not os.environ.get("KEEL_DISABLE_BACKUP"):
        tasks.append(asyncio.create_task(backup.background_loop()))
    yield
    for task in tasks:
        task.cancel()


app = FastAPI(title="Keel", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")

OPEN_PATHS = ("/login", "/static/")  # reachable before signing in (the sign-in page and its styles/icon)


SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",  # no other site can show Keel in a frame and trick you into clicking
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",  # links out don't carry your search terms or filters
}


@app.middleware("http")
async def protect(request: Request, call_next):
    """Checks every request: other websites can't read or change your data, and other devices sign in."""
    response = await _check(request, call_next)
    response.headers.update(SECURITY_HEADERS)
    return response


async def _check(request: Request, call_next):
    local = auth.is_local(request.client.host if request.client else None)
    if local and auth.hostname(request.headers.get("host")) not in auth.LOCAL_NAMES:
        return PlainTextResponse("Open Keel at http://127.0.0.1 or http://localhost.", status_code=403)
    if request.method not in SAFE_METHODS and not auth.same_site(request.headers):
        return PlainTextResponse("Blocked: this request came from another website.", status_code=403)
    # Other devices (your phone) sign in with the passcode; this computer never has to.
    path = request.url.path
    if local or path.startswith(OPEN_PATHS) or auth.valid_session(request.cookies.get(auth.COOKIE)):
        return await call_next(request)
    if auth.passcode_problem():
        return PlainTextResponse("Keel is only available on the computer it runs on.", status_code=403)
    target = "/login?next=" + quote(path + (f"?{request.url.query}" if request.url.query else ""))
    if request.headers.get("hx-request"):
        return Response(status_code=401, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/", error: str = ""):
    return templates.TemplateResponse(request, "login.html", {"next": next, "error": error})


@app.post("/login")
def login(request: Request, passcode: str = Form(""), next: str = Form("/")):
    # Only paths on this site: browsers read "/\\evil.example" as "//evil.example", another site.
    back = next if next.startswith("/") and not next.startswith(("//", "/\\")) else "/"
    err = auth.attempt(request.client.host if request.client else "?", passcode)
    if err:
        return RedirectResponse(f"/login?next={quote(back)}&error={quote(err)}", status_code=303)
    resp = RedirectResponse(back, status_code=303)
    resp.set_cookie(auth.COOKIE, auth.session_token(), max_age=auth.MAX_AGE, httponly=True, samesite="lax")
    return resp


def _money(v: float | None, cents: bool = False) -> str:
    if v is None:
        return "—"
    s = f"{abs(v):,.2f}" if cents else f"{abs(v):,.0f}"
    return f"-${s}" if v < 0 else f"${s}"


templates.env.filters["money"] = _money
templates.env.filters["cents"] = lambda v: _money(v, cents=True)


def _localtime(v) -> str:
    """UTC timestamp (SQLite 'YYYY-MM-DD HH:MM:SS' or aware datetime) -> local, e.g. 'Nov 21, 8:15 AM'."""
    if not v:
        return ""
    dt = datetime.fromisoformat(v).replace(tzinfo=timezone.utc) if isinstance(v, str) else v
    dt = dt.astimezone()
    return f"{dates.day(dt)}, {dates.clock(dt)}"


templates.env.filters["localtime"] = _localtime
templates.env.filters["day_year"] = dates.day_year
templates.env.filters["stamp"] = lambda dt: f"{dates.day_year(dt)}, {dates.clock(dt)}"
templates.env.globals["ai_enabled"] = config.ai_enabled
templates.env.globals["account_types"] = dict(ACCOUNT_TYPES)
templates.env.globals["tax_treatments"] = networth.TAX_TREATMENTS


def _inbox_waiting() -> int:
    with db.session() as conn:
        p = ingest.pending(conn)
    return len(p["loose"]) + len(p["orphan_folders"])


templates.env.globals["inbox_waiting"] = _inbox_waiting


@functools.lru_cache(maxsize=None)
def _static_url(path: str) -> str:
    """/static/<path>?v=<content hash>: a changed file gets a new URL, so browsers never keep a stale copy."""
    try:
        digest = hashlib.sha256((HERE / "static" / path).read_bytes()).hexdigest()[:10]
    except OSError:
        return f"/static/{path}"
    return f"/static/{path}?v={digest}"


templates.env.globals["static"] = _static_url


def get_conn() -> Iterator[sqlite3.Connection]:
    with db.session() as conn:
        yield conn


def redirect(path: str, msg: str | None = None, error: bool = False) -> RedirectResponse:
    path, _, fragment = path.partition("#")
    if msg:
        sep = "&" if "?" in path else "?"
        path += f"{sep}{'error' if error else 'msg'}={quote(msg)}"
    return RedirectResponse(path + (f"#{fragment}" if fragment else ""), status_code=303)


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    ctx.setdefault("msg", request.query_params.get("msg"))
    ctx.setdefault("error", request.query_params.get("error"))
    return templates.TemplateResponse(request, name, ctx)


def _categories(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT name, kind, essential FROM categories ORDER BY kind DESC, name").fetchall()


# ------------------------------------------------------------------ dashboard

@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, months: int = 12, conn: sqlite3.Connection = Depends(get_conn)):
    rng = analytics.data_range(conn)
    if not rng:
        return render(request, "empty.html", db_file=str(config.db_path()).replace(str(Path.home()), "~", 1),
                      needs_key=config.ai_enabled() and not os.environ.get("ANTHROPIC_API_KEY"))
    start, end = rng
    month_list = [m for m in analytics.months_back(end, months) if m >= analytics.month_key(start)]
    totals = analytics.monthly_totals(conn, month_list)
    complete = set(analytics.complete_months(conn))
    full = [t for t in totals if t["month"] in complete] or totals
    avg_spend = sum(t["spending"] for t in full) / len(full)
    avg_income = sum(t["income"] for t in full) / len(full)
    period_start = max(start, date.fromisoformat(month_list[0] + "-01")).isoformat()
    cats = analytics.by_category(conn, period_start, end.isoformat())
    merchants = analytics.top_merchants(conn, period_start, end.isoformat(), limit=12)
    found, recurring = insights.generate(conn)
    nw = networth.current(conn)
    nw_value = nw.net if any(ln.value is not None and ln.included for ln in nw.lines) else None
    essential_total = sum(c["total"] for c in cats if c["essential"])
    total = sum(c["total"] for c in cats) or 1
    return render(
        request, "dashboard.html",
        months=months, start=start, end=end, net_worth=nw_value, totals=totals, complete=complete,
        avg_spend=avg_spend, avg_income=avg_income,
        savings_rate=(avg_income - avg_spend) / avg_income if avg_income > 0 else None,
        cats=cats, merchants=merchants, essential_share=essential_total / total,
        insights=found[:5], potential=sum(i.annual_savings for i in found), show_recent=True, **_skip_ctx(conn, "/"),
        n_full=len(full), steps=advice.visible(conn)[0], areas=advice.AREAS,
        recurring_total=sum(r.annual_cost for r in recurring if r.active),
        chart={
            "months": [t["month"] for t in totals],
            "spending": [t["spending"] for t in totals],
            "income": [t["income"] for t in totals],
            "partial": [t["month"] not in complete for t in totals],
            "cats": [c["category"] for c in cats[:10]],
            "catTotals": [c["total"] for c in cats[:10]],
        },
        balances=analytics.latest_balances(conn),
        savings_pending=savings.total_pending(conn),
    )


# --------------------------------------------------------------- transactions

@app.get("/transactions", response_class=HTMLResponse)
def transactions(request: Request, account: str = "", category: str = "", month: str = "", q: str = "",
                 page: str = "1", conn: sqlite3.Connection = Depends(get_conn)):
    # Filter forms submit empty strings for "All ...", so parse leniently instead of letting FastAPI reject them.
    account = int(account) if account.strip().isdigit() else None
    page = max(1, int(page)) if page.strip().isdigit() else 1
    q = q.strip()
    where, params = ["1=1"], []
    if account:
        where.append("t.account_id = ?"); params.append(account)
    if category == "__none__":
        where.append("t.category IS NULL")
    elif category:
        where.append("t.category = ?"); params.append(category)
    if month:
        where.append("substr(t.date, 1, 7) = ?"); params.append(month)
    if q:
        where.append("(t.description LIKE ? OR t.merchant LIKE ? OR t.notes LIKE ?)"); params += [f"%{q}%"] * 3
    w = " AND ".join(where)
    count, net = conn.execute(f"SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM transactions t WHERE {w}", params).fetchone()
    rows = conn.execute(
        f"""SELECT t.*, a.name AS account_name FROM transactions t JOIN accounts a ON a.id = t.account_id
            WHERE {w} ORDER BY t.date DESC, t.id DESC LIMIT ? OFFSET ?""",
        params + [PAGE_SIZE, (page - 1) * PAGE_SIZE],
    ).fetchall()
    uncategorized = conn.execute("SELECT COUNT(*) FROM transactions WHERE category IS NULL").fetchone()[0]
    months = [r[0] for r in conn.execute("SELECT DISTINCT substr(date, 1, 7) FROM transactions ORDER BY 1 DESC")]
    return render(
        request, "transactions.html", rows=rows, count=count, net=net, page=page, pages=max(1, -(-count // PAGE_SIZE)),
        categories=_categories(conn), accounts=conn.execute("SELECT id, name FROM accounts ORDER BY name").fetchall(),
        months=months, f={"account": account, "category": category, "month": month, "q": q}, uncategorized=uncategorized,
    )


@app.post("/transactions/{txn_id}/category", response_class=HTMLResponse)
def set_category(request: Request, txn_id: int, category: str = Form(""), conn: sqlite3.Connection = Depends(get_conn)):
    n = categorize.set_category(conn, txn_id, category or None, apply_to_merchant=bool(category))
    row = conn.execute("SELECT t.*, a.name AS account_name FROM transactions t JOIN accounts a ON a.id = t.account_id WHERE t.id = ?",
                       (txn_id,)).fetchone()
    resp = templates.TemplateResponse(request, "_txn_row.html", {"t": row, "categories": _categories(conn)})
    if n > 1:
        resp.headers["HX-Trigger"] = json.dumps({"toast": f"Also applied to {n - 1} other {row['merchant']} transaction(s), and remembered for future imports."})
    return resp


@app.post("/transactions/{txn_id}/notes")
def set_notes(txn_id: int, notes: str = Form(""), conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("UPDATE transactions SET notes = ? WHERE id = ?", (notes.strip() or None, txn_id))
    return HTMLResponse("")


@app.post("/transactions/ai-categorize")
def ai_categorize(conn: sqlite3.Connection = Depends(get_conn)):
    try:
        res = ai.categorize_uncategorized(conn)
    except ai.AIError as e:
        return redirect("/transactions?category=__none__", str(e), error=True)
    return redirect("/transactions", f"Claude categorized {res['transactions']} transactions across {res['merchants']} merchants. "
                                     "Correct any it got wrong and your choice will stick.")


# ----------------------------------------------------------------- next steps

@app.get("/next", response_class=HTMLResponse)
def next_steps(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    shown, hidden = advice.visible(conn)
    return render(request, "next.html", shown=shown, hidden=hidden, areas=advice.AREAS,
                  hidden_until=advice.hidden(conn), has_data=analytics.data_range(conn) is not None)


@app.post("/next/hide")
def next_hide(request: Request, key: str = Form(...), how: str = Form("later"), back: str = Form("/next"),
              conn: sqlite3.Connection = Depends(get_conn)):
    advice.hide(conn, key, how)
    if request.headers.get("hx-request"):
        return HTMLResponse("")
    msg = "Marked done. It won't come back for six months." if how == "done" else "Hidden for a month."
    return redirect(back if back.startswith("/") and not back.startswith("//") else "/next", msg)


@app.post("/next/unhide")
def next_unhide(key: str = Form(...), conn: sqlite3.Connection = Depends(get_conn)):
    advice.unhide(conn, key)
    return redirect("/next", "Showing it again.")


# --------------------------------------------------------------------- import

@app.get("/import", response_class=HTMLResponse)
def import_page(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    recent = conn.execute(
        "SELECT i.*, a.name AS account_name FROM imports i JOIN accounts a ON a.id = i.account_id ORDER BY i.id DESC LIMIT 15"
    ).fetchall()
    startup = getattr(request.app.state, "startup_scan", None)
    request.app.state.startup_scan = None  # show the startup scan summary once
    return render(request, "import.html", accounts=conn.execute("SELECT * FROM accounts ORDER BY name").fetchall(),
                  recent=recent, supported=SUPPORTED, types=ACCOUNT_TYPES, inbox=ingest.ensure_folders(conn),
                  pending=ingest.pending(conn), startup=startup, folder_name=ingest.folder_name)


@app.post("/import", response_class=HTMLResponse)
async def do_import(request: Request, files: list[UploadFile], account_id: str = Form(""), new_name: str = Form(""),
                    new_type: str = Form("checking"), new_institution: str = Form(""), sign_mode: str = Form("auto"),
                    conn: sqlite3.Connection = Depends(get_conn)):
    if account_id == "new" or not account_id:
        if not new_name.strip():
            return redirect("/import", "Choose an account or give the new account a name.", error=True)
        cur = conn.execute("INSERT INTO accounts(name, type, institution) VALUES (?, ?, ?)",
                           (new_name.strip(), new_type, new_institution.strip() or None))
        acct_id = cur.lastrowid
    else:
        acct_id = int(account_id)
    acct = conn.execute("SELECT * FROM accounts WHERE id = ?", (acct_id,)).fetchone()

    results = []
    for f in files:
        if f.filename:
            # Uploads are parsed in memory and never written to disk.
            results.append(ingest.import_bytes(conn, acct, f.filename, await f.read(), sign_mode))
    conn.commit()
    ingest.ensure_folders(conn)
    return render(request, "import_result.html", results=results, title=f"Import complete · {acct['name']}")


@app.post("/inbox/scan", response_class=HTMLResponse)
def inbox_scan(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    results = ingest.scan(conn)
    if not results:
        return redirect("/import", "No new files in your account folders.")
    return render(request, "import_result.html", results=results, title="Imported from inbox")


@app.post("/inbox/import", response_class=HTMLResponse)
def inbox_import(request: Request, filename: str = Form(...), account_id: int = Form(...),
                 conn: sqlite3.Connection = Depends(get_conn)):
    res = ingest.import_loose(conn, filename, account_id)
    return render(request, "import_result.html", results=[res], title="Imported from inbox")


@app.post("/inbox/open")
def inbox_open(conn: sqlite3.Connection = Depends(get_conn)):
    folder = ingest.ensure_folders(conn)
    if sys.platform == "darwin":
        subprocess.run(["open", str(folder)], check=False)
        return redirect("/import")
    return redirect("/import", f"Inbox folder: {folder}")


# ------------------------------------------------------------------- insights

@app.get("/insights", response_class=HTMLResponse)
def insights_page(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    found, recurring = insights.generate(conn)
    report = ai.latest_report(conn)
    if report:
        # Both timestamps come from SQLite's datetime('now'), so they compare as strings.
        changed = conn.execute("SELECT COUNT(*) FROM imports WHERE imported_at > ?", (report["created_at"],)).fetchone()[0]
        report["stale_imports"] = changed
    return render(request, "insights.html", insights=found, recurring=recurring, report=report,
                  potential=sum(i.annual_savings for i in found), has_data=analytics.data_range(conn) is not None)


@app.post("/insights/ai")
def run_ai_analysis(conn: sqlite3.Connection = Depends(get_conn)):
    try:
        ai.savings_analysis(conn)
    except ai.AIError as e:
        return redirect("/insights", str(e), error=True)
    return redirect("/insights#ai", "Claude's savings plan is ready.")


@app.get("/insights/ai/preview", response_class=HTMLResponse)
def preview_ai_payload(conn: sqlite3.Connection = Depends(get_conn)):
    """Show exactly what would be sent to Claude for the analysis."""
    try:
        ctx = ai.build_context(conn)
    except ai.AIError as e:
        return HTMLResponse(str(e))
    return HTMLResponse("<pre style='white-space:pre-wrap;font:13px ui-monospace,monospace;padding:16px'>"
                        + json.dumps(ctx, indent=2, default=str).replace("<", "&lt;") + "</pre>")


# ------------------------------------------------------------------ net worth

NW_RANGES = {"3m": 92, "1y": 366, "all": None}


@app.get("/networth", response_class=HTMLResponse)
def networth_page(request: Request, range: str = "1y", conn: sqlite3.Connection = Depends(get_conn)):
    snap = networth.current(conn)
    range = range if range in NW_RANGES else "1y"
    points = networth.history(conn, days=NW_RANGES[range])
    full = networth.history(conn)
    return render(request, "networth.html", snap=snap, points=points, range=range,
                  wallets=crypto.wallets(conn), prices=crypto.status(conn),
                  change_30=networth.change(full, 30), change_365=networth.change(full, 365),
                  groups=networth.GROUPS, labels=networth.GROUP_LABELS, types=ACCOUNT_TYPES,
                  chart={"dates": [p["date"] for p in points], "net": [p["net"] for p in points]},
                  today=date.today().isoformat())


@app.post("/networth/value")
def networth_value(account_id: int = Form(...), amount: str = Form(...), as_of: str = Form(""),
                   conn: sqlite3.Connection = Depends(get_conn)):
    value = _money_form(amount)
    if value is None:
        return redirect("/networth", "Enter an amount, like 425000.", error=True)
    try:
        when = date.fromisoformat(as_of) if as_of else date.today()
        networth.set_value(conn, account_id, value, when)
    except ValueError as e:
        return redirect("/networth", str(e) if "account" in str(e) else "That date isn't valid.", error=True)
    return redirect("/networth", "Value updated.")


# ----------------------------------------------------------------- retirement

@app.get("/retirement", response_class=HTMLResponse)
def retirement_page(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    baseline = retire.spending_baseline(conn)
    bal = retire.balances(conn)
    data = {"inputs": retire.inputs(conn, baseline), "balances": bal,
            "baseline": {k: v for k, v in baseline.items() if k != "one_offs"}}
    return render(request, "retirement.html", data=data, baseline=baseline, balances=bal)


@app.post("/retirement/save")
async def retirement_save(request: Request):
    body = await request.json()
    if not isinstance(body, dict) or not isinstance(body.get("inputs"), dict):
        return HTMLResponse("Bad request", status_code=400)
    with db.session() as conn:
        retire.save(conn, body["inputs"], body.get("summary") if isinstance(body.get("summary"), dict) else None)
    return HTMLResponse("ok")


@app.post("/crypto/wallets")
def crypto_add_wallet(name: str = Form(""), symbol: str = Form(""), quantity: str = Form(""),
                      conn: sqlite3.Connection = Depends(get_conn)):
    try:
        acct = crypto.add_wallet(conn, name)
        qty = _money_form(quantity)
        if symbol.strip() and qty:
            crypto.set_coin(conn, acct, symbol, qty)
    except crypto.PriceError as e:
        return redirect("/networth#crypto", str(e), error=True)
    return redirect("/networth#crypto", f"Added {name.strip()}.")


@app.post("/crypto/coin")
def crypto_set_coin(account_id: int = Form(...), symbol: str = Form(""), quantity: str = Form(""),
                    conn: sqlite3.Connection = Depends(get_conn)):
    qty = _money_form(quantity)
    if qty is None:
        return redirect("/networth#crypto", "Enter how many you hold, like 0.25.", error=True)
    try:
        crypto.set_coin(conn, account_id, symbol, qty)
    except crypto.PriceError as e:
        return redirect("/networth#crypto", str(e), error=True)
    return redirect("/networth#crypto", "Removed." if qty == 0 else "Saved and revalued.")


@app.post("/crypto/refresh")
def crypto_refresh(conn: sqlite3.Connection = Depends(get_conn)):
    try:
        crypto.refresh(conn)
    except crypto.PriceError as e:
        return redirect("/networth#crypto", str(e), error=True)
    return redirect("/networth#crypto", "Prices updated.")


@app.post("/networth/new")
def networth_new(name: str = Form(""), type: str = Form("property"), tax_treatment: str = Form(""),
                 amount: str = Form(""), conn: sqlite3.Connection = Depends(get_conn)):
    if not name.strip():
        return redirect("/networth", "Give it a name, like Home or Mortgage.", error=True)
    if conn.execute("SELECT 1 FROM accounts WHERE name = ?", (name.strip(),)).fetchone():
        return redirect("/networth", f"You already have an account named {name.strip()}.", error=True)
    value = _money_form(amount)
    acct = conn.execute("INSERT INTO accounts(name, type, tax_treatment) VALUES (?, ?, ?)",
                        (name.strip(), type, tax_treatment or None if type == "investment" else None)).lastrowid
    if value is not None:
        networth.set_value(conn, acct, value)
    return redirect("/networth", f"Added {name.strip()}.")


# ------------------------------------------------------------------- accounts

@app.get("/accounts", response_class=HTMLResponse)
def accounts_page(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    accts = conn.execute(
        """SELECT a.*, COUNT(t.id) AS n, MIN(t.date) AS first, MAX(t.date) AS last FROM accounts a
           LEFT JOIN transactions t ON t.account_id = a.id GROUP BY a.id ORDER BY a.type, a.name"""
    ).fetchall()
    balances = {b["id"]: b for b in analytics.latest_balances(conn)}
    holdings = conn.execute(
        """SELECT h.*, a.name AS account_name FROM holdings h JOIN accounts a ON a.id = h.account_id
           WHERE h.as_of = (SELECT MAX(as_of) FROM holdings WHERE account_id = h.account_id)
           ORDER BY h.value DESC"""
    ).fetchall()
    total_holdings = sum(h["value"] or 0 for h in holdings)
    returns = analytics.investment_returns(conn, (date.today() - timedelta(days=365)).isoformat())
    synced = {r["account_id"] for r in conn.execute("SELECT account_id FROM sync_accounts WHERE account_id IS NOT NULL")}
    return render(request, "accounts.html", accounts=accts, balances=balances, holdings=holdings,
                  total_holdings=total_holdings, types=ACCOUNT_TYPES, sync=sync.status(conn), synced=synced, returns=returns,
                  guess_type=sync.guess_type)


# ------------------------------------------------------------------ bank sync

def _sync_msg(res: sync.SyncResult) -> tuple[str, bool]:
    if res.warnings:
        return res.summary() + " SimpleFIN says: " + " ".join(res.warnings), True
    return res.summary(), False


@app.post("/sync/connect")
def sync_connect(token: str = Form(""), conn: sqlite3.Connection = Depends(get_conn)):
    if not token.strip():
        return redirect("/accounts#sync", "Paste the setup token from SimpleFIN Bridge.", error=True)
    try:
        res = sync.connect(conn, token)
    except sync.SyncError as e:
        return redirect("/accounts#sync", str(e), error=True)
    n = conn.execute("SELECT COUNT(*) FROM sync_accounts").fetchone()[0]
    return redirect("/accounts#sync", f"Connected to SimpleFIN and found {n} bank account{'s' * (n != 1)}. "
                    "Link each one to an account below; its transactions import right away.", bool(res.warnings))


@app.post("/sync/run")
def sync_run(conn: sqlite3.Connection = Depends(get_conn)):
    try:
        msg, err = _sync_msg(sync.run(conn, "manual"))
    except sync.SyncError as e:
        msg, err = str(e), True
    return redirect("/accounts#sync", msg, err)


@app.post("/sync/link")
def sync_link(remote_key: str = Form(...), account: str = Form(...), new_name: str = Form(""),
              new_type: str = Form("checking"), conn: sqlite3.Connection = Depends(get_conn)):
    if account == "ignore":
        sync.unlink(conn, remote_key, ignore=True)
        return redirect("/accounts#sync", "Ignored. That account won't be imported.")
    if account == "new":
        sa = conn.execute("SELECT * FROM sync_accounts WHERE remote_key = ?", (remote_key,)).fetchone()
        if sa is None:
            return redirect("/accounts#sync", "Unknown bank account.", error=True)
        name = new_name.strip() or sa["name"]
        if conn.execute("SELECT 1 FROM accounts WHERE name = ?", (name,)).fetchone():
            return redirect("/accounts#sync", f"You already have an account named {name}. Pick it from the list instead.", error=True)
        acct_id = conn.execute("INSERT INTO accounts(name, type, institution) VALUES (?, ?, ?)",
                               (name, new_type, sa["institution"])).lastrowid
    else:
        try:
            acct_id = int(account)
        except ValueError:
            return redirect("/accounts#sync", "Pick an account.", error=True)
    try:
        res = sync.link(conn, remote_key, acct_id)
    except sync.SyncError as e:
        return redirect("/accounts#sync", str(e), error=True)
    msg = f"Linked. Imported {res.added} transaction{'s' * (res.added != 1)}"
    if res.matched:
        msg += f"; {res.matched} you'd already imported from statements were matched, not duplicated"
    return redirect("/accounts#sync", msg + ".")


@app.post("/sync/unlink")
def sync_unlink(remote_key: str = Form(...), conn: sqlite3.Connection = Depends(get_conn)):
    sync.unlink(conn, remote_key)
    return redirect("/accounts#sync", "Unlinked. Transactions already synced were kept.")


@app.post("/sync/disconnect")
def sync_disconnect(conn: sqlite3.Connection = Depends(get_conn)):
    sync.disconnect(conn)
    return redirect("/accounts#sync", "Disconnected from SimpleFIN. Synced transactions were kept. "
                    "To revoke access completely, also delete this app's token in SimpleFIN Bridge.")


@app.post("/accounts/new")
def add_account(name: str = Form(...), type: str = Form("checking"), institution: str = Form(""),
                conn: sqlite3.Connection = Depends(get_conn)):
    if not name.strip():
        return redirect("/accounts", "Give the account a name.", error=True)
    conn.execute("INSERT INTO accounts(name, type, institution) VALUES (?, ?, ?)", (name.strip(), type, institution.strip() or None))
    folder = ingest.ensure_folders(conn) / ingest.folder_name(name.strip())
    return redirect("/accounts", f"Account added. Drop its statements in {folder}")


@app.post("/accounts/{acct_id}")
def update_account(acct_id: int, name: str = Form(...), type: str = Form(...), institution: str = Form(""),
                   tax_treatment: str = Form(""), in_net_worth: str = Form(""), nw_form: str = Form(""),
                   conn: sqlite3.Connection = Depends(get_conn)):
    old = conn.execute("SELECT name FROM accounts WHERE id = ?", (acct_id,)).fetchone()
    if old and old["name"] != name.strip():
        root = config.inbox_dir()
        src, dst = root / ingest.folder_name(old["name"]), root / ingest.folder_name(name.strip())
        if src.is_dir() and not dst.exists():
            src.rename(dst)  # keep the inbox folder in step with the account name
    prev_type = conn.execute("SELECT type FROM accounts WHERE id = ?", (acct_id,)).fetchone()
    conn.execute("UPDATE accounts SET name = ?, type = ?, institution = ? WHERE id = ?",
                 (name.strip(), type, institution.strip() or None, acct_id))
    if nw_form:  # the edit form includes these fields; other callers leave them alone
        conn.execute("UPDATE accounts SET tax_treatment = ?, in_net_worth = ? WHERE id = ?",
                     (tax_treatment or None if type == "investment" else None, 1 if in_net_worth else 0, acct_id))
    if prev_type and "investment" in (prev_type["type"], type) and prev_type["type"] != type:
        # Investment accounts categorize differently (trades and dividends aren't spending or income).
        n = categorize.recategorize_all(conn, account_id=acct_id)
        return redirect("/accounts", f"Account updated; re-categorized {n} of its transactions.")
    return redirect("/accounts", "Account updated.")


@app.post("/accounts/{acct_id}/delete")
def delete_account(acct_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("DELETE FROM accounts WHERE id = ?", (acct_id,))
    return redirect("/accounts", "Account and its transactions deleted.")


@app.post("/imports/{import_id}/undo")
def undo_import(import_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    n = conn.execute("DELETE FROM transactions WHERE import_id = ?", (import_id,)).rowcount
    conn.execute("DELETE FROM imports WHERE id = ?", (import_id,))
    return redirect("/import", f"Removed {n} transactions from that import.")


# ---------------------------------------------------------------------- rules

@app.get("/rules", response_class=HTMLResponse)
def rules_page(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    return render(
        request, "rules.html", categories=_categories(conn),
        user_rules=conn.execute("SELECT * FROM rules WHERE source = 'user' ORDER BY pattern").fetchall(),
        default_rules=conn.execute("SELECT * FROM rules WHERE source = 'default' ORDER BY category, pattern").fetchall(),
        memory=conn.execute(
            """SELECT m.*, (SELECT COUNT(*) FROM transactions t WHERE t.merchant = m.merchant) AS n
               FROM merchant_categories m ORDER BY m.merchant"""
        ).fetchall(),
    )


@app.post("/rules")
def add_rule(pattern: str = Form(...), category: str = Form(...), conn: sqlite3.Connection = Depends(get_conn)):
    pattern = pattern.strip()
    if not pattern:
        return redirect("/rules", "Pattern can't be empty.", error=True)
    conn.execute("INSERT INTO rules(pattern, category, source) VALUES (?, ?, 'user') "
                 "ON CONFLICT(pattern) DO UPDATE SET category = excluded.category, source = 'user'", (pattern, category))
    n = categorize.recategorize_all(conn)
    return redirect("/rules", f"Rule saved. {n} transaction(s) updated.")


@app.post("/rules/{rule_id}/delete")
def delete_rule(rule_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,))
    n = categorize.recategorize_all(conn)
    return redirect("/rules", f"Rule deleted. {n} transaction(s) updated.")


@app.post("/merchants/forget")
def forget_merchant(merchant: str = Form(...), conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("DELETE FROM merchant_categories WHERE merchant = ?", (merchant,))
    conn.execute("UPDATE transactions SET category_source = 'none' WHERE merchant = ? AND category_source IN ('learned', 'ai')", (merchant,))
    n = categorize.recategorize_all(conn)
    return redirect("/rules", f"Forgot {merchant}. {n} transaction(s) re-categorized.")


@app.post("/categories")
def add_category(name: str = Form(...), kind: str = Form("expense"), essential: str = Form(""),
                 conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("INSERT OR IGNORE INTO categories(name, kind, essential) VALUES (?, ?, ?)",
                 (name.strip(), kind, 1 if essential else 0))
    return redirect("/rules", f"Category '{name.strip()}' added.")


@app.post("/categories/{name}/essential")
def toggle_essential(name: str, conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("UPDATE categories SET essential = 1 - essential WHERE name = ?", (name,))
    return redirect("/rules#categories")


@app.post("/recategorize")
def recategorize(conn: sqlite3.Connection = Depends(get_conn)):
    n = categorize.recategorize_all(conn)
    return redirect("/rules", f"Re-ran rules: {n} transaction(s) changed. Manual choices were kept.")


# -------------------------------------------------------------------- savings

def _money_form(v: str) -> float | None:
    """'$425,000' -> 425000.0; blank or unreadable -> None."""
    v = v.strip().replace("$", "").replace(",", "")
    try:
        return float(v) if v else None
    except ValueError:
        return None


@app.get("/savings", response_class=HTMLResponse)
def savings_page(request: Request, cancel: str = "", category: str = "", conn: sqlite3.Connection = Depends(get_conn)):
    goals = savings.summaries(conn)
    tracked = {r.rule["merchant"] for g in goals for r in g.rules if r.rule["kind"] == "cancel" and not r.rule["ended_at"]}
    # Active subscriptions, plus ones that stopped recently (you may be logging a cancellation after the fact).
    rng = analytics.data_range(conn)
    recent = (rng[1] - timedelta(days=150)).isoformat() if rng else ""
    recurring = [r for r in insights.find_recurring(conn)
                 if r.merchant not in tracked and (r.active or r.last_date >= recent)
                 and r.category not in ("Housing", "Utilities", "Insurance", "Taxes")]
    usual = savings.usual_spend(conn)
    expense_cats = [c["name"] for c in conn.execute("SELECT name FROM categories WHERE kind = 'expense' ORDER BY name")]
    activity = sorted([i for g in goals for i in g.items], key=lambda i: i.date, reverse=True)[:25]
    goal_names = {g.id: g.goal["name"] for g in goals}
    return render(
        request, "savings.html", goals=goals, recurring=recurring, usual=usual, expense_cats=expense_cats,
        candidates=list(reversed(savings.candidates(conn)))[:30], activity=activity, goal_names=goal_names,
        total_pending=round(sum(g.pending for g in goals), 2), total_balance=round(sum(g.balance for g in goals), 2),
        accounts=conn.execute("SELECT id, name, type FROM accounts ORDER BY name").fetchall(),
        pre={"cancel": cancel, "category": category}, this_month=date.today().strftime("%Y-%m"),
        cadence_monthly=savings.monthly_equivalent, **_skip_ctx(conn, "/savings"),
    )


@app.post("/savings/goals")
def savings_add_goal(name: str = Form(...), target: str = Form(""), starting: str = Form(""), account_id: str = Form(""),
                     conn: sqlite3.Connection = Depends(get_conn)):
    try:
        conn.execute("INSERT INTO savings_goals(name, target, starting, account_id) VALUES (?, ?, ?, ?)",
                     (name.strip(), _money_form(target), _money_form(starting) or 0, int(account_id) if account_id else None))
    except sqlite3.IntegrityError:
        return redirect("/savings", f"You already have a goal called {name.strip()}.", error=True)
    except ValueError:
        return redirect("/savings", "Amounts must be numbers.", error=True)
    return redirect("/savings#add", f"Goal '{name.strip()}' created. Now add a way to save toward it.")


@app.post("/savings/goals/{goal_id}")
def savings_edit_goal(goal_id: int, name: str = Form(...), target: str = Form(""), starting: str = Form(""),
                      account_id: str = Form(""), conn: sqlite3.Connection = Depends(get_conn)):
    try:
        conn.execute("UPDATE savings_goals SET name = ?, target = ?, starting = ?, account_id = ? WHERE id = ?",
                     (name.strip(), _money_form(target), _money_form(starting) or 0, int(account_id) if account_id else None, goal_id))
    except (sqlite3.IntegrityError, ValueError):
        return redirect("/savings", "Couldn't save: check the name is unique and amounts are numbers.", error=True)
    return redirect("/savings", "Goal updated.")


@app.post("/savings/goals/{goal_id}/delete")
def savings_delete_goal(goal_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("DELETE FROM savings_goals WHERE id = ?", (goal_id,))
    return redirect("/savings", "Goal deleted.")


@app.post("/savings/goals/{goal_id}/moved")
def savings_mark_moved(goal_id: int, amount: str = Form(""), conn: sqlite3.Connection = Depends(get_conn)):
    goal = next((g for g in savings.summaries(conn) if g.id == goal_id), None)
    if goal is None:
        return redirect("/savings", "Goal not found.", error=True)
    try:
        amt = _money_form(amount) or goal.pending
    except ValueError:
        return redirect("/savings", "Amount must be a number.", error=True)
    if amt <= 0:
        return redirect("/savings", "Nothing to mark as moved.", error=True)
    savings.mark_moved(conn, goal_id, amt)
    return redirect("/savings", f"Recorded ${amt:,.2f} moved to {goal.goal['name']}.")


@app.post("/savings/rules/cancel")
def savings_add_cancel(goal_id: int = Form(...), merchant: str = Form(...), conn: sqlite3.Connection = Depends(get_conn)):
    err = savings.add_cancel_rule(conn, goal_id, merchant)
    if err:
        return redirect("/savings#add", err, error=True)
    return redirect("/savings", f"Tracking {merchant}. Once your statements show the next charge didn't happen, it counts as saved.")


@app.post("/savings/rules/spend-less")
def savings_add_spend_less(goal_id: int = Form(...), category: str = Form(...), usual: str = Form(""),
                           start_month: str = Form(""), conn: sqlite3.Connection = Depends(get_conn)):
    try:
        err = savings.add_spend_less_rule(conn, goal_id, category, _money_form(usual), start_month or None)
    except ValueError:
        err = "Usual amount must be a number."
    if err:
        return redirect("/savings#add", err, error=True)
    return redirect("/savings", f"Tracking {category}. Each complete month you spend under your usual amount, the difference counts as saved.")


@app.post("/savings/rules/{rule_id}/end")
def savings_end_rule(rule_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("UPDATE savings_rules SET ended_at = date('now') WHERE id = ? AND ended_at IS NULL", (rule_id,))
    return redirect("/savings", "Stopped tracking. Savings already earned are kept.")


@app.post("/savings/rules/{rule_id}/delete")
def savings_delete_rule(rule_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("DELETE FROM savings_rules WHERE id = ?", (rule_id,))
    return redirect("/savings", "Removed, along with what it had earned.")


@app.post("/savings/entries")
def savings_add_entry(goal_id: int = Form(...), amount: str = Form(...), note: str = Form(""),
                      conn: sqlite3.Connection = Depends(get_conn)):
    try:
        amt = _money_form(amount)
    except ValueError:
        amt = None
    if not amt:
        return redirect("/savings#add", "Enter an amount.", error=True)
    conn.execute("INSERT INTO savings_entries(goal_id, date, amount, note) VALUES (?, ?, ?, ?)",
                 (goal_id, date.today().isoformat(), amt, note.strip() or None))
    return redirect("/savings", f"Logged ${amt:,.2f}.")


@app.get("/skip", response_class=HTMLResponse)
def skip_page(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Just the "Didn't buy it?" card: quick to open from a phone's home screen."""
    return render(request, "skip.html", show_recent=True, **_skip_ctx(conn, "/skip"))


@app.post("/skip")
def skip_log(amount: str = Form(...), note: str = Form(""), when: str = Form(""), next: str = Form("/savings"),
             conn: sqlite3.Connection = Depends(get_conn)):
    back = _local(next, "/savings") + "#skip"
    amt = _money_form(amount)
    if not amt:
        return redirect(back, "Enter an amount, like 15.", error=True)
    try:
        day = date.fromisoformat(when) if when else None
    except ValueError:
        return redirect(back, "Pick a valid date.", error=True)
    try:
        savings.log_skip(conn, amt, note, day)
    except ValueError as e:
        return redirect(back, str(e), error=True)
    ready = savings.skip_summary(conn)["ready"]
    what = f" ({note.strip()})" if note.strip() else ""
    return redirect(back, f"Nice: ${amt:,.2f} not spent{what}. ${ready:,.2f} ready to invest.")


def _local(path: str, default: str) -> str:
    """Only redirect within the app."""
    return path if path.startswith("/") and not path.startswith("//") else default


def _skip_ctx(conn: sqlite3.Connection, next_url: str) -> dict:
    return {"skip": savings.skip_summary(conn), "skip_presets": savings.skip_presets(conn),
            "next_url": next_url, "today_iso": date.today().isoformat()}


@app.post("/savings/entries/{entry_id}/delete")
def savings_delete_entry(entry_id: int, next: str = Form("/savings"), conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("DELETE FROM savings_entries WHERE id = ?", (entry_id,))
    return redirect(_local(next, "/savings"), "Removed.")


@app.post("/savings/transfers/{txn_id}/assign")
def savings_assign(txn_id: int, goal: str = Form(...), conn: sqlite3.Connection = Depends(get_conn)):
    err = savings.assign(conn, txn_id, goal)
    return redirect("/savings#transfers", err or "Transfer assigned.", error=bool(err))


@app.post("/savings/transfers/{txn_id}/unassign")
def savings_unassign(txn_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    savings.unassign(conn, txn_id)
    return redirect("/savings#transfers", "Transfer unassigned.")


@app.post("/savings/transfers/{txn_id}/dismiss")
def savings_dismiss(txn_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    savings.dismiss(conn, txn_id)
    return redirect("/savings#transfers")


@app.post("/savings/match")
def savings_match(conn: sqlite3.Connection = Depends(get_conn)):
    n = savings.auto_match(conn)
    return redirect("/savings#transfers", f"Matched {n} transfer(s)." if n else "No exact matches found. Assign transfers below.")


# ----------------------------------------------------------------------- chat

STARTERS = [
    "Which recommendation in my savings plan should I start with, and why?",
    "What changed in my spending over the last three months?",
    "Which subscriptions look least worth keeping?",
    "Is my savings rate on track? What would it take to save 10% more?",
]


@app.get("/chat", response_class=HTMLResponse)
@app.get("/chat/{thread_id}", response_class=HTMLResponse)
def chat_page(request: Request, thread_id: int | None = None, conn: sqlite3.Connection = Depends(get_conn)):
    threads = conn.execute(
        """SELECT t.id, t.title, t.created_at, COUNT(m.id) AS n FROM chat_threads t
           LEFT JOIN chat_messages m ON m.thread_id = t.id AND m.status = 'ok'
           GROUP BY t.id ORDER BY t.id DESC LIMIT 50""").fetchall()
    thread, messages, stale = None, [], 0
    if thread_id is not None:
        thread = conn.execute("SELECT * FROM chat_threads WHERE id = ?", (thread_id,)).fetchone()
        if thread is None:
            return redirect("/chat", "That chat no longer exists.", error=True)
        messages = [{"role": m["role"], "text": m["content"] if m["role"] == "user" else chat.display_text(m["content"]),
                     "failed": m["status"] == "failed"}
                    for m in conn.execute("SELECT * FROM chat_messages WHERE thread_id = ? ORDER BY id", (thread_id,))]
        stale = chat.newer_imports(conn, thread)
    return render(request, "chat.html", threads=threads, thread=thread, messages=messages, stale=stale,
                  starters=STARTERS, has_data=analytics.data_range(conn) is not None,
                  has_plan=ai.latest_report(conn) is not None)


@app.post("/chat/new")
def chat_new(message: str = Form(""), conn: sqlite3.Connection = Depends(get_conn)):
    thread_id = chat.create_thread(conn)
    target = f"/chat/{thread_id}"
    if message.strip():
        target += f"?send={quote(message.strip())}"  # the page sends it on load and streams the reply
    return RedirectResponse(target, status_code=303)


@app.post("/chat/{thread_id}/send")
async def chat_send(thread_id: int, request: Request):
    body = await request.json()
    text = str(body.get("message", "")).strip()
    if not text:
        return HTMLResponse("Empty message", status_code=400)
    return StreamingResponse(chat.stream_reply(thread_id, text), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.post("/chat/{thread_id}/delete")
def chat_delete(thread_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("DELETE FROM chat_threads WHERE id = ?", (thread_id,))
    return redirect("/chat", "Chat deleted.")


def _context_page(blocks: list[dict], heading: str) -> HTMLResponse:
    body = "\n\n".join(b["text"] for b in blocks).replace("&", "&amp;").replace("<", "&lt;")
    return HTMLResponse(f"<title>Chat context</title><div style='font:14px system-ui;padding:16px 16px 0'><b>{heading}</b></div>"
                        f"<pre style='white-space:pre-wrap;font:13px ui-monospace,monospace;padding:16px'>{body}</pre>")


@app.get("/chat-context/new", response_class=HTMLResponse)
def chat_context_preview(conn: sqlite3.Connection = Depends(get_conn)):
    return _context_page(chat.build_snapshot(conn), "What a new chat sends to Claude (once per chat, then cached):")


@app.get("/chat-context/{thread_id}", response_class=HTMLResponse)
def chat_context(thread_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    t = conn.execute("SELECT system, created_at FROM chat_threads WHERE id = ?", (thread_id,)).fetchone()
    if t is None:
        return HTMLResponse("Not found", status_code=404)
    return _context_page(json.loads(t["system"]), f"Context this chat was started with ({t['created_at']} UTC):")


# ---------------------------------------------------------------------- admin

@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, feature: str = "", conn: sqlite3.Connection = Depends(get_conn)):
    path = config.db_path()
    info = {
        "Database": str(path),
        "Database size": f"{path.stat().st_size / 1e6:,.1f} MB" if path.exists() else "—",
        "Settings files loaded": ", ".join(str(p) for p in config.LOADED_ENV_FILES) or "None",
        "Claude features": "On" if config.ai_enabled() else "Off (KEEL_DISABLE_AI)",
        "Claude model": config.CLAUDE_MODEL,
        "API key": "Set (ANTHROPIC_API_KEY)" if os.environ.get("ANTHROPIC_API_KEY") else "Not in environment",
        "Phone passcode": "Set" if os.environ.get("KEEL_PASSCODE") else "Not set",
    }
    counts = {name: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for name, table in (
        ("Accounts", "accounts"), ("Transactions", "transactions"), ("Imports", "imports"),
        ("Chats", "chat_threads"), ("Savings plans", "ai_reports"))}
    log = [e for e in ailog.entries(conn, 300) if not feature or e["feature"] == feature][:100]
    return render(request, "admin.html", info=info, counts=counts, log=log, log_stats=ailog.stats(conn),
                  features=ailog.FEATURES, feature=feature, keep=ailog.MAX_ENTRIES,
                  backups=backup.existing(), backup_dir=backup.folder(), db_file=path,
                  backups_off=bool(os.environ.get("KEEL_DISABLE_BACKUP")))


@app.post("/admin/backup")
def admin_backup():
    try:
        b = backup.create()
    except backup.BackupError as e:
        return redirect("/admin#backups", str(e), error=True)
    return redirect("/admin#backups", f"Backed up to {b.path.name}.")


@app.get("/admin/ai/{log_id}", response_class=HTMLResponse)
def admin_ai_entry(request: Request, log_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    entry = ailog.detail(conn, log_id)
    if entry is None:
        return redirect("/admin", "That log entry is gone (only the newest ones are kept).", error=True)
    return render(request, "admin_ai.html", e=entry)


@app.get("/admin/ai/{log_id}/raw")
def admin_ai_raw(log_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    entry = ailog.detail(conn, log_id)
    if entry is None:
        return PlainTextResponse("Not found", status_code=404)
    return PlainTextResponse(entry["raw"], media_type="application/json")


@app.post("/admin/ai/clear")
def admin_ai_clear(conn: sqlite3.Connection = Depends(get_conn)):
    ailog.clear(conn)
    return redirect("/admin#ailog", "Claude request log cleared.")
