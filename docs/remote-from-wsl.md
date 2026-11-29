[← Use your agents from another computer](remote.md)

# From Windows with WSL

[🧭 Once for each new computer](#-once-for-each-new-computer) · [🐑 Add each host to herdr](#-add-each-host-to-herdr) · [📅 Every time](#-every-time)

For a computer with Windows and WSL (NAT networking, the default) that reaches a host over SSH; herdr on this computer then shows the host in its sidebar. What the host needs: [What the host needs](remote.md#-what-the-host-needs). Linux, a Mac or mirrored networking: [From Linux](remote-from-linux.md).

Below, `<host>` is any short name you choose for the host, and `<user>` your user name there. The port is 2222; change it if yours differs. You need one device that can already reach the host, for step 4.

**Two computers, and where each step runs.** *This computer* is the one you connect **from** (for example your laptop). *The host* is the work computer you connect **to**. Every step below starts with 📍 and the computer it runs on:

| Mark | Run it on |
| --- | --- |
| 📍 **This computer, Windows** | the computer you connect from, in Windows (not in WSL) |
| 📍 **This computer, WSL** | the computer you connect from: open PowerShell, type `wsl` |
| 📍 **The host, WSL** | the work computer you connect to: sit at it, use a remote desktop session, or `ssh` in from a device that already can |

## 🧭 Once for each new computer

1. 📍 **This computer, Windows.** Install [Tailscale](https://tailscale.com/download) and sign in to the same account as the host. Install it on Windows only, not in WSL.
2. 📍 **This computer, WSL.** Open PowerShell and type `wsl`. Make a key, and set a passphrase when it asks:

   ```bash
   ssh-keygen -t ed25519
   ```

3. 📍 **This computer, WSL.** Print the public half, and copy that one line. Share only this file, the one ending in `.pub`:

   ```bash
   cat ~/.ssh/id_ed25519.pub
   ```

4. 📍 **The host, WSL.** Add that line to the host's list of allowed keys. The host takes no passwords, so this computer cannot do it for itself: get to the host another way (sit at it, a remote desktop session, or `ssh` from a device that already can), then run there:

   ```bash
   echo '<the line you copied>' >> ~/.ssh/authorized_keys
   chmod 600 ~/.ssh/authorized_keys
   ```

   For a second host, do this step on that host too.

5. 📍 **This computer, WSL.** Tell SSH about the host. For `<address>`, run `tailscale status` in PowerShell on this computer and take the host's 100.x address; the block and what each line is for are in [remote.md](remote.md#-tell-ssh-about-each-host). Without `User`, it uses your user name on this computer, which may not be the one on the host. For a second host, add a second `Host` block.

6. 📍 **This computer, WSL.** Connect once. It asks whether to trust the host and shows a fingerprint. Before you answer `yes`, compare it with what 📍 **the host** prints for `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`. If they differ, answer `no`:

   ```bash
   ssh <host> true
   ```

   It should end with no error.

## 🐑 Add each host to herdr

All of this runs 📍 **on this computer, WSL**, the one you connect from; nothing runs on the host. Once `ssh <host> true` works (step 6), herdr on this computer can keep the host as a saved machine and show it in its sidebar. This was written for herdr 0.9.5; `herdr machine --help` shows what yours has.

1. Add the host. `<host>` is the name of its `Host` entry; `--label` sets the name shown in herdr's sidebar, and without it that is the host's name:

   ```bash
   herdr machine add <host> --label <name>
   ```

   It prepares herdr on the host and saves the machine.

2. Check it. `herdr machine list` lists the saved machines; `herdr machine status` checks them without asking you to sign in, and `herdr machine status <name>` checks one.
3. When a machine does not connect, sign in to it in this terminal; it may ask for your key's passphrase, and then checks that the machine connects:

   ```bash
   herdr machine reconnect <name>
   ```

To take a host out: `herdr machine remove <id>`. `herdr machine rename`, `disable` and `enable` change a saved machine; each has its own `--help`.

## 📅 Every time

1. 📍 **This computer, Windows.** Tailscale on.
2. 📍 **This computer, WSL.** Run `herdr`. The hosts are in the sidebar: click one, or press `ctrl+b w`, move with Up/Down and press Enter. **Local** is this computer.
3. Close herdr when you are done; the agents on the hosts keep running. Never `herdr server stop`: it ends every pane.
