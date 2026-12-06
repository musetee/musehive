---
name: hive-up
description: 一键幂等拉起只读蜂巢与蜂后上岗：给当前蜂后戴王冠、拉起/复用 127.0.0.1:8766 只读蜂巢、挂载 Windows Tailscale Serve，并用真探针验通后返回手机/iPad 固定网址。用于“开蜂巢”“蜂后上岗”“hive-up”“起远程蜂巢”。
---

# hive-up

薄入口：逻辑全在本仓脚本 `scripts/hive_up.py`（单一事实源），本技能只负责定位并运行它。

## 运行

脚本相对本技能目录定位（技能可能是软链，先解析真实路径）：

```bash
python3 "$(dirname "$(realpath <本 SKILL.md 路径>)")/../../scripts/hive_up.py" --json
```

等价做法：先 `realpath` 软链找到仓库根，再 `python3 <repo>/scripts/hive_up.py --json`。不要硬编码任何个人绝对路径。

## 身份与分蜂后

- `--whoami`：只读自检，先查总蜂后 `queen.json`（`是蜂后(总蜂后)`），再查 `subqueens.json`（`是分蜂后(<project>)`），都不是退出码 1。
- `--subqueen <project> [--name <label>] [--model <model>]`：给当前窗口领分蜂后腰牌（按 Herdr pane，无 Herdr 时按 pid），绝不改 `queen.json`、不起服务；`--retire-subqueen` 交班时只撤自己的腰牌。

## 解读 `--json`

- `ok`：探针是否全部通过；`false` 时读 `probe.failed` 如实汇报。
- `remote_url`：手机/iPad 固定网址，原样交给用户；`local_url`：本机地址。
- `queen_crowned`：当前蜂后是否已戴王冠。
- `tailscale == "needs_action"`：把脚本给出的提示原样转告用户，由用户本人登录或点授权；不要替用户登录、授权或绕过。

## 安全红线

- 只绑 `127.0.0.1`；绝不用 `0.0.0.0`，绝不用 `tailscale funnel`（只用 `tailscale serve`）。
- 绝不开远程写操作；蜂巢保持只读。
