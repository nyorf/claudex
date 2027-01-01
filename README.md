# Claudex

Claudex lets you run the Claude Code CLI with models available through an eligible ChatGPT Plus
or Pro plan. Claude Code manages the conversation, tools, permissions, and workspace. The
local gateway sends model requests to OpenAI using the ChatGPT profile you select.

See the [Claudex wiki](https://github.com/nyorf/claudex/wiki) for setup guides and release checks.

## Install

Install [Claude Code](https://code.claude.com/docs/en/setup) separately. Claudex stores ChatGPT
credentials in macOS Keychain, Windows Credential Manager, or Linux Secret Service. On Linux,
run it in a D-Bus session with an unlocked keyring.

Use the installer from the latest [GitHub release](https://github.com/nyorf/claudex/releases/latest).
Its menu lets you install, update, or remove the bundle for your user account. The installer
checks the archive's SHA-256 before replacing an installation. Removing the bundle keeps your
saved profiles, model map, and Claude settings. If you configured plain Claude Code, run
`claudex unconfigure` first to restore its previous settings.
Stop the proxy before updating or removing the bundle.

On macOS or Linux, run this in your terminal.

```sh
/bin/bash -c "$(curl -fsSL https://github.com/nyorf/claudex/releases/latest/download/install.sh)"
```

On Windows x64, run this in PowerShell.

```powershell
$installer = Join-Path ([IO.Path]::GetTempPath()) "claudex-$([guid]::NewGuid()).ps1"; try { Invoke-WebRequest -UseBasicParsing -ErrorAction Stop https://github.com/nyorf/claudex/releases/latest/download/install.ps1 -OutFile $installer; powershell.exe -NoProfile -ExecutionPolicy Bypass -File $installer } finally { Remove-Item -LiteralPath $installer -ErrorAction SilentlyContinue }
```

On macOS and Linux, the installer adds `~/.local/bin` to `PATH` for Bash, Zsh, Fish, and sh
when needed. Open a new shell and run `claudex --version`. To add the directory yourself in
Fish, run `fish_add_path ~/.local/bin`.

The CLI smoke tests use Claude Code 2.1.316. The native model picker and context
settings depend on the installed Claude Code version.

For manual installation, the release provides `.tar.gz` bundles for macOS and Linux on x64 and
ARM64, a Windows x64 `.zip`, and a Python wheel. Keep the executable (`claudex.exe` on Windows)
in its extracted directory with the bundled dependencies. The release workflow tests on
macOS 15, Ubuntu 24.04, and Windows Server 2025. The Linux bundles require glibc and will not
run on Alpine Linux. On other systems, use the wheel with Python 3.14.

```sh
uv tool install --python 3.14 ./claudex-1.0.0-py3-none-any.whl
```

## Install with Homebrew

Add the tap and install Claudex.

```sh
brew tap nyorf/claudex https://github.com/nyorf/claudex.git
brew install nyorf/claudex/claudex
```

Homebrew installs a prebuilt bottle when one matches your system. To build from source, use
Homebrew 7 or later and run `brew install --build-from-source nyorf/claudex/claudex`.
Both install `man claudex`.
Use `brew upgrade` to update a Homebrew installation. Run `claudex desktop` after upgrading
to refresh the Desktop credential helper if its path changed. See
[release checks](https://github.com/nyorf/claudex/wiki/Release-checks) for how to update the tap from a release.

## Open Claude Code

From the project you want to work in, run `claudex cli`. It prompts for a ChatGPT profile
and opens browser sign-in when needed. It then starts or reuses the background proxy and
launches Claude Code. Claude options and subcommands pass through to the installed executable.

When Claudex opens a saved profile, macOS may ask whether Claudex can access
`org.claudex.chatgpt` in Keychain. Enter your `login` keychain password in that dialog. It
usually matches the password you use to sign in to your Mac. Choose **Allow** for this
request or **Always Allow** to save permission for this copy of Claudex.

The background proxy cannot display a Keychain prompt. If it needs permission, run
`claudex models --available --profile personal` in a terminal with your profile name.
Choose **Always Allow** if you want this copy to access the item in the background.
If the prompt returns after an update or access fails, see the
[macOS Keychain instructions](https://github.com/nyorf/claudex/wiki/Configuration#macos-keychain-prompt).

```sh
claudex cli --resume
claudex cli --proxy-profile work -p "Summarize this project" --output-format json
```

Run `claudex cli --proxy-help` for Claudex options. Use `--proxy-model` or `--proxy-effort`
to choose proxy defaults, and `--model` or `--effort` to pass those options to Claude Code.
The launch applies gateway settings for that Claude Code process. To set up plain `claude`
instead, start `claudex serve`, run `claudex configure` with Claude Code closed, then run `claude`.
Use `claudex unconfigure` to restore the previous settings.

## Open Claude Desktop

On macOS, quit Claude Desktop if it is open, then run one command.

```sh
claudex desktop
```

Claudex prompts for sign-in when needed, starts or reuses the proxy, sets up the Desktop
profile, and opens the app with the proxy's context window. In **Code**, start a session on
**This computer** and pick a folder. Run `claudex desktop` again after a reboot.
Choose **Effort** in the Desktop model picker for any bundled GPT route. If the control is
missing after an update, see
[Desktop setup](https://github.com/nyorf/claudex/wiki/Configuration#claude-desktop).

On a Desktop version where direct setup is unavailable, use `claudex configure desktop --export`.
Import the generated file under **Developer → Configure Third-Party Inference**, apply the
changes, and relaunch Desktop.

## Open Happier

On macOS or Linux, pair this computer with Happier. From your project folder, run this
example with your saved ChatGPT profile name.

```sh
claudex happier --profile personal
```

Claudex starts or reuses the proxy and opens a Happier session with a dedicated Claude
configuration. To start sessions from the app, save the three values from
`claudex configure happier` in a Happier profile for Claude. Follow the
[Happier setup guide](https://github.com/nyorf/claudex/wiki/Happier) to pair your computer
and check the model picker.

If the picker shows only built-in Claude models, run `claudex configure happier --port 8765`
with your proxy port. In Happier, enable **Discover available models** and the **User**
settings source, then click **Refresh models** in the existing session. Repeat the refresh
after switching accounts if the list changes. Keep the API key and token fields empty.
Claudex stores the credential and a private model discovery helper on the paired computer.

### Switch accounts or restart the proxy

Happier sessions using the same Claudex state directory and port share a local credential.
Every session on that port sends its next request, including conversation history, to the
active ChatGPT account. Check that the new account may receive that history before switching.

```sh
claudex stop --port 8765
claudex serve --profile work --port 8765
claudex status --port 8765
```

After a reboot, run `claudex serve --saved --port 8765` to restore the saved proxy.
Once the proxy is ready, continue in the same session. Check which tool actions already
ran before retrying an interrupted turn. Choose an available model if the new account
lacks the previous one.

Claudex updates managed Happier settings in place and keeps transcripts in their original
directories. For upgrades from 1.3.4 or earlier, follow the [profile upgrade
steps](#manage-profiles). If a running client still reports an `apiKeyHelper` error, stop that session
and follow the [resume instructions](https://github.com/nyorf/claudex/wiki/Happier#resume-a-session-after-a-gateway-change).

## Manage the proxy

```sh
claudex
claudex serve
claudex serve --foreground
claudex stop
claudex update
```

Bare `claudex` and `claudex status` show whether the proxy is running and which profile is the
default. `serve` starts the proxy in the background. Use `--foreground` to keep it in the current
terminal. Stop the proxy before changing its profile or routing options. `update` uses the
release installer to fetch and install the latest published bundle. Source and Homebrew installs
use their original installation tools to update.

Interactive commands show an available stable update at most once every 24 hours. The notice
shows `brew upgrade nyorf/claudex/claudex` for Homebrew installs and `claudex update` for
script installs.

## Manage profiles

**Upgrading from 1.3.4 or earlier** — Finish active turns, run `claudex stop` and close
older Claudex processes before accessing a profile with the new version. Start the saved
proxy with `claudex serve --saved`. The first credential operation backs up and upgrades
`profiles.json`. Older versions cannot read the new profile index. See the
[profile upgrade guide](https://github.com/nyorf/claudex/wiki/Configuration#profile-index-upgrades)
before downgrading.

Use `claudex login work` to add another account or workspace. Run `claudex use work` to make
it the default for future launches. For one launch, pass `--profile work` to `serve` or `desktop`,
or `--proxy-profile work` to `cli`.
`claudex models --available` lists models for the selected profile. Each open gateway keeps
its original profile. Use `claudex logout personal` to clear credentials while keeping the
registration, or `claudex remove personal` to forget the profile.

Authorized sessions can keep using a profile while you answer a Keychain prompt or
complete browser sign-in. If the profile changes during sign-in, retry with the intended profile.
If Claudex cannot confirm a credential update, run `claudex login personal` with the
affected profile name to sign in again.

## Map models

`claudex models` lists the model-map path and routes, including their active context windows
when the proxy is running. `claudex models --available` lists the account catalog's defaults.

### Bundled YAML

The bundled [`models.yaml`](https://github.com/nyorf/claudex/blob/master/src/claudex/config/models.yaml)
lists each GPT target, its aliases, its fallback context window, and the GPT reasoning effort
for each Claude effort level. The `default` and `opus` aliases select GPT-6.2 Sol.
The full ID `claude-opus-5-6` also selects GPT-6.2 Sol. `sonnet` and
`claude-sonnet-5-6` select GPT-6.1 Terra.
With the bundled map, the `fable` alias prefers GPT-6.3 Astra and uses GPT-6.2 Astra if the
account catalog lacks GPT-6.3 Astra. The Opus and Fable routes default to medium effort.
The bundled map sets `auto_mode_model: claudex-haiku` so Auto mode's safety checks
use GPT-6 Luna across conversation models.
Run `claudex models --example` to print the map from your installed version. At the default
model-map path, unchanged copies of the current or supported older shipped maps follow the
installed defaults on the next launch. Edited maps and files selected explicitly keep their
configured targets. To choose a custom file for one launch, run
`claudex cli --proxy-map ./models.yaml`.

For each available bundled model, Claudex uses a window of 872,000 tokens when the selected
ChatGPT account's catalog reports support. Otherwise it uses the catalog default. You can
override the window for a model and profile in the YAML. See
[Configuration](https://github.com/nyorf/claudex/wiki/Configuration#model-map) for overrides and model switching.

The launcher prints the selected profile, GPT model, context window source, and effort.
In Claude Code, `/model` shows the configured labels and `/context` reports the selected
model's window. Claude Code displays token counts from completed model requests and estimates
any dollar amounts it shows. See your plan and app limits in
[ChatGPT Usage](https://chatgpt.com/settings/usage).

## Compatibility

Claudex translates the Anthropic Messages API to the public OpenAI Responses API. The ChatGPT
plan endpoint determines output length and supports structured outputs within its JSON Schema
subset. Claude Code can execute local MCP tools. Gateway tool search and Anthropic-hosted
features require additional provider support.

When you select Auto mode in Claude Code, it sends separate safety checks through Claudex.
Those requests use your ChatGPT plan, and Claude Code still decides whether a tool can run.
Different checker models can make different permission decisions. See
[Auto mode checker](https://github.com/nyorf/claudex/wiki/Configuration#auto-mode-checker) to choose a route.
If a check returns no usable verdict, switch to Manual with Shift+Tab to review tool actions
yourself. See [how Claude Code handles classifier requests](https://code.claude.com/docs/en/auto-mode-classifier-billing).

The [release checks](https://github.com/nyorf/claudex/wiki/Release-checks) cover the CLI and Claude Desktop Code tab.

## License

Claudex is licensed under [Apache 2.0](LICENSE). Run `claudex license` to print the full text.
