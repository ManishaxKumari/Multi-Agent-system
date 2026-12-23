import asyncio
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import certifi
from dotenv import load_dotenv
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools


# =========================================================
# Environment setup
# =========================================================

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

os.environ["SSL_CERT_FILE"] = certifi.where()
os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()

TAVILY_API_KEY = os.getenv("TAVILY_API_KEY")

# Support both environment-variable names.
AVIATION_STACK_API_KEY = (
    os.getenv("AVIATION_STACK_API_KEY")
    or os.getenv("AVIATIONSTACK_API_KEY")
)

OPENWEATHER_API_KEY = os.getenv("OPENWEATHER_API_KEY")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")

WEATHER_SERVER_PATH = BASE_DIR / "custom_weather_mcp_server.py"

# Longest wait for one MCP server (seconds). A slow tool is skipped and the
# agent falls back to general advice instead of keeping the user waiting.
MCP_TIMEOUT = float(os.getenv("MCP_TIMEOUT", "30"))

# AviationStack's free plan blocks the airport and airline lookups, and its
# MCP server needs Python 3.13, so uvx has to download a whole interpreter on
# hosts like Render. It is off unless USE_AVIATIONSTACK=true; the flight agent
# uses Tavily web search instead.
USE_AVIATIONSTACK = os.getenv("USE_AVIATIONSTACK", "").strip().lower() in (
    "1", "true", "yes", "on",
)

# llama-3.3-70b-versatile was retired by Groq, so default to a supported model
# and let it be changed without editing code.
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
# "gemini-flash-latest" always points at Google's current Flash model.
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-flash-latest")


def get_llm_provider() -> str:
    """
    Which AI service to use: LLM_PROVIDER=groq or gemini.
    When it is not set, use Groq if its key exists, else Gemini if its key exists.
    """

    chosen = (os.getenv("LLM_PROVIDER") or "").strip().lower()
    if chosen in ("groq", "gemini"):
        return chosen
    if chosen == "google":
        return "gemini"
    if not GROQ_API_KEY and GEMINI_API_KEY:
        return "gemini"
    return "groq"


def _find_uvx() -> str | None:
    """Find uvx on PATH or next to the running Python (inside the venv)."""

    found = shutil.which("uvx")
    if found:
        return found

    scripts_dir = Path(sys.executable).parent
    for name in ("uvx", "uvx.exe"):
        candidate = scripts_dir / name
        if candidate.is_file():
            return str(candidate)

    return None


UVX_COMMAND = _find_uvx() or "uvx"


def _require_env(name: str, value: str | None) -> str:
    """Return an environment value or raise a readable setup error."""

    if not value:
        raise RuntimeError(
            f"{name} is missing. "
            f"Add {name}=your_key to the project .env file "
            f"(or to the host's environment variables when deployed)."
        )

    return value


def _subprocess_env(**updates: str | None) -> dict[str, str]:
    """
    Preserve the current Windows/Conda environment and add MCP API keys.
    """

    env = os.environ.copy()

    for key, value in updates.items():
        if value:
            env[key] = value

    return env


# =========================================================
# LLM
# =========================================================

DEFAULT_MAX_TOKENS = int(
    os.getenv("LLM_MAX_TOKENS") or os.getenv("GROQ_MAX_TOKENS") or "1000"
)

# One client per reply-size limit, created on first use so the server
# can start without keys.
_llms: dict[int, BaseChatModel] = {}


def _make_groq(max_tokens: int) -> BaseChatModel:
    from langchain_groq import ChatGroq

    options: dict[str, Any] = {}
    if "gpt-oss" in GROQ_MODEL:
        # Low reasoning keeps token use inside Groq's free-tier limits.
        options["reasoning_effort"] = "low"
        options["reasoning_format"] = "hidden"

    return ChatGroq(
        model=GROQ_MODEL,
        api_key=_require_env("GROQ_API_KEY", GROQ_API_KEY),
        # Groq's free tier allows about 8,000 tokens per minute. Capping the
        # reply size and retrying on 429 lets a full plan fit in that budget.
        max_tokens=max_tokens,
        # Few retries: a daily-limit error will not clear by waiting, and
        # llm_invoke switches to the other provider instead.
        max_retries=2,
        request_timeout=60,
        **options,
    )


def _make_gemini(max_tokens: int) -> BaseChatModel:
    from langchain_google_genai import ChatGoogleGenerativeAI

    return ChatGoogleGenerativeAI(
        model=GEMINI_MODEL,
        api_key=_require_env("GEMINI_API_KEY", GEMINI_API_KEY),
        # Gemini models may "think" before answering, and that thinking
        # counts against the reply limit, so give them extra room.
        max_output_tokens=max_tokens * 3,
        max_retries=1,
        timeout=60,
    )


def _has_key(provider: str) -> bool:
    return bool(GEMINI_API_KEY if provider == "gemini" else GROQ_API_KEY)


def get_llm(
    max_tokens: int | None = None,
    provider: str | None = None,
) -> BaseChatModel:
    """Return the chat model for a provider (default: the configured one)."""

    provider = provider or get_llm_provider()
    size = max_tokens or DEFAULT_MAX_TOKENS
    key = (provider, size)
    if key not in _llms:
        maker = _make_gemini if provider == "gemini" else _make_groq
        _llms[key] = maker(size)
    return _llms[key]


# Provider -> time until which it is skipped after hitting a usage limit.
_limited_until: dict[str, float] = {}


def _is_limit_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(
        marker in text
        for marker in (
            "error code: 429",
            "429 resource_exhausted",
            "resource_exhausted",
            "rate_limit",
            "rate limit",
            "quota",
        )
    )


def _limit_cooldown(exc: Exception) -> float:
    """Daily limits last hours; per-minute limits clear quickly."""

    text = str(exc).lower().replace(" ", "")
    if "perday" in text or "requests_per_day" in text or "(rpd)" in text:
        return 3600.0
    return 60.0


def _providers_in_order() -> list[str]:
    primary = get_llm_provider()
    order = [primary]
    backup = "groq" if primary == "gemini" else "gemini"
    if _has_key(backup):
        order.append(backup)

    now = time.time()
    ready = [p for p in order if _limited_until.get(p, 0) <= now]
    resting = [p for p in order if _limited_until.get(p, 0) > now]
    return ready + resting


def llm_invoke(messages: Any, max_tokens: int | None = None) -> AIMessage:
    """
    Call the model and always return plain-text content.

    If the provider is at its usage limit and the other provider has a key,
    switch to it, and skip the limited one for a while.
    (Gemini can return its answer as a list of parts.)
    """

    order = _providers_in_order()
    for index, provider in enumerate(order):
        try:
            response = get_llm(max_tokens, provider).invoke(messages)
        except Exception as exc:
            is_last = index == len(order) - 1
            if is_last or not _is_limit_error(exc):
                raise
            _limited_until[provider] = time.time() + _limit_cooldown(exc)
            print(
                f"LLM: {provider} is at its usage limit; "
                f"switching to {order[index + 1]}.",
                flush=True,
            )
            continue

        text = getattr(response, "text", None)
        if text is None:
            text = response.content
        return AIMessage(content=str(text or ""))

    raise RuntimeError("No AI provider is configured.")


# =========================================================
# MCP client
# =========================================================

client = MultiServerMCPClient(
    {
        "tavily": {
            "transport": "streamable_http",
            "url": (
                "https://mcp.tavily.com/mcp/"
                f"?tavilyApiKey={TAVILY_API_KEY or ''}"
            ),
        },

        "aviationstack": {
            "transport": "stdio",
            "command": UVX_COMMAND,
            "args": [
                "aviationstack-mcp",
            ],
            "env": _subprocess_env(
                AVIATION_STACK_API_KEY=AVIATION_STACK_API_KEY,
            ),
        },

        "weather": {
            "transport": "stdio",

            # Uses the Python executable of the running app (the venv).
            "command": sys.executable,

            # Uses the weather server inside the current project folder.
            "args": [
                str(WEATHER_SERVER_PATH),
            ],

            "env": _subprocess_env(
                OPENWEATHER_API_KEY=OPENWEATHER_API_KEY,
            ),
        },
    }
)


def _check_server(server_name: str) -> None:
    """Raise a readable error when a server's key or program is missing."""

    if server_name == "tavily":
        _require_env(
            "TAVILY_API_KEY",
            TAVILY_API_KEY,
        )

    elif server_name == "aviationstack":
        _require_env(
            "AVIATION_STACK_API_KEY",
            AVIATION_STACK_API_KEY,
        )

        if _find_uvx() is None:
            raise RuntimeError(
                "uvx was not found. Run `pip install -r requirements.txt` "
                "(it installs uv), then check with `uvx --version`."
            )

    elif server_name == "weather":
        _require_env(
            "OPENWEATHER_API_KEY",
            OPENWEATHER_API_KEY,
        )

        if not WEATHER_SERVER_PATH.is_file():
            raise FileNotFoundError(
                f"Weather MCP server not found: "
                f"{WEATHER_SERVER_PATH}"
            )


async def call_mcp_tools(
    server_name: str,
    calls: list[tuple[str, dict[str, Any]]],
) -> list[Any]:
    """
    Run one or more tools on one MCP server over a single connection.

    Opening one session (instead of one to list tools plus one per call)
    starts each local server once, which matters on small hosts. The whole
    exchange is limited to MCP_TIMEOUT seconds.
    """

    _check_server(server_name)

    async def run() -> list[Any]:
        async with client.session(server_name) as session:
            tools = {
                tool.name: tool
                for tool in await load_mcp_tools(session)
            }
            results = []
            for tool_name, tool_args in calls:
                tool = tools.get(tool_name)
                if tool is None:
                    available = ", ".join(sorted(tools)) or "none"
                    raise RuntimeError(
                        f"MCP tool '{tool_name}' was not found on server "
                        f"'{server_name}'. Available tools: {available}"
                    )
                results.append(await tool.ainvoke(tool_args))
            return results

    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        return await asyncio.wait_for(run(), timeout=MCP_TIMEOUT)
    except Exception as exc:
        # The MCP client can wrap the cancellation in an ExceptionGroup,
        # so decide by elapsed time whether this was the time limit.
        if loop.time() - started >= MCP_TIMEOUT * 0.95:
            raise TimeoutError(
                f"The {server_name} tool did not answer within "
                f"{MCP_TIMEOUT:g} seconds."
            ) from exc
        raise


# =========================================================
# MCP connection test
# =========================================================

async def get_all_tools() -> None:
    """
    Test every MCP server independently.

    One failed server will not stop the remaining tests.
    """

    for server_name in (
        "tavily",
        "aviationstack",
        "weather",
    ):
        try:
            tools = await client.get_tools(
                server_name=server_name,
            )

            tool_names = (
                ", ".join(
                    tool.name
                    for tool in tools
                )
                or "no tools"
            )

            print(
                f"{server_name}: OK -> {tool_names}"
            )

        except Exception as exc:
            print(
                f"{server_name}: FAILED -> "
                f"{type(exc).__name__}: {exc}"
            )


# =========================================================
# Tavily MCP
# =========================================================

async def tavily_mcp_search(query: str):
    results = await call_mcp_tools(
        "tavily",
        [("tavily_search", {"query": query})],
    )
    return results[0]


# =========================================================
# AviationStack MCP (optional, see USE_AVIATIONSTACK)
# =========================================================

async def aviation_mcp_calls(tool_names: list[str]) -> list[Any]:
    return await call_mcp_tools(
        "aviationstack",
        [(name, {}) for name in tool_names],
    )


async def aviation_mcp_call(
    tool_name: str,
    tool_args: dict[str, Any] | None = None,
):
    results = await call_mcp_tools(
        "aviationstack",
        [(tool_name, tool_args or {})],
    )
    return results[0]


# =========================================================
# Weather MCP
# =========================================================

async def weather_and_forecast_mcp(city: str) -> tuple[Any, Any]:
    """Current weather and forecast from one weather-server session."""

    current, forecast = await call_mcp_tools(
        "weather",
        [
            ("get_current_weather", {"city": city}),
            ("get_forecast", {"city": city}),
        ],
    )
    return current, forecast


async def weather_mcp_search(city: str):
    return (await weather_and_forecast_mcp(city))[0]


async def forecast_mcp_search(city: str):
    return (await weather_and_forecast_mcp(city))[1]


# =========================================================
# Destination extractor
# =========================================================

def extract_destination(query: str) -> str:
    prompt = f"""
Extract only the destination city or country from the travel request.

Travel request:
{query}

Return only the destination name.
Do not add any explanation.
"""

    response = llm_invoke(prompt, max_tokens=200)

    destination = str(
        response.content
    ).strip()

    if not destination:
        raise ValueError(
            "The destination could not be extracted."
        )

    return destination