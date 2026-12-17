# Security

Please report a problem privately through [GitHub security advisories](https://github.com/kvishnupriya007/PayFlow-AI/security/advisories/new), not in a public issue. Include the steps to reproduce it. We'll reply as soon as we can.

## What PayFlow protects

- Client replies can't change records, rules or memory beyond a promise, a hold or a claim of payment.
- Model drafts with a wrong amount, an unknown payment ID or a link are discarded.
- Other AI agents can read and prepare. They can't approve, send, mark as paid or change memory.
- The API refuses other websites, unknown hosts and, until a token is set, other computers.

## What it doesn't

- Keys in `.env` are plain text, readable by the account that runs PayFlow. Protect that account.
- The fraud check knows common patterns. A careful scam from a client's real mailbox can get past it, so confirm payment changes by phone.
- Use HTTPS in front of PayFlow when it's online.
