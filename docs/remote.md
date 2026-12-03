[← README](../README.md)

# Use your agents from another computer

[🧭 Which page](#-which-page) · [🏠 What the host needs](#-what-the-host-needs) · [🔑 Tell SSH about each host](#-tell-ssh-about-each-host) · [📱 iPad or phone: the herdr panes](#-ipad-or-phone-the-herdr-panes) · [🌐 Where Tailscale goes, and why not in WSL](#-where-tailscale-goes-and-why-not-in-wsl)

The host is the computer that runs your agents; you reach it over your own [Tailscale](https://tailscale.com) network, so nothing is open to the internet. Which steps you follow depends on the computer or device you connect **from**.

## 🧭 Which page

| You connect from | Way | Page |
| --- | --- | --- |
| Windows with WSL (NAT networking, the default: `wslinfo --networking-mode` says `nat`) | SSH, then `herdr machine add` | [From WSL](remote-from-wsl.md) |
| Linux (e.g. Debian), a Mac, or WSL with mirrored networking | SSH, then `herdr machine add` | [From Linux](remote-from-linux.md) |
| An iPad or phone, in Termius | SSH, then `herdr` | [below](#-ipad-or-phone-the-herdr-panes) |

## 🏠 What the host needs

- **SSH** that takes keys only, on `127.0.0.1:2222`: in your `musehive` checkout, run `bash scripts/ssh-host.sh 2222` in your terminal (it asks for `sudo`).
- **herdr status hooks (optional)**: run `bash scripts/herdr-hooks.sh` in your `musehive` checkout to wire pane status updates.
- **Tailscale** on the host's Windows, passing port 2222 on to your Tailscale network only (PowerShell: `tailscale serve --bg --tcp=2222 tcp://localhost:2222`). Why on Windows: [below](#-where-tailscale-goes-and-why-not-in-wsl).
- **herdr** with the agents running in it. `herdr machine add` can also install it on the host.

`<address>` on these pages is the host's Tailscale address: `tailscale ip -4` in PowerShell on the host.

## 🔑 Tell SSH about each host

On the computer you connect from, one `Host` block per host in `~/.ssh/config` (create the folder first with `mkdir -p ~/.ssh`). The pages for [WSL](remote-from-wsl.md) and [Linux or a Mac](remote-from-linux.md) give the steps around it:

```bash
cat >> ~/.ssh/config <<'END'
Host <host>
    HostName <address>
    Port 2222
    User <user>
END
```

Keep all three lines. Without `Port 2222`, ssh tries port 22 and says `port 22: Connection refused`. Without `User`, it uses your user name on the computer you connect from.

## 📱 iPad or phone: the herdr panes

To watch the agents and answer an approval prompt without sitting at a computer. What it takes is any terminal that reaches the host over SSH (port 2222); in it, `herdr` attaches to the session that is already running, with every pane. The Herdr desktop app is not needed. Tested 2026-11-14 with herdr 0.9.5, from the free Termius app (smoother; recommended) and from the Herdr iPad app.

A phone uses these same steps in Termius. There is no voice input on the phone.

**Why the Herdr app alone shows nothing:** the Herdr iPhone/iPad app talks to herdr-core, not to the herdr you run in the terminal (herdr.dev/mobile: "Herdr TUI isn't supported"). Agents started in terminal herdr do not appear in its list.

**Once for each host** (any SSH app, e.g. Blink Shell or Termius, needs only steps 1 and 2):

1. 📍 **iPad.** Tailscale on. In the app, add the host: its 100.x address, port 2222, your user name there. The app shows its public key line.
2. 📍 **Host, WSL.** Put that line into `~/.ssh/authorized_keys` (`chmod 600`); the Herdr app shows the command for it.
3. 📍 **Host, WSL** (Herdr app only). It needs herdr-core, and its app cannot open a terminal by itself, so start one here that stays:

   ```bash
   curl -fsSL https://releases.herdr.dev/core/install.sh | sh
   cd ~ && hc run --bg --no-parent --keep --name ipad
   ```

   herdr-core goes to `~/.local/bin/herdr-core` (and `hc`); it does not touch terminal herdr. `--keep` puts a new shell in place if you exit.

**Every time:** Tailscale on; open the host's terminal (`ipad` in the Herdr app); type `herdr`. Close the app when done; the agents keep running. Never `herdr server stop`: it ends every pane. To remove the terminal: `hc kill ipad` on the host.

## 🌐 Where Tailscale goes, and why not in WSL

Decided 2026-11-11, after both ways in were working on two hosts.

| Way | Fits | Why | Used here |
| --- | --- | --- | --- |
| **Tailscale on Windows only, forwarded into WSL** (the way on these pages) | WSL on a Windows computer, whose services other devices must reach | One Tailscale layer; WSL's network is left as it is. A problem is in one of two places: the forward on Windows, or the service in WSL | yes: both work computers |
| **One Tailscale on each device** | Each device is its own system with its own network card: a Linux server, a Mac, a phone, a home computer | Each joins the tailnet directly, with nothing nested in software: how Tailscale is meant to be used | yes: phone, home computer, the Windows of each work computer |
| **A second Tailscale inside WSL** | Only when Windows' Tailscale cannot be used, for example on a Windows computer several people share where another user holds Tailscale (seen: `Tailscale already in use by …`) and you cannot change Windows | WSL's packets go out wrapped in Windows' network, and both sides want DNS and routes: see the table below. It may work, but a fault is hard to place | no |
| **`ProxyJump` for one `Host` in `~/.ssh/config`** | A machine that accepts only a certain network, reached through a machine inside it (for example a cluster that accepts only the university network, reached through a work computer) | The nesting is in SSH, not in network cards or routes; `ssh -v <host>` shows which hop stops | not yet; not tried |

In short: one Tailscale per real system; WSL goes with the Windows it runs on; a jump host only for a machine you cannot reach directly.

### What a Tailscale inside WSL would have to deal with

| Layer of WSL | As it is now | With a Tailscale inside WSL |
| --- | --- | --- |
| Networking mode | NAT, the default: WSL sits in a virtual network (172.x) and goes out through Windows | Mirrored mode has quite different rules; Tailscale behaves differently in each, so each needs looking up |
| DNS | Windows writes WSL's `/etc/resolv.conf`; newer versions also tunnel DNS | Tailscale's MagicDNS writes the same file, and each may overwrite the other |
| Routes | WSL's traffic to 100.x goes through Windows, and Windows' Tailscale | WSL's Tailscale takes 100.x too: two ways to the same addresses |
| Outside | the institute network, a VPN you may turn on | one more layer, which makes it harder still to tell which layer a fault is in |

## 📱 iPad or phone: read-only hive cockpit (Tailscale Serve)

**One-line shortcut:** `python3 scripts/hive_up.py` (crowns the queen, starts 8766, sets up Tailscale Serve, probes it end to end).

A fixed-address, strictly read-only view of the swarm roster for a phone or iPad. The page still listens on `127.0.0.1` only; Tailscale Serve carries it onto your private tailnet.

1. **Host (WSL):** start the read-only mode on a fixed port. It never drifts to another port; if 8766 is taken it stops with an error.

   ```bash
   python3 wizard.py --remote-readonly --port 8766 --no-open
   ```

2. **Host (Windows PowerShell):** forward it to the tailnet.

   ```powershell
   tailscale serve --bg --https=8766 http://127.0.0.1:8766
   tailscale serve status
   tailscale serve --https=8766 off   # to close it
   ```

3. **Phone / iPad:** install Tailscale, sign in to the same account, open `https://<machine>.<tailnet>.ts.net:8766/`. Bookmark it or "Add to Home Screen". The address stays the same after the service restarts. Use `--allow-host <name>` if you reach it under another name.

4. **Safety:** reachable only on your Tailscale private network; purely read-only (every POST and plugin expansion is refused with 403, no token is put in the page); never use `tailscale funnel`; no public port is opened.

To run it as a one-step skill, symlink this repo's `skills/hive-up` into a client skills folder, e.g. `ln -sT "$PWD/skills/hive-up" ~/.claude/skills/hive-up`.
