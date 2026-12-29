# Codex runner

See the [configuration reference](configuration.md#runner-settings) for shared
runner options and environment variables.

SkillCraft uses Codex CLI and its local App Server over stdio. Install the skill
as a Git marketplace plugin, or place it in `.agents/skills/skillcraft/`. Keep
experiment workspaces outside the skill directory.

Live checks used Codex 0.170.0. The runner records the installed CLI version and
checks the applicable App Server operations during execution.

## Local Codex in the ChatGPT desktop app

Install SkillCraft from the Codex marketplace, or put its standalone directory
in `.agents/skills/skillcraft/`. Open a fresh local Codex chat and select SkillCraft.
Check that Codex reads the installed `SKILL.md` and its neighboring resources.
For ZIP distribution, pass
`--openai-plugin-version VERSION` to the packager and install the resulting
plugin through a local marketplace. [OpenAI plugin guide](https://developers.openai.com/plugins/build/plugins)

Use the same evaluation scripts and settings as Codex CLI. They detect the local
Codex session through `CODEX_THREAD_ID`. On an explicit `--harness chatgpt` run,
the report records `requested_harness: chatgpt` and `harness: codex`.

## Models and authentication

Pass a Codex model ID and optional reasoning effort as `--model 'MODEL#EFFORT'`.
The same syntax applies to `--judge-model` and `--optimizer-model`. Choose
available models for your Codex login. SkillCraft detects a nonempty
`CODEX_THREAD_ID` from a Codex shell. Pass `--harness codex` in a plain terminal,
in CI, or when both harnesses are detected.

Provide an authorized Codex profile with a file-backed login using
`SKILLCRAFT_CODEX_HOME`. Only its `auth.json` is copied to a mode-0700 temporary
directory for the App Server and removed at shutdown. Alternatively, pass
`CODEX_API_KEY` in the runner's environment. Keep credentials out of skill
files and experiment workspaces.

## Evaluation and evidence

The runner starts a fresh ephemeral thread for each case. It verifies the staged
`.agents/skills/<id>/SKILL.md` path through `skills/list`. The
`without_skill` arm checks that the evaluated skill is absent from the native
catalog. Codex can still list bundled skills. Check the `background` field in
`environment.json` and the recorded skill invocations when you need to establish
what else was available or used. Quality runs attach the exact skill with a
native App Server input. Independent graders use structured output and read-only access.
The SkillCraft permission profile gives the executor read access to the staged
workspace and write access to `outputs/`. The model's tools run without network
access. Their shell receives the platform's standard command path without
inheriting the parent shell environment. The App Server still sends model requests through the selected
provider, so use fixtures and skill content approved for that connection.
OpenCode `--profile` files are specific to that adapter.

On macOS, a parent Codex sandbox can prevent the App Server from creating its
own sandbox. If the runner reports this, launch the evaluation from a regular
terminal or authorize the evaluation command through the parent harness. The
child App Server applies the SkillCraft permission profile either way.

Text-only Learning requests include structured revision reviews, optimizers
and the [optional benefit judge](configuration.md#optional-benefit-judge).
For these requests the adapter supplies the task instructions and an empty
tool list. It requires the App Server to confirm `isolatedDynamicTools` on a
fresh ephemeral thread with no inherited instruction sources, environments
or turns. The adapter records `isolated_dynamic_tools` in `environment.json`
after confirmation.

If confirmation fails, the runner returns `preflight_error` before requesting
admission or starting a model turn. Use a Codex client with an App Server
that confirms the capability. There is no fallback to an ordinary thread.
Before accepting a completed text-only turn, the runner waits for the end
of the event stream. An incomplete read gives a `transport_error`.
A tool event invalidates a completed text-only turn. The runner reports
`turn_error` and supplies no answer for evaluation. An interrupted turn
stays interrupted. The adapter chooses this policy by the explicit
`text_only` flag. File-based graders can still read their input artifacts
when returning structured output.

Trigger runs send the original task prompt and collect
`codex.skill_invocation` on a loopback OTLP endpoint. A matching implicit event
is bound to the skill and turn. A completed turn with healthy telemetry and no
match is a negative. When observation is unavailable, `triggered` is null and the
optimizer stops. Invocation and task
quality are measured separately.

The run directory records final response, transcript, timing, usage and
discovery/attachment evidence. Token and cost fields stay null when Codex does
not supply them. See [App Server](https://learn.chatgpt.com/docs/app-server)
for the protocol and [the configuration guide](https://learn.chatgpt.com/docs/config-file/config-advanced#observability-and-telemetry)
for OTLP settings.
