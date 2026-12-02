# Agent Memory + Cursor SDK

`agent-memory cursor install` wrote:

- `.cursor/mcp.json` — `agent-memory` MCP server
- `.cursor/hooks.json` — explicit command capture and subagent handoffs
- `.cursor/commands/agent_memory_*.md` — `/agent_memory_goal`, `/agent_memory_guardrail`, `/agent_memory_save`, `/agent_memory_grill_me`

## Local SDK (opt-in for MCP)

```python
from dotenv import load_dotenv
from cursor_sdk import Agent, LocalAgentOptions

load_dotenv()

with Agent.create(
    model="composer-2.5",
    local=LocalAgentOptions(
        cwd=".",
        setting_sources=["project"],
    ),
) as agent:
    result = agent.send("Goal: Fix duplicate checkout writes").wait()
    print(result.result)
```
