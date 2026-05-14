-- Lumen Database Schema
-- Run this in Supabase SQL Editor to set up all tables

-- 1. super_admin
CREATE TABLE IF NOT EXISTS super_admin (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name TEXT NOT NULL,
    email TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ DEFAULT now()
);

-- 2. department
CREATE TABLE IF NOT EXISTS department (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name TEXT NOT NULL,
    created_by UUID REFERENCES super_admin(id),
    created_at TIMESTAMPTZ DEFAULT now()
);

-- 3. admin
CREATE TABLE IF NOT EXISTS admin (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    dept_id UUID NOT NULL REFERENCES department(id),
    created_by UUID REFERENCES super_admin(id),
    created_at TIMESTAMPTZ DEFAULT now()
);

-- 4. "user" (quoted because it's a reserved word)
CREATE TABLE IF NOT EXISTS "user" (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    dept_id UUID NOT NULL REFERENCES department(id),
    created_by TEXT,  -- admin or super_admin id (soft ref)
    created_at TIMESTAMPTZ DEFAULT now()
);

-- 5. brief
CREATE TABLE IF NOT EXISTS brief (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id TEXT NOT NULL,  -- user/admin/super_admin id (soft ref)
    user_role TEXT NOT NULL DEFAULT 'user',
    dept_id UUID NOT NULL REFERENCES department(id),
    client_name TEXT NOT NULL DEFAULT '',
    share_token TEXT UNIQUE NOT NULL,
    status TEXT NOT NULL DEFAULT 'DRAFT'
        CHECK (status IN ('DRAFT','SENT','NEEDS_REVISION','CONFIRMED')),
    raw_text_input TEXT,
    current_version INTEGER NOT NULL DEFAULT 1,
    project_title TEXT NOT NULL DEFAULT 'Project Brief',
    summary TEXT NOT NULL DEFAULT '',
    goals JSONB DEFAULT '[]',
    ambiguities JSONB DEFAULT '[]',
    follow_up_questions JSONB DEFAULT '[]',
    explicit_facts JSONB DEFAULT '[]',
    inferred_needs JSONB DEFAULT '[]',
    mvp_scope JSONB DEFAULT '[]',
    future_scope JSONB DEFAULT '[]',
    optional_ideas JSONB DEFAULT '[]',
    technical_details JSONB DEFAULT '{}',
    business_details JSONB DEFAULT '{}',
    design_content_notes JSONB DEFAULT '[]',
    risks JSONB DEFAULT '[]',
    recommendations JSONB DEFAULT '[]',
    estimated_complexity TEXT DEFAULT 'medium',
    suggested_timeline TEXT,
    input_type TEXT DEFAULT 'text',
    client_feedback TEXT,
    confirmed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ DEFAULT now(),
    updated_at TIMESTAMPTZ DEFAULT now()
);

-- 6. brief_version
CREATE TABLE IF NOT EXISTS brief_version (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    brief_id UUID NOT NULL REFERENCES brief(id) ON DELETE CASCADE,
    version_number INTEGER NOT NULL,
    version_data JSONB NOT NULL,
    client_feedback TEXT,
    per_section_feedback JSONB,
    created_at TIMESTAMPTZ DEFAULT now(),
    UNIQUE(brief_id, version_number)
);

-- 7. input_attachment
CREATE TABLE IF NOT EXISTS input_attachment (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    brief_id UUID NOT NULL REFERENCES brief(id) ON DELETE CASCADE,
    type TEXT NOT NULL CHECK (type IN ('AUDIO','IMAGE','DOCUMENT')),
    original_filename TEXT NOT NULL,
    file_url TEXT,
    transcription TEXT,
    ai_interpretation TEXT,
    processing_error TEXT,
    created_at TIMESTAMPTZ DEFAULT now()
);

-- 8. notifications
CREATE TABLE IF NOT EXISTS notifications (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id TEXT NOT NULL,  -- user/admin id (soft ref)
    brief_id UUID REFERENCES brief(id) ON DELETE CASCADE,
    type TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    is_read BOOLEAN DEFAULT FALSE,
    created_at TIMESTAMPTZ DEFAULT now()
);

-- 9. settings (key-value store for dynamic config)
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    created_at TIMESTAMPTZ DEFAULT now(),
    updated_at TIMESTAMPTZ DEFAULT now()
);

-- Seed default settings
INSERT INTO settings (key, value) VALUES
    ('groq', ''),
    ('gemini', ''),
    ('groq_fast_model', 'llama-3.1-8b-instant'),
    ('groq_strong_model', 'llama-3.3-70b-versatile'),
    ('gemini_model', 'gemini-1.5-flash')
ON CONFLICT (key) DO NOTHING;

-- Indexes
CREATE INDEX IF NOT EXISTS idx_brief_user ON brief(user_id);
CREATE INDEX IF NOT EXISTS idx_brief_dept ON brief(dept_id);
CREATE INDEX IF NOT EXISTS idx_brief_token ON brief(share_token);
CREATE INDEX IF NOT EXISTS idx_brief_version_brief ON brief_version(brief_id);
CREATE INDEX IF NOT EXISTS idx_attachment_brief ON input_attachment(brief_id);
CREATE INDEX IF NOT EXISTS idx_notification_user ON notifications(user_id);
