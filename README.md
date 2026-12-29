<img src="mrdash_icon.svg" alt="App icon" width="110">

# MATLAB Remote Dashboard

[![Latest release](https://img.shields.io/github/v/release/nirmalguru/matlab-remote-dashboard?label=release&color=blue)](https://github.com/nirmalguru/matlab-remote-dashboard/releases/latest)
[![Tests](https://img.shields.io/github/actions/workflow/status/nirmalguru/matlab-remote-dashboard/tests.yml?branch=main&label=tests)](https://github.com/nirmalguru/matlab-remote-dashboard/actions/workflows/tests.yml)
[![MIT licence](https://img.shields.io/github/license/nirmalguru/matlab-remote-dashboard?color=yellow)](https://github.com/nirmalguru/matlab-remote-dashboard/blob/main/LICENSE.txt)
[![Python 3.10 or newer](https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Runs on Linux](https://img.shields.io/badge/platform-Linux-555?logo=linux&logoColor=white)](https://github.com/nirmalguru/matlab-remote-dashboard#install)

A Linux desktop app to **launch, watch and stop MATLAB jobs on remote servers** over SSH.

![main window](screenshot.png)

## Features

- **Jobs keep running** when you close the app, suspend your laptop or lose the connection.
- **Several servers in one window**, with CPU, memory, disk, GPUs and your jobs. Your own PC can be one of them.
- **Live logs**, with MATLAB's warnings and errors counted and coloured.
- **Parameter sweeps**: `example_sweep_variable1 = 1:5` and `example_sweep_variable2 = [25 50]` start ten jobs, one per combination.
- **Job queue**: limit how many jobs run at once; the others wait on the server and start by themselves.
- **Notifications** on your desktop, or by Telegram, ntfy, e-mail and more, even while the app is closed.
- **Upload scripts and download results** without leaving the app.
- **Nothing to install on the servers**: they only need MATLAB and SSH.

## Install

### Ubuntu 26.04 or newer (`.deb`)

1. Download `mrdash_1.0.1_all.deb` from the [Releases page](https://github.com/nirmalguru/matlab-remote-dashboard/releases/latest).
2. Open a terminal in the folder with the downloaded file, for example:

   ```bash
   cd ~/Downloads
   ```

3. Install it:

   ```bash
   sudo apt install ./mrdash_1.0.1_all.deb
   ```

4. Open **MATLAB Remote Dashboard** from your applications menu, or type `mrdash`.

### Other Linux systems, or without `sudo` (`.tar.gz`)

1. Download `mrdash-1.0.1.tar.gz` from the [Releases page](https://github.com/nirmalguru/matlab-remote-dashboard/releases/latest).
2. Unpack and install it:

   ```bash
   cd ~/Downloads
   tar xzf mrdash-1.0.1.tar.gz
   bash mrdash-1.0.1/install.sh
   ```

3. Open **MATLAB Remote Dashboard** from your applications menu.

Problems? See [Troubleshooting](GUIDE.md#troubleshooting).

## Get started

**1. Add a server**

1. Click **+ Add a server**. (MATLAB is on this computer? Click **Add this PC** instead.)
2. Fill in **Host** (e.g. `node1.example.org`) and **User**.
3. Click **Set up key login…** and enter your server password once. It is not stored.
4. Click **Test connection & detect MATLAB**, then **Save**.

**2. Run a job**

1. Click **New job**.
2. Choose a `.m` file on the server, or upload one from your PC.
3. Click **Launch**. The job appears in the list; click it to follow its log.

**3. Run a sweep**

1. Click **New job**, choose your script, and type in **Sweep**: `EbN0dB = 0:2:10`
2. Under **MATLAB & job options**, set **Max jobs at once** to `3`.
3. Click **Launch 6 jobs**. Three run and three wait.

Your script should set the variable only if the sweep did not:

```matlab
if ~exist('EbN0dB', 'var'), EbN0dB = 4; end
```

To try this, upload the [examples](examples/) folder and run `ber_demo.m`.

## Update

The app tells you when a new version is available. Download the new file and install it the same way. Your settings and running jobs are not affected.

## Uninstall

| Installed with | Command |
|---|---|
| `.deb` | `sudo apt remove mrdash` |
| `.tar.gz` | `bash mrdash-1.0.1/install.sh --uninstall` |

Your settings stay in `~/.config/mrdash`, and the job records on each server in `~/.mrdash_jobs`. Delete these folders if you want everything gone.

## More

- [User guide](GUIDE.md): every option, notifications, troubleshooting and how it works
- [Changes](CHANGELOG.md) in each version
- [MIT licence](LICENSE.txt)

MATLAB is a registered trademark of The MathWorks, Inc. This is an independent project, not affiliated with or endorsed by MathWorks. You need your own MATLAB licence.
