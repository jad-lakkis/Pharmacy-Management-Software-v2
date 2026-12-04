"""AI assistant: a chat agent that works inside the pharmacy app as the signed-in user.

Layout (same as the ai-agent repository):
    agent.py   the loop that talks to OpenAI and runs tools
    tools.py   the tools, each one tagged with who may use it
    config.py  model name and the .env file
"""

from .agent import AgentReply, agent_status, describe_error, run_agent
from .config import load_env
from .tools import TOOLS, available_tools, run_tool, tool_declarations

__all__ = [
    "AgentReply", "TOOLS", "agent_status", "available_tools", "describe_error",
    "load_env", "run_agent", "run_tool", "tool_declarations",
]
