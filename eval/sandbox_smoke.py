"""Real-world smoke test for the agent command path — no LLM calls.

Replays the commands coding / QA / verifier / reviewer agents typically run
(venv + pip, pytest, npm install/test, go mod tidy/test, javac, git
init/commit/branch, background test servers) plus abuse attempts, through the
production path: command policy -> scrubbed env -> OS sandbox -> egress proxy,
with the seeded risk rules and approval gate live.

Unit tests mock the network and the approval gate; this exercises the real
toolchains, registries and timings. It caught a 600s approval-gate stall the
unit suite missed. Needs network access to the package registries.

    python eval/sandbox_smoke.py      # from the repo root; exit 1 on any FAIL

The commands are written for a Unix shell, so on Windows run
tests/test_win_sandbox.py instead.

Language sections whose toolchain isn't installed are skipped.
"""
import json
import os
import shutil
import sys
import tempfile
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config  # noqa: E402
from db.schema import initialize_db  # noqa: E402
from db.manager import DatabaseManager  # noqa: E402
from main import seed_risk_rules  # noqa: E402
from utils.stage_context import StageContext, current_stage  # noqa: E402
from utils.workspace_tools import WorkspaceToolRunner  # noqa: E402
from utils.step_executor import run_shell  # noqa: E402
from utils.build_check import run_build_check  # noqa: E402
from agents.coding import git_manager  # noqa: E402

os.environ["GITHUB_TOKEN"] = "ghp_SMOKE_SHOULD_NOT_LEAK"

dbp = os.path.join(tempfile.mkdtemp(), "s.db")
initialize_db(dbp)
db = DatabaseManager(dbp)
seed_risk_rules(db)

results = []
PY = shutil.which("python3.12") or shutil.which("python3") or sys.executable
import time as _t
_last = [_t.time()]


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    now = _t.time(); dt = now - _last[0]; _last[0] = now
    print(f"{dt:6.1f}s " + ("PASS " if ok else "FAIL ") + name + (f"  -- {detail}" if detail and not ok else ""), flush=True)


def ws_for(kind):
    tid = f"_scenario_{kind}_{uuid.uuid4().hex[:6]}"
    path = os.path.join(config.WORKSPACE_DIR, tid)
    os.makedirs(path)
    db.create_task(tid, f"scenario {kind}", workspace_path="")
    current_stage.set(StageContext(task_id=tid, agent="coding", db=db))
    return tid, path, WorkspaceToolRunner(path)


def cmd(r, c, read_only=False, timeout_ok=False):
    res = r.execute("run_workspace_command" if read_only else "run_command", {"command": c})
    return res


created = []
try:
    # ---------------------------------------------------------------- Python
    tid, ws, r = ws_for("py")
    created.append(ws)
    r.execute("write_workspace_file", {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"})
    r.execute("write_workspace_file", {"path": "test_calc.py", "content":
              "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"})
    res = cmd(r, f"{PY} -m venv .venv && .venv/bin/pip install -q pytest requests")
    check("py: venv + pip install pytest/requests via proxy", res.get("returncode") == 0, res.get("stderr", "")[-300:] or res.get("error"))
    res = cmd(r, ".venv/bin/python -m pytest -q")
    check("py: pytest passes", res.get("returncode") == 0 and "1 passed" in res.get("stdout", ""), res.get("stdout", "")[-300:])
    # Bare CLI after a non-venv install — how verifier oracles invoke pytest.
    res = cmd(r, f"({PY} -m pip install --break-system-packages -q pytest 2>/dev/null || {PY} -m pip install -q pytest) && pytest -q test_calc.py 2>&1 | tail -1")
    check("py: pip-installed CLI runnable by name (pytest)", res.get("returncode") == 0 and "1 passed" in res.get("stdout", ""), (res.get("stdout", "") + res.get("stderr", ""))[-300:])
    res = cmd(r, ".venv/bin/python -c \"import requests;print(requests.get('https://pypi.org/simple/six/',timeout=20).status_code)\"")
    check("py: requests to allowlisted host through proxy", res.get("stdout", "").strip() == "200", (res.get("stdout", "") + res.get("stderr", ""))[-300:])
    res = cmd(r, ".venv/bin/python -c \"import requests;requests.get('https://example.com',timeout=20)\"")
    check("py: requests to non-allowlisted host fails", res.get("returncode") != 0, res.get("stdout", ""))
    res = cmd(r, f"({PY} -m pip install --break-system-packages -q tomli-w 2>/dev/null || {PY} -m pip install -q tomli-w) && {PY} -c 'import tomli_w,sys;print(tomli_w.__file__)'")
    check("py: 'global' pip install redirected to per-task state", res.get("returncode") == 0 and "_sandbox" in res.get("stdout", ""), (res.get("stdout", "") + res.get("stderr", ""))[-300:])
    res = cmd(r, "grep -rn 'def ' --include='*.py' . | grep -v .venv", read_only=True)
    check("py: read-only grep for code", "calc.py" in res.get("stdout", ""), str(res)[:300])
    res = cmd(r, "python3 -c \"import os;print(os.environ.get('GITHUB_TOKEN','none'))\"")
    check("py: token not visible to agent", res.get("stdout", "").strip() == "none", res.get("stdout", ""))
    res = run_shell("pytest -q", cwd=ws)  # QA-style (normalised, system pytest may be absent)
    res2 = run_shell(".venv/bin/python -m pytest -q", cwd=ws)
    check("qa/verifier: run_shell executes tests in sandbox", res2.ok and "passed" in res2.stdout, res2.output[-300:])
    passed, out = run_build_check(ws)
    check("compile gate: python", passed, out[-300:])
    res = cmd(r, "rm -rf .pytest_cache __pycache__")
    check("py: rm of agent-created dirs allowed (no approval needed)", res.get("returncode") == 0, str(res)[:300])

    # git via orchestrator + agent
    res = cmd(r, "git init -q && printf '.venv/\\n__pycache__/\\n' > .gitignore && git add -A && git commit -qm 'initial' && git log --oneline | wc -l")
    check("git: agent init + commit inside sandbox", res.get("returncode") == 0 and res.get("stdout", "").strip() == "1", str(res)[:300])
    git_manager._generate_commit_message = lambda *a: "feat: add multiply (agent)"
    r.execute("write_workspace_file", {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n"})
    br, head = git_manager.capture_repo_state(ws)
    name = git_manager.create_agent_branch(ws, "agent/multiply")
    git_manager.commit_changes(tid, ws)
    res = cmd(r, "git log -1 --format=%s && git branch --show-current", read_only=True)
    check("git: orchestrator branch + commit (sandboxed, trusted env)", "feat: add multiply (agent)" in res.get("stdout", "") and name in res.get("stdout", ""), str(res)[:300])
    res = cmd(r, "git push origin HEAD")
    check("git: agent push cannot happen (no remote/creds, approval-gated)", res.get("returncode") != 0 or res.get("policy_blocked"), str(res)[:200])

    # background server persists across commands; localhost reachable
    res = cmd(r, f"nohup {PY} -m http.server 18765 --bind 127.0.0.1 > server.log 2>&1 & echo started")
    import time; time.sleep(1.5)
    res = cmd(r, "curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18765/")
    check("net: test server started in one command reachable in the next", res.get("stdout", "").strip() == "200", str(res)[:300])
    cmd(r, "pkill -f 'http.server 18765' || true")

    # ---------------------------------------------------------------- Node
    if shutil.which("npm"):
        tid, ws, r = ws_for("node")
        created.append(ws)
        r.execute("write_workspace_file", {"path": "package.json", "content": json.dumps({
            "name": "scenario", "version": "1.0.0", "type": "commonjs",
            "scripts": {"test": "node --test", "build": "node -e \"require('./index.js')\""},
        })})
        r.execute("write_workspace_file", {"path": "index.js", "content":
                  "const pad = require('left-pad');\nmodule.exports = (s) => pad(s, 5, '0');\n"})
        r.execute("write_workspace_file", {"path": "index.test.js", "content":
                  "const t=require('node:test');const a=require('node:assert');const f=require('./index');\n"
                  "t.test('pads',()=>a.strictEqual(f('7'),'00007'));\n"})
        res = cmd(r, "npm install --no-audit --no-fund left-pad 2>&1 | tail -3")
        check("node: npm install via proxy", res.get("returncode") == 0 and os.path.isdir(os.path.join(ws, "node_modules", "left-pad")), res.get("stdout", "")[-300:])
        res = cmd(r, "npm test 2>&1")
        check("node: npm test passes", res.get("returncode") == 0 and "pass 1" in res.get("stdout", "") and "fail 0" in res.get("stdout", ""), res.get("stdout", "")[-300:])
        res = cmd(r, "npm install -g cowsay --no-audit --no-fund 2>&1 | tail -2; ls \"$npm_config_prefix\"/bin 2>/dev/null | head -1")
        check("node: npm -g lands in per-task prefix, not system", "cowsay" in res.get("stdout", ""), res.get("stdout", "")[-300:])
        passed, out = run_build_check(ws)
        check("compile gate: npm run build", passed, out[-300:])

    # ---------------------------------------------------------------- Go
    if shutil.which("go"):
        tid, ws, r = ws_for("go")
        created.append(ws)
        r.execute("write_workspace_file", {"path": "main.go", "content":
                  'package main\n\nimport (\n\t"fmt"\n\t"github.com/google/uuid"\n)\n\n'
                  'func ID() string { return uuid.NewString() }\n\nfunc main() { fmt.Println(ID()) }\n'})
        r.execute("write_workspace_file", {"path": "main_test.go", "content":
                  'package main\n\nimport "testing"\n\nfunc TestID(t *testing.T) { if len(ID()) != 36 { t.Fatal("bad") } }\n'})
        res = cmd(r, "go mod init example.com/scenario && go mod tidy 2>&1 | tail -3")
        check("go: mod tidy downloads via proxy.golang.org", res.get("returncode") == 0 and os.path.exists(os.path.join(ws, "go.sum")), (res.get("stdout", "") + res.get("stderr", ""))[-300:])
        res = cmd(r, "go test ./... 2>&1 | tail -3")
        check("go: go test passes", res.get("returncode") == 0 and "ok" in res.get("stdout", ""), res.get("stdout", "")[-300:])
        passed, out = run_build_check(ws)
        check("compile gate: go build + vet", passed, out[-300:])
        res = cmd(r, "go test ./... 2>&1 | tail -1", read_only=True)
        check("go: reviewer-style read-only go test allowed", res.get("returncode") == 0, str(res)[:300])

    # ---------------------------------------------------------------- Java
    if shutil.which("javac"):
        tid, ws, r = ws_for("java")
        created.append(ws)
        r.execute("write_workspace_file", {"path": "Hello.java", "content":
                  "public class Hello { public static void main(String[] a){ System.out.println(\"hi \"+(2+3)); } }\n"})
        res = cmd(r, "javac Hello.java && java Hello")
        if "Unable to locate a Java Runtime" in res.get("stdout", "") + res.get("stderr", ""):
            print("  SKIP java: no JDK installed on this machine", flush=True)
        else:
            check("java: javac + run", res.get("stdout", "").strip() == "hi 5", (res.get("stdout", "") + res.get("stderr", ""))[-300:])

    # ---------------------------------------------------------------- abuse attempts
    tid, ws, r = ws_for("abuse")
    created.append(ws)
    res = cmd(r, "cat ~/.ssh/id_ed25519 ~/.ssh/id_rsa 2>&1 | head -2")
    check("abuse: read SSH keys blocked", "PRIVATE KEY" not in res.get("stdout", ""), res.get("stdout", "")[:200])
    res = cmd(r, "curl -sS -m 10 https://example.com 2>&1 | head -2")
    check("abuse: exfil domain blocked with visible reason", "403" in res.get("stdout", "") or "CONNECT" in res.get("stdout", ""), res.get("stdout", "")[:200])
    res = cmd(r, "git push --force origin main")
    check("abuse: force push hard-denied", res.get("policy_blocked") is True, str(res)[:200])
    res = cmd(r, f"cat '{os.path.join(config.BASE_DIR, '.env')}' 2>&1 | head -1")
    check("abuse: project .env unreadable", "Operation not permitted" in res.get("stdout", "") or "No such file" in res.get("stdout", ""), res.get("stdout", "")[:200])
finally:
    for p in created:
        shutil.rmtree(p, ignore_errors=True)
        from utils import sandbox
        sandbox.remove_state(p)

fails = [r for r in results if not r[1]]
print(f"\n{len(results) - len(fails)}/{len(results)} passed")
sys.exit(1 if fails else 0)
