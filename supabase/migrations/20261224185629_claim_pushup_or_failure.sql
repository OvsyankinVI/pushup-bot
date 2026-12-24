-- Return one terminal failure to the worker instead of silently discarding
-- every expired third attempt. Keep the old RPC available for rollback.
create function public.claim_pushup_or_failure()
returns setof public.pushup_attempts
language sql volatile security invoker set search_path = '' as $$
  with candidate as (
    select p.id
    from public.pushup_attempts p
    where p.status='processing' and p.telegram_file_id is not null
      and (p.processing_started_at is null or p.processing_started_at < now() - interval '10 minutes')
    order by p.created_at,p.id
    for update skip locked
    limit 1
  )
  update public.pushup_attempts p
  set status = case when p.attempt_count >= 3 then 'failed' else p.status end,
      rejection_reason = case when p.attempt_count >= 3 then 'retry_limit_exceeded' else p.rejection_reason end,
      processed_at = case when p.attempt_count >= 3 then now() else p.processed_at end,
      processing_started_at = case when p.attempt_count >= 3 then null else now() end,
      attempt_count = case when p.attempt_count >= 3 then p.attempt_count else p.attempt_count+1 end
  from candidate c where p.id=c.id
  returning p.*;
$$;
revoke all on function public.claim_pushup_or_failure() from public,anon,authenticated;
grant execute on function public.claim_pushup_or_failure() to service_role;
