# Crewcall

You write an ambitious plan with one agent. Crewcall sends it to a crew of agents, each in its own named tab, on one machine or several. They check in, message each other, and a lead agent starts the later ones and follows the work to the end.

It is one Python file with no dependencies, plus a skill that teaches your planning agent how to write the plans.

## Try it on one machine
You need Python 3.9 or newer, a coding agent such as Codex, and cmux or tmux.
```
git clone https://github.com/danielraffel/crewcall && cd crewcall
./crewcall.py plan examples/demo
CREWCALL_COMMAND='codex {prompt}' ./crewcall.py launch examples/demo
```

## Use several machines
Copy `fleet.example.ini` to `~/.config/crewcall/fleet.ini` and list your machines, best first. Every machine must reach every other one with `ssh NAME` without a password; `./crewcall.py machines --mesh` checks that.

An agent goes to the machine with the most room: its `weight`, times the share of the processor that is free, divided by the agents it already has from this crew. Machines that are unreachable, short of disk or full are skipped. Set `machine = NAME` in the plan to decide yourself. An agent stays where it was first placed.

## Settings
Each can be set in `fleet.ini` or for one run in the environment.

| Environment | Meaning |
|---|---|
| `CREWCALL_FLEET` | name of your fleet |
| `CREWCALL_MACHINES` | for example `studio*3,laptop=me@laptop.local*1`: name, ssh address, weight |
| `CREWCALL_COMMAND` | how an agent starts, with `{prompt} {name} {crew} {model} {effort}` |
| `CREWCALL_RESUME` | how an agent continues |
| `CREWCALL_TABS` | `auto`, `cmux`, `cmux-nightly` or `tmux` |
| `CREWCALL_SAVE_TO`, `CREWCALL_SAVE_IN` | the repository for plans and progress, and the folder in it (`crews`) |
| `CREWCALL_ROOT` | where runs are kept, `~/crewcall-runs` by default |
| `CREWCALL_CONFIG` | another `fleet.ini` |

## See every crew, from any machine
Put the same `fleet.ini` and this folder on each machine. Then you, or any agent you ask, can start a crew or look at one from wherever you are:

| Command | Answer |
|---|---|
| `crewcall crews` | every crew on every machine: who leads it, who works, what needs somebody |
| `crewcall crews NAME` | each agent of one crew |
| `crewcall where` | where work went: every crew, what its tabs are called and what each agent does |
| `crewcall where stuck note` | who has the work that these words describe, and how to ask them |
| `crewcall news` | what agents reported in the last 24 hours (`--hours 168` for a week) |
| `crewcall read AGENT --crew NAME` | that agent's screen |
| `crewcall tell AGENT "text" --crew NAME` | a message to that agent |

**Following up:** `crewcall nudge` looks for agents that stopped without saying why, whose rest has ended, or that have been busy for three hours without writing any progress. It only shows what it would do; `--send` does it. The agent is reminded three times, half an hour apart, then its lead three times, then you once, through the `notify` command in `fleet.ini`. It never types into a tab that shows a question. With `revive = yes` under `[crew]` in `crew.ini`, a crew whose tabs are all gone, as after a restart, is opened again. Run it every 15 minutes from launchd or cron on one machine that is always on. Reminders make agents work, so they use allowance.

Crews are listed as running now, new (last 24 hours), recent (last 7 days) or old. Old ones are only counted until you add `--all`; `--old-after DAYS` moves the line. A machine that does not answer is named, so a short list is never mistaken for a complete one.

An empty prompt does not say why it is empty, so agents say it themselves:

- `crewcall done AGENT "where the proof is"` once it has landed, or `--dropped` with the reason
- `crewcall done AGENT "where the proof is" --waits-for WHO`: finished, but somebody else must review, send or merge it. It shows as "handed over" and does not count as done; after six hours the lead is told
- `crewcall rest AGENT... --until 2030-01-31T17:00Z --reason "what it waits for"`: quiet until then, and flagged after that
- `crewcall close "what was checked"`: the lead ends the crew. It refuses while anybody is neither done nor dropped, or while a machine is silent.

Outside a run folder add `--crew NAME`. A crew that lives somewhere else can be listed too, with `[crew NAME]`, `path =` and `lead =` in `fleet.ini`.

## Hand over and pick up again
Plans and progress are also kept in a git repository, so that work survives a closed tab or a lost machine. Set `save_to` under `[fleet]` to a **private** repository that every machine can push to.

| Command | What it does |
|---|---|
| `crewcall save FOLDER` | keep a plan that has not been launched |
| `crewcall save --crew NAME` | keep a crew's plan and progress now |
| `crewcall resume` | the saved crews |
| `crewcall resume NAME` | the plan, who has what, what each said last, whether it still runs and how to go on |

A running crew also saves itself when agents check in, write to each other, rest or finish, at most every half hour. Each crew gets a folder with its Markdown files, `crew.ini` and a page called `RESUME.md`. Programs, pictures and logs stay out, and a file that looks as if it holds a key is skipped and named. `./crewcall status` says when it was last saved, or why not. `crewcall launch` with a saved folder brings a lost crew back with its progress, and refuses while the old one still exists.

**For other tools:** `crewcall crews --json` has `schema`, `complete`, and for each crew `state`, `freshness`, `lead_state` and `needs_attention`. `--check` exits 0 when all is well, 10 when a crew that is not old needs somebody and 11 when a machine did not answer. Looking never changes a crew or sends anything.

## In a run
`./crewcall status`, `tell NAME "text"`, `read NAME`, `start NAME`, `start --resume NAME`, `start --resume all` after a restart, `checkin NAME "note"`.

Messages are pasted into the agent's prompt. cmux refuses when you are typing there; tmux cannot tell, so don't leave a half-written prompt in a tmux tab.

## Know before you start
- Agents spend your allowance, and with the permissions you give them in `command` they act without asking. Choose those permissions deliberately.
- Every agent can write to every other agent, and a message alone is never permission. To pass on an answer you gave in one tab, an agent uses `crewcall yes AGENT --crew NAME --covers "what was asked"`. The receiver runs `crewcall heard ...`, which shows what you typed and the question before it, read from that Claude session on its own machine. This prevents mistakes and misquotes, not a hostile agent that runs as you and can edit your files. It reads Claude sessions only.
- Crewcall never closes tabs, deletes runs, merges code or touches credentials.
- Tested on macOS with cmux Nightly. tmux is written but not yet tested on a real machine.

## Add the skill
This repository is itself the skill. Clone it into your agent's skills folder, for example:
```
git clone https://github.com/danielraffel/crewcall ~/.claude/skills/crewcall
```
For Codex use `~/.codex/skills/crewcall`. Then ask: "Plan this and start a crew."

## Licence
MIT
