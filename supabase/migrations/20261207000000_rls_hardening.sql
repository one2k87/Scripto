-- 2026-12-07 코드리뷰 #1(P0): 권한 상승 경로 차단
-- ① 일반 사용자가 자기 profiles.role 을 admin 으로 바꾸지 못하게 한다.
--    (SQL 편집기·service_role 처럼 auth.uid() 가 없는 서버 맥락의 관리자 지정은 그대로 허용)
create or replace function public.prevent_role_change()
returns trigger language plpgsql security definer set search_path = public as $$
begin
  if new.role is distinct from old.role and auth.uid() is not null and not public.is_admin() then
    raise exception 'role 변경은 관리자만 할 수 있습니다';
  end if;
  return new;
end; $$;

drop trigger if exists trg_prevent_role_change on public.profiles;
create trigger trg_prevent_role_change before update on public.profiles
  for each row execute function public.prevent_role_change();

-- UPDATE 정책에 WITH CHECK 를 명시(본인 행만 수정, 다른 사람 행으로 바꿔치기 불가)
drop policy if exists "own update profiles" on public.profiles;
create policy "own update profiles" on public.profiles for update
  using (id = auth.uid()) with check (id = auth.uid());

-- ② start_trial(SECURITY DEFINER)은 결제 웹훅(service_role)만 호출
revoke execute on function public.start_trial(uuid, text) from public, anon, authenticated;
grant execute on function public.start_trial(uuid, text) to service_role;

-- ③ admin_stats 뷰는 호출자 권한으로 실행(RLS 적용) + 익명 접근 차단
alter view public.admin_stats set (security_invoker = true);
revoke all on public.admin_stats from anon;
