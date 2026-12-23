"""Apply full-pack abonement debt rule and rollback smoke test."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import paramiko

ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / "supabase-migrations" / "2026-12-23-abonement-full-pack-debt.sql"

SMOKE = r"""
\pset pager off
begin;
create temp table _s on commit drop as
  select id from public.profiles where email = 'butaluk16@mail.ru';

-- Pay before the first lesson of a new pack: +4.
update public.profiles
set lesson_pay_type = 'abonement', lessons_balance = 0,
    debt_amount = 0, custom_abonement_price = 11200, custom_lesson_price = 0
where id = (select id from _s);

insert into public.payment_transactions
  (student_id, product_code, purpose, amount_rub, provider, status, metadata)
values ((select id from _s), null, 'lesson_package', 11200, 'robokassa', 'pending',
        '{"lessons_count":4}'::jsonb)
returning invoice_no as inv_before \gset

select public.confirm_payment(:inv_before, 11200, 'smoke', 'robokassa');
select lessons_balance as before_expect_4, debt_amount as debt_expect_0
from public.profiles where id = (select id from _s);

-- First lesson after the pack ended: full debt and 3 left.
update public.profiles
set lessons_balance = 0, debt_amount = 0
where id = (select id from _s);
select public.apply_lesson_completion_charge((select id from _s), null, true);
select lessons_balance as after_lesson_expect_3, debt_amount as debt_expect_11200
from public.profiles where id = (select id from _s);

-- Paying that debt must keep 3, not add 4 again.
insert into public.payment_transactions
  (student_id, product_code, purpose, amount_rub, provider, status, metadata)
values ((select id from _s), null, 'lesson_debt', 11200, 'robokassa', 'pending', '{}'::jsonb)
returning invoice_no as inv_debt \gset

select public.confirm_payment(:inv_debt, 11200, 'smoke', 'robokassa');
select lessons_balance as paid_debt_expect_3, debt_amount as debt_expect_0
from public.profiles where id = (select id from _s);

-- Package button after the first lesson: still 3, debt cleared.
update public.profiles
set lessons_balance = 0, debt_amount = 0
where id = (select id from _s);
select public.apply_lesson_completion_charge((select id from _s), null, true);
insert into public.payment_transactions
  (student_id, product_code, purpose, amount_rub, provider, status, metadata)
values ((select id from _s), null, 'lesson_package', 11200, 'robokassa', 'pending',
        '{"lessons_count":4}'::jsonb)
returning invoice_no as inv_pack \gset
select public.confirm_payment(:inv_pack, 11200, 'smoke', 'robokassa');
select lessons_balance as paid_pack_expect_3, debt_amount as debt_expect_0
from public.profiles where id = (select id from _s);

rollback;
"""


def local_env() -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in (ROOT / ".env.local").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def psql(client: paramiko.SSHClient, sql_text: str, label: str) -> None:
    print(f">>> {label}", flush=True)
    _, stdout, stderr = client.exec_command(
        "docker exec -i supabase-db psql -U postgres -d postgres -v ON_ERROR_STOP=1",
        timeout=120,
    )
    stdout.channel.send(sql_text.encode("utf-8"))
    stdout.channel.shutdown_write()
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    code = stdout.channel.recv_exit_status()
    if out:
        print(out[-8000:], flush=True)
    if err.strip():
        print(err[-2500:], file=sys.stderr, flush=True)
    if code:
        raise SystemExit(f"{label} failed ({code})")


def main() -> None:
    env = local_env()
    password = os.environ.get("UVS_SSH_PASS") or env.get("UVS_SSH_PASS", "")
    if not password:
        raise SystemExit("UVS_SSH_PASS is not set")
    mode = sys.argv[1] if len(sys.argv) > 1 else "all"

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(
        os.environ.get("UVS_SSH_HOST") or env.get("UVS_SSH_HOST", "5.42.123.142"),
        username="root",
        password=password,
        timeout=30,
        allow_agent=False,
        look_for_keys=False,
    )
    try:
        if mode in ("all", "apply"):
            psql(client, SQL.read_text(encoding="utf-8"), "apply migration")
        if mode in ("all", "smoke"):
            psql(client, SMOKE, "rollback smoke test")
    finally:
        client.close()


if __name__ == "__main__":
    main()
