"""Where completions come from: a local Hugging Face model, or the router.

`HFPolicy` loads a base model (and optionally a LoRA adapter) with
transformers on the best device: CUDA, then Apple MPS, then CPU. Prompts
are formatted with the tokenizer's chat template when it has one, exactly
as training formats them (`format_prompt`).

`RouterPolicy` sends each prompt through Conductor's model router. With
`openai_compat` and a vLLM server that has the LoRA adapter loaded, this is
the serving path (docs/rl.md): no transformers needed on the client.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Protocol

from conductor.config import Settings
from conductor.messages import Message, ModelRequest


@dataclass(frozen=True)
class Completion:
    text: str
    prompt_tokens: int
    completion_tokens: int


class Policy(Protocol):
    provider: str
    model: str
    adapter: str | None

    def generate(self, prompt: str, samples: int, seed: int) -> list[Completion]: ...


def detect_device() -> str:
    import torch

    if torch.cuda.is_available():
        return "cuda"
    if torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def format_prompt(tokenizer: Any, text: str) -> str:
    if getattr(tokenizer, "chat_template", None):
        return str(
            tokenizer.apply_chat_template(
                [{"role": "user", "content": text}], tokenize=False, add_generation_prompt=True
            )
        )
    return text


class HFPolicy:
    provider = "hf"

    def __init__(
        self,
        model_id: str,
        *,
        adapter: str | None = None,
        device: str | None = None,
        max_new_tokens: int = 256,
        temperature: float = 0.8,
    ) -> None:
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.model = model_id
        self.adapter = adapter
        self.device = device or detect_device()
        self.max_new_tokens = max_new_tokens
        self.temperature = temperature
        self.tokenizer = AutoTokenizer.from_pretrained(model_id)
        if self.tokenizer.pad_token is None:
            self.tokenizer.pad_token = self.tokenizer.eos_token
        dtype = torch.bfloat16 if self.device == "cuda" else torch.float32
        network = AutoModelForCausalLM.from_pretrained(model_id, dtype=dtype)
        if adapter:
            from peft import PeftModel

            network = PeftModel.from_pretrained(network, adapter)
        self._network = network.to(self.device).eval()
        self._torch = torch

    def generate(self, prompt: str, samples: int, seed: int) -> list[Completion]:
        text = format_prompt(self.tokenizer, prompt)
        encoded = self.tokenizer(text, return_tensors="pt").to(self.device)
        width = int(encoded["input_ids"].shape[1])
        self._torch.manual_seed(seed)
        with self._torch.no_grad():
            output = self._network.generate(
                **encoded,
                do_sample=True,
                temperature=self.temperature,
                max_new_tokens=self.max_new_tokens,
                num_return_sequences=samples,
                pad_token_id=self.tokenizer.pad_token_id,
            )
        completions = []
        for row in output:
            generated = row[width:]
            pad = self.tokenizer.pad_token_id
            count = int((generated != pad).sum()) if pad is not None else len(generated)
            completions.append(
                Completion(
                    text=self.tokenizer.decode(generated, skip_special_tokens=True),
                    prompt_tokens=width,
                    completion_tokens=count,
                )
            )
        return completions


class RouterPolicy:
    """Completions through the model router, e.g. openai_compat in front of vLLM."""

    def __init__(
        self,
        settings: Settings,
        *,
        adapter: str | None = None,
        max_new_tokens: int = 256,
        temperature: float = 0.8,
    ) -> None:
        from conductor.models.router import build_provider

        self.provider = settings.provider
        self.model = settings.model
        self.adapter = adapter
        self.settings = settings
        self.max_new_tokens = max_new_tokens
        self.temperature = temperature
        self._router = build_provider(settings)

    def generate(self, prompt: str, samples: int, seed: int) -> list[Completion]:
        request = ModelRequest(
            provider=self.provider,
            model=self.model,
            system="",
            messages=(Message(role="user", content=prompt),),
            tools=(),
            temperature=self.temperature,
            max_output_tokens=self.max_new_tokens,
            thinking="disabled",
            effort="low",
            base_url=self.settings.base_url,
        )
        out = []
        for index in range(samples):
            response = self._router.complete(replace(request, cache_salt=f"rl:{seed}:{index}"))
            out.append(
                Completion(
                    text=response.content,
                    prompt_tokens=response.input_tokens,
                    completion_tokens=response.output_tokens,
                )
            )
        return out

    def close(self) -> None:
        closer = getattr(self._router, "close", None)
        if callable(closer):
            closer()
