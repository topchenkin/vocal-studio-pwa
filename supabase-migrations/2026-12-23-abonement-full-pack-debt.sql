-- Abonement students are never billed by the one-time lesson price.
-- The first completed lesson after a pack is used up opens the next pack:
-- full pack price goes to debt, and that lesson consumes 1 of the 4, so 3 remain.
-- Paying the pack before that lesson credits 4. Paying after it only clears the
-- debt, because the remaining lessons are already on the balance.

create or replace function public.apply_lesson_completion_charge(
  p_student_id uuid,
  p_paid_at timestamptz,
  p_allow_debt boolean
)
returns void
language plpgsql
as $$
declare
  target_pay_type text;
  target_lesson_price numeric(10, 2);
  target_abonement_price numeric(10, 2);
  target_balance integer;
begin
  select lesson_pay_type, custom_lesson_price, custom_abonement_price, lessons_balance
  into target_pay_type, target_lesson_price, target_abonement_price, target_balance
  from public.profiles
  where id = p_student_id
  for update;

  if target_pay_type = 'abonement' then
    if coalesce(target_balance, 0) > 0 then
      update public.profiles
      set lessons_balance = lessons_balance - 1
      where id = p_student_id;
    elsif coalesce(target_abonement_price, 0) > 0 then
      update public.profiles
      set debt_amount = debt_amount + target_abonement_price,
          lessons_balance = 3
      where id = p_student_id;
    end if;
  elsif p_paid_at is null and p_allow_debt then
    update public.profiles
    set debt_amount = debt_amount + coalesce(target_lesson_price, 0)
    where id = p_student_id;
  end if;
end;
$$;

create or replace function public.confirm_payment(
  p_invoice_no integer,
  p_out_sum numeric,
  p_external_id text default null,
  p_provider text default null
)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
  tx public.payment_transactions%rowtype;
  product_tier text;
  is_duo boolean;
  gift_id uuid;
  confirmed_provider text;
  months integer;
  lessons_add integer;
  new_end timestamptz;
  lesson_id uuid;
  lesson_status text;
  held_debt numeric(10, 2);
  held_balance integer;
  held_pay_type text;
  pack_price numeric(10, 2);
  lessons_settled integer := 0;
  opened_packs integer := 0;
begin
  if p_invoice_no is null or p_invoice_no <= 0 then
    raise exception 'Invalid invoice';
  end if;

  select * into tx
  from public.payment_transactions
  where invoice_no = p_invoice_no
  for update;

  if not found then
    raise exception 'Invoice not found';
  end if;

  if abs(tx.amount_rub - p_out_sum) > 0.009 then
    raise exception 'Amount mismatch';
  end if;

  if tx.status = 'confirmed' then
    return jsonb_build_object('ok', true, 'already', true, 'id', tx.id);
  end if;

  if tx.status <> 'pending' then
    raise exception 'Invoice is not pending';
  end if;

  confirmed_provider := coalesce(nullif(trim(p_provider), ''), tx.provider, 'yookassa');

  is_duo := coalesce((tx.metadata ->> 'is_duo')::boolean, false)
    or coalesce(tx.product_code, '') ilike '%duo%';
  product_tier := coalesce(
    tx.metadata ->> 'tier',
    replace(coalesce(tx.product_code, ''), '_duo', '')
  );
  gift_id := nullif(tx.metadata ->> 'gift_id', '')::uuid;
  months := greatest(coalesce(nullif(tx.metadata ->> 'months', '')::integer, 1), 1);
  lessons_add := 4;
  lesson_id := nullif(tx.metadata ->> 'lesson_id', '')::uuid;

  if tx.purpose = 'lesson_debt' then
    select
      coalesce(debt_amount, 0),
      lesson_pay_type,
      coalesce(custom_abonement_price, 0)
    into held_debt, held_pay_type, pack_price
    from public.profiles
    where id = tx.student_id and role = 'student'
    for update;
    if not found then raise exception 'Student profile was not found'; end if;

    -- Full-pack debt means the new pack is already open and the finished
    -- lessons are already reflected in lessons_balance. Clear one pack of debt
    -- and do not add lessons again.
    if held_pay_type = 'abonement'
       and pack_price > 0
       and tx.amount_rub + 0.009 >= pack_price
       and held_debt + 0.009 >= pack_price then
      opened_packs := floor((held_debt + 0.009) / pack_price)::integer;
      lessons_settled := 0;
      update public.profiles
      set debt_amount = greatest(debt_amount - pack_price * opened_packs, 0)
      where id = tx.student_id;
    else
      update public.profiles
      set debt_amount = greatest(debt_amount - tx.amount_rub, 0)
      where id = tx.student_id;
    end if;
  elsif tx.purpose = 'lesson_package' then
    select
      coalesce(debt_amount, 0),
      coalesce(lessons_balance, 0),
      lesson_pay_type,
      case when custom_abonement_price > 0 then custom_abonement_price else tx.amount_rub end
    into held_debt, held_balance, held_pay_type, pack_price
    from public.profiles
    where id = tx.student_id and role = 'student'
    for update;
    if not found then raise exception 'Student profile was not found'; end if;

    if held_pay_type = 'abonement'
       and pack_price > 0
       and held_debt + 0.009 >= pack_price then
      -- First lesson of the new pack already happened: debt is the full pack,
      -- balance already holds the unused lessons. Do not add 4 again.
      opened_packs := floor((held_debt + 0.009) / pack_price)::integer;
      lessons_settled := lessons_add;
      update public.profiles
      set
        lesson_pay_type = 'abonement',
        debt_amount = greatest(debt_amount - pack_price * opened_packs, 0),
        custom_abonement_price = case
          when custom_abonement_price > 0 then custom_abonement_price
          else tx.amount_rub
        end
      where id = tx.student_id and role = 'student';
    else
      lessons_settled := 0;
      update public.profiles
      set
        lesson_pay_type = 'abonement',
        lessons_balance = lessons_balance + lessons_add,
        custom_abonement_price = case
          when custom_abonement_price > 0 then custom_abonement_price
          else tx.amount_rub
        end
      where id = tx.student_id and role = 'student';
    end if;
    if not found then raise exception 'Student profile was not found'; end if;
  elsif tx.purpose = 'lesson_one_time' then
    if lesson_id is null then
      raise exception 'Lesson was not specified';
    end if;
    update public.lessons
    set paid_at = coalesce(paid_at, now())
    where id = lesson_id
      and student_id = tx.student_id
    returning status into lesson_status;
    if not found then
      raise exception 'Lesson was not found';
    end if;
    if lesson_status = 'completed' then
      update public.profiles
      set debt_amount = greatest(debt_amount - tx.amount_rub, 0)
      where id = tx.student_id;
    end if;
  elsif tx.purpose = 'app_subscription' then
    new_end := public.extend_app_subscription(
      tx.student_id,
      product_tier,
      is_duo,
      months
    );
  elsif tx.purpose = 'gift_certificate' then
    update public.gift_certificates
    set
      status = 'paid',
      paid_at = now(),
      expires_at = now() + interval '12 months',
      payment_id = tx.id,
      invoice_no = tx.invoice_no
    where id = coalesce(gift_id, (
      select id from public.gift_certificates where payment_id = tx.id limit 1
    ))
      and status in ('pending_payment', 'paid');
    if not found then
      raise exception 'Gift certificate was not found';
    end if;
  elsif tx.purpose = 'test_payment' then
    null;
  else
    raise exception 'Unsupported payment purpose';
  end if;

  update public.payment_transactions
  set
    status = 'confirmed',
    provider = confirmed_provider,
    external_id = coalesce(nullif(p_external_id, ''), external_id),
    confirmed_at = now(),
    metadata = metadata || jsonb_build_object(
      'confirmed_via', confirmed_provider,
      'app_sub_expires_at', new_end,
      'lessons_settled', lessons_settled
    )
  where id = tx.id;

  return jsonb_build_object(
    'ok', true,
    'already', false,
    'id', tx.id,
    'app_sub_expires_at', new_end,
    'lessons_settled', lessons_settled
  );
end;
$$;

revoke all on function public.apply_lesson_completion_charge(uuid, timestamptz, boolean)
  from public, anon, authenticated;
grant execute on function public.apply_lesson_completion_charge(uuid, timestamptz, boolean)
  to service_role;

revoke all on function public.confirm_payment(integer, numeric, text, text) from public;
grant execute on function public.confirm_payment(integer, numeric, text, text) to service_role;

notify pgrst, 'reload schema';
