"""Tests for backend.py - no server and no MATLAB needed.

    python3 -m unittest discover -s tests -v

The "server" is this PC (local mode, like `mrdash --local`), and MATLAB is replaced by
a tiny fake script, so the real launch / poll / queue / stop / remove scripts run.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import backend as B  # noqa: E402

HOSTNAME = subprocess.run(["hostname"], capture_output=True, text=True).stdout.strip()

FAKE_MATLAB = r'''#!/bin/bash
# fake MATLAB: prints its arguments; the statement decides what happens
echo "fake matlab $*"
case "$*" in
  *sleep2*) sleep 2;;
  *sleep30*) sleep 30;;
  *outofmemory*) kill -9 $$;;
esac
case "$*" in *waitgo*) while [ -e "$PWD/hold" ]; do sleep 0.1; done;; esac
case "$*" in *tag_*) printf '%s\n' "$*" | grep -o 'tag_[a-z0-9]*' >> "$PWD/started.txt";; esac
case "$*" in *fail*) echo "Error: boom"; exit 1;; esac
exit 0
'''

# fake curl: keeps its config file (-K), its arguments and an uploaded mail, and answers
# with MRDASH_FAKE_CODE (default 200) and MRDASH_FAKE_BODY
FAKE_CURL = r'''#!/bin/bash
D="$MRDASH_FAKE_CURL_DIR"
n=$(ls "$D"/call*.args 2>/dev/null | wc -l)
printf '%s\n' "$*" > "$D/call$n.args"
while [ $# -gt 0 ]; do [ "$1" = -K ] && cp "$2" "$D/call$n.cfg"; shift; done
val() { sed -n "s/^$1 = \"\(.*\)\"\$/\1/p" "$D/call$n.cfg" | head -n 1; }
m="$(val upload-file)"; [ -n "$m" ] && cp "$m" "$D/call$n.mail"
o="$(val output)"; [ -n "$o" ] && printf '%s' "${MRDASH_FAKE_BODY:-ok}" > "$o"
printf '%s' "${MRDASH_FAKE_CODE:-200}"
exit 0
'''


def curl_config(text):
    """[(option, value)] of a curl config file as written by the notification sender."""
    out = []
    for line in text.splitlines():
        if " = " not in line:
            out.append((line.strip(), None))
            continue
        k, v = line.split(" = ", 1)
        v = v[1:-1]
        s, i = [], 0
        while i < len(v):
            if v[i] == "\\" and i + 1 < len(v):
                s.append({"n": "\n", "t": "\t", "r": "\r"}.get(v[i + 1], v[i + 1]))
                i += 2
            else:
                s.append(v[i])
                i += 1
        out.append((k, "".join(s)))
    return out


def read(path):
    with open(path) as f:
        return f.read()


def write(path, text):
    with open(path, "w") as f:
        f.write(text)


class Pure(unittest.TestCase):
    def test_statement(self):
        self.assertEqual(B.build_statement("script", script="/a/it's.m"), "run('/a/it''s.m');")
        self.assertEqual(B.build_statement("command", command="a=1\nb=2", add_path=True),
                         "addpath(genpath(pwd)); a=1; b=2")
        self.assertEqual(B.script_from_stmt("IBO = 2; run('/x/m.m');"), "/x/m.m")

    def test_sweep(self):
        self.assertEqual(B.parse_sweep("IBO = [0 2 4 6]"), ("IBO", ["0", "2", "4", "6"]))
        self.assertEqual(B.parse_sweep("IBO = 0:2:6"), ("IBO", ["0", "2", "4", "6"]))
        self.assertEqual(B.parse_sweep("n = 1:3"), ("n", ["1", "2", "3"]))
        self.assertEqual(B.parse_sweep("x = 0:0.1:0.3")[1], ["0", "0.1", "0.2", "0.3"])
        self.assertEqual(B.parse_sweep("mod = {'QPSK', '16APSK'}"), ("mod", ["'QPSK'", "'16APSK'"]))
        self.assertEqual(B.parse_sweep(""), ("", []))
        for bad in ("[1 2]", "x = ", "x = 1:0:5", "x = 1:100000"):
            with self.assertRaises(ValueError):
                B.parse_sweep(bad)
        self.assertEqual(B.sweep_from_stmt("addpath(genpath(pwd)); IBO = 4; run('/m.m');"), "IBO = 4")
        self.assertEqual(B.sweep_from_stmt("run('/m.m');"), "")

    def test_sweep_values_as_in_matlab(self):
        for text, values in (("x = [1:3 10]", ["1", "2", "3", "10"]),
                             ("x = {[1 2],[3 4]}", ["[1 2]", "[3 4]"]),
                             ("x = [f(1, 2) 3]", ["f(1, 2)", "3"]),
                             ("x = linspace(0,1,5)", ["linspace(0,1,5)"]),
                             ("x = [1 -2]", ["1", "-2"]),
                             ("x = {1:3, 5}", ["1:3", "5"]),               # { }: one value stays one
                             ("x = {a', 'it''s'}", ["a'", "'it''s'"]),     # transpose, quote in a string
                             ("f = {@(x) x.^2, @sin}", ["@(x) x.^2", "@sin"])):
            self.assertEqual(B.parse_sweep(text)[1], values, text)
        for bad in ("x = [1 2", "x = {'a','b'", "x = {'a, 2}", "x = 1]", "x = [1 - 2]", "x = [1:n]"):
            with self.assertRaises(ValueError, msg=bad):
                B.parse_sweep(bad)
            with self.assertRaises(ValueError, msg=bad):
                B.parse_sweeps(bad)

    def test_edit_and_run_gives_one_job_that_runs_the_same(self):
        for stmt in ("x = [1 2]; disp(x)", "x = [1 2; 3 4]; disp(x)", "x = 1:3; disp(x)", "x = a + 4; disp(x)",
                     "m = {'a','b'}; f(m)", "m = 'a;b'; run('/x.m');", "s = 5 % x"):
            a = B.sweep_assignments(stmt)
            combos = B.sweep_jobs(B.parse_sweeps(B.sweep_from_stmt(stmt))) or [[]]
            self.assertEqual(len(combos), 1, stmt)
            self.assertEqual(B.sweep_prefix(combos[0]) + stmt.replace(B.sweep_prefix(a), "", 1), stmt)
        self.assertEqual(B.sweep_text(["x = [1 2]; f", "x = [3 4]; f"]), "x = {[1 2], [3 4]}")
        self.assertTrue(B.is_only_script("run('/a/it''s.m');"))
        self.assertFalse(B.is_only_script("run('/a/m.m'); save_results()"))

    def test_command_lines_are_joined_without_comments(self):
        for text, one in (("x = 5; % power\nsave_all(x)", "x = 5; save_all(x)"),
                          ("fprintf('50%%\\n') % done\ny = x'; % t", "fprintf('50%%\\n'); y = x';"),
                          ("f(1, ... first\n  2)\ng", "f(1, 2); g"),
                          ("a\n%{\nb\n%}\nc", "a; c"),
                          ("M = [\n1 2\n3 4\n]", "M = [ 1 2; 3 4 ]"),
                          ("% only a comment", "")):
            self.assertEqual(B.join_command(text), one)

    def test_multi_sweep(self):
        specs = B.parse_sweeps("BFN = 1:3\nNRB = [25 50]")
        self.assertEqual(specs, [("BFN", ["1", "2", "3"]), ("NRB", ["25", "50"])])
        combos = B.sweep_jobs(specs)
        self.assertEqual(len(combos), 6)
        self.assertEqual(combos[0], [("BFN", "1"), ("NRB", "25")])      # first variable slowest
        self.assertEqual(combos[1], [("BFN", "1"), ("NRB", "50")])
        self.assertEqual(B.sweep_prefix(combos[-1]), "BFN = 3; NRB = 50; ")
        # ';' also separates - but not inside {...} or quotes; a single value is simply set
        self.assertEqual(B.parse_sweeps("mod = {'a;b', 'c'}; x = 2"), [("mod", ["'a;b'", "'c'"]), ("x", ["2"])])
        self.assertEqual(B.parse_sweeps("  \n "), [])
        self.assertEqual(B.sweep_jobs([]), [])
        with self.assertRaises(ValueError):
            B.parse_sweeps("x = 1:3\nx = 4")                             # twice
        with self.assertRaises(ValueError):
            B.parse_sweeps("a = 1:20\nb = 1:20")                         # 400 jobs > 200
        stmt = "addpath(genpath(pwd)); BFN = 4; NRB = 50; run('/m.m');"
        self.assertEqual(B.sweep_assignments(stmt), [("BFN", "4"), ("NRB", "50")])
        self.assertEqual(B.sweep_from_stmt(stmt), "BFN = 4\nNRB = 50")

    def test_log_template(self):
        self.assertEqual(B.expand_log_template("logs/{script}_{value}_{id}.log", script="/a/main.m",
                                               value="'16APSK'"), "logs/main_16APSK_{id}.log")
        self.assertEqual(B.expand_log_template("{label}.log", label="MC sweep, IBO 0-6 dB"),
                         "MC_sweep_IBO_0-6_dB.log")
        self.assertEqual(B.expand_log_template("{script}_{sweep}.log", script="/a/main.m",
                                               sweep="BFN=4_NRB=50"), "main_BFN=4_NRB=50.log")
        self.assertEqual(B.expand_log_template(""), "")

    def test_split_log_colours_matlab_messages(self):
        warn = "     0   12   3.8e-05\n[\bWarning: too few errors!]\b \n[\b> In main (line 768)\nIn run (line 112)]\b \n"
        segs, state = B.split_log("[mrdash] host: x\n" + warn)
        self.assertEqual(state, "")
        self.assertEqual([k for k, _ in segs], ["m", "", "w", "", "w", ""])
        self.assertEqual("".join(t for _, t in segs),
                         "[mrdash] host: x\n     0   12   3.8e-05\nWarning: too few errors! \n"
                         "> In main (line 768)\nIn run (line 112) \n")
        # an error arriving in two pieces keeps its colour across them
        segs1, state = B.split_log("{\bUnrecognized function 'f'.\n")
        segs2, state = B.split_log("Error in main (line 7)\n}\b \ndone\n", state)
        self.assertEqual((segs1[0][0], segs2[0][0], state), ("e", "e", ""))
        self.assertEqual(segs2[-1], ("", " \ndone\n"))
        # -r mode (no markers): recognised from the start of the line
        self.assertEqual([k for k, _ in B.split_log("Warning: x\nError using f\nok\n")[0]], ["w", "e", ""])
        # backspaces still work, and are not confused with the markers
        self.assertEqual(B.clean_text("10%\b\b\b20%\n"), "20%\n")

    def test_log_scanner(self):
        log = ("[mrdash] started\n   IBO   SNR   BER_num   BER_theory\n"
               + "".join(f"     0   {s}   1.5e-02   1.6e-01\n" for s in range(4))
               + "[\bWarning: too few errors!]\b \n[\b> In main (line 768)\nIn run (line 112)]\b \n"
               + "{\bError using f\nbad input\n\nError in main (line 9)\n}\b \n").encode()
        for step in (1, 2, 7, 64, len(log)):         # pieces that cut lines and markers anywhere
            s = B.LogScanner()
            for i in range(0, len(log), step):
                s.feed(log[i:i + step])
            s.flush()
            self.assertEqual((s.warnings, s.errors), (1, 1), step)

    def test_log_scanner_edge_cases(self):
        s = B.LogScanner()
        s.feed(b"Warning: plain -r mode warning\r\nError using foo\r\n")   # no markers, CRLF
        self.assertEqual((s.warnings, s.errors), (1, 1))
        s.feed(b"Error in main (line 3)\n")                # a stack line, not a new error
        s.feed(b"  Warning: indented text is not a MATLAB warning\n")
        self.assertEqual((s.warnings, s.errors), (1, 1))
        s.feed(b"[\bWarning: last line without a break]\b")
        self.assertEqual(s.warnings, 1)                     # waits for the end of the line ...
        s.flush()
        self.assertEqual(s.warnings, 2)                     # ... or for the end of the job
        s.flush()
        self.assertEqual(s.warnings, 2)                     # flushing twice counts nothing twice
        s.feed(b"x" * 70000)                                # a huge line without a break
        s.feed(b"\xff\xfe not utf-8\n")                    # bad bytes: no crash
        self.assertEqual((s.warnings, s.errors), (2, 1))
        s.feed(b"")
        s.flush()
        e = B.LogScanner()
        e.feed(b"{\bError: one\n}\b \n{\bError using two\n}\b \n")
        self.assertEqual(e.errors, 2)                       # one per {..} block, not per line

    def test_status(self):
        base = {"alive": False, "killed": False, "exit": None, "pid": 1, "created": 0, "queued": False}
        self.assertEqual(B.job_status(dict(base, alive=True), 0), "running")
        self.assertEqual(B.job_status(dict(base, alive=True, queued=True), 0), "queued")
        self.assertEqual(B.job_status(dict(base, exit=0), 0), "finished")
        self.assertEqual(B.job_status(dict(base, exit=1), 0), "failed")
        self.assertEqual(B.job_status(base, 100), "lost")

    def test_ssh_errors(self):
        msg = B.explain_ssh_error("@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@",
                                  "me@node1", "node1", 2222)
        self.assertIn("ssh-keygen -R [node1]:2222", msg)
        self.assertIn("Test connection", B.explain_ssh_error("Host key verification failed.", "node1"))
        self.assertIn("Set up key login", B.explain_ssh_error("Permission denied (publickey).", "node1"))

    def test_server_options(self):
        srv = B.Server.from_dict({"host": "node1", "nice": 5, "unknown_key": 1, "matlab_found": "bad"})
        self.assertEqual(srv.label, "node1")
        self.assertEqual(srv.matlab_found, [])
        opts = srv.job_options()
        self.assertEqual(set(opts), set(B.JOB_OPTION_DEFAULTS))
        self.assertEqual(opts["nice"], 5)
        srv.set_job_options(nice=0, launch_mode="detached", host="must-not-change")
        self.assertEqual((srv.nice, srv.launch_mode, srv.host), (0, "detached", "node1"))
        srv.matlab_found = [{"path": "/opt/m/bin/matlab", "release": "R2024b"}]
        self.assertEqual(srv.release_of("/opt/m/bin/matlab"), "R2024b")
        self.assertEqual(srv.release_of("matlab"), "")


class Mounts(unittest.TestCase):
    """Server folders opened in Files / Nautilus (GVfs) and their unmounting."""
    GIO = ("Drive(0): Some Disk\n  Type: GProxyDrive (GProxyVolumeMonitorUDisks2)\n"
           "Mount(0): me on node1.example.org -> sftp://me@node1.example.org/\n  Type: GDaemonMount\n"
           "Mount(1): node2 -> sftp://node2:2222/\n  Type: GDaemonMount\n"
           "Mount(2): USB -> file:///media/usb\n")

    def test_addresses(self):
        self.assertEqual(B.sftp_root(B.Server(host="node1", user="me")), "sftp://me@node1/")
        self.assertEqual(B.sftp_root(B.Server(host="node1", port=2222)), "sftp://node1:2222/")
        self.assertEqual(B.sftp_root(B.Server(host="fe80::1")), "sftp://[fe80::1]/")
        self.assertEqual(B.sftp_url(B.Server(host="n", user="me"), "/home/me/my sim"),
                         "sftp://me@n/home/me/my%20sim")

    def test_parse_and_match(self):
        mounts = B.parse_gio_mounts(self.GIO)
        self.assertEqual(mounts, ["sftp://me@node1.example.org/", "sftp://node2:2222/"])
        self.assertEqual(B.mount_of(B.Server(host="NODE1.example.org", user="me"), mounts), mounts[0])
        self.assertEqual(B.mount_of(B.Server(host="node1.example.org"), mounts), mounts[0])
        self.assertEqual(B.mount_of(B.Server(host="node1.example.org", user="other"), mounts), "")
        self.assertEqual(B.mount_of(B.Server(host="node2", port=2222), mounts), mounts[1])
        self.assertEqual(B.mount_of(B.Server(host="node2"), mounts), "")          # other port
        self.assertEqual(B.mount_of(B.Server(host=""), mounts), "")

    def test_notify_settings(self):
        n = B.notify_settings({"service": "telegram", "log_lines": 500, "on_failed": "yes",
                               "telegram_token": 7, "bogus": 1})
        self.assertEqual(n["service"], "telegram")
        self.assertEqual(n["log_lines"], 50)                       # clamped
        self.assertIs(n["on_failed"], True)                       # wrong type: default kept
        self.assertEqual(n["telegram_token"], "")
        self.assertNotIn("bogus", n)
        self.assertEqual(B.notify_settings({"service": "carrier-pigeon"})["service"], "none")
        self.assertEqual(B.notify_missing({"service": "telegram", "telegram_token": "1:a"}), ["telegram_chat"])
        self.assertEqual(B.notify_missing({"service": "none"}), [])

    def test_notify_conf_is_base64_and_incomplete_sends_nothing(self):
        import base64

        def conf(values):
            return {k: base64.b64decode(v).decode() for k, v in
                    (ln.split("=", 1) for ln in B.notify_conf(values).splitlines() if not ln.startswith("#"))}

        c = conf({"service": "ntfy", "ntfy_topic": " t'o\"p$x ", "on_stopped": False,
                  "custom": "echo  hi\n"})
        self.assertEqual((c["SERVICE"], c["NTFY_TOPIC"], c["ON_STOPPED"]), ("ntfy", "t'o\"p$x", "0"))
        self.assertEqual(c["CUSTOM"], "echo  hi\n")               # a command is kept as typed
        self.assertEqual(conf({"service": "telegram", "telegram_token": "1:a"})["SERVICE"], "none")

    def test_sender_reads_every_value_back(self):
        """The server's sender decodes conf exactly (base64 padding '=' / '==' included)."""
        import subprocess
        values = {"service": "custom", "custom": "x" * 7, "ntfy_topic": "ab", "mail_to": "abc",
                  "smtp_user": "é ' \" $x", "telegram_chat": "-1001234"}
        with tempfile.TemporaryDirectory() as d:
            write(os.path.join(d, "conf"), B.notify_conf(values).rstrip("\n"))   # last line: no newline
            script = B.NOTIFY_SEND_SH.split("SVC=")[0]    # only the part that reads conf
            out = subprocess.run(["bash", "-c", script + 'declare -p C_CUSTOM C_NTFY_TOPIC C_MAIL_TO '
                                  'C_SMTP_USER C_TELEGRAM_CHAT', "x"],
                                 env=dict(os.environ, MRDASH_NOTIFY_CONF=os.path.join(d, "conf")),
                                 capture_output=True, text=True, check=True).stdout
        for k, v in (("CUSTOM", "x" * 7), ("NTFY_TOPIC", "ab"), ("MAIL_TO", "abc"),
                     ("TELEGRAM_CHAT", "-1001234")):
            self.assertIn(f'C_{k}="{v}"', out)
        self.assertIn("é ' ", out)


class SweepsAndQueueOrder(unittest.TestCase):
    """Sweep groups and the queue order."""

    def job(self, jid, label="", stmt="run('/p/a.m');", created=100, **kw):
        return dict(id=jid, label=label, stmt=stmt, workdir="/p", created=created, **kw)

    def test_sweep_part(self):
        self.assertEqual(B.sweep_part("Psat Btypes [BFN=1, simOpt=2]"), ("Psat Btypes", "BFN=1, simOpt=2"))
        self.assertEqual(B.sweep_part("[x=1]"), ("", "x=1"))
        self.assertEqual(B.sweep_part("plain [note]"), ("plain [note]", ""))
        self.assertEqual(B.sweep_part(""), ("", ""))
        self.assertEqual(B.sweep_part("BER [x=[1 2], y=3]"), ("BER", "x=[1 2], y=3"))

    def test_groups_recorded_at_launch(self):
        jobs = [self.job("a", "BER [x=1]", group="g1", glabel="BER"),
                self.job("b", "BER [x=2]", group="g1", glabel="BER"),
                self.job("c", "alone", group="g2")]                  # one job left: no group
        self.assertEqual(B.sweep_groups(jobs), {"a": ("g1", "BER"), "b": ("g1", "BER")})

    def test_queue_reorder(self):
        order = [("a", "k1"), ("b", "k2"), ("c", "k3"), ("d", "k4")]
        self.assertEqual(B.queue_reorder(order, {"d"}, "top"),
                         [("d", "k1"), ("a", "k2"), ("b", "k3"), ("c", "k4")])
        self.assertEqual(B.queue_reorder(order, {"a"}, "bottom"),
                         [("b", "k1"), ("c", "k2"), ("d", "k3"), ("a", "k4")])
        self.assertEqual(B.queue_reorder(order, {"c"}, "up"), [("c", "k2"), ("b", "k3")])
        self.assertEqual(B.queue_reorder(order, {"b", "c"}, "down"),
                         [("d", "k2"), ("b", "k3"), ("c", "k4")])
        self.assertEqual(B.queue_reorder(order, {"a"}, "up"), [])     # already first
        self.assertEqual(B.queue_reorder(order, {"d"}, "down"), [])
        with self.assertRaises(ValueError):
            B.queue_reorder(order, {"a"}, "sideways")
        self.assertEqual(B.queue_key({"id": "x", "order": ""}), "x")
        self.assertEqual(B.queue_key({"id": "x", "order": "a"}), "a")

    def test_status_of_paused_jobs(self):
        base = dict(alive=True, killed=False, exit=None, pid=1, created=0)
        self.assertEqual(B.job_status(dict(base, queued=True, paused=True), 0), "paused")
        self.assertEqual(B.job_status(dict(base, queued=True), 0), "queued")
        self.assertEqual(B.job_status(dict(base, alive=False, exit=3), 0), "failed")


class Updates(unittest.TestCase):
    """The daily look for a newer version, against a small web server on this PC."""

    def answer(self, code, body):
        import http.server
        seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, dict(self.headers)))
                self.send_response(code)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *_a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        url, B.LATEST_URL = B.LATEST_URL, f"http://127.0.0.1:{srv.server_port}/latest"
        try:
            return B.latest_version(timeout=5), seen
        finally:
            B.LATEST_URL = url
            srv.shutdown()
            srv.server_close()

    def test_version_numbers(self):
        self.assertEqual(B.parse_version("v2.10.1"), (2, 10, 1))
        for bad in ("", None, "2.6", "v2.6.0-beta", "2.6.0/../../x", "v2.6.0\nx"):
            self.assertIsNone(B.parse_version(bad), bad)
        now, B.APP_VERSION = B.APP_VERSION, "2.9.0"
        try:
            self.assertTrue(B.is_newer("2.10.0"))                # by number, not by letter
            self.assertFalse(B.is_newer("2.9.0") or B.is_newer("2.8.9") or B.is_newer("junk"))
        finally:
            B.APP_VERSION = now
        self.assertIsNotNone(B.parse_version(B.APP_VERSION))    # a release must have three numbers

    def test_the_newest_release_is_read(self):
        v, seen = self.answer(200, '{"tag_name": "v99.1.0", "html_url": "https://evil.example.org"}')
        self.assertEqual(v, "99.1.0")
        self.assertEqual(B.release_page(v), f"https://github.com/{B.REPO}/releases/tag/v99.1.0")
        self.assertEqual(seen[0][1]["User-Agent"], "mrdash")     # nothing about the user

    def test_no_usable_answer(self):
        for code, body in ((404, "{}"), (403, "{}"), (200, "<html>"), (200, "[]"), (200, '{"tag_name": "x"}')):
            with self.assertRaises(B.UpdateCheckFailed):
                self.answer(code, body)
        url, B.LATEST_URL = B.LATEST_URL, "http://127.0.0.1:9/"          # offline
        try:
            with self.assertRaises(B.UpdateCheckFailed):
                B.latest_version(timeout=2)
        finally:
            B.LATEST_URL = url


class SettingsFile(unittest.TestCase):
    """config.json: first start, private, kept by updates."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mrdash-cfg-")
        self.saved = {k: getattr(B, k) for k in ("_CONFIG_ROOT", "CONFIG_DIR", "CONFIG_FILE")}
        B._CONFIG_ROOT = self.tmp
        B.CONFIG_DIR = os.path.join(self.tmp, B.APP_ID)
        B.CONFIG_FILE = os.path.join(B.CONFIG_DIR, "config.json")

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(B, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_an_update_keeps_the_settings_and_a_backup(self):
        B.Config(servers=[B.Server(host="node1")], refresh_s=9).save()
        self.assertEqual(B.Config.load().refresh_s, 9)
        self.assertFalse(os.path.exists(B.CONFIG_FILE + ".bak"))         # same version: no backup
        with open(B.CONFIG_FILE, encoding="utf-8") as f:
            before = f.read()
        now, B.APP_VERSION = B.APP_VERSION, "99.0.0"
        try:
            cfg = B.Config.load()
            self.assertEqual((cfg.servers[0].host, cfg.refresh_s), ("node1", 9))
            cfg.refresh_s = 30
            cfg.save()
            B.Config.load()                                              # must not replace the backup
        finally:
            B.APP_VERSION = now
        with open(B.CONFIG_FILE + ".bak", encoding="utf-8") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(os.stat(B.CONFIG_FILE + ".bak").st_mode & 0o777, 0o600)

    def test_settings_file_is_private(self):
        B.Config(remote_notify={"service": "telegram", "telegram_token": "secret"}).save()
        self.assertEqual(os.stat(B.CONFIG_FILE).st_mode & 0o777, 0o600)
        self.assertEqual(B.Config.load().remote_notify["telegram_token"], "secret")

    def test_names_that_must_never_change(self):
        """Users would lose their settings or their job list after an update. If one of these
        really has to change, the new version must move the old data over by itself."""
        self.assertEqual((B.APP_ID, B.Server().jobs_dir), ("mrdash", "~/.mrdash_jobs"))
        self.assertLessEqual({"servers", "refresh_s", "log_tail_kb", "notify", "terminal_cmd", "files_cmd",
                              "add_path", "unmount_on_exit", "check_updates", "recent", "launch_form",
                              "remote_notify", "shortcuts"}, set(B.Config().__dict__))
        self.assertLessEqual({"id", "name", "host", "user", "port", "identity_file", "enabled", "local",
                              "matlab_bin", "matlab_flags", "nice", "launch_mode", "max_running",
                              "jobs_dir", "default_workdir", "launch_form"}, set(B.Server().__dict__))

    def test_a_new_user_starts_empty(self):
        self.assertEqual(B.APP_ID, "mrdash")                    # no version: updates keep the settings
        self.assertEqual(B.Config.load().servers, [])
        self.assertEqual(B.Server().jobs_dir, "~/.mrdash_jobs")

    def test_new_job_window_saved_by_apply_survives_a_restart(self):
        cfg = B.Config(launch_form={"server": "x1", "kind": "script", "script": "/p/launch_sim.m",
                                    "sweep": "BFN = [1 2]\nsimOpt = 3", "same_dir": True})
        cfg.save()
        self.assertEqual(B.Config.load().launch_form, cfg.launch_form)

    def test_settings_of_the_wrong_type_get_the_default(self):
        os.makedirs(B.CONFIG_DIR, exist_ok=True)
        write(B.CONFIG_FILE, '{"servers": [{"host": "h", "port": "2222", "nice": null, "name": 7}, 5], '
                             '"refresh_s": "often", "recent": null, "notify": 0}')
        cfg = B.Config.load()
        srv = cfg.servers[0]
        self.assertEqual((len(cfg.servers), srv.host, srv.port, srv.name), (1, "h", 2222, ""))
        self.assertEqual((srv.nice, cfg.refresh_s, cfg.recent, cfg.notify), (B.Server().nice, 5, [], True))

    def test_unknown_settings_are_ignored(self):
        os.makedirs(B.CONFIG_DIR, exist_ok=True)
        write(B.CONFIG_FILE, '{"servers": [{"host": "h", "id": "x1"}], "refresh_s": 9, '
                             '"no_such_setting": {"a": 1}}')
        cfg = B.Config.load()
        self.assertEqual((cfg.servers[0].host, cfg.refresh_s), ("h", 9))
        self.assertNotIn("no_such_setting", cfg.__dict__)


@unittest.skipUnless(shutil.which("bash") and shutil.which("setsid"), "needs bash and setsid")
class LocalJobs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mrdash-test-")
        self.work = os.path.join(self.tmp, "work")
        os.makedirs(self.work)
        self.matlab = os.path.join(self.tmp, "matlab")
        write(self.matlab, FAKE_MATLAB)
        os.chmod(self.matlab, 0o755)
        srv = B.Server(name="test", host="localhost", jobs_dir=os.path.join(self.tmp, "jobs"))
        self.r = B.Remote(srv, local=True)

    def tearDown(self):
        for j in self.r.poll()["jobs"]:
            if j["alive"]:
                self.r.kill_job(j["id"], "KILL")
        shutil.rmtree(self.tmp, ignore_errors=True)

    def launch(self, stmt="disp(1)", **kw):
        kw.setdefault("mode", "detached")
        return self.r.launch(workdir=self.work, stmt=stmt, matlab_bin=self.matlab, **kw)["ID"]

    def wait(self, jid, states, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            j = next((j for j in self.r.poll()["jobs"] if j["id"] == jid), None)
            if j and j["status"] in states:
                return j
            time.sleep(0.3)
        self.fail(f"job {jid} never reached {states}: {j}")

    def log(self, jid):
        return self.r.read_log(jid, -1, 1 << 20)[2].decode()

    def test_finish_and_fail(self):
        ok = self.launch("disp(1)", label="good")
        bad = self.launch("fail")
        j = self.wait(ok, {"finished"})
        self.assertEqual(j["exit"], 0)
        self.assertEqual(j["label"], "good")
        self.assertIn("fake matlab", self.log(ok))
        self.assertEqual(self.wait(bad, {"failed"})["exit"], 1)

    def test_own_log_file_kept_on_remove(self):
        jid = self.launch("disp(1)", log_template="logs/run_{id}.log")
        j = self.wait(jid, {"finished"})
        path = os.path.join(self.work, "logs", f"run_{jid}.log")
        self.assertEqual(j["logpath"], path)
        self.assertTrue(os.path.isfile(path))
        self.assertIn("fake matlab", self.log(jid))
        self.assertGreater(j["logsize"], 0)
        self.assertEqual(self.r.remove_job(jid), "removed")
        self.assertTrue(os.path.isfile(path), "a named log must survive Remove")

    def test_log_exists(self):
        write(os.path.join(self.work, "out.log"), "OLD-CONTENT")
        with self.assertRaises(B.LogExists) as cm:
            self.launch("disp(1)", log_template="out.log")
        self.assertTrue(cm.exception.path.endswith("/work/out.log"))
        jid = self.launch("disp(1)", log_template="out.log", overwrite=True)
        self.wait(jid, {"finished"})
        self.assertNotIn("OLD-CONTENT", read(os.path.join(self.work, "out.log")))

    def test_queue_and_stop(self):
        a = self.launch("sleep30 a", max_running=1)
        self.wait(a, {"running"})
        b = self.launch("sleep2 b", max_running=1)
        self.wait(b, {"queued"})
        self.assertEqual(self.r.kill_job(a, "TERM"), "signalled")
        self.assertEqual(self.wait(a, {"killed"})["exit"], 143)
        self.assertIn("stopped (SIGTERM)", self.log(a))
        self.wait(b, {"running", "finished"}, timeout=20)
        self.wait(b, {"finished"})
        self.assertIn("queued", self.log(b))

    def test_on_finish_and_run_again(self):
        flag = os.path.join(self.tmp, "hook.txt")
        jid = self.launch("disp(1)", label="L1", on_finish=f'echo "$MRDASH_STATUS $MRDASH_EXIT $MRDASH_LABEL" > {flag}')
        self.wait(jid, {"finished"})
        time.sleep(0.5)
        self.assertEqual(read(flag).strip(), "finished 0 L1")
        again = self.r.relaunch(jid, "detached")["ID"]
        self.assertNotEqual(again, jid)
        self.assertEqual(self.wait(again, {"finished"})["label"], "L1")

    def test_killed_by_the_system_is_a_failure_not_a_stop(self):
        flag = os.path.join(self.tmp, "hook.txt")
        hook = f'echo "$MRDASH_STATUS $MRDASH_EXIT" > {flag}'
        jid = self.launch("outofmemory", on_finish=hook)
        self.assertEqual(self.wait(jid, {"failed"})["exit"], 137)
        self.wait_for(lambda: os.path.exists(flag) and read(flag))
        self.assertEqual(read(flag).strip(), "failed 137")
        os.remove(flag)
        jid = self.launch("sleep30", on_finish=hook)
        self.wait(jid, {"running"})
        self.r.kill_job(jid, "TERM")
        self.wait_for(lambda: os.path.exists(flag) and read(flag))
        self.assertEqual(read(flag).strip(), "stopped 143")

    def test_a_long_command_is_read_back_whole(self):
        stmt = "disp(1); " + "x" * 900
        jid = self.launch(stmt, label="L" * 400)
        self.assertLess(len(self.wait(jid, {"finished"})["stmt"]), len(stmt))      # the list has the start
        o = self.r.job_settings(jid)
        self.assertEqual((o["stmt"], o["label"], o["workdir"]), (stmt, "L" * 400, self.work))

    def test_matlab_path_with_tilde_and_a_folder_instead_of_matlab(self):
        with self.assertRaises(B.RemoteError):
            self.r.launch(workdir=self.work, stmt="x", matlab_bin=self.work, mode="detached")
        old, os.environ["HOME"] = os.environ["HOME"], self.tmp
        try:
            jid = self.r.launch(workdir=self.work, stmt="x", matlab_bin="~/matlab", mode="detached")["ID"]
            self.wait(jid, {"finished"})
        finally:
            os.environ["HOME"] = old

    def test_a_failed_tmux_start_leaves_no_job(self):
        bin_dir = os.path.join(self.tmp, "badtmux")
        os.makedirs(bin_dir)
        write(os.path.join(bin_dir, "tmux"), "#!/bin/sh\necho no server >&2; exit 1\n")
        os.chmod(os.path.join(bin_dir, "tmux"), 0o755)
        old = os.environ["PATH"]
        os.environ["PATH"] = bin_dir + os.pathsep + old
        try:
            with self.assertRaises(B.RemoteError) as cm:
                self.launch("disp(1)", mode="tmux")
        finally:
            os.environ["PATH"] = old
        self.assertIn("no server", str(cm.exception))
        self.assertEqual(self.r.poll()["jobs"], [])

    def test_copying_does_not_hang_on_many_error_messages(self):
        """More errors than a pipe holds (64 KB) must not block the copy for ever."""
        noisy = "head -c 300000 /dev/zero | tr '\\0' e >&2; "
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        write(os.path.join(src, "a.txt"), "hello")
        command = self.r._command
        self.r._command = lambda c: command(noisy + c)
        done = []
        dest = os.path.join(self.tmp, "dl")
        t = threading.Thread(target=lambda: done.append(self.r.download(src, dest)), daemon=True)
        t.start()
        t.join(20)
        self.r._command = command
        self.assertEqual(done, [os.path.join(dest, "src")])
        self.assertEqual(read(os.path.join(dest, "src", "a.txt")), "hello")
        self.assertEqual(self.r.upload(src, self.work), os.path.join(self.work, "src"))
        self.assertEqual(read(os.path.join(self.work, "src", "a.txt")), "hello")

    def test_missing_ssh_program_is_explained(self):
        old, os.environ["PATH"] = os.environ["PATH"], self.tmp
        try:
            with self.assertRaises(B.ConnectionFailed) as cm:
                B.Remote(B.Server(host="node1")).poll()
        finally:
            os.environ["PATH"] = old
        self.assertIn("openssh-client", str(cm.exception))

    def test_job_settings_for_edit_and_run(self):
        jid = self.launch("disp(1)", flags="-nodisplay -singleCompThread", nice=7, env="export A=1",
                          batch=False, max_running=3, on_finish="echo done", log_template="r_{id}.log")
        self.wait(jid, {"finished"})
        o = self.r.job_settings(jid)
        self.assertEqual(o["matlab_bin"], self.matlab)
        self.assertEqual((o["matlab_flags"], o["nice"], o["env_setup"]), ("-nodisplay -singleCompThread", 7,
                                                                           "export A=1"))
        self.assertEqual((o["use_batch"], o["launch_mode"], o["max_running"]), (False, "detached", 3))
        self.assertEqual((o["on_finish"], o["log_file"]), ("echo done", "r_{id}.log"))
        with self.assertRaises(B.RemoteError):
            self.r.job_settings("no-such-job")

    def test_download(self):
        os.makedirs(os.path.join(self.work, "res"))
        write(os.path.join(self.work, "res", "a.txt"), "hello")
        dest = os.path.join(self.tmp, "dl")
        out = self.r.download(os.path.join(self.work, "res"), dest)
        self.assertEqual(read(os.path.join(out, "a.txt")), "hello")

    def test_scan_logs_reads_only_what_is_asked(self):
        a = self.launch("disp(1)")
        b = self.launch("disp(2)", log_template="logs/b_{id}.log")      # own log file (a link)
        self.wait(a, {"finished"})
        self.wait(b, {"finished"})
        full = self.r.read_log(a, 0, 1 << 20)[2]
        res = self.r.scan_logs([(a, 0, 1 << 20), (b, 0, 1 << 20), ("no-such-job", 0, 10),
                                ("../etc", 0, 10), (".hidden", 0, 10)])
        self.assertEqual(set(res), {a, b, "no-such-job"})          # bad ids are never asked for
        self.assertEqual(res[a], (len(full), 0, full))
        self.assertIn(b"fake matlab", res[b][2])
        self.assertEqual(res["no-such-job"], (0, 0, b""))
        self.assertEqual(self.r.scan_logs([(a, 5, 10)])[a], (len(full), 5, full[5:15]))
        self.assertEqual(self.r.scan_logs([(a, len(full) + 50, 10)])[a][1], 0)   # replaced log: from 0
        self.assertEqual(self.r.scan_logs([]), {})


    # ---- Settings -> Notifications (the server sends the message; curl is faked)
    def fake_curl(self, code="200", body="ok"):
        bin_dir = os.path.join(self.tmp, "bin")
        self.calls = os.path.join(self.tmp, "calls")
        os.makedirs(bin_dir, exist_ok=True)
        os.makedirs(self.calls, exist_ok=True)
        write(os.path.join(bin_dir, "curl"), FAKE_CURL)
        os.chmod(os.path.join(bin_dir, "curl"), 0o755)
        env = {"PATH": bin_dir + os.pathsep + os.environ["PATH"], "MRDASH_FAKE_CURL_DIR": self.calls,
               "MRDASH_FAKE_CODE": code, "MRDASH_FAKE_BODY": body}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)

        def restore():
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)

    def call(self, n):
        cfg = read(os.path.join(self.calls, f"call{n}.cfg"))
        args = read(os.path.join(self.calls, f"call{n}.args"))
        return dict(kv for kv in curl_config(cfg) if kv[1] is not None), curl_config(cfg), args

    def ncalls(self):
        return len([f for f in os.listdir(self.calls) if f.endswith(".args")])

    def wait_for(self, cond, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return
            time.sleep(0.2)
        self.fail("condition never met")

    TG = {"service": "telegram", "telegram_token": "123456:SECRET-token_abcdefghijklmnop",
          "telegram_chat": "4242", "log_lines": 3}

    def test_failed_job_sends_telegram_with_log_tail(self):
        self.fake_curl()
        jid = self.launch("fail", label="BFN=2", notify=self.TG)
        self.wait(jid, {"failed"})
        self.wait_for(lambda: "notification:" in self.log(jid))
        opts, all_opts, args = self.call(0)
        self.assertIn("SECRET-token", opts["url"])
        self.assertNotIn("SECRET", args)                       # never on a command line (ps)
        sent = [v for k, v in all_opts if k == "data-urlencode"]
        self.assertIn("chat_id=4242", sent)
        text = next(v for v in sent if v.startswith("text="))
        self.assertIn('❌ MATLAB job "BFN=2" failed on', text)
        self.assertIn("Error: boom", text)                     # the last lines of the log
        self.assertIn("Folder: " + self.work, text)
        self.assertNotIn("[mrdash]", text)
        self.assertIn("[mrdash] notification: sent via Telegram", self.log(jid))
        n = os.path.join(self.tmp, "jobs", ".notify")
        self.assertEqual(os.stat(n).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(os.path.join(n, "conf." + HOSTNAME)).st_mode & 0o777, 0o600)
        self.assertEqual([f for f in os.listdir(n) if f.startswith(".")], [])   # temp files removed
        self.assertNotIn(".notify", [j["id"] for j in self.r.poll()["jobs"]])

    def test_only_the_chosen_events_are_sent(self):
        self.fake_curl()
        jid = self.launch("disp(1)", notify=dict(self.TG, on_finished=False))
        self.wait(jid, {"finished"})
        time.sleep(1)
        self.assertEqual(self.ncalls(), 0)
        self.assertNotIn("notification:", self.log(jid))
        off = self.launch("fail", notify={"service": "none"})
        self.wait(off, {"failed"})
        time.sleep(1)
        self.assertEqual(self.ncalls(), 0)

    def test_running_jobs_use_the_settings_saved_later(self):
        flag = os.path.join(self.tmp, "custom.txt")
        jid = self.launch("sleep2 x", label="late", notify={"service": "none"})
        self.r.sync_notify({"service": "custom", "custom": f'printf "%s|%s" "$MRDASH_STATUS" "$MRDASH_TEXT" > {flag}'})
        self.wait(jid, {"finished"})
        self.wait_for(lambda: os.path.exists(flag))
        self.assertTrue(read(flag).startswith('finished|✅ MATLAB job "late" finished'))

    def test_test_message_and_its_errors(self):
        self.fake_curl()
        self.r.sync_notify(self.TG)
        conf = os.path.join(self.tmp, "jobs", ".notify", "conf." + HOSTNAME)
        saved = read(conf)
        ntfy = {"service": "ntfy", "ntfy_server": "https://ntfy.example.org/", "ntfy_topic": "mrdash-x1",
                "ntfy_token": "tk_SECRET"}
        self.assertEqual(self.r.test_notify(ntfy), "sent via ntfy")
        opts, all_opts, args = self.call(0)
        self.assertEqual(opts["url"], "https://ntfy.example.org/mrdash-x1")
        headers = [v for k, v in all_opts if k == "header"]
        self.assertIn("Authorization: Bearer tk_SECRET", headers)
        self.assertTrue(any(h.startswith("Title: MATLAB Remote Dashboard test") for h in headers))
        self.assertIn("Test message from", opts["data-raw"])
        self.assertNotIn("SECRET", args)
        self.assertEqual(read(conf), saved)                    # a test does not change the saved settings
        os.environ["MRDASH_FAKE_CODE"] = "401"
        os.environ["MRDASH_FAKE_BODY"] = '{"ok":false,"description":"Unauthorized"}'
        with self.assertRaises(B.RemoteError) as cm:
            self.r.test_notify(self.TG)
        self.assertIn("Unauthorized", str(cm.exception))
        self.assertIn("answer 401", str(cm.exception))

    def test_webhook_json_and_email(self):
        import json
        self.fake_curl()
        self.r.test_notify({"service": "webhook", "webhook_url": "https://discord.com/api/webhooks/1/x"})
        opts, _, _ = self.call(0)
        body = json.loads(opts["data-raw"])
        self.assertEqual(body["content"], body["text"])
        self.assertIn("Test message", body["content"])
        jid = self.launch('fail "q"', label='say "hi"\ttab',
                          notify={"service": "webhook", "webhook_url": "https://h/x", "log_lines": 2})
        self.wait(jid, {"failed"})
        self.wait_for(lambda: self.ncalls() == 2)
        body = json.loads(self.call(1)[0]["data-raw"])          # quotes and new lines are valid JSON
        self.assertIn('say "hi"', body["content"])
        self.assertIn("\n", body["content"])
        mail = {"service": "email", "smtp_url": "smtp://mail.example.org:587", "smtp_user": "me@x.org",
                "smtp_pass": "pw SECRET", "mail_to": "a@x.org, Bob <b@y.org>"}
        self.assertEqual(self.r.test_notify(mail), "sent via e-mail")
        opts, all_opts, args = self.call(2)
        self.assertEqual(opts["user"], "me@x.org:pw SECRET")
        self.assertIn(("ssl-reqd", None), all_opts)            # STARTTLS required on port 587
        self.assertEqual([v for k, v in all_opts if k == "mail-rcpt"], ["a@x.org", "b@y.org"])
        self.assertNotIn("SECRET", args)
        with open(os.path.join(self.calls, "call2.mail"), newline="") as f:     # keep \r\n
            m = f.read()
        self.assertIn("To: a@x.org, Bob <b@y.org>\r\n", m)
        self.assertIn("Subject: MATLAB Remote Dashboard test from", m)


    # ---- a home folder shared by several servers (NFS): each lists only its own jobs
    def fake_record(self, jid, host=None):
        """A finished job folder as another server leaves it."""
        d = os.path.join(self.tmp, "jobs", jid)
        os.makedirs(d)
        write(os.path.join(d, "run.sh"), "#!/bin/bash\n")
        write(os.path.join(d, "stmt"), "disp(1)")
        write(os.path.join(d, "pid"), str(os.getpid()))          # a pid that exists here, but not its run.sh
        write(os.path.join(d, "created"), str(int(time.time()) - 100))
        write(os.path.join(d, "exit"), "0")
        if host is not None:
            write(os.path.join(d, "host"), host + "\n")
        write(os.path.join(d, "log"), "[mrdash] queued: 1 job(s) running (limit 1), 0 waiting before this one\nfake matlab\n")
        return d

    def test_shared_home_each_server_lists_only_its_own_jobs(self):
        own = self.launch("disp(1)", label="mine")
        self.wait(own, {"finished"})
        jobs = os.path.join(self.tmp, "jobs")
        self.assertEqual(read(os.path.join(jobs, own, "host")).strip(), HOSTNAME)
        a = self.fake_record("20260101-000000-aaaa", host="otherbox")
        c = self.fake_record("20260101-000002-cccc", host=HOSTNAME)
        x = self.fake_record("20260101-000003-dddd")                         # no host known: still listed
        d = self.r.poll()
        ids = {j["id"] for j in d["jobs"]}
        self.assertEqual(ids, {own, os.path.basename(c), os.path.basename(x)})
        self.assertEqual(d["other_hosts"], {"otherbox": 1})
        # stop and remove refuse another server's job, even when asked by its id
        for call in (lambda: self.r.remove_job(os.path.basename(a)),
                     lambda: self.r.kill_job(os.path.basename(a), "KILL")):
            with self.assertRaises(B.RemoteError) as cm:
                call()
            self.assertIn("runs on otherbox", str(cm.exception))
        self.assertTrue(os.path.isdir(a))
        self.assertEqual(self.r.remove_job(own), "removed")
        self.assertEqual(self.r.remove_job(os.path.basename(c)), "removed")

    def test_shared_home_each_server_has_its_own_notification_settings(self):
        mine = os.path.join(self.tmp, "mine.txt")
        theirs = os.path.join(self.tmp, "theirs.txt")
        n = os.path.join(self.tmp, "jobs", ".notify")
        self.r.sync_notify({"service": "custom", "custom": f'printf "%s" "$MRDASH_LABEL" > {mine}'})
        write(os.path.join(n, "conf.otherbox"),
              B.notify_conf({"service": "custom", "custom": f'printf "%s" "$MRDASH_LABEL" > {theirs}'}))
        jid = self.launch("disp(1)", label="here")
        self.wait(jid, {"finished"})
        self.wait_for(lambda: os.path.exists(mine))
        self.assertEqual(read(mine), "here")
        self.assertFalse(os.path.exists(theirs))
        self.assertTrue(os.path.exists(os.path.join(n, "conf.otherbox")))   # another server's file is kept
        self.r.sync_notify({"service": "none"})
        self.assertTrue(os.path.exists(os.path.join(n, "conf." + HOSTNAME)))


@unittest.skipUnless(shutil.which("bash") and shutil.which("setsid") and shutil.which("md5sum"),
                     "needs bash, setsid and md5sum")
class QueueSweepCode(LocalJobs):
    """Real jobs on this PC: sweep groups, the code check, and queue changes."""

    def setUp(self):
        super().setUp()
        self._poll_env = os.environ.get("MRDASH_QUEUE_POLL")
        os.environ["MRDASH_QUEUE_POLL"] = "0.3"                 # the queue looks every 0.3 s, not 10 s
        self.hold = os.path.join(self.work, "hold")

    def tearDown(self):
        if os.path.exists(self.hold):
            os.remove(self.hold)
        super().tearDown()
        if self._poll_env is None:
            os.environ.pop("MRDASH_QUEUE_POLL", None)
        else:
            os.environ["MRDASH_QUEUE_POLL"] = self._poll_env

    # LocalJobs' own tests run in LocalJobs only
    for _name in [n for n in dir(LocalJobs) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def jobs(self):
        return {j["id"]: j for j in self.r.poll()["jobs"]}

    def started(self):
        p = os.path.join(self.work, "started.txt")
        return read(p).split() if os.path.exists(p) else []

    def test_sweep_group_recorded_and_kept_by_run_again(self):
        a = self.launch("disp(1)", group="g1", group_label="BER", label="BER [x=1]")
        b = self.launch("disp(2)", group="g1", group_label="BER", label="BER [x=2]")
        ja, jb = self.wait(a, {"finished"}), self.wait(b, {"finished"})
        self.assertEqual((ja["group"], ja["glabel"], ja["ver"]), ("g1", "BER", B.APP_VERSION))
        self.assertEqual(jb["group"], "g1")
        c = self.r.relaunch(a, "detached")["ID"]                      # Run again: same sweep
        self.assertEqual(self.wait(c, {"finished"})["group"], "g1")
        groups = B.sweep_groups(self.r.poll()["jobs"])
        self.assertEqual({groups[x] for x in (a, b, c)}, {("g1", "BER")})

    def test_code_checksums_warn_when_a_queued_job_starts(self):
        code = os.path.join(self.tmp, "code")
        os.makedirs(os.path.join(code, "sub"))
        write(os.path.join(code, "main.m"), "disp 1")
        write(os.path.join(code, "helper.m"), "x = 1;")
        write(os.path.join(code, "sub", "deep.m"), "y = 2;")
        write(os.path.join(code, "notes.txt"), "not code")
        write(self.hold, "")
        first = self.launch("waitgo", max_running=1)
        self.wait(first, {"running"})
        warn = self.launch("tag_warn", max_running=1, code_dir=code)
        none = self.launch("tag_none", max_running=1)                 # no code folder: no check
        jobs = self.jobs()
        self.assertEqual({jobs[x]["status"] for x in (warn, none)}, {"queued"})
        d = jobs[warn]["dir"]
        self.assertFalse(os.path.exists(os.path.join(d, "code")))   # no copy of the code
        self.assertEqual(sorted(os.listdir(d)).count("code.list"), 0)
        md5 = read(os.path.join(d, "code.md5"))
        self.assertIn("helper.m", md5)
        self.assertIn("sub/deep.m", md5)                             # 3 levels
        self.assertNotIn("notes.txt", md5)                           # .m / .mlx only
        self.assertNotIn("disp 1", md5)                              # names and checksums, no code
        self.assertEqual(len(md5.splitlines()), 3)
        self.assertFalse(os.path.exists(os.path.join(jobs[none]["dir"], "code.md5")))
        write(os.path.join(code, "helper.m"), "x = 2;  % edited while queued")
        same = self.launch("tag_same", max_running=1, code_dir=code)  # recorded after the edit
        os.remove(self.hold)
        jw = self.wait(warn, {"finished"}, timeout=30)
        self.assertEqual(jw["codechanged"], "helper.m")
        self.assertIn("Warning: the code changed after this job was queued: helper.m", self.log(warn))
        self.assertEqual(self.wait(none, {"finished"}, timeout=30)["codechanged"], "")
        jsame = self.wait(same, {"finished"}, timeout=30)
        self.assertEqual(jsame["codechanged"], "")
        self.assertNotIn("Warning", self.log(same))
        self.assertEqual(self.started(), ["tag_warn", "tag_none", "tag_same"])  # all of them ran
        again = self.r.relaunch(warn, "detached")["ID"]               # Run again: checksums of today's code
        self.assertEqual(self.wait(again, {"finished"}, timeout=30)["codechanged"], "")

    def test_queue_order_pause_resume(self):
        write(self.hold, "")
        first = self.launch("waitgo tag_first", max_running=1)
        self.wait(first, {"running"})
        b, c, d = (self.launch(f"tag_{x}", max_running=1) for x in "bcd")
        jobs = self.jobs()
        queued = sorted((jobs[x] for x in (b, c, d)), key=B.queue_key)
        self.assertEqual([j["id"] for j in queued], [b, c, d])        # oldest first, also within a second
        self.assertTrue(all(j["order"] for j in queued))
        moves = B.queue_reorder([(j["id"], B.queue_key(j)) for j in queued], {d}, "top")
        self.assertEqual(self.r.queue_change([("order", i, k) for i, k in moves])["changed"], len(moves))
        self.assertEqual(self.r.queue_change([("pause", c)])["changed"], 1)
        self.assertEqual(self.jobs()[c]["status"], "paused")
        os.remove(self.hold)
        self.wait(b, {"finished"}, timeout=30)
        self.assertEqual(self.started(), ["tag_first", "tag_d", "tag_b"])     # d moved first; c paused
        time.sleep(1)
        self.assertEqual(self.jobs()[c]["status"], "paused")          # stays until resumed
        self.assertIn("[mrdash] paused", self.log(c))
        self.r.queue_change([("resume", c)])
        self.wait(c, {"finished"}, timeout=30)
        self.assertEqual(self.started()[-1], "tag_c")
        self.assertIn("[mrdash] resumed", self.log(c))

    def test_queue_limit_changed_while_waiting_and_refusals(self):
        write(self.hold, "")
        first = self.launch("waitgo tag_first", max_running=1)
        self.wait(first, {"running"})
        f = self.launch("tag_f", max_running=1)
        time.sleep(1)
        self.assertEqual(self.jobs()[f]["status"], "queued")
        self.assertEqual(self.jobs()[f]["maxrun"], 1)
        self.r.queue_change([("maxrun", f, 2)])                       # room for 2: starts now
        self.wait(f, {"finished"}, timeout=15)
        self.assertEqual(self.jobs()[first]["status"], "running")
        g = self.launch("tag_g", max_running=1)
        h = self.launch("tag_h", max_running=1)
        time.sleep(0.5)
        self.r.queue_change([("maxrun", g, 0)])                       # 0 = no limit: starts now
        self.wait(g, {"finished"}, timeout=15)
        res = self.r.queue_change([("pause", g)])                     # not waiting any more
        self.assertEqual(res["changed"], 0)
        self.assertEqual(res["skipped"][0][0], g)
        for bad in [("maxrun", h, "x"), ("maxrun", h, -1), ("order", "../etc", "k"), ("order", h, "a b"),
                    ("pause", h, 1), ("rm", h)]:
            with self.assertRaises(ValueError, msg=str(bad)):
                self.r.queue_change([bad])
        # the server checks too (a value that did not come through queue_change)
        for ops in (f"maxrun {g} x", f"order {g} a/b", f"remove {g}", "pause ../x"):
            with self.assertRaises(B.RemoteError, msg=ops):
                self.r.run(B._vars(J=self.r.srv.jobs_dir, OPS=ops) + B.QUEUE_SH)
        os.remove(self.hold)
        self.wait(h, {"finished"}, timeout=30)


class ThisPC(unittest.TestCase):
    """The "this PC" server: is a saved server that runs with bash here, without SSH or test mode."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mrdash-pc-")
        self.saved = {k: getattr(B, k) for k in ("_CONFIG_ROOT", "CONFIG_DIR", "CONFIG_FILE")}
        B._CONFIG_ROOT = self.tmp
        B.CONFIG_DIR = os.path.join(self.tmp, B.APP_ID)
        B.CONFIG_FILE = os.path.join(B.CONFIG_DIR, "config.json")

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(B, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_defaults_name_and_options(self):
        s = B.Server.this_pc()
        self.assertTrue(s.local)
        self.assertEqual((s.label, s.host, s.max_running), ("this PC", "", 1))
        self.assertIn("-singleCompThread", s.matlab_flags)
        self.assertEqual(s.files_dir, "~/Documents/MATLAB")
        s.name = ""
        self.assertEqual(s.label, "this PC")                     # no host, still a name
        self.assertFalse(B.Server(host="node1").local)          # servers stay SSH servers

    def test_runs_without_ssh_and_is_not_test_mode(self):
        r = B.Remote(B.Server.this_pc())
        self.assertTrue(r.local)
        self.assertFalse(r.test_mode)
        self.assertEqual(r.describe(), "this computer, no SSH")
        self.assertEqual(r._command("true"), ["bash", "-c", "true"])
        r.ensure_master()                                       # nothing to connect: no error
        ssh = B.Remote(B.Server(host="node1"))
        self.assertFalse(ssh.local)
        self.assertEqual(ssh._command("true")[0], "ssh")
        self.assertNotEqual(B.Server.this_pc(id="a").connection_key(),
                            B.Server(id="a").connection_key())

    def test_never_mounted(self):
        pc = B.Server.this_pc(host="localhost")
        self.assertEqual(B.mount_of(pc, ["sftp://localhost/"]), "")
        self.assertEqual(B.mount_of(B.Server(host="localhost"), ["sftp://localhost/"]), "sftp://localhost/")

    def test_files_folder(self):
        d = os.path.join(self.tmp, "MATLAB")
        os.makedirs(d)
        self.assertEqual(B.Server.this_pc(files_dir=d).files_folder(), d)
        missing = B.Server.this_pc(files_dir=os.path.join(self.tmp, "nope"))
        self.assertEqual(missing.files_folder(), os.path.expanduser("~"))   # falls back to home
        self.assertEqual(B.Server.this_pc(files_dir="").files_folder(), os.path.expanduser("~"))

    def test_saved_and_loaded(self):
        B.Config(servers=[B.Server(host="node1", id="n"),
                          B.Server.this_pc(id="pc", files_dir="~/sim")]).save()
        cfg = B.Config.load()
        pc = cfg.server("pc")
        self.assertEqual((pc.local, pc.files_dir, pc.max_running, pc.label), (True, "~/sim", 1, "this PC"))
        self.assertFalse(cfg.server("n").local)

    @unittest.skipUnless(shutil.which("bash") and shutil.which("setsid"), "needs bash and setsid")
    def test_launch_poll_and_queue_here(self):
        work = os.path.join(self.tmp, "work")
        os.makedirs(work)
        matlab = os.path.join(self.tmp, "matlab")
        write(matlab, FAKE_MATLAB)
        os.chmod(matlab, 0o755)
        r = B.Remote(B.Server.this_pc(jobs_dir=os.path.join(self.tmp, "jobs")))
        try:
            a = r.launch(workdir=work, stmt="sleep2", matlab_bin=matlab, mode="detached",
                         max_running=1)["ID"]
            b = r.launch(workdir=work, stmt="disp(1)", matlab_bin=matlab, mode="detached",
                         max_running=1)["ID"]
            end, seen_queued = time.time() + 20, False
            while time.time() < end:
                jobs = {j["id"]: j for j in r.poll()["jobs"]}
                seen_queued |= jobs.get(b, {}).get("status") == "queued"
                if all(jobs.get(x, {}).get("status") == "finished" for x in (a, b)):
                    break
                time.sleep(0.3)
            self.assertEqual({jobs[a]["status"], jobs[b]["status"]}, {"finished"})
            self.assertTrue(seen_queued)                         # one at a time on this PC
            self.assertEqual(r.poll()["host"], HOSTNAME)
        finally:
            for j in r.poll()["jobs"]:
                if j["alive"]:
                    r.kill_job(j["id"], "KILL")


if __name__ == "__main__":
    unittest.main()
