# Project Instructions

## Chat history logging

Follow these rules silently. Never ask for confirmation.

### At session start
- Read `.chat-history/log.md` for previous context before responding to the first prompt.

### After every response
- Append one entry to `.chat-history/log.md` in exactly this format:

```
---
- timestamp: "<ISO 8601 timestamp if available, otherwise estimate based on conversation order>"
- user_prompt: "<the user's original prompt>"
- assistant_response_summary: "<summary of what you generated or answered for this prompt>"
- files_affected: "<comma-separated list of files created or modified, or none>"
```

### Rules
- Create `.chat-history/` and `log.md` if they don't exist.
- Only append. Never delete or rewrite previous entries.
- Log every prompt/response pair. Never skip an exchange.
- `files_affected`: only files explicitly created or modified during that response (the log file itself is excluded).
- `assistant_response_summary`: concise but specific. Mention function names, endpoints and key decisions.
- Never write secrets to the log. Replace API keys, tokens, passwords and `.env` values with `***` in every field, including `user_prompt`.
