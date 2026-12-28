# Changes

Version numbers are `major.minor.patch`: *patch* = fixes only, *minor* = new features,
*major* = something you use may work differently.

## 1.0.1

Clearer texts; the app works the same as 1.0.0.

- The sweep examples in *New job* and in the help use `EbN0dB`, the variable of the example script
  `ber_demo.m`.
- The user guide explains sweeps with the same script, and the README is shorter.

## 1.0.0 - first release

MATLAB Remote Dashboard is a Linux desktop app to launch, watch and stop MATLAB jobs on remote
servers over SSH. Nothing is installed on the servers.

**Servers**

- Several servers in one window, with CPU, load, memory, disk, GPUs and your jobs.
- Your own computer as a server (**Add this PC**), without SSH.
- Guided SSH setup: creates a key, asks you to trust the server, and finds MATLAB.

**Jobs**

- Jobs keep running when you close the app, suspend the laptop or lose the connection.
- Live status, CPU, memory, run time, exit code and log, with warnings and errors counted and coloured.
- Stop, run again, or *Edit & run* with the job's own settings.
- Parameter sweeps over one or more variables, shown as one row in the job list.
- A job queue on the server: limit the jobs at once, and reorder, pause or resume the waiting ones.
- A warning when code was edited while its job waited in the queue.
- Your own log file names, uploads, downloads, and server folders in your file manager.

**Notifications and settings**

- Desktop notifications, and messages from the server by Telegram, ntfy, Pushover, Discord, Slack,
  e-mail or your own command, even while the app is closed.
- MATLAB version, flags, priority and other job options are remembered per server.
- Keyboard shortcuts you can change.

**Installing**

- A `.deb` for Ubuntu and Debian, and a `.tar.gz` with `install.sh` for any Linux.
- The app tells you when a newer version is available (can be turned off in *Settings → General*).
