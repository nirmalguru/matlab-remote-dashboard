---
title: MATLAB Remote Dashboard
---

[![Latest release](https://img.shields.io/github/v/release/nirmalguru/matlab-remote-dashboard?label=release&color=blue)](https://github.com/nirmalguru/matlab-remote-dashboard/releases/latest)
[![Tests](https://img.shields.io/github/actions/workflow/status/nirmalguru/matlab-remote-dashboard/tests.yml?branch=main&label=tests)](https://github.com/nirmalguru/matlab-remote-dashboard/actions/workflows/tests.yml)
[![MIT licence](https://img.shields.io/github/license/nirmalguru/matlab-remote-dashboard?color=yellow)](https://github.com/nirmalguru/matlab-remote-dashboard/blob/main/LICENSE.txt)
[![Python 3.10 or newer](https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Runs on Linux](https://img.shields.io/badge/platform-Linux-555?logo=linux&logoColor=white)](https://github.com/nirmalguru/matlab-remote-dashboard#install)

You start a long simulation on the lab server and close your laptop. Later you wonder: is it still running? Did one of the twelve jobs crash? Which log belongs to which parameter value?

MATLAB Remote Dashboard answers these questions in one window. It is a free Linux desktop app that starts MATLAB jobs on your servers over SSH, shows how they are doing, and lets you stop them, repeat them and collect their results.

[Download the latest version](https://github.com/nirmalguru/matlab-remote-dashboard/releases/latest) · [Install](#install) · [User guide](https://github.com/nirmalguru/matlab-remote-dashboard/blob/main/GUIDE.md)

![The main window: three servers at the top, the list of jobs in the middle, and the log of the selected job at the bottom](images/overview.png)

At the top are your servers and how busy they are, in the middle your jobs, and at the bottom the log of the job you selected.

## What it does for you

- **Jobs survive your laptop.** They run on the server, so you can close the app, suspend your PC or lose the connection.
- **One line starts a parameter sweep.** `EbN0dB = 0:2:10` becomes six jobs, one per value.
- **Shared servers stay usable.** Limit how many of your jobs run at once. The others wait on the server and start by themselves, and all of them run at low priority unless you change it.
- **Problems are easy to see.** MATLAB's warnings and errors are counted and coloured in the log.
- **You hear when a job ends.** A pop-up on your desktop, or a message by Telegram, ntfy or e-mail that arrives even while your PC is off.

## Example: a bit error rate curve in six jobs

The app comes with a small simulation, [`ber_demo.m`](https://github.com/nirmalguru/matlab-remote-dashboard/blob/main/examples/ber_demo.m). It sends five million BPSK symbols through a noisy channel, counts the bit errors for one Eb/N0 value, and saves the result. To draw a curve, we need it for several values.

### 1. Prepare the script

A sweep sets the variable before your script starts. The script should therefore set its own value only if there is none yet:

```matlab
if ~exist('EbN0dB', 'var')
    EbN0dB = 4;       % used when you run the script on its own
end
```

Each job should also save to its own file, or the jobs overwrite each other's results:

```matlab
save(sprintf('results/ber_%g.mat', EbN0dB), 'EbN0dB', 'ber', 'theory', 'nbits');
```

`ber_demo.m` already does both. In your own scripts, these are usually the only two changes you need.

### 2. Launch the sweep

1. Download the [two example files](https://github.com/nirmalguru/matlab-remote-dashboard/tree/main/examples) into a folder on your PC. If you installed the `.deb`, you already have them in `/usr/share/mrdash/examples`.
2. In the app, click **New job**, then **Upload from this PC**, and choose the whole folder. When it is on the server, select `ber_demo.m`.
3. In **Sweep**, type `EbN0dB = 0:2:10`.
4. Open **MATLAB & job options** and set **Max jobs at once** to `3`.
5. Click **Launch 6 jobs**.

![The New job window with the script ber_demo.m, the sweep EbN0dB = 0:2:10 and at most 3 jobs at once](images/new-job.png)

### 3. Watch it run

The sweep is one row in the job list. Click its name to see the jobs inside. Three run at a time, and each time one ends, the next one starts. Click a job to read its log.

![The sweep opened in the job list: three jobs finished, three running, and the log of the job for 4 dB](images/sweep.png)

This example takes only seconds per job, most of it for starting MATLAB. With simulations that run for hours, you would now close the app and go home.

### 4. Plot the result

When all six jobs are finished, start `plot_ber.m` from the same folder as a normal job, with **Sweep** empty. It collects the six files and saves the plot. Then click **Download…** to copy the `results` folder to your PC.

![Bit error rate over Eb/N0 from 0 to 10 dB: the simulated points lie on the theoretical curve, and slightly below it at 10 dB](images/ber_curve.png)

The simulation follows the theory. At 10 dB it is slightly off because only 16 of the five million bits were wrong. More bits would fix that, and that is when a server becomes useful.

## How it works

The app uses the `ssh` program and the login you already have. It sends small shell scripts to the server, which start MATLAB and write down what happens in the folder `~/.mrdash_jobs`. There is **nothing to install on the server** and no service running there.

This is also why jobs don't depend on the app: when you open it again, it reads that folder and shows you where everything stands.

## Is it for you?

| You need | Notes |
|---|---|
| A PC with Linux | Tested on Ubuntu 26.04. There is no version for Windows or macOS |
| A Linux server that you reach over SSH | Or none: the app can also run jobs on your own PC |
| MATLAB on the server, with your own licence | R2019a or newer is best; older versions work with one option changed |

If your cluster uses a scheduler such as Slurm, use that instead: this app starts MATLAB directly and does not submit jobs to a scheduler.

## Install

On Ubuntu 26.04 or newer:

1. Download the `.deb` file from the [latest release](https://github.com/nirmalguru/matlab-remote-dashboard/releases/latest).
2. Open a terminal in the folder with the file and install it, with the version number from your file's name:

   ```bash
   cd ~/Downloads
   sudo apt install ./mrdash_VERSION_all.deb
   ```

3. Open **MATLAB Remote Dashboard** from your applications menu and click **+ Add a server**.

For other Linux systems, or without `sudo`, use the `.tar.gz` file as described in the [README](https://github.com/nirmalguru/matlab-remote-dashboard#install).

## Questions and problems

The [user guide](https://github.com/nirmalguru/matlab-remote-dashboard/blob/main/GUIDE.md) explains every option and has a [troubleshooting section](https://github.com/nirmalguru/matlab-remote-dashboard/blob/main/GUIDE.md#troubleshooting). If something doesn't work or you miss a feature, please [open an issue](https://github.com/nirmalguru/matlab-remote-dashboard/issues).

The app is open source under the [MIT licence](https://github.com/nirmalguru/matlab-remote-dashboard/blob/main/LICENSE.txt).

*MATLAB is a registered trademark of The MathWorks, Inc. This is an independent project, not affiliated with or endorsed by MathWorks.*
