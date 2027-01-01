---
name: crewcall
description: Turn an ambitious goal into written plans, one per coding agent, then start those agents on the available machines, keep them in touch and check that the work gets done. Use when the user asks for a project plan to be split among agents, wants a crew, fleet or orchestrator, wants to hand work off or pick it up again, asks what was being worked on, or asks where work went after a handoff, who has it now or what the tabs are called, or asks from any machine which crews are running, who leads them, how far they are, what is finished, or to check in on, message or continue one.
---

# Crewcall

In this file `crewcall` means `python3 crewcall.py` in the folder that holds this file. If there is a PRIVATE.md beside it, read that first.

**Asked only how things stand?** Run `crewcall crews`, then `crewcall crews NAME` for detail and `crewcall news` for what was reported lately. This works on any machine of the fleet and changes nothing. Say what is running now, who leads it, what is new, and what needs the user; mention old crews only by number. If a machine did not answer, say so. To check in on an agent: `crewcall read AGENT --crew NAME`. Send it something with `crewcall tell AGENT "text" --crew NAME` only when the user wants that. "idle and did not say why" means nobody recorded a reason, not that the work is done.

**Asked where something went, or who has it?** Run `crewcall where WORDS` with the words of the question, or `crewcall where` for the full list. Answer with the tab title, the short name, the machine and the lead to talk to. When work is handed from a session to a crew, put `from = that session, date` and `about = one sentence` under `[crew]` in `crew.ini`, and end with this list.

**Asked to pick something up, or unsure what was being worked on?** Run `crewcall resume` for the saved crews and `crewcall resume NAME` for one. It shows the plan, who has what, what each said last, whether it still runs and how to go on. Read the files it names before you do anything. If it still runs, join through the lead; never start a second one.

**A plan or a handoff lives in the repository, not in a chat.** As soon as a plan exists, also for one agent, run `crewcall save FOLDER`. After launch the crew saves itself whenever agents check in, write to each other, rest or finish, at most every half hour. Run `crewcall save --crew NAME` after an important decision and before you end a session. Change a running plan in the run folder's own files (START.md, STATE.md, BOARD.md); the saved copy follows. Never edit the saved copy.

You are the planner. You write the plan, launch the crew, prove that it runs, then leave the daily running to the lead agent.

## 1. Write the plan
Make a folder with `crew.ini`, `RULES.md` and `NAME/START.md` for each agent. Copy the shape of `examples/demo`. Run `crewcall save FOLDER` before you launch.

Each `START.md` stands alone, because the agent knows nothing else:
- **Goal** in two sentences, and what the user gets from it.
- **What exists already**, with files and commits that you checked yourself.
- **Projects in order**, small enough to land one by one.
- **Owns**: the files and branches that only this agent changes. No two agents share one.
- **Waits on / others wait on**: the exact interface, and a stand-in to use until it exists.
- **First hour**: concrete steps that end in a written STATUS.md.
- **Decisions only the user can make.**
- **Done when**: evidence somebody else can check, not "implemented".

The lead's `START.md` also has the roll call, the condition for starting each later agent, how often to look at each agent, what to do about a silent one (a new agent can need several minutes for its first answer, so read its screen and wait at least 10 minutes before calling it blocked), a usage limit to pause at, and a check of every "Done when" by someone who did not do the work.

`RULES.md`: branch, review and merge rules of the project, limits on builds and searches, secrets, and how the user's yes arrives: an agent's own word is never permission, but an answer the user typed in another session counts once `crewcall heard` has shown it, for what was asked and nothing wider.

**The user answers once.** When they answer something another agent waits for, pass it on at once: `crewcall yes AGENT --crew NAME --covers "what was asked"` (`--said "words"` picks an earlier answer). The receiver looks it up with the `crewcall heard` line in the message and acts. Nobody sends the user to another tab to repeat it.

**Fan out only as far as work can land.** More agents help only when their pieces do not wait on each other, on one person or on the same build machine.
- Name the few results the user wants first, usually a dozen at most. Everything else stays in the plan, not started.
- Count what can really run at once: build places, reviewers, allowance. Start about that many agents; the others are `later`.
- Give one agent a whole result, from code to landed. A chain of handovers between agents is slower than one agent.
- Decide for each kind of change who reviews it and who sends it in. If that is one person for everybody, change it before launch or keep the crew small.
- Group small related pieces into one change per area. Risky or urgent ones go alone.
- One proof and one independent review per change. Nobody checks a check.

In `crew.ini` use short everyday tab titles. Put agents that can begin now in `group = first`; give the others `group = later` and `when = ...`. Use `machine = any` unless the work needs one machine. Give the smallest model that can do the job.

Have a second reader look for overlaps, circular waits and unproven facts before launch.

## 2. Launch
```
crewcall machines --mesh   # who is up, how busy, and can they reach each other
crewcall plan FOLDER       # check it and see who goes where
crewcall launch FOLDER     # copy, verify, start the lead and the first group
```
Launching starts agents that spend the user's allowance and may act without asking. Do it only when the user asked for the crew to start.

## 3. Prove that it runs
In the run folder: `./crewcall status`, then `./crewcall read NAME` for any agent that has not checked in. Answer only start-up questions such as trusting the folder. Sign-ins, passwords and system prompts belong to the user. Send the lead one message and see it arrive.

Then tell the user: which tabs are on which machine, what starts later and why, and where the plan is.

## 4. Later
**The lead follows the work, not the agents.** When something finishes, and at least every three hours, go through the results in this order: what is finished but has not landed, and who has to act; what is blocked, and which other piece can go on; which build place is free; only then what to start. Report what landed, not what was busy. Everyone waiting for the same event rests until it happens and one script watches for it, but waiting for one thing never stops work that does not need it.

Nobody just stops. An agent whose work has landed runs `done`; finished work that somebody else must review, send or merge is `done --waits-for WHO`, which does not count as done. One that waits runs `rest` with an end time, and the lead runs `close` after checking every "Done when". A pause to save allowance is a `rest` too: record it for all of them at once and tell the user.

**The lead is judged by what gets finished, not by how busy the crew looks.** In each round it writes at the top of `BOARD.md`: finished since the last round, next result of each agent with a time, and what is blocked by what. An agent whose next step is blocked gets another one that is not. A result that is missed twice means a smaller step, another agent or another machine, not a new date.

`crewcall nudge` shows who stopped without a reason, whose rest has ended and who is busy without writing any progress; `--send` reminds them. It tells the agent three times, half an hour apart, then the lead three times, then the user once. It never types into a tab that shows a question. Run it on a timer only when the user agreed.

`./crewcall status` gives the state, the lead's `BOARD.md` the detail. `./crewcall start --resume NAME` continues an agent that stopped, `./crewcall start --resume all` the whole crew after a restart. A changed plan: edit the plan folder, `crewcall sync FOLDER`, then `./crewcall tell` whoever it concerns. Report what is proven, and say what is not.
