"""Layer 3 of the stack: the HARNESS.

    prompt  -> one instruction
    context -> one window
    harness -> ONE EXECUTION   <- this file
    loop    -> the harness, but it runs on a timer and feeds itself

A harness is what most people already have: an agent, some tools, a step limit.
It runs once and then waits for a human to type the next thing. The Loop layer
(graph.py) is what replaces that waiting human.

Keeping this small and separate is the point: you should be able to see, in one
file, exactly where "agentic" ends and "loop" begins.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from openai import OpenAI

from loopengine.config import LoopSpec
from loopengine.tools import Toolbelt
from loopengine.trace import Trace


@dataclass
class HarnessResult:
    text: str
    steps: int
    tool_calls: list[dict] = field(default_factory=list)
    stopped_because: str = "finished"
    transcript: list[dict] = field(default_factory=list)


class Harness:
    """One agent, one set of tools, one bounded execution."""

    def __init__(self, client: OpenAI, spec: LoopSpec, trace: Trace):
        self.client = client
        self.spec = spec
        self.trace = trace

    def run(
        self,
        *,
        model: str,
        role: str,
        system: str,
        user: str,
        toolbelt: Toolbelt | None = None,
        max_steps: int = 24,
        response_schema: dict | None = None,
    ) -> HarnessResult:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        tools = toolbelt.schemas() if toolbelt else None
        calls: list[dict] = []

        for step in range(1, max_steps + 1):
            kwargs: dict[str, Any] = {"model": model, "messages": messages}
            if tools:
                kwargs["tools"] = tools
                kwargs["tool_choice"] = "auto"
            if response_schema and not tools:
                kwargs["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "verdict",
                        "strict": True,
                        "schema": response_schema,
                    },
                }

            response = self.client.chat.completions.create(**kwargs)
            usage = response.usage
            self.trace.record_llm(
                model=model,
                role=role,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                usd=self.spec.cost_of(model, usage.prompt_tokens, usage.completion_tokens),
                step=step,
            )

            message = response.choices[0].message
            messages.append(message.model_dump(exclude_none=True))

            if not message.tool_calls:
                return HarnessResult(
                    text=message.content or "",
                    steps=step,
                    tool_calls=calls,
                    transcript=messages,
                )

            # Budget is checked between steps, not just between turns -- an
            # agent stuck in a tool spiral must be stoppable mid-execution.
            if self.trace.ledger.usd >= self.spec.stop.budget_usd:
                return HarnessResult(
                    text="", steps=step, tool_calls=calls,
                    stopped_because="budget_exhausted", transcript=messages,
                )

            for tool_call in message.tool_calls:
                name = tool_call.function.name
                try:
                    args = json.loads(tool_call.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}

                assert toolbelt is not None
                result = toolbelt.call(name, args)
                calls.append({"tool": name, "args": args, "result_preview": result[:200]})
                self.trace.emit(
                    "tool_call",
                    role=role,
                    tool=name,
                    args={k: (v[:120] if isinstance(v, str) else v) for k, v in args.items()},
                    refused=result.startswith("REFUSED"),
                    result_preview=result[:300],
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "content": result,
                    }
                )

            if toolbelt and toolbelt.calls >= self.spec.guardrails.max_tool_calls_per_attempt:
                return HarnessResult(
                    text="", steps=step, tool_calls=calls,
                    stopped_because="tool_call_cap", transcript=messages,
                )

        return HarnessResult(
            text="", steps=max_steps, tool_calls=calls,
            stopped_because="max_steps", transcript=messages,
        )

    def structured(
        self, *, model: str, role: str, system: str, user: str, schema: dict
    ) -> dict:
        """A single call that must return JSON matching `schema`."""
        result = self.run(
            model=model, role=role, system=system, user=user,
            max_steps=1, response_schema=schema,
        )
        try:
            return json.loads(result.text)
        except json.JSONDecodeError:
            return {}
