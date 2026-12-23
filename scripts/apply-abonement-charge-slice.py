"""Apply abonement pack-slice charge fix and credit Vitaliy invoice 1110."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import paramiko

ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / "supabase-migrations" / "2026-12-23-abonement-charge-pack-slice.sql"

CREDIT = r"""
\pset pager off
begin;

select id as sid from public.profiles where email = 'butaluk16@mail.ru' \gset

select lessons_balance, debt_amount, lesson_pay_type
from public.profiles where id = :'sid'::uuid
for update;

-- Invoice 1110 was paid as lesson_debt for the full pack price while the
-- balance stayed 0. Credit the 4 lessons once.
update public.profiles
set lessons_balance = 4,
    lesson_pay_type = 'abonement'
where id = :'sid'::uuid
  and lessons_balance = 0
  and debt_amount = 0
  and exists (
    select 1 from public.payment_transactions
    where invoice_no = 1110
      and student_id = :'sid'::uuid
      and status = 'confirmed'
      and purpose = 'lesson_debt'
      and amount_rub = 11200
      and coalesce(metadata ->> 'lessons_credited', '') = ''
  );

update public.payment_transactions
set metadata = metadata || jsonb_build_object('lessons_credited', 4, 'lessons_credit_reason', 'debt_paid_as_pack')
where invoice_no = 1110
  and student_id = :'sid'::uuid
  and coalesce(metadata ->> 'lessons_credited', '') = '';

insert into public.notifications (recipient_id, recipient_role, title, message, kind)
select :'sid'::uuid, 'student', 'Уроки начислены',
  'По оплате счёта №1110 на баланс начислено 4 урока.', 'payment'
where exists (
  select 1 from public.profiles
  where id = :'sid'::uuid and lessons_balance = 4
);

select lessons_balance, debt_amount from public.profiles where id = :'sid'::uuid;
select metadata ->> 'lessons_credited' as credited from public.payment_transactions where invoice_no = 1110;

commit;
"""

SMOKE = r"""
\pset pager off
begin;
create temp table _s on commit drop as
  select id from public.profiles where email = 'butaluk16@mail.ru';

update public.profiles
set lesson_pay_type = 'abonement', lessons_balance = 0,
    debt_amount = 0, custom_abonement_price = 11200, custom_lesson_price = 0
where id = (select id from _s);

select public.apply_lesson_completion_charge((select id from _s), null, true);
select debt_amount as debt_expect_2800, lessons_balance as balance_expect_0
from public.profiles where id = (select id from _s);

select
  pg_get_functiondef('public.complete_lesson(uuid)'::regprocedure)
    like '%apply_lesson_completion_charge%' as complete_uses_charge,
  pg_get_functiondef('public.auto_complete_started_lessons()'::regprocedure)
    like '%apply_lesson_completion_charge%' as auto_uses_charge,
  pg_get_functiondef('public.charge_late_cancel(uuid)'::regprocedure)
    like '%apply_lesson_completion_charge%' as cancel_uses_charge;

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
        if mode in ("all", "credit"):
            psql(client, CREDIT, "credit Vitaliy")
    finally:
        client.close()


if __name__ == "__main__":
    main()
