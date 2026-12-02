import json
from types import SimpleNamespace

from agent_memory.core import Memory, parse_command
from agent_memory.prompt import GRILL_ME_INSTRUCTIONS, MEMORY_INSTRUCTIONS
from agent_memory.tools import MEMORY_TOOL, MEMORY_TOOL_NAME, MEMORY_TOOLS, call_tool


def wrap(target, memory: Memory, **options):
    """Give a supported SDK long-term memory with one call."""
    if isinstance(target, type) and callable(getattr(target, "create", None)):
        return wrap_agent(target, memory, **options)
    if hasattr(target, "chat"):
        return MemoryEnhancedOpenAI(target, memory)
    if callable(getattr(target, "send", None)):
        return MemoryEnhancedCursor(target, memory)
    raise ValueError(
        "unsupported target: pass an OpenAI-style client, the cursor_sdk "
        "Agent class, or a created agent"
    )


def memory_custom_tools(memory: Memory) -> dict:
    """The memory tool as a Cursor CustomTool."""
    from cursor_sdk import CustomTool

    def execute(args, context=None):
        return call_tool(memory, MEMORY_TOOL_NAME, dict(args or {}))

    spec = MEMORY_TOOL["function"]
    return {
        MEMORY_TOOL_NAME: CustomTool(
            description=spec["description"],
            input_schema=spec["parameters"],
            execute=execute,
        )
    }


def wrap_agent(agent_cls, memory: Memory, *, cwd=".", custom_tools=None, **options):
    """Create a Cursor agent with memory."""
    from cursor_sdk import LocalAgentOptions

    tools = {**memory_custom_tools(memory), **dict(custom_tools or {})}
    local = options.pop("local", None)
    if local is None:
        local = LocalAgentOptions(cwd=cwd, custom_tools=tools)
    else:
        local.custom_tools = {**tools, **dict(local.custom_tools or {})}
    return MemoryEnhancedCursor(agent_cls.create(local=local, **options), memory)


class MemoryEnhancedCursor:
    """Wraps a Cursor agent so every send() carries instructions and MEMORY STATE."""

    def __init__(self, agent, memory: Memory) -> None:
        self.agent = agent
        self.memory = memory

    def send(self, message, *args, **kwargs):
        system, user = self.memory.messages(str(message))
        prompt = f"{system['content']}\n\n{user['content']}"
        return self.agent.send(prompt, *args, **kwargs)

    def __enter__(self):
        self.agent.__enter__()
        return self

    def __exit__(self, *args):
        return self.agent.__exit__(*args)

    def __getattr__(self, name):
        return getattr(self.agent, name)


class MemoryEnhancedOpenAI:
    """Drop-in wrapper around an OpenAI-compatible client."""

    def __init__(self, client, memory: Memory) -> None:
        self.client = client
        self.memory = memory
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self.create)
        )

    def create(self, messages, tools=None, **kwargs):
        current_prompt = ""
        kind = None
        for message in reversed(messages):
            if isinstance(message, dict) and message.get("role") == "user":
                if isinstance(message.get("content"), str):
                    current_prompt = message["content"]
                    kind, _ = parse_command(current_prompt)
                    self.memory.capture_prompt(current_prompt)
                break
        system_prompt = (
            f"{MEMORY_INSTRUCTIONS}\n\n{GRILL_ME_INSTRUCTIONS}"
            if kind == "grill_me"
            else MEMORY_INSTRUCTIONS
        )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "system", "content": ""},
            *messages,
        ]
        tools = MEMORY_TOOLS + list(tools or [])
        if kwargs.get("stream"):
            return self._stream(messages, tools, kwargs, current_prompt)

        while True:
            self._refresh_state(messages, current_prompt)
            response = self.client.chat.completions.create(
                messages=messages,
                tools=tools,
                **kwargs,
            )
            message = response.choices[0].message
            calls = message.tool_calls or []
            if not calls:
                return response
            if any(call.function.name != MEMORY_TOOL_NAME for call in calls):
                for call in calls:
                    if call.function.name == MEMORY_TOOL_NAME:
                        result = call_tool(
                            self.memory,
                            call.function.name,
                            json.loads(call.function.arguments),
                        )
                        try:
                            call.output = result
                        except Exception:
                            pass
                return response
            messages.append(message)
            for call in calls:
                result = call_tool(
                    self.memory,
                    call.function.name,
                    json.loads(call.function.arguments),
                )
                messages.append(
                    {"role": "tool", "tool_call_id": call.id, "content": result}
                )

    def _refresh_state(self, messages, question=""):
        packet = self.memory.render_packet(question)
        messages[1] = {
            "role": "system",
            "content": f"MEMORY STATE\n{packet}" if packet else "MEMORY STATE\n(empty)",
        }

    def _stream(self, messages, tools, kwargs, question=""):
        while True:
            self._refresh_state(messages, question)
            stream = self.client.chat.completions.create(
                messages=messages,
                tools=tools,
                **kwargs,
            )
            calls = []
            for chunk in stream:
                yield chunk
                delta = chunk.choices[0].delta if chunk.choices else None
                if delta is not None and delta.tool_calls:
                    for piece in delta.tool_calls:
                        while len(calls) <= piece.index:
                            calls.append({"id": "", "name": "", "arguments": ""})
                        call = calls[piece.index]
                        if piece.id:
                            call["id"] = piece.id
                        if piece.function.name:
                            call["name"] = piece.function.name
                        if piece.function.arguments:
                            call["arguments"] += piece.function.arguments

            if not calls:
                return
            if any(call["name"] != MEMORY_TOOL_NAME for call in calls):
                for call in calls:
                    if call["name"] == MEMORY_TOOL_NAME:
                        call_tool(
                            self.memory,
                            call["name"],
                            json.loads(call["arguments"]),
                        )
                return
            messages.append(
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": call["id"],
                            "type": "function",
                            "function": {
                                "name": call["name"],
                                "arguments": call["arguments"],
                            },
                        }
                        for call in calls
                    ],
                }
            )
            for call in calls:
                result = call_tool(
                    self.memory,
                    call["name"],
                    json.loads(call["arguments"]),
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": result,
                    }
                )
