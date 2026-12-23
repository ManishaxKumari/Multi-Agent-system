# ✈️ TripMate AI: Multi-Agent Travel Planner

> A supervisor-led team of AI agents that researches a trip, drafts an itinerary, **pauses for your approval**, and then writes the final plan.

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.136-009688?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-1.2-1C3C3C)
![MCP](https://img.shields.io/badge/MCP-3_servers-6E56CF)
![Groq](https://img.shields.io/badge/LLM-Groq-F55036)
![Gemini](https://img.shields.io/badge/LLM-Gemini-4285F4)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-checkpointer-4169E1?logo=postgresql&logoColor=white)

## Contents

- [Overview](#overview)
- [Architecture](#architecture)
- [Agent workflow](#agent-workflow)
- [User flow](#user-flow)
- [Request sequence](#request-sequence)
- [Agents](#agents)
- [Shared state and persistence](#shared-state-and-persistence)
- [Tech stack and why](#tech-stack-and-why)
- [LLM provider and model](#llm-provider-and-model)
- [Design decisions](#design-decisions)
- [Failure handling](#failure-handling)
- [Getting started](#getting-started)
- [Deploy to Render (free)](#deploy-to-render-free)
- [API reference](#api-reference)
- [Project structure](#project-structure)
- [Known limitations](#known-limitations)
- [Roadmap](#roadmap)

## Overview

Planning a trip means combining flights, hotels, weather and budget from different places. A single LLM prompt can write a plausible plan, but it has no live data, no clear division of work, and no point where you can correct it.

TripMate AI splits the job up:

| Capability | How it works |
|---|---|
| **Input guardrail** | An LLM check blocks unrelated or harmful requests before any agent runs |
| **Supervisor routing** | Selects only the agents a request needs and extracts trip constraints |
| **Specialist agents** | Flight, hotel, weather, budget and itinerary, each with one job |
| **Live tools over MCP** | AviationStack, Tavily and OpenWeather through one protocol |
| **Human-in-the-loop** | The graph pauses on the draft until you approve it or send feedback |
| **Durable state** | PostgreSQL checkpoints let a paused plan survive a server restart |
| **Web UI** | Shows the execution plan, draft review, copy and PDF download |

## Architecture

```mermaid
flowchart TB
    subgraph Client["Browser"]
        UI["HTML / CSS / JavaScript UI<br/>marked.js and html2pdf.js"]
    end

    subgraph Server["FastAPI application"]
        API["app.py<br/>REST endpoints and validation"]
        GRAPH["backend.py<br/>LangGraph StateGraph"]
        MCPC["mcp_client.py<br/>MultiServerMCPClient"]
    end

    subgraph Tools["MCP servers"]
        TAV["Tavily MCP<br/>remote, streamable HTTP"]
        AVI["AviationStack MCP<br/>local, stdio via uvx"]
        WEA["Custom Weather MCP<br/>local, stdio via Python"]
    end

    LLM["Groq or Gemini LLM API"]
    PG[("PostgreSQL<br/>checkpoints")]
    AVAPI["AviationStack API"]
    OWAPI["OpenWeather API"]

    UI <-->|"JSON over HTTP"| API
    API --> GRAPH
    GRAPH --> MCPC
    GRAPH -->|"reasoning"| LLM
    MCPC -->|"destination extraction"| LLM
    GRAPH <-->|"save and resume"| PG
    MCPC --> TAV
    MCPC --> AVI
    MCPC --> WEA
    AVI --> AVAPI
    WEA --> OWAPI
```

| Layer | File | Responsibility |
|---|---|---|
| Presentation | `index.html`, `script.js`, `style.css` | Collects the prompt, renders Markdown, handles approval |
| API | `app.py` | Validates requests and turns errors into JSON |
| Orchestration | `backend.py` | State, agents, routing, interrupt and checkpointing |
| Tool access | `mcp_client.py` | Connects to MCP servers and loads one tool at a time |
| Custom tool server | `custom_weather_mcp_server.py` | Exposes OpenWeather as two MCP tools |

## Agent workflow

Agents run **one after another in a fixed order**. The supervisor decides which are included, and unselected ones are skipped.

```mermaid
flowchart TD
    START([Start]) --> SUP["Supervisor<br/>guardrail check, then routing"]
    SUP --> G{"Request allowed?"}
    G -->|"No"| BLOCK["Guardrail blocked<br/>return the reason"]
    BLOCK --> STOP([End])

    G -->|"Yes"| F["Flight agent<br/>if selected"]
    F --> H["Hotel agent<br/>if selected"]
    H --> W["Weather agent<br/>if selected"]
    W --> B["Budget agent<br/>if selected"]
    B --> I["Itinerary agent<br/>always runs"]
    I --> HITL{{"Human approval<br/>graph pauses here"}}
    HITL -->|"Approve"| FIN["Final agent<br/>polish the draft"]
    HITL -->|"Revise with feedback"| FIN2["Final agent<br/>apply the feedback"]
    FIN --> STOP
    FIN2 --> STOP
```

The final agent is a single node, drawn twice to show its two instructions. A revision goes **straight to the final plan**. It does not return for a second review.

**Routing examples** (the actual choice is made by the LLM):

| Request | Likely path |
|---|---|
| "7 days in Japan from Bangladesh under 2 lakhs" | Flight → Hotel → Weather → Budget → Itinerary |
| "What should I pack for Tokyo?" | Weather → Itinerary |
| "Write a Python script" | Blocked by the guardrail |

## User flow

```mermaid
flowchart TD
    A([Open TripMate AI]) --> B["Type a request or pick a quick prompt"]
    B --> C["Click Generate Draft"]
    C --> D{"Travel related?"}
    D -->|"No"| E["See why it was blocked"]
    E --> B
    D -->|"Yes"| F["See the execution plan<br/>and the draft itinerary"]
    F --> G{"Happy with the draft?"}
    G -->|"Yes"| H["Approve and Generate Final"]
    G -->|"No"| I["Write feedback, then<br/>Revise Using Feedback"]
    I --> J["Final travel plan"]
    H --> J
    J --> K["Copy or download as PDF"]
```

## Request sequence

One plan takes **two HTTP requests**. PostgreSQL holds the state between them, linked by `thread_id`.

```mermaid
sequenceDiagram
    actor U as User
    participant UI as Web UI
    participant API as FastAPI
    participant G as LangGraph
    participant L as LLM (Groq or Gemini)
    participant M as MCP servers
    participant DB as PostgreSQL

    U->>UI: Enter travel request
    UI->>API: POST /api/travel
    API->>G: run_travel_agent()
    G->>L: Guardrail check
    G->>L: Choose agents and constraints
    loop Each selected specialist
        opt Flight, hotel or weather
            G->>M: Call MCP tool
            M-->>G: Tool result
        end
        opt Agent needs reasoning
            G->>L: Generate or extract
        end
        G->>DB: Save checkpoint
    end
    G->>L: Write draft itinerary
    G->>DB: Save paused state
    G-->>API: interrupt()
    API-->>UI: Draft, requires_approval = true
    UI-->>U: Show the draft

    Note over U,DB: The paused state is stored, so the user can take time to review

    U->>UI: Approve or give feedback
    UI->>API: POST /api/travel/approve
    API->>G: Command(resume)
    G->>DB: Load checkpoint by thread_id
    G->>L: Write final plan
    G->>DB: Save final state
    G-->>API: Final response
    API-->>UI: Final itinerary
    UI-->>U: Show, copy or download PDF
```

## Agents

| Node | Job | Data source | LLM calls |
|---|---|---|:---:|
| `supervisor` | Guardrail, agent selection, constraint extraction | None | 2 |
| `flight_agent` | Likely airports, airlines, duration, fare estimate, booking advice | Tavily web search (AviationStack if `USE_AVIATIONSTACK=true`) | 1 |
| `hotel_agent` | Web search for hotels | Tavily `tavily_search` | 0 |
| `weather_agent` | Extracts the destination, then fetches current weather and forecast | `get_current_weather`, `get_forecast` | 1 |
| `budget_agent` | Cost categories, risks, savings, feasibility | Earlier agents' results | 1 |
| `itinerary_agent` | Combines everything into a draft | Earlier agents' results | 1 |
| `human_approval` | Pauses the graph with `interrupt()` | The user | 0 |
| `final_agent` | Writes the final plan in seven sections | Full state and feedback | 1 |
| `guardrail_blocked` | Returns the block reason | None | 0 |

A full plan therefore uses **7 LLM calls**: 6 for the draft and 1 for the final version.

## Shared state and persistence

Agents never call each other. Each one reads from and writes to a shared `TravelState`.

| Group | Fields |
|---|---|
| Input | `messages`, `user_query` |
| Control | `guardrail_allowed`, `guardrail_reason`, `selected_agents`, `trip_constraints`, `supervisor_reasoning` |
| Specialist output | `flight_results`, `hotel_results`, `weather_results`, `budget_results`, `itinerary` |
| Human review | `approval_request`, `approved`, `human_feedback` |
| Output | `final_response`, `llm_calls` |

`messages` uses an append reducer, so it grows across runs in a thread. Every other field is overwritten, and all of them are reset when a new request starts.

`PostgresSaver` creates its own tables on startup, so no migration is needed. Without `DATABASE_URL`, an in-memory checkpointer is used. The browser keeps the `thread_id` in `localStorage` and, after a refresh, restores a draft that is still waiting for review.

> This is workflow state, not long-term memory. Past conversations are stored, but no agent reads `messages` when planning a new trip.

## Tech stack and why

| Technology | Role | Why it fits | Alternative and trade-off |
|---|---|---|---|
| **LangGraph** | Orchestration | Conditional routing, shared state, checkpoints and `interrupt()` are built in | CrewAI or AutoGen are quicker for free-form collaboration, but this flow needs explicit control. Plain Python would mean building pause and resume by hand |
| **MCP** | Tool integration | One client interface for remote and local tools; servers can be reused by other MCP apps | Direct REST calls are simpler and faster, but each API needs its own integration code |
| **Groq** (`openai/gpt-oss-120b`), with **Gemini** as backup | LLM inference | Fast, free tier, open-weight model; Gemini takes over when Groq hits its limit. See [LLM provider and model](#llm-provider-and-model) | OpenAI or Anthropic are paid per use; a local model needs a large GPU |
| **PostgreSQL** | Checkpoint store | Survives restarts and has an official LangGraph checkpointer | `MemorySaver` loses paused plans on restart; SQLite suits one machine; Redis is fast but durability needs configuring |
| **FastAPI** | Web API | Pydantic validation and automatic docs at `/docs` | Flask needs add-ons for these; Django is heavier than four routes need; Streamlit gives less UI control |
| **FastMCP** | Custom weather server | A typed Python function becomes an MCP tool with one decorator | The low-level MCP SDK gives more control with more boilerplate |
| **Tavily** | Hotel search | Search results designed for LLM use, with a hosted MCP server | A hotel booking API would give real prices and availability, but needs partner access |
| **AviationStack** | Flight reference data | Has an existing MCP server package | Amadeus or Duffel provide fares, with more setup |
| **OpenWeather** | Weather | Simple lookup by city name | Open-Meteo needs no key, but needs a geocoding step |
| **Vanilla JS** | Frontend | One page with little state, so no build step | React helps once there are multiple pages or complex state |
| **Docker** | Packaging | The same runtime locally and in deployment | A plain virtual environment is easier for development |

## LLM provider and model

### What the project uses

| Role | Provider | Model | Setting |
|---|---|---|---|
| **Main** | [Groq](https://groq.com) | `openai/gpt-oss-120b`, with reasoning effort set to `low` | `GROQ_API_KEY`, `GROQ_MODEL` |
| **Backup** | [Google Gemini](https://ai.google.dev) | `gemini-flash-latest` (Google's current Flash model; when this was written it pointed to `gemini-3.8-flash`) | `GEMINI_API_KEY`, `GEMINI_MODEL` |

`LLM_PROVIDER` picks the main provider (`groq` or `gemini`). If the main provider hits its usage limit and the other one has a key, the app switches automatically and skips the limited provider for a while (a minute after a per-minute limit, an hour after a daily one). All model calls go through one function, `llm_invoke()` in `mcp_client.py`, so the agents do not know which provider answered.

Every agent uses the same model. One plan makes about 7 calls: guardrail, supervisor, flight, weather (only when the destination must be extracted), budget, itinerary, and the final plan.

### Why Groq with `gpt-oss-120b`

1. **It is free to run.** Groq's free tier allowed about 100 requests a day when this was written, which is about 14 full plans. That is enough for a portfolio project and for testing, with no credit card.
2. **It is fast.** Up to six calls run one after another before the draft appears, so speed per call adds up. Groq runs models on its own inference hardware and is known for very fast responses. In testing, a full draft took about 25–35 seconds and the final plan about 45 seconds, including the tool calls.
3. **The model is open-weight.** `gpt-oss-120b` is OpenAI's open-weight model (Apache 2.0 licence). The project is not tied to one company: the same model is offered by other hosts and can run on your own hardware.
4. **It follows structured instructions well.** The guardrail and supervisor must return valid JSON, and the itinerary must follow Markdown rules. A large model is more reliable at this than small ones. `reasoning_effort="low"` keeps its hidden reasoning short, which saves tokens and time.
5. **It plugs straight into LangChain** through `langchain-groq`.

**Trade-offs:**
- The free tier allows only about 8,000 tokens per minute. To fit, the app shortens tool results before sending them, and caps each agent's reply size (`SHORT_REPLY`, `MEDIUM_REPLY`, `LONG_REPLY` in `backend.py`).
- Groq retires models. This project first used `llama-3.3-70b-versatile`, which was removed. That is why the model name is an environment variable.

### Why Gemini is the backup and not the main model

- **Independent limits.** A different company means separate quotas and outages, so a backup there actually helps when Groq is at its limit.
- **The free tier is too small to be the main model.** When this was written, the free Flash model allowed only **20 requests a day** for this project, which is about 3 plans. That makes it a good backup but a poor default.
- **Good quality, large per-minute allowance and long context**, so long prompts are not a problem.
- `gemini-flash-latest` always points at Google's current Flash model, so it does not break when Google retires an older version. The trade-off is that the model can change without notice; set `GEMINI_MODEL` to a fixed name to avoid that.

### Alternatives considered

| Option | Strengths | Why it is not the default here |
|---|---|---|
| **Smaller Groq models** (`openai/gpt-oss-20b`, `qwen/qwen3.8-27b`) | Faster and lighter | Same free limits on this account, and smaller models are less reliable with the long, structured final prompt. Worth trying if speed matters more than detail: change `GROQ_MODEL` |
| **Llama 3.3 70B on Groq** | Was the original model | Retired by Groq |
| **OpenAI GPT models** (OpenAI API) | Strong quality and tool use, mature SDK | Paid per use with no free API tier, so a public demo would cost money |
| **Anthropic Claude** (Sonnet, Haiku) | Very strong at long, structured writing and following instructions | Paid per use with no free API tier |
| **Gemini Pro models** | Higher quality than Flash | Much lower free limits than Flash |
| **OpenRouter, Together AI, Fireworks** | One API for many open models, including `gpt-oss-120b` | Mostly paid or small free quotas; useful if Groq's limits become too tight |
| **Mistral API** | European provider with open-weight models | Would need another integration package; not tested in this project |
| **Local model with Ollama** | No API cost, data stays on your machine | A 120B model needs a large GPU, small local models are slow on a CPU, and Render's free plan (512 MB memory) cannot run one |

In short: Groq gives the best mix of **free, fast and good enough** for a multi-step agent, and Gemini covers it when its daily limit runs out. For a paid production service, OpenAI or Anthropic models would be the natural next step for higher quality and higher limits.

### Switching models or providers

```env
# Groq as main, Gemini as backup (recommended)
LLM_PROVIDER=groq
GROQ_API_KEY=...
GEMINI_API_KEY=...

# A different Groq model
GROQ_MODEL=openai/gpt-oss-20b

# Gemini only, pinned to one model
LLM_PROVIDER=gemini
GEMINI_MODEL=gemini-3.8-flash
```

To add another provider, write a `_make_<provider>()` function in `mcp_client.py` that returns a LangChain chat model, and add it to `get_llm()` and `get_llm_provider()`.

## Design decisions

**1. A supervisor instead of a fixed pipeline.** A packing question should not trigger a flight search. Routing saves calls and time, at the cost of one extra LLM call per request.

**2. Sequential agents instead of parallel.** The budget agent needs flight and hotel results, so order matters, and sequential runs are easier to debug. The cost is latency: flight, hotel and weather do not depend on each other and could run in parallel.

**3. Code controls the routing, not the LLM alone.** The supervisor's answer is filtered against a list of known agents and put in a fixed order. An invented agent name cannot break the graph, and the itinerary agent is always added.

**4. Guardrail before routing.** Off-topic requests stop after one LLM call and never reach an external tool.

**5. The guardrail fails open.** If its response cannot be parsed, the request is allowed. This favours availability over strictness, which is reasonable for a travel demo but wrong for a high-risk domain.

**6. Human review before the final step.** Travel plans involve money and personal preferences. Reviewing the draft catches mistakes before the plan is finalised.

**7. `interrupt()` with a checkpoint instead of waiting in memory.** The server does not hold a request open while the user thinks. It returns the draft and resumes later from PostgreSQL.

**8. One MCP server loaded per call.** Loading only the needed server means a broken weather server cannot stop a hotel search. The cost is a new session, and for local servers a new process, on each call.

**9. Both local and remote MCP.** Tavily runs over HTTP, while AviationStack and weather run over stdio. The agents do not need to know the difference.

## Failure handling

| Failure | What happens |
|---|---|
| Guardrail response is not valid JSON, or the call fails | Request is allowed |
| Supervisor response is not valid JSON, or the call fails | All five agents run |
| Flight search fails or is slow | The flight agent answers from general knowledge and labels prices as estimates |
| Any MCP tool takes longer than `MCP_TIMEOUT` (30 s) | That tool is skipped and its agent falls back to general advice |
| The AI provider hits its usage limit | If both keys are set, the app switches to the other provider and skips the limited one for a while |
| A request takes over 4 minutes | The page stops waiting and asks the user to try again |
| Tavily fails | Later agents are told to give general, non-live hotel advice |
| OpenWeather fails | Later agents are told to give seasonal guidance |
| Destination extraction, budget, itinerary or final LLM call fails | API returns `500` with an error message |
| Empty message, or rejection without feedback | API returns `400` |
| No `GROQ_API_KEY` or `GEMINI_API_KEY` | The server still starts; the status pill shows "Missing API key" and requests return a clear error |
| `DATABASE_URL` is missing or unreachable | Drafts are kept in memory instead (lost on restart), with a warning in the log |
| Approving a draft that was already finalised or lost on restart | API returns `400` and asks for a new draft |

## Getting started

### 1. Prerequisites

- Python 3.11 or newer (3.12 recommended)
- API keys: [Groq](https://console.groq.com/keys) **or** [Gemini](https://aistudio.google.com/apikey) (one is required), plus optionally [Tavily](https://app.tavily.com), [AviationStack](https://aviationstack.com) and [OpenWeather](https://openweathermap.org/api). Without a tool key, that agent falls back to general advice.
- PostgreSQL is optional. Without it, drafts are kept in memory.

`uv` (which provides `uvx` for the AviationStack server) is installed from `requirements.txt`, so you do not need to install it separately.

### 2. Install (Windows PowerShell)

```powershell
cd Multi-Agent-system
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

If PowerShell refuses to run `Activate.ps1`, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once and try again.

On macOS / Linux use `source venv/bin/activate` instead.

### 3. Create `.env`

```powershell
Copy-Item .env.example .env
notepad .env
```

Fill in your keys:

```env
GROQ_API_KEY=your_key        # or leave empty and use Gemini:
GEMINI_API_KEY=
LLM_PROVIDER=                # groq or gemini; empty = Groq if its key is set
TAVILY_API_KEY=your_key
AVIATION_STACK_API_KEY=your_key
OPENWEATHER_API_KEY=your_key
DATABASE_URL=
```

- **Choosing the AI model:** fill in `GROQ_API_KEY`, `GEMINI_API_KEY`, or both. With both, `LLM_PROVIDER` picks the main one (`groq` or `gemini`) and the other is used automatically when the main one hits its limit. `/health` shows the main provider (`llm_provider`).
- **Free-tier limits differ a lot.** At the time of writing, Groq allowed about 100 requests a day and Gemini's free Flash model only 20. One plan uses about 7 requests, so Groq as the main provider (with Gemini as backup) gives the most plans per day.
- **AviationStack is off by default.** Its free plan blocks the airport and airline lookups, and its MCP server needs Python 3.13, which made every request slow on Render. The flight agent uses Tavily web search instead. Set `USE_AVIATIONSTACK=true` to turn it back on.
- `MCP_TIMEOUT` (default 30 seconds) is the longest the app waits for one tool server.
- `GEMINI_MODEL` defaults to `gemini-flash-latest`, which always points at Google's current Flash model. Check your free-tier limits in [Google AI Studio](https://aistudio.google.com).
- `GROQ_MODEL` defaults to `openai/gpt-oss-120b` (Groq retired `llama-3.3-70b-versatile`). Set it to change the model.
- Groq's free tier allows about 8,000 tokens per minute and about 100 requests per day. One plan uses about 7 requests, so that is roughly 14 plans a day. Each agent's reply size is capped to stay under the per-minute limit; `LLM_MAX_TOKENS` (or the older `GROQ_MAX_TOKENS`) sets the default cap. When the limit is hit, the page says to wait a minute and try again.
- `DATABASE_URL` is optional. `sslmode=require` is added automatically; for a local database without SSL, end the URL with `?sslmode=disable`.
- `.env` is in `.gitignore`. Never commit it.

### 4. Run

```powershell
uvicorn app:app --reload --port 8000
```

Open <http://127.0.0.1:8000>. API docs are at <http://127.0.0.1:8000/docs>, and <http://127.0.0.1:8000/health> shows which keys the server can see (true/false only, never the values).

You do not need to start the MCP servers yourself. The app launches the local ones when needed. To test all three connections:

```powershell
python -c "import asyncio, mcp_client; asyncio.run(mcp_client.get_all_tools())"
```

### Docker

```bash
docker build -t tripmate-ai .
docker run --env-file .env -p 8000:8000 tripmate-ai
```

`.env` is excluded from the image by `.dockerignore`; `--env-file` passes the keys at run time. Inside a container, `localhost` is the container itself, so `DATABASE_URL` must use a host the container can reach.

## Deploy to Render (free)

The repository includes a `render.yaml` Blueprint that creates one free Python web service. You need a GitHub account and a free [Render](https://render.com) account.

1. **Put the code on GitHub.** Create an empty repository on GitHub (no README, no .gitignore), then in PowerShell, from this folder:

   ```powershell
   git add -A
   git commit -m "Prepare TripMate AI for Render"
   git remote set-url origin https://github.com/<your-username>/<your-repo>.git
   git push -u origin main
   ```

   Check that `.env` is **not** listed on GitHub after pushing.

2. **Create the service.** In the Render dashboard choose **New → Blueprint**, connect your GitHub account, and pick the repository. Render reads `render.yaml`.

3. **Enter your keys.** Render asks for the values marked `sync: false`: `GROQ_API_KEY` or `GEMINI_API_KEY` (at least one), `LLM_PROVIDER` (optional: `groq` or `gemini`), `TAVILY_API_KEY`, `AVIATION_STACK_API_KEY`, `OPENWEATHER_API_KEY`, and `DATABASE_URL` (leave empty, or paste a PostgreSQL URL from a free provider such as [Neon](https://neon.tech)). Click **Apply**.

4. **Wait for the build.** The first build takes a few minutes. Follow it under the service's **Logs** tab until you see `Uvicorn running`.

5. **Check that it is live.** Open `https://<service-name>.onrender.com/health`. It should return `"status": "ok"`, the `llm_provider` you chose, and `true` for that provider's key. Then open the main URL and generate a draft.

Notes on the free plan:

- The service sleeps after about 15 minutes without traffic. The next visit takes up to a minute to wake it.
- Without `DATABASE_URL`, a draft waiting for review is lost when the service sleeps or redeploys. The page then asks for a new draft.
- Every push to `main` redeploys automatically. To change a key later, use the service's **Environment** tab.

## API reference

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/` | Web UI |
| `POST` | `/api/travel` | Start a plan and return a draft |
| `GET` | `/api/travel/{thread_id}` | Read a saved thread (used to restore a pending draft) |
| `POST` | `/api/travel/approve` | Approve or revise the draft |
| `GET` | `/health` | Health check |

**Start a plan**

```bash
curl -X POST http://127.0.0.1:8000/api/travel \
  -H "Content-Type: application/json" \
  -d '{"message": "Plan a 5 day Dubai trip from Dhaka"}'
```

`thread_id` is optional. Leave it out to start a new thread. Shortened response:

```json
{
  "success": true,
  "thread_id": "user_97611c8f...",
  "requires_approval": true,
  "itinerary": "...",
  "selected_agents": ["flight_agent", "hotel_agent", "itinerary_agent"],
  "supervisor_reasoning": "...",
  "guardrail_allowed": true,
  "llm_calls": 4
}
```

**Send feedback**

```bash
curl -X POST http://127.0.0.1:8000/api/travel/approve \
  -H "Content-Type: application/json" \
  -d '{"thread_id": "user_97611c8f...", "approved": false, "feedback": "Use cheaper hotels"}'
```

To approve, send `"approved": true`. Feedback is required when `approved` is `false`. The final plan is returned in `answer`.

## Project structure

```text
Multi-Agent-system/
├── app.py                          # FastAPI routes
├── backend.py                      # LangGraph agents, routing, persistence
├── mcp_client.py                   # MCP connections and tool helpers
├── custom_weather_mcp_server.py    # OpenWeather MCP server
├── templates/
│   └── index.html                  # Web UI
├── static/
│   ├── script.js                   # UI logic
│   └── style.css                   # Styling
├── demo.excalidraw                 # Design diagrams by project stage
├── requirements.txt                # Pinned dependencies
├── render.yaml                     # Render Blueprint (free web service)
├── Dockerfile
├── .env.example                    # Template for your keys
└── .env                            # Your keys, not committed
```

## Known limitations

**Data**
- Flight results use general airport and airline lists, not a search of your route. Fares and durations are LLM estimates.
- The forecast covers only the next five 3-hour slots, about 15 hours, so it does not cover a whole trip.
- Hotel results come from web search, so prices and availability are not confirmed.

**Workflow**
- Only one revision is possible per draft.

**Production readiness**
- There is no authentication or rate limiting. Anyone with a `thread_id` can resume that plan.
- There are no automated tests.

## Roadmap

- [ ] Search flights by route and add a fare provider
- [ ] Run flight, hotel and weather agents in parallel
- [ ] Return revised drafts for another review
- [x] Move blocking work off the event loop and use a connection pool
- [ ] Stream agent progress to the UI
- [x] Sanitise Markdown with DOMPurify
- [ ] Add authentication, rate limiting and tests
- [x] Read the model name from an environment variable (`GROQ_MODEL`)
- [x] Support Gemini as a second model provider (`LLM_PROVIDER`)
