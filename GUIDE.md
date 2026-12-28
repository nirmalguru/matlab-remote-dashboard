# User guide

For installing and a first job, see the [README](README.md).

- [Servers and SSH keys](#servers-and-ssh-keys)
- [New job](#new-job)
- [Sweeps](#sweeps)
- [Queue](#queue)
- [Main window](#main-window)
- [Notifications](#notifications)
- [This PC](#this-pc)
- [Server folders in your file manager](#server-folders-in-your-file-manager)
- [General settings](#general-settings)
- [Troubleshooting](#troubleshooting)
- [How it works](#how-it-works)

## Servers and SSH keys

*Settings → Servers* holds how to connect:

| Field | Meaning |
|---|---|
| Host | Name, IP address, or an alias from your `~/.ssh/config` |
| User | Your login on the server. Empty = from `~/.ssh/config`, else your user name on this PC |
| Port, SSH key | Only if they differ from the defaults |
| Name | Shown on the dashboard |
| Show this server on the dashboard | Untick to keep the server in the list without contacting it |

Drag the servers to change their order. **⧉** duplicates one.

**Set up key login…** is needed once per server:

1. It creates the key `~/.ssh/id_ed25519` if you have none.
2. It shows the server's fingerprint and asks whether you trust it. To be sure, compare it with the one from your admin.
3. It asks for your password once and copies your public key to the server. The password is not stored.

This needs OpenSSH 8.4 or newer. The same in a terminal: `ssh-keygen -t ed25519`, then `ssh-copy-id username@server`.

> **"The server's identity has CHANGED"** usually means that the server was reinstalled, but it can also mean that someone intercepts the connection. Ask your admin first. The message shows the command that forgets the old key.

## New job

| Field | Meaning |
|---|---|
| Run on | The server |
| A script on the server | A `.m` or `.mlx` file. **Upload from this PC** copies a file or folder to the server first |
| A MATLAB command | Any MATLAB code. Several lines are joined with `;`, and comments are left out |
| Sweep | See [Sweeps](#sweeps) |
| Working folder | Where MATLAB starts; normally the script's own folder |
| Add … to the MATLAB path | Runs `addpath(genpath(pwd))` first |
| Label | The name in the list and in notifications |
| Log file | See below |
| This will run on the server | Exactly what will run |

**Apply** saves the window for this server without launching. **Launch** also saves it if *Use these as the defaults* is ticked. **Reset to defaults** empties the window.

**MATLAB & job options** (click the line to open it; kept per server):

| Option | Meaning |
|---|---|
| MATLAB | Which installation to use. **Detect** searches the server |
| Extra flags | e.g. `-nodisplay -singleCompThread` |
| Priority (nice) | 19 = kindest to other users, 0 = normal |
| Max jobs at once | See [Queue](#queue) |
| -batch | For R2019a and newer. Untick it for older versions, which then use `-r` |
| inside tmux | Lets you attach to the running job. Without tmux, the job runs detached; both survive when you close the app |
| Environment | Shell lines run before MATLAB, e.g. `module load matlab/R2024b` |
| When it ends, run | Shell lines run on the server when the job ends, see [Notifications](#notifications) |

**Log file.** Leave the name empty to keep the log in the job's record. Otherwise it is saved in the folder you give (empty = working folder), and stays there when you remove the job. The name can use:

| Placeholder | Becomes |
|---|---|
| `{script}`, `{label}`, `{server}` | Name of the script, the label, the server |
| `{value}` | The sweep value, e.g. `4`; several are joined with `_` |
| `{sweep}` | Name and value, e.g. `EbN0dB=4`; several are joined with `_` |
| `{date}` | Start date and time, e.g. `20261105-143000` |
| `{id}` | The job's unique ID |

In a sweep, the values are added by themselves if the name has none of `{value}`, `{sweep}` and `{id}`.

## Sweeps

The example script [`ber_demo.m`](examples/ber_demo.m) simulates one Eb/N0 value, set by the variable `EbN0dB`. A sweep runs it once per value:

| Sweep | Values |
|---|---|
| `EbN0dB = 0:2:10` | 0, 2, 4, 6, 8, 10 |
| `EbN0dB = [0 4 8]` | 0, 4, 8 |
| `EbN0dB = [0:2 10]` | 0, 1, 2, 10 |
| `mod = {'QPSK', '16APSK'}` | two texts |
| `v = {[1 2], [3 4]}` | two vectors |
| `N = 100` | one value: it is simply set in every job |

For several variables, write one per line. Every combination becomes one job, up to 200: six values of one variable and two of another give 12 jobs.

Each job sets its values before your script starts, e.g. `EbN0dB = 4; run('…/ber_demo.m')`. In your script, set a default only if the variable does not exist, as `ber_demo.m` does: `if ~exist('EbN0dB', 'var'), EbN0dB = 4; end`.

A sweep is **one row** in the job list. Click its name (▸) to show its jobs. On this row:

- **Stop** stops all of its jobs.
- **Run again** starts the failed and stopped ones again, except those you already started again.
- **Edit & run…** opens the whole sweep with all its values.

## Queue

With **Max jobs at once**, further jobs wait on the server and start by themselves, oldest first, even while the app is closed. Only jobs launched from the dashboard are counted.

Select waiting jobs and use **Queue ▾** to move them, pause or resume them, or change their limit (0 = start now). A paused job lets the others pass. Changes take effect within 10 seconds.

**If you edit code while a job waits**, the job runs with your files as they are when it starts, and it is marked `⚠ code`. The app compares checksums of the `.m` and `.mlx` files next to the script (3 folder levels). Your code is not copied.

## Main window

**Servers.** One row each; click it to show only that server's jobs. An offline server is tried again every 30 seconds, and its running jobs are not affected.

**Job status**

| Status | Meaning |
|---|---|
| ⏸ queued #2 / paused | Waits in the queue; #1 starts next |
| ▶ running | CPU and memory include all of MATLAB's workers; 400 % ≈ 4 busy cores |
| ✔ finished | Ended with exit code 0 |
| ✖ failed | Ended with another exit code |
| ■ stopped | You stopped it |
| ? lost | Vanished without an exit code, e.g. after a server reboot |

**Job buttons**

| Button | Does |
|---|---|
| Stop ▾ | Ends MATLAB and everything it started. Use **Force kill** if that does not work |
| Run again | Same job, same settings |
| Edit & run… | Opens New job, filled in with this job |
| Watch | Shows the job in a terminal. In tmux, leave with Ctrl+B, then D |
| Download… | Copies a file or folder to your PC |
| Remove, Clean up… | Delete job records: the selected ones, or all older than some days. Your scripts, results and own log files stay |

Right-click a job for more, e.g. a terminal in its folder. The filter box searches label, script, command, folder, server and ID.

**All my MATLAB processes** also lists MATLAB processes that you started outside the app.

**Log.** The end of the log is loaded; *Log shown on open* in the settings sets how much. Click **⚠** or **✖** to jump to the next warning or error.

**Shortcuts.** The *Shortcuts* button lists all keys and lets you change them.

## Notifications

*Settings → Notifications* offers a pop-up on your desktop, and messages by Telegram, ntfy, Pushover, Discord, Slack, Mattermost, e-mail or your own command. The server sends these messages, so they arrive even while your PC is off. A failed job adds the last lines of its log.

1. Choose a service under **Send with:** and follow the steps shown.
2. Click **Send a test message**, then **Save**.

Tokens and passwords are kept in your settings file and in `~/.mrdash_jobs/.notify/` on each server, readable only by you.

**Your own command per job** goes in *New job → When it ends, run*, for example:

```bash
cp "$MRDASH_LOG" ~/all-logs/
```

| Variable | Contains |
|---|---|
| `$MRDASH_MESSAGE` | A one-line summary |
| `$MRDASH_STATUS` | `finished`, `failed` or `stopped` |
| `$MRDASH_EXIT`, `$MRDASH_RUNTIME` | Exit code; run time in seconds |
| `$MRDASH_LABEL`, `$MRDASH_ID` | The job's label and ID |
| `$MRDASH_HOST`, `$MRDASH_FOLDER`, `$MRDASH_LOG` | Server, working folder, log file |

The command may take up to 2 minutes. It does not run after *Force kill*.

## This PC

**Add this PC (no SSH)** in *Settings → Servers* runs jobs on your own computer, with the same features. It starts with one job at a time and `-singleCompThread`, to keep a laptop usable. You can change both in *New job*.

`mrdash --local` is a test mode with only this PC, in which no settings are saved.

## Server folders in your file manager

**Files** opens the server's folders in your file manager over `sftp://`. The server then appears in the file manager's sidebar. **Files ▾ → Unmount** removes it; quitting the app does too, unless you turn that off.

## General settings

| Setting | Meaning |
|---|---|
| Refresh every | How often the servers are asked (default 5 s) |
| Log shown on open | How much of a log is loaded (default 128 KB) |
| Terminal command | Empty = automatic, else e.g. `gnome-terminal --` |
| File manager command | Empty = automatic, else e.g. `nautilus --new-window` |
| Unmount the server folders … | When the app closes (default on) |
| Check for updates | Asks GitHub once a day for the newest version number. Nothing about you or your jobs is sent |

## Troubleshooting

**Installing**

| Problem | What to do |
|---|---|
| `Unsupported file` from `apt` | The terminal is not in the folder with the downloaded file: use `cd` first |
| `apt` cannot find `python3-pyside6…` | Your system is too old for the `.deb`: use the `.tar.gz` |
| `apt` says the download was done *unsandboxed* | Harmless |
| `install.sh` cannot download Qt | It needs internet access the first time (about 100 MB) |
| `install.sh` says the app is already installed from the `.deb` | Use only one of the two |
| `Missing python3-venv` | `sudo apt install python3-venv` |
| `mrdash: command not found` after `install.sh` | Open a new terminal |
| Qt error at the start on X11 | `sudo apt install libxcb-cursor0` |

To check a download, put `SHA256SUMS` from the Releases page next to it and run `sha256sum -c --ignore-missing SHA256SUMS`.

**Using the app**

| Problem | What to do |
|---|---|
| *SSH refused the login* | *Settings → Servers → Set up key login…*. If your key has a passphrase, run `ssh-add` |
| *Host key is not trusted yet* | *Settings → Servers → Test connection*, and answer the question |
| *Host name not found*, timeouts | Connect to the VPN, or check the host |
| *MATLAB not found on the server* | *New job → MATLAB & job options → Detect*, or type the full path |
| The script ignores the sweep value | The script sets the variable itself, see [Sweeps](#sweeps) |
| A job stays *queued* | The limit *Max jobs at once* is reached |
| Jobs die when you disconnect | The server ends your processes at logout. Ask the admin, or try `loginctl enable-linger` on the server |
| *Watch* or *Files* does nothing | Set the terminal or file manager command in *Settings → General* |
| Something else | *Help → Copy diagnostics*, and send it with a description |

## How it works

The app uses your normal `ssh`, with one shared connection per server, and sends small bash scripts over it. Each job has a folder `~/.mrdash_jobs/<id>/` on its server with the script that runs it (`run.sh`), its log and its settings.

If several servers share one home folder (NFS), each one lists only the jobs it runs itself.

**Files on your PC**

| Path | Contents |
|---|---|
| `~/.config/mrdash/config.json` | Your settings |
| `~/.config/mrdash/config.json.bak` | Your settings as they were before the last update |
| `~/.config/mrdash/window.conf` | Window size and layout |
| `~/.cache/mrdash/mrdash.log` | The app's own log |

The folder for the job records can be changed per server with `jobs_dir` in `config.json`.

**Running the tests** needs no server and no MATLAB. In the folder of the source code:

```bash
sudo apt install python3-pyside6.qttest        # for the window tests, else they are skipped
python3 -m unittest discover -s tests -v
```
