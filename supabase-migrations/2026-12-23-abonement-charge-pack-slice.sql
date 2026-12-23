-- Live complete_lesson / auto_complete / late cancel were charging a zero-balance
-- abonement lesson with custom_lesson_price. Abonement students keep that price
-- at 0, so finished lessons neither reduced a pack nor created debt. The shared
-- charge function already adds 1/4 of the pack price; these paths must call it.
-- Timing rules already on the server (auto-complete delay, late-cancel window)
-- stay as they are.

create or replace function public.complete_lesson(lesson_id uuid)
returns void
language plpgsql
security definer
set search_path = public
as $$
declare
  target_student_id uuid;
  target_paid_at timestamptz;
  target_when timestamptz;
  target_reschedule text;
  target_cancel text;
begin
  if not public.current_user_is_admin() then
    raise exception 'Admin access required';
  end if;

  select student_id, paid_at, datetime, reschedule_request, cancel_request
  into target_student_id, target_paid_at, target_when, target_reschedule, target_cancel
  from public.lessons
  where id = lesson_id and status = 'scheduled'
  for update;

  if target_student_id is null then
    raise exception 'Scheduled lesson with a student was not found';
  end if;

  if target_when > now() then
    raise exception 'Cannot complete a future lesson';
  end if;

  if target_reschedule = 'pending' or target_cancel = 'pending' then
    raise exception 'Resolve the pending request first';
  end if;

  perform public.apply_lesson_completion_charge(target_student_id, target_paid_at, true);

  update public.lessons
  set status = 'completed'
  where id = lesson_id;
end;
$$;

create or replace function public.auto_complete_started_lessons()
returns integer
language plpgsql
security definer
set search_path = public
as $$
declare
  les record;
  closed integer := 0;
begin
  if auth.role() <> 'service_role' then
    return 0;
  end if;

  for les in
    select id, student_id, paid_at
    from public.lessons
    where status = 'scheduled'
      and student_id is not null
      and datetime + interval '1 hour' <= now()
      and coalesce(reschedule_request, 'none') <> 'pending'
      and coalesce(cancel_request, 'none') <> 'pending'
    order by datetime
    for update skip locked
  loop
    perform public.apply_lesson_completion_charge(les.student_id, les.paid_at, true);

    update public.lessons
    set status = 'completed'
    where id = les.id;

    closed := closed + 1;
  end loop;

  return closed;
end;
$$;

create or replace function public.charge_late_cancel(target_lesson_id uuid)
returns void
language plpgsql
security definer
set search_path = public
as $$
declare
  target_student_id uuid;
  target_when timestamptz;
  target_paid_at timestamptz;
begin
  select student_id, datetime, paid_at
  into target_student_id, target_when, target_paid_at
  from public.lessons
  where id = target_lesson_id;

  if target_student_id is null then
    return;
  end if;
  if target_when - now() >= interval '24 hours' then
    return;
  end if;

  perform public.apply_lesson_completion_charge(target_student_id, target_paid_at, true);
end;
$$;

revoke all on function public.complete_lesson(uuid) from public;
grant execute on function public.complete_lesson(uuid) to authenticated;

revoke all on function public.auto_complete_started_lessons() from public;
grant execute on function public.auto_complete_started_lessons() to service_role;

revoke all on function public.charge_late_cancel(uuid) from public;
revoke all on function public.charge_late_cancel(uuid) from authenticated;
grant execute on function public.charge_late_cancel(uuid) to service_role;

notify pgrst, 'reload schema';
