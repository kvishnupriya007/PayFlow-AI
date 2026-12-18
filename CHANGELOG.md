# Changelog

## 1.0.0, 18 December 2026

First public release.

- AI agent that decides who to remind each day, writes each email from what it remembers about that client, and checks its own work against the ledger
- Long-term memory in Hindsight, kept separate for each client, with a local copy if the cloud is unreachable
- Fraud and memory-poisoning check on every client reply, before the agent learns anything
- Owner approval for every email; Outlook, Gmail, WhatsApp and n8n to send it
- Any AI model: Groq, Gemini, OpenAI, Claude, Azure OpenAI, Mistral, DeepSeek, Grok, OpenRouter, Together AI, Ollama, LM Studio or any compatible service, with automatic backups
- Accounts with email, Google or Microsoft sign-in, one private workspace each, and a shared demo at /demo
- Payment page for clients with a UPI code, promises and problem reports
- Results page with a sealed activity record, cash forecast and learning curve
- Working rules, a daily round, Microsoft Teams posts, Excel import and export
- Late payment interest for small businesses in India, under the MSMED Act
- MCP server for other AI agents on self-hosted copies
- SQLite on your own computer, Postgres when hosted; runs on Vercel or Docker
