"""Call the local `claude` CLI headlessly and get a JSON object back."""
import json
import re
import shutil
import subprocess

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ClaudeLimit(RuntimeError):
    """The user's Claude plan hit its usage limit - retry after it resets."""


def claude_bin():
    for name in ("claude.cmd", "claude.exe", "claude"):
        hit = shutil.which(name)
        if hit:
            return hit
    return None


def ask_json(prompt: str, cwd, tools: str = "", log=None, timeout=900, model=None) -> dict:
    """tools="" = text only; tools="Read" lets Claude look at images/files (read-only).
    model: e.g. "sonnet" for quick checks; None = the account default (used for the real edit decisions)."""
    exe = claude_bin()
    if not exe:
        raise RuntimeError("claude CLI not found")
    cmd = [exe, "-p", "--tools", tools, "--output-format", "json"]
    if model:
        cmd += ["--model", model]
    if tools:
        cmd += ["--allowedTools", tools]
    p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                       timeout=timeout, cwd=str(cwd), creationflags=NO_WINDOW)
    if log:
        log.write(f"\n--- claude (exit {p.returncode}) ---\n{p.stdout[-6000:]}\n{p.stderr[-2000:]}\n")
        log.flush()
    out = p.stdout.strip()
    limit = re.search(r"(hit your (session|usage|weekly) limit[^\"]*?)(?:\"|$)", out, re.I)
    if limit and p.returncode:
        raise ClaudeLimit("Your Claude plan's usage limit is reached (" +
                          limit.group(1).replace("Â·", "-").replace("·", "-").strip() + ").")
    if re.search(r"authenticat|OAuth|not logged in|/login", out[-2000:] + p.stderr[-2000:], re.I) and p.returncode:
        raise RuntimeError("Claude isn't logged in on the laptop anymore. On the laptop, open a terminal, "
                           "run: claude  - then type /login and sign in. Then tap Try again.")
    try:
        env = json.loads(out)
        if isinstance(env, dict) and "result" in env:
            out = env["result"]
        elif isinstance(env, dict):
            return env
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", out or "", re.S)
    if not m:
        raise RuntimeError(f"Claude returned no JSON (exit {p.returncode})")
    return json.loads(m.group(0))
