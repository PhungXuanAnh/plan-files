.PHONY: help lint test behavioral-eval check-installs injected-content plan-overview \
        install-skill-copilot install-skill-claude-code install-skill-codex install-skill-grok install-skill-agy install-skill-kiro install-skills \
        install-hook-copilot install-hook-claude-code install-hook-codex install-hook-grok install-hook-agy install-hooks \
        install-copilot install-claude-code install-codex install-grok install-agy install-commands install-global install \
        sync-upstream sync-upstream-rebase sync-upstream-merge install-hooks-json

help: ## Show this help
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z_-]+:.*?## / {printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

TEST_FILES := $(wildcard tests/test-*.py tests/test-*.sh)
TEST_JOBS ?= 4

# py_compile accepts a call to a name that does not exist; pyflakes reports it.
lint: ## Report undefined and unused Python names (needs pyflakes)
	@git ls-files -z '*.py' | xargs -0 python3 -m pyflakes

# One line per passing file; a failing file prints its whole output and fails the target.
test: lint ## Run planning contract tests, TEST_JOBS files at a time
	@printf '%s\n' $(TEST_FILES) | xargs -P $(TEST_JOBS) -I{} bash -c ' \
		case {} in *.py) runner=python3 ;; *) runner=bash ;; esac; \
		if output=$$($$runner {} 2>&1); then echo "ok   {}"; else echo "FAIL {}"; echo "$$output"; exit 1; fi'

behavioral-eval: ## Run isolated long-run planning-memory evaluation
	@python3 "$(SKILL_SRC)/scripts/behavioral_eval.py"

# ---------------------------------------------------------------------------
# Global installation. Hook configs are samples so this repository does not
# register a second project-local hook layer. Copilot links its sample globally.
# Claude Code and Codex merge their samples into regular global config files so
# unrelated settings/hooks survive; hook commands dispatch to this repository.
# ---------------------------------------------------------------------------
REPO_ROOT := $(shell git rev-parse --show-toplevel)
SKILL_SRC := $(REPO_ROOT)/skills/plan-files

CODEX_SKILL := $(HOME)/.codex/skills/plan-files
CODEX_HOOKS := $(HOME)/.codex/hooks.json
CLAUDE_CODE_SKILL := $(HOME)/.claude/skills/plan-files
CLAUDE_CODE_SETTINGS := $(HOME)/.claude/settings.json
CLAUDE_CODE_HOOKS := $(HOME)/.claude/hooks/plan-files
COPILOT_SKILL := $(HOME)/Dropbox/Work/copilot/skills/plan-files
COPILOT_HOOKS := $(HOME)/Dropbox/Work/copilot/hooks/plan-files.json
KIRO_SKILL := $(HOME)/.kiro/skills/plan-files
GROK_HOME ?= $(HOME)/.grok
GROK_SKILL := $(GROK_HOME)/skills/plan-files
GROK_HOOKS := $(GROK_HOME)/hooks/plan-files.json
# Antigravity CLI (agy) reads skills and one shared, name-keyed hooks.json from here.
AGY_HOME ?= $(HOME)/.gemini/config
AGY_SKILL := $(AGY_HOME)/skills/plan-files
AGY_HOOKS := $(AGY_HOME)/hooks.json
# Short command names; hook messages use them only while PATH resolves them to this checkout.
COMMAND_DIR ?= $(HOME)/.local/bin
GLOBAL_COMMANDS := plan_state.py plan_edit.py plan_checkpoint.py pwf-bind-codex pwf-bind-claude pwf-bind-copilot pwf-bind-grok pwf-bind-agy
# Tests assert the full-path spellings, so they run without the installed names;
# the short-name contract test puts its own command directory on PATH.
TEST_PATH := $(shell printf '%s' "$$PATH" | tr ':' '\n' | grep -vxF '$(COMMAND_DIR)' | paste -sd: -)
test behavioral-eval: export PATH := $(TEST_PATH)
# The outermost marker or repository above a test workspace would become its root, so TMPDIR must have none.
TEST_TMPDIR := $(shell cd "$${TMPDIR:-/tmp}" && \
	if [ "$$(env -u CLAUDE_PROJECT_DIR bash '$(SKILL_SRC)/scripts/resolve-project-root.sh')" = "$$(pwd -P)" ] \
	&& [ ! -e .plan-files ]; then pwd -P; else echo /tmp; fi)
test behavioral-eval: export TMPDIR := $(TEST_TMPDIR)

CODEX_HOOKS_SRC := $(REPO_ROOT)/.codex/hooks.json.sample
CLAUDE_CODE_SETTINGS_SRC := $(REPO_ROOT)/.claude/settings.json.sample
CLAUDE_CODE_HOOKS_SRC := $(REPO_ROOT)/.claude/hooks/plan-files
COPILOT_HOOKS_SRC := $(REPO_ROOT)/.github/hooks/plan-files.json.sample
GROK_HOOKS_SRC := $(REPO_ROOT)/.grok/hooks/plan-files.json.sample
AGY_HOOKS_SRC := $(REPO_ROOT)/.agy/hooks/plan-files.json.sample

define link_path
	@target='$(1)'; dest='$(2)'; \
	mkdir -p "$$(dirname "$$dest")"; \
	if [ -L "$$dest" ]; then \
		current=$$(readlink "$$dest"); \
		if [ "$$current" = "$$target" ]; then \
			echo "  already linked: $$dest -> $$target"; \
		else \
			ln -sfn "$$target" "$$dest"; \
			echo "  relinked: $$dest -> $$target"; \
		fi; \
	elif [ -e "$$dest" ]; then \
		backup="$$dest.bak.$$(date +%Y%m%d%H%M%S)"; \
		mv "$$dest" "$$backup"; \
		ln -s "$$target" "$$dest"; \
		echo "  backed up: $$backup"; \
		echo "  linked: $$dest -> $$target"; \
	else \
		ln -s "$$target" "$$dest"; \
		echo "  linked: $$dest -> $$target"; \
	fi
endef

define check_path
	@if [ -L '$(1)' ]; then \
		echo "LINK    $(1) -> $$(readlink '$(1)')"; \
	elif [ -e '$(1)' ]; then \
		echo "FILE    $(1)"; \
	else \
		echo "MISSING $(1)"; \
	fi
endef

check-installs: ## Show global skill/hook install status
	$(call check_path,$(CODEX_SKILL))
	$(call check_path,$(CODEX_HOOKS))
	$(call check_path,$(CLAUDE_CODE_SKILL))
	$(call check_path,$(CLAUDE_CODE_SETTINGS))
	$(call check_path,$(CLAUDE_CODE_HOOKS))
	$(call check_path,$(COPILOT_SKILL))
	$(call check_path,$(COPILOT_HOOKS))
	$(call check_path,$(GROK_SKILL))
	$(call check_path,$(GROK_HOOKS))
	$(call check_path,$(AGY_SKILL))
	$(call check_path,$(AGY_HOOKS))
	$(call check_path,$(KIRO_SKILL))
	@for name in $(GLOBAL_COMMANDS); do \
		if [ -L "$(COMMAND_DIR)/$$name" ]; then echo "LINK    $(COMMAND_DIR)/$$name -> $$(readlink "$(COMMAND_DIR)/$$name")"; \
		else echo "MISSING $(COMMAND_DIR)/$$name"; fi; \
	done

install-skill-codex: ## Link skill into global Codex skills
	$(call link_path,$(SKILL_SRC),$(CODEX_SKILL))

install-hook-codex: ## Install global Codex hook wrapper without overwriting unrelated hooks
	@python3 scripts/install-codex-hooks.py "$(CODEX_HOOKS_SRC)" "$(CODEX_HOOKS)"

install-codex: install-skill-codex install-hook-codex ## Link Codex skill and hook JSON globally

install-skill-claude-code: ## Link skill into global Claude Code skills
	$(call link_path,$(SKILL_SRC),$(CLAUDE_CODE_SKILL))

install-hook-claude-code: ## Merge Claude Code hooks into global settings
	$(call link_path,$(CLAUDE_CODE_HOOKS_SRC),$(CLAUDE_CODE_HOOKS))
	@python3 scripts/install-claude-hooks.py "$(CLAUDE_CODE_SETTINGS_SRC)" "$(CLAUDE_CODE_SETTINGS)"

install-claude-code: install-skill-claude-code install-hook-claude-code ## Install Claude Code skill and hooks globally

install-skill-copilot: ## Link skill into global GitHub Copilot skills
	$(call link_path,$(SKILL_SRC),$(COPILOT_SKILL))

install-hook-copilot: ## Link sample hook JSON into global GitHub Copilot hooks
	$(call link_path,$(COPILOT_HOOKS_SRC),$(COPILOT_HOOKS))

install-copilot: install-skill-copilot install-hook-copilot ## Link GitHub Copilot skill and hook JSON globally

install-skill-grok: ## Link skill into the selected GROK_HOME
	$(call link_path,$(SKILL_SRC),$(GROK_SKILL))

install-hook-grok: ## Install native hooks into the selected GROK_HOME without touching sibling JSON files
	@python3 scripts/install-grok-hooks.py "$(GROK_HOOKS_SRC)" "$(GROK_HOOKS)"

install-grok: install-skill-grok install-hook-grok ## Install the skill and native hooks into the selected GROK_HOME

install-skill-agy: ## Link skill into the selected AGY_HOME (Antigravity CLI)
	$(call link_path,$(SKILL_SRC),$(AGY_SKILL))

install-hook-agy: ## Add the plan-files entry to AGY_HOME/hooks.json without touching other hook names
	@python3 scripts/install-agy-hooks.py "$(AGY_HOOKS_SRC)" "$(AGY_HOOKS)"

install-agy: install-skill-agy install-hook-agy ## Install the skill and hooks for Antigravity CLI (agy)

install-skill-kiro: ## Link skill into global Kiro skills
	$(call link_path,$(SKILL_SRC),$(KIRO_SKILL))

install-skills: install-skill-codex install-skill-claude-code install-skill-copilot install-skill-grok install-skill-agy install-skill-kiro ## Link skills globally

install-hooks: install-hook-codex install-hook-claude-code install-hook-copilot install-hook-grok install-hook-agy ## Install hook JSON/settings globally

install-commands: ## Link short planning command names into COMMAND_DIR (default ~/.local/bin, must be on PATH)
	$(call link_path,$(SKILL_SRC)/scripts/plan_state.py,$(COMMAND_DIR)/plan_state.py)
	$(call link_path,$(SKILL_SRC)/scripts/plan_edit.py,$(COMMAND_DIR)/plan_edit.py)
	$(call link_path,$(SKILL_SRC)/scripts/plan_checkpoint.py,$(COMMAND_DIR)/plan_checkpoint.py)
	$(call link_path,$(REPO_ROOT)/.codex/hooks/plan-files/scripts/bind-session.sh,$(COMMAND_DIR)/pwf-bind-codex)
	$(call link_path,$(REPO_ROOT)/.claude/hooks/plan-files/scripts/bind-session.sh,$(COMMAND_DIR)/pwf-bind-claude)
	$(call link_path,$(REPO_ROOT)/.github/hooks/scripts/bind-session.sh,$(COMMAND_DIR)/pwf-bind-copilot)
	$(call link_path,$(REPO_ROOT)/.grok/hooks/plan-files/scripts/bind-session.sh,$(COMMAND_DIR)/pwf-bind-grok)
	$(call link_path,$(REPO_ROOT)/.agy/hooks/plan-files/scripts/bind-session.sh,$(COMMAND_DIR)/pwf-bind-agy)

install-global install: install-skills install-hooks install-commands ## Install skills, hook JSON/settings and short command names globally

# ---------------------------------------------------------------------------
injected-content: ## Show what the post-tool-use hook would inject from the active plan.md
	@python3 "$(SKILL_SRC)/scripts/plan_state.py" context $(if $(PLAN),"$(PLAN)")

plan-overview: ## Show bounded state, fingerprints, and budgets for the active plan
	@python3 "$(SKILL_SRC)/scripts/plan_state.py" overview $(if $(PLAN),"$(PLAN)")

# ----------------------------------------------------------------------------
# Upstream sync (origin = PhungXuanAnh fork, upstream = OthmanAdi original)
# ----------------------------------------------------------------------------

sync-upstream: sync-upstream-rebase ## Alias for sync-upstream-rebase

sync-upstream-rebase: ## Fetch upstream and rebase current branch onto upstream/<branch>
	@branch=$$(git rev-parse --abbrev-ref HEAD); \
	echo ">>> fetching upstream..."; \
	git fetch upstream --prune; \
	echo ">>> rebasing $$branch onto upstream/$$branch..."; \
	git rebase upstream/$$branch; \
	echo ">>> done. push with: git push --force-with-lease origin $$branch"

sync-upstream-merge: ## Fetch upstream and MERGE upstream/<branch> into current branch (no rebase)
	@branch=$$(git rev-parse --abbrev-ref HEAD); \
	echo ">>> fetching upstream..."; \
	git fetch upstream --prune; \
	echo ">>> merging upstream/$$branch into $$branch..."; \
	git merge upstream/$$branch --no-edit; \
	echo ">>> done. push with: git push origin $$branch"
