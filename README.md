# MATLAB Remote Dashboard

A Linux desktop app to **launch, watch and stop MATLAB jobs on your remote servers** over SSH, without typing `nohup matlab …`, `ps` or `kill` by hand. It works with any number of servers and any user. Nothing is installed on the servers.

![main window](screenshot.png)

**Contents**

1. [What it does](#1-what-it-does)
2. [Install, update, uninstall](#2-install-update-uninstall)
3. [First-time setup: add a server](#3-first-time-setup-add-a-server)
4. [Learn by example: a BER simulation sweep](#4-learn-by-example-a-ber-simulation-sweep)
5. [Reference: every window and option](#5-reference-every-window-and-option)
6. [How it works](#6-how-it-works)
7. [Troubleshooting](#7-troubleshooting)
8. [Versions, licence and trademarks](#8-versions-licence-and-trademarks)

---

## 1. What it does

- **Several servers at once.** One row per server at the top shows CPU, load, RAM, disk, GPUs and your jobs.
- **This PC too.** Add your own computer as a server (no SSH): its jobs run here and are listed, queued and stopped like the others.
- **Starts MATLAB jobs that survive disconnects.** Pick a `.m` file on the server, or upload one from your PC, and press *Launch*. You can then close the app, suspend your laptop or lose Wi-Fi, and the job keeps running.
- **Live view of your jobs**: status, CPU %, memory, threads, run time, exit code and the live log.
- **Warnings and errors at a glance**: counted in the job list (⚠ 3 ✖ 1), coloured in the log, with buttons that jump to them.
- **Stop or force-kill** a whole job: MATLAB, its parallel workers and anything it started.
- **Parameter sweeps**, also over several variables: `BFN = 1:5` and `NRB = [25 50]` start ten jobs, one per combination.
- **Job queue.** Set *Max jobs at once*; extra jobs wait on the server and start by themselves.
- **Remembers your options per server**: MATLAB release, flags, priority, queue limit, log name, on-finish command.
- **Your own log files**: a folder (e.g. `logs`) and a name (e.g. `{script}_{date}.log`), saved next to your results.
- **Download results** (files or whole folders) to your PC, or open the server in your file manager.
- **Notifications**: on your desktop, and optionally on your phone from the server itself, even while the app is closed.
- **Guided SSH setup.** The app creates your SSH key, asks you to trust the server and copies the key for you.

## 2. Install, update, uninstall

**Requirements:** a Linux PC (Ubuntu, Debian, Fedora or similar) with Python 3 and `ssh`, and remote Linux servers with MATLAB. `tmux` on the servers is optional but recommended.

### Install

Download the newest version from the [Releases page](https://github.com/nirmalguru/matlab-remote-dashboard/releases/latest):

| Your computer | File | Install |
|---|---|---|
| Ubuntu 26.04 or newer, recent Debian | `mrdash_…_all.deb` | double-click it, or `sudo apt install ./mrdash_…_all.deb` |
| Any other Linux, or no `sudo` rights | `mrdash-….tar.gz` | unpack it, then run `bash install.sh` in its folder |

Use one of the two, not both. If `apt` says that a `python3-pyside6` package can't be found, your system is too old for the `.deb`: use the `.tar.gz`. To check a download, put `SHA256SUMS` next to it and run `sha256sum -c --ignore-missing SHA256SUMS`.

Then start **MATLAB Remote Dashboard** from your app menu, or type `mrdash` in a terminal. Starting it a second time brings the open window to the front instead of opening another one.

With `install.sh`, the first install downloads Qt for Python (PySide6, about 100 MB), so it needs internet access and takes a minute or two. If the installer reports something missing:

| Message | Fix |
|---|---|
| `Missing python3-venv` | `sudo apt install python3-venv` |
| Qt error on start (X11 sessions only) | `sudo apt install libxcb-cursor0` |
| `mrdash: command not found` | open a new terminal, so `~/.local/bin` is on your PATH |

### Update

- **`.deb`:** download the new file and install it the same way, then restart the app.
- **`install.sh`:** close the app, unpack the new `.tar.gz`, and run `bash install.sh` in its folder. If this fails half-way (e.g. no internet), the installed version stays as it was. An older version does not replace a newer one, unless you add `--force`.

In both cases your servers, settings and jobs are kept, and jobs on the servers keep running. On its first start, the new version also saves a copy of your settings as they were: `~/.config/mrdash/config.json.bak`.

**How you hear about a new version:** once a day, while the app is open, it asks GitHub for the newest version number. If there is a newer one, a bar at the top of the window says so, with a button to its download page. *Later* reminds you the next day; *Skip this version* waits for the one after it.

- Nothing is downloaded or installed by itself.
- Nothing about you, your servers or your jobs is sent. As with any web page, GitHub sees your IP address.
- Turn it off in *Settings → General → Check for updates*. *Help ▾ → Check for updates…* looks right away.

To see your version: `mrdash --version`, or **Help** in the app.

### Uninstall

```bash
sudo apt remove mrdash             # installed from the .deb
bash install.sh --uninstall        # installed with install.sh
```

This removes the app, the `mrdash` command and the menu entry. It keeps:

- your settings, in `~/.config/mrdash/`
- the app's log, in `~/.cache/mrdash/`
- your job records on each server, in `~/.mrdash_jobs/`

Delete those folders by hand if you want everything gone.

### Run jobs on this PC

If MATLAB is installed on your computer, open **Settings → Servers** and click **Add this PC (no SSH)**
(under the server list). *This PC* then has its own row on the
dashboard, next to your servers, and is saved like them. See [This PC](#this-pc) below.

To only try the app without changing your settings:

```bash
mrdash --local
```

In this test mode the only "server" is your own PC, and nothing is saved.

## 3. First-time setup: add a server

The app opens empty the first time. Click **+ Add a server**, or go to *Settings → Servers → +*. (MATLAB is on this computer? Click **Add this PC (no SSH)** instead.) Settings only holds **how to connect**:

1. **Host**: a host name (`node1.example.org`), an IP address, or an alias from your `~/.ssh/config`. The ▾ list shows the aliases it finds.
2. **User**: your login on the server. Leave it empty to use your `~/.ssh/config`, or else your user name on this PC. **Port** and **SSH key** are optional. The **Command** line below shows the matching `ssh` command, e.g. `ssh -p 22 username@node1.example.org`. **Name**, in the **Dashboard** box, fills itself in (`node1`).
3. **Set up key login…**: only needed once per server. See below.
4. **Test connection & detect MATLAB**: logs in, finds MATLAB (path and release) and checks for tmux.
5. **Save.**

Everything about *how* MATLAB runs (release, flags, priority, tmux, queue, on-finish command) is chosen in the **New job** window and remembered per server. If you skip *Test connection*, the New job window looks for MATLAB by itself the first time.

### About SSH keys (what "Set up key login" does)

The dashboard logs in many times a minute, so it can't ask for your password each time. It uses an **SSH key** instead. Two kinds of keys are involved:

| Key | Proves | On your PC | On the server |
|---|---|---|---|
| **Your key** (user key) | who *you* are | `~/.ssh/id_ed25519` (private, never share it) and `~/.ssh/id_ed25519.pub` (public) | a copy of the public half in `~/.ssh/authorized_keys` |
| **The server's key** (host key) | that you reached the *real* server | remembered in `~/.ssh/known_hosts` after you trust it | `/etc/ssh/ssh_host_*_key` (created when SSH was installed) |

**Set up key login…** does the whole job:

1. If you have no key yet, it offers to create `~/.ssh/id_ed25519`.
2. The first time you contact a server, it shows the server's **fingerprint** and asks **Trust this server?** This is the same question `ssh` asks in a terminal (`yes/no`). To be thorough, compare the fingerprint with the one your admin gives you. If you trust it, it's saved in `known_hosts` and you aren't asked again.
3. It asks for your **server password once**, in a password window. The password goes straight to `ssh` and isn't stored.
4. It adds your public key to the server's `~/.ssh/authorized_keys`, then tests the connection.

After that, the dashboard logs in with the key and never asks again.

> **If you ever see "the server's identity has CHANGED"**, don't click it away. It usually means the server was reinstalled, but it can also mean someone is intercepting the connection. Ask your admin first. If the server really was reinstalled, the message shows the exact `ssh-keygen -R …` command that forgets the old key. Then press *Test connection* to review the new one.

Prefer the terminal? These two commands do the same thing:

```bash
ssh-keygen -t ed25519           # only if you have no key yet
ssh-copy-id username@server          # answers the host-key question and copies the key
```

The question and password windows need OpenSSH 8.4 or newer (Ubuntu 22.04 or later). With older versions, use the two terminal commands above.

## 4. Learn by example: a BER simulation sweep

This tutorial uses the two example scripts in [`examples/`](examples/):

- `ber_demo.m` simulates the bit error rate of BPSK over AWGN for one Eb/N0 value and saves `results/ber_<value>.mat`.
- `plot_ber.m` collects those files into a plot.

### Step 1: put the scripts on the server

1. Press **New job** (Ctrl+N) and choose your server in **Run on**.
2. Click **Upload from this PC → A whole folder…** and pick the `examples` folder.
3. Choose where it goes on the server, e.g. your home folder. The app copies it and opens a file chooser inside the uploaded folder.
4. Select `ber_demo.m`.

### Step 2: run it once

- **Run in the script's own folder**: leave it ticked. MATLAB starts in `~/examples`.
- **Label**: `BER demo single`.
- **Log file**: leave the folder empty (= the working folder) and choose `{script}_{date}.log` from the ▾ list on the right.
- The line **▸ MATLAB & job options** shows a summary, e.g. `R2024b · -nodisplay · nice 19 · -batch · tmux`. Click it to change anything.
- The preview at the bottom shows exactly what will run, for example:

  ```
  cd /home/username/examples
  nice -n 19 /usr/local/MATLAB/R2024b/bin/matlab -nodisplay -batch "run('/home/username/examples/ber_demo.m');"
  → on node1, inside tmux session mrdash-<id>
  → log: /home/username/examples/ber_demo_{date}.log
  ```

Press **Launch**. The job appears as **▶ running**. Click it to follow its log at the bottom. After a few seconds it becomes **✔ finished** with exit code 0, and you get a desktop notification. The log is now in `~/examples/ber_demo_20261105-143000.log`, next to your script.

### Step 3: sweep over Eb/N0, at most 3 jobs at once

1. Select the finished job and press **Edit & run…**. The window opens filled in with that job, including its options.
2. **Sweep**: `EbN0dB = 0:2:10`
3. **Label**: `BER sweep`
4. **Log file**: folder `logs`, name `{script}_{value}.log`
5. **MATLAB & job options → Max jobs at once**: `3`
6. Press **Launch** and confirm *Launch 6 jobs*.

You get six jobs labelled `BER sweep [EbN0dB=0]` … `[EbN0dB=10]`:

- Three are **▶ running** and three are **⏸ queued**. Queued jobs start by themselves, oldest first, as running ones finish. The server does this, so it works even while the app is closed.
- Each job runs `EbN0dB = 4; run('…/ber_demo.m');`. The script uses the value because it only sets a default when the variable doesn't exist yet:

  ```matlab
  if ~exist('EbN0dB', 'var'), EbN0dB = 4; end
  ```

  Use the same pattern in your own scripts.
- The logs go to `~/examples/logs/ber_demo_0.log` … `ber_demo_10.log`.

Type `sweep` in the **filter box** (Ctrl+F) to see only these jobs. Click a column header to sort, e.g. by *Run time*.

### Step 4: plot and download the results

1. **New job → A MATLAB command or function call**: `plot_ber`. Set **Working folder** to `~/examples` and launch. It saves `results/ber_curve.png`.
2. Select that job and press **Download…**. Pick the `results` folder and choose where to save it on your PC. Click **Open folder** to see the `.mat` files and the plot.

### Step 5: get a phone notification when a long job ends (optional)

1. Open **Settings → Notifications** and choose a service under **Send with:**, e.g. **Telegram**
   (a bot from @BotFather) or **ntfy** (a free app). The window explains each step.
2. Press **Send a test message**, then **Save**.

From now on, every job sends a message such as `✅ MATLAB job "BER sweep [EbN0dB=10]" finished on node1 (exit 0, 0h 12m)`.
The server sends it, so it arrives even if your laptop is off. A failed job also gets the last lines of its log.

### Step 6: tidy up

- **Remove** deletes the selected finished jobs from the list.
- **Clean up…** removes all finished jobs older than N days.

Both delete only the job records. Logs you named yourself, your scripts and your results stay where they are.

## 5. Reference: every window and option

### Main window

**Toolbar.** A ▾ next to a button opens more choices.

| Button | Default key | Does | ▾ |
|---|---|---|---|
| New job | Ctrl+N | Opens the launch window | |
| Refresh | F5 | Checks all servers now | *Refresh automatically* on/off |
| Terminal | Ctrl+T | SSH terminal on the selected server | Another server, or the selected job's folder |
| Files | | The selected server in your file manager (sftp); *this PC*: your MATLAB folder | Another server, the job's folder, **Unmount** |
| Settings | Ctrl+, | Servers (connection) and general settings | |
| Shortcuts | | All keyboard and mouse shortcuts in one table; change the main window's keys | |
| Help | F1 | Quick help | This guide, the app's log file, **Copy diagnostics** |

**Shortcuts.** The *Shortcuts* button shows every shortcut as a table (*Key · Where · Action*), in three sections:

- **Main window**: these keys can be changed. Click a key, press the new one, or ✕ to remove it. Stop, Run again,
  Edit & run, Watch in terminal, Download, Files and Shortcuts have no key by default, and you can give them one.
  Hover over a key to see its default. **Reset to defaults** puts them all back. **Save** is greyed out while a key is
  used twice, is Enter / Esc / Tab, or is a plain letter without Ctrl or Alt (which would stop you typing).
- **In windows** (Enter = Launch, Esc = close, Tab in the Sweep box) and **Mouse**: listed for reference, fixed.

The keys are saved in the settings file, and every button's tooltip shows its current key.

"The selected server" is the server row you clicked, else the selected job's server, else the first server.

**Server rows.** There's one row per server, showing a status dot (green online, red offline with the reason, grey connecting), cores, CPU %, load, RAM, disk, GPUs, and *my jobs: N running · M queued · K MATLAB*.

- Click a row to show only that server's jobs. Click it again to show all.
- An offline server is retried every 30 s. Jobs already running there aren't affected.

**My jobs tab**

| Column | Meaning |
|---|---|
| Status | ⏸ queued #n (its place: #1 starts next), ⏸ paused, ▶ running, … starting, ■ stopping, ✔ finished (exit 0), ✖ failed (exit ≠ 0), ■ stopped, ? lost (vanished without an exit code, e.g. server reboot or out of memory) |
| Server, Job | Where it runs; the label, or the script name |
| Issues | ⚠ warnings and ✖ errors MATLAB printed in the whole log, e.g. `⚠ 3  ✖ 1`; `⚠ code` = its code changed while it was queued |
| PID, CPU, Memory, Threads | Live, summed over MATLAB and all its workers. CPU 400 % ≈ 4 busy cores. |
| Run time, Started, Exit | |
| Mode | `tmux` or `detached` |
| MATLAB command | The exact statement |

**Job buttons**

| Button | Does |
|---|---|
| Stop ▾ | SIGTERM to the whole job; MATLAB exits and the status becomes *stopped* (exit 143). **▾ Force kill** sends SIGKILL, for when Stop doesn't work. |
| Queue ▾ | For waiting jobs: **Move to the front / up / down / to the back**, **Pause** (it lets the others pass) and **Resume**, **Max jobs at once…** (0 = start now). See [Sweeps and the queue](#sweeps-and-the-queue). |
| Run again | Same job, same settings, same server, same mode |
| Edit & run… | New job window filled in with this job: script, sweep value, label, log name **and its MATLAB & job options**. You can change anything, also the server. |
| Watch | In a terminal - tmux jobs: attach (detach with Ctrl+B then D); otherwise `tail -f` of the log |
| Download… | Copy a file or folder from the server to your PC |
| Remove | Delete the selected finished jobs' records (Del key) |
| Clean up… | Remove all finished jobs older than N days |

On a **sweep row**, *Stop* stops all of its jobs, *Run again* starts its failed, stopped and not-started jobs again,
and *Edit & run…* opens the whole sweep (all of its values in *Sweep*).

The **right-click menu** has these (except *Clean up…*), plus **Terminal in the job's folder**, **Open the job's folder**, **Copy MATLAB command** and **Copy log file path**.

**Filter and sort.** The filter box (Ctrl+F) matches label, script, command, folder, server and job ID. Several words must all match. The ▾ next to it shows All, Active, Finished, Failed or Stopped jobs. Click any column header to sort, and click again to reverse. Column widths are remembered.

**All my MATLAB processes tab.** Lists every MATLAB process of yours on the servers, including ones you started by hand in a terminal, with **Stop ▾ Force kill** (also on right-click).

**Log panel.** Shows the selected job's output live. *Follow* keeps scrolling to the end, and *Wrap lines* wraps long lines. It handles multi-GB logs: only the end is loaded, and the amount is set by *Log shown on open*.

- **Colours:** MATLAB warnings (with their `> In …` lines) in orange, errors in red, the dashboard's own `[mrdash]` lines in grey.
- **⚠ n / ✖ n** next to the title: the counts for the whole log. Click to jump to the next warning or error in the part shown.
- **Find in log…**: Enter for the next match, Shift+Enter for the previous one.

### Sweeps and the queue

**A sweep is one row.** The jobs of one launch with a *Sweep* (e.g. `BFN = 1:3`, `simOpt = 1:3`: 9 jobs) are
shown as a single row, `▸ Psat Btypes · 9 jobs`, with a summary in *Status*, e.g. `▶ 3  ⏸ 4  ✖ 1  ✔ 1/9`.

- Click the name (▸) to show its jobs below it (`↳ BFN=1, simOpt=2` …), and again to hide them.
- Selecting the sweep row selects all of its jobs: **Stop** stops them all, **Remove** removes them (when none is
  active). **Run again** starts its failed, stopped and not-started jobs again; they stay in the sweep.
  **Edit & run…** opens the whole sweep. The log shows its running job (else a waiting, else a failed one).
- CPU, Memory and Threads are the sweep's totals; Run time is from its first start.

**The queue.** With *Max jobs at once*, extra jobs wait on the server. Their place is shown as `⏸ queued #2`
(#1 starts next). Select waiting jobs and use **Queue ▾**:

| Queue ▾ | Does |
|---|---|
| Move to the front / up / down / to the back | Changes their place; several selected jobs move as a block. A job you launch later still comes after them. |
| Pause / Resume | A paused job keeps its place but lets the others pass, until you resume it. |
| Max jobs at once… | Changes their limit while they wait; 0 = no limit, so they start now. |

The changes are written to the job folders and read by the waiting jobs within 10 s, also while this app is
closed. Jobs start in the order in which they were launched, also those of one sweep.

**A warning if you edit the code while a job waits.** At launch, the app takes a checksum of each `.m` / `.mlx`
file next to the script (3 folder levels; for a command, the script in its `run('…')`, else the working folder).
Only the file names and checksums are kept (`code.md5` in the job's record, a few KB): **your code is not
copied**. When a queued job starts, the checksums are compared again. If you edited a file in the meantime, the
job still starts, with your files as they are now, but its log begins with
`Warning: the code changed after this job was queued: helper.m` and *Issues* shows `⚠ code`, so you know which
results came from the edited code. There is nothing to set.

### Server folders in your file manager (Files)

- **Files** opens `sftp://username@server/…` in your file manager (Files/Nautilus, Nemo, Caja, Dolphin, …).
- Files/Nautilus **mount** the server for that (it appears in their sidebar), and the mount stays after you close their window.
- **Files ▾ → Unmount <server>** removes it, like the eject button in Files. *Unmount all* appears when several are mounted.
- For **this PC** nothing is mounted: Files opens the folder set in *Settings → Servers → Files opens*
  (default `~/Documents/MATLAB`, MATLAB's own folder; your home folder if it doesn't exist).
- When you quit the dashboard, it unmounts the server folders it opened (*Settings → General*, on by default). It also unmounts a server's folder when you remove or hide that server, or change its host, user or port.
- A folder with files still open (e.g. a document being copied) isn't forced closed: close those first.

### New job window

| Field | Meaning |
|---|---|
| **Run on** | The server |
| **A script on the server** | `.m` or `.mlx`; *Browse server…* or type a path; the ▾ list holds recent scripts on this server |
| **Upload from this PC** | A file, or a whole folder, copied to a folder you choose on the server |
| **A MATLAB command** | Any MATLAB code, e.g. `res = mc_ber(1e6, 'QPSK'); save('res.mat', 'res')`; several lines are joined with `;` |
| **Sweep** | One variable per line (or separated by `;`): `BFN = 1:5`, `NRB = [25 50]`, `mod = {'QPSK','16APSK'}`. **Every combination** is one job (here 5 × 2 = 10); the line below the field shows the count, and the button reads *Launch 10 jobs*. Each job first runs e.g. `BFN = 3; NRB = 50;`. A variable with one value is simply set. Up to 200 jobs. |
| **Run in the script's own folder** | Working folder = the script's folder |
| **Working folder** | Where MATLAB starts (`cd`) |
| **Add … to the MATLAB path** | Runs `addpath(genpath(pwd))` first |
| **Label** | The name shown in the list and in notifications; sweeps add the values that change, e.g. `[BFN=3, NRB=50]` |
| **Log file** | Two fields: the **folder** on the left (*Browse…* picks one on the server) and the **file name** on the right (▾ ready-made names). See below. |
| **This will run on the server** | Exactly what will run, where the log goes, and how many jobs |
| **Reset to defaults** (bottom left) | Empties the window and sets the default MATLAB & job options (detected MATLAB, `-nodisplay`, nice 19, -batch, tmux, no queue limit, no log name). Nothing is saved until *Apply* or *Launch*. |
| **Apply** | Saves **everything in the window** (script or command, sweep, folders, label, log file, MATLAB & job options) **for the server in *Run on***, without launching. Each server keeps its own: choosing another server shows what was saved for it, or an empty window if nothing was. Edits you haven't applied are kept while the window is open, so switching servers back and forth loses nothing. The next *New job* opens on the server you applied last. Greyed out when nothing changed since the last save. |
| **Cancel** | Closes without saving the changes since the last *Apply* |
| **Launch** (Enter) | Starts the job(s). With *Use these as the defaults…* ticked it also saves the window, like *Apply*; unticked it's a one-off. |

**MATLAB & job options.** Click the line to open it; when closed, it shows a one-line summary. They start from the values last used on the chosen server.

| Option | Meaning |
|---|---|
| **MATLAB** | The executable. The ▾ list holds the installations found on the server, with their release next to the field; `matlab` = whatever is on the server's PATH. **Detect** searches the server again (also done by itself the first time). |
| **Extra flags** | e.g. `-nodisplay -singleCompThread` |
| **Priority (nice)** | 19 = lowest priority, which is kind to colleagues; 0 = normal |
| **Max jobs at once** | Queue limit, see below. *no limit* = 0 |
| **Run with: -batch** | R2019a and newer. A script error then gives exit code 1, shown as *failed*. Unticked: `-r` with a try/catch. |
| **Run with: inside tmux** | You can attach to watch it live. Unticked (or no tmux on the server): detached with `setsid nohup`. Both survive when you close the app. |
| **Environment** | Shell lines run before MATLAB, e.g. `module load matlab/R2024b` or `export OMP_NUM_THREADS=8` |
| **When it ends, run** | On-finish command, see below |
| **Use these as the defaults for <server>** | Ticked: *Launch* also saves the window, like *Apply* (the MATLAB & job options are kept per server). Untick for a one-off launch. |

**Log file.** Leave the file name empty to keep the log inside the job record (`~/.mrdash_jobs/<id>/log`). Otherwise the log goes into the **folder**: empty = the working folder; a relative folder such as `logs` is inside the working folder; an absolute one or one starting with `~/` is used as is. Missing folders are created. A folder needs a file name next to it. The name (and the folder) can use these placeholders:

| Placeholder | Becomes |
|---|---|
| `{script}` | Script name without `.m` (`command` for commands) |
| `{label}` | The label (characters other than letters, digits and `._=+-` become `_`) |
| `{value}` | The sweep value(s), e.g. `4`, or `4_50` with two variables |
| `{sweep}` | Names and values, e.g. `BFN=4_NRB=50` |
| `{server}` | The server name |
| `{date}` | Start date and time, e.g. `20261105-143000` |
| `{id}` | The job ID, which is unique |

- If the file already exists, the app asks before overwriting it. Use `{date}` or `{id}` to get a new file every time.
- In a sweep without `{value}`, `{sweep}` or `{id}`, the app adds `_{value}` (one variable) or `_{sweep}` (several) automatically, so jobs don't share a file.
- A log you named yourself is **kept** when you remove the job.

**Queue (Max jobs at once).** If that many of your dashboard jobs are already running on the server, a new job waits as **⏸ queued** and starts by itself when a slot frees up, oldest first. The waiting happens on the server, so the app can be closed. Jobs started by hand outside the dashboard aren't counted.

**On-finish command.** Shell lines that run on the server when the job ends: finished, failed or stopped. They have these variables:

| Variable | Contains |
|---|---|
| `$MRDASH_MESSAGE` | A ready-made one-line summary |
| `$MRDASH_STATUS` | `finished`, `failed` or `stopped` |
| `$MRDASH_EXIT` | The exit code |
| `$MRDASH_LABEL`, `$MRDASH_ID` | The job's label and ID |
| `$MRDASH_HOST` | The server's host name |
| `$MRDASH_FOLDER` | The working folder |
| `$MRDASH_LOG` | The log file path |
| `$MRDASH_RUNTIME` | Run time in seconds |

The command's output is appended to the job's log. It has a 2-minute time limit, and it doesn't run after *Force kill*. Examples:

```bash
curl -s -d "$MRDASH_MESSAGE" ntfy.sh/my-secret-topic          # phone notification (ntfy app)
echo "$MRDASH_MESSAGE" | mail -s "MATLAB $MRDASH_STATUS" username@example.org   # e-mail, if the server has 'mail'
cp "$MRDASH_LOG" ~/all-logs/                                   # keep a copy of every log
```

### Settings → Notifications

- **Desktop notification when a job ends**: a pop-up from this app while it is open (it may be minimised).
- **On your phone or by e-mail**: the server itself sends a message when a job ends, so it also arrives while
  the app or your PC is off. **Send with:** Telegram, ntfy, Pushover, Discord / Slack / Mattermost (webhook),
  e-mail (SMTP, e.g. Gmail with an app password) or a custom command.
- **Send when a job** finishes / fails / is stopped; **If it fails, add** the last lines of its log (the MATLAB
  error); **Add the job's folder**.
- **Send a test message** sends one from the server you pick, with the settings shown (also before *Save*).
- Tokens and passwords are kept in your settings file and on each server in `~/.mrdash_jobs/.notify/conf.<host>`, both
  readable only by you, and are never put on a command line (other users of a server could see those).
  The servers get the settings when you press *Save* and again with every launch.
- The New job window's *When it ends, run* still runs too, for one job's own extra command.

### Settings → Servers

On the left is the server list: **+** adds a server, **−** removes one, **↑ ↓** or dragging reorders them, and **⧉** duplicates one (same user, key and job options, new host). The order is the order of the rows on the dashboard.

| Setting | Meaning |
|---|---|
| Host, Name, User, Port, SSH key | Connection. *SSH key* is only needed if the key isn't one of your default keys. |
| Show this server on the dashboard | Untick to keep it in the list without polling it |
| Test connection & detect MATLAB | Logs in, asks you to trust a new server, finds MATLAB for the New job window |
| Set up key login… | Creates your key if needed and copies it to the server (password asked once) |

For **this PC** the list shows *this computer - no SSH*, and the form has only *Name*, *Files opens* and
*Show this server on the dashboard*; the button is **Detect MATLAB**.

Advanced, only in the settings file: `jobs_dir` per server (default `~/.mrdash_jobs`) is where the job records live on that server.

**Servers that share your home folder.** Many university servers mount the same home folder from a file server (NFS), so `~/.mrdash_jobs` is one and the same folder on all of them. Each job remembers the machine that runs it (`host` in its folder), and each server lists, stops and removes only its own jobs; the others' jobs appear under their own server. Hover over *my jobs* on a server's row to see which servers share its home folder. Job folders from versions before this change are assigned automatically from their log's `[mrdash] host:` line.

### This PC

*This PC* is your own computer as a server. Add it with **Add this PC (no SSH)** under the list in **Settings → Servers**
(there is at most one).

- **No SSH.** The dashboard runs its small bash scripts directly on your computer: no host, no key and no
  `sshd` needed. Everything else is the same as on a server: New job, sweeps, the queue, logs,
  Issues, Stop, Edit & run, Terminal, on-finish commands and phone notifications.
- **Jobs keep running** when you close the dashboard (they are started with `setsid`, or in tmux).
  Their records are in `~/.mrdash_jobs` on your computer.
- **Kind to a laptop by default**: *this PC* starts with *Max jobs at once* = 1 and the MATLAB flag
  `-singleCompThread` (one computation thread per MATLAB). Change them in *New job → MATLAB & job options*
  and tick *Use these as the defaults for this PC*.
- **Files** opens your MATLAB folder in your file manager (*Files opens*, default `~/Documents/MATLAB`).
  New job has **Browse this PC…** and no *Upload* button, since the files are already here.
- *Max jobs at once* counts only jobs started from the dashboard. A MATLAB you opened yourself is not
  counted. It does show in the *All my MATLAB processes* tab.

### Settings → General

| Setting | Meaning |
|---|---|
| Refresh every | Polling interval (default 5 s) |
| Log shown on open | How much of the end of a log to load (default 128 KB) |
| Desktop notification when a job ends | On or off |
| Terminal command | Empty = auto-detect; e.g. `gnome-terminal --` or `konsole -e` |
| File manager command | Empty = auto-detect; e.g. `nautilus --new-window` |
| Unmount the server folders opened with Files when the dashboard closes | On by default |
| Check for updates | Once a day, on GitHub; on by default |

### Windows

- The main window opens **centred** on the screen you start it on, at about 80 % of it (at most 1280 × 820). It reuses its last size only if that still fits the screen, so it never opens too big after a switch to a smaller monitor or larger scaling; moved to a smaller screen, it shrinks to fit. Divider and column widths are remembered.
- Every other window opens at most 90 % of your screen; the New job window scrolls if its content is taller.
- **New job, Settings and the server file browser can be moved freely**, also to another monitor. (GNOME normally glues dialogs to the main window; these are shown as normal windows that stay above it.) While one is open, the main window waits: clicks and keys there are ignored, as with any dialog.
- **One look everywhere**: as in *Settings*, the content of every window sits on a slightly raised panel drawn by your desktop theme (light or dark), so the input fields stand out.
- **Help (F1)** is an ordinary window too: move it anywhere and keep it open while you work; F1 again brings it to the front.
- Starting the app again while it's open brings the open window to the front.

### Files on your PC

| Path | What |
|---|---|
| `~/.config/mrdash/config.json` | Your settings: servers, the options and the New job window saved by *Apply* on each, recent jobs |
| `~/.config/mrdash/config.json.bak` | Your settings as they were before the last update |
| `~/.config/mrdash/window.conf` | Window size and layout |
| `~/.cache/mrdash/mrdash.log` | The app's own log: errors, launches, connection problems (*Help → Open the app's log file*) |
| `~/.cache/mrdash/askpass` | Small helper that ssh uses to show its questions in a window |
| `~/.local/share/mrdash/` | The app, if installed with `install.sh` (its command is in `~/.local/bin/`); from the `.deb` it is in `/usr/share/mrdash/` |

## 6. How it works

- Uses your normal `ssh`, so keys, agent and `~/.ssh/config` all work. There's one shared background connection per server (`ControlMaster`), so a refresh is one quick round trip per server. Servers are polled in parallel.
- **Nothing is installed on the servers.** Each action is a small bash script sent over SSH. The only lasting
  files are the job folders and `~/.mrdash_jobs/.notify/` (Settings → Notifications: `conf.<host>` and `send`,
  readable only by you).
- Each job gets a folder `~/.mrdash_jobs/<id>/` on its server:

  | File | Contents |
  |---|---|
  | `run.sh` | Plain, readable bash that runs MATLAB (queue, nice, environment, on-finish) |
  | `log` | The output, or a link to your own log file (`logpath` = where) |
  | `stmt`, `workdir`, `mbin`, `flags`, `nice`, … | The launch settings (*Edit & run* reads them back) |
  | `pid`, `start`, `end`, `exit`, `killed`, `queued` | Status bookkeeping |
  | `host` | The machine that runs the job (servers sharing a home folder list only their own jobs) |
  | `group`, `glabel` | The sweep it belongs to, and the sweep's name |
  | `ver`, `order`, `paused` | The app version that wrote `run.sh`, its place in the queue, held back by *Pause* |
  | `codedir`, `code.md5` | Where its code is, and the checksums of its `.m` files taken at launch (no copy) |
  | `codechanged` | The files that changed while it waited |

- **tmux mode**: session `mrdash-<id>`. Attach from any terminal with `tmux attach -t mrdash-<id>`, and detach with Ctrl+B then D.
- **Stop** sends `SIGTERM` to MATLAB and every child process (parpool workers, `system()` calls). The job ends as *stopped*, exit code 143.
- **Warnings and errors** come from reading the job logs: after each refresh, only the part of each log that is new since the last read is fetched, in one request per server. This only reads; nothing on the server changes. A log over 16 MB seen for the first time is read from its last 1 MB (the counts are then marked with `+`).
- **Background refreshes never ask you anything.** Questions such as host keys or passwords appear only when you press *Test connection* or *Set up key login*.
- **Files** uses GVfs (`gio mount -l`, `gio mount -u sftp://…`) to find and unmount the server folders.
- Unexpected errors show a dialog and are written to the app's log. *Help → Copy diagnostics* collects versions, server states and the last log lines for a bug report.

**Running the tests** (no server or MATLAB needed, one to two minutes). The window tests need PySide6, so use the app's own Python:

```bash
~/.local/share/mrdash/venv/bin/python -m unittest discover -s tests -v
```

With the system `python3`, the window tests are skipped and the rest still run.

## 7. Troubleshooting

| Symptom | Fix |
|---|---|
| Row says *offline – SSH refused the login* | *Settings → Servers → Set up key login…*; if your key has a passphrase, run `ssh-add` |
| *The server's identity (host key) is not trusted yet* | *Settings → Servers → Test connection* and answer the trust question |
| *Host key has CHANGED* | Ask your admin. If the server was reinstalled, run the `ssh-keygen -R …` command shown, then *Test connection*. |
| *Host name not found*, timeouts | Connect to the VPN, or use your `~/.ssh/config` alias as the host |
| *MATLAB not found on the server* | *New job → MATLAB & job options → Detect*, or type the full path, e.g. `/usr/local/MATLAB/R2024b/bin/matlab` |
| The server stays in the Files sidebar | *Files ▾ → Unmount <server>*. If it says the folder is busy, close the files and file-manager windows that use it. |
| *Log file exists* | Overwrite it, or put `{date}` or `{id}` in the name |
| Job stays *queued* | Your *Max jobs at once* limit is reached; it starts when another job ends. Stop it to cancel. |
| Status *lost* | The process vanished without an exit code (server reboot, killed outside the app, out of memory) |
| Script ignores the sweep value | The script sets the variable itself; use `if ~exist('x','var'), x = …; end` |
| *Watch* does nothing | Set *Terminal command* in *Settings → General*, e.g. `gnome-terminal --` |
| *Files* shows "No Apps Available" | Set *File manager command*, e.g. `nautilus --new-window` |
| Nothing happens when starting the app | It's already open: the window was brought to the front (on Wayland you may only get a "ready" notice) |
| Jobs die when you disconnect | The server kills user processes at logout; ask the admin, or try `loginctl enable-linger` on the server |
| Something else | *Help → Copy diagnostics* and send it with a description |

**Why do processes like `pipewire`, `gvfsd` and `xdg-document-portal` appear on my server?** They're started by the server's desktop install for *every* SSH login, including yours in a terminal, not by this app. They use almost no resources and stop when your last session ends.

## 8. Versions, licence and trademarks

- **Changes** in each version: [CHANGELOG.md](CHANGELOG.md).
- **Version numbers** are `major.minor.patch`: *patch* = fixes only, *minor* = new features, *major* = something you use may work differently.
- **Licence:** MIT, see [LICENSE.txt](LICENSE.txt).
- **Trademarks:** MATLAB is a registered trademark of The MathWorks, Inc. This is an independent project, not affiliated with or endorsed by MathWorks. You need your own MATLAB licence on the computers that run the jobs.
