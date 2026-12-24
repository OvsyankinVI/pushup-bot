-- Collector schema. Dormant until the backend explicitly activates a chat.
-- All calendar boundaries are Europe/Moscow. Service role is the only API caller.
create table public.debt_settings (
  chat_id bigint primary key,
  activated_at timestamptz not null default now(),
  first_report_date date not null,
  activated_by bigint not null,
  check (first_report_date = (activated_at at time zone 'Europe/Moscow')::date + 1)
);

create table public.debt_collectors (
  chat_id bigint not null,
  telegram_user_id bigint not null,
  appointed_by bigint not null,
  appointed_at timestamptz not null default now(),
  primary key (chat_id, telegram_user_id),
  foreign key (chat_id, telegram_user_id) references public.members(chat_id, telegram_user_id)
);

create table public.debt_collector_events (
  id bigint generated always as identity primary key,
  chat_id bigint not null,
  telegram_user_id bigint not null,
  actor_id bigint not null,
  event_type text not null check (event_type in ('appointed','revoked')),
  created_at timestamptz not null default now()
);

-- Assignment and revocation are audited by the server through one RPC, so
-- the actor for a revocation is preserved as well as the original appointer.
create function public.set_debt_collector(p_chat_id bigint,p_user_id bigint,p_actor_id bigint,p_appoint boolean)
returns boolean language plpgsql security invoker set search_path = '' as $$
declare affected integer;
begin
  if p_appoint is null then raise exception 'invalid action'; end if;
  if p_appoint then
    if not exists(select 1 from public.members where chat_id=p_chat_id and telegram_user_id=p_user_id and active) then raise exception 'collector must be an active member'; end if;
    insert into public.debt_collectors(chat_id,telegram_user_id,appointed_by) values(p_chat_id,p_user_id,p_actor_id) on conflict do nothing;
  else
    delete from public.debt_collectors where chat_id=p_chat_id and telegram_user_id=p_user_id;
  end if;
  get diagnostics affected = row_count;
  if affected > 0 then
    insert into public.debt_collector_events(chat_id,telegram_user_id,actor_id,event_type)
    values(p_chat_id,p_user_id,p_actor_id,case when p_appoint then 'appointed' else 'revoked' end);
  end if;
  return affected > 0;
end $$;

create table public.daily_pushup_norm_history (
  id bigint generated always as identity primary key,
  chat_id bigint not null,
  daily_norm integer not null check (daily_norm between 0 and 10000),
  changed_by bigint,
  effective_at timestamptz not null default clock_timestamp(),
  source text not null check (source in ('baseline', 'change'))
);
create index daily_pushup_norm_history_lookup on public.daily_pushup_norm_history(chat_id, effective_at desc, id desc);
-- Existing value is a baseline from this point, not a reconstruction of past changes.
insert into public.daily_pushup_norm_history(chat_id,daily_norm,changed_by,effective_at,source)
select chat_id,daily_norm,updated_by,clock_timestamp(),'baseline' from public.daily_pushup_norms;

create function public.capture_daily_pushup_norm_history() returns trigger
language plpgsql security invoker set search_path = '' as $$
begin
  if tg_op = 'INSERT' or new.daily_norm is distinct from old.daily_norm then
    insert into public.daily_pushup_norm_history(chat_id,daily_norm,changed_by,source)
    values(new.chat_id,new.daily_norm,new.updated_by,'change');
  end if;
  return new;
end $$;
create trigger capture_daily_pushup_norm_history after insert or update on public.daily_pushup_norms
for each row execute function public.capture_daily_pushup_norm_history();

create table public.pushup_debts (
  id bigint generated always as identity primary key,
  chat_id bigint not null,
  telegram_user_id bigint not null,
  report_date date not null,
  daily_norm integer not null check (daily_norm between 0 and 10000),
  actual_count integer not null check (actual_count >= 0),
  status text not null default 'open' check (status in ('open','paid','mistake')),
  created_at timestamptz not null default now(),
  closed_at timestamptz,
  closed_by bigint,
  close_reason text,
  unique (chat_id, telegram_user_id, report_date),
  unique (chat_id, id),
  foreign key (chat_id,telegram_user_id) references public.members(chat_id,telegram_user_id),
  check ((status = 'open' and closed_at is null and closed_by is null and close_reason is null)
      or (status <> 'open' and closed_at is not null and close_reason is not null)),
  check (status <> 'paid' or closed_by is not null)
);
create index pushup_debts_open_by_chat on public.pushup_debts(chat_id,report_date,telegram_user_id) where status='open';

create table public.debt_events (
  id bigint generated always as identity primary key,
  chat_id bigint not null,
  debt_id bigint not null,
  actor_id bigint,
  event_type text not null check (event_type in ('created','paid','mistake','reminded','reconciled')),
  details jsonb not null default '{}'::jsonb,
  request_id uuid,
  created_at timestamptz not null default now(),
  delivered_at timestamptz,
  delivery_attempts integer not null default 0 check (delivery_attempts >= 0),
  foreign key (chat_id,debt_id) references public.pushup_debts(chat_id,id),
  unique (chat_id,request_id)
);
create index debt_events_pending on public.debt_events(chat_id,id) where delivered_at is null and event_type in ('paid','reminded');

alter table public.debt_settings enable row level security;
alter table public.debt_collectors enable row level security;
alter table public.debt_collector_events enable row level security;
alter table public.daily_pushup_norm_history enable row level security;
alter table public.pushup_debts enable row level security;
alter table public.debt_events enable row level security;
revoke all on public.debt_settings, public.debt_collectors, public.debt_collector_events, public.daily_pushup_norm_history, public.pushup_debts, public.debt_events from public, anon, authenticated;
revoke all on sequence public.debt_collector_events_id_seq, public.daily_pushup_norm_history_id_seq, public.pushup_debts_id_seq, public.debt_events_id_seq from public, anon, authenticated;
grant all on public.debt_settings, public.debt_collectors, public.debt_collector_events, public.daily_pushup_norm_history, public.pushup_debts, public.debt_events to service_role;
grant usage,select on sequence public.debt_collector_events_id_seq, public.daily_pushup_norm_history_id_seq, public.pushup_debts_id_seq, public.debt_events_id_seq to service_role;

-- Idempotent and explicit: deployment alone does not activate the feature.
create function public.activate_debt_tracking(p_chat_id bigint,p_actor_id bigint)
returns public.debt_settings language plpgsql security invoker set search_path = '' as $$
declare result public.debt_settings; ts timestamptz := clock_timestamp();
begin
  insert into public.debt_settings(chat_id,activated_at,first_report_date,activated_by)
  values(p_chat_id,ts,(ts at time zone 'Europe/Moscow')::date+1,p_actor_id)
  on conflict (chat_id) do nothing;
  select * into result from public.debt_settings where chat_id=p_chat_id;
  return result;
end $$;

-- Reconcile one closed day after Telegram ingress has drained. Attempts still
-- processing exclude their owner. Call again after every relevant late change.
create function public.reconcile_pushup_debts(p_chat_id bigint,p_report_date date)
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
      coalesce(bool_or(a.status='processing'),false) as pending,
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

-- Backend authenticates the Telegram actor and determines admin status; never
-- expose this server-only function to public clients.
create function public.act_on_pushup_debt(p_chat_id bigint,p_debt_id bigint,p_actor_id bigint,p_is_admin boolean,p_action text,p_request_id uuid)
returns public.debt_events language plpgsql security invoker set search_path = '' as $$
declare d public.pushup_debts; event public.debt_events;
begin
  if p_request_id is null or p_is_admin is null or p_action not in ('paid','mistake','reminded') then raise exception 'invalid action'; end if;
  if not p_is_admin and not exists(select 1 from public.debt_collectors c join public.members m using(chat_id,telegram_user_id) where c.chat_id=p_chat_id and c.telegram_user_id=p_actor_id and m.active) then raise exception 'not authorized'; end if;
  select * into d from public.pushup_debts where chat_id=p_chat_id and id=p_debt_id for update;
  if not found then raise exception 'debt not found'; end if;
  if not p_is_admin and d.telegram_user_id=p_actor_id and p_action in ('paid','mistake') then raise exception 'cannot resolve own debt'; end if;
  select * into event from public.debt_events where chat_id=p_chat_id and request_id=p_request_id;
  if found then
    if event.debt_id<>p_debt_id or event.actor_id<>p_actor_id or event.event_type<>p_action then raise exception 'request id already used'; end if;
    return event;
  end if;
  if d.status <> 'open' then raise exception 'debt already closed'; end if;
  if p_action in ('paid','mistake') then
    update public.pushup_debts set status=p_action,closed_at=clock_timestamp(),closed_by=p_actor_id,close_reason=case when p_action='paid' then 'payment' else 'manual_correction' end where id=p_debt_id;
  end if;
  insert into public.debt_events(chat_id,debt_id,actor_id,event_type,request_id)
    values(p_chat_id,p_debt_id,p_actor_id,p_action,p_request_id) returning * into event;
  return event;
end $$;

revoke all on function public.set_debt_collector(bigint,bigint,bigint,boolean) from public,anon,authenticated;
grant execute on function public.set_debt_collector(bigint,bigint,bigint,boolean) to service_role;
revoke all on function public.capture_daily_pushup_norm_history() from public,anon,authenticated;
revoke all on function public.activate_debt_tracking(bigint,bigint) from public,anon,authenticated;
revoke all on function public.reconcile_pushup_debts(bigint,date) from public,anon,authenticated;
revoke all on function public.act_on_pushup_debt(bigint,bigint,bigint,boolean,text,uuid) from public,anon,authenticated;
grant execute on function public.activate_debt_tracking(bigint,bigint),public.reconcile_pushup_debts(bigint,date),public.act_on_pushup_debt(bigint,bigint,bigint,boolean,text,uuid) to service_role;
