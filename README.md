# ✈️ TripMate AI: Multi-Agent Travel Planner

> A supervisor-led team of AI agents that researches a trip, drafts an itinerary, **pauses for your approval**, and then writes the final plan.

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.136-009688?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-1.2-1C3C3C)
![MCP](https://img.shields.io/badge/MCP-3_servers-6E56CF)
![Groq](https://img.shields.io/badge/LLM-Groq-F55036)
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
- [Design decisions](#design-decisions)
- [Failure handling](#failure-handling)
- [Getting started](#getting-started)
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

    LLM["Groq LLM API"]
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
    participant L as Groq LLM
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
| `flight_agent` | Likely airports, airlines, duration, fare estimate, booking advice | AviationStack `list_airports`, `list_airlines` | 1 |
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

`PostgresSaver` creates its own tables on startup, so no migration is needed. The browser keeps the `thread_id` in `localStorage`.

> This is workflow state, not long-term memory. Past conversations are stored, but no agent reads `messages` when planning a new trip.

## Tech stack and why

| Technology | Role | Why it fits | Alternative and trade-off |
|---|---|---|---|
| **LangGraph** | Orchestration | Conditional routing, shared state, checkpoints and `interrupt()` are built in | CrewAI or AutoGen are quicker for free-form collaboration, but this flow needs explicit control. Plain Python would mean building pause and resume by hand |
| **MCP** | Tool integration | One client interface for remote and local tools; servers can be reused by other MCP apps | Direct REST calls are simpler and faster, but each API needs its own integration code |
| **Groq** | LLM inference | Low latency matters when up to six calls run in sequence before the draft appears | OpenAI, Anthropic or Gemini offer other model options; a local model avoids API dependence but needs hardware |
| **PostgreSQL** | Checkpoint store | Survives restarts and has an official LangGraph checkpointer | `MemorySaver` loses paused plans on restart; SQLite suits one machine; Redis is fast but durability needs configuring |
| **FastAPI** | Web API | Pydantic validation and automatic docs at `/docs` | Flask needs add-ons for these; Django is heavier than four routes need; Streamlit gives less UI control |
| **FastMCP** | Custom weather server | A typed Python function becomes an MCP tool with one decorator | The low-level MCP SDK gives more control with more boilerplate |
| **Tavily** | Hotel search | Search results designed for LLM use, with a hosted MCP server | A hotel booking API would give real prices and availability, but needs partner access |
| **AviationStack** | Flight reference data | Has an existing MCP server package | Amadeus or Duffel provide fares, with more setup |
| **OpenWeather** | Weather | Simple lookup by city name | Open-Meteo needs no key, but needs a geocoding step |
| **Vanilla JS** | Frontend | One page with little state, so no build step | React helps once there are multiple pages or complex state |
| **Docker** | Packaging | The same runtime locally and in deployment | A plain virtual environment is easier for development |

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
| AviationStack or flight LLM call fails | Flight section reports that data is unavailable |
| Tavily fails | Later agents are told to give general, non-live hotel advice |
| OpenWeather fails | Later agents are told to give seasonal guidance |
| Destination extraction, budget, itinerary or final LLM call fails | API returns `500` with an error message |
| Empty message, or rejection without feedback | API returns `400` |
| `GROQ_API_KEY` or `DATABASE_URL` is missing | App stops at startup with a clear message |

## Getting started

### 1. Prerequisites

- Python 3.11 or newer
- PostgreSQL, local or hosted
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/), which provides `uvx` for the AviationStack server
- API keys: [Groq](https://console.groq.com/keys), [Tavily](https://app.tavily.com), [AviationStack](https://aviationstack.com), [OpenWeather](https://openweathermap.org/api)

### 2. Clone and install

```bash
git clone https://github.com/ManishaxKumari/Multi-Agent-system.git
cd Multi-Agent-system
python -m venv .venv
```

Activate the environment:

```bash
source .venv/bin/activate        # macOS / Linux
.venv\Scripts\Activate.ps1       # Windows PowerShell
```

```bash
pip install -r requirements.txt
```

### 3. Put the frontend files in place

`app.py` reads the UI from `templates/` and `static/`. If these files are still in the project root, move them, or the app will not start:

```bash
mkdir templates static
mv index.html templates/
mv script.js static/
mv style.css static/
```

### 4. Set a supported Groq model

The code uses `llama-3.3-70b-versatile`, which [Groq shut down on 16 August 2026](https://console.groq.com/docs/deprecations) for free and developer accounts. Change the model in **both** `backend.py` and `mcp_client.py`:

```python
model="openai/gpt-oss-120b",
```

### 5. Create `.env`

```env
GROQ_API_KEY=your_key
TAVILY_API_KEY=your_key
AVIATION_STACK_API_KEY=your_key
OPENWEATHER_API_KEY=your_key
DATABASE_URL=postgresql://user:password@host:5432/dbname
```

`sslmode=require` is added automatically. For a local database without SSL, end the URL with `?sslmode=disable`. Never commit this file.

### 6. Run

```bash
uvicorn app:app --reload --port 8000
```

Open <http://127.0.0.1:8000>. API docs are at <http://127.0.0.1:8000/docs>.

You do not need to start the MCP servers yourself. The app launches the local ones when needed. To test all three connections:

```bash
python -c "import asyncio, mcp_client; asyncio.run(mcp_client.get_all_tools())"
```

### Docker

The image does not include `uvx`, so add this line to the `Dockerfile` before `COPY . .`:

```dockerfile
RUN pip install --no-cache-dir uv
```

Also add `.env` to `.dockerignore` so your keys are not copied into the image. Then:

```bash
docker build -t tripmate-ai .
docker run --env-file .env -p 8000:8000 tripmate-ai
```

Inside a container, `localhost` is the container itself, so `DATABASE_URL` must use a host the container can reach.

## API reference

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/` | Web UI |
| `POST` | `/api/travel` | Start a plan and return a draft |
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
├── requirements.txt
├── Dockerfile
└── .env                            # Your keys, not committed
```

## Known limitations

**Data**
- Flight results use general airport and airline lists, not a search of your route. Fares and durations are LLM estimates.
- The forecast covers only the next five 3-hour slots, about 15 hours, so it does not cover a whole trip.
- Hotel results come from web search, so prices and availability are not confirmed.

**Workflow**
- Only one revision is possible per draft.
- Refreshing the page during review hides the approval buttons, although the draft is still stored.
- `llm_calls` can be wrong: it counts the hotel agent, which makes no LLM call, and misses the weather agent's call. The two cancel out only when both run.

**Production readiness**
- There is no authentication or rate limiting. Anyone with a `thread_id` can resume that plan.
- Agent runs block the server's event loop, so requests are handled one at a time per worker.
- The app uses one PostgreSQL connection without a pool or reconnection.
- LLM output is rendered as HTML without sanitising, which is an XSS risk.
- There are no automated tests.

## Roadmap

- [ ] Search flights by route and add a fare provider
- [ ] Run flight, hotel and weather agents in parallel
- [ ] Return revised drafts for another review
- [ ] Move blocking work off the event loop and use a connection pool
- [ ] Stream agent progress to the UI
- [ ] Sanitise Markdown with DOMPurify
- [ ] Add authentication, rate limiting and tests
- [ ] Read the model name from an environment variable
