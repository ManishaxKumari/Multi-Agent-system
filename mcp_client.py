import os
import shutil
import sys
from pathlib import Path
from typing import Any

import certifi
from dotenv import load_dotenv
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_mcp_adapters.client import MultiServerMCPClient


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
        max_retries=6,
        request_timeout=90,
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
        max_retries=6,
        timeout=90,
    )


def get_llm(max_tokens: int | None = None) -> BaseChatModel:
    """Return the chat model for the configured provider."""

    size = max_tokens or DEFAULT_MAX_TOKENS
    if size not in _llms:
        maker = _make_gemini if get_llm_provider() == "gemini" else _make_groq
        _llms[size] = maker(size)
    return _llms[size]


def llm_invoke(messages: Any, max_tokens: int | None = None) -> AIMessage:
    """
    Call the model and always return plain-text content.
    (Gemini can return its answer as a list of parts.)
    """

    response = get_llm(max_tokens).invoke(messages)
    text = getattr(response, "text", None)
    if text is None:
        text = response.content
    return AIMessage(content=str(text or ""))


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


async def _get_server_tool(
    server_name: str,
    tool_name: str,
):
    """
    Load one tool from one MCP server.

    This prevents a broken weather or AviationStack server from
    crashing an unrelated Tavily request.
    """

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

    # Important: load only the requested MCP server.
    tools = await client.get_tools(
        server_name=server_name,
    )

    tool = next(
        (
            item
            for item in tools
            if item.name == tool_name
        ),
        None,
    )

    if tool is None:
        available_tools = (
            ", ".join(
                sorted(item.name for item in tools)
            )
            or "none"
        )

        raise RuntimeError(
            f"MCP tool '{tool_name}' was not found "
            f"on server '{server_name}'. "
            f"Available tools: {available_tools}"
        )

    return tool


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
    search_tool = await _get_server_tool(
        "tavily",
        "tavily_search",
    )

    return await search_tool.ainvoke(
        {
            "query": query,
        }
    )


# =========================================================
# AviationStack MCP
# =========================================================

async def aviation_mcp_call(
    tool_name: str,
    tool_args: dict[str, Any] | None = None,
):
    aviation_tool = await _get_server_tool(
        "aviationstack",
        tool_name,
    )

    return await aviation_tool.ainvoke(
        tool_args or {}
    )


# =========================================================
# Weather MCP
# =========================================================

async def weather_mcp_search(city: str):
    weather_tool = await _get_server_tool(
        "weather",
        "get_current_weather",
    )

    return await weather_tool.ainvoke(
        {
            "city": city,
        }
    )


async def forecast_mcp_search(city: str):
    forecast_tool = await _get_server_tool(
        "weather",
        "get_forecast",
    )

    return await forecast_tool.ainvoke(
        {
            "city": city,
        }
    )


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