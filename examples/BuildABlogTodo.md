# Build a Blog — Development Plan

## Overview

Build a minimal blog engine end-to-end: data layer, backend API, frontend UI, and integration tests. This plan is a **documentary sample** for the Dark Tower Cast showcase — it demonstrates the plan-file shape Cast consumes, including the `**Depends on:**` annotations that drive wave-based parallel execution.

## DAG at a Glance

```
  Phase 1: Foundation       (no dependencies)
       │
       ├─────────────┐
       ▼             ▼
  Phase 2: API    Phase 3: Frontend     ← run in parallel (Wave 2)
       │             │
       └─────┬───────┘
             ▼
  Phase 4: Integration & Deploy
```

Execution waves computed by the driver:

```
Wave 1: [Phase 1]
Wave 2: [Phase 2, Phase 3]   ← spawned concurrently in worktrees
Wave 3: [Phase 4]
```

---

## Phase 1: Foundation

**Depends on:** none

Establish the project scaffold, database schema, and shared configuration. Every downstream phase depends on these artifacts existing.

- [ ] 1.1 Scaffold the project structure — create `src/`, `src/api/`, `src/web/`, `src/db/`, `tests/`, and `config/` directories. Add a top-level `package.json` declaring workspace roots for `api` and `web`. Include baseline dev dependencies (prettier, eslint, vitest) at the root.

- [ ] 1.2 Define the database schema in `src/db/schema.sql`. Three tables: `posts` (id, title, slug, body, author_id, published_at, created_at), `authors` (id, name, email, bio), and `tags` (id, post_id, name). Include foreign keys and appropriate indexes on `slug`, `author_id`, and `published_at`.

- [ ] 1.3 Add shared config loader at `src/config/index.ts`. Reads `.env`, validates required keys (`DATABASE_URL`, `PORT`, `JWT_SECRET`), and exports a typed `Config` object. Throw a clear error if any key is missing. Add a `.env.example` at the repo root documenting each variable.

---

## Phase 2: Backend API

**Depends on:** Phase 1

Implement the REST API. Depends on the schema and config from Phase 1 but is otherwise independent of the frontend — runs concurrently with Phase 3 in Wave 2.

- [ ] 2.1 Implement the posts CRUD endpoints at `src/api/routes/posts.ts`: `GET /posts` (list, paginated), `GET /posts/:slug` (detail), `POST /posts` (create, auth required), `PATCH /posts/:id` (update, auth + ownership), `DELETE /posts/:id` (delete, auth + ownership). Use Zod for request validation. Return structured JSON error responses.

- [ ] 2.2 Implement JWT authentication at `src/api/routes/auth.ts`. Endpoints: `POST /auth/register` (email + password), `POST /auth/login` (returns JWT), `GET /auth/me` (returns current user). Hash passwords with argon2. Tokens signed with `JWT_SECRET` from config, 7-day expiry.

- [ ] 2.3 Implement full-text search at `GET /posts/search?q=...`. Use Postgres `tsvector`/`tsquery` on `title` and `body`. Return ranked results with snippet highlighting. Add a GIN index on the search vector column. Include test coverage for multi-word queries, stemming behavior, and empty-result responses.

---

## Phase 3: Frontend UI

**Depends on:** Phase 1

Build the reader-facing and admin UI. Depends on the config from Phase 1; does **not** depend on Phase 2 — UI components are built against a typed API client stub, then wired to real endpoints after both phases land.

- [ ] 3.1 Implement the post list view at `src/web/pages/index.tsx`. Server-side rendered list of published posts (most recent first), with title, author name, excerpt, and publish date. Include pagination controls. Mobile-responsive grid.

- [ ] 3.2 Implement the post detail view at `src/web/pages/posts/[slug].tsx`. Fetches by slug, renders markdown body with a syntax-highlighted code block component, shows author bio sidebar, and includes social share links. Handle 404 cleanly.

- [ ] 3.3 Implement the admin dashboard at `src/web/pages/admin/index.tsx`. Protected route (redirects to `/login` if no JWT). Table of all posts (published + drafts) with inline edit/delete. "New Post" modal with title, slug, body (markdown editor), and publish toggle.

---

## Phase 4: Integration & Deploy

**Depends on:** Phase 2, Phase 3

Wire the UI to the live API, add end-to-end tests, and prepare deployment config. Can only run after both Phase 2 and Phase 3 land — the final wave.

- [ ] 4.1 Add end-to-end tests at `tests/e2e/` using Playwright. Minimum coverage: registration → login → create post → view post as reader → edit post → delete post. Tests run against a throwaway Postgres instance spun up in CI.

- [ ] 4.2 Add deploy configuration. Create a `Dockerfile` (multi-stage: build frontend, build backend, produce single runtime image), a `docker-compose.yml` for local dev (app + postgres), and a `.github/workflows/deploy.yml` that runs tests, builds the image, and pushes to a registry on merge to `main`.
