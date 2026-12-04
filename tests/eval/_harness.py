# Copyright (C) 2026 Synopsys, Inc. and ANSYS, Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Machinery for evaluating LLM responses to prompts sent through the MCP tools.

The harness sends a prompt to the model and hands the raw response to a
*checker* callable (see ``checks.py``) that scores it as an :class:`Attempt`.
Tool-discoverability is the main use case (did the model call the right tool
with schema-valid arguments?), but a checker can just as well inspect a plain
text answer, so the same machinery works for non-tool-calling evaluations too.

The harness deliberately never raises on a bad model answer: a failed check is
recorded as a failed *attempt* so that a pass rate can be computed over several
repeats of the same prompt.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
import os
from typing import Any

#: Default Azure OpenAI REST API version.
DEFAULT_API_VERSION = "2024-10-21"

SYSTEM_PROMPT = (
    "You are an assistant that drives the Ansys Geometry modeling service through the "
    "tools you have been given. When the user's request can be fulfilled by one of the "
    "tools, call exactly one tool with the arguments it requires. When no tool fits the "
    "request, answer in plain text and do not call any tool."
)

# Attempt outcomes.
CORRECT = "correct"
WRONG_TOOL = "wrong_tool"
NO_TOOL = "no_tool"
UNEXPECTED_TOOL = "unexpected_tool"
INVALID_ARGS = "invalid_args"
ARGS_MISMATCH = "args_mismatch"
TEXT_MISMATCH = "text_mismatch"
API_ERROR = "api_error"

#: Scores a chat-completion message, given the MCP tool schemas keyed by name.
Checker = Callable[[Any, dict[str, dict[str, Any]]], "Attempt"]


class MissingCredentialsError(RuntimeError):
    """Raised when the Azure OpenAI configuration is incomplete."""


@dataclass(frozen=True)
class AzureConfig:
    """Connection settings for the Azure OpenAI deployment under evaluation."""

    endpoint: str
    api_key: str
    deployment: str
    api_version: str
    temperature: float | None
    max_concurrency: int

    @classmethod
    def from_env(cls) -> "AzureConfig":
        """Build the configuration from environment variables.

        Raises
        ------
        MissingCredentialsError
            If the API key or the deployment name is not set.
        """
        api_key = os.environ.get("AZURE_OPENAI_API_KEY", "")
        deployment = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "")
        missing = [
            name
            for name, value in (
                ("AZURE_OPENAI_API_KEY", api_key),
                ("AZURE_OPENAI_DEPLOYMENT", deployment),
            )
            if not value
        ]
        if missing:
            raise MissingCredentialsError(", ".join(missing))

        # Left unset by default: reasoning models reject any value other than 1.
        raw_temperature = os.environ.get("AZURE_OPENAI_TEMPERATURE", "")

        return cls(
            endpoint=os.environ.get("AZURE_OPENAI_ENDPOINT"),
            api_key=api_key,
            deployment=deployment,
            api_version=os.environ.get("AZURE_OPENAI_API_VERSION") or DEFAULT_API_VERSION,
            temperature=float(raw_temperature) if raw_temperature else None,
            max_concurrency=int(os.environ.get("AZURE_OPENAI_MAX_CONCURRENCY") or "4"),
        )


@dataclass
class Attempt:
    """Outcome of a single request to the model, as scored by a :data:`Checker`."""

    outcome: str
    tool_name: str | None = None
    arguments: dict[str, Any] | None = None
    text: str | None = None
    detail: str | None = None
    finish_reason: str | None = None
    refusal: str | None = None

    @property
    def passed(self) -> bool:
        """Whether the checker considered the model's response correct."""
        return self.outcome == CORRECT


@dataclass
class CaseResult:
    """Aggregated outcome of every repeat of a single evaluation case."""

    case_id: str
    prompt: str
    expected: str = ""
    attempts: list[Attempt] = field(default_factory=list)

    @property
    def pass_rate(self) -> float:
        """Fraction of attempts the checker scored as correct."""
        if not self.attempts:
            return 0.0
        return sum(a.passed for a in self.attempts) / len(self.attempts)

    def summary(self) -> str:
        """Human-readable breakdown of the failing attempts."""
        counts: dict[str, int] = {}
        for attempt in self.attempts:
            counts[attempt.outcome] = counts.get(attempt.outcome, 0) + 1
        lines = [f"outcomes: {counts}"]
        for index, attempt in enumerate(self.attempts):
            if attempt.passed:
                continue
            line = (
                f"  attempt {index}: {attempt.outcome} tool={attempt.tool_name!r}"
                f" text={attempt.text!r} detail={attempt.detail}"
                f" finish_reason={attempt.finish_reason}"
            )
            if attempt.refusal:
                line += f" refusal={attempt.refusal!r}"
            lines.append(line)
        return "\n".join(lines)

    def as_dict(self) -> dict[str, Any]:
        """Serialize the result for the JSON report."""
        return {
            "case_id": self.case_id,
            "prompt": self.prompt,
            "expected": self.expected,
            "pass_rate": self.pass_rate,
            "attempts": [
                {
                    "outcome": a.outcome,
                    "tool_name": a.tool_name,
                    "arguments": a.arguments,
                    "text": a.text,
                    "detail": a.detail,
                    "finish_reason": a.finish_reason,
                    "refusal": a.refusal,
                }
                for a in self.attempts
            ],
        }


def to_openai_tools(mcp_tools) -> list[dict[str, Any]]:
    """Convert MCP tool definitions into OpenAI chat-completion tool schemas.

    Parameters
    ----------
    mcp_tools : list[mcp.types.Tool]
        Tools as returned by an MCP client ``list_tools()`` call.

    Returns
    -------
    list[dict]
        Non-strict function tools; strict mode is avoided because the MCP input
        schemas use ``$ref``/``$defs`` and do not forbid additional properties.
    """
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description or "",
                "parameters": tool.inputSchema,
            },
        }
        for tool in mcp_tools
    ]


def schemas_by_name(mcp_tools) -> dict[str, dict[str, Any]]:
    """Map each MCP tool name to its input JSON Schema."""
    return {tool.name: tool.inputSchema for tool in mcp_tools}


def run_metadata(config: AzureConfig | None, repeats: int) -> dict[str, Any]:
    """Describe the run so that reports from different runs can be compared.

    The endpoint and deployment name are deliberately omitted: CI stores them as
    secrets, and the report is uploaded as an unmasked artifact.
    """
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "api_version": config.api_version if config else None,
        "temperature": config.temperature if config else None,
        "repeats": repeats,
    }


async def run_once(
    client,
    config: AzureConfig,
    prompt: str,
    checker: Checker,
    tools: list[dict[str, Any]] | None = None,
    schemas: dict[str, dict[str, Any]] | None = None,
) -> Attempt:
    """Send a single prompt to the model and score the response with ``checker``.

    Parameters
    ----------
    tools
        OpenAI tool schemas to attach to the request, or ``None`` to send a
        plain chat-completion request with no tools available.
    schemas
        MCP input JSON Schemas keyed by tool name, forwarded to ``checker`` for
        argument validation. Only needed by tool-selection checkers.
    """
    request: dict[str, Any] = {
        "model": config.deployment,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    }
    if tools:
        request["tools"] = tools
        request["tool_choice"] = "auto"
    if config.temperature is not None:
        request["temperature"] = config.temperature

    try:
        response = await client.chat.completions.create(**request)
    except Exception as err:  # noqa: BLE001 - transport failures are reported, not raised
        return Attempt(outcome=API_ERROR, detail=f"{type(err).__name__}: {err}")

    choice = response.choices[0]
    message = choice.message
    attempt = checker(message, schemas or {})
    # Checkers only score the response; keep the model's own words and stop reason
    # so a declined or wrong tool call can be explained from the report.
    if attempt.text is None:
        attempt.text = message.content
    attempt.finish_reason = choice.finish_reason
    attempt.refusal = getattr(message, "refusal", None)
    return attempt


async def run_case(
    config: AzureConfig,
    prompt: str,
    checker: Checker,
    repeats: int,
    case_id: str = "",
    expected: str = "",
    tools: list[dict[str, Any]] | None = None,
    schemas: dict[str, dict[str, Any]] | None = None,
) -> CaseResult:
    """Run one prompt ``repeats`` times and aggregate the outcomes."""
    from openai import AsyncAzureOpenAI

    semaphore = asyncio.Semaphore(config.max_concurrency)

    async with AsyncAzureOpenAI(
        azure_endpoint=config.endpoint,
        api_key=config.api_key,
        api_version=config.api_version,
    ) as client:

        async def _attempt() -> Attempt:
            async with semaphore:
                return await run_once(client, config, prompt, checker, tools, schemas)

        attempts = await asyncio.gather(*(_attempt() for _ in range(repeats)))

    return CaseResult(
        case_id=case_id,
        prompt=prompt,
        expected=expected,
        attempts=list(attempts),
    )
