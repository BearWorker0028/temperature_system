create table if not exists public.temperatures (
  id bigserial primary key,
  timestamp timestamptz not null,
  channel text not null,
  name text,
  value double precision not null,
  status text default 'NORMAL'
);

create index if not exists idx_temperatures_channel_time
  on public.temperatures (channel, timestamp desc);

create index if not exists idx_temperatures_time
  on public.temperatures (timestamp desc);

create table if not exists public.alarm_settings (
  channel text primary key,
  name text,
  hi double precision,
  lo double precision,
  delay integer default 0,
  alarm_enabled integer default 1
);

create table if not exists public.alarm_history (
  id bigserial primary key,
  triggered_at timestamptz not null,
  channel text,
  name text,
  value double precision,
  alarm_type text,
  hi double precision,
  lo double precision
);

insert into public.alarm_settings (channel, name, hi, lo) values
  ('ch01', '成品庫',     60, -50),
  ('ch02', '急速庫16HP', 60, -50),
  ('ch03', '冷藏庫(小)', 60, -50),
  ('ch04', '冷藏庫(大)', 60, -50),
  ('ch05', '原料庫',     60, -50),
  ('ch06', '急速庫10HP', 60, -50),
  ('ch07', '處理廠',     60, -50),
  ('ch08', '儲冰桶',     60, -50),
  ('ch09', '熱水桶',     60, -50),
  ('ch10', '機房',       60, -50),
  ('ch11', '電器室',     60, -50),
  ('ch12', '電腦室',     60, -50)
on conflict (channel) do nothing;
