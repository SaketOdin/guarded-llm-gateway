from __future__ import annotations

import json

from app.auth import hash_key as gateway_hash_key

from guarded_gateway.keys import TENANTS, hash_key, mint
from guarded_gateway.validate.stack import read_env_file


def test_hash_matches_the_gateway():
    assert hash_key("gw_abc", "pepper") == gateway_hash_key("gw_abc", "pepper")


def test_budgets_stay_under_the_cap():
    assert sum(b for _, b, _ in TENANTS.values()) <= 10.0


def test_mint_writes_digests_only(tmp_path):
    mint(tmp_path, total_budget=10.0)
    env = read_env_file(tmp_path / "stack.env")
    table = json.loads((tmp_path / "gateway_keys.json").read_text())
    raw_keys = {v for k, v in env.items() if k.startswith("GG_KEY_")}
    assert len(raw_keys) == len(TENANTS)
    blob = json.dumps(table)
    assert not any(k in blob for k in raw_keys)  # the gateway's table holds HMACs, never raw keys
    by_hash = {r["key_hash"]: r for r in table}
    for tenant, (env_name, budget, _) in TENANTS.items():
        rec = by_hash[hash_key(env[env_name], env["GW_KEY_PEPPER"])]
        assert rec["tenant"] == tenant and rec["monthly_usd_budget"] == budget
