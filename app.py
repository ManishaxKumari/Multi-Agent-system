import os
from pathlib import Path
import traceback

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from mcp_client import get_llm_provider

from backend import (
    CHECKPOINTER_KIND,
    get_travel_state,
    resume_travel_agent,
    run_travel_agent,
)

# The agent endpoints below are plain `def` functions, so FastAPI runs them in a
# worker thread. That keeps the server responsive during long agent runs and
# lets the agents use asyncio.run() for MCP calls without nest_asyncio.

BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(
    title="TripMate AI",
    description=(
        "LangGraph Multi-Agent Travel Planner with Supervisor, Guardrails, "
        "Human-in-the-Loop, and FastAPI Frontend"
    ),
    version="2.0.0",
)

app.mount(
    "/static",
    StaticFiles(directory=str(BASE_DIR / "static")),
    name="static",
)

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _friendly_error(exc: Exception) -> str:
    """Turn provider errors into a message that is safe and useful to show."""
    text = str(exc)
    lowered = text.lower()

    if (
        "rate_limit" in lowered
        or "rate limit" in lowered
        or "error code: 429" in lowered
        or "resource_exhausted" in lowered
        or "quota" in lowered
    ):
        return (
            "The AI service is at its free-tier limit right now. "
            "Please wait a minute and try again."
        )
    if "error code: 413" in lowered or "request too large" in lowered:
        return "This request is too large for the AI model. Try a shorter request."
    if (
        "error code: 401" in lowered
        or "invalid api key" in lowered
        or "api key not valid" in lowered
        or "api_key_invalid" in lowered
    ):
        return (
            "The AI service rejected the API key. "
            "Check GROQ_API_KEY or GEMINI_API_KEY on the server."
        )
    if "is missing" in lowered and "_api_key" in lowered:
        return text
    if isinstance(exc, ValueError):
        return text
    return "Something went wrong while planning your trip. Please try again."


class TravelRequest(BaseModel):
    message: str = Field(max_length=4000)
    thread_id: str | None = None


class ApprovalRequest(BaseModel):
    thread_id: str = Field(min_length=1)
    approved: bool
    feedback: str = Field(default="", max_length=4000)


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={},
    )


@app.post("/api/travel")
def travel_planner(request_data: TravelRequest):
    try:
        user_message = request_data.message.strip()

        if not user_message:
            return JSONResponse(
                status_code=400,
                content={
                    "success": False,
                    "error": "Message cannot be empty.",
                },
            )

        result = run_travel_agent(
            user_input=user_message,
            thread_id=request_data.thread_id,
        )

        return JSONResponse(
            content={
                "success": True,
                **result,
            }
        )

    except Exception as exc:
        print("ERROR:", exc)
        traceback.print_exc()

        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "error": _friendly_error(exc),
            },
        )


@app.get("/api/travel/{thread_id}")
def travel_state(thread_id: str):
    try:
        result = get_travel_state(thread_id)
    except Exception as exc:
        print("STATE ERROR:", exc)
        traceback.print_exc()
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": _friendly_error(exc)},
        )

    if result is None:
        # 200 rather than 404: an unknown thread is normal after a restart and
        # should not show up as an error in the browser console.
        return JSONResponse(
            content={"success": False, "found": False, "error": "Thread not found."},
        )

    return JSONResponse(content={"success": True, **result})


@app.post("/api/travel/approve")
def approve_travel_plan(request_data: ApprovalRequest):
    try:
        if not request_data.approved and not request_data.feedback.strip():
            return JSONResponse(
                status_code=400,
                content={
                    "success": False,
                    "error": "Please provide revision feedback when rejecting the draft.",
                },
            )

        result = resume_travel_agent(
            thread_id=request_data.thread_id,
            approved=request_data.approved,
            feedback=request_data.feedback,
        )

        return JSONResponse(
            content={
                "success": True,
                **result,
            }
        )

    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": str(exc)},
        )

    except Exception as exc:
        print("APPROVAL ERROR:", exc)
        traceback.print_exc()

        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "error": _friendly_error(exc),
            },
        )


@app.get("/health")
async def health_check():
    return {
        "status": "ok",
        "message": "TripMate AI API is running",
        "checkpointer": CHECKPOINTER_KIND,
        "llm_provider": get_llm_provider(),
        "configured": {
            name: bool(os.getenv(name))
            for name in (
                "GROQ_API_KEY",
                "GEMINI_API_KEY",
                "TAVILY_API_KEY",
                "AVIATION_STACK_API_KEY",
                "OPENWEATHER_API_KEY",
                "DATABASE_URL",
            )
        },
        "features": [
            "supervisor_agent",
            "input_guardrail",
            "human_in_the_loop",
        ],
    }


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return Response(status_code=204)


if __name__ == "__main__":
    uvicorn.run(
        "app:app",
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8000")),
        reload=True,
    )
