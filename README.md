# Maestro

Maestro helps one person run several coding agents at once. It lists every session and what it's waiting for, keeps your
open decisions in one queue, passes your answers back to the agents, and merges the pull requests you approve. You talk
to it through Trakker, a Claude Code session that keeps track of the rest, or on a page you can open from your phone.

![The Maestro page: five agents and their states, a chat with Trakker, and a pull request with a Merge & deploy button](docs/readme/overview.webp)

*Your agents, the chat with Trakker, and a pull request ready for you to merge.*

![A decision with its background, Trakker's recommendation and four choices, one of them picked](docs/readme/decision.webp)

*An agent needs a decision. Trakker recommends an answer, and you pick one.*

<img src="docs/readme/phone-status.webp" width="320" alt="The Status tab on a phone: a list of pull requests opened, reviewed, tested and deployed today">

*The same page on your phone, here with the day's updates.*

It works with Claude Code, and can also run Codex and agy (Gemini) agents. It runs on macOS, and on Windows inside WSL2.

**This is a personal tool, shared as it is.** There's no support, and no issues or pull requests here. Fixes are made
elsewhere and arrive with the next version.

- **Install:** [Installing Maestro](skills/maestro/docs/install.md)
- **Update, or go back:** `~/.claude/skills/maestro/bin/maestro update`. See
  [Updating Maestro](skills/maestro/docs/updating.md)
- **Security problems:** use "Report a vulnerability" on the repo's Security tab

## Not mobile.dev's Maestro

This isn't the [mobile and web testing tool](https://github.com/mobile-dev-inc/maestro) of the same name, and the two
overlap if you use both:

- **Both use `~/.maestro`.** This tool keeps its history there, so don't delete that folder to remove the other one.
- **Both have a `maestro` command.** Run this one by its full path, as these guides do, instead of adding it to your
  `PATH`.
- **The other tool passes shell variables starting `MAESTRO_` into its test runs.** That includes this tool's
  `MAESTRO_PROJECT`.

## What it contacts

Maestro sends no usage data anywhere. It reaches GitHub, through `git` and `gh`, for your repos and to see whether there's a
newer version. The agents it starts contact their own providers, as they do without it. Pressing Refresh on the page's
Limits card makes each of Claude Code, Codex and agy that's installed ask its own provider for your plan usage, even with
no agent running. The page is only on your own machine, unless you publish it to your Tailscale network.

## Read more

| To | Read |
|---|---|
| Operate Maestro | [Skill and setup](skills/maestro/README.md) |
| See how Trakker works | [Operating instructions](skills/maestro/SKILL.md) |
| See the rules agents follow | [Worker contract](skills/maestro-worker/SKILL.md) |
| Operate the page | [Page guide](skills/maestro/ui/README.md) |
| Connect a project's own deploys | [Release controller](release/README.md) and [hook contract](docs/hook-contract.md) |

## License

[MIT](LICENSE). The page includes other projects' code: see [THIRD-PARTY-NOTICES](THIRD-PARTY-NOTICES).
