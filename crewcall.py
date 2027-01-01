#!/usr/bin/env python3
"""Crewcall: turn a written plan into a crew of coding agents on one or more machines.

Only the Python standard library is used. The same file runs on every machine.
"""
import argparse, base64, configparser, datetime, hashlib, json, os, pathlib, re, shlex, shutil, socket, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor

HERE = pathlib.Path(__file__).resolve().parent
# The command inside a crew's folder. It takes over a newer installed copy first,
# so a crew that started earlier also gets the commands added since.
RUNNER = '''#!/bin/sh
d=$(cd "$(dirname "$0")" && pwd)
PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
n="$HOME/.local/share/crewcall-skill/crewcall.py"
if [ "$n" -nt "$d/crewcall.py" ] && ! cmp -s "$n" "$d/crewcall.py"; then
  cp "$n" "$d/.crewcall.$$" && mv "$d/.crewcall.$$" "$d/crewcall.py"
fi
exec python3 -I "$d/crewcall.py" "$@"
'''
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
CMUX = {"cmux-nightly": ("/Applications/cmux NIGHTLY.app/Contents/Resources/bin/cmux", ["/tmp/cmux-nightly.sock"]),
        "cmux": ("/Applications/cmux.app/Contents/Resources/bin/cmux",
                 ["/tmp/cmux.sock", os.path.expanduser("~/.local/state/cmux/cmux.sock"),
                  os.path.expanduser("~/Library/Application Support/cmux/cmux.sock")])}
PROMPT = ("You are the {name} agent in the {crew} crew. Read START.md in this folder, then ../RULES.md. "
          "First run `../crewcall checkin {name} 'your first step in a few words'` so that the others know you are there. "
          "Then carry out START.md until everything under 'Done when' is proven. Keep STATUS.md in this folder current. "
          "`../crewcall tell NAME 'text'` sends a message to another agent; `../crewcall status` lists everyone. "
          "Never just stop: when everything is proven and has landed run `../crewcall done {name} 'where the proof is'`, and when it is finished but somebody else must review, send or merge it add `--waits-for WHO`; when you must wait run "
          "`../crewcall rest {name} --until TIME --reason 'what you wait for'`.")
os.environ["PATH"] = os.pathsep.join([os.path.expanduser("~/.local/bin"), "/opt/homebrew/bin", "/usr/local/bin", os.environ.get("PATH", "/usr/bin:/bin")])


SAVED = "RESUME.md"     # the page that marks a saved copy and tells a newcomer how to go on


class Problem(Exception):
    pass


def ini(path):
    c = configparser.ConfigParser(interpolation=None)
    c.optionxform = str
    if not c.read(path):
        raise Problem(f"Cannot read {path}")
    return c


# ---- configuration -------------------------------------------------------------------------

class Fleet:
    """The machines, in order of preference, and how an agent is started."""

    def __init__(self, path=None):
        env = os.environ
        path = path or env.get("CREWCALL_CONFIG") or next(
            (p for p in (HERE / "fleet.ini", pathlib.Path("~/.config/crewcall/fleet.ini").expanduser()) if p.exists()), None)
        c = ini(path) if path else configparser.ConfigParser(interpolation=None)
        f = c["fleet"] if c.has_section("fleet") else {}
        self.name = env.get("CREWCALL_FLEET") or f.get("name", "my machines")
        self.root = env.get("CREWCALL_ROOT") or f.get("root", "~/crewcall-runs")
        self.tabs = env.get("CREWCALL_TABS") or f.get("tabs", "auto")
        self.command = env.get("CREWCALL_COMMAND") or f.get("command", "codex {prompt}")
        self.save_to = env.get("CREWCALL_SAVE_TO") or f.get("save_to", "")      # a git repository for plans and progress
        self.save_in = env.get("CREWCALL_SAVE_IN") or f.get("save_in", "crews")
        self.notify = f.get("notify", "")       # a command that shows {text} to the user
        self.resume = env.get("CREWCALL_RESUME") or f.get("resume", "codex resume --last")
        self.machines, self.known = {}, {}
        for s in c.sections():
            if s.startswith("crew "):         # a crew that runs outside root
                self.known[s[5:].strip()] = dict(path=c[s]["path"], lead=c[s].get("lead", "lead"))
            if s.startswith("machine "):
                n, m = s[8:].strip(), c[s]
                self.add(n, m.get("ssh", n), m.getfloat("weight", 1), m.getint("max_agents", 4), m.getfloat("min_free_gb", 20))
        if env.get("CREWCALL_MACHINES"):      # "studio*3,laptop=me@laptop.local*1", best first
            old, self.machines = self.machines, {}
            for item in filter(None, (x.strip() for x in env["CREWCALL_MACHINES"].split(","))):
                host, _, weight = item.partition("*")
                n, _, target = host.partition("=")
                o = old.get(n, {"ssh": n, "weight": 1, "max_agents": 4, "min_free_gb": 20})
                self.add(n, target or o["ssh"], float(weight or o["weight"]), o["max_agents"], o["min_free_gb"])
        if not self.machines:
            self.add("here", "local", 1, 8, 5)

    def add(self, n, ssh, weight, most, disk):
        if not NAME.match(n):
            raise Problem(f"Machine name '{n}' must be lower-case letters, digits and dashes")
        if ssh.startswith("-") or not re.match(r"^[\w.@:-]+$", ssh):
            raise Problem(f"Unsafe ssh name for {n}: {ssh}")
        self.machines[n] = dict(ssh=ssh, weight=weight, max_agents=most, min_free_gb=disk)

    def write(self, path):
        c = configparser.ConfigParser(interpolation=None)
        c["fleet"] = dict(name=self.name, root=self.root, tabs=self.tabs, command=self.command, resume=self.resume, save_to=self.save_to, save_in=self.save_in)
        for n, m in self.machines.items():
            c[f"machine {n}"] = {k: str(v) for k, v in m.items()}
        with open(path, "w") as f:
            c.write(f)


class Crew:
    """A plan folder: crew.ini, RULES.md and NAME/START.md for each agent."""

    def __init__(self, folder):
        self.dir = pathlib.Path(folder).expanduser().resolve()
        c = ini(self.dir / "crew.ini")
        head = c["crew"] if c.has_section("crew") else {}
        self.name = head.get("name", self.dir.name)
        self.lead = head.get("lead", "lead")
        if not NAME.match(self.name):
            raise Problem(f"Crew name '{self.name}' must be lower-case letters, digits and dashes")
        self.agents = {}
        for s in c.sections():
            if s.startswith("agent "):
                n = s[6:].strip()
                if not NAME.match(n) or n in ("tabs", "checkins", "records"):
                    raise Problem(f"Agent name '{n}' cannot be used")
                a = c[s]
                self.agents[n] = dict(title=a.get("title", n), group=a.get("group", "first"), machine=a.get("machine", "any"),
                                      model=a.get("model", ""), effort=a.get("effort", ""), when=a.get("when", ""))
        if self.lead not in self.agents:
            raise Problem(f"crew.ini has no [agent {self.lead}]; the lead keeps everyone on track")
        for n in self.agents:
            if not (self.dir / n / "START.md").is_file():
                raise Problem(f"{n}/START.md is missing")
        if not (self.dir / "RULES.md").is_file():
            raise Problem("RULES.md is missing")

    def files(self):
        keep, live = [], () if (self.dir / SAVED).exists() else ("STATUS.md", "BOARD.md", "NOTES.md", "FOR-YOU.md")
        for p in sorted(self.dir.rglob("*")):
            r = p.relative_to(self.dir)
            if p.is_symlink() or not p.is_file() or r.parts[0] in ("tabs", "checkins", "records", "me", "fleet.ini", "crewcall", "crewcall.py", "placement.ini", "news.log", SAVED):
                continue
            if any(x.startswith(".") or x == "__pycache__" for x in r.parts) or r.name in live:
                continue
            keep.append(r)
        return keep


# ---- running things on a machine ---------------------------------------------------------------

def quoted_home(path):
    """Quote a path for a remote shell but let a leading ~ expand there."""
    return "~/" + shlex.quote(path[2:]) if path.startswith("~/") else shlex.quote(path)


def shell(fleet, machine, me, command, data=None, timeout=40):
    if machine == me or fleet.machines[machine]["ssh"] == "local":
        argv = ["/bin/sh", "-c", command]
    else:
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", fleet.machines[machine]["ssh"], "/bin/sh -c " + shlex.quote(command)]
    try:
        return subprocess.run(argv, input=data if data is not None else b"", stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, b"", b"timed out")


def text(r):
    return r.stdout.decode(errors="replace").strip()


def error(r):
    return (r.stderr.decode(errors="replace").strip().splitlines() or ["failed"])[-1]


def everywhere(fleet, work, names=None):
    names = list(names or fleet.machines)
    with ThreadPoolExecutor(max(1, len(names))) as pool:
        return dict(zip(names, pool.map(work, names)))


PROBE = ("hostname; (sysctl -n hw.ncpu 2>/dev/null || nproc); uptime | sed 's/.*averages*: *//' | tr ',' ' ' | awk '{print $1}'; "
         "df -Pk \"$HOME\" | awk 'NR==2{print int($4/1048576)}'; command -v python3 || echo none")


def probe(fleet):
    """Look at every machine once: who it is, cores, load, free disk."""
    own = socket.gethostname().split(".")[0].lower()

    def look(n):
        r = shell(fleet, n, None, PROBE)
        lines = text(r).splitlines()
        if r.returncode or len(lines) < 5:
            return dict(up=False, why=error(r))
        try:
            return dict(up=True, host=lines[0].split(".")[0].lower(), cores=int(lines[1]), load=float(lines[2]), disk=int(lines[3]), python=lines[4] != "none")
        except ValueError:
            return dict(up=False, why="unexpected answer: " + " / ".join(lines[:5]))
    seen = everywhere(fleet, look)
    me = next((n for n, s in seen.items() if s["up"] and s["host"] == own), None)
    return seen, me


def room(fleet, seen, n, taken):
    """How much a machine can still take. 0 means: nothing more."""
    s, m = seen[n], fleet.machines[n]
    if not s["up"] or not s["python"] or s["disk"] < m["min_free_gb"] or taken >= m["max_agents"]:
        return 0.0
    return m["weight"] * max(0.05, 1 - s["load"] / s["cores"]) / (1 + taken)


def place(fleet, crew, seen, fixed=None):
    """Fixed machines first, then each other agent goes where most room is left."""
    result, taken = {}, {n: 0 for n in fleet.machines}
    for n, a in crew.agents.items():
        want = (fixed or {}).get(n) or (a["machine"] if a["machine"] != "any" else None)
        if want:
            if want not in fleet.machines:
                raise Problem(f"{n} asks for '{want}', which is not in the fleet")
            if not room(fleet, seen, want, 0):
                raise Problem(f"{n} needs {want}, which is unreachable, full or has no python3")
            result[n] = want
            taken[want] += 1
    for n in crew.agents:
        if n not in result:
            best = max(fleet.machines, key=lambda m: room(fleet, seen, m, taken[m]))   # ties: first in the list
            if not room(fleet, seen, best, taken[best]):
                raise Problem(f"No machine has room for {n}. Raise max_agents, free some disk or add a machine.")
            result[n] = best
            taken[best] += 1
    return {n: result[n] for n in crew.agents}


# ---- a run folder on this machine -----------------------------------------------------------------

class Run:
    def __init__(self, folder=HERE):
        self.dir = pathlib.Path(folder)
        if not (self.dir / "me").is_file():
            raise Problem("This command works inside a run folder made by 'crewcall launch'.")
        self.me = (self.dir / "me").read_text().strip()
        self.crew, self.fleet = Crew(self.dir), Fleet(self.dir / "fleet.ini")
        self.placement = dict(ini(self.dir / "placement.ini")["placement"])
        self.path = self.fleet.root.rstrip("/") + "/" + self.crew.name

    def agent(self, n):
        if n not in self.crew.agents:
            raise Problem(f"There is no agent called {n}. Known: {', '.join(self.crew.agents)}")
        return self.crew.agents[n]

    def there(self, machine, *args, **kw):
        cmd = f"cd {quoted_home(self.path)} && exec ./crewcall " + " ".join(shlex.quote(a) for a in args)
        return shell(self.fleet, machine, self.me, cmd, **kw)

    def share(self, kind, n, line):
        (self.dir / kind).mkdir(exist_ok=True)
        (self.dir / kind / n).write_text(line + "\n")

        def send(m):
            if m == self.me:
                return None
            r = shell(self.fleet, m, self.me, f"cat > {quoted_home(self.path + '/' + kind + '/' + n)}", data=(line + "\n").encode(), timeout=15)
            return None if r.returncode == 0 else error(r)
        for m, bad in everywhere(self.fleet, send).items():
            if bad:
                print(f"could not reach {m}: {bad}", file=sys.stderr)

    def tab(self, n):
        self.agent(n)
        p = self.dir / "tabs" / n
        if not p.is_file():
            raise Problem(f"{n} has not been started yet")
        _, machine, kind, surface, workspace, *_ = p.read_text().split()
        if machine not in self.fleet.machines:
            raise Problem(f"{n} is recorded on '{machine}', which is not in the fleet")
        return machine, kind, surface, workspace


# ---- tabs: cmux or tmux --------------------------------------------------------------------------

def call(argv, **kw):
    r = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, **kw)
    if r.returncode:
        raise Problem(error(r))
    return r.stdout.decode(errors="replace")


class Cmux:
    def __init__(self, kind):
        self.bin = os.environ.get("CREWCALL_CMUX_BIN") or CMUX[kind][0]
        sock = next((s for s in CMUX[kind][1] if os.path.exists(s)), None)
        if not os.path.exists(self.bin) or not (sock or os.environ.get("CREWCALL_CMUX_BIN")):
            raise Problem(f"{kind} is not open on this machine")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("CMUX_")}
        self.env.update(CMUX_QUIET="1", **({"CMUX_SOCKET": sock} if sock else {}))

    def do(self, *a):
        return call([self.bin, *a], env=self.env)

    def open(self, title, command, crew):
        ws = (self.do("current-workspace").split() or [""])[0]
        if not ws:
            raise Problem("cmux has no selected workspace")
        out = self.do("new-surface", "--type", "terminal", "--workspace", ws, "--focus", "false", "--command", command)
        ref = re.search(r"surface:\d+", out)
        if not ref:
            raise Problem("cmux did not say which tab it opened: " + out.strip()[:120])
        self.do("rename-tab", "--workspace", ws, "--surface", ref.group(), title)
        for line in self.do("list-pane-surfaces", "--workspace", ws, "--id-format", "both").splitlines():
            w = line.split()
            if ref.group() in w and w.index(ref.group()) + 1 < len(w):
                return w[w.index(ref.group()) + 1], ws
        return ref.group(), ws

    def send(self, surface, ws, line):
        self.do("send", "--workspace", ws, "--surface", surface, "--paste", "--", line)   # refuses over a draft or a dialog
        time.sleep(1)
        self.do("send-key", "--workspace", ws, "--surface", surface, "enter")

    def read(self, surface, ws, lines):
        return self.do("read-screen", "--workspace", ws, "--surface", surface, "--lines", str(lines))


class Tmux:
    """Each crew is one tmux session. tmux cannot tell whether a prompt holds a draft."""

    def __init__(self):
        self.bin = shutil.which("tmux")
        if not self.bin:
            raise Problem("tmux is not installed on this machine")

    def open(self, title, command, crew):
        s = "crew-" + crew
        have = subprocess.run([self.bin, "has-session", "-t", "=" + s], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
        first = ["new-window", "-d", "-t", "=" + s + ":"] if have else ["new-session", "-d", "-s", s]
        pane = call([self.bin, *first, "-P", "-F", "#{pane_id}", "-n", title, command]).strip()
        return pane, s

    def send(self, surface, ws, line):
        buf = f"crewcall-{os.getpid()}"
        call([self.bin, "load-buffer", "-b", buf, "-"], input=line.encode())
        call([self.bin, "paste-buffer", "-d", "-p", "-b", buf, "-t", surface])
        time.sleep(1)
        call([self.bin, "send-keys", "-t", surface, "Enter"])

    def read(self, surface, ws, lines):
        return call([self.bin, "capture-pane", "-p", "-t", surface])


def terminal(kind):
    if kind in CMUX:
        return kind, Cmux(kind)
    if kind == "tmux":
        return kind, Tmux()
    if kind != "auto":
        raise Problem(f"Unknown tabs setting '{kind}': use auto, cmux, cmux-nightly or tmux")
    for k in ("cmux-nightly", "cmux", "tmux"):
        try:
            return terminal(k)
        except Problem:
            pass
    raise Problem("Neither cmux nor tmux is available on this machine")


# ---- commands ----------------------------------------------------------------------------------------

def cmd_machines(a):
    fleet = Fleet()
    seen, me = probe(fleet)
    print(f"{fleet.name}: {len(fleet.machines)} machine(s), most preferred first where weights are equal")
    for n, s in seen.items():
        m = fleet.machines[n]
        if s["up"]:
            print(f"  {n:12} {s['cores']:>3} cores  load {s['load']:<6} {s['disk']:>5} GB free  weight {m['weight']:g}  up to {m['max_agents']} agents"
                  + ("  (this one)" if n == me else "") + ("" if s["python"] else "  NO python3"))
        else:
            print(f"  {n:12} not reachable: {s['why']}")
    if a.mesh:
        for x in fleet.machines:
            for y in fleet.machines:
                if x != y and seen[x]["up"] and fleet.machines[y]["ssh"] != "local":
                    r = shell(fleet, x, me, f"ssh -n -o BatchMode=yes -o ConnectTimeout=6 {shlex.quote(fleet.machines[y]['ssh'])} true")
                    print(f"  {x} -> {y}: {'ok' if r.returncode == 0 else 'NO: ' + error(r)}")


def cmd_plan(a):
    fleet, crew = Fleet(), Crew(a.folder)
    seen, _ = probe(fleet)
    for n, m in place(fleet, crew, seen, earlier(fleet, crew)).items():
        x = crew.agents[n]
        print(f"  {n:14} {x['title']:22} {m:10} {x['group']:8} {x['model']} {x['effort']}")


def earlier(fleet, crew):
    """An agent keeps the machine that it was given in an earlier launch."""
    p = crew.dir / "placement.ini"
    old = dict(ini(p)["placement"]) if p.exists() else {}
    return {n: m for n, m in old.items() if n in crew.agents and m in fleet.machines}


def cmd_sync(a, quiet=False):
    fleet, crew = Fleet(), Crew(a.folder)
    if (crew.dir / "me").exists():
        raise Problem("Sync from the plan folder, not from a run folder.")
    seen, me = probe(fleet)
    if me is None and len(fleet.machines) == 1 and next(iter(fleet.machines.values()))["ssh"] == "local":
        me = next(iter(fleet.machines))
    where = place(fleet, crew, seen, earlier(fleet, crew))
    if (crew.dir / SAVED).exists():           # progress in a saved copy may be older than a run that still exists
        target = quoted_home(fleet.root.rstrip("/") + "/" + crew.name)
        old = [n for n, r in everywhere(fleet, lambda n: shell(fleet, n, me, f"test ! -e {target}/crew.ini", timeout=15)).items() if r.returncode == 1]
        if old:
            raise Problem(f"{crew.name} still exists on {', '.join(old)}. Continue it there with ./crewcall start --resume NAME instead of starting a second one.")
    c = configparser.ConfigParser(interpolation=None)
    c.optionxform = str
    c["placement"] = where
    with open(crew.dir / "placement.ini", "w") as f:
        c.write(f)
    used = [n for n in fleet.machines if n in where.values()]
    slim = Fleet()
    slim.machines = {n: dict(fleet.machines[n]) for n in used}
    tmp = pathlib.Path(__import__("tempfile").mkdtemp(prefix="crewcall-"))
    slim.write(tmp / "fleet.ini")
    shutil.copy(HERE / "crewcall.py", tmp / "crewcall.py")
    (tmp / "crewcall").write_text(RUNNER)
    os.chmod(tmp / "crewcall", 0o755)
    shutil.copy(crew.dir / "placement.ini", tmp / "placement.ini")
    files = [str(r) for r in crew.files()]
    tar = subprocess.run(["tar", "-cf", "-", "-C", str(crew.dir), *["./" + f for f in files], "-C", str(tmp), "./fleet.ini", "./crewcall.py", "./crewcall", "./placement.ini"],
                         stdout=subprocess.PIPE, check=True, env={**os.environ, "COPYFILE_DISABLE": "1"}).stdout
    want = {f: hashlib.sha256((crew.dir / f).read_bytes()).hexdigest() for f in files}
    target = fleet.root.rstrip("/") + "/" + crew.name
    check = "import hashlib,sys\nfor f in sys.stdin.read().splitlines():\n print(hashlib.sha256(open(f,'rb').read()).hexdigest(),f)"

    def send(n):
        go = f"cd {quoted_home(target)}"
        r = shell(fleet, n, me, f"mkdir -p {quoted_home(target + '/tabs')} {quoted_home(target + '/checkins')} {quoted_home(target + '/records')} && {go} && tar -xf - && printf %s {n} > me", data=tar)
        if r.returncode:
            return error(r)
        r = shell(fleet, n, me, f"{go} && PATH=$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH python3 -I -c {shlex.quote(check)}", data="\n".join(files).encode())
        got = dict(reversed(l.split(" ", 1)) for l in text(r).splitlines())
        return None if got == want else "files differ after copying"
    bad = {n: e for n, e in everywhere(fleet, send, used).items() if e}
    for p in tmp.iterdir():
        p.unlink()
    tmp.rmdir()
    if bad:
        raise Problem("; ".join(f"{n}: {e}" for n, e in bad.items()))
    if not quiet:
        print(f"{len(files)} files checked on {', '.join(used)}, in {target}")
    return fleet, crew, me, where, target


def cmd_launch(a):
    fleet, crew, me, where, target = cmd_sync(a)
    group = [n for n, x in crew.agents.items() if x["group"] == "first" and n != crew.lead]
    first = [crew.lead] + group
    r = shell(fleet, where[crew.lead], me, f"cd {quoted_home(target)} && exec ./crewcall start {' '.join(first)}", timeout=60 + 30 * len(first))
    print(text(r))
    if r.returncode:
        raise Problem(error(r))
    print(f"The lead starts the rest when their conditions hold. See everyone: cd {target} && ./crewcall status")


def cmd_start(a):
    run = Run()
    names = [n for n, x in run.crew.agents.items() if x["group"] == a.names[0]] if len(a.names) == 1 and a.names[0] not in run.crew.agents else a.names
    if a.names == ["all"]:
        ended = lambda n: (run.dir / "records" / n).exists() and json.loads((run.dir / "records" / n).read_text())["state"] in ("done", "dropped")
        names = [n for n in sorted(run.crew.agents, key=lambda n: n != run.crew.lead) if (run.dir / "tabs" / n).exists() and not ended(n)]
    if not names:
        raise Problem(f"No agent or group called {a.names[0]}")
    failed = []
    for n in names:
        run.agent(n)
        r = run.there(run.placement[n], "_open", n, *(["--resume"] if a.resume else []), timeout=60)
        print(text(r) if r.returncode == 0 else f"{n} did not start on {run.placement[n]}: {error(r)}")
        failed += [n] if r.returncode else []
    if failed:
        raise Problem("not started: " + ", ".join(failed))


def running(run, n):
    out = call(["ps", "-axo", "command"])
    return any(f"You are the {n} agent in the {run.crew.name} crew." in l for l in out.splitlines())


def cmd_open(a):
    run = Run()
    x = run.agent(a.name)
    if run.placement[a.name] != run.me:
        raise Problem(f"{a.name} belongs on {run.placement[a.name]}, not on {run.me}")
    if running(run, a.name):
        print(f"{a.name} is already running on {run.me}")
        return
    kind, term = terminal(run.fleet.tabs)
    surface, ws = term.open(x["title"], f"{shlex.quote(str(run.dir / 'crewcall'))} _run {a.name}" + (" --resume" if a.resume else ""), run.crew.name)
    run.share("tabs", a.name, f"{a.name} {run.me} {kind} {surface} {ws} {now()}")
    line = record("started", a.name)
    run.share("records", a.name, line)      # an older 'done' or 'rest' no longer holds
    with open(run.dir / "news.log", "a") as f:
        f.write(line + "\n")
    print(f"{a.name}: '{x['title']}' opened on {run.me}")


def cmd_run(a):
    run = Run()
    x = run.agent(a.name)
    os.chdir(run.dir / a.name)
    argv = [w.format(name=a.name, crew=run.crew.name, model=x["model"], effort=x["effort"], prompt=PROMPT.format(name=a.name, crew=run.crew.name))
            for w in shlex.split(run.fleet.resume if a.resume else run.fleet.command)]
    os.execvp(argv[0], argv)


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def cmd_tell(a):
    if a.crew:
        return tell_from_anywhere(a)
    run = Run()
    machine, *_ = run.tab(a.name)
    here = pathlib.Path.cwd()
    who = os.environ.get("CREWCALL_FROM") or (here.relative_to(run.dir).parts[0] if run.dir in here.parents else f"someone on {run.me}")
    line = " ".join(f"[message from {who}] {a.text}".split())
    r = run.there(machine, "_send", a.name, base64.b64encode(line.encode()).decode(), timeout=60)
    if r.returncode:
        raise Problem(f"{a.name} was not told ({error(r)}). Write it in STATUS.md and try later.")
    print(f"told {a.name}")


def cmd_send(a):
    run = Run()
    machine, kind, surface, ws = run.tab(a.name)
    term = terminal(kind)[1]
    line = base64.b64decode(a.data).decode()
    for i in range(4):
        try:
            return term.send(surface, ws, line)
        except Problem as e:
            last = e
            time.sleep(3)
    raise last


def cmd_read(a):
    if a.crew:
        k = one_crew(a.crew, a.name, True)
        got = k["screens"].get(a.name)
        if not got or got["text"] is None:
            raise Problem(f"{a.name}'s screen could not be read" + (f": {got['error']}" if got else ""))
        return print(got["text"])
    run = Run()
    machine, kind, surface, ws = run.tab(a.name)
    if machine != run.me:
        r = run.there(machine, "read", a.name)
        if r.returncode:
            raise Problem(error(r))
        print(text(r))
    else:
        print("\n".join(l.rstrip() for l in terminal(kind)[1].read(surface, ws, 60).splitlines() if l.strip()))


def cmd_checkin(a):
    run = Run()
    run.agent(a.name)
    run.share("checkins", a.name, f"{a.name} {run.me} {now()} {' '.join(a.note.split())}")
    if a.name != run.crew.lead and (run.dir / "tabs" / run.crew.lead).exists():
        try:
            os.environ["CREWCALL_FROM"] = a.name
            cmd_tell(argparse.Namespace(name=run.crew.lead, text="checked in. " + a.note, crew=None))
        except Problem as e:
            print(e, file=sys.stderr)
    cmd_status(None)


def cmd_status(a):
    run = Run()
    ask = "for d in */; do n=${d%/}; [ -f $n/STATUS.md ] && echo \"$n $(date -u -r $n/STATUS.md +%Y-%m-%dT%H:%MZ)\"; done; true"
    ages = {}
    for m, r in everywhere(run.fleet, lambda m: shell(run.fleet, m, run.me, f"cd {quoted_home(run.path)} && {ask}", timeout=15)).items():
        if r.returncode:
            print(f"{m} did not answer: {error(r)}", file=sys.stderr)
        for line in text(r).splitlines():
            n, when = line.split()
            if run.placement.get(n) == m:
                ages[n] = when
    print(f"{run.crew.name} on {run.fleet.name}")
    try:
        p = json.loads(note_file(run.crew.name).read_text())
        print(f"  {'NOT saved' if p['error'] else 'last saved'} {p['at']} {p['error']}".rstrip())
    except (OSError, ValueError, KeyError):
        pass
    for n, x in run.crew.agents.items():
        t, c = run.dir / "tabs" / n, run.dir / "checkins" / n
        note = c.read_text().strip().split(" ", 3) if c.exists() else None
        state = "checked in" if note else "opened, silent" if t.exists() else "waiting: " + (x["when"] or x["group"])
        print(f"  {n:14} {run.placement[n]:10} {state:16} " + (f"status written {ages[n]}" if n in ages else "no status yet" if t.exists() else ""))


# ---- every crew, from anywhere --------------------------------------------------------------------------

# Runs on each machine over ssh. It only reads. Older run folders hold an older crewcall.py, so nothing in them is called.
SCAN = r"""
import glob, json, os, re, subprocess, sys
a = json.loads(sys.argv[1]); out = []
def read(p):
    try:
        with open(p, errors="replace") as f: return f.read()
    except OSError: return ""
def when(p):
    try: return int(os.path.getmtime(p))
    except OSError: return 0
def screen(kind, surface, ws):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CMUX_")}
    if kind == "tmux": argv = ["tmux", "capture-pane", "-p", "-t", surface]
    else:
        binary, socks = a["cmux"].get(kind) or a["cmux"]["cmux-nightly"]
        sock = next((s for s in map(os.path.expanduser, socks) if os.path.exists(s)), None)
        env["CMUX_QUIET"] = "1"
        if sock: env["CMUX_SOCKET"] = sock
        argv = [a["bin"] or binary, "read-screen", "--workspace", ws, "--surface", surface, "--lines", "60"]
    try: r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=12)
    except (OSError, subprocess.TimeoutExpired) as e: return None, str(e)[:120]
    return (r.stdout.decode(errors="replace"), "") if r.returncode == 0 else (None, r.stderr.decode(errors="replace").strip()[:200])
places = [(None, d) for d in sorted(glob.glob(os.path.expanduser(a["root"]) + "/*/"))] + [(n, os.path.expanduser(p)) for n, p in a["known"].items()]
for name, d in places:
    if not os.path.isdir(d) or not (name or os.path.isfile(os.path.join(d, "crew.ini"))): continue
    if a["only"] and a["only"] != (name or os.path.basename(d.rstrip("/"))): continue
    c = dict(known=name, path=d.rstrip("/"), ini=read(os.path.join(d, "crew.ini")), agents=read(os.path.join(d, "agents.tsv")), board=when(os.path.join(d, "BOARD.md")), news=read(os.path.join(d, "news.log")).splitlines()[-500:], status={}, screens={})
    for kind in ("tabs", "checkins", "records"):
        c[kind] = {os.path.basename(p): read(p).strip() for p in glob.glob(os.path.join(d, kind, "*")) if os.path.isfile(p)}
    c["goals"] = {}
    for p in glob.glob(os.path.join(d, "*", "START.md")) if a.get("goals") else ():
        t = re.sub(r"[*`_]{2}|[`]", "", read(p)[:20000])
        m = re.search(r"(?im)^(?:#+[ \t]*)?(?:\d+\.[ \t]*)?Goal\b[ \t]*:?[ \t]*\n*(.+)", t) or re.search(r"(?m)^(?!#|-|Name:|You run on|You are )(\S.*)", t)
        c["goals"][os.path.basename(os.path.dirname(p))] = dict(goal=m.group(1).strip()[:400] if m else "", text=t)
    for p in glob.glob(os.path.join(d, "*", "STATUS.md")): c["status"][os.path.basename(os.path.dirname(p))] = when(p)
    for n, line in c["tabs"].items():
        w = line.split()
        if a["screens"] and len(w) >= 4 and w[1] == a["me"]:
            old = w[2] not in a["cmux"] and w[2] != "tmux"
            t, bad = screen(*( ["cmux-nightly"] + w[2:4] if old else w[2:5]))
            c["screens"][n] = dict(text=None if t is None else "\n".join(l.rstrip() for l in t.splitlines() if l.strip())[-4000:], error=bad)
    out.append(c)
print(json.dumps(out))
"""
HANDED = 6             # hours that finished work may wait for somebody before its lead hears of it
IDLE = 10          # minutes an agent may sit at an empty prompt before that is worth telling
OLD = 7            # days without any sign of life, or since it was finished, after which a crew is old
SCHEMA = 1
STALE = 180        # minutes an agent may be busy without writing down any progress


def stamp(t=None):
    return (t or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def moment(s):
    """An ISO time as seconds, or 0. A time without a zone is this machine's own."""
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return 0


def record(state, n, note="", until=""):
    return json.dumps(dict(state=state, name=n, at=stamp(), until=until, note=" ".join(note.split())))


def on_screen(s):
    """What a tab shows. A screen that could not be read is 'unknown', never 'closed'."""
    if s is None or (s["text"] is None and not re.search(r"not[_ ]found|no such|can't find|not a terminal", s["error"], re.I)):
        return "unknown"
    if s["text"] is None:
        return "closed"
    if not s["text"].strip():
        return "unknown"
    lines = s["text"].splitlines()
    tail = "\n".join(lines[-28:])
    if re.search(r"(?m)^\s*[❯›>]?\s*1\.\s+(Yes|Allow|Approve|Continue|Trust|Resume|Use)|Enter to (select|confirm)|Press enter to (confirm|continue)|Do you want to (proceed|allow)|\(y/n\)", tail, re.I):
        return "question"
    if "esc to interrupt" in tail:
        return "working"
    if re.search(r"(usage|weekly|session|rate) limit (reached|exceeded|hit)|hit your .{0,20}limit|out of credits|invalid_grant|please (log|sign) ?in", "\n".join(lines[-14:]), re.I):
        return "limit"
    return "idle"


def scan(fleet, only=None, screens=True, goals=False):
    """Ask every machine once. Returns the crews by name and the machines that did not answer."""
    own = socket.gethostname().split(".")[0].lower()
    path = "PATH=$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH python3 -I - "

    def look(n):
        ask = dict(goals=goals, root=fleet.root, known={k: v["path"] for k, v in fleet.known.items()}, me=n, only=only, screens=screens, cmux=CMUX, bin=os.environ.get("CREWCALL_CMUX_BIN"))
        me = n if fleet.machines[n]["ssh"].split("@")[-1].split(".")[0].lower() == own else None
        r = shell(fleet, n, me, path + shlex.quote(json.dumps(ask)), data=SCAN.encode(), timeout=60)
        try:
            return json.loads(text(r)) if r.returncode == 0 else error(r)
        except ValueError:
            return "unexpected answer"
    found, silent = {}, {}
    for m, got in everywhere(fleet, look).items():
        if isinstance(got, str):
            silent[m] = got
            continue
        for c in got:
            head = {}
            if c["ini"]:
                x = configparser.ConfigParser(interpolation=None)
                try:
                    x.read_string(c["ini"])
                    head = {**(dict(x["crew"]) if x.has_section("crew") else {}), "agents": {s[6:].strip(): x[s].get("title", s[6:].strip()) for s in x.sections() if s.startswith("agent ")}}
                except configparser.Error:
                    pass
            name = c["known"] or head.get("name") or os.path.basename(c["path"])
            k = found.setdefault(name, dict(name=name, lead=head.get("lead") or fleet.known.get(name, {}).get("lead", "lead"), machines={}, agents={}, tabs={}, checkins={}, records={}, status={}, screens={}, board=0, news=set(), goals={}, about="", revive="", **{"from": ""}))
            k["machines"][m] = c["path"]
            k["board"] = max(k["board"], c["board"])
            k["news"].update(c["news"])
            k["goals"].update(c.get("goals", {}))
            for x in ("about", "from", "revive"):
                k[x] = head.get(x) or k[x]
            rows = [l.split("\t") for l in c["agents"].splitlines() if l.strip() and l[0] != "#"]
            for n, title in {**{t: t for t in c["tabs"]}, **{r[0]: r[2] if len(r) > 2 else r[0] for r in rows}, **head.get("agents", {})}.items():
                if k["agents"].get(n, n) == n:
                    k["agents"][n] = title
            for kind in ("tabs", "checkins", "records"):
                for n, line in c[kind].items():
                    if kind == "records":
                        try:
                            v = json.loads(line)
                            v["state"], v["at"]
                        except (ValueError, KeyError, TypeError):
                            continue
                        if moment(v["at"]) > moment(k[kind].get(n, {}).get("at", "")):
                            k[kind][n] = v
                    elif moment((line.split() or [""])[-1 if kind == "tabs" else 2 if len(line.split()) > 2 else 0]) >= moment(k[kind].get(n, ("", ""))[1]):
                        w = line.split()
                        k[kind][n] = (line, w[-1] if kind == "tabs" and w else w[2] if len(w) > 2 else "")
            for n, s in c["screens"].items():
                k["screens"][n] = {**s, "machine": m}
            for n, t in c["status"].items():
                k["status"].setdefault(n, {})[m] = t
    return found, silent


def judge(k, silent, t=None, old=OLD):
    """Turn what was read into one state per agent and one for the crew, with whatever needs somebody."""
    t = t or time.time()
    agents, need, problems = {}, [], []

    def trouble(n, kind, words):
        need.append(words)
        problems.append(dict(agent=n, kind=kind, text=words))
    for n, title in k["agents"].items():
        w = k["tabs"].get(n, ("", ""))[0].split()
        machine = w[1] if len(w) > 1 else ""
        r = k["records"].get(n, {})
        s = k["screens"].get(n)
        state = on_screen(s if s and s["machine"] == machine else None) if w else "not started"
        wrote = k["status"].get(n, {}).get(machine, 0)
        age = int((t - wrote) / 60) if wrote else None
        note = r.get("note", "")
        until = r.get("until", "") if r.get("state") == "rest" else ""
        if r.get("state") in ("done", "dropped") and state != "working":
            state = r["state"]
        elif r.get("state") == "handed" and state not in ("working", "question", "limit"):
            state = "handed over"
            waited = (t - moment(r["at"])) / 3600
            if waited >= HANDED:
                trouble(n, "handed " + r["at"], f"{n} finished {int(waited)} h ago and it has still not landed. {note}")
        elif state == "question":
            trouble(n, "question", f"{n} is waiting for an answer")
        elif state == "limit":
            trouble(n, "limit", f"{n} hit a usage limit or needs a sign-in")
        elif until and moment(until) > t and state != "working":
            state = "resting"
        elif until and state != "working":
            trouble(n, "rest " + until, f"{n}'s rest ended at {until}")
        elif state == "idle" and (age is None or age >= IDLE):
            trouble(n, "idle", f"{n} is idle and did not say why" + (f"; last wrote {ago(age)} ago" if age is not None else ""))
        elif state == "closed":
            trouble(n, "closed", f"{n}'s tab can't be found, but its work is not marked done")
        elif state == "working" and age is not None and age >= STALE:
            trouble(n, "stale", f"{n} is busy but has written no progress for {ago(age)}")
        agents[n] = dict(title=title, machine=machine, state=state, until=until, note=note, status_age_minutes=age)
    seen = [a["state"] for a in agents.values()]
    end = k["records"].get("_crew", {})
    started = [x for x in seen if x != "not started"]
    if end.get("state") == "finished":
        state, need, problems = "finished", [], []
    elif "working" in seen:
        state = "running"
    elif not started or all(x in ("closed", "done", "dropped") for x in started):
        state = "all agents done" if started and all(x in ("done", "dropped") for x in seen) else "stopped"
        need = ["everything is done; the lead should check it and close the crew"] if state == "all agents done" else ["no agent is open, and nobody closed the crew"] if started else []
    elif "unknown" in seen:
        state = "unknown"
    elif "resting" in seen and not need:
        state = "resting"
    else:
        state = "quiet"
    count = {x: seen.count(x) for x in sorted(set(seen))}
    signs = [moment(r["at"]) for r in k["records"].values()] + [moment(x[1]) for kind in ("tabs", "checkins") for x in k[kind].values()] + [x for w in k["status"].values() for x in w.values()] + [k["board"]]
    last = moment(end["at"]) if state == "finished" else max(signs, default=0)
    days = (t - last) / 86400
    fresh = "now" if state == "running" else "new" if days < 1 else "recent" if days < old else "old"
    return dict(name=k["name"], state=state, freshness=fresh, last_active=stamp(datetime.datetime.fromtimestamp(last, datetime.timezone.utc)) if last else None, last_active_minutes=int((t - last) / 60) if last else None, lead=k["lead"], lead_state=agents.get(k["lead"], {}).get("state", "none"), counts=count, note=end.get("note", ""), needs_attention=need, problems=problems, agents=agents,
                machines=k["machines"], board_age_minutes=int((t - k["board"]) / 60) if k["board"] else None, complete=not silent)


def ago(m):
    return "-" if m is None else f"{m} min" if m < 90 else f"{m // 60} h" if m < 2880 else f"{m // 1440} days"


def user_fleet():
    """Your own list of machines, also when this runs inside a run folder that knows only some of them."""
    p = pathlib.Path("~/.config/crewcall/fleet.ini").expanduser()
    return Fleet(p if p.exists() and not os.environ.get("CREWCALL_CONFIG") else None)


GROUPS = {"now": "RUNNING NOW", "new": "NEW: active in the last 24 hours", "recent": "RECENT: active in the last {old:g} days", "old": "OLD: nothing for {old:g} days or more"}


def cmd_crews(a):
    found, silent = scan(user_fleet(), a.name)
    crews = [judge(k, silent, old=a.old_after) for _, k in sorted(found.items())]
    order = list(GROUPS)
    crews.sort(key=lambda c: (order.index(c["freshness"]), c["last_active_minutes"] or 0))
    if a.json:
        print(json.dumps(dict(schema=SCHEMA, at=stamp(), complete=not silent, unreachable=silent, crews=crews), indent=1))
    else:
        for g, title in GROUPS.items():
            here = [c for c in crews if c["freshness"] == g]
            if here and not a.name:
                print(title.format(old=a.old_after))
                if g == "old" and not a.all:
                    print(f"  {len(here)} hidden: {', '.join(c['name'] for c in here)}. Add --all to see them.")
                    continue
            for c in here:
                print(f"  {c['name']}: {c['state']}" + (f" {ago(c['last_active_minutes'])} ago" if g != "now" and c["last_active_minutes"] is not None else "")
                      + f". Lead {c['lead']}: {c['lead_state']}. " + ", ".join(f"{v} {x}" for x, v in c["counts"].items()) + (f". {c['note']}" if c["note"] else "")
                      + (f". Board {ago(c['board_age_minutes'])} old" if c["board_age_minutes"] is not None and c["state"] != "finished" else ""))
                if a.name:
                    for n, x in c["agents"].items():
                        print(f"    {n:14} {x['machine']:10} {x['state']:12} wrote {ago(x['status_age_minutes']):>8}  {('until ' + x['until'] + ' ') if x['until'] else ''}{x['note']}".rstrip())
                for line in c["needs_attention"][:None if a.name else 3]:
                    print(f"    ! {line}")
                if not a.name and len(c["needs_attention"]) > 3:
                    print(f"    ! and {len(c['needs_attention']) - 3} more: crewcall crews {c['name']}")
        if not crews:
            print(f"No crew called {a.name}" if a.name else "No crews found")
        for m, why in silent.items():
            print(f"{m} did not answer ({why}), so this list may be incomplete")
    if a.check:
        return 11 if silent else 10 if any(c["needs_attention"] for c in crews if c["freshness"] != "old") else 0
    return 0


AGAIN, GIVE_UP = 30, 3      # minutes between two reminders, and how many before it goes one step up


def nudge_steps(crews, before, t):
    """Who has to hear what now. First the agent itself, then its lead, then the user. Pure, so that it can be tested."""
    out, after = [], {}
    for c in crews:
        if c["freshness"] == "old" or c["state"] == "finished":
            continue
        for p in c["problems"]:
            n, key = p["agent"], f"{c['name']}/{p['agent']}/{p['kind']}"
            b = before.get(key, dict(told=0, at=0))
            after[key] = b
            if t - b["at"] < AGAIN * 60 or b["told"] > 2 * GIVE_UP:
                continue
            deaf = p["kind"] in ("question", "limit", "closed") or p["kind"].startswith("handed")      # a message would not reach it, would answer a dialog, or is not for it
            lead = c["lead"]
            lead_deaf = c["agents"].get(lead, {}).get("state") not in ("working", "idle", "resting")
            if b["told"] < GIVE_UP and not deaf:
                to = n
            elif n != lead and not lead_deaf and b["told"] < 2 * GIVE_UP:
                to = lead
            else:
                to = "the user"
                b = dict(b, told=2 * GIVE_UP)
            after[key] = dict(told=b["told"] + 1, at=t)
            out.append(dict(crew=c["name"], to=to, about=n, text=p["text"], key=key))
    return out, after


def cmd_nudge(a):
    """Follow up on every crew: remind whoever stopped, then tell the lead, then the user."""
    fleet = user_fleet()
    found, silent = scan(fleet, a.names[0] if len(a.names) == 1 else None)
    crews = [judge(k, silent) for _, k in sorted(found.items()) if not a.names or k["name"] in a.names]
    p = pathlib.Path("~/.local/share/crewcall/nudged.json").expanduser()
    try:
        before = json.loads(p.read_text())
    except (OSError, ValueError):
        before = {}
    revived = {}
    for c in crews:      # every tab is gone, as after a restart: open the crew again, if its crew.ini says revive = yes
        k, mark = found[c["name"]], c["name"] + "/_revive"
        if c["state"] != "stopped" or k["revive"] != "yes" or silent or time.time() - before.get(mark, dict(at=0))["at"] < 3 * 3600:
            continue
        m = k["tabs"][c["lead"]][0].split()[1] if c["lead"] in k["tabs"] else next(iter(k["machines"]))
        print(f"{'opening' if a.send else 'would open'} {c['name']} again on {m}")
        revived[mark] = dict(told=0, at=time.time())
        if a.send:
            own = socket.gethostname().split(".")[0].lower()
            me = m if fleet.machines[m]["ssh"].split("@")[-1].split(".")[0].lower() == own else None
            r = shell(fleet, m, me, f"cd {quoted_home(k['machines'][m])} && ./crewcall start --resume all", timeout=600)
            print("  " + (text(r) if r.returncode == 0 else "failed: " + error(r)).replace("\n", "\n  "))
            if r.returncode == 0:
                c["problems"] = []
    revived.update({k: v for k, v in before.items() if k.endswith("/_revive") and k not in revived})
    steps, after = nudge_steps(crews, before, time.time())
    after.update(revived)
    groups = {}
    for s in steps:
        groups.setdefault((s["crew"], s["to"]), []).append(s)
    for (crew, to), what in groups.items():
        own = [s["text"] for s in what if s["about"] == to]
        others = [s["text"] for s in what if s["about"] != to]
        words = []
        if own:
            words.append("; ".join(own) + f". Go on with the next step that is not blocked; every hold and limit still applies. If nothing is left, run crewcall done {to} 'where the proof is', with --waits-for WHO when it has not landed yet. If you must wait, run crewcall rest {to} with an end time and what you wait for. Write in STATUS.md what was finished since last time and what comes next.")
        if others and to != "the user":
            words.append("These agents did not react to reminders or cannot be reached: " + "; ".join(others) + ". Look at each one: start it again, give it work that is not blocked, or record why it waits. Only what the user alone can decide goes to the user.")
        if to == "the user":
            words = [f"{crew}: " + "; ".join(s["text"] for s in what)]
        line = " ".join(words)
        print(f"{'told' if a.send else 'would tell'} {crew} / {to}: {line}")
        if a.send:
            try:
                if to != "the user":
                    os.environ["CREWCALL_FROM"] = "crewcall, an automatic reminder"
                    tell_from_anywhere(argparse.Namespace(name=to, crew=crew, text=line))
                elif fleet.notify:
                    subprocess.run([w.replace("{text}", line) for w in shlex.split(fleet.notify)], stdin=subprocess.DEVNULL, timeout=30, check=True)
            except (Problem, OSError, subprocess.SubprocessError) as e:
                print(f"  not delivered: {e}")
                if to == "the user":      # the last step must arrive, so try it again next time
                    after.update({s["key"]: dict(after[s["key"]], told=2 * GIVE_UP, at=0) for s in what})
    if a.send:
        p.parent.mkdir(parents=True, exist_ok=True)
        keep_old = {k: v for k, v in before.items() if silent or (a.names and k.split("/")[0] not in a.names)}
        p.write_text(json.dumps({**keep_old, **after}))
    if not steps:
        print("Nobody needs a reminder now")
    for m, why in silent.items():
        print(f"{m} did not answer ({why}), so crews there were not looked at")


def cmd_where(a):
    """Where work went: each crew, what its tabs are called and what each agent does. Words narrow it down."""
    found, silent = scan(user_fleet(), a.crew, goals=True)
    words = [w.lower() for w in a.words]
    rows = []
    for name, k in found.items():
        j = judge(k, silent, old=OLD)
        if j["freshness"] == "old" and not (a.all or a.crew):
            continue
        agents = []
        for n, title in k["agents"].items():
            g = k["goals"].get(n, {})
            short = " ".join((name, n, title, g.get("goal", ""), k["about"])).lower()
            if all(w in short for w in words):
                rank = 2
            elif all(w in short or w in g.get("text", "").lower() for w in words):
                rank = 1
            else:
                continue
            x = j["agents"][n]
            agents.append(dict(name=n, title=title, machine=x["machine"], state=x["state"], goal=g.get("goal", ""), rank=rank, lead=n == k["lead"],
                               tell=f'crewcall tell {n} "..." --crew {name}', read=f"crewcall read {n} --crew {name}"))
        if agents:
            agents.sort(key=lambda x: (-x["rank"], not x["lead"]))
            rows.append(dict(crew=name, state=j["state"], about=k["about"], handed_over_from=k["from"], lead=k["lead"], lead_title=k["agents"].get(k["lead"], k["lead"]),
                             last_active_minutes=j["last_active_minutes"], agents=agents))
    rows.sort(key=lambda r: (-max(x["rank"] for x in r["agents"]), r["last_active_minutes"] if r["last_active_minutes"] is not None else 1 << 30))
    if a.json:
        print(json.dumps(dict(schema=SCHEMA, at=stamp(), complete=not silent, unreachable=silent, crews=rows), indent=1))
        return
    for r in rows:
        print(f"{r['crew']}: {r['state']}. Talk to {r['lead_title']} ({r['lead']})." + (f" {r['about']}" if r["about"] else "") + (f" Handed over from {r['handed_over_from']}." if r["handed_over_from"] else ""))
        for x in r["agents"]:
            print(f"  {x['title']}" + (f" ({x['name']})" if x["name"] != x["title"] else "") + f" on {x['machine'] or 'no machine yet'}, {x['state']}")
            if x["goal"]:
                print(f"      {x['goal'] if len(x['goal']) <= 160 else x['goal'][:157].rstrip() + '...'}")
        print()
    if rows:
        r = rows[0]
        print(f'Ask one: crewcall tell {r["agents"][0]["name"]} "..." --crew {r["crew"]}')
    else:
        print("Nobody found" + (f" for: {' '.join(a.words)}" if words else "") + ". Add --all to look in old crews too." * (not a.all))
    for m, why in silent.items():
        print(f"{m} did not answer ({why}), so this list may be incomplete")


def cmd_news(a):
    """What agents reported, newest first, from every crew on every machine."""
    found, silent = scan(user_fleet(), a.name, screens=False)
    since, seen = time.time() - a.hours * 3600, []
    for k in found.values():
        for line in k["news"]:
            try:
                r = json.loads(line)
                if moment(r["at"]) >= since:
                    seen.append(dict(r, crew=k["name"], name="the crew" if r["name"] == "_crew" else r["name"]))
            except (ValueError, KeyError, TypeError):
                pass
    seen.sort(key=lambda r: moment(r["at"]), reverse=True)
    if a.json:
        print(json.dumps(dict(schema=SCHEMA, at=stamp(), complete=not silent, unreachable=silent, news=seen), indent=1))
        return
    for r in seen:
        print(f"{ago(int((time.time() - moment(r['at'])) / 60)):>8} ago  {r['crew']}: {r['name']} {r['state']}" + (f" until {r['until']}" if r["until"] else "") + (f". {r['note']}" if r["note"] else ""))
    if not seen:
        print(f"Nothing reported in the last {a.hours:g} hours")
    for m, why in silent.items():
        print(f"{m} did not answer ({why}), so this list may be incomplete")


def one_crew(crew, name, screens=False):
    found, silent = scan(user_fleet(), crew, screens=screens)
    if crew not in found:
        raise Problem(f"No crew called {crew}" + (f"; {', '.join(silent)} did not answer" if silent else ""))
    if name not in found[crew]["agents"]:
        raise Problem(f"There is no agent called {name}. Known: {', '.join(found[crew]['agents'])}")
    if name not in found[crew]["tabs"]:
        raise Problem(f"{name} has not been started yet")
    return found[crew]


def tell_from_anywhere(a):
    """This file goes along over ssh, because a run folder may hold an older one."""
    w = one_crew(a.crew, a.name)["tabs"][a.name][0].split()
    kind, surface, ws = w[2:5] if w[2] in CMUX or w[2] == "tmux" else ["cmux-nightly"] + w[2:4]
    fleet = user_fleet()
    if w[1] not in fleet.machines:
        raise Problem(f"{a.name} is on '{w[1]}', which is not in the fleet")
    own = socket.gethostname().split(".")[0].lower()
    me = w[1] if fleet.machines[w[1]]["ssh"].split("@")[-1].split(".")[0].lower() == own else None
    who = os.environ.get("CREWCALL_FROM") or f"someone on {own}"
    line = " ".join(f"[message from {who}] {a.text}".split())
    go = ("import sys, json; g = {'__name__': 'crewcall', '__file__': '/crewcall.py'}; exec(compile(sys.stdin.read(), 'crewcall.py', 'exec'), g); a = json.loads(sys.argv[1])\n"
          "try: g['terminal'](a[0])[1].send(*a[1:])\nexcept g['Problem'] as e: sys.exit(str(e))")
    r = shell(fleet, w[1], me, f"PATH=$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH python3 -I -c {shlex.quote(go)} {shlex.quote(json.dumps([kind, surface, ws, line]))}",
              data=(HERE / "crewcall.py").read_bytes(), timeout=60)
    if r.returncode:
        raise Problem(f"{a.name} was not told ({error(r)})")
    print(f"told {a.name} on {w[1]}")


def own_name(fleet):
    own = socket.gethostname().split(".")[0].lower()
    for m, k in fleet.machines.items():
        if k["ssh"] == "local" or own in (m.lower(), k["ssh"].split("@")[-1].split(".")[0].lower()):
            return m
    seen = everywhere(fleet, lambda m: text(shell(fleet, m, None, "hostname", timeout=10)).split(".")[0].lower())
    return next((m for m, h in seen.items() if h == own), own)


def typed(path, uuid=None, said=None):
    """The newest message a person typed in a Claude session, with what it answered.
    Claude Code marks who each message came from. Text that crewcall itself put
    into a terminal looks typed as well, so its opening words are refused."""
    question, found = b"", None
    with open(path, "rb") as f:
        for line in f:
            if b'"role":"assistant"' in line and b'"type":"text"' in line and line.startswith(b'{"parentUuid"'):
                question = line
            elif b'"kind":"human"' in line and (uuid is None or uuid.encode() in line):
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                part = d.get("attachment") if d.get("type") == "attachment" else d if d.get("type") == "user" else None
                if not isinstance(part, dict) or part.get("origin") != {"kind": "human"} or d.get("isSidechain") or (uuid and d.get("uuid") != uuid):
                    continue
                words = part.get("prompt") if part is not d else (d.get("message") or {}).get("content")
                if isinstance(words, list):
                    words = " ".join(x.get("text", "") for x in words if isinstance(x, dict) and x.get("type") == "text")
                words = (words or "").strip() if isinstance(words, str) else ""
                if words and "[message from " not in words and "delivered by cmux" not in words and (said is None or " ".join(said.lower().split()) in " ".join(words.lower().split())):
                    found = dict(uuid=d["uuid"], time=d.get("timestamp", ""), words=words, question=question)
    if found:
        try:
            parts = json.loads(found["question"])["message"]["content"]
            found["question"] = " ".join(x.get("text", "") for x in parts if x.get("type") == "text").strip()
        except (ValueError, KeyError, TypeError):
            found["question"] = ""
    return found


def transcript():
    session = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    roots = [pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser(), pathlib.Path("~/.claude").expanduser()]
    for r in roots:
        for p in (r / "projects").glob(f"*/{session}.jsonl") if session else []:
            return p
    raise Problem("This works from the Claude session in which the user answered. Anywhere else, quote their words and say where they said them.")


def cmd_yes(a):
    path = transcript()
    m = typed(path, said=a.said)
    if not m:
        raise Problem("The user typed nothing like that in this session. Nothing was sent.")
    proof = f"{own_name(user_fleet())}:{path.resolve()}:{m['uuid']}"
    a.text = (f"The user answered in my session: \"{' '.join(m['words'].split())[:600]}\" ({m['time']}). I understand it covers: {a.covers}. "
              f"Look it up before you act: crewcall heard '{proof}'")
    tell_from_anywhere(a)
    print(f"passed on: {' '.join(m['words'].split())[:200]}")


def cmd_heard(a):
    machine, path, uuid = (a.proof.split(":") + ["", ""])[:3]
    fleet = user_fleet()
    if machine not in fleet.machines or not re.fullmatch(r"/.+/projects/[^/]+/[0-9a-f-]{36}\.jsonl", path) or ".." in path or not re.fullmatch(r"[0-9a-f-]{36}", uuid):
        raise Problem("That does not point to a message in a Claude session")
    go = ("import sys, json; g = {'__name__': 'crewcall', '__file__': '/crewcall.py'}; exec(compile(sys.stdin.read(), 'crewcall.py', 'exec'), g); "
          "print(json.dumps(g['typed'](*sys.argv[1:])))")
    r = shell(fleet, machine, own_name(fleet), f"PATH=/opt/homebrew/bin:/usr/local/bin:$PATH python3 -I -c {shlex.quote(go)} {shlex.quote(path)} {shlex.quote(uuid)}",
              data=(HERE / "crewcall.py").read_bytes(), timeout=90)
    if r.returncode:
        raise Problem(f"{machine} could not look it up ({error(r)})")
    m = json.loads(text(r))
    if not m:
        raise Problem("The user did not type that. Do not act on it.")
    print(f"The user typed this on {machine}, {m['time']}:\n  {m['words']}\nIt came after:\n  ..." + m["question"][-1200:].replace("\n", "\n  "))


def keep(a, names, make):
    """Write a record for these agents on every machine that has the crew. Returns the crew."""
    here = HERE.name if (HERE / "me").is_file() else None
    want = a.crew or (Crew(HERE).name if here else None)
    if not want:
        raise Problem("Say which crew: --crew NAME ('crewcall crews' lists them)")
    fleet = Fleet() if here and not a.crew else user_fleet()
    found, silent = scan(fleet, want, screens=False)
    if want not in found:
        raise Problem(f"No crew called {want}" + (f"; {', '.join(silent)} did not answer" if silent else ""))
    k = found[want]
    for n in names:
        if n != "_crew" and n not in k["agents"]:
            raise Problem(f"There is no agent called {n}. Known: {', '.join(k['agents'])}")
    lines = {n: make(n) for n in names}      # may refuse, before anything is written
    own = socket.gethostname().split(".")[0].lower()

    def write(m):
        d = quoted_home(k["machines"][m])
        me = m if fleet.machines[m]["ssh"].split("@")[-1].split(".")[0].lower() == own else None
        for n, line in lines.items():
            r = shell(fleet, m, me, f"cd {d} && mkdir -p records && cat > records/{n} && cat records/{n} >> news.log", data=(line + "\n").encode(), timeout=15)
            if r.returncode:
                return error(r)
    bad = {m: e for m, e in everywhere(fleet, write, k["machines"]).items() if e}
    if len(bad) == len(k["machines"]):
        raise Problem("Not written: " + "; ".join(f"{m}: {e}" for m, e in bad.items()))
    for m, e in list(bad.items()) + list(silent.items()):
        print(f"could not reach {m}: {e}", file=sys.stderr)
    return k


def evidence(note):
    if len(note.split()) < 2:
        raise Problem("Say where the proof is, in a few words")
    return note


def tell_lead(name, words):
    if (HERE / "me").is_file() and name != Crew(HERE).lead and (HERE / "tabs" / Crew(HERE).lead).exists():
        try:
            os.environ["CREWCALL_FROM"] = name
            cmd_tell(argparse.Namespace(name=Crew(HERE).lead, text=words, crew=None))
        except Problem as e:
            print(e, file=sys.stderr)


def cmd_done(a):
    evidence(a.note)
    who = getattr(a, "waits_for", None)
    if who and a.dropped:
        raise Problem("Dropped work waits for nobody")
    state, words, note = ("handed", "handed over", f"Waits for {who}. {a.note}") if who else ("dropped", "dropped", a.note) if a.dropped else ("done", "done", a.note)
    keep(a, [a.name], lambda n: record(state, n, note))
    print(f"{a.name}: {words}")
    tell_lead(a.name, f"{words}. {note}")


def cmd_rest(a):
    if moment(a.until) <= time.time():
        raise Problem("--until needs a time in the future, such as 2030-01-31T17:00Z")
    until = stamp(datetime.datetime.fromtimestamp(moment(a.until), datetime.timezone.utc))
    keep(a, a.names, lambda n: record("rest", n, a.reason, until))
    print(f"resting until {until}: {', '.join(a.names)}")


def cmd_close(a):
    evidence(a.note)
    here = Crew(HERE).name if (HERE / "me").is_file() else None
    found, silent = scan(Fleet() if here and not a.crew else user_fleet(), a.crew or here, screens=False)
    k = found.get(a.crew or here or "")
    if silent:
        raise Problem(f"Not closed: {', '.join(silent)} did not answer")
    if k:
        left = [n for n in k["agents"] if n != k["lead"] and k["records"].get(n, {}).get("state") not in ("done", "dropped")]
        if left:
            raise Problem(f"Not closed. Neither done nor dropped, or handed over and not landed yet: {', '.join(left)}")
    keep(a, ["_crew"], lambda n: record("finished", n, a.note))
    print(f"{k['name'] if k else a.crew} is finished. {a.note}")


# ---- a saved copy in a repository -------------------------------------------------------------------------

# Runs on each machine of a crew and only reads: the plan and the written progress, never programs, pictures or logs.
GATHER = r"""
import glob, json, os, re, sys
a = json.loads(sys.argv[1]); d = os.path.expanduser(a["path"]); out, left = {}, []
secret = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY|\b(gh[pousr]_|github_pat_|sk-[A-Za-z]*-?|xox[bp]-|npm_|AKIA)[A-Za-z0-9_-]{16,}")
for g in ["*.md", "crew.ini", "placement.ini"] + [n + "/*.md" for n in a["folders"]]:
    for p in sorted(glob.glob(os.path.join(d, g))):
        r = os.path.relpath(p, d)
        if os.path.islink(p) or os.path.islink(os.path.dirname(p)) or not os.path.isfile(p): continue
        if os.path.getsize(p) > 1 << 20: left.append(r + " (over 1 MB)"); continue
        t = open(p, errors="replace").read()
        if secret.search(t): left.append(r + " (looks like it holds a key)"); continue
        out[r] = [os.path.getmtime(p), t]
print(json.dumps([out, left]))
"""


def notebook(fleet):
    """Our own small checkout of the repository that keeps plans and progress. Nobody works in it by hand."""
    if not fleet.save_to:
        raise Problem("Set save_to = GIT-ADDRESS under [fleet] in fleet.ini first; choose a private repository")
    d = pathlib.Path("~/.local/share/crewcall/saved").expanduser() / hashlib.sha256(fleet.save_to.encode()).hexdigest()[:12]
    if not (d / ".git").exists():
        d.parent.mkdir(parents=True, exist_ok=True)
        git(None, "clone", "-q", "--depth=1", "--filter=blob:none", "--no-checkout", fleet.save_to, str(d))
        git(d, "sparse-checkout", "set", fleet.save_in)
    return d


def git(d, *args):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": os.environ.get("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")}
    r = subprocess.run(["git", *(["-C", str(d)] if d else []), *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=180)
    if r.returncode:
        raise Problem(f"git {args[0]}: {error(r)}")
    return text(r)


def fresh(d):
    if not git(d, "ls-remote", "--heads", "origin"):
        return                                   # nothing in it yet, which a shallow fetch calls an error
    git(d, "fetch", "-q", "--depth=1", "origin", "HEAD")
    git(d, "reset", "-q", "--hard", "FETCH_HEAD")      # also drops a save of ours that was not accepted


def resume_page(k, files, planned):
    """What a newcomer needs, made from what the agents wrote themselves."""
    lead, line = k["lead"], lambda t, n=300: " ".join(t.split())[:n]
    out = [f"# {k['name']}", "", *([k["about"], ""] if k["about"] else []),
           *([f"Handed over from {k['from']}.", ""] if k["from"] else []),
           ("**Planned, not started yet.**" if planned else f"**State:** {k['records']['_crew']['state'] + '. ' + k['records']['_crew']['note'] if '_crew' in k['records'] else 'started'}.") + f" The lead is {k['agents'].get(lead, lead)} (`{lead}`).", "",
           "## Pick it up", "",
           f"1. Is it still running? `crewcall crews {k['name']}`. If so, talk to the lead: `crewcall tell {lead} \"...\" --crew {k['name']}`. Never start a second one beside it.",
           "2. Read " + ", ".join(f"[{f}]({f})" for f in ("STATE.md", "BOARD.md", "QUESTIONS.md", f"{lead}/STATUS.md", f"{lead}/START.md", "RULES.md") if f in files) + ". Then the START.md and STATUS.md of the agent you take over.",
           "3. Check in the projects themselves what has landed since; these notes may be a little behind.",
           *(["4. Start it: `crewcall launch` with this folder, once the user wants it to start."] if planned else
             [f"4. Continue an agent that stopped, on {', '.join(f'{m} in `{p}`' for m, p in k['machines'].items())}: `./crewcall start --resume NAME`, or `all` after a restart; whoever still runs is left alone.",
              "5. If that folder is gone: `crewcall launch` with a copy of this folder. Everybody then starts from the STATUS.md saved here."]),
           "", "## Who does what", "", "| Tab | Name | Last said | Goal | Notes |", "|---|---|---|---|---|"]
    for n, title in sorted(k["agents"].items(), key=lambda x: x[0] != lead):
        r = k["records"].get(n, {})
        said = f"{r['state']} {r['at'][:16]}Z" + (f", until {r['until']}" if r.get("until") else "") + (f": {line(r['note'])}" if r.get("note") else "") if r else "not started"
        row = [title, f"`{n}`", said, line(k["goals"].get(n, {}).get("goal", ""), 200), " ".join(f"[{f[:-3].lower()}]({n}/{f})" for f in ("START.md", "STATUS.md") if f"{n}/{f}" in files)]
        out.append("| " + " | ".join(c.replace("|", "/") for c in row) + " |")
    return "\n".join(out) + "\n\nMade by `crewcall save`; do not edit this page, it is written again.\n"


def save(fleet, name, folder=None):
    """Copy a crew's plan and progress into the repository. Returns (what happened, what was left out)."""
    if folder:
        crew = Crew(folder)
        name, head = crew.name, dict(ini(crew.dir / "crew.ini")["crew"])
        k = dict(name=name, lead=crew.lead, about=head.get("about", ""), machines={"here": str(crew.dir)}, records={}, goals={}, agents={n: x["title"] for n, x in crew.agents.items()}, **{"from": head.get("from", "")})
        for n in crew.agents:
            m = re.search(r"(?im)^(?:#+[ \t]*)?(?:\d+\.[ \t]*)?Goal\b[ \t]*:?[ \t]*\n*(.+)", (crew.dir / n / "START.md").read_text(errors="replace").replace("**", ""))
            k["goals"][n] = dict(goal=m.group(1) if m else "")
        silent, run = {}, {"here": None}
    else:
        found, silent = scan(fleet, name, screens=False, goals=True)
        if name not in found:
            raise Problem(f"No crew called {name}" + (f"; {', '.join(silent)} did not answer" if silent else ""))
        k = found[name]
        own = socket.gethostname().split(".")[0].lower()
        run = {m: m if fleet.machines[m]["ssh"].split("@")[-1].split(".")[0].lower() == own else None for m in k["machines"]}
    if not NAME.match(name):
        raise Problem(f"Crew name '{name}' cannot be a folder name")
    files, left, lost = {}, [], list(silent)
    for m, me in run.items():
        ask = shlex.quote(json.dumps(dict(path=k["machines"][m], folders=[*k["agents"], "notes"])))
        f = Fleet.__new__(Fleet) if folder else fleet
        if folder:
            f.machines = {"here": dict(ssh="local")}
        r = shell(f, m, me, f"PATH=$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH python3 -I - {ask}", data=GATHER.encode(), timeout=60)
        if r.returncode:
            lost.append(m)
            continue
        got, skipped = json.loads(text(r))
        left += skipped
        for n, (at, t) in got.items():
            if n != SAVED and (n not in files or at > files[n][0]):      # the newest copy of a file wins
                files[n] = (at, t)
    if not files:
        raise Problem("Nothing could be read, so nothing was saved")
    files = {n: t for n, (_, t) in files.items()}
    files[SAVED] = resume_page(k, files, bool(folder))
    d = notebook(fleet)
    for i in range(4):
        fresh(d)
        top = d / fleet.save_in / name
        was = re.search(r"(?m)^Saved (\S+)\.$", (top / SAVED).read_text()) if (top / SAVED).exists() else None
        if folder and (top / SAVED).exists() and "**Planned, not started yet.**" not in (top / SAVED).read_text():
            raise Problem(f"{name} was already started; save it with --crew {name}, or give the new plan another name")
        if top.exists() and not lost:      # a file that is gone everywhere goes here too; git keeps the old ones
            for p in top.rglob("*"):
                if p.is_file() and str(p.relative_to(top)) not in files and not any(x.startswith(str(p.relative_to(top))) for x in left):
                    p.unlink()
        for n, t in files.items():
            (top / n).parent.mkdir(parents=True, exist_ok=True)
            (top / n).write_text(t + (f"Saved {was.group(1) if was else stamp()}.\n" if n == SAVED else ""))
        rows = []
        for p in sorted((d / fleet.save_in).glob("*/" + SAVED)):
            about = next((l for l in p.read_text().splitlines()[2:] if l.strip()), "")
            rows.append(f"- [{p.parent.name}]({p.parent.name}/{SAVED}): {about}")
        (d / fleet.save_in / "README.md").write_text("# Crews\n\nPlans and progress, saved by crewcall. Open a crew's page to see who has what and how to go on.\n\n" + "\n".join(rows) + "\n")
        git(d, "add", "-A", "--", fleet.save_in)
        if not git(d, "status", "--porcelain", "--", fleet.save_in):
            return "nothing new", left, lost
        (top / SAVED).write_text(files[SAVED] + f"Saved {stamp()}.\n")      # the time alone is no reason to save
        git(d, "add", "-A", "--", fleet.save_in)
        git(d, "commit", "-q", "-m", f"Save {name}: plan and progress [skip ci]")
        try:
            git(d, "push", "-q", "origin", "HEAD")
            return "saved", left, lost
        except Problem:      # somebody else pushed first: take theirs and write ours again
            if i == 3:
                raise
            time.sleep(1 + i)


def note_file(name):
    return pathlib.Path("~/.local/share/crewcall").expanduser() / f"save-{name}.json"


def cmd_save(a):
    here = Crew(HERE).name if (HERE / "me").is_file() else None
    if not a.folder and not (a.crew or here):
        raise Problem("Say what to save: a plan folder, or --crew NAME")
    fleet, name = user_fleet(), a.crew or (None if a.folder else here)
    p = note_file(name or "plan")
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.parent / "save.lock", "w") as lock:
        __import__("fcntl").flock(lock, 2)       # one at a time on this machine; they share a checkout
        try:
            what, left, lost = save(fleet, name, a.folder)
        except (Problem, OSError, ValueError, subprocess.TimeoutExpired) as e:
            p.write_text(json.dumps(dict(at=stamp(), error=str(e))))
            raise Problem(f"Not saved. {e}")
        p.write_text(json.dumps(dict(at=stamp(), error="")))
    print(f"{name or Crew(a.folder).name}: {what}, in {fleet.save_in}/{name or Crew(a.folder).name} of {fleet.save_to}")
    for x in left:
        print(f"left out: {x}")
    for m in lost:
        print(f"{m} did not answer; its newest notes are not in it")


def save_soon(name, minutes=30):
    """Save in the background, at most once in a while, so that nobody has to remember it."""
    try:
        p = note_file(name)
        if not user_fleet().save_to or (p.exists() and time.time() - p.stat().st_mtime < minutes * 60):
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        old = p.read_text() if p.exists() else "{}"
        p.write_text(old)
        subprocess.Popen([sys.executable, "-I", str(HERE / "crewcall.py"), "save", "--crew", name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except (Problem, OSError):
        pass


def cmd_resume(a):
    """Everything a newcomer needs to go on with a crew, from the repository, and whether it still runs."""
    fleet = user_fleet()
    d = notebook(fleet)
    fresh(d)
    top = d / fleet.save_in
    names = [p.parent.name for p in sorted(top.glob("*/" + SAVED))]
    if a.name not in names:
        if a.name:
            raise Problem(f"No saved crew called {a.name}. Saved: {', '.join(names) or 'none'}")
        return print((top / "README.md").read_text() if names else "No crew has been saved yet")
    print((top / a.name / SAVED).read_text())
    print(f"Read the files in {top / a.name}; do not edit them there.")
    found, silent = scan(fleet, a.name)
    if a.name in found:
        j = judge(found[a.name], silent)
        print(f"Live now: {j['state']}. " + ", ".join(f"{n} {x['state']}" for n, x in j["agents"].items()))
    else:
        print("Live now: not found on any machine that answered")
    for m, why in silent.items():
        print(f"{m} did not answer ({why}), so it may still run there")


def main(argv=None):
    p = argparse.ArgumentParser(prog="crewcall", description=__doc__.splitlines()[0])
    s = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help=None, *args):
        q = s.add_parser(name, **({"help": help} if help else {}))
        for x, kw in args:
            q.add_argument(x, **kw)
        q.set_defaults(fn=fn)
    resume = ("--resume", dict(action="store_true", help="continue the last session in that folder"))
    crew = ("--crew", dict(help="which crew, when you are not in its run folder"))
    add("machines", cmd_machines, "show each machine, how busy it is and whether they reach each other", ("--mesh", dict(action="store_true")))
    add("plan", cmd_plan, "check a plan folder and show which agent goes where", ("folder", {}))
    add("sync", cmd_sync, "copy a plan to its machines", ("folder", {}))
    add("launch", cmd_launch, "copy a plan and start the lead and the first group", ("folder", {}))
    add("start", cmd_start, "start agents, a group, or with 'all' everybody who had started and is not done (in a run folder)", ("names", dict(nargs="+")), resume)
    add("tell", cmd_tell, "send a message to an agent", ("name", {}), ("text", {}), crew)
    add("yes", cmd_yes, "pass the user's answer on to another agent, with a pointer to where they typed it", ("name", {}), ("--crew", dict(required=True, help="which crew")),
        ("--covers", dict(required=True, help="what the answer allows, no wider than the question")), ("--said", dict(help="words from the answer; otherwise the newest message")))
    add("heard", cmd_heard, "look up an answer that another agent passed on", ("proof", {}))
    add("read", cmd_read, "show an agent's screen", ("name", {}), crew)
    add("checkin", cmd_checkin, "say that you are there", ("name", {}), ("note", dict(nargs="?", default="")))
    add("status", cmd_status, "show who runs, who checked in and when each last wrote")
    add("crews", cmd_crews, "show every crew on every machine, its lead and what needs somebody", ("name", dict(nargs="?")), ("--json", dict(action="store_true")),
        ("--all", dict(action="store_true", help="also show old crews")), ("--old-after", dict(type=float, default=OLD, metavar="DAYS")),
        ("--check", dict(action="store_true", help="exit 10 when something needs somebody, 11 when a machine did not answer")))
    add("where", cmd_where, "where work went: the crews, the names of their tabs and what each agent does", ("words", dict(nargs="*", help="what you are looking for, such as: stuck note")),
        ("--crew", dict(help="only this crew")), ("--all", dict(action="store_true", help="also look in old crews")), ("--json", dict(action="store_true")))
    add("news", cmd_news, "what agents reported lately, from every crew", ("name", dict(nargs="?")), ("--hours", dict(type=float, default=24)), ("--json", dict(action="store_true")))
    add("done", cmd_done, "say that an agent's work is proven and has landed", ("name", {}), ("note", dict(help="where the proof is")), ("--dropped", dict(action="store_true", help="it will not be done; say why")), ("--waits-for", dict(metavar="WHO", help="it is finished but has not landed; who has to act")), crew)
    add("rest", cmd_rest, "say that agents pause on purpose, and until when", ("names", dict(nargs="+")), ("--until", dict(required=True)), ("--reason", dict(required=True)), crew)
    add("close", cmd_close, "the lead ends the crew once everybody is done", ("note", {}), crew)
    add("nudge", cmd_nudge, "follow up on agents that stopped: show who would be reminded, or remind them with --send", ("names", dict(nargs="*", help="only these crews")), ("--send", dict(action="store_true")))
    add("save", cmd_save, "copy a plan, or a crew's plan and progress, into the repository", ("folder", dict(nargs="?", help="a plan that has not been launched")), crew)
    add("resume", cmd_resume, "what somebody needs to pick a crew up; without a name, the saved crews", ("name", dict(nargs="?")))
    add("_open", cmd_open, None, ("name", {}), resume)
    add("_run", cmd_run, None, ("name", {}), resume)
    add("_send", cmd_send, None, ("name", {}), ("data", {}))
    a = p.parse_args(argv)
    try:
        code = a.fn(a)
        if a.cmd in ("checkin", "tell", "start", "rest", "done", "close", "sync", "launch"):
            crew = getattr(a, "crew", None) or (Crew(a.folder) if a.cmd in ("sync", "launch") else Crew(HERE)).name
            save_soon(crew, 0 if a.cmd in ("done", "close", "sync", "launch") else 30)
        return code if isinstance(code, int) else 0
    except (Problem, subprocess.TimeoutExpired) as e:
        print(f"crewcall: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
