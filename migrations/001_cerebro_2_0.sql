-- ============================================================================
-- ULTRON — CEREBRO 2.0: PERSONAL NEURAL INTELLIGENCE ENGINE
-- Supabase PostgreSQL + pgvector Schema Migration (001_cerebro_2_0.sql)
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- 1. Creator Profiles (private, editable, timestamped)
CREATE TABLE IF NOT EXISTS creator_profiles (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL DEFAULT '',
    native_place TEXT DEFAULT '',
    education JSONB NOT NULL DEFAULT '[]'::jsonb,
    career JSONB NOT NULL DEFAULT '{}'::jsonb,
    technical_background JSONB NOT NULL DEFAULT '[]'::jsonb,
    known_projects JSONB NOT NULL DEFAULT '[]'::jsonb,
    communication_preferences JSONB NOT NULL DEFAULT '{}'::jsonb,
    interests JSONB NOT NULL DEFAULT '[]'::jsonb,
    extra_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    confirmed BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 2. Multi-Layer Memory Items
CREATE TABLE IF NOT EXISTS memory_items (
    id BIGSERIAL PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'creator',
    content TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'semantic',
    layer TEXT NOT NULL DEFAULT 'semantic',
    source_type TEXT NOT NULL DEFAULT 'conversation',
    source_reference TEXT DEFAULT '',
    importance_score REAL NOT NULL DEFAULT 0.6,
    confidence_score REAL NOT NULL DEFAULT 0.85,
    sensitivity_level TEXT NOT NULL DEFAULT 'normal',
    status TEXT NOT NULL DEFAULT 'active',
    access_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_accessed_at TIMESTAMPTZ,
    valid_from TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    valid_until TIMESTAMPTZ,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_memory_items_owner_status ON memory_items(owner_id, status, layer);
CREATE INDEX IF NOT EXISTS idx_memory_items_category ON memory_items(owner_id, category);

-- 3. Historical Memory Versions (contradiction & temporal tracking)
CREATE TABLE IF NOT EXISTS memory_versions (
    id BIGSERIAL PRIMARY KEY,
    memory_id BIGINT NOT NULL REFERENCES memory_items(id) ON DELETE CASCADE,
    owner_id TEXT NOT NULL DEFAULT 'creator',
    previous_content TEXT NOT NULL,
    new_content TEXT NOT NULL,
    change_reason TEXT DEFAULT 'update',
    confidence_score REAL NOT NULL DEFAULT 0.8,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_memory_versions_mem ON memory_versions(memory_id);

-- 4. Vector Embeddings (pgvector 384-dim for all-MiniLM-L6-v2 / compatible)
CREATE TABLE IF NOT EXISTS memory_embeddings (
    memory_id BIGINT PRIMARY KEY REFERENCES memory_items(id) ON DELETE CASCADE,
    owner_id TEXT NOT NULL DEFAULT 'creator',
    embedding vector(384),
    embedding_model TEXT NOT NULL DEFAULT 'cerebro-hybrid-384',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 5. Personal Knowledge Graph Relationships
CREATE TABLE IF NOT EXISTS memory_relationships (
    id BIGSERIAL PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'creator',
    source_entity TEXT NOT NULL,
    relation TEXT NOT NULL,
    target_entity TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    confidence_score REAL NOT NULL DEFAULT 0.9,
    source_memory_id BIGINT REFERENCES memory_items(id) ON DELETE SET NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_memory_rel_owner ON memory_relationships(owner_id, category);

-- 6. Conversations & Messages
CREATE TABLE IF NOT EXISTS conversations (
    session_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'creator',
    title TEXT DEFAULT 'Untitled Session',
    private_mode BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS conversation_messages (
    id BIGSERIAL PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES conversations(session_id) ON DELETE CASCADE,
    owner_id TEXT NOT NULL DEFAULT 'creator',
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    hud_mode TEXT NOT NULL DEFAULT 'CORE',
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_conv_messages_session ON conversation_messages(session_id, id DESC);

-- 7. Projects & Goals
CREATE TABLE IF NOT EXISTS projects (
    id BIGSERIAL PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'creator',
    name TEXT NOT NULL,
    description TEXT DEFAULT '',
    technologies JSONB NOT NULL DEFAULT '[]'::jsonb,
    status TEXT NOT NULL DEFAULT 'active',
    progress INTEGER NOT NULL DEFAULT 0,
    pending_tasks JSONB NOT NULL DEFAULT '[]'::jsonb,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS goals (
    id BIGSERIAL PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'creator',
    title TEXT NOT NULL,
    horizon TEXT NOT NULL DEFAULT 'long_term',
    target_date TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    progress INTEGER NOT NULL DEFAULT 0,
    milestones JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 8. Personal Document Intelligence
CREATE TABLE IF NOT EXISTS documents (
    id BIGSERIAL PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'creator',
    filename TEXT NOT NULL,
    file_type TEXT NOT NULL,
    char_count INTEGER NOT NULL DEFAULT 0,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS document_chunks (
    id BIGSERIAL PRIMARY KEY,
    document_id BIGINT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    owner_id TEXT NOT NULL DEFAULT 'creator',
    chunk_index INTEGER NOT NULL,
    content TEXT NOT NULL,
    embedding vector(384),
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_doc_chunks_doc ON document_chunks(document_id);

-- 9. Assisted Memory Approvals
CREATE TABLE IF NOT EXISTS memory_approvals (
    id BIGSERIAL PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'creator',
    content TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'semantic',
    layer TEXT NOT NULL DEFAULT 'semantic',
    source_type TEXT NOT NULL DEFAULT 'extraction',
    source_reference TEXT DEFAULT '',
    confidence_score REAL NOT NULL DEFAULT 0.8,
    importance_score REAL NOT NULL DEFAULT 0.6,
    sensitivity_level TEXT NOT NULL DEFAULT 'normal',
    suggested_operation TEXT NOT NULL DEFAULT 'create',
    target_memory_id BIGINT REFERENCES memory_items(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    resolved_at TIMESTAMPTZ
);

-- 10. Memory Settings & Access Audit Logs
CREATE TABLE IF NOT EXISTS memory_settings (
    owner_id TEXT PRIMARY KEY,
    learning_mode TEXT NOT NULL DEFAULT 'assisted',
    retrieval_limit INTEGER NOT NULL DEFAULT 6,
    similarity_threshold REAL NOT NULL DEFAULT 0.12,
    context_token_budget INTEGER NOT NULL DEFAULT 1400,
    allow_sensitive_in_ai BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS memory_access_logs (
    id BIGSERIAL PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'creator',
    action TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id TEXT DEFAULT '',
    detail TEXT DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Row Level Security (Supabase Owner Isolation)
ALTER TABLE creator_profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_embeddings ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_relationships ENABLE ROW LEVEL SECURITY;
ALTER TABLE conversations ENABLE ROW LEVEL SECURITY;
ALTER TABLE conversation_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE projects ENABLE ROW LEVEL SECURITY;
ALTER TABLE goals ENABLE ROW LEVEL SECURITY;
ALTER TABLE documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE document_chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_approvals ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_access_logs ENABLE ROW LEVEL SECURITY;
