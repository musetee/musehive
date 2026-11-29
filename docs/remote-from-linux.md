[← Use your agents from another computer](remote.md)

# From Linux or a Mac

[🧭 Once for each new computer](#-once-for-each-new-computer) · [📅 Every time](#-every-time)

For a computer that runs Linux or macOS, or Windows with WSL in mirrored networking: herdr on it shows each host in its sidebar, over SSH. On Debian, Tailscale and herdr are both installed on the computer itself (the commands below). The difference from [WSL](remote-from-wsl.md): every step runs in one terminal here. What the host needs: [What the host needs](remote.md#-what-the-host-needs).

Below, `<host>` is any short name you choose for the host, and `<user>` your user name there. Every step runs 📍 **on this computer**, except step 4, which runs 📍 **on the host, WSL** (sit at it, a remote desktop session, or `ssh` from a device that already can). Written for Debian; on a Mac, install Tailscale and herdr as their pages say for macOS (not tried on a Mac).

## 🧭 Once for each new computer

1. Install [Tailscale](https://tailscale.com/download) and sign in to the same account as the hosts. On Debian it prints a sign-in link to open in a browser:

   ```bash
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up
   ```

2. Install [herdr](https://github.com/herdrdev/herdr#install), then check it with `herdr --version`:

   ```bash
   curl -fsSL https://herdr.dev/install.sh | sh
   ```

   The versions here and on the hosts need not match; herdr agrees on one when it connects.

3. Make a key, set a passphrase when it asks, and print the public half. Copy that one line; share only this file, the one ending in `.pub`:

   ```bash
   ssh-keygen -t ed25519
   cat ~/.ssh/id_ed25519.pub
   ```

4. 📍 **The host, WSL.** The host takes no passwords, so this computer cannot add its key itself. On each host, run:

   ```bash
   echo '<the line you copied>' >> ~/.ssh/authorized_keys
   chmod 600 ~/.ssh/authorized_keys
   ```

5. Tell SSH about each host, one `Host` block each. For `<address>`, run `tailscale status` here and take the host's 100.x address; the block and what each line is for are in [remote.md](remote.md#-tell-ssh-about-each-host).

6. Connect once to each host. It asks whether to trust the host and shows a fingerprint. Before you answer `yes`, compare it with what 📍 **the host** prints for `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`. If they differ, answer `no`:

   ```bash
   ssh <host> true
   ```

   It should end with no error.

7. Add each host to herdr. `--label` sets the name in herdr's sidebar:

   ```bash
   herdr machine add <host> --label <name>
   ```

   It finds the sessions running on the host and lets you pick one: pick the one your agents run in. If it asks whether to replace the herdr server running there, answer No (the default): replacing it ends every pane.

8. Check: `herdr machine list` lists the hosts, and `herdr machine status` says they connect.

Two hosts, e.g. gpu-box and storage-box: steps 4–8 once for each.

## 📅 Every time

1. Run `herdr`. The hosts are in the sidebar: click one, or press `ctrl+b w`, move with Up/Down and press Enter. **Local** is this computer.
2. A host shows **Attention**: run `herdr machine reconnect <name>` and type your key's passphrase.
3. Close herdr when you are done; the agents on the hosts keep running. Never `herdr server stop`: it ends every pane.
