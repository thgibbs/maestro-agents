"""Running what the project's hook plans.

The hook never starts a process that writes (docs/hook-contract.md). It returns steps, and the
code here runs them, every one through proc (the dry run's choke point):

- a step: {"argv", "cwd", "env", "timeout"}, run to its end with its output captured (run_step);
- a script: {"name", "argv", "cwd", "env", "timeout"}, a merge or a deploy's rehearsal, whose
  whole output comes back (run_script);
- a staged plan, where the next step depends on the last one's result (the hook's prepare,
  moving a checkout: fetch, then read where that left it, then move): a generator that yields
  its steps and returns its result. drive runs each step it yields and sends the result back in.

The pin's steps (the cleanup resource, the planners) and a deploy's launch run elsewhere, with
the journal and the launcher: pin.run_pin_plan and supervise.SupervisedDeployRun.
"""

import os
import subprocess

from . import proc


def step_env(step):
    """The environment a step runs with: this process's, plus the step's own "env"."""
    return dict(os.environ, **step["env"]) if step.get("env") else None


def run_step(step):
    """(exit code or None, stdout stripped, the first line of stderr, or why it couldn't run)."""
    try:
        result = proc.run(step["argv"], cwd=step.get("cwd"), capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=step.get("timeout"), env=step_env(step))
    except (OSError, subprocess.SubprocessError) as error:
        return None, "", str(error)
    return result.returncode, result.stdout.strip(), (result.stderr.strip().splitlines() or ["no output"])[0]


def drive(plan):
    """A staged plan carried out: a generator's steps each run by run_step, and its return
    value returned; anything else is already the result."""
    if not hasattr(plan, "send"):
        return plan
    try:
        step = next(plan)
        while True:
            step = plan.send(run_step(step))
    except StopIteration as done:
        return done.value


def run_script(plan):
    """(exit code or None, stdout, stderr) of a planned script, from its cwd, stopped at its
    timeout. With no exit code, stderr says why."""
    name = plan.get("name") or os.path.basename(str(plan["argv"][0]))
    try:
        result = proc.run(plan["argv"], cwd=plan.get("cwd"), capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=plan.get("timeout"), env=step_env(plan))
    except subprocess.TimeoutExpired:
        return None, "", f"{name} took over {plan.get('timeout')} seconds and was stopped"
    except OSError as error:
        return None, "", f"{name} could not run: {error}"
    return result.returncode, result.stdout, result.stderr
