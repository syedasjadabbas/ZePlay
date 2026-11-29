<div align="center">

# ZePlay

**Adaptive video streaming platform with background FFmpeg transcoding, a 100k-title catalogue and a load-tested FastAPI backend.**

![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/React-18-61DAFB?logo=react&logoColor=black)
![TypeScript](https://img.shields.io/badge/TypeScript-5-3178C6?logo=typescript&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-15-4169E1?logo=postgresql&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white)
![FFmpeg](https://img.shields.io/badge/FFmpeg-HLS-007808?logo=ffmpeg&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-compose-2496ED?logo=docker&logoColor=white)
![Tests](https://img.shields.io/badge/tests-96%20passing-brightgreen)

[Features](#features) · [Architecture](#architecture) · [Video pipeline](#video-pipeline) · [Performance](#performance) · [Getting started](#getting-started) · [Docs](#documentation)

<img src="docs/images/zeplay-screens.jpg" width="100%" alt="ZePlay screens: home, sign-in, profile picker, watch history, title details, studio workspace and user management">

</div>

---

## Overview

ZePlay covers the whole path from an uploaded video to adaptive playback in the browser. Admins upload a file; a worker transcodes it with FFmpeg into 480p, 720p and 1080p HLS renditions; viewers browse a large catalogue and stream with automatic quality switching. Video work runs outside the API, the catalogue uses keyset pagination and Redis caching, and every endpoint sits behind JWT auth, subscription checks and rate limits.

## Features

| | |
| :-- | :-- |
| 🎬 **Adaptive streaming** | HLS with 480p / 720p / 1080p renditions, hls.js player with auto and manual quality, resume and continue-watching |
| ⚙️ **Background transcoding** | Redis job queue and a separate FFmpeg worker with locks, retries and progress tracking; failed transcodes are reported, never faked |
| 📚 **Catalogue at scale** | 100,017-title benchmark catalogue, keyset (cursor) pagination, trigram and composite indexes, Redis caching |
| 👤 **Accounts & profiles** | Email OTP verification and reset, verified Google sign-in, up to 4 profiles per account, hashed profile PINs, kids profiles |
| 💳 **Subscriptions** | Free / Premium plans, simulated checkout, entitlement enforced on every media request |
| 🛠️ **Studio** | Admin console for uploads, catalogue editing, posters, users, analytics, audit logs and payments |
| ⭐ **Engagement** | Watchlist, ratings, watch history, personalised and "because you watched" recommendations |

## Architecture

```mermaid
flowchart LR
    subgraph Client["Browser"]
        UI["React + TypeScript SPA<br/>Vite · Tailwind · React Query"]
        Player["hls.js player<br/>adaptive bitrate"]
    end

    subgraph API["FastAPI service"]
        Auth["Auth & profiles<br/>JWT · Google · OTP · PINs"]
        Catalog["Catalogue & search<br/>keyset pagination"]
        Media["Media routes<br/>playlists & segments"]
    end

    subgraph State["Data & storage"]
        PG[("PostgreSQL<br/>Alembic migrations")]
        Redis[("Redis<br/>cache · job queue · rate limits")]
        Store[("Video storage<br/>local disk or S3 + CDN")]
    end

    Worker["Transcoding worker<br/>FFmpeg 480p / 720p / 1080p"]

    UI -->|"REST + bearer token"| Auth
    UI --> Catalog
    Player -->|"HLS + playback token"| Media
    Auth --> PG
    Catalog --> PG
    Catalog -->|"cache"| Redis
    Media --> Store
    API -->|"enqueue job"| Redis
    Redis -->|"dequeue job"| Worker
    Worker -->|"segments + playlists"| Store
    Worker -->|"status & progress"| PG
```

| Layer | Technology | Role |
| :-- | :-- | :-- |
| Frontend | React 18, TypeScript, Vite, Tailwind CSS, React Query, hls.js | Browsing, profiles, studio console, adaptive player |
| API | FastAPI (async), SQLAlchemy 2, Pydantic 2 | REST endpoints, auth, entitlement, media delivery |
| Database | PostgreSQL 15, Alembic | Users, catalogue, history, subscriptions; schema owned by migrations |
| Cache & queue | Redis 7 (in-memory fallback) | Catalogue cache, transcoding job queue, rate-limit counters |
| Media | FFmpeg, HLS (MPEG-TS) | Multi-rendition transcoding, master and variant playlists |
| Storage | Local disk or S3-compatible + CDN | Source files, segments, posters |
| Load testing | k6, Locust | Throughput and latency under concurrent load |

## Video pipeline

```mermaid
sequenceDiagram
    autonumber
    actor Admin
    participant API as FastAPI
    participant Q as Redis queue
    participant W as Worker (FFmpeg)
    participant S as Storage / CDN
    actor Viewer as Viewer (hls.js)

    Admin->>API: POST /api/videos/admin/upload
    API->>S: save source file
    API-->>Admin: 201 Created (processing)
    alt a worker is running
        API->>Q: enqueue transcode job
        Q->>W: dequeue job
        W->>S: 480p / 720p / 1080p segments + master.m3u8
    else no worker running
        API->>S: transcode in the API process after responding
    end
    Note over W,S: if FFmpeg fails, the video is marked failed with the reason

    Viewer->>API: POST /api/videos/{id}/playback-token
    API-->>Viewer: short-lived token valid for this video only
    Viewer->>API: GET /api/videos/{id}/hls/master.m3u8?token=...
    API-->>Viewer: master playlist (variant URLs carry the token)
    Viewer->>API: GET 720p/segment_000.ts ...
    Note over Viewer: switches between 480p, 720p and 1080p as bandwidth changes
```

When videos live on S3 with a CDN, the media routes check access and then redirect to the CDN, so video bytes never pass through the API.

## Security

| Area | How it works |
| :-- | :-- |
| Sessions | JWT access tokens in the `Authorization` header; the server refuses to start with a short or publicly known signing key |
| Media URLs | Playlists and segments use a short-lived token scoped to one video, never the account token |
| Google sign-in | ID tokens are verified against Google's signing keys, audience, issuer, expiry and `email_verified` |
| Brute force | Redis-backed rate limits on login, sign-up, OTP, password reset, resend, Google sign-in and profile PINs |
| OTP codes | 6-digit codes are bound to the email address they were sent to |
| Paywall | Premium is granted only by checkout and enforced from the subscription record on every media request |
| Files | HLS paths are resolved inside the video's folder; traversal and unexpected file types return 404 |
| Data at rest | Passwords and profile PINs are hashed with bcrypt |
| Browsers | CORS allows only configured origins plus local/LAN development origins |

## Performance

Measured locally with k6 against the cached catalogue workload, 500 virtual users, 0.00% errors in every run. These are local measurements, not hosted production capacity.

```mermaid
xychart-beta
    title "Throughput at 500 virtual users (req/s)"
    x-axis ["Baseline", "+ Redis cache", "+ GZip", "1 worker tuned", "4 workers"]
    y-axis "Requests per second" 0 --> 700
    bar [84.2, 233.0, 298.2, 359.5, 650.2]
```

| Stage | Req/s | Median | P95 | Errors |
| :-- | --: | --: | --: | --: |
| Baseline | 84.2 | 4,162 ms | 8,281 ms | 0.00% |
| + Redis cache | 233.0 | 357 ms | 6,680 ms | 0.00% |
| + GZip | 298.2 | 300 ms | 6,256 ms | 0.00% |
| 1 worker, tuned | 359.5 | 410 ms | 5,863 ms | 0.00% |
| **4 workers** | **650.2** | **527 ms** | **1,684 ms** | **0.00%** |

**Deep pagination over 100,017 titles**

| Query | Execution time |
| :-- | --: |
| `LIMIT 40 OFFSET 50000` | ~295 ms |
| Keyset cursor `WHERE id > :cursor LIMIT 40` | 0.27 ms |

## Getting started

### Prerequisites

- Docker and Docker Compose, **or** Python 3.11+, Node.js 18+, PostgreSQL 15 and Redis 7
- FFmpeg on your `PATH` for manual setups (the Docker image installs it)

### Option A: Docker Compose

```bash
cp backend/.env.example backend/.env
# Set JWT_SECRET_KEY in backend/.env (the server will not start without a strong key):
python -c "import secrets; print(secrets.token_hex(32))"

docker compose up -d --build                    # PostgreSQL, Redis, API, worker, frontend
docker compose exec backend python -m app.seed  # optional: demo catalogue + admin account
```

The seed prints the generated admin password unless you set `SEED_ADMIN_PASSWORD`.

| Service | URL |
| :-- | :-- |
| Web app | http://localhost:5173 |
| API docs (Swagger) | http://localhost:8000/api/docs |
| Health check | http://localhost:8000/api/health |

### Option B: Run locally

**Backend**

```bash
cd backend
python -m venv venv
source venv/bin/activate          # Windows: .\venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env              # then set JWT_SECRET_KEY and DATABASE_URL
alembic upgrade head
uvicorn app.main:app --reload --port 8000
```

**Transcoding worker** (optional, second terminal). Without a running worker, the API transcodes uploads itself after responding.

```bash
cd backend
python -m app.worker
```

**Frontend**

```bash
cd frontend
npm install
cp .env.example .env.local        # VITE_API_URL=http://localhost:8000/api
npm run dev
```

### Key configuration

| Variable | Purpose |
| :-- | :-- |
| `DATABASE_URL` | PostgreSQL (`postgresql+asyncpg://…`) or SQLite for quick local runs |
| `JWT_SECRET_KEY` | **Required.** At least 32 random characters |
| `REDIS_URL` / `REDIS_ENABLED` | Cache, job queue and rate limits (falls back to memory if Redis is down) |
| `GOOGLE_CLIENT_ID` | Enables Google sign-in; must match the frontend's `VITE_GOOGLE_CLIENT_ID` |
| `STORAGE_BACKEND`, `S3_*`, `CDN_BASE_URL` | Local disk or S3-compatible storage with CDN delivery |
| `FRONTEND_URL`, `CORS_ORIGINS` | Browser origins allowed to call the API |
| `HLS_PLACEHOLDER_FALLBACK` | Dev only: placeholder stream when FFmpeg is unavailable |

The full list is in [ENVIRONMENT_VARIABLES.md](ENVIRONMENT_VARIABLES.md).

## Testing

```bash
cd backend
pytest
```

96 tests cover auth and OTP flows, Google token verification, profiles and PINs, catalogue and search, subscriptions and checkout, entitlement, HLS processing and delivery, the job queue, caching and the security regressions. They run against in-memory SQLite and a temporary storage folder, so no PostgreSQL, Redis or FFmpeg is required.

## API

Interactive docs are served at `/api/docs`. Route groups:

| Prefix | Covers |
| :-- | :-- |
| `/api/auth` | Register, login, OTP verification, password reset, Google sign-in |
| `/api/profiles` | Profiles and PIN verification |
| `/api/catalog` | Movies, genres, search and suggestions |
| `/api/videos` | Uploads, processing, playback tokens, HLS and MP4 delivery |
| `/api/watch-history`, `/api/watchlist`, `/api/ratings` | Viewer activity |
| `/api/recommendations` | Personalised and similar-title recommendations |
| `/api/subscription`, `/api/payment` | Plans, checkout, cancellation |
| `/api/admin` | Users, roles, analytics, audit logs, catalogue management |

## Project structure

```
ZePlay/
├── backend/
│   ├── app/
│   │   ├── api/endpoints/     # REST routers (auth, catalog, videos, admin, …)
│   │   ├── core/              # security, Google token verification, rate limiting
│   │   ├── models/            # SQLAlchemy models
│   │   ├── schemas/           # Pydantic request/response models
│   │   ├── services/          # transcoding, storage, cache, queue, subscriptions, …
│   │   └── worker.py          # Redis-driven FFmpeg transcoding worker
│   ├── alembic/               # database migrations
│   ├── scripts/
│   │   ├── ops/               # import_video, seed_catalog, repair_hls_playlists, …
│   │   ├── benchmarks/        # Locust and Python load/concurrency benchmarks
│   │   └── validation/        # end-to-end streaming and production checks
│   ├── static/                # catalogue posters and backdrops
│   ├── tests/                 # pytest suite (96 tests)
│   └── Dockerfile             # API/worker image (includes FFmpeg)
├── frontend/
│   └── src/                   # pages, components, player, API client
├── docs/                      # full documentation, architecture, design system
└── docker-compose.yml         # PostgreSQL, Redis, API, worker, frontend
```

## Documentation

| Document | Contents |
| :-- | :-- |
| [docs/FULL_README.md](docs/FULL_README.md) | Full technical write-up, benchmarks and milestone history |
| [docs/architecture.md](docs/architecture.md) | Architecture notes |
| [DEPLOYMENT.md](DEPLOYMENT.md) | Deployment guide |
| [ENVIRONMENT_VARIABLES.md](ENVIRONMENT_VARIABLES.md) | Every configuration variable |
| [PRODUCTION_CHECKLIST.md](PRODUCTION_CHECKLIST.md) | Pre-launch checklist |
