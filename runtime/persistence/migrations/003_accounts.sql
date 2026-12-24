-- 组织、个人登录账号、浏览器会话和机器身份。组织启用清单由平台管理员维护。
CREATE TABLE beeos_organization (
    organization_id text PRIMARY KEY,
    name text NOT NULL CHECK (btrim(name) <> ''),
    boxes text[] NOT NULL DEFAULT '{}',
    enabled boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE beeos_user (
    user_id text PRIMARY KEY,
    organization_id text NOT NULL REFERENCES beeos_organization(organization_id),
    username text UNIQUE NOT NULL CHECK (username = lower(username)),
    password_hash text NOT NULL,
    role text NOT NULL CHECK (role IN ('platform_admin','org_admin','member')),
    enabled boolean NOT NULL DEFAULT true,
    can_decide boolean NOT NULL DEFAULT false,
    must_change_password boolean NOT NULL DEFAULT false,
    failed_attempts integer NOT NULL DEFAULT 0,
    locked_until timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_beeos_user_organization ON beeos_user(organization_id);

CREATE TABLE beeos_session (
    token_hash text PRIMARY KEY,
    user_id text NOT NULL REFERENCES beeos_user(user_id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL
);
CREATE INDEX ix_beeos_session_user ON beeos_session(user_id);
CREATE INDEX ix_beeos_session_expiry ON beeos_session(expires_at);

CREATE TABLE beeos_api_key (
    key_id text PRIMARY KEY,
    organization_id text NOT NULL REFERENCES beeos_organization(organization_id),
    name text NOT NULL,
    token_sha256 text UNIQUE NOT NULL,
    source text NOT NULL CHECK (source IN ('agent','system')),
    permissions text[] NOT NULL,
    boxes text[] NOT NULL,
    enabled boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(organization_id, name)
);
