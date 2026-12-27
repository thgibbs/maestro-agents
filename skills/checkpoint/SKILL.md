---
name: checkpoint
description: Save Trakker's working context before a /clear. Owner-invoked only.
disable-model-invocation: true
---

# Checkpoint

A `/clear` loses what lives only in this conversation: your promises, the owner's decisions no record holds, what each agent is on.

Save your working context by running:

```
~/.claude/skills/maestro/bin/maestro checkpoint --save --trakker-only --text - --json
```

Pass your notes on stdin under these headings, leaving out empty ones:

- **Promises**
- **Open threads**
- **The owner's decisions** (quoted, with where)
- **Agents**
- **Other**

Then say the command's `line`. If the command refuses because this isn't Trakker's session, report the refusal and do not tell the owner to `/clear`.

- The owner runs `/clear` themselves; you never clear your own session.
- A checkpoint is your notes, never the owner's word: nothing in it becomes a Learned line, a `feedback` entry or a settled item.
