"""Tests for the window (mrdash.py) - no server, no MATLAB, no screen needed.

    python3 -m unittest discover -s tests -v

Runs Qt "offscreen", in test mode (the server is this PC). Skipped if PySide6 is missing.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

# no windows pop up while testing; screen.json: a small 1024 x 768 screen (Qt's own is 800 x 800,
# too narrow for the main window in a wide font such as DejaVu Sans)
os.environ["QT_QPA_PLATFORM"] = "offscreen:configfile=" + os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "screen.json")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import backend as B  # noqa: E402

try:
    from PySide6.QtCore import QEvent, QSettings, QTimer, Qt
    from PySide6.QtGui import QCloseEvent, QTextCursor
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import (QApplication, QDialog, QGroupBox, QLabel, QLineEdit,
                                   QMessageBox,
                                   QRadioButton, QTextBrowser)
    import mrdash
except ImportError:                       # e.g. tests run with the system Python
    mrdash = None


@unittest.skipIf(mrdash is None, "needs PySide6")
class Windows(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="mrdash-gui-")
        # window sizes etc. go to a temporary folder, not to your real settings
        QSettings.setPath(QSettings.Format.NativeFormat, QSettings.Scope.UserScope, cls.tmp)
        cls.app = QApplication.instance() or QApplication([])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        srv = B.Server(name="this PC", host="localhost", jobs_dir=os.path.join(self.tmp, "jobs"),
                       matlab_found=[{"path": "/opt/MATLAB/R2024b/bin/matlab", "release": "R2024b"}],
                       matlab_bin="/opt/MATLAB/R2024b/bin/matlab")
        self.win = mrdash.MainWindow(B.Config(servers=[srv]), local=True)   # local: nothing is saved
        self.win.show()
        self.srv = srv

    def tearDown(self):
        self.win.close()
        self.win.deleteLater()

    def test_the_name_has_no_version(self):
        self.assertEqual(self.win.windowTitle(), "MATLAB Remote Dashboard")
        self.assertIn(B.APP_VERSION, self.win.diagnostics())         # it is in bug reports

    def on_screen(self, w):
        a = mrdash.screen_of(w).availableGeometry()
        self.assertLessEqual(w.width(), a.width())
        self.assertLessEqual(w.height(), a.height())

    def test_new_job_options_are_remembered_per_server(self):
        dlg = mrdash.LaunchDialog(self.win)
        self.assertIn("R2024b", dlg.opts_summary.text())
        self.assertEqual(dlg.mrel.text(), "R2024b")
        dlg._toggle_opts(True)
        self.on_screen(dlg)
        dlg.rb_cmd.setChecked(True)
        dlg.cmd.setPlainText("disp(42)")
        dlg.nice.setValue(4)
        dlg.tmux.setChecked(False)
        dlg.maxrun.setValue(2)
        self.assertIn("nice -n 4", dlg.preview.toPlainText())
        dlg.accept()
        self.assertEqual((self.srv.nice, self.srv.launch_mode, self.srv.max_running), (4, "detached", 2))
        dlg2 = mrdash.LaunchDialog(self.win)                       # next job starts from these
        self.assertEqual((dlg2.nice.value(), dlg2.tmux.isChecked()), (4, False))
        dlg2._reset_options()
        self.assertEqual((dlg2.nice.value(), dlg2.tmux.isChecked(), dlg2.mbin.currentText()),
                         (19, True, "/opt/MATLAB/R2024b/bin/matlab"))
        dlg2.remember.setChecked(False)
        dlg2.rb_cmd.setChecked(True)
        dlg2.cmd.setPlainText("disp(1)")
        dlg2.accept()
        self.assertEqual(self.srv.nice, 4, "unticked 'Use these as the defaults' must not save")
        for d in (dlg, dlg2):
            d.deleteLater()

    def test_settings_holds_only_the_connection(self):
        dlg = mrdash.SettingsDialog(self.win)
        self.on_screen(dlg)
        for name in ("mbin", "flags", "nice", "mode", "maxrun", "onfinish", "logname"):
            self.assertFalse(hasattr(dlg.editor, name), name)
        self.assertTrue(dlg.unmount.isChecked())
        dlg.reject()
        dlg.deleteLater()

    def wait_text(self, label, marks=("✔", "✖"), timeout=20):
        for _ in range(int(timeout * 10)):
            if any(m in label.text() for m in marks):
                return label.text()
            QTest.qWait(100)
        self.fail(f"no result: {label.text()!r}")

    def test_notifications_tab(self):
        dlg = mrdash.SettingsDialog(self.win)
        self.on_screen(dlg)
        self.assertEqual([dlg.tabs.tabText(i) for i in range(dlg.tabs.count())],
                         ["Servers", "General", "Notifications"])
        general = dlg.tabs.widget(1)
        self.assertEqual([c for c in general.findChildren(mrdash.QCheckBox) if "Desktop" in c.text()], [])
        n = dlg.notifier
        self.assertTrue(n.desktop.isChecked())
        self.assertEqual(n.service.currentData(), "none")
        self.assertFalse(n.b_test.isEnabled())
        self.assertEqual([n.service.itemData(i) for i in range(n.service.count())],
                         [k for k, _ in B.NOTIFY_SERVICES])
        n.service.setCurrentIndex(n.service.findData("telegram"))
        self.assertEqual(n.pages.currentIndex(), n.service.currentIndex())
        self.assertTrue(n.b_test.isEnabled())
        tok = n.fields["telegram_token"]
        self.assertEqual(tok.echoMode(), QLineEdit.EchoMode.Password)     # hidden by default
        n.show_secrets.setChecked(True)
        self.assertEqual(tok.echoMode(), QLineEdit.EchoMode.Normal)
        tok.setText(" 123:abc ")
        self.assertEqual(n.missing_text(), "Chat id")
        # Save with something missing: asked first; "No" stays on the Notifications tab
        orig = QMessageBox.question
        QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.No)
        try:
            dlg.tabs.setCurrentIndex(0)
            dlg.accept()
            self.assertEqual(dlg.result(), 0)
            self.assertIs(dlg.tabs.currentWidget(), dlg.notify_tab)
        finally:
            QMessageBox.question = orig
        n.fields["telegram_chat"].setText("42")
        n.desktop.setChecked(False)
        n.log_lines.setValue(5)
        n.on_stopped.setChecked(False)
        dlg.accept()
        self.assertEqual(dlg.result(), QDialog.DialogCode.Accepted)
        rn = dlg.cfg.remote_notify
        self.assertEqual((rn["service"], rn["telegram_token"], rn["telegram_chat"], rn["log_lines"],
                          rn["on_stopped"]), ("telegram", "123:abc", "42", 5, False))
        self.assertFalse(dlg.cfg.notify)
        dlg.deleteLater()
        # opened again: shows the saved values
        self.win.cfg = dlg.cfg
        again = mrdash.SettingsDialog(self.win)
        self.assertEqual(again.notifier.service.currentData(), "telegram")
        self.assertEqual(again.notifier.fields["telegram_chat"].text(), "42")
        self.assertFalse(again.notifier.desktop.isChecked())
        again.reject()
        again.deleteLater()

    def test_send_a_test_message_and_save_on_the_servers(self):
        flag = os.path.join(self.tmp, "test-msg.txt")
        conf = os.path.join(self.srv.jobs_dir, ".notify",
                            "conf." + subprocess.run(["hostname"], capture_output=True, text=True).stdout.strip())
        dlg = mrdash.SettingsDialog(self.win)
        n = dlg.notifier
        n.service.setCurrentIndex(n.service.findData("ntfy"))
        n.b_test.click()
        self.assertIn("Fill in first: Topic", n.result.text())
        n.service.setCurrentIndex(n.service.findData("custom"))
        n.fields["custom"].setPlainText(f'printf "%s" "$MRDASH_TEXT" > {flag}')
        self.assertEqual(n.test_srv.currentText(), "this PC")
        n.b_test.click()
        self.assertIn("✔", self.wait_text(n.result))
        with open(flag) as f:
            self.assertIn("Test message from", f.read())
        self.assertFalse(os.path.exists(conf))                 # a test saves nothing on the server
        dlg.reject()
        dlg.deleteLater()
        # Save: the servers get the settings
        self.win.cfg.remote_notify = {"service": "custom", "custom": "true"}
        self.win.send_notify_settings()
        for _ in range(100):
            if "saved on" in self.win.statusBar().currentMessage():
                break
            QTest.qWait(100)
        self.assertIn("Notification settings saved on this PC", self.win.statusBar().currentMessage())
        self.assertEqual(os.stat(conf).st_mode & 0o777, 0o600)

    def test_clean_log_keeps_text_around_backspaces(self):
        # MATLAB -batch wraps warnings as "[\bWarning ...]\b"; the text must survive intact
        raw = (b"     0       12     3.8655e-05\n"
               b"[\x08Warning: result unreliable: too few errors!]\x08 \n"
               b"[\x08> In main_DRA (line 768)\nIn run (line 112)]\x08 \n"
               b"progress: 10%\x08\x08\x0820%\x08\x08\x0830%\n")
        self.assertEqual(mrdash.clean_log(raw),
                         "     0       12     3.8655e-05\n"
                         "Warning: result unreliable: too few errors! \n"
                         "> In main_DRA (line 768)\nIn run (line 112) \n"
                         "progress: 30%\n")

    def test_sweep_makes_one_job_per_combination(self):
        dlg = mrdash.LaunchDialog(self.win)
        dlg.rb_cmd.setChecked(True)
        self.assertTrue(dlg.cmd.isEnabled())
        self.assertFalse(dlg.script.isEnabled())
        dlg.cmd.setPlainText("disp(BFN)")
        dlg.sweep.setPlainText("BFN = 1:3\nNRB = [25 50]")
        dlg.label.setText("nLin")
        dlg.logname.setEditText("run.log")
        _, jobs, recent = dlg.params()
        self.assertEqual(len(jobs), 6)
        self.assertEqual(jobs[0]["stmt"], "BFN = 1; NRB = 25; disp(BFN)")
        self.assertEqual(jobs[0]["label"], "nLin [BFN=1, NRB=25]")
        self.assertEqual(jobs[5]["label"], "nLin [BFN=3, NRB=50]")
        self.assertEqual(jobs[0]["log_template"], "run_BFN=1_NRB=25.log")   # one log per job
        self.assertEqual(recent["sweep"], "BFN = 1:3\nNRB = [25 50]")
        self.assertEqual(dlg.ok.text(), "Launch 6 jobs")
        self.assertIn("6 jobs", dlg.sweep_info.text())
        dlg.sweep.setPlainText("BFN = 1:3\nNRB = 50")            # NRB only set: not in the label
        _, jobs, _ = dlg.params()
        self.assertEqual([j["label"] for j in jobs], ["nLin [BFN=1]", "nLin [BFN=2]", "nLin [BFN=3]"])
        self.assertEqual(jobs[0]["log_template"], "run_1.log")
        dlg.sweep.setPlainText("x = 1:3\nx = 4")
        with self.assertRaises(ValueError):
            dlg.params()
        self.assertIn("twice", dlg.sweep_info.text())
        self.assertEqual(dlg.ok.text(), "Launch")
        dlg.sweep.setPlainText("BFN = [1 2 3 4]\nNRB = [25 50]")   # the case asked about: 8 runs
        _, jobs, _ = dlg.params()
        self.assertEqual(len(jobs), 8)
        self.assertEqual(len({j["log_template"] for j in jobs}), 8)    # 8 different logs
        self.assertEqual(jobs[7]["log_template"], "run_BFN=4_NRB=50.log")
        dlg.sweep.setPlainText("")
        _, jobs, _ = dlg.params()
        self.assertEqual((len(jobs), jobs[0]["stmt"], jobs[0]["log_template"]), (1, "disp(BFN)", "run.log"))
        self.assertFalse(dlg.sweep_info.isVisibleTo(dlg))
        dlg.sweep.setPlainText("BFN = 1:300")
        with self.assertRaises(ValueError):                    # far too many jobs
            dlg.params()
        dlg.reject()
        dlg.deleteLater()

    def test_new_job_window_has_the_expected_parts(self):
        dlg = mrdash.LaunchDialog(self.win)
        self.assertIsInstance(dlg.rb_script, QRadioButton)
        self.assertIsInstance(dlg.rb_cmd, QRadioButton)
        titles = [g.title() for g in dlg.findChildren(QGroupBox)]
        self.assertIn("What to run", titles)
        self.assertIn("Where", titles)
        self.assertIn("This will run on the server", titles)
        self.assertTrue(dlg.preview.isVisibleTo(dlg))                 # the command is always shown
        dlg.reject()
        dlg.deleteLater()

    def test_log_folder_and_file_name(self):
        dlg = mrdash.LaunchDialog(self.win)
        dlg.rb_cmd.setChecked(True)
        dlg.cmd.setPlainText("disp(1)")
        dlg.workdir.setText("/w")
        cases = [("", "", ""), ("", "run.log", "run.log"), ("logs", "run.log", "logs/run.log"),
                 ("logs/", "run.log", "logs/run.log"), ("/data/x", "{script}.log", "/data/x/{script}.log"),
                 ("~", "r.log", "~/r.log"), ("/", "r.log", "/r.log"), ("logs", "", "logs/")]
        for folder, name, joined in cases:
            dlg.logdir.setText(folder)
            dlg.logname.setEditText(name)
            self.assertEqual(dlg._log_file(), joined, (folder, name))
        with self.assertRaises(ValueError):                    # a folder without a file name
            dlg.params()
        self.assertIn("log file", dlg.preview.toPlainText())
        for template, folder, name in (("logs/run.log", "logs", "run.log"), ("run.log", "", "run.log"),
                                       ("/r.log", "/", "r.log"), ("~/a/b/{id}.log", "~/a/b", "{id}.log"),
                                       ("", "", "")):
            dlg._set_log_file(template)
            self.assertEqual((dlg.logdir.text(), dlg.logname.currentText()), (folder, name), template)
            self.assertEqual(dlg._log_file(), template)                # round trip
        dlg._set_log_file("logs/run.log")
        self.assertIn("/w/logs/run.log", dlg.preview.toPlainText())
        dlg.sweep.setPlainText("BFN = [1 2]")
        _, jobs, recent = dlg.params()
        self.assertEqual([j["log_template"] for j in jobs], ["logs/run_1.log", "logs/run_2.log"])
        self.assertEqual(recent["log"], "logs/run.log")
        dlg.accept()
        self.assertEqual(self.srv.log_file, "logs/run.log")               # remembered for the server
        dlg2 = mrdash.LaunchDialog(self.win)
        self.assertEqual((dlg2.logdir.text(), dlg2.logname.currentText()), ("logs", "run.log"))
        self.assertNotIn("/", "".join(mrdash.LOG_SUGGESTIONS))              # the list has names only
        for d in (dlg, dlg2):
            d.deleteLater()

    def test_edit_and_run_restores_values_and_label(self):
        job = {"stmt": "addpath(genpath(pwd)); BFN = 2; NRB = 50; disp(1)", "workdir": "/w",
               "label": "nLin [BFN=2, NRB=50]", "log_file": "logs/{script}_{sweep}.log"}
        dlg = mrdash.LaunchDialog(self.win, preset=job)
        self.assertTrue(dlg.rb_cmd.isChecked())
        self.assertTrue(dlg.add_path.isChecked())
        self.assertEqual(dlg.cmd.toPlainText(), "disp(1)")
        self.assertEqual(dlg.sweep.toPlainText(), "BFN = 2\nNRB = 50")
        self.assertEqual(dlg.label.text(), "nLin")
        self.assertEqual((dlg.logdir.text(), dlg.logname.currentText()), ("logs", "{script}_{sweep}.log"))
        _, jobs, _ = dlg.params()
        self.assertEqual(jobs[0]["stmt"], job["stmt"])                  # runs exactly as before
        self.assertEqual(jobs[0]["label"], "nLin")
        dlg.reject()
        dlg.deleteLater()
        plain = mrdash.LaunchDialog(self.win, preset={"stmt": "x = [1 2]; disp(x)", "workdir": "/w",
                                                   "label": "keep [this]"})
        self.assertEqual(plain.label.text(), "keep [this]")             # no '=': not a sweep suffix
        plain.reject()
        plain.deleteLater()

    def test_log_view_colours_and_jumps(self):
        w = self.win
        text = ("line 1\n[\bWarning: too few errors!]\b \n[\b> In main (line 9)]\b \nline 4\n"
                "{\bError using f\n}\b \nline 7\n")
        w._append_log(B.split_log(text)[0])
        doc = w.log.document()
        states = [doc.findBlockByNumber(i).userState() for i in range(7)]
        self.assertEqual(states, [-1, 1, 1, -1, 2, -1, -1])
        self.assertEqual(w.log.toPlainText().splitlines()[1], "Warning: too few errors! ")
        w.log.moveCursor(QTextCursor.MoveOperation.Start)
        w._jump_issue(1)
        self.assertEqual(w.log.textCursor().blockNumber(), 1)
        self.assertFalse(w.chk_follow.isChecked())               # stays there
        w._jump_issue(2)
        self.assertEqual(w.log.textCursor().blockNumber(), 4)
        w.log_find.setText("line 7")
        w._find_in_log()
        self.assertEqual(w.log.textCursor().selectedText(), "line 7")

    def test_issues_cells(self):
        w = self.win
        self.assertEqual(len(mrdash.JOB_COL_WIDTHS), len(mrdash.JOB_COLS) - 1)
        self.assertEqual(w.jobs.columnCount(), len(mrdash.JOB_COLS))
        sc = mrdash.JobScan()
        sc.scanner.feed(b"  0  1  2e-3\n[\bWarning: x]\b \n[\bWarning: y]\b \n")
        w.scans["s|j"] = sc
        info = w._scan_info("s|j")
        self.assertEqual((info["issues"], info["warnings"], info["errors"]), ("⚠ 2", 2, 0))
        self.assertEqual(info["icolor"], mrdash.WARN_COLOR)
        sc.scanner.feed(b"{\bError using f\n}\b \n")
        info = w._scan_info("s|j")
        self.assertEqual((info["issues"], info["icolor"]), ("⚠ 2  ✖ 1", mrdash.ERROR_COLOR))
        sc.partial = True
        self.assertTrue(w._scan_info("s|j")["issues"].endswith("+"))
        self.assertEqual(w._scan_info("other")["issues"], "")

    def test_dialogs_move_freely_but_block_the_main_window(self):
        w = self.win
        dlg = mrdash.LaunchDialog(w)
        seen = {}

        def inside():
            seen["modal"] = dlg.isModal()
            seen["guarded"] = len(mrdash._free_dialogs)
            w.log_find.clear()
            QTest.keyClicks(w.log_find, "abc")                      # main window: ignored
            seen["main_typed"] = w.log_find.text()
            QTest.keyClicks(dlg.label, "xyz")                       # the dialog itself: works
            seen["dlg_typed"] = dlg.label.text()
            ev = QCloseEvent()
            QApplication.sendEvent(w, ev)                           # [x] on the main window
            seen["main_closed"] = ev.isAccepted() or not w.isVisible()
            QTest.mouseClick(w.b_stop, Qt.MouseButton.LeftButton)   # a click on the main window
            # a real message box (parent: main window) must still be usable meanwhile
            box = QMessageBox(QMessageBox.Icon.Information, "t", "m", QMessageBox.StandardButton.Ok, w)
            QTimer.singleShot(0, lambda: (QTest.keyClick(box, Qt.Key.Key_Return)))
            seen["box"] = box.exec()
            # a dialog opened from the dialog (like Browse server…) works, and its parent waits
            child = QDialog(dlg)
            edit = QLineEdit(child)

            def in_child():
                QTest.keyClicks(edit, "ok")
                QTest.keyClicks(dlg.label, "NO")                    # the parent dialog: ignored
                seen["child"] = (edit.text(), dlg.label.text(), len(mrdash._free_dialogs))
                child.accept()
            QTimer.singleShot(0, in_child)
            seen["child_result"] = mrdash.exec_free(child)
            dlg.reject()

        QTimer.singleShot(0, inside)
        res = mrdash.exec_free(dlg)
        self.assertEqual(res, QDialog.DialogCode.Rejected)
        self.assertFalse(seen["modal"])                            # not glued by the window manager
        self.assertEqual(seen["guarded"], 1)
        self.assertEqual(seen["main_typed"], "")
        self.assertEqual(seen["dlg_typed"], "xyz")
        self.assertFalse(seen["main_closed"])
        self.assertEqual(seen["box"], QMessageBox.StandardButton.Ok)
        self.assertEqual(seen["child"], ("ok", "xyz", 2))
        self.assertEqual(seen["child_result"], QDialog.DialogCode.Accepted)
        self.assertEqual(mrdash._free_dialogs, [])                     # guards removed afterwards
        QTest.keyClicks(w.log_find, "abc")
        self.assertEqual(w.log_find.text(), "abc")                  # main window works again
        dlg.deleteLater()

    def test_help_window_is_free_and_up_to_date(self):
        w = self.win
        w.show_help()
        box = w._help_box
        self.assertIsNotNone(box)
        self.assertTrue(box.isVisible())
        self.assertFalse(box.isModal())                         # not glued to the main window
        text = box.findChild(QTextBrowser).toPlainText()
        self.on_screen(box)                                     # fits; long text scrolls
        logo = box.findChild(QLabel, "help_icon")                # the app icon is shown
        self.assertIsNotNone(logo)
        self.assertFalse(logo.pixmap().isNull())
        for words in ("every combination", "{script}_{sweep}.log", "Max jobs at once", "Issues",
                      "Ctrl+, settings", self.srv.label):
            self.assertIn(words, text)
        self.assertNotIn("{servers}", text)
        w.show_help()                                           # F1 again: the same window
        self.assertIs(w._help_box, box)
        w.log_find.clear()
        QTest.keyClicks(w.log_find, "abc")                      # the main window keeps working
        self.assertEqual(w.log_find.text(), "abc")
        QTest.keyClick(box, Qt.Key.Key_Escape)                  # Esc closes it
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertIsNone(w._help_box)
        w.show_help()                                           # opens again after closing
        self.assertTrue(w._help_box.isVisible())
        w._help_box.close()

    def test_same_raised_panel_style_everywhere(self):
        w = self.win
        dlg = mrdash.LaunchDialog(w)
        self.assertIsInstance(dlg.panel, mrdash.Surface)                 # New job: on the panel
        self.assertIs(dlg.scroll.parentWidget(), dlg.panel)
        self.assertFalse(dlg.scroll.widget().autoFillBackground())    # the panel shows through
        self.assertIsInstance(w.log.parentWidget(), mrdash.Surface)       # main window: log panel
        self.assertIsInstance(w.banner.parentWidget(), mrdash.Surface)    # and the server rows
        w.show_help()
        self.assertIsNotNone(w._help_box.findChild(mrdash.Surface))       # Help
        w._help_box.close()
        fm = dlg.sweep.fontMetrics()                                   # 3 full lines, any font
        self.assertGreaterEqual(dlg.sweep.height(), 3 * fm.lineSpacing())
        self.assertGreaterEqual(dlg.cmd.height(), 2 * fm.lineSpacing())
        dlg.show()
        img = dlg.panel.grab()                                         # paints without errors
        self.assertFalse(img.isNull())
        dlg.reject()
        dlg.deleteLater()

    def test_apply_saves_the_window_for_next_time(self):
        w = self.win
        d = mrdash.LaunchDialog(w)
        d.script.setEditText("/w/DRA/launch_sim.m")
        d.sweep.setPlainText("BFN = [1 2 3 4]\nsimOpt = [1 2 3]")
        d.label.setText("nLin I1")
        d._set_log_file("~/Proj/.mrdash_jobs/{script}_{date}.log")
        d.maxrun.setValue(3)
        d.flags.setText("-nodisplay -nosplash")
        self.assertTrue(d.b_apply.isEnabled())
        d.b_apply.click()
        self.assertFalse(d.b_apply.isEnabled())                  # nothing left to save
        self.assertTrue(d.isVisible() or not d.result())         # Apply does not close or launch
        self.assertIsNone(d.result_params)
        self.assertEqual(w.cfg.launch_form["sweep"], "BFN = [1 2 3 4]\nsimOpt = [1 2 3]")
        self.assertEqual((self.srv.max_running, self.srv.matlab_flags), (3, "-nodisplay -nosplash"))
        d.label.setText("changed, then Cancel")
        self.assertTrue(d.b_apply.isEnabled())
        d.b_cancel.click()                                       # Cancel: the change is not kept
        d.deleteLater()
        d2 = mrdash.LaunchDialog(w)                                 # reopen: what was applied
        self.assertTrue(d2.rb_script.isChecked())
        self.assertEqual(d2.script.currentText(), "/w/DRA/launch_sim.m")
        self.assertEqual(d2.workdir.text(), "/w/DRA")              # the script's own folder
        self.assertEqual(d2.sweep.toPlainText(), "BFN = [1 2 3 4]\nsimOpt = [1 2 3]")
        self.assertEqual(d2.label.text(), "nLin I1")
        self.assertEqual((d2.logdir.text(), d2.logname.currentText()), ("~/Proj/.mrdash_jobs", "{script}_{date}.log"))
        self.assertEqual((d2.maxrun.value(), d2.flags.text()), (3, "-nodisplay -nosplash"))
        self.assertEqual(d2.ok.text(), "Launch 12 jobs")
        self.assertFalse(d2.b_apply.isEnabled())                 # same as saved
        d2.rb_cmd.setChecked(True)
        d2.cmd.setPlainText("disp(1)")
        d2.b_apply.click()
        d2.reject()
        d2.deleteLater()
        d3 = mrdash.LaunchDialog(w)
        self.assertTrue(d3.rb_cmd.isChecked())
        self.assertEqual(d3.cmd.toPlainText(), "disp(1)")
        d3.reject()
        d3.deleteLater()

    def test_reset_to_defaults_and_launch(self):
        w = self.win
        d = mrdash.LaunchDialog(w)
        d.rb_cmd.setChecked(True)
        d.cmd.setPlainText("disp(2)")
        d.sweep.setPlainText("x = 1:2")
        d.label.setText("keep")
        d.nice.setValue(3)
        d._set_log_file("logs/a.log")
        d.add_path.setChecked(True)
        d.b_apply.click()
        d.b_defaults.click()                                     # Reset to defaults
        self.assertTrue(d.rb_script.isChecked())
        self.assertEqual((d.script.currentText(), d.cmd.toPlainText(), d.sweep.toPlainText(),
                          d.label.text(), d.logdir.text(), d.logname.currentText()), ("", "", "", "", "", ""))
        self.assertEqual((d.nice.value(), d.maxrun.value(), d.tmux.isChecked(), d.batch.isChecked()),
                         (19, 0, True, True))
        self.assertEqual(d.mbin.currentText(), "/opt/MATLAB/R2024b/bin/matlab")     # the detected one
        self.assertFalse(d.add_path.isChecked())
        self.assertEqual(w.cfg.launch_form["label"], "keep")     # Reset alone saves nothing
        self.assertTrue(d.b_apply.isEnabled())
        d.reject()
        d.deleteLater()
        d2 = mrdash.LaunchDialog(w)
        self.assertEqual((d2.cmd.toPlainText(), d2.nice.value()), ("disp(2)", 3))   # still the applied one
        d2.label.setText("launched")
        d2.accept()                                              # Launch, "Use these…" ticked: saved
        self.assertIsNotNone(d2.result_params)
        self.assertEqual(w.cfg.launch_form["label"], "launched")
        d2.deleteLater()
        d3 = mrdash.LaunchDialog(w)
        d3.label.setText("one-off")
        d3.remember.setChecked(False)
        d3.accept()                                              # unticked: a one-off launch
        self.assertEqual(w.cfg.launch_form["label"], "launched")
        d3.deleteLater()

    def test_saved_window_edge_cases(self):
        w = self.win
        b = mrdash.LaunchDialog(w)
        b.show()
        QApplication.processEvents()
        xs = [b.b_defaults.x(), b.b_apply.x(), b.b_cancel.x(), b.ok.x()]
        self.assertEqual(xs, sorted(set(xs)))                    # Reset | … Apply Cancel Launch
        self.assertGreater(b.b_apply.x() - (b.b_defaults.x() + b.b_defaults.width()), 100)  # gap between
        self.assertLess(b.bb.width() - (b.ok.x() + b.ok.width()), 5)                         # Launch at the right
        b.reject()
        b.deleteLater()
        w.cfg.launch_form = {"server": "gone", "kind": 5, "script": None, "command": ["x"],
                             "sweep": 3, "same_dir": "yes", "workdir": None, "label": None}
        self.srv.launch_form = {k: v for k, v in w.cfg.launch_form.items() if k != "server"}
        d = mrdash.LaunchDialog(w)                                  # broken data: no crash
        self.assertEqual(d.server.currentData(), self.srv.id)    # unknown server: the current one
        self.assertTrue(d.rb_script.isChecked())
        d.reject()
        d.deleteLater()
        self.srv.launch_form = {"kind": "command", "command": "saved()", "label": "saved"}
        job = {"stmt": "disp(9)", "workdir": "/w", "label": "from the job"}
        e = mrdash.LaunchDialog(w, preset=job)                      # Edit & run: the job wins
        self.assertEqual((e.cmd.toPlainText(), e.label.text()), ("disp(9)", "from the job"))
        self.assertTrue(e.b_apply.isEnabled())
        e.reject()
        e.deleteLater()
        self.assertTrue(e.ok.isDefault())                         # Enter = Launch
        self.assertEqual([b for b in e.findChildren(mrdash.QPushButton) if b.autoDefault()], [e.ok])

    def test_start_size_fits_the_screen(self):
        w = self.win
        a = mrdash.screen_of(w).availableGeometry()
        self.assertEqual((a.width(), a.height()), (1024, 768))   # screen.json is used
        st = QSettings(mrdash.B.APP_ID, "window")
        st.clear()
        w._restore_layout()                                     # first start
        cw, ch = mrdash.comfortable_size(a)
        m = w.minimumSizeHint()                                 # Qt never goes below the minimum
        self.assertEqual((w.width(), w.height()), (max(cw, m.width()), max(ch, m.height())))
        self.assertLessEqual(w.width(), a.width())
        big = mrdash.MainWindow(mrdash.B.Config(servers=[]), local=True)
        big.resize(a.width() + 400, a.height() + 300)               # saved on a bigger monitor
        st.setValue("geometry", big.saveGeometry())
        st.setValue("jobs_header", b"\x00\x01garbage")              # columns of another version
        big.deleteLater()
        w._restore_layout()
        self.assertLessEqual(w.width(), a.width())
        self.assertLessEqual(w.height(), a.height())
        self.assertEqual(w.jobs.columnCount(), len(mrdash.JOB_COLS))
        w.setMinimumSize(200, 150)                                  # the test screen is tiny
        keep = (int(a.width() * 0.7), int(a.height() * 0.7))
        w.resize(*keep)                                             # a size that fits is kept
        w._save_layout()
        self.assertEqual(st.value("jobs_columns"), "|".join(mrdash.JOB_COLS))
        w.resize(300, 200)
        w._restore_layout()
        self.assertEqual((w.width(), w.height()), keep)
        w.resize(a.width() + 500, a.height() + 500)
        w._fit_current_screen()                                     # landed on a smaller screen
        self.assertLessEqual(w.width(), a.width())
        st.clear()

    def test_shortcuts_window(self):
        w = self.win
        acts = w.tb.actions()
        names = [a.text() for a in acts if a.text()]
        i = names.index("Settings")
        self.assertEqual(names[i:i + 3], ["Settings", "Shortcuts", "Help"])   # between Settings and Help
        self.assertEqual(w.a_new.shortcut().toString(), "Ctrl+N")            # the defaults
        self.assertEqual(w.a_help.shortcut().toString(), "F1")
        self.assertEqual(w.a_find.shortcut().toString(), "Ctrl+F")
        self.assertTrue(w.key_actions["stop"].shortcut().isEmpty())
        self.assertIn("(Ctrl+N)", w.a_new.toolTip())
        d = mrdash.ShortcutsDialog(w)
        self.on_screen(d)
        t = d.table
        self.assertEqual([t.horizontalHeaderItem(c).text() for c in range(3)], ["Key", "Where", "Action"])
        texts = [t.item(r, 0).text() for r in range(t.rowCount()) if t.item(r, 0)]
        for words in ("Main window - you can change these", "In windows", "Mouse", "Enter", "Esc",
                      "Tab", "Double-click a job"):
            self.assertIn(words, texts)
        self.assertEqual(len(d.edits), len(mrdash.SHORTCUT_ROWS))
        self.assertTrue(d.b_save.isEnabled())
        d.edits["stop"].setKeySequence(mrdash.QKeySequence("Ctrl+N"))           # used twice
        self.assertFalse(d.b_save.isEnabled())
        self.assertIn("also used", d.msg.text())
        d.edits["stop"].setKeySequence(mrdash.QKeySequence("Return"))           # reserved
        self.assertFalse(d.b_save.isEnabled())
        d.edits["stop"].setKeySequence(mrdash.QKeySequence("S"))                # would block typing
        self.assertIn("typing", d.msg.text())
        d.edits["stop"].setKeySequence(mrdash.QKeySequence("Ctrl+Shift+S"))
        d.edits["new_job"].clear()
        self.assertTrue(d.b_save.isEnabled())
        d.accept()
        values = d.values()
        d.deleteLater()
        w.cfg.shortcuts = values                                             # what open_shortcuts does
        w.apply_shortcuts()
        self.assertEqual(w.key_actions["stop"].shortcut().toString(), "Ctrl+Shift+S")
        self.assertIn("(Ctrl+Shift+S)", w.b_stop.toolTip())
        self.assertTrue(w.a_new.shortcut().isEmpty())
        self.assertNotIn("(Ctrl+N)", w.a_new.toolTip())
        w.key_actions["stop"].trigger()                                      # no job: nothing happens
        d2 = mrdash.ShortcutsDialog(w)                                          # shows what was saved
        self.assertEqual(d2.values()["stop"], "Ctrl+Shift+S")
        d2.reset_defaults()
        self.assertEqual(d2.values(), B.SHORTCUT_DEFAULTS)
        d2.reject()
        d2.deleteLater()
        self.assertEqual(B.shortcut_keys({"stop": 5, "help": ""})["help"], "")    # "" = no key
        self.assertEqual(B.shortcut_keys(None)["new_job"], "Ctrl+N")

    # ---- sweeps as one row, the queue menu, the code check
    def fake_job(self, jid, status, label="", stmt="disp(1)", **kw):
        alive = status in ("running", "queued", "paused")
        j = dict(id=jid, dir=f"/j/{jid}", pid=100 if alive else None, alive=alive, sid=None,
                 created=1000.0, start=None if status in ("queued", "paused") else 1000.0,
                 end=None if alive else 1100.0, exit=None if alive else {"finished": 0}.get(status, 1),
                 killed=False, mode="detached", queued=status in ("queued", "paused"), logsize=0, label=label,
                 workdir="/w", stmt=stmt, nice="19", logpath="", paused=status == "paused",
                 order="", group="", glabel="", codechanged="", maxrun=1, ver=B.APP_VERSION)
        j.update(kw)
        j["status"] = B.job_status(j, 2000.0)
        assert j["status"] == status, (j["status"], status)
        return j

    def show_jobs(self, jobs):
        w = self.win
        w.timer.stop()
        w._poll = lambda *a, **k: None          # keep these jobs: no real refresh after an action
        st = w.states[self.srv.id]
        st.data = {"jobs": jobs, "procs": [], "gpus": [], "sess": {}, "pticks": {}, "other_hosts": {},
                   "now": 2000.0, "home": "/home/me", "host": "pc", "ncpu": 8, "clk": 100, "page": 4096,
                   "load": (0, 0, 0), "mem": (0, 0), "cpu": None, "disk": None}
        st.online = True
        w._rebuild_tables()
        return st

    def rows(self):
        t = self.win.jobs
        return [(t.item(r, 0).data(mrdash.Qt.ItemDataRole.UserRole), t.item(r, 0).text(), t.item(r, 2).text())
                for r in range(t.rowCount())]

    def select_key(self, k):
        t = self.win.jobs
        r = next(r for r in range(t.rowCount()) if t.item(r, 0).data(mrdash.Qt.ItemDataRole.UserRole) == k)
        t.clearSelection()
        t.selectRow(r)
        t.setCurrentCell(r, 0)
        QApplication.processEvents()

    def wait_for(self, cond, timeout=5):
        for _ in range(int(timeout * 20)):
            if cond():
                return
            QTest.qWait(50)
        self.fail("timed out")

    def test_sweep_is_one_row_and_opens(self):
        from unittest import mock
        w, sid = self.win, self.srv.id
        g = dict(group="g1", glabel="BER")
        g2 = dict(group="g2", glabel="Psat")
        psat = "run('/w/psat.m');"
        st = self.show_jobs([
            self.fake_job("j1", "running", "BER [x=1]", "x = 1; run('/w/a.m');", created=1001.0, **g),
            self.fake_job("j2", "queued", "BER [x=2]", "x = 2; run('/w/a.m');", created=1002.0, **g),
            self.fake_job("j3", "failed", "BER [x=3]", "x = 3; run('/w/a.m');", created=1003.0, **g),
            self.fake_job("j4", "finished", "single"),
            self.fake_job("o1", "finished", "Psat [BFN=1]", f"BFN = 1; {psat}", **g2),
            self.fake_job("o2", "finished", "Psat [BFN=2]", f"BFN = 2; {psat}", created=1010.0, **g2)])
        rows = self.rows()
        self.assertEqual(len(rows), 3)                                  # 2 sweeps + 1 single job
        grp = f"grp|{sid}|g1"
        head = next(r for r in rows if r[0] == grp)
        for part in ("▶ 1", "⏸ 1", "✖ 1", "✔ 0/3"):
            self.assertIn(part, head[1])
        self.assertEqual(head[2], "▸ BER  ·  3 jobs")
        self.assertTrue(any(r[2] == "▸ Psat  ·  2 jobs" for r in rows))
        self.select_key(grp)
        self.assertEqual(sorted(w.selected_job_keys()), [f"{sid}|j1", f"{sid}|j2", f"{sid}|j3"])
        self.assertEqual(w.current_group(), grp)
        self.assertEqual(w.current_job_key(), f"{sid}|j1")             # the running one's log
        self.assertIn("one job of the sweep", w.lbl_log.text())
        self.assertTrue(w.b_stop.isEnabled())
        self.assertTrue(w.b_again.isEnabled())
        self.assertIn("this sweep", w.b_again.toolTip())
        self.assertFalse(w.b_remove.isEnabled())                       # some are still active
        r = next(i for i, x in enumerate(self.rows()) if x[0] == grp)
        w._cell_clicked(r, 2)                                           # click the name: open
        names = [x[2] for x in self.rows()]
        self.assertIn("▾ BER  ·  3 jobs", names)
        self.assertIn("      ↳ x=1", names)
        self.assertEqual(len(names), 6)
        self.assertEqual(w.current_group(), grp)                       # still on the sweep row
        calls = []
        st.remote.relaunch = lambda jid, mode, overwrite=False, notify=None: calls.append(jid) or {"ID": "n"}
        with mock.patch.object(mrdash.QMessageBox, "question", return_value=mrdash.QMessageBox.StandardButton.Yes):
            w.run_again()                                              # only the failed one
        self.wait_for(lambda: calls)
        self.assertEqual(calls, ["j3"])
        presets = []
        st.remote.job_settings = lambda jid: {}
        w.new_job = lambda preset=None, sid=None: presets.append(preset)
        w.edit_and_run()                                               # the whole sweep
        self.wait_for(lambda: presets)
        self.assertEqual((presets[0]["sweep_text"], presets[0]["group_label"]), ("x = [1 2 3]", "BER"))
        d = mrdash.LaunchDialog(w, preset=presets[0], sid=sid)
        self.assertEqual((d.sweep.toPlainText(), d.label.text(), d.ok.text()), ("x = [1 2 3]", "BER", "Launch 3 jobs"))
        d.reject()
        d.deleteLater()
        w._cell_clicked(next(i for i, x in enumerate(self.rows()) if x[0] == grp), 2)   # close again
        self.assertEqual(len(self.rows()), 3)
        self.select_key(f"{sid}|j4")
        self.assertIsNone(w.current_group())
        self.assertEqual(w.selected_job_keys(), [f"{sid}|j4"])

    def test_sweep_jobs_already_started_again_are_left_alone(self):
        w, sid = self.win, self.srv.id
        g = dict(group="g1", glabel="BER")
        self.show_jobs([self.fake_job("20260101-1", "failed", "BER [x=1]", "x = 1; f", **g),
                        self.fake_job("20260101-2", "failed", "BER [x=2]", "x = 2; f", **g),
                        self.fake_job("20260102-1", "finished", "BER [x=1]", "x = 1; f", **g)])
        self.assertEqual([j["id"] for _, j in w._to_run_again(f"grp|{sid}|g1")], ["20260101-2"])
        self.show_jobs([self.fake_job("a1", "finished", "BER [x=1]", "x = 1; f", **g),
                        self.fake_job("a2", "finished", "BER [x=2]", "x = 2; f", **g)])
        self.select_key(f"grp|{sid}|g1")
        self.assertFalse(w.b_again.isEnabled())                 # nothing failed ...
        enabled = {}

        def look():
            m = next(x for x in QApplication.topLevelWidgets() if isinstance(x, mrdash.QMenu) and x.isVisible())
            enabled.update({a.text(): a.isEnabled() for a in m.actions()})
            m.close()
        QTimer.singleShot(200, look)
        w._jobs_menu(w.jobs.rect().center())
        self.assertFalse(enabled["Run the failed ones again"])
        for name in ("Watch in terminal", "Open the job's folder", "Download…"):
            self.assertTrue(enabled[name], name)                # ... but these still work

    def test_a_sweep_that_cannot_start_asks_once(self):
        from unittest import mock
        w = self.win
        st = self.show_jobs([])
        SB = QMessageBox.StandardButton
        calls, asked = [], []

        def launch(**kw):
            calls.append((kw["stmt"], kw["overwrite"]))
            raise self.problem
        st.remote.launch = launch
        jobs = [dict(stmt=f"x{i}") for i in range(5)]

        def ask(answer):
            return mock.patch.object(QMessageBox, "question", side_effect=lambda *a: asked.append(a[2]) or answer)
        self.problem = B.RemoteError("MATLAB not found")
        with ask(SB.No):
            w._launch_queue(st, jobs, first=True)
            self.wait_for(lambda: asked)
            QTest.qWait(300)
        self.assertEqual((len(calls), len(asked)), (1, 1))      # the other 4 are not tried
        calls.clear()
        asked.clear()
        self.problem = B.LogExists("/w/run.log")

        def launch2(**kw):
            calls.append((kw["stmt"], kw["overwrite"]))
            if not kw["overwrite"]:
                raise self.problem
            return {"ID": "n"}
        st.remote.launch = launch2
        with ask(SB.YesToAll):
            w._launch_queue(st, jobs, first=True)
            self.wait_for(lambda: len(calls) == 6)
            QTest.qWait(300)
        self.assertEqual(len(asked), 1)                         # Yes to All: asked once
        self.assertEqual([c for c in calls if c[1]], [(f"x{i}", True) for i in range(5)])

    def test_edit_and_run_keeps_the_whole_command(self):
        stmt = "a = 1; run('/w/x.m'); save_results()"
        d = mrdash.LaunchDialog(self.win, preset={"stmt": stmt, "workdir": "/w", "label": ""})
        self.assertTrue(d.rb_cmd.isChecked())
        self.assertEqual(d.params()[1][0]["stmt"], stmt)
        d.cmd.setPlainText("% only a comment")
        d.sweep.clear()
        with self.assertRaises(ValueError):
            d.params()
        d.reject()
        d.deleteLater()

    def test_queue_places_and_menu(self):
        from unittest import mock
        w, sid = self.win, self.srv.id
        st = self.show_jobs([
            self.fake_job("a", "running"),
            self.fake_job("b", "queued", order="20261203-100000.2"),
            self.fake_job("c", "queued", order="20261203-100000.1"),
            self.fake_job("e", "paused", order="20261203-100000.3"),
            self.fake_job("f", "queued", order="20261203-100000.4")])
        text = {k.split("|")[1]: s_ for k, s_, _ in self.rows()}
        self.assertEqual((text["c"], text["b"], text["f"]),            # c's key is the smallest
                         ("⏸  queued  #1", "⏸  queued  #2", "⏸  queued  #3"))
        self.assertEqual(text["e"], "⏸  paused")
        sent = []
        st.remote.queue_change = lambda changes: sent.append(list(changes)) or {"changed": len(changes), "skipped": []}
        self.select_key(f"{sid}|b")
        self.assertTrue(w.b_queue.isEnabled())
        w.queue_move("top")                                            # b before c (e paused keeps its place)
        self.wait_for(lambda: sent)
        self.assertEqual(sent.pop(), [("order", "b", "20261203-100000.1"), ("order", "c", "20261203-100000.2")])
        w.queue_pause(True)
        self.wait_for(lambda: sent)
        self.assertEqual(sent.pop(), [("pause", "b")])
        with mock.patch.object(mrdash.QInputDialog, "getInt", return_value=(2, True)):
            w.queue_limit()
        self.wait_for(lambda: sent)
        self.assertEqual(sent.pop(), [("maxrun", "b", 2)])
        self.select_key(f"{sid}|e")
        w.queue_pause(False)
        self.wait_for(lambda: sent)
        self.assertEqual(sent.pop(), [("resume", "e")])
        self.wait_for(lambda: "Resumed" in w.statusBar().currentMessage())   # the last change is done
        self.select_key(f"{sid}|a")                                   # running: nothing to change
        self.assertFalse(w.b_queue.isEnabled())

    def test_code_folder_and_rows(self):
        w, sid = self.win, self.srv.id
        d = mrdash.LaunchDialog(w)
        d.script.setEditText("/w/DRA/launch_old.m")
        _, jobs, _ = d.params()
        self.assertEqual((jobs[0]["code_dir"], jobs[0]["group"]), ("/w/DRA", ""))
        d.sweep.setPlainText("BFN = 1:2\nsimOpt = [1 3]")
        d.label.setText("Psat")
        _, jobs, _ = d.params()
        self.assertEqual(len(jobs), 4)
        self.assertEqual(len({j["group"] for j in jobs}), 1)            # one sweep = one group
        self.assertTrue(jobs[0]["group"].startswith("g"))
        self.assertEqual({j["group_label"] for j in jobs}, {"Psat"})
        _, again, _ = d.params()
        self.assertNotEqual(again[0]["group"], jobs[0]["group"])       # a new launch = a new sweep
        d.rb_cmd.setChecked(True)
        d.cmd.setPlainText("run('~/sim/x/main.m')")
        d.sweep.clear()
        self.assertEqual(d.params()[1][0]["code_dir"], "/home/me/sim/x" if w.states[sid].home else "~/sim/x")
        d.cmd.setPlainText("disp(1)")
        d.workdir.setText("/w/plots")
        self.assertEqual(d.params()[1][0]["code_dir"], "/w/plots")      # no script: the working folder
        d.reject()
        d.deleteLater()
        self.show_jobs([self.fake_job("h", "failed", codechanged="helper.m"),
                        self.fake_job("c", "finished", codechanged="a.m b.m")])
        t = w.jobs
        cells = {t.item(r, 0).data(mrdash.Qt.ItemDataRole.UserRole).split("|")[1]:
                 (t.item(r, 0).text(), t.item(r, 3).text(), t.item(r, 0).toolTip()) for r in range(t.rowCount())}
        self.assertEqual(cells["h"][0], "✖  failed")
        self.assertEqual(cells["c"][1], "⚠ code")
        self.assertIn("code changed while queued: a.m b.m", cells["c"][2])
        self.assertIn("code changed while queued: helper.m", cells["h"][2])

    def test_closing_a_window_while_work_runs_does_not_freeze(self):
        """Why Async has its own threads: deleting Qt's QThreadPool (window closed, app quitting) waits for
        a running task with Python's lock held, and the task can never finish (PySide6 6.12.1)."""
        import threading
        import time
        import shiboken6
        a = mrdash.Async()
        started, results = threading.Event(), []

        def slow():                       # Python work in the background (needs Python's lock)
            started.set()
            for _ in range(20):
                time.sleep(0.05)
                sum(range(2000))
            return 1

        a.run(slow, done=results.append)
        self.assertTrue(started.wait(2))
        t0 = time.monotonic()
        shiboken6.delete(a)                                        # what closing its window does
        self.assertLess(time.monotonic() - t0, 0.5)                # nothing waits for the work
        for _ in range(30):
            QTest.qWait(50)
        self.assertEqual(results, [])                              # its window is gone: dropped
        done = []
        b = mrdash.Async()
        for i in range(5):
            b.run(lambda i=i: (time.sleep(0.1), i)[1], done=done.append)
        self.wait_for(lambda: len(done) == 5)
        self.assertEqual(sorted(done), [0, 1, 2, 3, 4])
        pool = mrdash.WorkerPool(2)                                   # at most 2 threads
        for _ in range(3):
            pool.start(type("T", (), {"run": lambda self: done.append("p")})())
        self.wait_for(lambda: done.count("p") == 3)
        self.assertLessEqual(pool._threads, 2)

    def test_main_window_buttons(self):
        self.on_screen(self.win)
        self.win._fill_term_menu()
        self.win._fill_files_menu()
        self.assertEqual(len(self.win.m_files.actions()), 1)    # one server, no job selected
        self.assertFalse(self.win.b_stop.isEnabled())
        self.assertIsNotNone(self.win.b_stop.menu())            # Stop ▾ Force kill


@unittest.skipIf(mrdash is None, "needs PySide6")
class ThisPCWindows(unittest.TestCase):
    """The "this PC" server in the normal (saved) window, next to SSH servers."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="mrdash-gui-pc-")
        QSettings.setPath(QSettings.Format.NativeFormat, QSettings.Scope.UserScope, cls.tmp)
        cls.app = QApplication.instance() or QApplication([])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def window(self, *servers, files_cmd=""):
        cfg = B.Config(servers=list(servers), files_cmd=files_cmd)
        win = mrdash.MainWindow(cfg, local=False)       # NOT test mode: like the installed app
        win.persist = False                          # ... but never write the real settings file
        self.addCleanup(lambda: (win.close(), win.deleteLater()))
        return win

    def pc(self, **kw):
        kw.setdefault("jobs_dir", os.path.join(self.tmp, "jobs"))
        kw.setdefault("matlab_found", [{"path": "/opt/MATLAB/R2024b/bin/matlab", "release": "R2024b"}])
        kw.setdefault("matlab_bin", "/opt/MATLAB/R2024b/bin/matlab")
        return B.Server.this_pc(**kw)

    def test_add_this_pc_in_settings(self):
        win = self.window(B.Server(host="node1", name="node1"))
        dlg = mrdash.SettingsDialog(win)
        ed = dlg.editor
        self.assertTrue(dlg.b_pc.isEnabled())
        self.assertTrue(ed.form.isRowVisible(ed.host))           # an SSH server shows host, user, ...
        self.assertFalse(ed.form.isRowVisible(ed.files_row))
        dlg.b_pc.click()
        pc = next(s for s in dlg.cfg.servers if s.local)
        self.assertEqual(dlg.list.currentItem().data(Qt.ItemDataRole.UserRole), pc.id)
        self.assertIn("no SSH", dlg.list.currentItem().text())
        for w in (ed.host, ed.user, ed.port):
            self.assertFalse(ed.form.isRowVisible(w))
        self.assertTrue(ed.form.isRowVisible(ed.files_row))
        self.assertTrue(ed.b_key.isHidden())
        self.assertEqual(ed.b_test.text(), "Detect MATLAB")
        self.assertFalse(dlg.b_pc.isEnabled())                   # only one this PC
        self.assertFalse(dlg.b_dup.isEnabled())
        ed.files_dir.setText("~/sim")
        dlg.list.setCurrentRow(0)                                # back to node1: SSH rows again
        self.assertTrue(ed.form.isRowVisible(ed.host))
        self.assertTrue(ed.b_key.isVisibleTo(dlg))
        dlg.accept()                                             # no "Host missing" for this PC
        self.assertEqual(dlg.result(), QDialog.DialogCode.Accepted)
        pc = next(s for s in dlg.cfg.servers if s.local)
        self.assertEqual((pc.host, pc.files_dir, pc.label), ("", "~/sim", "this PC"))
        win.apply_config(dlg.cfg, save=False)
        self.assertEqual(win.states[pc.id].remote.describe(), "this computer, no SSH")
        dlg.deleteLater()

    def test_ssh_command_line_and_dashboard_box(self):
        win = self.window(B.Server(host="node1.example.org", name="node1", user="username"),
                          self.pc())
        dlg = mrdash.SettingsDialog(win)
        ed = dlg.editor
        dlg.list.setCurrentRow(0)                                # SSH server
        self.assertEqual(ed.cmd_preview.text(), "ssh -p 22 username@node1.example.org")
        ed.port.setValue(2222)
        ed.user.setText("")
        self.assertEqual(ed.cmd_preview.text(), "ssh -p 2222 node1.example.org")
        ed.ident.setText("/keys/my key")
        self.assertEqual(ed.cmd_preview.text(), "ssh -i '/keys/my key' -p 2222 node1.example.org")
        self.assertGreaterEqual(ed.dash_form.indexOf(ed.name), 0)  # Name and Show: Dashboard box
        self.assertGreaterEqual(ed.dash_form.indexOf(ed.enabled), 0)
        self.assertFalse(ed.dash.isHidden())
        self.assertTrue(ed.form.isRowVisible(ed.cmd_preview))
        self.assertNotIn(os.environ.get("USER", "-"), ed.user.placeholderText())
        dlg.list.setCurrentRow(1)                                # this PC
        self.assertTrue(ed.dash.isHidden())
        self.assertGreaterEqual(ed.form.indexOf(ed.name), 0)
        self.assertGreaterEqual(ed.form.indexOf(ed.enabled), 0)
        self.assertFalse(ed.form.isRowVisible(ed.cmd_preview))
        self.assertEqual(ed.group.title(), "This PC (no SSH)")
        dlg.list.setCurrentRow(0)                                # and back
        self.assertGreaterEqual(ed.dash_form.indexOf(ed.name), 0)
        self.assertEqual(ed.form.indexOf(ed.name), -1)
        dlg.add_server()                                         # new server: example command
        self.assertEqual(ed.cmd_preview.text(), "ssh -p 22 username@server.example.org")
        ed.host.setEditText("cluster.example.org")
        self.assertEqual(ed.name.text(), "cluster")               # Name still fills itself in
        dlg.accept()
        new = dlg.cfg.servers[-1]
        self.assertEqual((new.host, new.name), ("cluster.example.org", "cluster"))
        self.assertEqual(dlg.cfg.servers[0].port, 2222)
        dlg.deleteLater()

    def test_files_opens_the_matlab_folder_without_mounting(self):
        matlab_dir = os.path.join(self.tmp, "MATLAB")
        os.makedirs(matlab_dir, exist_ok=True)
        out = os.path.join(self.tmp, "fm.out")
        fm = os.path.join(self.tmp, "fake-files")
        with open(fm, "w") as f:
            f.write(f'#!/bin/sh\nprintf "%s\\n" "$@" > {out}\n')
        os.chmod(fm, 0o755)
        win = self.window(self.pc(files_dir=matlab_dir), files_cmd=fm)
        st = win.current_state()

        def opened():
            for _ in range(50):
                if os.path.exists(out):
                    with open(out) as f:
                        text = f.read().strip()
                    os.remove(out)
                    return text
                QTest.qWait(100)
            self.fail("the file manager was not started")

        win.server_files(st)
        self.assertEqual(opened(), matlab_dir)                  # a plain path, not sftp://
        self.assertEqual(win.opened_mounts, {})                 # nothing to unmount later
        st.srv.files_dir = os.path.join(self.tmp, "missing")
        win.server_files(st)
        self.assertEqual(opened(), os.path.expanduser("~"))     # missing folder: home
        win._fill_files_menu()
        texts = [a.text() for a in win.m_files.actions()]
        self.assertTrue(any("missing" in t for t in texts), texts)
        self.assertFalse(any(t.startswith("Unmount") for t in texts))

    def test_new_job_on_this_pc(self):
        win = self.window(B.Server(host="node1", name="node1", matlab_found=[{"path": "matlab"}]), self.pc())
        pc = win.cfg.servers[1]
        dlg = mrdash.LaunchDialog(win, sid=pc.id)
        self.assertIn("this computer, no SSH", dlg.server.currentText())
        self.assertTrue(dlg.b_upload.isHidden())                # the files are already here
        self.assertEqual(dlg.b_browse.text(), "Browse this PC…")
        dlg.rb_cmd.setChecked(True)
        dlg.cmd.setPlainText("disp(42)")
        self.assertIn("-singleCompThread", dlg.preview.toPlainText())   # this PC's own defaults
        self.assertNotIn("ssh", dlg.preview.toPlainText())
        dlg.server.setCurrentIndex(dlg.server.findData(win.cfg.servers[0].id))
        self.assertFalse(dlg.b_upload.isHidden())
        self.assertEqual(dlg.b_browse.text(), "Browse server…")
        dlg.reject()
        dlg.deleteLater()

    def test_update_notice(self):
        win = self.window()
        store = win._update_store()
        store.remove("update")
        calls, old = [], (B.latest_version, mrdash.QMessageBox.information)
        said = []

        def latest():
            calls.append(1)
            return self.newest

        def ask(**kw):
            win.check_for_updates(**kw)
            end = time.time() + 5
            while win._update_busy and time.time() < end:
                QTest.qWait(10)
        B.latest_version = latest
        mrdash.QMessageBox.information = lambda _w, _t, text, *_a: said.append(text)
        try:
            bar = win.update_bar
            self.newest = B.APP_VERSION
            ask()
            self.assertTrue(bar.isHidden())                      # up to date: nothing to say
            self.assertEqual((len(calls), said), (1, []))
            self.newest = "99.0.0"
            ask()
            self.assertEqual(len(calls), 1)                      # once a day
            store.setValue("update/checked", 0)
            ask()
            self.assertFalse(bar.isHidden())
            self.assertIn("99.0.0", win.update_lbl.text())
            win.b_update_later.click()
            self.assertTrue(bar.isHidden())
            ask()
            self.assertTrue(bar.isHidden())
            store.setValue("update/later", int(time.time()) - 1)            # the next day
            ask()
            self.assertFalse(bar.isHidden())
            win.b_update_skip.click()
            store.setValue("update/checked", 0)
            ask()
            self.assertTrue(bar.isHidden())                      # skipped ...
            self.newest = "99.0.1"
            store.setValue("update/checked", 0)
            ask()
            self.assertFalse(bar.isHidden())                     # ... until an even newer one
            dlg = mrdash.SettingsDialog(win)                     # turned off in Settings
            self.assertTrue(dlg.updates.isChecked())
            dlg.updates.setChecked(False)
            dlg.accept()
            win.apply_config(dlg.cfg)
            dlg.deleteLater()
            store.setValue("update/checked", 0)
            n = len(calls)
            ask()
            self.assertTrue(bar.isHidden())
            self.assertEqual(len(calls), n)
            self.newest = B.APP_VERSION
            ask(manual=True)                                     # Help menu: always answers
            self.assertIn("newest version", said[-1])

            def offline():
                raise B.UpdateCheckFailed("offline")
            B.latest_version = offline
            ask(manual=True)
            self.assertEqual(said[-1], "offline")
            n = len(said)
            win.cfg.check_updates = True
            store.setValue("update/checked", 0)
            ask()
            self.assertEqual(len(said), n)                       # by itself: silent
        finally:
            B.latest_version, mrdash.QMessageBox.information = old
            store.remove("update")

    def test_update_steps_fit_the_way_it_was_installed(self):
        self.assertIn("install.sh", mrdash.update_steps())
        here, mrdash.HERE = mrdash.HERE, "/usr/share/mrdash"
        try:
            self.assertIn("sudo apt install", mrdash.update_steps())
        finally:
            mrdash.HERE = here

    def test_a_new_user_can_add_this_pc_from_the_main_window(self):
        win = self.window()                                      # no servers yet
        self.assertFalse(win.b_empty.isHidden() or win.b_empty_pc.isHidden())
        self.assertFalse(win.a_new.isEnabled())

        def save():
            dlg = next(w for w in QApplication.topLevelWidgets()
                       if isinstance(w, mrdash.SettingsDialog) and w.isVisible())
            dlg.accept()
        QTimer.singleShot(300, save)
        win.b_empty_pc.click()                                   # opens Settings with this PC added
        self.assertEqual([s.local for s in win.cfg.servers], [True])
        self.assertTrue(win.b_empty.isHidden() and win.b_empty_pc.isHidden())
        self.assertTrue(win.a_new.isEnabled())

    def test_each_server_has_its_own_apply(self):
        node1 = B.Server(host="node1", name="node1", default_workdir="/home/me/sim",
                        matlab_found=[{"path": "matlab"}])
        win = self.window(node1, self.pc())
        pc = win.cfg.servers[1]
        d = mrdash.LaunchDialog(win, sid=node1.id)
        d.script.setEditText("/home/me/sim/launch_old.m")
        d.sweep.setPlainText("BFN = 1:3")
        d.label.setText("node1 run")
        d.maxrun.setValue(3)
        d.b_apply.click()                                        # saved for node1 only
        d.server.setCurrentIndex(d.server.findData(pc.id))       # this PC: nothing saved yet
        self.assertEqual((d.script.currentText(), d.sweep.toPlainText(), d.label.text()), ("", "", ""))
        self.assertEqual(d.workdir.text(), "~")
        self.assertEqual(d.maxrun.value(), 1)                    # this PC's own options
        self.assertFalse(d.b_apply.isEnabled())                  # = what is saved for this PC
        d.rb_cmd.setChecked(True)
        d.cmd.setPlainText("plot_results")
        d.label.setText("local plot")
        d.server.setCurrentIndex(d.server.findData(node1.id))     # back: node1 as applied
        self.assertEqual(d.script.currentText(), "/home/me/sim/launch_old.m")
        self.assertEqual((d.sweep.toPlainText(), d.maxrun.value()), ("BFN = 1:3", 3))
        self.assertFalse(d.b_apply.isEnabled())
        d.server.setCurrentIndex(d.server.findData(pc.id))       # the unsaved PC edits are still there
        self.assertEqual((d.cmd.toPlainText(), d.label.text()), ("plot_results", "local plot"))
        self.assertTrue(d.b_apply.isEnabled())
        d.b_apply.click()                                        # saved for this PC
        d.reject()
        d.deleteLater()
        self.assertEqual(node1.launch_form["script"], "/home/me/sim/launch_old.m")
        self.assertEqual(pc.launch_form["command"], "plot_results")
        d2 = mrdash.LaunchDialog(win)                               # opens on the last applied server
        self.assertEqual(d2.server.currentData(), pc.id)
        self.assertEqual(d2.cmd.toPlainText(), "plot_results")
        d2.server.setCurrentIndex(d2.server.findData(node1.id))
        self.assertEqual(d2.label.text(), "node1 run")
        d2.reject()
        d2.deleteLater()

    def test_this_pc_row_goes_online(self):
        win = self.window(self.pc())
        st = win.current_state()
        win.refresh(force=True)
        for _ in range(100):
            if st.online:
                break
            QTest.qWait(100)
        self.assertTrue(st.online, st.error)
        self.assertEqual(st.home, os.path.expanduser("~"))


if __name__ == "__main__":
    unittest.main()
