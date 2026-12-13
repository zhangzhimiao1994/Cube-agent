"""Single-choice, private Chat Completions assembly for DeepSeek."""

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

from openai import AsyncStream
from openai.types.chat import ChatCompletionChunk

from agent_hub.models.types import RejectedOutputReason


class DeepSeekBuffer:
    def __init__(self) -> None:
        self.error: RejectedOutputReason | None = None
        self._done = False
        self._first: ChatCompletionChunk | None = None
        self._usage: object | None = None
        self._finish: str | None = None
        self._content: list[str] = []
        self._reasoning: list[str] = []
        self._refusal: str | None = None
        self._calls: list[SimpleNamespace] = []
        self._arguments: list[list[str]] = []

    async def chunks(self, stream: AsyncStream[Any]) -> AsyncIterator[ChatCompletionChunk]:
        # SDK 2.x consumes [DONE] and silently treats premature EOF the same.
        # Observe its decoded events on this instance only, without parsing SSE
        # or bypassing the SDK's error and ChatCompletionChunk handling.
        events = stream._iter_events

        async def observed() -> AsyncIterator[Any]:
            async for event in events():
                if event.data == "[DONE]":
                    self._done = True
                yield event

        stream._iter_events = observed  # type: ignore[method-assign]
        try:
            async for chunk in stream:
                if not isinstance(chunk, ChatCompletionChunk):
                    self.error = "usage_invalid" if self._usage is not None else "invalid_output"
                    continue
                yield chunk
        finally:
            del stream._iter_events

    def add(self, chunk: ChatCompletionChunk) -> None:
        # Usage closes the response. A second bill or any further delta
        # invalidates even a previously plausible total.
        if self._usage is not None:
            self.error = "usage_invalid"
            return
        if self._first is None:
            self._first = chunk
        if (not getattr(chunk, "id", None) or chunk.id != self._first.id
                or not getattr(chunk, "model", None) or chunk.model != self._first.model):
            self.error = "usage_invalid" if chunk.usage is not None else "invalid_output"
            return
        if chunk.usage is not None:
            self._usage = chunk.usage
        if self.error:
            return
        if (getattr(chunk, "object", None) != "chat.completion.chunk"
                or not isinstance(getattr(chunk, "choices", None), list)):
            self.error = "invalid_output"
            return
        if not chunk.choices and chunk.usage is not None:
            return
        if (self._finish is not None or len(chunk.choices) != 1
                or getattr(chunk.choices[0], "index", None) != 0):
            self.error = "invalid_output"
            return
        choice = chunk.choices[0]
        delta = getattr(choice, "delta", None)
        if (delta is None or getattr(delta, "role", "") not in (None, "assistant")
                or delta.function_call is not None):
            self.error = "invalid_output"
            return
        self._finish = choice.finish_reason
        if delta.refusal is not None:
            self._refusal = delta.refusal
        for parts, part in ((self._content, delta.content),
                            (self._reasoning, getattr(delta, "reasoning_content", None))):
            if part is not None:
                if not isinstance(part, str):
                    self.error = "invalid_output"
                    return
                parts.append(part)
        for tool in delta.tool_calls or ():
            i = getattr(tool, "index", None)
            fn = getattr(tool, "function", None)
            if type(i) is not int or not 0 <= i <= len(self._calls) or fn is None:
                self.error = "invalid_tool"
                return
            if i == len(self._calls):
                if (tool.type != "function" or not tool.id or not fn.name
                        or any(previous.id == tool.id for previous in self._calls)):
                    self.error = "invalid_tool"
                    return
                self._calls.append(SimpleNamespace(
                    id=tool.id, type=tool.type, function=SimpleNamespace(name=fn.name),
                ))
                self._arguments.append([])
            elif tool.id is not None or fn.name is not None or tool.type not in (None, "function"):
                self.error = "invalid_tool"
                return
            if fn.arguments is not None:
                if not isinstance(fn.arguments, str):
                    self.error = "invalid_tool"
                    return
                self._arguments[i].append(fn.arguments)

    def finish(self) -> tuple[object, RejectedOutputReason | None]:
        first = self._first
        text = "".join(self._content) if self._content else None
        if not self.error:
            if not self._done or self._finish is None or self._usage is None:
                self.error = "incomplete"
            elif self._finish not in ("length", "content_filter") and self._refusal is None:
                if self._finish not in ("stop", "tool_calls"):
                    self.error = "invalid_output"
                elif bool(self._calls) != (self._finish == "tool_calls"):
                    self.error = "invalid_tool"
                elif not self._calls and not (text and text.strip()):
                    self.error = "invalid_output"
        if self.error or first is None:
            return SimpleNamespace(usage=self._usage), self.error
        for call, arguments in zip(self._calls, self._arguments, strict=True):
            call.function.arguments = "".join(arguments)
        message = SimpleNamespace(
            role="assistant", content=text, tool_calls=self._calls, refusal=self._refusal,
            reasoning_content="".join(self._reasoning) if self._reasoning else None,
        )
        return SimpleNamespace(
            id=first.id, model=first.model, created=getattr(first, "created", None),
            system_fingerprint=first.system_fingerprint, usage=self._usage,
            choices=[SimpleNamespace(message=message, finish_reason=self._finish)],
        ), None
