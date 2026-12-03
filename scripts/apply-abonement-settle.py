"""Apply abonement pay-settles-held-lessons migration, then rollback smoke test.
Requires UVS_SSH_PASS (env or .env.local)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import paramiko

ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / "supabase-migrations" / "2026-12-03-abonement-pay-settles-held-lessons.sql"

# Everything below runs in one transaction and is rolled back.
SMOKE = r"""
\pset pager off
begin;
create temp table _s on commit drop as
  select id from public.profiles where email = 'butaluk16@mail.ru';

update public.profiles
set lesson_pay_type = 'abonement', lessons_balance = 0,
    debt_amount = 5600, custom_abonement_price = 11200
where id = (select id from _s);

insert into public.payment_transactions
  (student_id, product_code, purpose, amount_rub, provider, status, metadata)
values ((select id from _s), null, 'lesson_package', 11200, 'robokassa', 'pending',
        '{"lessons_count":4}'::jsonb)
returning invoice_no \gset

select 'case: 2 held lessons' as scenario;
select public.confirm_payment(:invoice_no, 11200, 'smoke', 'robokassa');
select lessons_balance as balance_expect_2, debt_amount as debt_expect_0
from public.profiles where id = (select id from _s);

-- 1 held lesson
update public.profiles set lessons_balance = 0, debt_amount = 2800 where id = (select id from _s);
insert into public.payment_transactions
  (student_id, product_code, purpose, amount_rub, provider, status, metadata)
values ((select id from _s), null, 'lesson_package', 11200, 'robokassa', 'pending', '{}'::jsonb)
returning invoice_no as inv2 \gset
select 'case: 1 held lesson' as scenario;
select public.confirm_payment(:inv2, 11200, 'smoke2', 'robokassa');
select lessons_balance as balance_expect_3, debt_amount as debt_expect_0
from public.profiles where id = (select id from _s);

-- no held lessons: plain +4
update public.profiles set lessons_balance = 0, debt_amount = 0 where id = (select id from _s);
insert into public.payment_transactions
  (student_id, product_code, purpose, amount_rub, provider, status, metadata)
values ((select id from _s), null, 'lesson_package', 11200, 'robokassa', 'pending', '{}'::jsonb)
returning invoice_no as inv3 \gset
select 'case: nothing held' as scenario;
select public.confirm_payment(:inv3, 11200, 'smoke3', 'robokassa');
select lessons_balance as balance_expect_4, debt_amount as debt_expect_0
from public.profiles where id = (select id from _s);

-- leftover balance + odd manual debt must not be eaten
update public.profiles set lessons_balance = 2, debt_amount = 2800 where id = (select id from _s);
insert into public.payment_transactions
  (student_id, product_code, purpose, amount_rub, provider, status, metadata)
values ((select id from _s), null, 'lesson_package', 11200, 'robokassa', 'pending', '{}'::jsonb)
returning invoice_no as inv4 \gset
select 'case: balance 2 + manual debt (untouched)' as scenario;
select public.confirm_payment(:inv4, 11200, 'smoke4', 'robokassa');
select lessons_balance as balance_expect_6, debt_amount as debt_expect_2800
from public.profiles where id = (select id from _s);

rollback;
select lessons_balance as real_balance_after_rollback, debt_amount as real_debt_after_rollback
from public.profiles where email = 'butaluk16@mail.ru';
"""


def local_env() -> dict[str, str]:
    values: dict[str, str] = {}
    path = ROOT / ".env.local"
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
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
        print(out[-6000:], flush=True)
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
