---
name: completion-summary
description: Write a short summary of a finished piece of work, in eight fixed sections. Use when asked for a completion summary or to use the completion-summary skill.
---

# Completion summary

Write a summary of the work that's finished, for someone who approved the plan and now wants to know what was done. It
must fit on about one screen. Use these sections, in this order, each under its own `## ` heading exactly as written
here. **Leave out a section with nothing in it, heading and all.** Never write "None" under a heading.

```
## Problem
## Solution shape
## New components
## Behaviour changes
## Edge cases
## Departures from the plan
## How it was verified
## Left undone and known limits
```

- **Problem:** what was wrong or missing, and for whom, in two or three sentences.
- **Solution shape:** how it works now, at the level of a design sketch: the parts and how they fit, not the code.
- **New components:** what didn't exist before, such as a command, an API endpoint, a program, a database table, a
  file format or a setting. One line each: its name and what it's for.
- **Behaviour changes:** what existing things now do differently, and what someone who used them before will notice.
- **Edge cases:** the cases you considered, one line each, with how each was decided.
- **Departures from the plan:** where the work differs from the plan that was approved, and why. Include anything
  found to be wrong in the plan itself.
- **How it was verified:** at a high level, such as unit tests (and whether each new test was seen to fail with its code
  broken), a full test run, screenshots approved, an automatic playthrough, a review. Say what was not verified.
- **Left undone and known limits:** what wasn't done, what's known not to work, and the follow-up issues that cover
  them, by number.

## Rules

- Don't list the pull requests, their states or their commits: the reader sees those elsewhere. Name a PR only where a
  point needs it, such as "the migration is in #512".
- Write plain prose and short lists. No tables, no code beyond a name in backticks, no text before the first heading.
- Say what is true now, not the history of how you got there.
- Only state what you know. If something wasn't checked, say so under "How it was verified".
