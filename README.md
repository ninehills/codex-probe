# codex-probe

一个零外部依赖（仅依赖 Python 标准库）的 Codex 服务端状态自测脚本。

通过向 Codex Responses API 发送两个最小请求（纯文本 + 音频 Base64），检查社区讨论的常见异常信号：

1. **服务端返回的 `response.top_p`**：正常通常为 `1.0`；若偏离为 `0.98` 等值则标记为疑似降智。
2. **音频输入支持 (`input_audio`)**：在内存中生成一段 0.5 秒 WAV 音频（440Hz→880Hz 双音）以 Base64 `data:audio/wav;base64,...` 发送，检测服务端是否正常接受并识别音频。

> **说明**：`top_p` 与音频支持检测均来自社区自测经验，结果仅供参考，不代表官方状态声明。本脚本默认只读取本机 `~/.codex/auth.json` 中的登录凭证发往官方接口，不会输出或上传任何密钥信息。

## 环境要求

- Python 3.9+（仅使用标准库，无需 `pip install`）
- 本机已登录 Codex CLI（存在 `~/.codex/auth.json`）

## 使用方法

```bash
# 默认请求 gpt-6.3-astra (reasoning effort = low) + 内置 0.5s WAV
python3 codex_probe.py

# 指定 reasoning effort 或模型
python3 codex_probe.py --effort xhigh
python3 codex_probe.py --model gpt-6.3-astra

# 使用自定义本地音频文件 (.wav / .mp3 / .m4a / .ogg / .webm)
python3 codex_probe.py --audio /path/to/sample.wav

# 输出原始 JSON（便于脚本集成或定时监控）
python3 codex_probe.py --json

# 禁用/强制终端配色
python3 codex_probe.py --no-color
python3 codex_probe.py --color
```

### 全部参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--model` | `gpt-6.3-astra` | 目标模型名称 |
| `--effort` | `low` | `reasoning.effort` 档位 |
| `--endpoint` | `https://chatgpt.com/backend-api/codex/responses` | Responses API 地址 |
| `--auth` | `~/.codex/auth.json` | Codex 凭证文件路径 |
| `--audio` | 内置生成 0.5s WAV | 自定义音频文件路径 |
| `--timeout` | `30` | 单次请求超时秒数 |
| `--json` | `false` | 输出原始 JSON 结果 |
| `--no-color` / `--color` | 自动检测 TTY | 控制 ANSI 终端配色 |

## 输出示例

```text
╭─ Codex 自测报告 ─────────────────────────────────────────────────────╮
│ 时间 2026-12-23 22:40:58    模型 gpt-6.3-astra (low)                 │
│ 账号 plan=prolite · limit=premium · 周额度已用=29% · 节点=LAX        │
├──────────────────────────────────────────────────────────────────────┤
│ [1] 文本探针 (Text)  ✓ PASS  HTTP 200 · 2910 ms                      │
│     top_p  1.0 (正常)   temp 1.0   tier default                      │
│     用量   in=15 out=6 total=21                                      │
│     回复   OK.                                                       │
│                                                                      │
│ [2] 音频探针 (Audio Base64)  ✓ PASS  HTTP 200 · 3518 ms              │
│     载荷   builtin wav 0.5s (16044 B)                                │
│     top_p  1.0 (正常)   temp 1.0   tier default                      │
│     用量   in=54 out=13 total=67                                     │
│     回复   A short, high-pitched electronic beep.                    │
├──────────────────────────────────────────────────────────────────────┤
│ ● 结论  正常（top_p=1.0 且音频输入受支持）                           │
╰──────────────────────────────────────────────────────────────────────╯
```

## 退出码

- `0`：`top_p == 1.0` 且音频输入正常
- `1`：疑似降智（`top_p` 偏离或音频被拒）或请求失败
- `2`：本地初始化失败（如找不到 `auth.json`）

## Codex 新会话自动探针（Hook）

通过 `SessionStart`（`matcher = startup`，`async: true`）在新建会话时后台执行探针，不阻塞启动。**结果正常时保持静默**，仅在疑似降智或检测异常（含缓存结果）时通过系统通知（macOS `osascript` / Linux `notify-send`）发送极简提示（`疑似降智` / `检测异常` 或 `沿用:疑似降智` / `沿用:检测异常`）。Hook 模式依赖 POSIX `fcntl`，支持 macOS 与 Linux：

- 锁文件默认 `${CODEX_HOME:-~/.codex}/codex-probe.lock`（可用 `--lock-file` 指定）；无锁或过期时后台重测并写回结果，未过期则跳过并沿用上次结果。
- 正常/降智结果默认缓存 **12 小时**（可用 `--lock-ttl <秒>` 调整），检测异常仅缓存 **5 分钟**，未完成的运行锁超过 `2 × timeout + 60` 秒自动回收；删锁 `rm ~/.codex/codex-probe.lock` 可立即重测。

```bash
./install.sh                                      # 安装并自动写入 Codex hook 信任（幂等，保留已有 hook）
./install.sh -- --model gpt-6.3-astra --lock-ttl 21600 # 透传探针参数
./install.sh --uninstall                          # 卸载 hook、脚本与信任条目
python3 -m unittest discover -s tests -v          # 运行测试
```

## License

[MIT](./LICENSE)
