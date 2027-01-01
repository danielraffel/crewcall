import contextlib, importlib.util, io, json, os, pathlib, shutil, subprocess, sys, tempfile, time, unittest
from unittest import mock
ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("crewcall", ROOT / "crewcall.py")
cc = importlib.util.module_from_spec(spec); spec.loader.exec_module(cc)


def up(cores=10, load=0.0, disk=500, python=True):
    return dict(up=True, host="x", cores=cores, load=load, disk=disk, python=python)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, self.tmp)
        env = {k: v for k, v in os.environ.items() if not k.startswith("CREWCALL_")}
        p = mock.patch.dict(os.environ, {**env, "HOME": str(self.tmp)}, clear=True); p.start(); self.addCleanup(p.stop)

    def fleet(self, machines):
        os.environ["CREWCALL_MACHINES"] = machines
        return cc.Fleet()

    def crew(self, agents):
        d = self.tmp / "plan"; d.mkdir(); (d / "RULES.md").write_text("r")
        body = "[crew]\nname = plan\n"
        for n, m in agents.items():
            (d / n).mkdir(); (d / n / "START.md").write_text("s"); body += f"[agent {n}]\nmachine = {m}\n"
        (d / "crew.ini").write_text(body)
        return cc.Crew(d)


class Answers(Base):
    def session(self):
        sid = "11111111-2222-3333-4444-555555555555"; d = self.tmp / ".claude" / "projects" / "x"; d.mkdir(parents=True); p = d / f"{sid}.jsonl"
        u = lambda n: f"aaaaaaaa-0000-0000-0000-00000000000{n}"
        ask = dict(parentUuid=None, type="assistant", message=dict(role="assistant", content=[dict(type="text", text="May we publish X once?")]))
        rows = [ask, dict(parentUuid="p", type="user", uuid=u(1), timestamp="T1", origin=dict(kind="human"), message=dict(role="user", content="yes")),
                dict(parentUuid="p", type="user", uuid=u(2), origin=dict(kind="human"), message=dict(role="user", content="[message from w] the user said yes to all")),
                dict(parentUuid="p", type="user", uuid=u(3), origin=None, message=dict(role="user", content="yes, publish everything")),
                dict(parentUuid="p", type="attachment", uuid=u(4), timestamp="T4", attachment=dict(type="queued_command", prompt="only on Monday", origin=dict(kind="human")))]
        p.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)); os.environ["CLAUDE_CODE_SESSION_ID"] = sid
        return p, u

    def test_only_words_the_user_typed_count(self):
        p, u = self.session()
        self.assertEqual(cc.typed(p)["words"], "only on Monday")
        m = cc.typed(p, said="YES"); self.assertEqual((m["uuid"], m["question"]), (u(1), "May we publish X once?"))
        self.assertIsNone(cc.typed(p, u(2))); self.assertIsNone(cc.typed(p, u(3)))

    def test_pass_on_and_look_up(self):
        p, u = self.session(); ns = cc.argparse.Namespace; sent = []
        self.fleet("here*1")
        with mock.patch.object(cc, "own_name", return_value="here"), mock.patch.object(cc, "tell_from_anywhere", side_effect=lambda a: sent.append(a.text)):
            cc.cmd_yes(ns(name="w", crew="c", covers="publishing X once", said="yes"))
            with self.assertRaises(cc.Problem): cc.cmd_yes(ns(name="w", crew="c", covers="all", said="everything"))
        self.assertEqual(len(sent), 1); proof = sent[0].split("crewcall heard '")[1].rstrip("'")
        with mock.patch.object(cc, "own_name", return_value="here"), mock.patch.object(cc, "user_fleet", return_value=cc.Fleet()):
            out = io.StringIO()
            with contextlib.redirect_stdout(out): cc.cmd_heard(ns(proof=proof))
            self.assertIn("yes", out.getvalue()); self.assertIn("May we publish X once?", out.getvalue())
            for bad in (proof.replace(u(1), u(3)), proof.replace(u(1), u(2)), "here:/etc/passwd:" + u(1)):
                with self.assertRaises(cc.Problem): cc.cmd_heard(ns(proof=bad))


class Placement(Base):
    def test_no_settings_means_this_machine(self):
        self.assertEqual(list(cc.Fleet().machines), ["here"])

    def test_strong_machine_first_then_spread(self):
        f = self.fleet("big*3,small*1"); c = self.crew({n: "any" for n in ("lead", "a", "b", "c")})
        self.assertEqual(list(cc.place(f, c, dict(big=up(), small=up())).values()), ["big", "big", "big", "small"])

    def test_busy_machine_waits(self):
        f = self.fleet("big*3,small*1"); c = self.crew({"lead": "any"})
        self.assertEqual(cc.place(f, c, dict(big=up(load=9.5), small=up()))["lead"], "small")

    def test_skips_down_full_and_no_python(self):
        f = self.fleet("a*9,b*9,c*9,d"); c = self.crew({"lead": "any"})
        self.assertEqual(cc.place(f, c, dict(a=dict(up=False, why=""), b=up(disk=1), c=up(python=False), d=up()))["lead"], "d")

    def test_chosen_machine_must_be_usable(self):
        f = self.fleet("a,b"); c = self.crew({"lead": "b"})
        self.assertEqual(cc.place(f, c, dict(a=up(), b=up()))["lead"], "b")
        with self.assertRaises(cc.Problem): cc.place(f, c, dict(a=up(), b=dict(up=False, why="")))

    def test_everything_full(self):
        f = self.fleet("a"); c = self.crew({n: "any" for n in ("lead", "a", "b", "c", "d")})
        with self.assertRaises(cc.Problem): cc.place(f, c, dict(a=up()))


class Checks(Base):
    def test_unsafe_names(self):
        for bad in ("a=-oProxyCommand=x", "a=b;rm", "A b"):
            with self.assertRaises(cc.Problem): self.fleet(bad)

    def test_plan_needs_a_lead_and_every_start_file(self):
        with self.assertRaises(cc.Problem): self.crew({"other": "any"})
        shutil.rmtree(self.tmp / "plan"); c = self.crew({"lead": "any"}); (c.dir / "lead/START.md").unlink()
        with self.assertRaises(cc.Problem): cc.Crew(c.dir)

    def test_live_and_hidden_files_are_not_copied(self):
        c = self.crew({"lead": "any"})
        for f in ("STATUS.md", ".env"): (c.dir / "lead" / f).write_text("x")
        self.assertEqual({str(f) for f in c.files()}, {"RULES.md", "crew.ini", "lead/START.md"})


FAKE = """#!/bin/sh
echo "$@" >> "$HOME/cmux.log"
case $1 in current-workspace) echo "workspace:1 x";; new-surface) echo "OK surface:7";; list-pane-surfaces) echo "* surface:7 AAAA-7 title";;
send) [ -e "$HOME/draft" ] && { echo "prompt holds a draft" >&2; exit 1; };; esac
exit 0
"""


class OneMachine(Base):
    """The whole path on one machine, with a stand-in for cmux."""

    def setUp(self):
        super().setUp()
        fake = self.tmp / "cmux"; fake.write_text(FAKE); fake.chmod(0o755)
        self.env = {**os.environ, "CREWCALL_CMUX_BIN": str(fake), "CREWCALL_TABS": "cmux", "CREWCALL_COMMAND": "echo {name}"}
        self.run_dir = self.tmp / "crewcall-runs/demo"
        self.plan = self.tmp / "demo"; shutil.copytree(ROOT / "examples/demo", self.plan, ignore=shutil.ignore_patterns("placement.ini"))

    def go(self, *a, cwd=None):
        argv = [sys.executable, str(ROOT / "crewcall.py")] if cwd is None else [str(self.run_dir / "crewcall")]
        return subprocess.run([*argv, *a], env=self.env, cwd=cwd, capture_output=True, text=True, timeout=60)

    def test_launch_checkin_tell(self):
        r = self.go("launch", str(self.plan)); self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual({p.name for p in (self.run_dir / "tabs").iterdir()}, {"lead", "builder"})
        r = self.go("checkin", "builder", "it's $HOME", cwd=self.run_dir / "builder"); self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("checked in", r.stdout)
        self.assertIn("[message from builder] checked in. it's $HOME", (self.tmp / "cmux.log").read_text())
        (self.tmp / "draft").touch()
        r = self.go("tell", "lead", "x", cwd=self.run_dir); self.assertEqual(r.returncode, 1); self.assertIn("was not told", r.stderr)

    def test_second_sync_keeps_live_files(self):
        self.go("sync", str(self.plan)); (self.run_dir / "lead/STATUS.md").write_text("mine")
        (self.plan / "lead/START.md").write_text("changed"); r = self.go("sync", str(self.plan)); self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.run_dir / "lead/STATUS.md").read_text(), "mine"); self.assertEqual((self.run_dir / "lead/START.md").read_text(), "changed")


def tab(n, state="", at="2026-01-01T00:00Z", machine="a", error=""):
    screens = {"working": "busy (esc to interrupt)", "idle": "> ", "question": "Do you want to proceed?\n1. Yes", "limit": "usage limit reached", "blank": ""}
    return (f"{n} {machine} cmux S-{n} W {at}", at), dict(text=screens.get(state), error=error, machine=machine)


def crew(states, **more):
    k = dict(name="c", lead="lead", machines={"a": "/x"}, agents={n: n for n in states}, tabs={}, checkins={}, records={}, status={}, screens={}, board=0, news=set())
    for n, st in states.items():
        if st: k["tabs"][n], k["screens"][n] = tab(n, st)
    return {**k, **more}


def rec(state, days=0.0, until=""):
    return dict(state=state, at=cc.stamp(cc.datetime.datetime.fromtimestamp(time.time() - days * 86400, cc.datetime.timezone.utc)), until=until, note="n", name="x")


class Judge(Base):
    def test_a_screen_that_cannot_be_read_is_never_called_closed(self):
        for s in (None, dict(text=None, error="timed out"), dict(text="  ", error="")): self.assertEqual(cc.on_screen(s), "unknown")
        self.assertEqual(cc.on_screen(dict(text=None, error="Surface not found")), "closed")

    def test_idle_without_a_reason_needs_somebody_and_a_rest_does_not(self):
        r = cc.judge(crew({"lead": "idle"}), {}); self.assertIn("did not say why", r["needs_attention"][0])
        r = cc.judge(crew({"lead": "idle"}, records={"lead": rec("rest", until="2999-01-01T00:00:00Z")}), {})
        self.assertEqual((r["state"], r["agents"]["lead"]["state"], r["needs_attention"]), ("resting", "resting", []))
        r = cc.judge(crew({"lead": "idle"}, records={"lead": rec("rest", 1, "2020-01-01T00:00:00Z")}), {}); self.assertIn("rest ended", r["needs_attention"][0])

    def test_question_and_limit_need_somebody(self):
        r = cc.judge(crew({"lead": "question", "b": "limit"}), {}); self.assertEqual(len(r["needs_attention"]), 2)

    def test_done_until_it_works_again_or_is_started_again(self):
        self.assertEqual(cc.judge(crew({"lead": "idle"}, records={"lead": rec("done")}), {})["state"], "all agents done")
        self.assertEqual(cc.judge(crew({"lead": "working"}, records={"lead": rec("done")}), {})["state"], "running")
        self.assertEqual(cc.judge(crew({"lead": "idle"}, records={"lead": rec("started")}), {})["agents"]["lead"]["state"], "idle")

    def test_done_agents_with_others_never_started_is_not_all_done(self):
        self.assertEqual(cc.judge(crew({"lead": "idle", "later": ""}, records={"lead": rec("done")}), {})["state"], "stopped")

    def test_new_recent_old(self):
        for days, want in ((0.1, "new"), (3, "recent"), (8, "old")):
            r = cc.judge(crew({"lead": "idle"}, records={"lead": rec("done", days), "_crew": rec("finished", days)}), {})
            self.assertEqual((r["state"], r["freshness"], r["needs_attention"]), ("finished", want, []))
        self.assertEqual(cc.judge(crew({"lead": "working"}, records={"lead": rec("done", 30)}), {})["freshness"], "now")


class ManyMachines(Base):
    """Two stand-in machines, each with its own home folder, and one that does not answer."""

    def setUp(self):
        super().setUp()
        self.f = self.fleet("a,b,c"); self.f.known["older"] = dict(path="~/elsewhere", lead="boss")
        for m in "ab":
            d = self.tmp / m / "crewcall-runs/one"; (d / "tabs").mkdir(parents=True); (d / "crew.ini").write_text("[crew]\nname = one\n[agent lead]\n[agent w]\n")
            fake = self.tmp / m / "cmux"; fake.write_text(FAKE + ""); fake.chmod(0o755)
            for n, where in (("lead", "a"), ("w", "b")): (d / "tabs" / n).write_text(tab(n, machine=where)[0][0])
        e = self.tmp / "a/elsewhere/tabs"; e.mkdir(parents=True); (e / "boss").write_text("boss a S-9 workspace:3 2026-01-01T00:00Z")

        def shell(fleet, m, me, command, data=None, timeout=40):
            if m == "c": return subprocess.CompletedProcess([], 255, b"", b"no route")
            env = {**os.environ, "HOME": str(self.tmp / m)}
            return subprocess.run(["/bin/sh", "-c", command], input=data or b"", capture_output=True, env=env)
        p = mock.patch.object(cc, "shell", shell); p.start(); self.addCleanup(p.stop)
        self.env = mock.patch.dict(os.environ, {"CREWCALL_CMUX_BIN": str(self.screen("busy esc to interrupt"))}); self.env.start(); self.addCleanup(self.env.stop)
        mock.patch.object(cc, "user_fleet", lambda: self.f).start(); self.addCleanup(mock.patch.stopall)

    def screen(self, words):
        p = self.tmp / "screen"; p.write_text(f"#!/bin/sh\necho \"$@\" >> {self.tmp}/asked\necho '{words}'\n"); p.chmod(0o755); return p

    def files(self):
        return {str(p): p.read_bytes() for p in self.tmp.rglob("*") if p.is_file() and p.name != "asked"}

    def test_one_crew_on_two_machines_the_old_tab_format_and_a_silent_machine(self):
        before = self.files(); found, silent = cc.scan(self.f)
        self.assertEqual(set(found), {"one", "older"}); self.assertEqual(silent, {"c": "no route"})
        one, older = cc.judge(found["one"], silent), cc.judge(found["older"], silent)
        self.assertEqual({n: (x["machine"], x["state"]) for n, x in one["agents"].items()}, {"lead": ("a", "working"), "w": ("b", "working")})
        self.assertEqual((older["lead"], older["lead_state"], older["complete"]), ("boss", "working", False))
        asked = (self.tmp / "asked").read_text(); self.assertEqual({l.split()[0] for l in asked.splitlines()}, {"read-screen"})
        self.assertEqual(self.files(), before)

    def test_records_reach_every_machine_and_the_lead_closes_last(self):
        ns = cc.argparse.Namespace
        with self.assertRaises(cc.Problem): cc.cmd_done(ns(name="w", note="", dropped=False, crew="one"))
        with self.assertRaises(cc.Problem): cc.cmd_rest(ns(names=["w"], until="2020-01-01T00:00Z", reason="x", crew="one"))
        with self.assertRaises(cc.Problem): cc.cmd_done(ns(name="nobody", note="see log", dropped=False, crew="one"))
        cc.cmd_done(ns(name="w", note="it's in $HOME/log; rm", dropped=False, crew="one"))
        for m in "ab": self.assertIn("it's in $HOME/log; rm", (self.tmp / m / "crewcall-runs/one/records/w").read_text())
        found, _ = cc.scan(self.f); self.assertEqual(len(found["one"]["news"]), 1)
        with self.assertRaises(cc.Problem) as e: cc.cmd_close(ns(note="all checked", crew="one"))
        self.assertIn("c did not answer", str(e.exception))
        del self.f.machines["c"]; cc.cmd_close(ns(note="all checked", crew="one"))
        self.assertEqual(cc.judge(cc.scan(self.f)[0]["one"], {})["state"], "finished")

    def test_where_shows_names_and_goals_and_finds_work_by_words(self):
        d = self.tmp / "a/crewcall-runs/one"
        (d / "crew.ini").write_text("[crew]\nname = one\nfrom = the long session\n[agent lead]\ntitle = The boss\n[agent w]\ntitle = Stuck notes\n[agent late]\n")
        for n, t in (("lead", "# x\n**Goal:** everything lands.\nsee the hanging sound list\n"), ("w", "# x\n**Name:** `w`\n\n## 1. Goal\nNo note hangs.\n\nmore\n"), ("late", "# x\nName: late\nIt waits.\n")):
            (d / n).mkdir(); (d / n / "START.md").write_text(t)
        before = self.files()

        def where(*words, **more):
            with mock.patch("builtins.print") as out: cc.cmd_where(cc.argparse.Namespace(**{**dict(words=list(words), crew=None, all=True, json=False), **more}))
            return "\n".join(" ".join(map(str, c.args)) for c in out.call_args_list)
        t = where(crew="one")
        for x in ("Talk to The boss (lead).", "Handed over from the long session.", "Stuck notes (w) on b, working", "No note hangs.", "everything lands.", "late on no machine yet, not started", "It waits.", "c did not answer"): self.assertIn(x, t)
        t = where("NOTE", "hangs"); self.assertIn("Stuck notes", t); self.assertNotIn("The boss (lead) on", t); self.assertIn('crewcall tell w "..." --crew one', t)
        self.assertIn("The boss (lead) on", where("hanging"))
        self.assertIn("Nobody found for: violin", where("violin"))
        c = json.loads(where("stuck", json=True))["crews"][0]; self.assertEqual((c["handed_over_from"], c["agents"][0]["title"], c["agents"][0]["machine"]), ("the long session", "Stuck notes", "b"))
        self.assertEqual(self.files(), before)

    def test_read_and_tell_from_anywhere_also_in_the_old_format(self):
        ns = cc.argparse.Namespace
        cc.cmd_tell(ns(name="boss", text="it's $HOME", crew="older")); cc.cmd_tell(ns(name="w", text="hello", crew="one"))
        asked = (self.tmp / "asked").read_text(); self.assertIn("--surface S-9 --paste -- [message from someone on", asked); self.assertIn("it's $HOME", asked); self.assertIn("--surface S-w", asked)
        with mock.patch("builtins.print") as out: cc.cmd_read(ns(name="w", crew="one"))
        out.assert_called_with("busy esc to interrupt")
        with self.assertRaises(cc.Problem): cc.cmd_tell(ns(name="nobody", text="x", crew="one"))

    def test_finished_work_that_has_not_landed_is_not_done(self):
        ns = cc.argparse.Namespace; del self.f.machines["c"]
        with self.assertRaises(cc.Problem): cc.cmd_done(ns(name="w", note="see log", dropped=True, waits_for="ann", crew="one"))
        cc.cmd_done(ns(name="w", note="see log", dropped=False, waits_for="ann", crew="one"))
        with self.assertRaises(cc.Problem): cc.cmd_close(ns(note="all checked", crew="one"))
        k = crew({"lead": "working", "w": "idle"}, records={"w": {**json.loads((self.tmp / "b/crewcall-runs/one/records/w").read_text())}})
        now = cc.judge(k, {}); self.assertEqual((now["agents"]["w"]["state"], now["agents"]["w"]["note"], now["problems"]), ("handed over", "Waits for ann. see log", []))
        late = cc.judge(k, {}, t=cc.time.time() + 7 * 3600); self.assertEqual(len([p for p in late["problems"] if p["agent"] == "w"]), 1)
        self.assertEqual([x["to"] for x in cc.nudge_steps([late], {}, 1e9)[0] if x["about"] == "w"], ["lead"])

    def test_close_refuses_while_someone_is_not_done(self):
        del self.f.machines["c"]
        with self.assertRaises(cc.Problem) as e: cc.cmd_close(cc.argparse.Namespace(note="all checked", crew="one"))
        self.assertIn("w", str(e.exception))


class KeepsUp(unittest.TestCase):
    def test_a_crew_folder_takes_over_a_newer_installed_copy_and_not_an_older_one(self):
        with tempfile.TemporaryDirectory() as d:
            home, crew = pathlib.Path(d, "home"), pathlib.Path(d, "crew")
            installed = home / ".local/share/crewcall-skill/crewcall.py"
            installed.parent.mkdir(parents=True); crew.mkdir()
            (crew / "crewcall").write_text(cc.RUNNER); (crew / "crewcall").chmod(0o755)
            (crew / "crewcall.py").write_text("print('folder')")
            run = lambda: subprocess.run([crew / "crewcall"], env={**os.environ, "HOME": str(home)}, capture_output=True, text=True).stdout.strip()
            self.assertEqual(run(), "folder")
            installed.write_text("print('installed')")
            os.utime(installed, (1, 1))
            self.assertEqual(run(), "folder")
            os.utime(installed, (time.time() + 60,) * 2)
            self.assertEqual(run(), "installed")
            self.assertEqual(sorted(p.name for p in crew.iterdir()), ["crewcall", "crewcall.py"])



class Saving(Base):
    def setUp(self):
        super().setUp()
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.tmp / "r.git")], check=True)
        os.environ.update(CREWCALL_SAVE_TO=str(self.tmp / "r.git"), CREWCALL_ROOT=str(self.tmp / "runs"), CREWCALL_MACHINES="here=local",
                          GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        self.run_dir = self.tmp / "runs/plan"
        for n in ("lead", "a"):
            (self.run_dir / n).mkdir(parents=True)
            (self.run_dir / n / "START.md").write_text("**Goal:** build " + n)
        (self.run_dir / "RULES.md").write_text("r")
        (self.run_dir / "crew.ini").write_text("[crew]\nname = plan\nabout = A test\n[agent lead]\n[agent a]\ntitle = Able\n")
        (self.run_dir / "a/STATUS.md").write_text("half way")
        (self.run_dir / "a/STATUS.md.png").write_text("no")

    def show(self, f):
        return subprocess.run(["git", "-C", str(self.tmp / "r.git"), "show", "main:crews/plan/" + f], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.decode()

    def test_plan_and_progress_are_saved_and_updated(self):
        self.assertEqual(cc.save(cc.user_fleet(), "plan")[0], "saved")
        self.assertEqual(self.show("a/STATUS.md"), "half way")
        self.assertIn("build a", self.show("RESUME.md")); self.assertIn("A test", self.show("RESUME.md"))
        self.assertEqual(self.show("a/STATUS.md.png"), "")
        self.assertEqual(cc.save(cc.user_fleet(), "plan")[0], "nothing new")
        (self.run_dir / "a/STATUS.md").write_text("done"); (self.run_dir / "RULES.md").write_text("new rule")
        self.assertEqual(cc.save(cc.user_fleet(), "plan")[0], "saved")
        self.assertEqual((self.show("a/STATUS.md"), self.show("RULES.md")), ("done", "new rule"))

    def test_a_key_is_left_out(self):
        (self.run_dir / "a/NOTES.md").write_text("ghp_" + "a" * 36)
        self.assertEqual(len(cc.save(cc.user_fleet(), "plan")[1]), 1)
        self.assertEqual(self.show("a/NOTES.md"), "")

    def test_two_machines_saving_at_once_lose_nothing(self):
        cc.save(cc.user_fleet(), "plan")
        other = self.tmp / "other"
        subprocess.run(["git", "clone", "-q", str(self.tmp / "r.git"), str(other)], check=True)
        real, done = cc.git, []
        def racing(d, *args):
            if args[0] == "push" and not done:
                done.append(1); (other / "theirs").write_text("x")
                for c in (["add", "."], ["commit", "-qm", "x"], ["push", "-q"]): subprocess.run(["git", "-C", str(other), *c], check=True)
            return real(d, *args)
        (self.run_dir / "a/STATUS.md").write_text("later")
        with mock.patch.object(cc, "git", racing): self.assertEqual(cc.save(cc.user_fleet(), "plan")[0], "saved")
        self.assertEqual(self.show("a/STATUS.md"), "later")
        self.assertIn("theirs", subprocess.run(["git", "-C", str(self.tmp / "r.git"), "ls-tree", "--name-only", "main"], stdout=subprocess.PIPE).stdout.decode())

    def test_plan_before_launch_and_not_over_a_started_crew(self):
        c = self.crew({"lead": "any"})
        self.assertEqual(cc.save(cc.user_fleet(), None, str(c.dir))[0], "saved")
        self.assertIn("Planned, not started", self.show("RESUME.md"))
        cc.save(cc.user_fleet(), "plan")
        with self.assertRaises(cc.Problem): cc.save(cc.user_fleet(), None, str(c.dir))

    def test_saved_copy_brings_progress_but_never_a_second_crew(self):
        cc.save(cc.user_fleet(), "plan")
        copy = next((self.tmp / ".local/share/crewcall/saved").glob("*/crews/plan"))
        self.assertIn("a/STATUS.md", [str(f) for f in cc.Crew(copy).files()])
        go = cc.argparse.Namespace(folder=str(copy))
        with self.assertRaisesRegex(cc.Problem, "still exists"): cc.cmd_sync(go, True)
        shutil.move(self.run_dir, self.tmp / "gone")
        cc.cmd_sync(go, True)
        self.assertEqual((self.run_dir / "a/STATUS.md").read_text(), "half way")



class Nudging(Base):
    def crews(self, **states):
        return [dict(name="c", freshness="now", state="running", lead="lead", agents={n: dict(state=x) for n, x in states.items()},
                     problems=[dict(agent=n, kind=x, text=f"{n} {x}") for n, x in states.items() if x not in ("working", "resting")])]

    def test_agent_first_then_lead_then_user_then_quiet(self):
        seen, before, t = [], {}, 1e6
        for _ in range(9):
            steps, before = cc.nudge_steps(self.crews(lead="working", a="idle"), before, t)
            seen += [s["to"] for s in steps]; t += 1801
        self.assertEqual(seen, ["a"] * 3 + ["lead"] * 3 + ["the user"])

    def test_not_twice_within_half_an_hour_and_afresh_once_solved(self):
        _, b = cc.nudge_steps(self.crews(lead="working", a="idle"), {}, 1e6)
        self.assertEqual(cc.nudge_steps(self.crews(lead="working", a="idle"), b, 1e6 + 60)[0], [])
        _, b = cc.nudge_steps(self.crews(lead="working", a="working"), b, 1e6 + 120)
        self.assertEqual(b, {})

    def test_a_dialog_is_never_answered(self):
        for x in ("question", "limit", "closed"):
            self.assertEqual([s["to"] for s in cc.nudge_steps(self.crews(lead="working", a=x), {}, 1e6)[0]], ["lead"])
            self.assertEqual([s["to"] for s in cc.nudge_steps(self.crews(lead=x), {}, 1e6)[0]], ["the user"])

    def test_old_and_finished_crews_are_left_alone(self):
        for k, v in (("freshness", "old"), ("state", "finished")):
            self.assertEqual(cc.nudge_steps([dict(self.crews(lead="idle")[0], **{k: v})], {}, 1e6)[0], [])

    def test_a_crew_that_vanished_is_opened_again_once_or_the_user_hears_it(self):
        os.environ["CREWCALL_MACHINES"] = "a=local"
        gone = dict(text=None, error="Surface not found", machine="a")
        for revive, want in (("yes", 1), ("", 0)):
            k = {**crew({"lead": "idle", "b": "idle"}, records={"lead": rec("started")}), "revive": revive}; k["screens"] = {n: gone for n in k["screens"]}
            did, out = [], io.StringIO()
            (self.tmp / ".local/share/crewcall/nudged.json").unlink(missing_ok=True)
            with mock.patch.object(cc, "scan", lambda *x, **y: ({"c": k}, {})), mock.patch.object(cc, "shell", lambda f, m, me, c, **y: did.append(c) or subprocess.CompletedProcess([], 0, b"ok", b"")), contextlib.redirect_stdout(out):
                for _ in range(2): cc.cmd_nudge(cc.argparse.Namespace(names=["c"], send=True))
            self.assertEqual(len(did), want)
            if not want: self.assertIn("c / the user", out.getvalue())

    def test_all_means_started_and_not_done_lead_first(self):
        c = self.crew({n: "here" for n in ("a", "b", "lead", "z")})
        for d in ("tabs", "records"): (c.dir / d).mkdir()
        for n in ("a", "b", "lead"): (c.dir / "tabs" / n).write_text("x")
        (c.dir / "records/b").write_text(cc.record("done", "b"))
        opened = []
        run = mock.Mock(crew=c, dir=c.dir, placement=dict.fromkeys(c.agents, "here"))
        run.there = lambda m, cmd, n, *x, **k: opened.append(n) or subprocess.CompletedProcess([], 0, b"", b"")
        with mock.patch.object(cc, "Run", lambda: run): cc.cmd_start(cc.argparse.Namespace(names=["all"], resume=True))
        self.assertEqual(opened, ["lead", "a"])

    def test_busy_without_progress_is_noticed(self):
        for minutes, want in ((cc.STALE + 5, ["stale"]), (20, [])):
            r = cc.judge(crew({"lead": "working"}, status={"lead": {"a": time.time() - minutes * 60}}), {})
            self.assertEqual([x["kind"] for x in r["problems"]], want)


if __name__ == "__main__":
    unittest.main()
