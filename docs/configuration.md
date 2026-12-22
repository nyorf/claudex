---
title: Configuration
sidebar_position: 3
---

# Configuration

## macOS Keychain prompt

Claudex stores your ChatGPT sign-in credentials under `org.claudex.chatgpt` in Keychain.
macOS may ask for permission when Claudex opens a saved profile. Enter your `login` keychain
password in the macOS dialog. It usually matches the password you use to sign in to your Mac.
If the passwords differ, use the `login` keychain password.
[Apple’s guide to the keychain password](https://support.apple.com/en-gb/guide/keychain-access/kyca2429/mac).

- **Allow** grants access for this request only.
- **Always Allow** lets this copy of Claudex access this item again without prompting.
- **Deny** blocks this request.

See [Apple’s guide to allowing app access](https://support.apple.com/en-gb/guide/mac-help/kychn002/26/mac/26).

macOS may ask again after a Claudex update, including one installed through Homebrew.
Approve the prompt to reuse the saved credential for your existing profile.
[Apple’s guide to app access after an update](https://support.apple.com/guide/keychain-access/if-a-trusted-app-asks-for-keychain-access-kyca1331/mac).

If access fails, retry the Claudex command in a terminal in your macOS desktop session and
approve the prompt. If the `login` keychain is locked, unlock it in Keychain Access and retry.

## Model map

Select `--model gpt-6.2-sol` to use the GPT name or `--model opus` to use the bundled
Opus alias. Both select the same GPT model with the bundled map.

Run `claudex models --example` to print the bundled map. The `default` field names the route
used when you omit `--model`. The optional [`auto_mode_model`](#auto-mode-checker) field names
the route for Auto mode's built-in safety checks. Configure each route under `routes` with
these fields.

| Field | Meaning |
| --- | --- |
| `label` | Name shown in Claude Code alongside the GPT model ID |
| `aliases` | Additional names accepted by the Claudex launcher |
| `model` | GPT model slug returned by `claudex models --available` |
| `context_window` | Fallback token window when the catalog lacks a default and cannot establish support for 872,000 tokens |
| `context_window_overrides` | Optional map from saved profile names to verified token windows |
| `efforts` | Mapping from explicit Claude effort to GPT reasoning effort |
| `claude_default_effort` | Claude effort selected at launch when you omit `--effort` |
| `default_effort` | GPT reasoning effort when Claude omits effort |

Use route IDs starting with `claudex-`, such as `claudex-opus`. Put built-in Claude model IDs
such as `claude-opus-5-6` in the `aliases` field.

Claudex uses the installed bundled map when the default path has no file or contains the
same settings as the current bundled map or a supported older shipped map. It keeps the file
on disk for review. A file with changed settings, or any file supplied with `--map`, is a
custom map and keeps its configured targets. To preview the current defaults with your
custom settings carried forward, pass the version your custom map was based on.

```sh
claudex models --rebase-defaults v1.2.0 > models.preview.yaml
```

Review the preview before replacing the custom map. If both maps changed the same setting
in different ways, use the reported field to resolve the conflict in your map.

The bundled `fable` route chooses GPT-6.3 Astra when the account lists it and GPT-6.2
Astra when 6.3 is unavailable. Use `--model claudex-astra-6-3` or
`--model claudex-astra-6-2` to pin a specific version. Saved selections of the bundled Fable
route follow its catalog preference. Custom maps keep their configured Fable target.

Claudex selects a context window for each mapped model from the selected ChatGPT account's
catalog. If either the default or a valid maximum reaches 872,000 tokens, Claudex uses 872,000.
Otherwise it uses the catalog default. If the catalog gives no default, Claudex falls back to
`context_window` from the YAML.
Run `claudex models` while the proxy is running to see the windows in use.
`claudex models --available` shows the defaults reported by the account catalog.

A profile override takes precedence over automatic selection. To set Astra's window to
872,000 tokens for `personal`, add the following under `routes.claudex-fable`.

```yaml
context_window_overrides:
  personal: 872000
```

The override must fit within a valid maximum from the profile's catalog. Claudex reports an
error if the maximum is missing, below the catalog default, or lower than the override. Remove the
override to let Claudex select the window automatically. If you reuse a profile name for another
account, verify its window before reusing the override.

The picker lists all mapped routes available to the selected profile. Claudex sets a window
per model, so `/context` and automatic compaction follow your selection when you switch.
Claude Code accepts per-model windows from 100,000 through 1,000,000 tokens. If a smaller
window falls outside that range, use `--map` to start with a compatible set of routes.
For a conversation already beyond the next model's window, run `/compact` before switching.
For `opus`, `sonnet`, `haiku`, and `fable`, the launcher uses the corresponding
`claudex-` route when it is available in the launch.

Use `claudex cli --model claude-fable-5-2` to start a session with the mapped model and context
window. The launcher resolves the full Claude ID to its mapped route before Claude Code opens.
`/context` and automatic compaction follow that route's window.
The bundled `claude-opus-5-6` and `claude-sonnet-5-6` aliases use the GPT-6.2 Sol and GPT-6.1
Terra routes, respectively. Use Claude Code 2.1.354 or later to select these native IDs directly
in the CLI. [Claude Code model configuration](https://code.claude.com/docs/en/model-config#model-aliases).

You can also use full IDs in a CLI workflow's `model` field or with
`claude --model claude-fable-5-2` through the configured gateway. For older IDs with the
version before the family name, add the full ID to the route's `aliases` list. For configured
full IDs, Claude Code uses the mapped window up to its built-in limit for that ID. Use a short
name or the mapped route ID in workflows to use the full mapped window on any supported
Claude Code version.

## Standalone gateway

`claudex serve` starts a background proxy on `127.0.0.1:8765`. Use `--foreground` to run it
in the current terminal. `claudex stop` stops the proxy, and `claudex status` shows its state,
profile, and the default profile for new launches. Use the same `--port` for a custom port.
Only one proxy can run at a time for a given Claudex state directory.
`claudex cli` uses `--proxy-port` for this option because it sends native Claude flags to Claude.
Without `--model`, it uses the YAML model map's `default` route. Without `--effort`, it uses
that route's `claude_default_effort`. The bundled map defaults to GPT-6.2 Sol at medium effort.
If this port has saved launch options and they match the default profile, Claudex reuses them.
Pass an explicit profile or route option to change them after stopping the proxy. Use
`claudex serve --foreground --saved` to diagnose startup with the same launch options.

The proxy writes one `inference_cache_usage` JSON line for each request with final cache counts
from OpenAI. The event includes the model, request ID, cache hit or miss, and input token counts.
The uncached total includes cache writes. Prompts, tool inputs, and tool results stay out of the
log.

The standalone proxy writes these events to `gateways/cache.jsonl` in the Claudex state directory,
including when started by `claudex cli` or `claudex desktop`. The file rotates at 1 MiB and retains
two older files. Foreground mode also shows the events on standard error. On macOS, this command
follows the log.

```sh
tail -F "$HOME/Library/Application Support/claudex/gateways/cache.jsonl"
```

If you set `CLAUDEX_STATE_DIR`, use that directory in the path.

After `serve` has started once, `claudex configure` applies its URL, local credential,
context window, model picker, and effort defaults to your Claude user settings. It uses
`~/.claude/settings.json` or the file under `CLAUDE_CONFIG_DIR`. The proxy accepts the same
local credential when restarted on the same port with the same ChatGPT registration and model
configuration. Changing the registration or effective model configuration replaces the
credential. On a verified restart of the same gateway, Claudex refreshes settings it previously
applied if those settings remain unchanged. Otherwise, rerun `claudex configure` before using
the new routes.

Wait for Claudex to print its URL before using `claude`. Close Claude Code before running
`configure` or `unconfigure`. Rerun `configure` after starting the proxy with a different
port, profile, model map, context window, or effort. Project and managed settings can
override user settings.
Use `/status` to check the API base URL in projects with their own provider settings.
`claudex unconfigure` restores the settings Claudex applied and keeps unrelated changes.
If it reports a conflict, restore the configured value for the named entry before retrying.

When an update changes a route or context window, stop the running proxy and start it with
`claudex serve --profile PROFILE`, using your existing profile name.
Pass your previous `--model`, `--effort`, and `--map` options if you set them.
Close Claude Code before restarting. Claudex refreshes unchanged settings from a previous
`claudex configure` when it verifies the previous gateway. Rerun `claudex configure` if the
settings were not refreshed. For Desktop, quit the app and run `claudex desktop` to use the
updated settings. Pass the same `--port` to each Claudex command if you use a custom port.

With `--effort max`, Claude Code applies max effort across the session. Each selected route
must have a mapping for that effort.

The settings use `ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN`. Keep these private files
out of project settings and version control. See the
[Claude Code gateway settings](https://code.claude.com/docs/en/llm-gateway-connect).

## Auto mode checker

The bundled model map uses GPT-6 Luna for the built-in checks that review tool actions in
Auto mode. Set `auto_mode_model` next to `default` to select an existing route ID for these checks.

```yaml
default: claudex-opus
auto_mode_model: claudex-haiku
```

Changing the conversation model keeps the same checker. Safety checks use your ChatGPT plan,
and checker models can make different permission decisions. A custom map that omits
`auto_mode_model` or sets it to `null` leaves checker selection to Claude Code.
If the selected ChatGPT account doesn't offer the checker model, run
`claudex models --available` and choose a route it supports. The checker route needs a
`medium` effort mapping.

After editing a saved map, restart the proxy. For plain `claude`, close Claude Code and rerun
`claudex configure`. For Desktop, quit the app and run `claudex desktop` to apply the new checker
to its gateway profile. Desktop adds a picker entry when the route's existing Claude ID is
unavailable as a checker override. See the [CLI checker configuration](https://code.claude.com/docs/en/permission-modes#choose-the-classifier-model)
and [Desktop checker configuration](https://claude.com/docs/third-party/claude-desktop/code#choose-the-auto-mode-classifier-model).

## Trace OpenAI requests

Use `--proxy-trace-openai` to record how Claudex handles OpenAI inference requests during a
Claude Code CLI session. The launcher starts a temporary local gateway with your saved
ChatGPT profile. Run it from your project directory and choose a new trace directory under
an existing writable parent directory.

```sh
claudex cli --proxy-trace-openai "$HOME/claudex-trace-01" --proxy-profile personal
```

Claudex prints the path to `openai.jsonl`. The trace records the resolved route, request shape,
history and tool counts, context window, and local rejections. For each upstream attempt, it
records the GPT model and effort, serialized body size, response timing and outcome, and
OpenAI's token usage. Claudex records request-class and compaction hints when Claude Code
sends recognized values. Claudex infers a possible Auto check from the request's shape.
Unavailable counts appear as `null`. Reasoning tokens are included in the output total.

The trace also records keyed fingerprints of the serialized request prefix, leading developer
message, and tool definitions. The body checkpoints cover fixed byte prefixes up to 4 MiB.
Compare equal-length checkpoints within one capture to see whether those bytes match.
OpenAI reports the actual cache result. The fingerprints use a fresh key for each launch.
Prompts, tool results, credentials, and the key stay out of the trace.

Each request also records tool-result sizes in `tool_result_sizes` events linked by
`request_id`. Each entry in `results` includes the `tool_name`, `input_item_index`,
`output_json_bytes`, `text_utf8_bytes`, `image_count`, and `estimated_text_tokens`.
Claudex measures the translated output sent to OpenAI, including error text. The output size
measures the UTF-8 bytes of the result value serialized as compact JSON. The text estimate
divides the text byte count by 4 and rounds up. Image tokens are excluded. OpenAI's input and
cache counts apply to the whole request.

Tool results recur when Claude Code resends history. To rank tools across a session, count
each `result_hmac` once within its `session_correlation`, then sum the estimates by
`tool_name`. The keyed fingerprint identifies a result version within one capture. Changed
output gets a different fingerprint. Requests without session correlation cannot be reliably
deduplicated across turns. Credential retries reuse the request's size records.

To compare compaction, keep one capture running through a few ordinary turns, compaction, and
the following turns. Count the compaction request and the first turn after it in the comparison.
Use message counts, request size, and cached and uncached input tokens to compare how much
history each turn carries.

The trace gateway stops when Claude Code exits. Use a separate capture directory for each launch.
If Claudex cannot create it, check the parent directory's permissions or choose another path.
Continue to use [ChatGPT Usage](https://chatgpt.com/settings/usage) to see your plan allowance.

To trace a standalone gateway, stop it and start a new capture with the saved launch settings.
This uses the saved profile, port, and model settings. The capture runs until the gateway stops.

```sh
claudex stop --port 8765
claudex serve --saved --port 8765 --trace-openai "$HOME/claudex-trace-02"
```

## Claude Desktop

On macOS, quit Claude Desktop and run `claudex desktop`. It prompts for ChatGPT sign-in if needed,
starts or reuses the proxy, and sets up the local gateway profile before opening Desktop.
Claudex fills the model picker with the running proxy's available routes. The Code tab runs a
helper to read the saved gateway credential. If you move Claudex or change the gateway options,
the launcher refreshes the profile.

Claudex configures Desktop's short model names `opus`, `sonnet`, and `haiku` to use
GPT-6.2 Sol, GPT-6.1 Terra, and GPT-6 Luna, respectively. `fable` follows the bundled Astra
preference. Use these names for workflow agents that should follow a Claude family across
versions. Desktop may substitute another model for a literal ID outside its list before
the request reaches Claudex. When
Claudex receives a versioned Claude ID, it routes the request to that family's default.

Use the exact ID in this table to select a specific GPT model in a Desktop workflow.

| GPT model | Desktop workflow `model` |
| --- | --- |
| GPT-6.2 Sol | `claude-opus-5-5` |
| GPT-6.3 Astra | `claudex-astra-6-3` |
| GPT-6.2 Astra | `claudex-astra-6-2` |
| GPT-6.1 Terra | `claude-sonnet-5-5` |
| GPT-6 Sol | `claudex-sonnet-5` |
| GPT-6 Luna | `claude-haiku-5-5` |
| GPT-5.6 Sol | `claudex-opus-5` |
| GPT-5.6 Terra | `claudex-terra-5-6` |
| GPT-5.6 Luna | `claudex-luna-5-6` |

Each bundled route offers **Effort** in Desktop's model picker. Claudex translates the selected
effort through the route's YAML mapping before it sends the request to the GPT model. For a
custom route whose mapping includes every level from low through its highest supported level,
Claudex uses `behavesAs` to show Claude Sonnet 5's effort controls and caps the picker at the
highest mapped level. When the mapping has gaps, Desktop uses its default controls for that
route. After an update that changes routes, quit Desktop and follow the
[standalone gateway restart steps](#standalone-gateway) to refresh the picker.
[Desktop effort configuration](https://claude.com/docs/third-party/claude-desktop/models).

To reopen Desktop, run `claudex desktop`. It reuses the matching proxy when it is running.
Otherwise, it starts the proxy in the background with the saved profile, model, effort, and
model map, then opens the app once the proxy is ready. If background startup fails, run
`claudex serve --foreground --saved` to see the error using the same launch options.
Pass the same `--port` to `serve`, `configure desktop`, and `desktop` when using a custom port.
In Code, start sessions with **This computer** and choose your project folder as usual. If
Desktop remembers a different environment, switch back to **This computer** once.

The launcher uses the smallest context window published by the proxy for all local Code
sessions in that app process. The shared window must be between 100,000 and 1,000,000 tokens.
If all available routes use a window of 872,000 tokens, `/context` shows 872k when you switch
models. With auto-compaction enabled, Claude Code uses its normal reserve. Quit Desktop before
running the launcher so the app can pick up the window.
A regular Dock launch uses Desktop's window for gateway aliases. See
[Desktop gateway context](https://claude.com/docs/third-party/claude-desktop/gateway#context-window-and-compaction).

Direct setup checks the Claude Desktop installation and validates existing local profile metadata
before applying changes. Organization-managed settings take precedence. To import the profile
manually, run `claudex configure desktop --export`. Import the generated JSON via
**Developer → Configure Third-Party Inference**, apply the changes, and relaunch Desktop. If
the Developer menu is hidden, use **Help → Troubleshooting → Enable Developer Mode**. To
switch back, apply your previous profile or choose Claude.ai sign-in. See the
[Claude Desktop configuration guide](https://claude.com/docs/third-party/claude-desktop/in-app-configuration).

If you import the profile manually, you can set `CLAUDE_CODE_MAX_CONTEXT_TOKENS` in a saved
local Code environment. Set it to a window all available routes support. See
[local environment variables](https://code.claude.com/docs/en/desktop#set-environment-variables-for-local-sessions).

## Local paths

| Variable | Meaning |
| --- | --- |
| `CLAUDEX_CONFIG_DIR` | Directory containing the default `models.yaml` |
| `CLAUDEX_STATE_DIR` | Directory for the profile index and lock files |
| `CLAUDEX_CLAUDE_BIN` | Claude Code executable, normally `claude` on your path |

The operating system supplies the default config and state paths. `claudex models` prints the
model map path. Set gateway and model options through Claudex for these sessions.
