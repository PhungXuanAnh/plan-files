# skill: internal (run by hooks and adapters, not by the agent)
"""Shared PreToolUse ownership, restore-readiness and maintenance gate."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys

from feedback_transport import contains_path, render, valid_file
from hook_runtime import (LockedLog, bind_command, classify, doc_path, enter_project_root, helper_command, json_text,
                          plan_file, planning_disabled, privacy_key, script_path, shell_quote, state)

ALLOW = "{}"
LOGGED_TASK = re.compile(r"\b(plan|candidate|owned|target)=(\S+)")


def tool_command(payload: object) -> str:
    """The shell command a tool call runs, trimmed per line like the hook logs record it."""
    if not isinstance(payload, dict):
        return ""
    value = payload["tool_input"] if payload.get("tool_input") else payload.get("toolInput")
    if isinstance(value, dict):
        value = value.get("command") or value.get("cmd")
    if not isinstance(value, str):
        return ""
    return "\n".join(line.strip() for line in value.split("\n")).rstrip("\n")


class PreToolGate:
    def __init__(self, arguments: list[str], raw: str):
        self.provider = arguments[0] if arguments else ""
        self.bind_tool = arguments[1] if len(arguments) > 1 else ""
        self.reason_limit = (arguments[3] if len(arguments) > 3 else "") or "0"
        self.explain = len(arguments) > 4 and arguments[4] == "--explain"
        self.claim_options = ["--dry-run"] if self.explain else []
        self.raw = raw
        try:
            self.payload = json.loads(raw)
        except ValueError:
            self.payload = None
        self.session = ""
        self.feedback_file = ""
        self.command = ""
        self.log_file: LockedLog | None = None
        self.bind_name = os.path.basename(self.bind_tool)
        self.bind_global_name = f"pwf-bind-{self.provider}"

    # --- helpers ---------------------------------------------------------------

    def log(self, message: str) -> None:
        if self.explain:
            if "decision=" not in message:
                return
            rule = message.split("decision=", 1)[1].split(" ", 1)[0]
            if "reason=" in message:
                rule += ":" + message.split("reason=", 1)[1].split(" ", 1)[0]
            print(f"rule={rule}", file=sys.stderr)
            return
        message = message.split(" command=", 1)[0]
        if self.session:
            message = message.replace(f"session={self.session}", f"session={privacy_key(f'{self.provider}:{self.session}')}")
        message = LOGGED_TASK.sub(lambda field: f"{field[1]}={privacy_key(field[2])}", message)
        if self.log_file is not None:
            self.log_file(f"provider={self.provider} {message}")

    def block(self, reason: str) -> str:
        if not self.explain and self.feedback_file:
            try:
                return json.dumps(render(Path(self.feedback_file), reason, int(self.reason_limit)), ensure_ascii=False) + "\n"
            except (OSError, ValueError, IndexError):
                reason = ("[plan-files] Could not create the recovery file. Stop to receive recovery guidance; "
                          "do not release the plan merely to bypass this denial.")
        return json_text({"decision": "block", "reason": reason})

    def classify_ok(self, *args: str) -> bool:
        return classify(*args, stdin=self.raw).ok

    def classify_output(self, *args: str) -> str:
        return classify(*args, stdin=self.raw).output

    def maintenance_allowed(self, plan_dir: str) -> bool:
        return self.classify_ok(plan_dir)

    def subagent_call(self) -> bool:
        return self.classify_ok("subagent-call")

    def routing_verb(self, task: str) -> str:
        """The routing action a call to the bind adapter takes, recognized from its tool input."""
        if self.bind_name not in self.command and self.bind_global_name not in self.command:
            return ""
        return self.classify_output("routing-verb", self.bind_tool, os.getcwd(), task)

    def state_output(self, *args: str) -> str:
        return state(*args).output

    def mark(self, marker: str) -> None:
        state(marker, self.provider, self.session, "mark")

    def tool_name(self) -> str:
        if not isinstance(self.payload, dict):
            return ""
        name = self.payload.get("tool_name") or self.payload.get("toolName") or ""
        return name if isinstance(name, str) else ""

    def tool_input(self) -> object:
        if not isinstance(self.payload, dict):
            return None
        return self.payload.get("tool_input") or self.payload.get("toolInput")

    def plan_label(self, plan_dir: str) -> str:
        return os.path.basename(plan_dir)

    def bind_line(self, verb: str, task: str, suffix: str = "") -> str:
        root, task_arg = shell_quote(os.getcwd()), shell_quote(task)
        return f"PWF_PROJECT_ROOT={root} {self.binder} {verb} {task_arg}{suffix}"

    # --- gate ------------------------------------------------------------------

    def run(self) -> str:
        enter_project_root()
        if not self.explain:
            self.log_file = LockedLog("pre-tool-use.log")
        self.binder = bind_command(self.provider, self.bind_tool)
        name = self.tool_name()
        self.log(f"event=PreToolUse input_bytes={len(self.raw.rstrip(chr(10)))}")
        self.log(f"tool_call tool_name={name}")
        if not self.provider or not os.access(self.bind_tool, os.X_OK):
            self.log("decision=allow reason=invalid-adapter-config")
            return ALLOW
        if planning_disabled():
            self.log("decision=allow reason=planning-disabled")
            return ALLOW
        self.session = state("session-id", stdin=self.raw).output
        if not self.session:
            self.log("decision=allow reason=no-verified-session")
            return ALLOW
        os.environ["PWF_SESSION_ADAPTER"] = self.provider
        os.environ["PWF_SESSION_ID"] = self.session
        self.event = state("event-id", stdin=self.raw).output
        if not self.explain and self.event:
            state("event-record", self.provider, self.session, self.event)
        if self.classify_ok("hook-diagnostic"):
            self.log("decision=allow-hook-diagnostic")
            return ALLOW
        self.feedback_file = self.state_output("feedback-file", self.provider, self.session)
        # Any tool carrying this session's generated feedback path passes, whatever else it does.
        if self.feedback_file and self.feedback_allows():
            self.log(f"session={self.session} decision=allow-feedback-read tool={name}")
            return ALLOW
        self.command = tool_command(self.payload)
        self.name = name
        for gate in (self.health_gate, self.record_skill_read, self.mutation_gate, self.unrouted_gate):
            decision = gate()
            if decision is not None:
                return decision
        return self.owned_gate()

    def feedback_allows(self) -> bool:
        path = Path(self.feedback_file)
        try:
            return valid_file(path) and contains_path(self.tool_input(), str(path))
        except (OSError, ValueError):
            return False

    def health_gate(self) -> str | None:
        """Corrupt or duplicate ownership never silently becomes a nonparticipant."""
        health = state("health", self.provider, self.session)
        if health.ok:
            return None
        report = (health.stdout + health.stderr).rstrip("\n")
        recovery_task = self.state_output("owned-task", self.provider, self.session)
        if recovery_task and self.routing_verb(recovery_task) in {"handoff", "reclaim"}:
            return ALLOW
        repair_plan = self.state_output("repair-path", self.provider, self.session)
        if repair_plan and self.maintenance_allowed(repair_plan):
            return ALLOW
        if self.classify_ok("read-only"):
            return ALLOW
        return self.block(f"[plan-files] Invalid session ownership: {report}. Diagnose the session state before mutation; read-only tools remain allowed.")

    def record_skill_read(self) -> None:
        """Record a read of the skill entrypoint before any gate can reject it."""
        self.skill_doc = doc_path("SKILL.md")
        self.skill_read_now = False
        if os.path.isfile(self.skill_doc) and self.classify_output("names-skill-doc", self.skill_doc):
            self.skill_read_now = True
            if not self.explain:
                self.mark("skill-loaded")
            self.log(f"session={self.session} skill_read=observed tool={self.name}")

    def mutation_gate(self) -> str | None:
        mutation = classify("mutation-plan-id", os.getcwd(), stdin=self.raw)
        self.mutation_plan = mutation.output
        if mutation.returncode == 2:
            self.log(f"session={self.session} decision=block-ambiguous-plan-mutation tool={self.name}")
            return self.block("[plan-files] PLAN MUTATION BLOCKED. This tool call targets Markdown in more than one planning task. Split it into one plan directory per call so session ownership is deterministic.")
        self.plan_dir = self.state_output("resolve", self.provider, self.session)
        target = self.mutation_plan
        if not target:
            return None
        if self.plan_dir:
            owned = self.plan_label(self.plan_dir)
            if owned != target:
                self.log(f"session={self.session} owned={owned} target={target} decision=block-plan-conflict tool={self.name}")
                return self.block(f"[plan-files] PLAN MUTATION BLOCKED. This session owns '{owned}', but the tool call targets plan '{target}'. There is no command that can switch ownership within this turn: release only works once a new user prompt flips this session's lease to pending, which has not happened yet, and re-claiming '{target}' will fail the same way. Do not retry release/claim/bind, and do not inspect internal .sessions state files to work around this. Instead: keep this tool call scoped to '{owned}' for the rest of this turn, or stop and ask the user whether '{target}' is genuinely a separate task before touching it — do not decide unilaterally.")
            return None
        if not os.path.isfile(plan_file(f"{os.getcwd()}/tmp/plan-files/{target}")):
            reservation = state("reserve", self.provider, self.session, target, "--event", self.event, *self.claim_options)
            if not reservation.ok:
                return self.block(f"[plan-files] PLAN CREATION BLOCKED. {(reservation.stdout + reservation.stderr).rstrip(chr(10))}")
            self.log(f"session={self.session} plan={target} decision=allow-new-plan-creation tool={self.name}")
            if not self.explain and self.event:
                state("event-record", self.provider, self.session, self.event)
            return ALLOW
        claim = state("claim", self.provider, self.session, target, *self.claim_options)
        self.plan_dir = claim.output
        if not claim.ok or not self.plan_dir:
            candidate = self.state_output("pending-candidate", self.provider, self.session)
            if candidate == target:
                return self.block_until_routed(candidate)
            scope = candidate or "another task or concurrent claim"
            self.log(f"session={self.session} target={target} decision=block-plan-claim tool={self.name} status={claim.returncode}")
            return self.block(f"[plan-files] PLAN MUTATION BLOCKED. The call targets '{target}', but this session is pending for {scope}. Resolve that ownership first; the hook will not overwrite it.")
        self.log(f"session={self.session} plan={target} decision=auto-claim-plan-mutation tool={self.name}")
        if not self.explain and self.event:
            state("event-record", self.provider, self.session, self.event)
        return None

    def unrouted_gate(self) -> str | None:
        if self.plan_dir:
            return None
        candidate = self.state_output("pending-candidate", self.provider, self.session)
        if not candidate:
            self.log(f"session={self.session} decision=allow reason=no-pending-candidate tool={self.name}")
            return ALLOW
        if self.subagent_call():
            self.log(f"session={self.session} candidate={candidate} decision=allow-subagent-unrouted tool={self.name}")
            return ALLOW
        verb = self.routing_verb(candidate)
        # A validated routing command may include the skill read in the same call.
        if (verb and not self.explain
                and self.classify_ok("routing-skill-read", self.skill_doc, self.bind_tool, os.getcwd(), candidate)):
            self.mark("skill-loaded")
        if verb in {"clarify", "discuss", "tools", "ack-rejected"}:
            self.log(f"session={self.session} candidate={candidate} decision=allow-routing-{verb} tool={self.name}")
            return ALLOW
        # Reading the skill is how the agent learns to classify this very prompt.
        if self.skill_read_now:
            self.log(f"session={self.session} candidate={candidate} decision=allow-skill-read-before-routing tool={self.name}")
            return ALLOW
        # A host may reload session environment only when the shell's cwd changes.
        if self.classify_ok("directory-change"):
            self.log(f"session={self.session} candidate={candidate} decision=allow-cd-before-routing tool={self.name}")
            return ALLOW
        if (self.state_output("route-status", self.provider, self.session) == "waiting"
                and self.classify_ok("question-tool")):
            self.log(f"session={self.session} candidate={candidate} decision=allow-question-while-waiting tool={self.name}")
            return ALLOW
        if verb in {"bind", "reclaim", "release"}:
            self.log(f"session={self.session} candidate={candidate} decision=allow-routing-{verb} tool={self.name}")
            return ALLOW
        # The call named the adapter, so it was a routing attempt the recognizer refused.
        if not verb and (self.bind_name in self.command or self.bind_global_name in self.command):
            return self.block_until_routed(candidate, "[plan-files] ROUTING COMMAND NOT RECOGNIZED: copy the command for your class below exactly as printed and run it as its own call (literal absolute paths, no shell variables or substitutions; only read-only commands may follow it, so run helpers and scripts in the next call).\n")
        return self.block_until_routed(candidate)

    def block_until_routed(self, candidate: str, preface: str = "") -> str:
        """Refuse the call and name the routing command for each way this prompt can relate to the candidate."""
        reason = state("candidate-context", candidate, self.bind_tool).output
        if not reason:
            reason = (f"[plan-files] OWNERSHIP ACTION REQUIRED (not a permission failure and not an external blocker). Candidate '{candidate}' is pending for this prompt. Do not stop or report that the environment is blocked. Resolve ownership now by running exactly one action: SAME task -> {self.bind_line('bind', candidate)} OR DIFFERENT task -> {self.bind_line('release', candidate)}. After bind/release succeeds, retry the original tool call.")
        self.log(f"session={self.session} candidate={candidate} decision=block-ownership tool={self.name} command={self.command[:180]}")
        if not self.explain:
            self.mark("routing-required")
        return self.block(preface + reason)

    def allowed_hint(self) -> str:
        refusal = self.classify_output("maintenance-refusal", self.plan_dir)
        static = (f"Still allowed: read-only diagnosis; native Edit/Write with an explicit file_path inside {self.plan_dir}; helpers in {script_path('').rstrip('/')}; a quoted-delimiter cat heredoc to one literal .md in the plan, then only read-only commands. "
                  "Inline Python/custom shell cannot prove its write scope by naming plan paths, even as arguments: switch to native Edit/Write or a supported helper. "
                  "A chain or substitution passes only if every part is read-only or a helper; otherwise the whole command is blocked.")
        return f"{refusal} {static}" if refusal else static

    def owned_gate(self) -> str:
        plan_dir = self.plan_dir
        task = self.plan_label(plan_dir)
        discuss_line = self.bind_line("discuss", task)
        release_line = self.bind_line("release", task)
        activate_line = self.bind_line("bind", task, ' --reason "user authorization for execution"')
        owned_routing = self.routing_verb(task)
        background = self.classify_output("planning-background-warning")
        if background:
            return self.block(background)
        plan = plan_file(plan_dir)
        maintenance_action = (f"Run: {helper_command('plan_state.py')} budgets {shell_quote(plan)}. "
                              "Then archive/consolidate completed material in the owned plan; preserve unfinished work.")
        if owned_routing in {"discuss", "handoff", "tools", "ack-rejected"}:
            self.log(f"session={self.session} plan={task} decision=allow-routing-discuss tool={self.name}")
            return ALLOW
        if self.state_output("route-status", self.provider, self.session) == "discussing":
            return self.discussion_gate(task, owned_routing, activate_line)
        discussion_hint = (f"If the user requested only discussion of this plan/workflow, run exactly: {discuss_line}. "
                           "This permits a discussion Stop while keeping execution gated; do not use it to pause authorized implementation.")

        # Imported only for a session that owns a plan: the parser costs other sessions about 10 ms per call.
        import hook_plan_checks as checks
        # Invalid format/profile/status blocks execution before Stop, including legacy plans.
        integrity = checks.integrity_warning(plan, checks.read_plan(plan))
        if integrity:
            if self.maintenance_allowed(plan_dir):
                self.log(f"session={self.session} plan={task} integrity=required decision=allow-integrity-repair tool={self.name}")
                return ALLOW
            return self.block(f"{integrity} Operational mutation is blocked until plan integrity is repaired. {self.allowed_hint()}")

        compaction = checks.budget_warning(plan_dir)
        if compaction:
            if self.maintenance_allowed(plan_dir):
                self.log(f"session={self.session} plan={task} maintenance=required decision=allow-maintenance tool={self.name}")
                return ALLOW
            reason = f"[plan-files] MAINTENANCE ACTION REQUIRED. {maintenance_action} {self.allowed_hint()} Questions remain allowed. Budgets are rechecked each call. {compaction} {discussion_hint}"
            self.log(f"session={self.session} plan={task} maintenance=required decision=block-compaction tool={self.name} command={self.command[:180]}")
            return self.block(reason)

        restore = checks.restore_warning(plan_dir, with_discussion=True)
        if restore:
            if self.mutation_plan or self.maintenance_allowed(plan_dir):
                self.log(f"session={self.session} plan={task} restore=required decision=allow-restore-repair tool={self.name}")
                return ALLOW
            self.log(f"session={self.session} plan={task} restore=required decision=block-restore-state tool={self.name}")
            return self.block(f"{restore} Operational mutation waits until restore-check passes. {self.allowed_hint()}")

        # A settled plan cannot record this prompt's work; reopening it is plan maintenance, so it stays runnable.
        reopen = checks.settled_plan_warning(plan_dir, os.getcwd(), discuss_line, release_line)
        if reopen and not self.maintenance_allowed(plan_dir) and not self.subagent_call():
            self.log(f"session={self.session} plan={task} reopen=required decision=block-settled-plan tool={self.name}")
            return self.block(f"{reopen} {self.allowed_hint()}")

        # Last gate: concrete plan faults above are the more actionable blocker.
        if (os.path.isfile(self.skill_doc)
                and not state("skill-loaded", self.provider, self.session, "check").ok
                and not self.maintenance_allowed(plan_dir)):
            self.log(f"session={self.session} plan={task} decision=block-skill-unloaded tool={self.name}")
            return self.block(f"[plan-files] SKILL NOT LOADED. Read {self.skill_doc} before operational work on the owned plan; it defines the format contract, the checkpoint protocol, and where these scripts live. Reading it once clears this gate for the session. If the rules are already in your context, read the file anyway so the gate can observe it. {self.allowed_hint()}")

        self.log(f"session={self.session} plan={task} maintenance=ok restore=ok decision=allow tool={self.name}")
        return ALLOW

    def discussion_gate(self, task: str, owned_routing: str, activate_line: str) -> str:
        """A discussion turn records decisions and findings; it does not advance execution state."""
        if owned_routing == "bind":
            return ALLOW
        plan_dir = self.plan_dir
        if self.classify_output("plan-op-class", plan_dir) == "advance":
            self.log(f"session={self.session} plan={task} decision=block-discussion-advance tool={self.name} command={self.command[:180]}")
            return self.block(f"[plan-files] DISCUSSION ONLY — RECORD IT, DO NOT ADVANCE IT. This call changes execution state. Record decisions/findings or reports under {plan_dir}/artifacts instead. If this prompt already authorizes execution, run: {activate_line}. Otherwise wait for a new user prompt. Needing a tool is not authorization; the candidate and unfinished work are preserved.")
        if self.subagent_call():
            self.log(f"session={self.session} plan={task} decision=allow-subagent-during-discussion tool={self.name}")
            return ALLOW
        if self.maintenance_allowed(plan_dir):
            self.log(f"session={self.session} plan={task} decision=allow-discussion-maintenance tool={self.name}")
            return ALLOW
        # A question whose answer is written down outside every plan still gets its file.
        if self.classify_ok("outside-every-plan", os.getcwd()):
            self.log(f"session={self.session} decision=allow-discussion-non-plan-write tool={self.name}")
            return ALLOW
        change = self.classify_output("system-change")
        if change:
            self.log(f"session={self.session} plan={task} decision=block-discussion-change tool={self.name}")
            return self.block(f"[plan-files] DISCUSSION ONLY. `{change}` changes files, a repository, a service or remote data, and a discussion only reads and records. If this prompt already authorizes that work, run: {activate_line}. Otherwise answer without it, or wait for a new user prompt.")
        if self.classify_ok("delegation-tool"):
            self.log(f"session={self.session} plan={task} decision=allow-discussion-delegation tool={self.name}")
            return ALLOW
        # A shell command with no recognizable write cannot disturb the plan, whatever it runs.
        if self.classify_ok("non-mutating-shell"):
            self.log(f"session={self.session} plan={task} decision=allow-discussion-non-mutating tool={self.name}")
            return ALLOW
        self.log(f"session={self.session} plan={task} decision=block-discussion tool={self.name} command={self.command[:180]}")
        refusal = self.classify_output("maintenance-refusal", plan_dir)
        refusal = f"{refusal} " if refusal else ""
        return self.block(f"[plan-files] DISCUSSION ONLY. This call writes and its targets cannot be located. {refusal}Use a native write tool with an explicit path, a supported planning helper, or literal cp/cat report write. Reads, questions, and owned-plan records remain allowed. If this prompt already authorizes execution, run: {activate_line}. Otherwise wait for a new user prompt.")


def pre_tool_gate(arguments: list[str], raw: str) -> str:
    return PreToolGate(arguments, raw).run()
