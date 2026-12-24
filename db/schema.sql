PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS groups (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  name        TEXT NOT NULL UNIQUE,
  sort        INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS proxies (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  label       TEXT NOT NULL,
  server      TEXT NOT NULL,              -- http://host:port 或 socks5://host:port
  username    TEXT,
  password    TEXT,
  enabled     INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS accounts (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  platform      TEXT NOT NULL DEFAULT 'sph',   -- sph 视频号 / douyin 抖音 / kuaishou 快手 / xiaohongshu 小红书
  nickname      TEXT NOT NULL,
  group_id      INTEGER REFERENCES groups(id) ON DELETE SET NULL,
  proxy_id      INTEGER REFERENCES proxies(id) ON DELETE SET NULL,
  profile_dir   TEXT NOT NULL,                 -- Chrome user-data 目录
  login_state   TEXT NOT NULL DEFAULT 'unknown', -- unknown|ok|expired
  last_check_at TEXT,
  status        TEXT NOT NULL DEFAULT 'idle',  -- idle|busy|error
  note          TEXT,
  last_post_ts  REAL,                          -- T7：上次进入发表的时间戳（同号间隔用，时区无关）
  login_at      TEXT,                          -- T11：最近一次扫码成功时间（本地时间）
  sph_name      TEXT,                          -- T11：视频号助手首页读到的视频号名称
  sph_id        TEXT,                          -- T11：视频号 ID
  avatar_url    TEXT,                          -- T11：头像地址
  fans          INTEGER,                       -- T11：关注者数
  works         INTEGER,                       -- T11：视频数
  profile_at    TEXT,                          -- T11：上次读到资料的时间
  created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- T7：一次批量发布 = 一个批次，间隔设置挂在批次上
CREATE TABLE IF NOT EXISTS batches (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  mode        TEXT NOT NULL,                 -- all|one_to_one|even
  gap_min     INTEGER NOT NULL,              -- 账号间隔（秒），任意两条任务之间
  gap_max     INTEGER NOT NULL,
  same_gap    INTEGER NOT NULL,              -- 同号间隔（秒），同一账号两次发表之间
  created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS assets (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  path        TEXT NOT NULL,
  kind        TEXT NOT NULL,              -- video|image
  size        INTEGER,
  duration_ms INTEGER,
  sha256      TEXT,
  title       TEXT,
  cover       TEXT,
  created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS tasks (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id   INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  asset_id     INTEGER REFERENCES assets(id) ON DELETE SET NULL,
  title        TEXT,
  descr        TEXT,
  topics       TEXT,                      -- #话题1 #话题2
  location     TEXT,
  cover        TEXT,
  original     INTEGER NOT NULL DEFAULT 0,
  publish_at   TEXT,                      -- 定时发表，空=立即
  state        TEXT NOT NULL DEFAULT 'queued',
                 -- queued|uploading|transcoding|ready|posting|done|failed|paused|cancelled（T9）
  idem_key     TEXT UNIQUE,               -- 幂等键：账号+素材hash+日期窗
  attempt      INTEGER NOT NULL DEFAULT 0,
  error        TEXT,
  remote_id    TEXT,
  batch_id     INTEGER REFERENCES batches(id) ON DELETE SET NULL,  -- T7
  short_title  TEXT,                      -- T8：短标题（6~16 字），空=不填
  collection   TEXT,                      -- T8：合集名（只选已有的，不新建），空=不加
  activity     TEXT,                      -- T8：活动名或「发起者 · 活动名」，空=不参与
  as_draft     INTEGER NOT NULL DEFAULT 0, -- T8：1=只存草稿不发表（不能和定时同用）
  comment      TEXT,                      -- T16：发表后追加的首条评论，空=不评论
  comment_state TEXT,                     -- T16：空=不评论 / waiting=定时作品等到点后补 / running / done / failed
  comment_error TEXT,                     -- T16：评论失败原因（不影响发表结果）
  post_title   TEXT,                      -- 抖音 / 小红书的标题（视频号用 short_title）
  ai           INTEGER NOT NULL DEFAULT 0, -- 1 = 勾平台的「AI 生成」声明（抖音 / 快手 / 小红书）
  fit          INTEGER NOT NULL DEFAULT 0, -- 1 = 上传前适配竖屏画面（同上三个平台）
  created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  updated_at   TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS task_logs (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  level      TEXT NOT NULL DEFAULT 'info',
  message    TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- T12：本地草稿箱。存的是整张「批量发视频」表单（JSON），只在本机，和视频号后台的「草稿箱」无关
CREATE TABLE IF NOT EXISTS drafts (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT NOT NULL,
  payload    TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- T13：作品列表本地缓存。数据来自视频号助手「视频管理」页自己加载的列表（不主动调接口），只读不改平台
CREATE TABLE IF NOT EXISTS works (
  account_id   INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  object_id    TEXT NOT NULL,                 -- 平台作品 ID（exportId）
  descr        TEXT NOT NULL DEFAULT '',
  short_title  TEXT NOT NULL DEFAULT '',
  cover_url    TEXT NOT NULL DEFAULT '',
  duration     INTEGER,                       -- 秒
  created_at   TEXT,                          -- 提交时间（北京时间）
  publish_at   TEXT,                          -- 定时作品的发表时间；立即发的 = created_at
  state        TEXT NOT NULL DEFAULT 'published',  -- published / scheduled / disabled
  visible_type INTEGER,                       -- 平台原值，1 = 公开（其余值未实测）
  views        INTEGER NOT NULL DEFAULT 0,
  likes        INTEGER NOT NULL DEFAULT 0,    -- 点赞（爱心）
  comments     INTEGER NOT NULL DEFAULT 0,
  forwards     INTEGER NOT NULL DEFAULT 0,
  favs         INTEGER NOT NULL DEFAULT 0,    -- 推荐（大拇指）
  follows      INTEGER NOT NULL DEFAULT 0,    -- 由该作品带来的关注
  url          TEXT NOT NULL DEFAULT '',      -- 作品网页地址
  review_state TEXT,                          -- 平台审核：''=正常 reviewing=审核中 rejected=没通过 limited=限流；NULL=旧版本没读过
  review       TEXT NOT NULL DEFAULT '',      -- 平台给的原因
  gone         INTEGER NOT NULL DEFAULT 0,    -- 上次完整同步时平台列表里已没有（删了 / 不可见）
  first_seen   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  synced_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  PRIMARY KEY (account_id, object_id)
);

-- T13：每个账号最近一次作品同步的结果
CREATE TABLE IF NOT EXISTS works_sync (
  account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
  synced_at  TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  total      INTEGER,          -- 平台列表给出的总数
  fetched    INTEGER NOT NULL DEFAULT 0,
  complete   INTEGER NOT NULL DEFAULT 0,  -- 1 = 全部翻完；0 = 只拿到一部分（翻页失败等）
  note       TEXT NOT NULL DEFAULT ''
);

-- T14：每个账号每天（北京时间）一行快照，当天多次读到时以最后一次为准。
-- 粉丝 / 作品数来自首页资料卡（扫码、保鲜、打开后台时读）；播放等来自作品同步（只统计平台上还在的作品）。
-- 没同步过作品的账号，播放等列为 NULL（区别于真的是 0）
CREATE TABLE IF NOT EXISTS account_daily (
  account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  day        TEXT NOT NULL,      -- YYYY-MM-DD 北京时间
  fans       INTEGER,
  works      INTEGER,            -- 首页资料卡上的作品数
  synced     INTEGER,            -- 本地同步到的作品条数
  views      INTEGER,
  likes      INTEGER,
  comments   INTEGER,
  forwards   INTEGER,
  favs       INTEGER,
  follows    INTEGER,
  updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  PRIMARY KEY (account_id, day)
);

-- T15：界面里可改的设置（JSON 值）。没存过的键用 settings.py 里的默认值
CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- T15：提醒记录（账号掉线 / 发布失败 / 数据规则）。dedupe 防同一件事反复提醒
CREATE TABLE IF NOT EXISTS events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  kind       TEXT NOT NULL,              -- offline / task_failed / hot / cold
  account_id INTEGER REFERENCES accounts(id) ON DELETE CASCADE,
  title      TEXT NOT NULL,
  body       TEXT NOT NULL DEFAULT '',
  dedupe     TEXT UNIQUE,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  read       INTEGER NOT NULL DEFAULT 0,
  sent       INTEGER NOT NULL DEFAULT 0, -- 1 = 已按当时的通知设置发出（或无需发）
  sent_note  TEXT NOT NULL DEFAULT ''    -- 各渠道结果，如「Windows 通知 ✓；企业微信 ✗ 超时」
);

-- T15：播放采样（每次作品同步记一次），算播放流速用；只留最近 7 天
CREATE TABLE IF NOT EXISTS work_samples (
  account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  object_id  TEXT NOT NULL,
  ts         INTEGER NOT NULL,           -- unix 秒
  views      INTEGER NOT NULL DEFAULT 0,
  likes      INTEGER NOT NULL DEFAULT 0,
  comments   INTEGER NOT NULL DEFAULT 0,
  forwards   INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (account_id, object_id, ts)
);

-- 0.23.0：评论。只读平台评论管理页自己加载的；回复只在用户点了「回复」时才发
CREATE TABLE IF NOT EXISTS comments (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id  INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  object_id   TEXT NOT NULL,                 -- 哪条作品（works.object_id）
  comment_id  TEXT NOT NULL,                 -- 平台评论 ID
  parent_id   TEXT NOT NULL DEFAULT '',      -- 回复的是哪条
  user_name   TEXT NOT NULL DEFAULT '',
  avatar      TEXT NOT NULL DEFAULT '',
  text        TEXT NOT NULL DEFAULT '',
  at          TEXT,                          -- 北京时间
  likes       INTEGER NOT NULL DEFAULT 0,
  replies     INTEGER NOT NULL DEFAULT 0,
  mine        INTEGER NOT NULL DEFAULT 0,    -- 1 = 自己发的
  seen        INTEGER NOT NULL DEFAULT 0,    -- 1 = 在软件里看过了
  reply       TEXT NOT NULL DEFAULT '',      -- 在软件里回的内容
  reply_state TEXT NOT NULL DEFAULT '',      -- sending / done / failed / unsure
  reply_error TEXT NOT NULL DEFAULT '',
  first_seen  TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  UNIQUE(account_id, comment_id)
);
CREATE TABLE IF NOT EXISTS comments_sync (    -- 每条作品上次读评论时平台显示有几条，没变就不再打开
  account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  object_id  TEXT NOT NULL,
  n          INTEGER NOT NULL DEFAULT 0,
  at         TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  PRIMARY KEY (account_id, object_id)
);

CREATE INDEX IF NOT EXISTS idx_tasks_state   ON tasks(state);
CREATE INDEX IF NOT EXISTS idx_tasks_account ON tasks(account_id);
CREATE INDEX IF NOT EXISTS idx_accounts_group ON accounts(group_id);
