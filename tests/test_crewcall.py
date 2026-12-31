import importlib.util, os, pathlib, shutil, subprocess, sys, tempfile, unittest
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


if __name__ == "__main__":
    unittest.main()
