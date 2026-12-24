-- Service-only, no activation. Preserve the affected dates across restarts.
alter table public.debt_settings add column scheduled_through date;
create table public.debt_rechecks (
  chat_id bigint references public.debt_settings(chat_id) on delete cascade,
  report_date date not null,
  due_at timestamptz not null default now(),
  primary key(chat_id,report_date)
);
alter table public.debt_rechecks enable row level security;
revoke all on public.debt_rechecks from public,anon,authenticated;
grant all on public.debt_rechecks to service_role;

create view public.pending_debt_videos with (security_invoker=true) as
select msg #>> '{chat,id}' as chat_id,
  coalesce(msg #>> '{forward_origin,sender_user,id}', msg #>> '{forward_from,id}', msg #>> '{from,id}') owner_id,
  case when stamp ~ '^[0-9]{1,11}$' then
    (to_timestamp(stamp::double precision) at time zone 'Europe/Moscow')::date end report_date
from public.telegram_update_queue q
cross join lateral (select q.payload->'message' msg) m
cross join lateral (select coalesce(msg #>> '{forward_origin,date}',msg->>'forward_date',msg->>'date') stamp) t
where q.status in ('pending','retry','processing') and msg ? 'video_note';
revoke all on public.pending_debt_videos from public,anon,authenticated;
grant select on public.pending_debt_videos to service_role;

create or replace function public.reconcile_pushup_debts(p_chat_id bigint,p_report_date date)
returns integer language plpgsql security invoker set search_path = '' as $$
declare cutoff date; day_end timestamptz; norm integer; changed integer := 0; r record; existing public.pushup_debts;
begin
  select first_report_date into cutoff from public.debt_settings where chat_id=p_chat_id;
  if cutoff is null or p_report_date < cutoff or p_report_date >= (clock_timestamp() at time zone 'Europe/Moscow')::date then return 0; end if;
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_chat_id::text || ':' || p_report_date::text,0));
  day_end := ((p_report_date + 1)::timestamp at time zone 'Europe/Moscow');
  select h.daily_norm into norm from public.daily_pushup_norm_history h
    where h.chat_id=p_chat_id and h.effective_at < day_end order by h.effective_at desc,h.id desc limit 1;
  norm := coalesce(norm,20);
  for r in
    select m.telegram_user_id,
      coalesce(sum(coalesce(a.pushup_count,0)+a.manual_adjustment) filter (where a.status='accepted'),0)::integer as total,
      coalesce(bool_or(a.status='processing'),false) or exists (
        select 1 from public.pending_debt_videos v where v.chat_id=m.chat_id::text
          and v.report_date=p_report_date and v.owner_id=m.telegram_user_id::text
      ) as pending,
      exists(select 1 from public.sick_leaves s where s.chat_id=m.chat_id and s.patient_id=m.telegram_user_id
        and s.deleted_at is null and p_report_date between s.starts_on and s.ends_on) as sick
    from public.members m left join public.pushup_attempts a on a.chat_id=m.chat_id and a.telegram_user_id=m.telegram_user_id and a.report_date=p_report_date
    where m.chat_id=p_chat_id and m.active and m.created_at < day_end
    group by m.chat_id,m.telegram_user_id
  loop
    select * into existing from public.pushup_debts where chat_id=p_chat_id and telegram_user_id=r.telegram_user_id and report_date=p_report_date for update;
    if existing.id is null then
      if not r.pending and not r.sick and r.total < norm then
        insert into public.pushup_debts(chat_id,telegram_user_id,report_date,daily_norm,actual_count)
        values(p_chat_id,r.telegram_user_id,p_report_date,norm,r.total) returning * into existing;
        insert into public.debt_events(chat_id,debt_id,event_type,details) values(p_chat_id,existing.id,'created',jsonb_build_object('norm',norm,'actual',r.total));
        changed := changed + 1;
      end if;
    elsif existing.status='mistake' and existing.closed_by is null
          and existing.close_reason in ('sick_leave','corrected_result')
          and not r.sick and not r.pending and r.total < norm then
      update public.pushup_debts set status='open',closed_at=null,close_reason=null,
        actual_count=r.total,daily_norm=norm where id=existing.id;
      insert into public.debt_events(chat_id,debt_id,event_type,details)
        values(p_chat_id,existing.id,'reconciled',jsonb_build_object('reopened',true,'actual',r.total));
      changed := changed + 1;
    elsif existing.status='open' then
      if r.sick or (not r.pending and r.total >= norm) then
        update public.pushup_debts set status='mistake',closed_at=clock_timestamp(),close_reason=case when r.sick then 'sick_leave' else 'corrected_result' end where id=existing.id;
        insert into public.debt_events(chat_id,debt_id,event_type,details) values(p_chat_id,existing.id,'mistake',jsonb_build_object('reason',case when r.sick then 'sick_leave' else 'corrected_result' end));
        changed := changed + 1;
      elsif not r.pending and (existing.actual_count,existing.daily_norm) is distinct from (r.total,norm) then
        update public.pushup_debts set actual_count=r.total,daily_norm=norm where id=existing.id;
        insert into public.debt_events(chat_id,debt_id,event_type,details) values(p_chat_id,existing.id,'reconciled',jsonb_build_object('norm',norm,'actual',r.total));
        changed := changed + 1;
      end if;
    end if;
    existing := null;
  end loop;
  return changed;
end $$;


create function public.queue_debt_recheck() returns trigger
language plpgsql security definer set search_path='' as $$
declare
  rec record;
  start_day date;
  end_day date;
  cutoff date;
  today date := (clock_timestamp() at time zone 'Europe/Moscow')::date;
begin
  if not exists(select 1 from public.debt_settings) then return null; end if;
  for rec in select old.* where tg_op <> 'INSERT' union all select new.* where tg_op <> 'DELETE'
  loop
    select first_report_date into cutoff from public.debt_settings where chat_id=rec.chat_id;
    if cutoff is null then continue; end if;
    if tg_table_name='sick_leaves' then
      start_day:=rec.starts_on;
      end_day:=rec.ends_on;
    else
      start_day:=rec.report_date;
      end_day:=start_day;
    end if;
    insert into public.debt_rechecks(chat_id,report_date)
      select rec.chat_id, greatest(cutoff,start_day)+i
      from generate_series(0,least(today-1,end_day)-greatest(cutoff,start_day)) i
      on conflict(chat_id,report_date) do update set due_at=now();
  end loop;
  return null;
end $$;
revoke all on function public.queue_debt_recheck() from public,anon,authenticated;
create trigger debt_attempt_changed after insert or delete or update of
  status,pushup_count,manual_adjustment,report_date,telegram_user_id,chat_id
  on public.pushup_attempts for each row execute function public.queue_debt_recheck();
create trigger debt_leave_changed after insert or delete or update of
  starts_on,ends_on,deleted_at,patient_id,chat_id
  on public.sick_leaves for each row execute function public.queue_debt_recheck();

create function public.process_debt_days(p_chat_id bigint) returns jsonb
language plpgsql security invoker set search_path='' as $$
declare
  next_day date;
  yesterday date := (clock_timestamp() at time zone 'Europe/Moscow')::date-1;
  d date;
  changes integer:=0;
  checked integer:=0;
  waiting integer:=0;
begin
  select coalesce(scheduled_through+1,first_report_date) into next_day
    from public.debt_settings where chat_id=p_chat_id for no key update;
  if not found then return jsonb_build_object('active',false); end if;
  if next_day <= yesterday then
    insert into public.debt_rechecks(chat_id,report_date)
      select p_chat_id,next_day+i from generate_series(0,yesterday-next_day) i
      on conflict do nothing;
    update public.debt_settings set scheduled_through=yesterday where chat_id=p_chat_id;
  end if;
  for d in select report_date from public.debt_rechecks
    where chat_id=p_chat_id and due_at<=clock_timestamp()
    order by due_at,report_date desc limit 14 for update
  loop
    checked:=checked+1;
    if exists(select 1 from public.pending_debt_videos where chat_id=p_chat_id::text and report_date=d)
       or exists(select 1 from public.pushup_attempts where chat_id=p_chat_id and report_date=d and status='processing') then
      waiting:=waiting+1;
      update public.debt_rechecks set due_at=clock_timestamp()+interval '30 seconds'
        where chat_id=p_chat_id and report_date=d;
    else
      delete from public.debt_rechecks where chat_id=p_chat_id and report_date=d;
    end if;
    changes:=changes+public.reconcile_pushup_debts(p_chat_id,d);
  end loop;
  return jsonb_build_object('active',true,'checked',checked,'changes',changes,'waiting',waiting);
end $$;
revoke all on function public.process_debt_days(bigint) from public,anon,authenticated;
grant execute on function public.process_debt_days(bigint) to service_role;

do $test$
declare
  c bigint := -800000000012345;
  u bigint := 801234567891;
  d date := (now() at time zone 'Europe/Moscow')::date-1;
  result jsonb;
begin
  begin
    insert into public.members(chat_id,telegram_user_id,active,created_at,display_name) values(c,u,true,now()-interval '5 days','test');
    insert into public.debt_settings(chat_id,activated_at,first_report_date,activated_by)
      values(c,((d-2)::timestamp at time zone 'Europe/Moscow'),d-1,u);
    insert into public.pushup_attempts(chat_id,telegram_user_id,report_date,telegram_message_id,status)
      values(c,u,d,123,'processing');
    result:=public.process_debt_days(c);
    if result->>'waiting'<>'1' or result->>'changes'<>'1'
      or exists(select 1 from public.pushup_debts where chat_id=c and report_date=d)
      then raise exception 'catchup %',result; end if;
    update public.pushup_attempts set status='accepted',pushup_count=15 where chat_id=c;
    perform public.process_debt_days(c);
    if not exists(select 1 from public.pushup_debts where chat_id=c and report_date=d and actual_count=15 and status='open')
      then raise exception 'missing debt'; end if;
    update public.pushup_attempts set manual_adjustment=5 where chat_id=c;
    perform public.process_debt_days(c);
    if not exists(select 1 from public.pushup_debts where chat_id=c and report_date=d and close_reason='corrected_result')
      then raise exception 'manual'; end if;
    insert into public.sick_leaves(chat_id,patient_id,starts_on,ends_on,created_by) values(c,u,d-1,d,u);
    perform public.process_debt_days(c);
    if exists(select 1 from public.pushup_debts where chat_id=c and status='open') then raise exception 'leave'; end if;
    update public.sick_leaves set deleted_at=now(),deleted_by=u where chat_id=c;
    perform public.process_debt_days(c);
    if (select count(*) from public.pushup_debts where chat_id=c and status='open')<>1 then raise exception 'leave removed'; end if;
    if (public.process_debt_days(c)->>'checked')<>'0' then raise exception 'duplicate'; end if;
    raise exception sqlstate 'PT999' using message='rollback fixtures';
  exception when sqlstate 'PT999' then null;
  end;
end $test$;
