"""Request bodies. Unsupported OpenAI features are rejected, never silently ignored."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_TEXT = 400_000


class TextPart(BaseModel):
    type: Literal["text"]
    text: str = Field(max_length=MAX_TEXT)


class ChatMessage(BaseModel):
    role: Literal["system", "developer", "user", "assistant"]
    content: str | list[TextPart]

    @field_validator("content")
    @classmethod
    def _bounded(cls, value: str | list[TextPart]) -> str | list[TextPart]:
        if isinstance(value, str) and len(value) > MAX_TEXT:
            raise ValueError(f"content is longer than {MAX_TEXT} characters")
        return value

    def flat(self) -> dict[str, str]:
        text = self.content if isinstance(self.content, str) else "\n".join(
            p.text for p in self.content)
        return {"role": "system" if self.role == "developer" else self.role, "content": text}


class StreamOptions(BaseModel):
    include_usage: bool = False


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    model: str | None = Field(default=None, max_length=200)
    messages: list[ChatMessage] = Field(min_length=1, max_length=1000)
    stream: bool = False
    stream_options: StreamOptions | None = None

    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, gt=0, le=1)
    max_tokens: int | None = Field(default=None, ge=1, le=131_072)
    max_completion_tokens: int | None = Field(default=None, ge=1, le=131_072)
    presence_penalty: float = Field(default=0, ge=-2, le=2)
    frequency_penalty: float = Field(default=0, ge=-2, le=2)
    stop: str | list[str] | None = None
    seed: int | None = Field(default=None, ge=0, le=2**32 - 1)
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] | None = None

    # llama.cpp samplers and this server's extensions
    top_k: int | None = Field(default=None, ge=0, le=1000)
    min_p: float | None = Field(default=None, ge=0, le=1)
    repeat_penalty: float | None = Field(default=None, ge=0.5, le=2)
    truncation: Literal["auto", "disabled"] = "disabled"

    # Accepted only at the value that means "off"
    n: int | None = None
    tools: list[Any] | None = None
    functions: list[Any] | None = None
    logprobs: bool | None = None
    response_format: dict[str, Any] | None = None

    @field_validator("stop")
    @classmethod
    def _stops(cls, value: str | list[str] | None) -> str | list[str] | None:
        stops = [value] if isinstance(value, str) else value or []
        if len(stops) > 8 or any(len(s) > 200 for s in stops):
            raise ValueError("at most 8 stop strings of 200 characters each")
        return value

    @model_validator(mode="after")
    def _supported(self) -> ChatCompletionRequest:
        if self.n not in (None, 1):
            raise ValueError("n > 1 is not supported")
        if self.tools or self.functions:
            raise ValueError("tool calling is not supported")
        if self.logprobs:
            raise ValueError("logprobs are not supported")
        if self.response_format and self.response_format.get("type") != "text":
            raise ValueError("only response_format {'type': 'text'} is supported")
        if not any(m.role == "user" for m in self.messages):
            raise ValueError("messages must include at least one user message")
        return self


class NewKey(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    role: Literal["admin", "user"] = "user"


class NewConversation(BaseModel):
    title: str = Field(default="New chat", min_length=1, max_length=200)
    system_prompt: str = Field(default="", max_length=20_000)


class EditConversation(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    system_prompt: str | None = Field(default=None, max_length=20_000)


class NewMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=MAX_TEXT)
    reasoning: str = Field(default="", max_length=MAX_TEXT)
    meta: dict[str, str | int | float | bool | None] = Field(default_factory=dict, max_length=20)
