# ChatGPT / Codex subscription login

Astra can use a ChatGPT account through a native `openai-codex` provider.
Requests go directly to OpenAI's Codex Responses endpoint. Astra still runs its
own tools, agent loop, memory and Team workers. No subscription-to-API proxy or
separate Codex agent process is involved.

## Sign in

In **ChatGPT → Settings → Account security & login** (formerly **Security**),
scroll to the bottom and enable **Codex device-code authorization** if it is
disabled. In Chinese, the section is **账户安全与登录** and the switch is
**为 Codex 启用设备代码授权**. A disabled Continue button on the OpenAI consent
page means this account setting needs attention.

From a terminal:

```text
astra auth login
```

If Windows cannot find `astra` yet, run `.\astra.bat auth login` from the
installation directory.

Open the displayed `https://auth.openai.com/codex/device` address, enter the
one-time code and approve the login. Then start Astra and choose
**ChatGPT / Codex** in `/model`. The model list comes from your account's catalog.
Signing in saves the connection; selecting a model saves your startup default.

To use GPT-6.3 Astra, select `codex::gpt-6.3-astra` in `/model` if your account
lists it. GPT-6.2 Astra and Sol remain selectable when listed. If the terminal
still shows the previous catalog after an update, restart Astra and run
`/model-refresh codex`. In the desktop app, refresh **ChatGPT / Codex** under
connection status. Refreshing the catalog keeps your current model and startup default.

Sign in separately on each computer. `astra update` preserves the current
installation's credentials but does not sign in or copy a login from another
device. The ChatGPT / Codex models are listed in `/model` only after the connection
has been saved.

Alternatively, use `/connect` inside Astra and select **ChatGPT / Codex →
Subscription**. The panel shows the URL and code while waiting. Esc cancels the
connection attempt. If you change the device-code authorization setting during
login, cancel the old attempt and start a new one.

```text
astra auth status
astra auth logout
```

`status` reports whether Astra has saved credentials, without printing tokens.
`logout` removes Astra's local credentials. A saved model selection remains in
place and prompts for sign-in on its next request.

## No GPT models after an update

Check this installation's saved credentials from a terminal with
`astra auth status`. If it reports `sign-in required`, run `astra auth login`.
If it reports `signed in` but the models are still missing, restart Astra and
choose **ChatGPT / Codex** in `/connect` to refresh and save the provider
connection, then open `/model` again. A saved credential alone does not confirm
that model discovery succeeded; check any connection error shown during login.

## Reasoning and tools

Returned reasoning summaries appear in the existing thinking display with the
label **推理摘要**. Use Astra's existing thinking visibility control to show or
hide them. A model may provide no summary; Astra does not fabricate one or claim
to display private reasoning.

`/effort low`, `/effort high` and `/effort max` set supported reasoning effort.
`max` uses the highest effort advertised for the selected model that the Codex
endpoint accepts. An unsupported explicit effort reports an error rather than
silently substituting another.
Ordinary Chat Completions sampling/output-limit parameters are not forwarded:
the subscription endpoint does not support those parameters.

GPT models and ChatGPT / Codex connections use the model's context window minus
the configured output reserve (at least 8,192 tokens) and a sixteenth of the
window as the automatic compaction threshold. That sixteenth is room to ask for
the summary by repeating the whole conversation. Astra does not apply its
additional 50% proactive threshold to these models. For a 272,000-token window
and 4,096-token configured output allowance, compaction starts at 246,808 tokens.
Startup, model switching and catalog refresh all use this rule.

Encrypted reasoning continuation and assistant message phases are saved with
the session. They are sent back only to the same account and model. They are
kept out of visible messages and other providers' requests. Editing or
compacting message content invalidates the affected continuation state. Tools
are executed only after a complete, validated response; interrupted or
contradictory calls are discarded.

## Storage and connection errors

Credentials live in Astra's private state directory at `auth/codex.json`
(`.astra/auth/codex.json` for a source checkout, or under `ASTRA_HOME`).
Writes are atomic and owner-only on POSIX. Refreshes are serialized across
Astra processes. Astra never reads or modifies Hermes or Codex credential files.
Keep this private state out of Git, along with other Astra session data.

Account availability and subscription usage limits apply. There is no automatic
fallback to a paid API key. A rejected/revoked refresh token requires a new
`astra auth login`; an expired device code requires restarting login.
Authentication and inference use fixed OpenAI origins; this provider cannot be
redirected to a custom endpoint.

Signing in and listing models confirm authentication and discovery. A successful
conversation is needed to confirm inference access for your selected model.

References: [Codex authentication](https://learn.chatgpt.com/docs/auth) and
[reasoning summaries and encrypted continuation](https://developers.openai.com/api/docs/guides/reasoning).
