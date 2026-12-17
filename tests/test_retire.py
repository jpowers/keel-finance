import json
import os
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from keel_finance import retire, store
from keel_finance.importers.base import ParsedStatement, ParsedTxn

ENGINE = Path(__file__).resolve().parent.parent / "src/keel_finance/static/retire.js"


def test_balances_by_tax_treatment_and_spending_baseline(conn):
    def acct(name, type_, tax=None, bal=None):
        a = conn.execute("INSERT INTO accounts(name, type, tax_treatment) VALUES (?, ?, ?)", (name, type_, tax)).lastrowid
        if bal is not None:
            conn.execute("INSERT INTO balances(account_id, as_of, balance) VALUES (?, '2026-11-01', ?)", (a, bal))
        return a
    chk = acct("Checking", "checking", bal=20000)
    acct("Brokerage", "investment", "taxable", 100000)
    acct("SEP", "investment", "pre_tax", 300000)
    acct("Roth", "investment", "roth", 200000)
    acct("HSA", "investment", "hsa", 10000)
    acct("House", "property", bal=900000)
    acct("Mortgage", "loan", bal=-400000)
    assert retire.balances(conn) == {"cash": 20000, "taxable": 100000, "pre_tax": 300000, "roth": 210000}

    txns = []
    for m in range(6, 11):  # Jun..Oct, complete months
        txns += [ParsedTxn(date(2026, m, 2), -3000, "TD BANK BILL PAYMENT"), ParsedTxn(date(2026, m, 5), -1000, "WHOLEFDS MKT"),
                 ParsedTxn(date(2026, m, 28), -500, "THE HOME DEPOT 2667")]
    txns.append(ParsedTxn(date(2026, 8, 10), -12000, "BIG ROOFING CO"))  # home project
    txns.append(ParsedTxn(date(2026, 9, 10), -8000, "ONE TIME JEWELER"))  # other one-off
    store.save_statement(conn, chk, "c.csv", ParsedStatement("csv", txns))
    conn.execute("UPDATE transactions SET category = 'Home' WHERE description IN ('THE HOME DEPOT 2667', 'BIG ROOFING CO')")
    b = retire.spending_baseline(conn)
    n = b["months"]
    assert b["home_annual"] == round((500 * n + 12000) / n * 12, -2)
    assert [o["merchant"] for o in b["one_offs"]] == ["One Time Jeweler"]
    assert b["baseline_annual"] == round(4000 * 12, -2)  # mortgage + groceries; home work and the jewelry separated


def test_inputs_defaults_save_and_claude_summary(conn):
    i = retire.inputs(conn)
    assert i["retire_age"] == 60 and i["spending"] == 0
    retire.save(conn, {"retire_age": 58, "bogus": 1, "ss_at_67": 4100}, {"success": 0.93})
    i = retire.inputs(conn)
    assert i["retire_age"] == 58 and i["ss_at_67"] == 4100 and "bogus" not in i
    s = retire.summary_for_claude(conn)
    assert s["results"]["success"] == 0.93 and s["inputs"]["retire_age"] == 58


def test_page_and_save_route(conn):
    from keel_finance.web import app

    with TestClient(app) as client:
        r = client.get("/retirement")
        assert r.status_code == 200 and 'id="plan-data"' in r.text and "/static/retire.js" in r.text
        data = json.loads(r.text.split('id="plan-data">')[1].split("</script>")[0])
        assert set(data) == {"inputs", "balances", "baseline"}
        assert client.post("/retirement/save", json={"inputs": {"retire_age": 62}, "summary": {"success": 0.8}}).text == "ok"
        assert client.post("/retirement/save", json=[1]).status_code == 400
        assert client.get("/static/retire.js").status_code == 200
    assert retire.inputs(conn)["retire_age"] == 62


NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_projection_engine():
    script = """
    const E = require(process.argv[1]);
    const today = new Date("2026-11-24");
    const base = {birth: "1975-06", retire_age: 60, end_age: 95, spending: 150000, one_offs: 0, retire_spend_change: 0,
      mortgage: 0, mortgage_end: null, health_pre65: 0, ss_at_67: 4000, ss_claim_age: 67, work_income: 0, stock_pct: 60,
      stock_real: 5, stock_vol: 17, bond_real: 1.5, bond_vol: 6, inflation: 2.5, state_tax: 5, gain_share: 50, success_target: 90};
    const z = E.shocks(1000, 60);
    const sim = (inp, bal, o = {}) => E.simulate({...base, ...inp}, bal, z, {runs: 1000, today, ...o});
    const rich = {cash: 0, taxable: 1e6, pre_tax: 1e6, roth: 3e6};
    const out = {
      rich: sim({}, rich).success,
      poor: sim({}, {cash: 0, taxable: 1e5, pre_tax: 0, roth: 0}).success,
      laterBetter: sim({}, {cash: 0, taxable: 2e5, pre_tax: 5e5, roth: 1e6}, {retireAge: 67}).success >=
                   sim({}, {cash: 0, taxable: 2e5, pre_tax: 5e5, roth: 1e6}, {retireAge: 55}).success,
      ssHelps: sim({ss_at_67: 4000}, {cash: 0, taxable: 5e5, pre_tax: 5e5, roth: 1e6}).success >=
               sim({ss_at_67: 0}, {cash: 0, taxable: 5e5, pre_tax: 5e5, roth: 1e6}).success,
      deterministic: sim({}, rich).success === sim({}, rich).success,
      taxZero: E.tax({work: 0, ss: 0, pre: 10000, gains: 0}, 0),
      taxWork: Math.round(E.tax({work: 150000, ss: 0, pre: 0, gains: 0}, 0)),
      // No volatility, 0% real return, $100k/yr from a $1M Roth with a 10% penalty before 59½:
      // 8 years costs 7 x $111k + $100k = $878k (lasts); 12 years costs $1.28M (runs out).
      flatOk: sim({stock_vol: 0, bond_vol: 0, stock_real: 0, bond_real: 0, spending: 100000, ss_at_67: 0, end_age: 60},
                  {cash: 0, taxable: 0, pre_tax: 0, roth: 1e6}, {retireAge: 52}).success,
      flatFail: sim({stock_vol: 0, bond_vol: 0, stock_real: 0, bond_real: 0, spending: 100000, ss_at_67: 0, end_age: 64},
                    {cash: 0, taxable: 0, pre_tax: 0, roth: 1e6}, {retireAge: 52}).success,
      sustainableBelowPlan: E.sustainable({...base, spending: 400000}, {cash: 0, taxable: 1e6, pre_tax: 0, roth: 1e6}, z, {runs: 300, today}) < 400000,
      penalty: sim({spending: 100000}, {cash: 0, taxable: 0, pre_tax: 0, roth: 3e6}, {retireAge: 53}).penaltyShare,
    };
    console.log(JSON.stringify(out));
    """
    res = subprocess.run([NODE, "-e", script, str(ENGINE)], capture_output=True, text=True, env={**os.environ, "ASDF_NODEJS_VERSION": os.environ.get("ASDF_NODEJS_VERSION", "24.13.0")})
    if res.returncode and "No version is set" in res.stderr:
        pytest.skip("node not configured")
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["rich"] > 0.8 and out["poor"] < 0.05  # $5M at $150k/yr for 42 years: high but not certain
    assert out["laterBetter"] and out["ssHelps"] and out["deterministic"]
    assert out["taxZero"] == 0  # under the standard deduction
    assert 35000 < out["taxWork"] < 60000  # federal + self-employment on $150k
    assert out["flatOk"] == 1
    assert out["flatFail"] == 0
    assert out["sustainableBelowPlan"]
    assert out["penalty"] == 1
