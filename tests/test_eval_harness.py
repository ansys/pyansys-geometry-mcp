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

"""Offline tests for the LLM evaluation harness (no Azure OpenAI access needed)."""

from types import SimpleNamespace

from .eval._harness import NO_TOOL, AzureConfig, CaseResult, run_once
from .eval.checks import expect_tool

_CONFIG = AzureConfig(
    endpoint="https://example.invalid",
    api_key="key",
    deployment="secret-deployment",
    api_version="2024-10-21",
    temperature=None,
    max_concurrency=1,
)


def _client_returning(message, finish_reason="stop"):
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason=finish_reason)],
    )

    async def create(**_):
        return response

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


async def test_declined_tool_call_keeps_model_explanation():
    message = SimpleNamespace(
        tool_calls=None,
        content="Which selection builder should I use? I don't have a handle yet.",
        refusal=None,
    )

    attempt = await run_once(
        _client_returning(message), _CONFIG, "prompt", expect_tool("select_entities", {})
    )

    assert attempt.outcome == NO_TOOL
    assert attempt.text == message.content
    assert attempt.finish_reason == "stop"
    summary = CaseResult(case_id="c", prompt="p", attempts=[attempt]).summary()
    assert "don't have a handle" in summary
