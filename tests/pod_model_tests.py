"""Pod functional tests for the single-source model defaults (scripts/common/models.json).

Run the real scripts in a real pod (local scripts copied over the image), no LLM call:

    PYTHONPATH=. python3 tests/test_pod_functional.py --tests model-default,model-override,model-bad-alias,model-tiers

model-default    no flag, no AI_MODEL      -> SELECTED_MODEL is the JSON default
model-override   --model low / AiModel env -> alias resolved, flag beats env
model-bad-alias  --model <typo>            -> job fails before cloning, message lists the aliases
skill-cli-config run_skill writes the acli profiles (entrypoint.sh does not run in Formicary)
model-tiers      implement-style tier export + settings.json written from the JSON
gateway-dns-failure  claude cannot resolve the gateway host: the error shown in Slack leads with that cause, not the CLI warnings
"""

from __future__ import annotations

from pathlib import Path
from types import ModuleType

from scripts.common.models import resolve_model

YAML_DIR = Path(__file__).resolve().parents[2] / "formicary" / "docs" / "examples"
MODEL_SCRIPTS = [
    "scripts/common/models.py", "scripts/common/models.json", "scripts/common/claude_runner.py", "scripts/common/config.py",
    "scripts/skill/run_skill.py", "scripts/skill/flags.py", "scripts/adhoc/run_skill.py", "scripts/analyze/run_pr_audit.py",
    "scripts/check_connectivity.py", "scripts/common/atlassian_cli.py", "scripts/common/git_utils.py", "scripts/common/acli_fallback.py", "scripts/common/pr_context.py",
]
# Variables a Formicary job could still carry; none may influence the default.
_CLEAR = ("AI_MODEL", "AI_MODEL_TIER", "AI_MODEL_OVERRIDE", "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
          "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_API_KEY", "SLACK_BOT_TOKEN", "CLAUDE_CODE_USE_BEDROCK")


def build_tests(h: ModuleType) -> dict:
    for rel in MODEL_SCRIPTS:
        if rel not in h._SCRIPTS_TO_COPY:
            h._SCRIPTS_TO_COPY.append(rel)

    def skill_env(base_env, workspace, raw_args, **extra):
        env = {k: v for k, v in base_env.items() if k not in _CLEAR and not k.startswith(("JIRA_", "BITBUCKET_"))}
        env.update({"WORKSPACE_DIR": workspace, "DEFAULT_TRACKER": "github", "RAW_ARGS": raw_args, **extra})
        return env

    # Stops at the Claude call (no credentials): everything before it, including SELECTED_MODEL, is real.
    RUN = "mkdir -p $WORKSPACE_DIR/logs\npython3 -m scripts.skill.run_skill 2>&1 | tail -15\n"

    def test_default(base_env):
        result = h.TestResult("model-default")
        with h.pod_fixture("model-default") as pod:
            step = h.exec_step(pod, "run-default", RUN, skill_env(base_env, "/workspace/model_default", "ask -- say hello"), timeout=240)
            result.steps.append(step)
            err = h._check_values(step, {"SELECTED_MODEL": resolve_model()})
            if err:
                return h._fail(result, step, err)
        return h._pass(result, f"no flag / no AI_MODEL -> models.json default {resolve_model()}")

    def test_override(base_env):
        result = h.TestResult("model-override")
        with h.pod_fixture("model-override") as pod:
            low = h.exec_step(pod, "run-flag", RUN, skill_env(base_env, "/workspace/model_flag", "ask --model low -- say hello"), timeout=240)
            result.steps.append(low)
            err = h._check_values(low, {"SELECTED_MODEL": resolve_model(tier="low")})
            if err:
                return h._fail(result, low, err)
            high = h.exec_step(pod, "run-param-vs-flag", RUN, skill_env(
                base_env, "/workspace/model_param", "ask -- say hello", AI_MODEL_OVERRIDE="high"), timeout=240)
            result.steps.append(high)
            err = h._check_values(high, {"SELECTED_MODEL": resolve_model(tier="high")})
            if err:
                return h._fail(result, high, err)
            both = h.exec_step(pod, "run-flag-beats-param", RUN, skill_env(
                base_env, "/workspace/model_both", "ask --model opus -- say hello", AI_MODEL_OVERRIDE="low"), timeout=240)
            result.steps.append(both)
            err = h._check_values(both, {"SELECTED_MODEL": resolve_model(requested="opus")})
            if err:
                return h._fail(result, both, err)
        return h._pass(result, "--model low, AiModel=high and flag-over-param all resolved through models.json")

    def test_bad_alias(base_env):
        result = h.TestResult("model-bad-alias")
        with h.pod_fixture("model-bad") as pod:
            step = h.exec_step(pod, "run-typo", "mkdir -p $WORKSPACE_DIR/logs\npython3 -m scripts.skill.run_skill 2>&1 | tail -8; echo \"::add-task-context RC::${PIPESTATUS[0]}\"",
                               skill_env(base_env, "/workspace/model_bad", "ask --model opuss -- say hello"), timeout=120)
            result.steps.append(step)
            err = h._check_values(step, {"RC": "1"})
            if err:
                return h._fail(result, step, err)
            if "unknown model 'opuss'" not in step.stdout or "sonnet" not in step.stdout:
                return h._fail(result, step, f"error must name the typo and list the aliases:\n{step.stdout[-400:]}")
            if "SELECTED_TRACKER" in step.stdout or "cloned" in step.stdout:
                return h._fail(result, step, "a bad --model must fail before the clone")
        return h._pass(result, "typo in --model -> exit 1 before cloning, message lists the valid aliases")

    def implement_block() -> str:
        """The tier-selection shell lines of the real ai-gh-implement.yaml (so the test follows the workflow, not a copy)."""
        lines = (YAML_DIR / "ai-gh-implement.yaml").read_text().splitlines()
        start = next(i for i, l in enumerate(lines) if "COMPLEXITY=$(cat /workspace/plan_complexity.txt" in l)
        end = next(i for i in range(start, len(lines)) if 'echo "[implement] complexity=' in lines[i])
        block = lines[start:end + 1]
        indent = len(block[0]) - len(block[0].lstrip())
        return "\n".join(l[indent:] for l in block)

    def test_tiers(base_env):
        result = h.TestResult("model-tiers")
        env = {k: v for k, v in base_env.items() if k not in _CLEAR}
        block = implement_block()
        with h.pod_fixture("model-tiers") as pod:
            step = h.exec_step(pod, "tiers", f"""
# the implement task: tier from the plan (the YAML's own lines), model from models.json
mkdir -p /workspace
for c in low medium high bogus; do
  echo "$c" > /workspace/plan_complexity.txt
  ( {block}
    echo "::add-task-context TIER_$c::$(python3 -c "from scripts.common.config import load_config; print(load_config()['AI_MODEL'])" 2>&1 | tail -1)" )
done
unset AI_MODEL_TIER
export HOME=/tmp/home-models; mkdir -p $HOME/.claude; echo '{{"enabledPlugins":{{"x":true}},"env":{{"ANTHROPIC_DEFAULT_OPUS_MODEL":"stale"}}}}' > $HOME/.claude/settings.json
python3 -c "
from pathlib import Path; from scripts.common.claude_runner import write_bedrock_settings
write_bedrock_settings(Path.home() / '.claude' / 'settings.json')"
python3 - <<'PYEOF'
import json, os
s = json.load(open(os.path.expanduser("~/.claude/settings.json")))
print("::add-task-context SETTINGS_OPUS::" + s["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"])
print("::add-task-context SETTINGS_KEPT::" + str(s.get("enabledPlugins") == {{"x": True}}))
PYEOF
""", env, timeout=120)
            result.steps.append(step)
            err = h._check_values(step, {
                "TIER_low": resolve_model(tier="low"), "TIER_medium": resolve_model(tier="medium"),
                "TIER_high": resolve_model(tier="high"), "TIER_bogus": resolve_model(tier="medium"),
                "SETTINGS_OPUS": resolve_model(requested="opus"), "SETTINGS_KEPT": "True"})
            if err:
                return h._fail(result, step, err)
        return h._pass(result, "the workflow's own tier lines: plan complexity -> tier -> model through load_config; settings.json refreshed from models.json, other keys kept")

    def test_cli_config(base_env):
        """Formicary bypasses entrypoint.sh: run_skill must create the acli profiles itself."""
        result = h.TestResult("skill-cli-config")
        env = {k: v for k, v in base_env.items() if not k.startswith(("JIRA_", "BITBUCKET_"))}
        env.update({"HOME": "/tmp/home-cli", "JIRA_BASE_URL": "https://example.invalid", "JIRA_EMAIL": "me@example.com",
                    "JIRA_API_TOKEN": "fake-jira", "BITBUCKET_USERNAME": "me@example.com", "BITBUCKET_TOKEN": "fake-bb",
                    "BITBUCKET_WORKSPACE": "acme", "WORKSPACE_DIR": "/workspace/cli_cfg", "DEFAULT_TRACKER": "jira",
                    "QA_USERNAME": "qa-user", "NPM_TOKEN": "npm-secret", "SKILL_ENV_PASSTHROUGH": "NPM_TOKEN", "UNRELATED_SECRET": "x"})
        with h.pod_fixture("skill-cli-config") as pod:
            step = h.exec_step(pod, "cli-config", r'''
mkdir -p $HOME $WORKSPACE_DIR
python3 - <<'PYEOF'
from scripts.common.config import load_config
from scripts.adhoc.run_skill import _setup_environment
_setup_environment(load_config())
PYEOF
python3 - <<'PYEOF'
from scripts.common.claude_runner import build_claude_env
e = build_claude_env()
print("::add-task-context SHELL_CREDS::" + ",".join(k for k in ("BITBUCKET_TOKEN", "JIRA_API_TOKEN", "QA_USERNAME", "NPM_TOKEN", "UNRELATED_SECRET") if k in e))
PYEOF
echo "::add-task-context ACLI_FILE::$(test -s $HOME/.config/acli/config.json && echo yes || echo no)"
echo "::add-task-context JIRA_FILE::$(test -s $HOME/.config/jira/.config.yml && echo yes || echo no)"
echo "::add-task-context ACLI_MODE::$(stat -c %a $HOME/.config/acli/config.json)"
# the profile must resolve: an unreachable host or bad credentials is fine, "profile not found" is the bug
command -v acli > /dev/null || { echo "::add-task-context ACLI_BINARY::missing"; exit 1; }
python3 - <<'PYEOF'
import subprocess
r = subprocess.run(["acli", "-p", "bitbucket", "-o", "json", "bitbucket", "workspace", "get", "acme"], capture_output=True, text=True, timeout=60)
out = (r.stdout + r.stderr).strip()
print("    acli:", out[:160].replace("\n", " | "))
# fake credentials: reaching the API and being rejected ("API error 401") proves the profile and its token were used
print("::add-task-context PROFILE_USED::" + ("yes" if "API error" in out else "no"))
PYEOF
''', env, timeout=150)
            result.steps.append(step)
            err = h._check_values(step, {"ACLI_FILE": "yes", "JIRA_FILE": "yes", "ACLI_MODE": "600", "PROFILE_USED": "yes",
                                         "SHELL_CREDS": "BITBUCKET_TOKEN,JIRA_API_TOKEN,QA_USERNAME,NPM_TOKEN"})
            if err:
                return h._fail(result, step, err)
        return h._pass(result, "run_skill creates the acli jira+bitbucket profiles (0600); acli used the bitbucket profile to reach the API")

    def test_gateway_dns_failure(base_env):
        """The real CLI in a real pod, gateway host that does not resolve (what a short hostname does off the host's DNS search domain)."""
        result = h.TestResult("gateway-dns-failure")
        env = {k: v for k, v in base_env.items() if k not in _CLEAR and not k.startswith(("JIRA_", "BITBUCKET_"))}
        env.update({"WORKSPACE_DIR": "/workspace/gateway_dns", "CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
                    "ANTHROPIC_BEDROCK_BASE_URL": "http://gateway-does-not-exist.invalid/bedrock"})
        code = (
            "import pathlib\n"
            "from scripts.common import claude_runner as cr\n"
            "cr._YGS_INSTALLED = True\n"
            "cr.write_bedrock_settings(pathlib.Path.home() / '.claude' / 'settings.json')\n"
            "try:\n"
            "    cr.run_claude('hi', working_dir=pathlib.Path('/tmp'), max_turns=1, process_timeout=420)\n"
            "    print('NO_ERROR')\n"
            "except RuntimeError as e:\n"
            "    print('MESSAGE<<' + str(e)[:500] + '>>')\n"
        )
        with h.pod_fixture("gateway-dns-failure") as pod:
            # The CLI retries the unresolvable host for ~4 minutes (a real job took 4m13s) before it reports ENOTFOUND.
            step = h.exec_step(pod, "run-claude", "python3 - <<'PY'\n" + code + "PY\n", env, timeout=480)
            result.steps.append(step)
            if not step.ok:
                return h._fail(result, step, f"exit {step.returncode}: {step.stderr[-300:]}")
            shown = step.stdout.split("MESSAGE<<", 1)[-1]
            checks = [
                ("an error was raised", "MESSAGE<<" in step.stdout),
                ("it leads with the cause", shown.startswith("claude exited with code 1: ")),
                ("ENOTFOUND is in the first 500 characters", "ENOTFOUND" in shown),
                ("it names the fix", "fully qualified" in shown),
                ("the CLI warnings are not in it", "Permission allow rule" not in shown),
            ]
            problems = [name for name, ok in checks if not ok]
            if problems:
                return h._fail(result, step, f"expected: {problems}; got: {shown[:300]!r}")
        return h._pass(result, "message leads with the DNS cause and the fix; no CLI warnings in it")

    return {
        "gateway-dns-failure": test_gateway_dns_failure,
        "skill-cli-config": test_cli_config,
        "model-default": test_default,
        "model-override": test_override,
        "model-bad-alias": test_bad_alias,
        "model-tiers": test_tiers,
    }
