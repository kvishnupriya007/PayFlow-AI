# Changelog

## 1.0.0, 18 December 2026

First public release.

- AI agent that decides who to remind each day, writes each email from what it remembers about that client, and checks its own work against the ledger
- Long-term memory in Hindsight, kept separate for each client, with a local copy if the cloud is unreachable
- Fraud and memory-poisoning check on every client reply, before the agent learns anything
- Owner approval for every email; Outlook, Gmail, WhatsApp and n8n to send it
- Any AI model: Groq, Gemini, OpenAI, Claude, Azure OpenAI, Mistral, DeepSeek, Grok, OpenRouter, Together AI, Ollama, LM Studio or any compatible service, with automatic backups
- Accounts with email, Google or Microsoft sign-in, one private workspace each, and a private demo copy for each visitor at /demo
- Payment page for clients with a UPI code, promises and problem reports
- Results page with a sealed activity record, cash forecast and learning curve
- Working rules, a daily round, Microsoft Teams posts, Excel import and export
- Late payment interest for small businesses in India, under the MSMED Act
- MCP server for other AI agents on self-hosted copies
- SQLite on your own computer, Postgres when hosted; runs on Vercel or Docker
- Email confirmation and password reset with 6-digit codes, password strength rules, lockout after repeated wrong passwords, change password, sign out of all devices
- Hindsight retries short outages and shows the real reason when it can't connect
- Invoices by hand or by import: amounts typed the way people write them (18,500, ₹18,500, 25k, 1.5 lakh), checks with plain-words messages, delete with a named confirmation, and Undo for a payment marked by mistake
- A getting-started checklist for new accounts, and invoice cards that fit a phone screen
- Each account connects its own AI model, Hindsight, n8n and Teams; the server's keys serve only the demo
- Paste an API key and the models it can use appear to pick from, with the recommended one first and a link to get a key
- Guided n8n setup: starter workflow to download, a secret per account, address checks and a test that explains what to fix
