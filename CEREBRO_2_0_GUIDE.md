# ULTRON — CEREBRO 2.0: Personal Neural Intelligence Engine

## Overview
Cerebro 2.0 upgrades ULTRON's semantic memory into a persistent, multi-layer, hybrid-RAG personal intelligence system while preserving 100% of existing ULTRON features (Voice, Screen Vision, Code Studio `/code`, Modules, and Gemini/Groq/NVIDIA multi-provider fallback).

## 1. Supabase PostgreSQL + pgvector Setup
1. Create a free Supabase project at https://supabase.com.
2. Open **SQL Editor** and run `migrations/001_cerebro_2_0.sql` to create all 14 tables (`creator_profiles`, `memory_items`, `memory_versions`, `memory_embeddings`, `memory_relationships`, `conversations`, `conversation_messages`, `projects`, `goals`, `documents`, `document_chunks`, `memory_approvals`, `memory_settings`, `memory_access_logs`) with pgvector and Row Level Security.
3. Add these Secrets in Hugging Face Space **Settings → Variables and secrets** (or `.env` locally):
   - `DATABASE_URL` (Supabase Postgres connection string)
   - `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`
   - `EMBEDDING_PROVIDER` (`local-hybrid` by default for low RAM, or `gemini` / `sentence-transformers`)
   - `MEMORY_ENABLED=1`
   - `ULTRON_CLOUD_PASSWORD` (mandatory for public Spaces so unauthenticated visitors cannot access personal data)

> Without `DATABASE_URL`, Cerebro 2.0 automatically uses the local 14-table SQLite database (`memory/cerebro.db`).

## 2. REST API Endpoints (All Authenticated via `require_auth`)
- **Profile:** `GET /api/cerebro/profile`, `PATCH /api/cerebro/profile`, `POST /api/cerebro/profile/import`
- **Memories:** `POST /api/cerebro/memories`, `GET /api/cerebro/memories`, `GET /api/cerebro/memories/{id}`, `PATCH /api/cerebro/memories/{id}`, `DELETE /api/cerebro/memories/{id}`, `POST /api/cerebro/search`, `POST /api/cerebro/extract`, `POST /api/cerebro/consolidate`, `GET /api/cerebro/approvals`, `POST /api/cerebro/approve`, `POST /api/cerebro/reject`
- **Projects & Goals:** `GET/POST /api/cerebro/projects`, `GET/POST /api/cerebro/goals`
- **Knowledge Graph:** `GET /api/cerebro/graph`, `POST /api/cerebro/graph`, `DELETE /api/cerebro/graph/{id}`
- **Documents:** `POST /api/cerebro/documents/upload`, `GET /api/cerebro/documents`, `DELETE /api/cerebro/documents/{id}`, `POST /api/cerebro/documents/search`
- **System:** `GET /api/cerebro/status`, `GET /api/cerebro/statistics`, `GET/PATCH /api/cerebro/settings`, `GET /api/cerebro/export`, `POST /api/cerebro/import`, `POST /api/cerebro/reset` (`{"confirm": true}`)

## 3. Rollback Instructions
A clean git rollback tag was created before Cerebro 2.0:
```bash
git checkout pre-cerebro-2.0
```
