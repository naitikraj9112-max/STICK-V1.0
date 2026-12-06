<p align="center">
  <img src="docs/images/stick-logo.svg" alt="Stick logo" width="72" height="72" />
</p>

<h1 align="center">Stick</h1>

<p align="center">
  <strong>Speak to build your presentation.</strong><br />
  Live decks, AI-generated visuals, multilingual voice support, and editable PowerPoint — created in real time as you speak.
</p>

<p align="center">
  <a href="#description">Description</a> ·
  <a href="#features">Features</a> ·
  <a href="#how-it-works">Architecture</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#configuration">Configuration</a> ·
  <a href="#api">API</a> ·
  <a href="#verification">Verification</a>
</p>

---

## Description

> **Stick is a live presentation engine that builds structured slide decks while you speak.**  
> No templates to fill in, no timeline to edit first — just talk (or type), and Stick turns your ideas into a visual presentation in real time.

When `SARVAM_API_KEY` is configured, Stick streams microphone audio over a local WebSocket bridge (`backend/communication/sarvam_realtime.py`, or HTTPS REST `/speech/transcribe` in single-port cloud deployments) to **Sarvam Saaras v4**, displaying live partial transcripts and dispatching each completed utterance (with automatic language detection across English, Hindi, and 20+ Indian languages) to the AI pipeline. Without Sarvam, Stick falls back to browser `SpeechRecognition`, and a text box is always available for manual input.

A **multi-provider AI Director** (`backend/semantic_detector.py`, `backend/planner.py`, `backend/critic.py`) powered by **OpenAI** (or OpenAI-compatible **DeepSeek**) evaluates incoming speech, selects the right layout (`hero`, `cards`, `pipeline`, `metric`, `quote`), keeps slides in the speaker's language, generates live visuals (**Pollinations**, **Cloudflare Workers AI**, or **Google Gemini**), renders optional MP4 videos via **Hugging Face ZeroGPU** / FFmpeg, and exports an editable `.pptx` deck incrementally via **PPT Master**.

<p align="center">
  <img src="docs/images/live-session-ui.png" alt="Stick live session — on-the-fly presentations with AI Director panel" width="920" />
</p>

<p align="center"><em>Live session UI: welcome cover, real-time 16:9 stage preview, and Stick AI Director.</em></p>

---

## Features

| Feature | Details |
|---|---|
| **Realtime voice authoring** | Streams 16 kHz PCM audio to **Sarvam Saaras v4** (`sarvam-realtime`) with REST clip (`/speech/transcribe`) and browser `SpeechRecognition` fallbacks, plus a manual text-input box. |
| **Multilingual & Indian languages** | Sarvam auto-detects spoken languages (including **Hindi `hi-IN`**, English `en-IN`, and other Indian languages); planner and critic preserve the speaker's language across slide copy and `.pptx` export. |
| **AI Director pipeline** | **OpenAI** (`OPENAI_API_KEY`, or OpenAI-compatible `DEEPSEEK_API_KEY`) semantic gate, memory retrieval, structured `stage_scene` planner, and critic validation choose between `hero`, `cards`, `pipeline`, `metric`, and `quote` layouts. |
| **Live AI slide imagery** | Non-blocking visual generation per scene using **Pollinations** (`POLLINATIONS_API_KEY`), **Cloudflare Workers AI** (`CF_WORKER_URL`), or **Google Gemini** (`GEMINI_API_KEY`). |
| **Incremental PPTX export** | Converts validated SVG slides into native editable PowerPoint decks via **PPT Master** in isolated per-session workspaces, with instant export-ready popups and Web Audio cues. |
| **Optional MP4 video export** | Scene narration (**Gemini** / **Sarvam**), TTS (**Sarvam Bulbul**, **Gemini TTS**, or **Edge TTS**), and **Hugging Face ZeroGPU** or local FFmpeg video composition. |
| **Session & memory isolation** | Each browser session gets its own orchestrator, state, workspace, and artifact directory; optional **Neon PostgreSQL** persists preferences and presentation memories. |

---

## Generated slides

Stick chooses layout and visual strategy per slide type:

<p align="center">
  <img src="docs/images/slide-hero.svg" alt="Hero slide — SpaceX introduction" width="420" />
  &nbsp;&nbsp;
  <img src="docs/images/slide-architecture.svg" alt="Architecture slide — stacked system diagram" width="420" />
</p>

<p align="center">
  <img src="docs/images/slide-metrics.svg" alt="Metrics slide — results dashboard" width="640" />
</p>

<p align="center"><em>Exported SVG slides from PPT Master — hero, architecture, and metrics layouts.</em></p>

---

## How it works

```mermaid
flowchart LR
  Mic["Microphone / Typed Input"] --> STT["Sarvam Saaras v4 WS / Browser STT"]
  STT --> Server["Stick HTTP Server"]
  Server --> Detector["DeepSeek Semantic Detector"]
  Detector --> Planner["Planner & Critic"]
  Planner --> State["State Manager"]
  State --> UI["Live 16:9 Browser Stage"]
  State --> PPTX["PPT Master → presentation.pptx"]
  State --> Media["Images / TTS / FFmpeg → presentation.mp4"]
```

**End-to-end path**

```text
Microphone audio → Sarvam Saaras v4 WS bridge (or REST / browser fallback) → /transcript
  → Orchestrator → Semantic Detector (DeepSeek) → Memory Retrieval → Planner → Critic
  → State Manager → Presentation State
      ├─→ Presentation Generator → PPT Master → artifacts/<session_id>/presentation.pptx
      └─→ Live Imagery & Multimedia Manager → Pollinations / Cloudflare / Gemini + TTS → presentation.mp4
```

Core separation of concerns (detailed in [docs/architecture.md](docs/architecture.md)):

- **Session** (`session.py`, `session_manager.py`) — lifecycle (`created → connected → active → disconnected → completed`)
- **Presentation state** (`state_manager.py`) — active/completed scenes, theme, metadata (per session)
- **Memory** (`memory/`) — durable PostgreSQL records scoped by user / presentation / session
- **Artifacts** (`presentation_generator/`, `multimedia/`) — isolated filesystem `.pptx`, images, audio, and `.mp4` under `PRESENTATION_ARTIFACT_DIR/<session_id>/`

---

## Quick start

### Prerequisites & Recommended Provider Priority

1. **Python 3.10+**
2. **Priority 1 — [OpenAI API key](https://platform.openai.com/api-keys)** *(or OpenAI-compatible [DeepSeek API key](https://platform.deepseek.com/))* — required for the AI Director
3. **Priority 2 — [Google Gemini API key](https://aistudio.google.com/apikey)** *(optional, free tier available)* — video narration, TTS, and fallback slide imagery
4. **Priority 3 — Free Slide Imagery**: **[Pollinations API key](https://enter.pollinations.ai)** and/or **[Cloudflare Workers AI](https://dash.cloudflare.com/)** (`CF_WORKER_URL`)
5. **Priority 4 — Free Cloud Video**: **[Hugging Face token](https://huggingface.co/settings/tokens)** (`HF_TOKEN`, ZeroGPU Space)
6. Optional: **[Sarvam AI API key](https://www.sarvam.ai/)** for Saaras v4 realtime STT and Bulbul TTS
7. Optional: **PPT Master** checkout (`PPT_MASTER_ROOT`) for PowerPoint export, **Neon PostgreSQL** (`DATABASE_URL`), and **FFmpeg** (`FFMPEG_PATH`)

### 1. Configure environment

Copy `.env.example` to `.env` in `STICK/` and fill in your keys:

```bash
cp .env.example .env
```

Minimum required configuration (Priority 1 — OpenAI, or swap in `DEEPSEEK_API_KEY`):

```env
OPENAI_API_KEY=your_openai_api_key_here
OPENAI_MODEL=gpt-4o-mini
OPENAI_BASE_URL=https://api.openai.com/v1
```

Recommended free & multimedia additions (Priorities 2–4):

```env
GEMINI_API_KEY=your_gemini_api_key_here
POLLINATIONS_API_KEY=sk_your_pollinations_key_here
CF_WORKER_URL=https://your-worker.your-subdomain.workers.dev
HF_TOKEN=hf_your_token_here
PPT_MASTER_ROOT=/absolute/path/to/ppt-master
PRESENTATION_PORT=8001
```

> `OPENAI_API_KEY`, `DEEPSEEK_API_KEY`, `GEMINI_API_KEY`, `POLLINATIONS_API_KEY`, `HF_TOKEN`, `SARVAM_API_KEY`, and `DATABASE_URL` stay server-side in `.env` and are never exposed to the browser.

### Free Keys Setup: Pollinations & Cloudflare Workers AI

#### A. Getting a Free Pollinations API Key

1. Open **[enter.pollinations.ai](https://enter.pollinations.ai)** and sign in / create a free account (no credit card required).
2. Go to your dashboard's **API Keys** section and generate a new secret API key (usually prefixed with `sk_`).
3. Claim any starter/quest balance available on your account dashboard.
4. Add the key to `.env`:
   ```env
   POLLINATIONS_API_KEY=sk_your_pollinations_key_here
   ```
5. Stick automatically sends authenticated slide image requests to `https://gen.pollinations.ai/image/...` whenever `POLLINATIONS_API_KEY` is configured.

#### B. Setting Up Free Cloudflare Workers AI Image Generation (`10,000 Neurons/Day`)

1. Sign up for a free account at **[dash.cloudflare.com](https://dash.cloudflare.com/)**.
2. In the Cloudflare Dashboard sidebar, go to **Compute (Workers & Pages)** → **Create** → **Create Worker**, name it (for example `stick-image-worker`), and click **Deploy**.
3. Click **Edit code** and paste the following Worker script, which matches Stick's `POST /generate` contract and returns raw image bytes:
   ```javascript
   export default {
     async fetch(request, env) {
       const url = new URL(request.url);
       if (request.method !== "POST" || (url.pathname !== "/generate" && url.pathname !== "/")) {
         return new Response("Send POST JSON { prompt } to /generate", { status: 405 });
       }
       const { prompt } = await request.json().catch(() => ({}));
       if (!prompt) {
         return Response.json({ error: "Missing 'prompt'" }, { status: 400 });
       }
       const result = await env.AI.run("@cf/black-forest-labs/flux-1-schnell", { prompt, steps: 4 });
       const bin = atob(result.image);
       const bytes = Uint8Array.from(bin, (c) => c.charCodeAt(0));
       const contentType = bytes[0] === 0x89 && bytes[1] === 0x50 ? "image/png" : "image/jpeg";
       return new Response(bytes, { headers: { "Content-Type": contentType } });
     },
   };
   ```
4. Click **Deploy** to save the Worker code.
5. Open the Worker's **Settings** → **Bindings** → **Add binding** → select **Workers AI**, set the variable name to **`AI`**, and redeploy.
6. Copy your Worker URL (e.g., `https://stick-image-worker.your-subdomain.workers.dev`) into `.env`:
   ```env
   CF_WORKER_URL=https://stick-image-worker.your-subdomain.workers.dev
   ```
   *(Optional: If you deploy with Wrangler CLI instead of the dashboard, create a Workers API token under **My Profile → API Tokens → Create Token** using the **Edit Cloudflare Workers** template.)*

#### C. Other Free-Tier Keys

- **Google Gemini (Priority 2)**: Create a free-tier API key at **[aistudio.google.com/apikey](https://aistudio.google.com/apikey)** and set `GEMINI_API_KEY`.
- **Hugging Face ZeroGPU (Priority 4)**: Create a free read token at **[huggingface.co/settings/tokens](https://huggingface.co/settings/tokens)** and set `HF_TOKEN` for free cloud MP4 rendering (defaults to `Lightricks/ltx-video-distilled`, or set `HF_VIDEO_SPACE`).

### 2. Install dependencies and run

```bash
python -m venv venv
# Windows: venv\Scripts\activate
# macOS/Linux: source venv/bin/activate
pip install -r requirements.txt
python ingestion.py
```

### 3. Open the app

Visit **http://127.0.0.1:8001** in Chrome or Edge, click **Start live presentation**, and start speaking (in English, Hindi, or other Sarvam-supported languages). You can also type an idea directly into the text box below the microphone button.

Optional CLI speech-to-presentation mode (connects to the running server):

```bash
python speech_to_presentation.py --demo
# or interactive chunk mode:
python speech_to_presentation.py
```

---

## Configuration

### 1. Core & LLM (Priority 1 — OpenAI or DeepSeek)

| Variable | Default | Description |
| --- | --- | --- |
| `OPENAI_API_KEY` | — | **Priority 1.** OpenAI API key for semantic detection, scene planning, and critic evaluation. |
| `OPENAI_MODEL` | `gpt-4o-mini` | OpenAI model ID (used when `OPENAI_API_KEY` is set) |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | OpenAI-compatible API base URL |
| `DEEPSEEK_API_KEY` | — | OpenAI-compatible DeepSeek fallback key (used automatically when `OPENAI_API_KEY` is empty) |
| `DEEPSEEK_MODEL` | `deepseek-chat` | DeepSeek chat model ID |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | DeepSeek-compatible API base URL |
| `PRESENTATION_PORT` | `8001` | Local HTTP server port |
| `PRESENTATION_LANGUAGE` | `en` | Default deck language (`en`, `hi`, `fr`, `es`, `de`, `ja`, `zh`) |
| `DATABASE_URL` | — | Optional Neon PostgreSQL connection string for persistent memory |
| `MIN_NEW_SCENE_SECONDS` | `15` | Dwell guard before starting a new slide on the same topic/kind |

### 2. Gemini, Free Visuals, Hugging Face & PPT Master (Priorities 2–4)

| Variable | Default | Description |
| --- | --- | --- |
| `GEMINI_API_KEY` | — | **Priority 2.** Video narration, Gemini TTS, and fallback slide imagery |
| `POLLINATIONS_API_KEY` | — | **Priority 3 (Free).** Primary AI slide image provider (`enter.pollinations.ai`) |
| `CF_WORKER_URL` | — | **Priority 3 (Free).** Secondary Cloudflare Workers AI image endpoint (`/generate`) |
| `HF_TOKEN` | — | **Priority 4 (Free).** Hugging Face ZeroGPU token for cloud MP4 video rendering |
| `HF_VIDEO_SPACE` | `Lightricks/ltx-video-distilled` | Optional custom Hugging Face Gradio Space ID |
| `PPT_MASTER_ROOT` | — | Path to PPT Master checkout for SVG validation & `.pptx` export |
| `PRESENTATION_ARTIFACT_DIR` | `artifacts` | Directory for per-session `.pptx`, images, and `.mp4` outputs |
| `VIDEO_ENABLED` | `false` | Enables local FFmpeg `/presentation/video/generate` MP4 compilation |
| `FFMPEG_PATH` | `ffmpeg` | Path to FFmpeg binary |

### 3. Speech (Sarvam Saaras STT & Bulbul TTS)

| Variable | Default | Description |
| --- | --- | --- |
| `SARVAM_API_KEY` | — | Enables Sarvam realtime WebSocket STT, REST `/speech/transcribe`, and Bulbul TTS |
| `SARVAM_STT_MODEL` | `saaras:v4` | Sarvam speech-to-text model |
| `SARVAM_STT_WS_PORT` | `8765` | Local WebSocket bridge port for browser PCM audio streaming |
| `SARVAM_TTS_MODEL` | `bulbul:v4-flash` | Sarvam TTS model (`bulbul:v4-flash` or `bulbul:v3`) |
| `SARVAM_TTS_SPEAKER` | — | Optional speaker override for Bulbul TTS |

### Authentication & Google OAuth

| Variable | Default | Description |
| --- | --- | --- |
| `GOOGLE_CLIENT_ID` | — | Google OAuth 2.0 Web Client ID (enables **Continue with Google** on `/login`) |
| `GOOGLE_CLIENT_SECRET` | — | Google OAuth 2.0 Client Secret (kept server-side only) |
| `GOOGLE_REDIRECT_URI` | `http://127.0.0.1:8001/auth/google/callback` | Registered OAuth callback URL |
| `AUTH_SESSION_SECRET` | — | Secret key used to sign CSRF state and guest cookies |
| `AUTH_REQUIRED` | `false` | Set `true` to require Google Sign-In on all API endpoints and disable guest access |
| `AUTH_SESSION_TTL_DAYS` | `14` | Lifetime of persistent login sessions (stored in Neon `auth_sessions`) |

---

## API

| Endpoint | Purpose |
| --- | --- |
| `GET /` | Serves the browser UI (`frontend/index.html`) or redirects new visitors to `/login` |
| `GET /login` | Serves the sign-in page (`frontend/login.html`) with Google OAuth, Email/Password & Guest option |
| `GET /manifest.webmanifest` | Serves the PWA web manifest (`frontend/manifest.webmanifest`) |
| `GET /sw.js` | Serves the static asset service worker (`frontend/sw.js`) |
| `GET /auth/google/login` | Starts the Google OAuth 2.0 PKCE + CSRF state redirect |
| `GET /auth/google/callback` | Completes Google OAuth login, persists user/session in Neon, and sets `HttpOnly` cookie |
| `GET /auth/me` | Returns current user profile and auth/database readiness |
| `POST /auth/guest` | Starts a guest browser session (disabled when `AUTH_REQUIRED=true`) |
| `POST /auth/logout` | Clears the current session in Neon and cookies |
| `GET /health` | Reports backend, Neon DB, DeepSeek, Sarvam WS/REST, PPT Master, auth, and multimedia status |
| `POST /session` | Creates an isolated presentation session |
| `POST /session/connect` | Marks a session as connected |
| `POST /session/disconnect` | Marks a session disconnected and clears session working memory |
| `POST /transcript` | Submits a final transcript snapshot (with optional detected `language`) to the orchestrator |
| `POST /scene` | Applies a direct `stage_scene` update payload |
| `POST /scene/delete` | Deletes one non-cover slide and updates state/exports |
| `GET /templates` | Lists curated Flow templates and accent swatches |
| `POST /presentation/theme` | Applies a deck template/mode/accent across the presentation |
| `POST /speech/transcribe` | Transcribes an audio clip via Sarvam REST STT |
| `GET /presentation?session_id=` | Returns current/completed scenes, generation status, and live imagery status |
| `GET /presentation/media?session_id=&scene_id=` | Serves generated slide visuals |
| `GET /presentation/download?session_id=` | Downloads the session's generated `presentation.pptx` |
| `POST /presentation/video/generate` | Starts background MP4 rendering |
| `GET /presentation/video/status?session_id=` | Checks video build status |
| `GET /presentation/video/download?session_id=` | Downloads the session's `presentation.mp4` |

---

## Project structure

```text
STICK/
├── frontend/                     # Static browser UI & PWA assets
│   ├── index.html                # Main Flow Studio UI & live 16:9 stage
│   ├── login.html                # Landing, Google OAuth, Email & Guest sign-in
│   ├── config.js                 # Optional cross-origin API base configuration
│   ├── manifest.webmanifest      # PWA manifest
│   ├── sw.js                     # Static asset service worker
│   ├── vercel.json.example       # Split-deploy Vercel rewrite proxy template
│   ├── icons/                    # PWA app icons
│   ├── stick-logo.svg
│   └── welcome-cover.svg
├── backend/                      # Python HTTP server, AI Director, & tests
│   ├── communication/
│   │   ├── events.py             # TranscriptEvent dataclass
│   │   ├── sarvam_realtime.py    # WebSocket bridge to Sarvam Saaras v4 streaming
│   │   └── server.py             # HTTP server, CORS, auth, and REST endpoints
│   ├── presentation_generator/   # SVG templates, PPT Master adapter, PPTX export
│   ├── multimedia/               # Live imagery, TTS, and FFmpeg MP4 rendering
│   ├── memory/                   # Neon PostgreSQL repository & retrieval
│   ├── tests/                    # Unit & integration tests (pytest)
│   ├── auth.py                   # Google OAuth, email/password, & guest quota
│   ├── config.py                 # Environment configuration loader
│   ├── db_pool.py                # Shared Neon/PostgreSQL connection pool
│   ├── ingestion.py              # Backend server entrypoint
│   ├── orchestrator.py           # Session-scoped transcript -> scene pipeline
│   ├── presentation_themes.py    # Curated deck templates & accent palettes
│   ├── projects.py               # Saved projects persistence & thumbnails
│   ├── rendering.py              # Frontend render-model builder
│   ├── requirements.txt          # Python dependencies
│   └── ...
├── docs/                         # Architecture documentation & README assets
├── ingestion.py                  # Root launcher delegating to backend/ingestion.py
├── speech_to_presentation.py     # Root CLI launcher delegating to backend/
├── requirements.txt              # Includes -r backend/requirements.txt
├── pytest.ini                    # Configures pythonpath = backend & testpaths
├── Dockerfile                    # Production container build (Python + FFmpeg)
├── .dockerignore
├── Procfile                      # PaaS web process (python ingestion.py)
├── .env.example                  # Sample environment variables template
└── .gitignore
```

---

## Verification

Run the automated test suite and syntax checks from the repository root:

```bash
python -m pytest -v
python -m py_compile ingestion.py speech_to_presentation.py backend/*.py backend/communication/*.py backend/memory/*.py backend/presentation_generator/*.py backend/multimedia/*.py backend/multimedia/providers/*.py
```

Additional standalone demo scripts are included at the repository root (`demo_reliability.py`, `demo_memory.py`, `demo_presentation_intelligence.py`, `demo_presentation_generation.py`, `demo_end_to_end.py`, `demo_realtime_director.py`, `demo_visual_composition.py`, `demo_real_ppt_master.py`, `demo_multimedia.py`, `demo_video_pipeline.py`).

---

## Security notes

- API keys and database credentials live only in `.env` (gitignored) and stay on the server.
- Each presentation session uses an isolated workspace and artifact directory under `artifacts/<session_id>/`.
- Never commit `.env`, credentials, or generated `artifacts/` containing user content.
