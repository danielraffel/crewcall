#!/usr/bin/env python3
"""Crewcall: turn a written plan into a crew of coding agents on one or more machines.

Only the Python standard library is used. The same file runs on every machine.
"""
import argparse, base64, configparser, datetime, hashlib, os, pathlib, re, shlex, shutil, socket, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor

HERE = pathlib.Path(__file__).resolve().parent
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
CMUX = {"cmux-nightly": ("/Applications/cmux NIGHTLY.app/Contents/Resources/bin/cmux", ["/tmp/cmux-nightly.sock"]),
        "cmux": ("/Applications/cmux.app/Contents/Resources/bin/cmux",
                 ["/tmp/cmux.sock", os.path.expanduser("~/.local/state/cmux/cmux.sock"),
                  os.path.expanduser("~/Library/Application Support/cmux/cmux.sock")])}
PROMPT = ("You are the {name} agent in the {crew} crew. Read START.md in this folder, then ../RULES.md. "
          "First run `../crewcall checkin {name} 'your first step in a few words'` so that the others know you are there. "
          "Then carry out START.md until everything under 'Done when' is proven. Keep STATUS.md in this folder current. "
          "`../crewcall tell NAME 'text'` sends a message to another agent; `../crewcall status` lists everyone.")
os.environ["PATH"] = os.pathsep.join([os.path.expanduser("~/.local/bin"), "/opt/homebrew/bin", "/usr/local/bin", os.environ.get("PATH", "/usr/bin:/bin")])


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
        self.resume = env.get("CREWCALL_RESUME") or f.get("resume", "codex resume --last")
        self.machines = {}
        for s in c.sections():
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
        c["fleet"] = dict(name=self.name, root=self.root, tabs=self.tabs, command=self.command, resume=self.resume)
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
                if not NAME.match(n) or n in ("tabs", "checkins"):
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
        keep = []
        for p in sorted(self.dir.rglob("*")):
            r = p.relative_to(self.dir)
            if p.is_symlink() or not p.is_file() or r.parts[0] in ("tabs", "checkins", "me", "fleet.ini", "crewcall", "crewcall.py", "placement.ini"):
                continue
            if any(x.startswith(".") or x == "__pycache__" for x in r.parts) or r.name in ("STATUS.md", "BOARD.md", "NOTES.md", "FOR-YOU.md"):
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
    (tmp / "crewcall").write_text('#!/bin/sh\nd=$(cd "$(dirname "$0")" && pwd)\nPATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"\nexec python3 -I "$d/crewcall.py" "$@"\n')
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
        r = shell(fleet, n, me, f"mkdir -p {quoted_home(target + '/tabs')} {quoted_home(target + '/checkins')} && {go} && tar -xf - && printf %s {n} > me", data=tar)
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
            cmd_tell(argparse.Namespace(name=run.crew.lead, text="checked in. " + a.note))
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
    for n, x in run.crew.agents.items():
        t, c = run.dir / "tabs" / n, run.dir / "checkins" / n
        note = c.read_text().strip().split(" ", 3) if c.exists() else None
        state = "checked in" if note else "opened, silent" if t.exists() else "waiting: " + (x["when"] or x["group"])
        print(f"  {n:14} {run.placement[n]:10} {state:16} " + (f"status written {ages[n]}" if n in ages else "no status yet" if t.exists() else ""))


def main(argv=None):
    p = argparse.ArgumentParser(prog="crewcall", description=__doc__.splitlines()[0])
    s = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help=None, *args):
        q = s.add_parser(name, **({"help": help} if help else {}))
        for x, kw in args:
            q.add_argument(x, **kw)
        q.set_defaults(fn=fn)
    resume = ("--resume", dict(action="store_true", help="continue the last session in that folder"))
    add("machines", cmd_machines, "show each machine, how busy it is and whether they reach each other", ("--mesh", dict(action="store_true")))
    add("plan", cmd_plan, "check a plan folder and show which agent goes where", ("folder", {}))
    add("sync", cmd_sync, "copy a plan to its machines", ("folder", {}))
    add("launch", cmd_launch, "copy a plan and start the lead and the first group", ("folder", {}))
    add("start", cmd_start, "start agents or a group (in a run folder)", ("names", dict(nargs="+")), resume)
    add("tell", cmd_tell, "send a message to an agent", ("name", {}), ("text", {}))
    add("read", cmd_read, "show an agent's screen", ("name", {}))
    add("checkin", cmd_checkin, "say that you are there", ("name", {}), ("note", dict(nargs="?", default="")))
    add("status", cmd_status, "show who runs, who checked in and when each last wrote")
    add("_open", cmd_open, None, ("name", {}), resume)
    add("_run", cmd_run, None, ("name", {}), resume)
    add("_send", cmd_send, None, ("name", {}), ("data", {}))
    a = p.parse_args(argv)
    try:
        a.fn(a)
    except (Problem, subprocess.TimeoutExpired) as e:
        print(f"crewcall: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
