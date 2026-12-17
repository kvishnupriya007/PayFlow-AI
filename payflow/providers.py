"""Every AI model PayFlow can use. They all speak the same chat format, so adding one is one line."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    base_url: str
    note: str
    needs_key: bool = True
    asks_url: bool = False
    default_model: str = ""
    sends_temperature: bool = True


PROVIDERS: dict[str, Provider] = {
    p.id: p
    for p in (
        Provider("groq", "Groq", "https://api.groq.com/openai/v1", "Very fast, with a free tier", default_model="openai/gpt-oss-120b"),
        Provider("gemini", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "Free tier from Google AI Studio", default_model="gemini-3.6-flash"),
        Provider("ollama", "Ollama", "http://localhost:11434/v1", "Runs on your own computer, free and private", needs_key=False, asks_url=True),
        Provider("lmstudio", "LM Studio", "http://localhost:1234/v1", "Runs on your own computer, free and private", needs_key=False, asks_url=True),
        Provider("openai", "OpenAI", "https://api.openai.com/v1", "GPT models", sends_temperature=False),
        Provider("anthropic", "Anthropic Claude", "https://api.anthropic.com/v1", "Claude models", sends_temperature=False),
        Provider("azure", "Azure OpenAI", "", "Models in your own Azure account", asks_url=True, sends_temperature=False),
        Provider("mistral", "Mistral", "https://api.mistral.ai/v1", "European models"),
        Provider("deepseek", "DeepSeek", "https://api.deepseek.com/v1", "Low-cost models"),
        Provider("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", "One key for hundreds of models"),
        Provider("xai", "xAI Grok", "https://api.x.ai/v1", "Grok models"),
        Provider("together", "Together AI", "https://api.together.xyz/v1", "Open models in the cloud"),
        Provider("custom", "Any other service", "", "Anything that follows the OpenAI chat format", needs_key=False, asks_url=True, sends_temperature=False),
    )
}
AZURE_HOSTS = (".openai.azure.com", ".cognitiveservices.azure.com", ".services.ai.azure.com")
