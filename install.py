#!/usr/bin/env python3
"""Install or uninstall the codex-probe SessionStart hook."""
from __future__ import annotations

import argparse, json, os, selectors, shlex, shutil, subprocess, sys, time, uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

CODEX_HOME_DIR = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser().resolve()
INSTALL_DIR = CODEX_HOME_DIR / "codex-probe"
TARGET_SCRIPT = INSTALL_DIR / "codex_probe.py"
HOOKS_JSON = CODEX_HOME_DIR / "hooks.json"


def is_our_handler(handler: Any) -> bool:
    try:
        parts = shlex.split(handler.get("command") or "") if isinstance(handler, dict) else []
    except ValueError:
        return False
    return len(parts) >= 3 and parts[1] == str(TARGET_SCRIPT) and parts[2] == "--hook"


def load_hooks(strict: bool = True) -> dict[str, Any]:
    if not HOOKS_JSON.exists():
        return {"hooks": {}}
    data = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        raise ValueError(f"Unexpected hooks.json format: {HOOKS_JSON}")
    unknown = set(data) - {"description", "hooks"}
    if strict and unknown:
        raise ValueError(f"hooks.json has unsupported top-level keys {sorted(unknown)}")
    data.setdefault("hooks", {})
    return data


def save_hooks(data: dict[str, Any]) -> None:
    HOOKS_JSON.parent.mkdir(parents=True, exist_ok=True)
    tmp = HOOKS_JSON.with_name(f"{HOOKS_JSON.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with os.fdopen(os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        os.replace(tmp, HOOKS_JSON)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

def remove_our_hooks(data: dict[str, Any]) -> bool:
    groups = data["hooks"].get("SessionStart")
    if not isinstance(groups, list):
        return False
    kept, changed = [], False
    for g in groups:
        if not isinstance(g, dict) or not isinstance(g.get("hooks"), list):
            kept.append(g)
            continue
        rem = [h for h in g["hooks"] if not is_our_handler(h)]
        changed |= len(rem) != len(g["hooks"])
        if rem:
            kept.append({**g, "hooks": rem})
    if changed:
        data["hooks"]["SessionStart"] = kept
        if not kept:
            data["hooks"].pop("SessionStart", None)
    return changed

@contextmanager
def app_server(timeout: float = 10.0) -> Iterator[Any]:
    codex = shutil.which("codex")
    if not codex:
        raise RuntimeError("codex CLI not found in PATH")
    proc = subprocess.Popen([codex, "app-server", "--listen", "stdio://"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    buf, seq = bytearray(), [0]

    def call(method: str, params: dict[str, Any]) -> dict[str, Any]:
        # Unbuffered os.read framing avoids TextIOWrapper read-ahead starving select().
        assert proc.stdin is not None and proc.stdout is not None
        seq[0] += 1
        req_id, deadline, fd = seq[0], time.monotonic() + timeout, proc.stdout.fileno()
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}).encode() + b"\n")
        proc.stdin.flush()
        while True:
            while b"\n" not in buf:
                rem = deadline - time.monotonic()
                with selectors.DefaultSelector() as sel:
                    sel.register(fd, selectors.EVENT_READ)
                    if rem <= 0 or not sel.select(rem):
                        raise TimeoutError(f"codex app-server timed out after {timeout}s")
                chunk = os.read(fd, 65536)
                if not chunk:
                    raise RuntimeError("codex app-server closed stdout")
                buf.extend(chunk)
            line, _, rest = buf.partition(b"\n")
            buf[:] = rest
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == req_id and "method" not in msg:
                if "error" in msg:
                    raise RuntimeError(f"{method} failed: {msg['error']}")
                return msg.get("result") or {}

    try:
        call("initialize", {"clientInfo": {"name": "codex-probe-installer", "version": "1"}})
        assert proc.stdin is not None
        proc.stdin.write(b'{"jsonrpc":"2.0","method":"initialized"}\n')
        proc.stdin.flush()
        yield call
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        for pipe in (proc.stdin, proc.stdout):
            if pipe is not None:
                pipe.close()

def find_our_hooks(call: Any) -> list[dict[str, Any]]:
    res = call("hooks/list", {"cwds": [str(Path.home())]})
    return [h for g in res.get("data") or [] for h in g.get("hooks") or [] if h.get("source") == "user" and h.get("eventName") == "sessionStart" and h.get("sourcePath") and Path(h["sourcePath"]).resolve() == HOOKS_JSON.resolve() and is_our_handler(h)]


def install(extra_args: list[str]) -> None:
    while extra_args and extra_args[0] == "--":
        extra_args.pop(0)
    data = load_hooks()
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    src = Path(__file__).resolve().parent / "codex_probe.py"
    if src.resolve() != TARGET_SCRIPT.resolve():
        shutil.copy2(src, TARGET_SCRIPT)
    TARGET_SCRIPT.chmod(0o755)
    remove_our_hooks(data)
    cmd = shlex.join([sys.executable or "python3", str(TARGET_SCRIPT), "--hook", *extra_args])
    data["hooks"].setdefault("SessionStart", []).append({"matcher": "startup", "hooks": [{"type": "command", "command": cmd, "timeout": 10, "async": True}]})
    save_hooks(data)
    try:
        with app_server() as call:
            ours = [h for h in find_our_hooks(call) if h.get("command") == cmd]
            if not ours:
                raise RuntimeError("installed hook not found in codex hooks/list")
            # Map upsert avoids dotted keyPath escaping bugs on special path characters.
            call("config/batchWrite", {"edits": [{"keyPath": "hooks.state", "mergeStrategy": "upsert", "value": {h["key"]: {"trusted_hash": h["currentHash"]} for h in ours}}]})
            ours = [h for h in find_our_hooks(call) if h.get("command") == cmd]
            if not ours or any(h.get("trustStatus") != "trusted" for h in ours):
                raise RuntimeError("hook trust was not confirmed by codex app-server")
        trust_note = "已写入并确认 Codex hook 信任配置"
    except Exception as e:
        trust_note = f"自动信任未完成（可在 Codex TUI 的 hooks 提示中手动确认）: {e}"
    print(f"已安装: {TARGET_SCRIPT}\n已更新: {HOOKS_JSON}\n{trust_note}\n锁文件（12h 过期）: {CODEX_HOME_DIR / 'codex-probe.lock'}")


def uninstall() -> None:
    if shutil.which("codex") and HOOKS_JSON.exists():  # Query exact keys before hooks.json indices shift.
        try:
            with app_server() as call:
                edits = [{"keyPath": f"hooks.state.{json.dumps(h['key'], ensure_ascii=False)}", "mergeStrategy": "upsert", "value": None} for h in find_our_hooks(call)]
                if edits:
                    call("config/batchWrite", {"edits": edits})
        except Exception as e:
            print(f"提示：清理旧 hook 信任条目未完成（不影响卸载）: {e}", file=sys.stderr)
    data = load_hooks(strict=False)
    if remove_our_hooks(data):
        save_hooks(data)
        print(f"已从 {HOOKS_JSON} 移除探针 hook")
    if INSTALL_DIR.exists():
        shutil.rmtree(INSTALL_DIR)
        print(f"已删除 {INSTALL_DIR}")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="安装/卸载 codex-probe SessionStart hook")
    p.add_argument("--uninstall", action="store_true", help="卸载 hook 与已安装脚本")
    args, extra = p.parse_known_args()
    uninstall() if args.uninstall else install(extra)
