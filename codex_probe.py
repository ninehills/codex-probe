#!/usr/bin/env python3
"""Codex 降智自测脚本（仅依赖 Python 标准库）.

向 Codex Responses API 发送两个最小请求（文本 + 音频 base64），检查：
  1. 服务端返回的 response.top_p（1.0 正常 / 0.98 等偏低值疑似降智）
  2. 是否支持 input_audio (base64) 音频输入（不支持或报错疑似降智）
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import io
import json
import math
import os
import shlex
import shutil
import struct
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
import wave
from pathlib import Path
from typing import Any

DEFAULT_ENDPOINT = "https://chatgpt.com/backend-api/codex/responses"
DEFAULT_MODEL = "gpt-6.3-astra"
DEFAULT_EFFORT = "low"
DEFAULT_AUTH_PATH = Path.home() / ".codex" / "auth.json"
DEFAULT_LOCK_PATH = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")) / "codex-probe.lock"
USER_AGENT = "codex_cli_rs/0.180.0 (Mac OS; arm64)"


# ---------------------------------------------------------------------------
# 终端配色与排版工具（支持中英文混排对齐）
# ---------------------------------------------------------------------------


class Style:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def _wrap(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.enabled else text

    def bold(self, s: str) -> str:
        return self._wrap("1", s)

    def dim(self, s: str) -> str:
        return self._wrap("2", s)

    def cyan(self, s: str) -> str:
        return self._wrap("36", s)

    def green(self, s: str) -> str:
        return self._wrap("32", s)

    def yellow(self, s: str) -> str:
        return self._wrap("33", s)

    def red(self, s: str) -> str:
        return self._wrap("31", s)

    def blue(self, s: str) -> str:
        return self._wrap("34", s)

    def badge_ok(self, s: str) -> str:
        return self._wrap("1;32", s)

    def badge_warn(self, s: str) -> str:
        return self._wrap("1;33", s)

    def badge_err(self, s: str) -> str:
        return self._wrap("1;31", s)


def strip_ansi(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "\033" and i + 1 < n and text[i + 1] == "[":
            j = i + 2
            while j < n and text[j] != "m":
                j += 1
            i = j + 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def display_width(text: str) -> int:
    clean = strip_ansi(text)
    w = 0
    for ch in clean:
        if unicodedata.combining(ch):
            continue
        ea = unicodedata.east_asian_width(ch)
        w += 2 if ea in ("W", "F") else 1
    return w


def pad_right(text: str, width: int) -> str:
    diff = width - display_width(text)
    return text + (" " * max(0, diff))


def truncate(text: str, max_width: int) -> str:
    if display_width(text) <= max_width:
        return text
    out: list[str] = []
    cur = 0
    for ch in text:
        cw = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if cur + cw > max_width - 1:
            break
        out.append(ch)
        cur += cw
    return "".join(out) + "…"


def render_box(title: str, lines: list[str], st: Style, width: int = 68) -> str:
    inner = width - 4
    title_str = f" {title} " if title else ""
    top_fill = max(0, width - 2 - display_width(title_str) - 1)
    top = st.dim("╭─") + st.bold(st.cyan(title_str)) + st.dim("─" * top_fill + "╮")
    bottom = st.dim("╰" + "─" * (width - 2) + "╯")

    body: list[str] = []
    for line in lines:
        if line == "---":
            body.append(st.dim("├" + "─" * (width - 2) + "┤"))
            continue
        padded = pad_right(line, inner)
        body.append(st.dim("│ ") + padded + st.dim(" │"))
    return "\n".join([top, *body, bottom])


# ---------------------------------------------------------------------------
# 凭证与音频生成
# ---------------------------------------------------------------------------


def load_auth(auth_path: Path) -> tuple[str, str]:
    if not auth_path.exists():
        raise FileNotFoundError(f"未找到凭证文件: {auth_path}")
    with auth_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    tokens = data.get("tokens") or {}
    access_token = tokens.get("access_token")
    account_id = tokens.get("account_id")
    if not access_token or not account_id:
        raise ValueError(f"{auth_path} 缺少 tokens.access_token 或 tokens.account_id")
    return access_token, account_id


def make_test_wav_base64(duration_sec: float = 0.5, sample_rate: int = 16000) -> tuple[str, str]:
    """用纯标准库在内存中生成一段 0.5s 双音提示音 (440Hz -> 880Hz) WAV."""
    n_samples = int(sample_rate * duration_sec)
    half = n_samples // 2
    samples: list[int] = []
    for i in range(n_samples):
        freq = 440.0 if i < half else 880.0
        # 简单淡入淡出避免爆音
        env = min(1.0, i / 400.0, (n_samples - 1 - i) / 400.0)
        val = int(14000 * env * math.sin(2.0 * math.pi * freq * i / sample_rate))
        samples.append(val)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{n_samples}h", *samples))

    raw = buf.getvalue()
    return base64.b64encode(raw).decode("ascii"), f"builtin wav {duration_sec:.1f}s ({len(raw)} B)"


def load_audio_base64(audio_path: str | None) -> tuple[str, str, str]:
    """返回 (mime_type, base64_data, description)."""
    if not audio_path:
        b64, desc = make_test_wav_base64()
        return "audio/wav", b64, desc

    p = Path(audio_path).expanduser()
    raw = p.read_bytes()
    ext = p.suffix.lower()
    mime_map = {
        ".wav": "audio/wav",
        ".mp3": "audio/mpeg",
        ".mpeg": "audio/mpeg",
        ".m4a": "audio/mp4",
        ".mp4": "audio/mp4",
        ".ogg": "audio/ogg",
        ".webm": "audio/webm",
    }
    mime = mime_map.get(ext, "audio/wav")
    return mime, base64.b64encode(raw).decode("ascii"), f"{p.name} ({len(raw)} B)"


# ---------------------------------------------------------------------------
# 请求发送与 SSE 解析
# ---------------------------------------------------------------------------


def send_probe(
    *,
    name: str,
    endpoint: str,
    token: str,
    account_id: str,
    payload: dict[str, Any],
    timeout: float,
) -> dict[str, Any]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "originator": "codex_cli_rs",
        "User-Agent": USER_AGENT,
        "chatgpt-account-id": account_id,
        "Authorization": f"Bearer {token}",
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers=headers,
    )

    result: dict[str, Any] = {
        "name": name,
        "ok": False,
        "http_status": None,
        "latency_ms": None,
        "headers": {},
        "model": None,
        "top_p_created": None,
        "top_p_completed": None,
        "temperature": None,
        "service_tier": None,
        "usage": None,
        "reply": "",
        "error": None,
        "events": [],
    }

    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result["http_status"] = resp.status
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            keep_hdrs = [
                "x-codex-plan-type",
                "x-codex-active-limit",
                "x-codex-primary-used-percent",
                "x-codex-secondary-used-percent",
                "x-codex-safety-buffering-enabled",
                "x-codex-safety-buffering-faster-model",
                "x-oai-request-id",
                "cf-ray",
            ]
            result["headers"] = {k: resp_headers[k] for k in keep_hdrs if k in resp_headers}
            raw_body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        result["latency_ms"] = round((time.perf_counter() - t0) * 1000)
        result["http_status"] = e.code
        err_body = e.read().decode("utf-8", errors="replace").strip()
        try:
            err_json = json.loads(err_body)
            detail = err_json.get("error") or err_json.get("detail") or err_json
            result["error"] = json.dumps(detail, ensure_ascii=False)
        except Exception:
            result["error"] = err_body[:300] or str(e)
        return result
    except Exception as e:
        result["latency_ms"] = round((time.perf_counter() - t0) * 1000)
        result["error"] = f"{type(e).__name__}: {e}"
        return result

    result["latency_ms"] = round((time.perf_counter() - t0) * 1000)

    text_chunks: list[str] = []
    for line in raw_body.splitlines():
        if not line.startswith("data: "):
            continue
        data_str = line[6:].strip()
        if not data_str or data_str == "[DONE]":
            continue
        try:
            ev = json.loads(data_str)
        except json.JSONDecodeError:
            continue

        et = ev.get("type", "")
        result["events"].append(et)

        if et == "response.output_text.delta":
            text_chunks.append(ev.get("delta", ""))
        elif et == "response.created":
            r = ev.get("response") or {}
            result["model"] = r.get("model")
            result["top_p_created"] = r.get("top_p")
            result["temperature"] = r.get("temperature")
            result["service_tier"] = r.get("service_tier")
        elif et == "response.completed":
            r = ev.get("response") or {}
            result["model"] = r.get("model") or result["model"]
            result["top_p_completed"] = r.get("top_p")
            result["temperature"] = r.get("temperature", result["temperature"])
            result["service_tier"] = r.get("service_tier") or result["service_tier"]
            result["usage"] = r.get("usage")
        elif et in ("error", "response.failed"):
            err = ev.get("error") or (ev.get("response") or {}).get("error") or ev
            result["error"] = json.dumps(err, ensure_ascii=False)

    result["reply"] = "".join(text_chunks).strip()
    result["ok"] = result["http_status"] == 200 and result["error"] is None
    return result


# ---------------------------------------------------------------------------
# 判定与美观输出
# ---------------------------------------------------------------------------


def evaluate(text_res: dict[str, Any], audio_res: dict[str, Any]) -> dict[str, Any]:
    def pick_top_p(r: dict[str, Any]) -> float | None:
        return r["top_p_completed"] if r["top_p_completed"] is not None else r["top_p_created"]

    tp1 = pick_top_p(text_res)
    tp2 = pick_top_p(audio_res)

    top_p_values = [v for v in (tp1, tp2) if v is not None]
    if not top_p_values:
        top_p_status = "error"
    elif all(abs(v - 1.0) < 1e-9 for v in top_p_values):
        top_p_status = "ok"
    else:
        top_p_status = "degraded"

    if audio_res["ok"] and audio_res["reply"]:
        audio_status = "ok"
    elif audio_res["http_status"] in (400, 415, 422) or (
        audio_res["error"] and "audio" in audio_res["error"].lower()
    ):
        audio_status = "degraded"
    else:
        audio_status = "error"

    if top_p_status == "ok" and audio_status == "ok":
        overall = "ok"
        summary = "正常（top_p=1.0 且音频输入受支持）"
    elif "degraded" in (top_p_status, audio_status):
        overall = "degraded"
        reasons = []
        if top_p_status == "degraded":
            reasons.append(f"top_p 偏离 1.0 ({tp1} / {tp2})")
        if audio_status == "degraded":
            reasons.append("音频输入被拒绝或失效")
        summary = "疑似降智：" + "；".join(reasons)
    else:
        overall = "error"
        summary = "检测异常（请求未完整成功，请查看下方错误信息）"

    return {
        "overall": overall,
        "summary": summary,
        "top_p_status": top_p_status,
        "audio_status": audio_status,
        "text_top_p": tp1,
        "audio_top_p": tp2,
    }


def format_top_p(val: float | None, st: Style) -> str:
    if val is None:
        return st.dim("N/A")
    if abs(val - 1.0) < 1e-9:
        return st.badge_ok(f"{val}") + st.green(" (正常)")
    return st.badge_warn(f"{val}") + st.yellow(" (疑似降智)")


def format_probe_section(
    idx: int,
    title: str,
    res: dict[str, Any],
    st: Style,
    extra: str | None = None,
) -> list[str]:
    tp = res["top_p_completed"] if res["top_p_completed"] is not None else res["top_p_created"]
    status_code = res["http_status"]
    if res["ok"]:
        tag = st.badge_ok("✓ PASS")
    elif status_code in (400, 415, 422):
        tag = st.badge_warn("✕ REJECT")
    else:
        tag = st.badge_err("✕ ERROR")

    latency = f"{res['latency_ms']} ms" if res["latency_ms"] is not None else "-"
    usage = res.get("usage") or {}
    tok_str = (
        f"in={usage.get('input_tokens', 0)} out={usage.get('output_tokens', 0)} total={usage.get('total_tokens', 0)}"
        if usage
        else "-"
    )

    http_label = str(status_code) if status_code is not None else "-"
    lines = [
        f"{st.bold(f'[{idx}] {title}')}  {tag}  {st.dim(f'HTTP {http_label} · {latency}')}",
    ]
    if extra:
        lines.append(f"    {st.dim('载荷')}   {extra}")
    lines.append(
        f"    {st.dim('top_p')}  {format_top_p(tp, st)}   "
        f"{st.dim('temp')} {res['temperature'] if res['temperature'] is not None else '-'}   "
        f"{st.dim('tier')} {res['service_tier'] or '-'}"
    )
    lines.append(f"    {st.dim('用量')}   {tok_str}")
    if res["reply"]:
        clean_reply = " ".join(res["reply"].splitlines())
        lines.append(f"    {st.dim('回复')}   {truncate(clean_reply, 54)}")
    if res["error"]:
        lines.append(f"    {st.red('错误')}   {truncate(res['error'], 54)}")
    return lines


def print_report(
    model: str,
    effort: str,
    audio_desc: str,
    text_res: dict[str, Any],
    audio_res: dict[str, Any],
    verdict: dict[str, Any],
    st: Style,
) -> None:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    hdrs = text_res["headers"] or audio_res["headers"]
    plan = hdrs.get("x-codex-plan-type", "-")
    limit_tier = hdrs.get("x-codex-active-limit", "-")
    used_pct = hdrs.get("x-codex-primary-used-percent")
    quota_str = f"{used_pct}%" if used_pct is not None else "-"
    cf_ray = hdrs.get("cf-ray", "-")
    pop = cf_ray.rsplit("-", 1)[-1] if "-" in cf_ray else "-"

    lines: list[str] = [
        f"{st.dim('时间')} {now}    {st.dim('模型')} {st.bold(model)} {st.dim(f'({effort})')}",
        f"{st.dim('账号')} plan={st.cyan(plan)} · limit={limit_tier} · 周额度已用={quota_str} · 节点={st.cyan(pop)}",
        "---",
        *format_probe_section(1, "文本探针 (Text)", text_res, st),
        "",
        *format_probe_section(2, "音频探针 (Audio Base64)", audio_res, st, extra=audio_desc),
        "---",
    ]

    if verdict["overall"] == "ok":
        v_line = f"{st.badge_ok('● 结论')}  {st.green(verdict['summary'])}"
    elif verdict["overall"] == "degraded":
        v_line = f"{st.badge_warn('▲ 结论')}  {st.yellow(verdict['summary'])}"
    else:
        v_line = f"{st.badge_err('■ 结论')}  {st.red(verdict['summary'])}"
    lines.append(v_line)

    print(render_box("Codex 自测报告", lines, st, width=72))


def run_probes(args: argparse.Namespace) -> tuple[int, dict[str, Any] | None, str]:
    try:
        token, account_id = load_auth(Path(args.auth).expanduser())
        mime, audio_b64, audio_desc = load_audio_base64(args.audio)
    except Exception as e:
        return 2, {"verdict": {"overall": "error", "summary": f"初始化失败: {e}"}, "error": str(e)}, ""
    base = {"model": args.model, "reasoning": {"effort": args.effort}, "store": False, "stream": True}
    text_res = send_probe(
        name="text", endpoint=args.endpoint, token=token, account_id=account_id, timeout=args.timeout,
        payload={**base, "instructions": "Reply with OK.", "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}]},
    )
    audio_res = send_probe(
        name="audio", endpoint=args.endpoint, token=token, account_id=account_id, timeout=args.timeout,
        payload={**base, "instructions": "Briefly describe what you hear in the audio in under 12 words.", "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "What is in this audio?"}, {"type": "input_audio", "audio_url": f"data:{mime};base64,{audio_b64}"}]}]},
    )
    verdict = evaluate(text_res, audio_res)
    return (0 if verdict["overall"] == "ok" else 1), {"model": args.model, "effort": args.effort, "verdict": verdict, "probes": {"text": text_res, "audio": audio_res}}, audio_desc


DONE_LOCK_TTL_SECONDS = 12 * 3600
ERROR_LOCK_TTL_SECONDS = 300


def short_verdict_label(overall: str | None) -> str | None:
    # Silent on healthy results so normal sessions never produce desktop noise.
    return {"ok": None, "degraded": "疑似降智", "error": "检测异常"}.get(overall, "未知")


def send_notification(body: str, notify_cmd: str | None = None) -> None:
    try:  # Best-effort side-channel; failures must never alter hook or worker exit codes.
        if notify_cmd:
            cmd = [*shlex.split(notify_cmd), body]
        elif sys.platform == "darwin" and shutil.which("osascript"):
            cmd = ["osascript", "-e", f'display notification {json.dumps(body, ensure_ascii=False)} with title "Codex Probe"']
        elif sys.platform.startswith("linux") and shutil.which("notify-send"):
            cmd = ["notify-send", "Codex Probe", body]
        else:
            return
        subprocess.run(cmd, check=False, timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass


def read_lock_data(lock_path: Path) -> dict[str, Any]:
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        raise
    except (OSError, ValueError):
        return {"status": "corrupt"}


def is_lock_expired(lock_path: Path, data: dict[str, Any], done_ttl: float = DONE_LOCK_TTL_SECONDS) -> bool:
    now, status = time.time(), data.get("status")
    try:
        mtime = lock_path.stat().st_mtime
    except OSError:
        return True
    if status == "done":
        fin = data.get("finished_at_epoch")
        res = data.get("result") if isinstance(data.get("result"), dict) else {}
        verdict = res.get("verdict") if isinstance(res.get("verdict"), dict) else {}
        ttl = min(done_ttl, ERROR_LOCK_TTL_SECONDS) if verdict.get("overall") == "error" else done_ttl
        return (now - (float(fin) if isinstance(fin, (int, float)) and math.isfinite(fin) else mtime)) > ttl
    exp = data.get("expires_at_epoch") if status == "running" else None
    return (now > exp) if isinstance(exp, (int, float)) and math.isfinite(exp) else (now - mtime) > 120


def write_lock_json(lock_path: Path, payload: dict[str, Any]) -> None:
    tmp = lock_path.with_name(f"{lock_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with os.fdopen(os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
            f.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        os.replace(tmp, lock_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def run_hook_worker(args: argparse.Namespace) -> int:
    lock_path = Path(args.lock_file).expanduser()
    try:
        rc, report, _ = run_probes(args)
    except Exception as e:
        rc, report = 1, {"verdict": {"overall": "error", "summary": f"检测异常: {e}"}}
    label = short_verdict_label((report.get("verdict") or {}).get("overall"))
    try:  # Skip write/notify if lock was manually removed or replaced by a newer run.
        if args.lock_token and read_lock_data(lock_path).get("token") != args.lock_token:
            return rc
        write_lock_json(lock_path, {"status": "done", "finished_at": dt.datetime.now().isoformat(timespec="seconds"), "finished_at_epoch": time.time(), "exit_code": rc, "result": report})
    except FileNotFoundError:
        return rc
    except OSError:
        pass
    if label:
        send_notification(label, args.notify_cmd)
    return rc


def run_hook(args: argparse.Namespace) -> int:
    import fcntl
    lock_path = Path(args.lock_file).expanduser()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # Persistent guard file serializes lock reclaim and creation across concurrent startups.
    gfd = os.open(str(lock_path.with_name(f"{lock_path.name}.guard")), os.O_CREAT | os.O_RDWR, 0o600)
    note: str | None = None
    try:
        fcntl.flock(gfd, fcntl.LOCK_EX)
        try:
            existing = read_lock_data(lock_path)
            expired = is_lock_expired(lock_path, existing, args.lock_ttl)
        except FileNotFoundError:
            existing, expired = None, True
        if existing is not None and not expired:
            res = existing.get("result") if isinstance(existing.get("result"), dict) else {}
            verdict = res.get("verdict") if isinstance(res.get("verdict"), dict) else {}
            cached = "检测中" if existing.get("status") == "running" else short_verdict_label(verdict.get("overall"))
            note = f"沿用:{cached}" if cached else None
        else:
            token, now = uuid.uuid4().hex, time.time()
            write_lock_json(lock_path, {"status": "running", "token": token, "started_at": dt.datetime.now().isoformat(timespec="seconds"), "started_at_epoch": now, "expires_at_epoch": now + 2 * args.timeout + 60})
            cmd = [sys.executable, str(Path(__file__).resolve()), "--hook-worker", "--lock-file", str(lock_path), "--lock-token", token, "--model", args.model, "--effort", args.effort, "--endpoint", args.endpoint, "--auth", args.auth, "--timeout", str(args.timeout), *(["--audio", args.audio] if args.audio else []), *(["--notify-cmd", args.notify_cmd] if args.notify_cmd else [])]
            try:
                subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
            except Exception:
                if lock_path.exists() and read_lock_data(lock_path).get("token") == token:
                    lock_path.unlink(missing_ok=True)
                raise
    finally:
        fcntl.flock(gfd, fcntl.LOCK_UN)
        os.close(gfd)
    if note:
        send_notification(note, args.notify_cmd)
    return 0


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Codex 降智自测（文本 top_p + 音频 base64 支持检测）")
    p.add_argument("--model", default=DEFAULT_MODEL, help=f"目标模型（默认: {DEFAULT_MODEL}）")
    p.add_argument("--effort", default=DEFAULT_EFFORT, help=f"reasoning effort（默认: {DEFAULT_EFFORT}）")
    p.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help="Responses API 地址")
    p.add_argument("--auth", default=str(DEFAULT_AUTH_PATH), help=f"Codex auth.json 路径（默认: {DEFAULT_AUTH_PATH}）")
    p.add_argument("--audio", default=None, help="自定义音频文件路径（可选，默认内存生成 0.5s WAV）")
    p.add_argument("--timeout", type=float, default=30.0, help="单次请求超时秒数（默认: 30）")
    p.add_argument("--json", action="store_true", help="输出原始 JSON 结果")
    p.add_argument("--no-color", action="store_true", help="禁用终端颜色")
    p.add_argument("--color", action="store_true", help="强制启用终端颜色")
    p.add_argument("--hook", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--hook-worker", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--lock-file", default=str(DEFAULT_LOCK_PATH), help=argparse.SUPPRESS)
    p.add_argument("--lock-ttl", type=float, default=float(DONE_LOCK_TTL_SECONDS), help=f"hook 缓存锁有效期秒数（默认: {DONE_LOCK_TTL_SECONDS}）")
    p.add_argument("--lock-token", default=None, help=argparse.SUPPRESS)
    p.add_argument("--notify-cmd", default=None, help=argparse.SUPPRESS)
    return p.parse_args()


def main() -> int:
    args = parse_args()
    if args.hook_worker:
        return run_hook_worker(args)
    if args.hook:
        return run_hook(args)

    use_color = args.color or (sys.stdout.isatty() and not args.no_color and not os.environ.get("NO_COLOR"))
    st = Style(use_color)
    rc, report, audio_desc = run_probes(args)
    if report is None or "probes" not in report:
        detail = (report or {}).get("error", "未知错误")
        print(st.badge_err(f"初始化失败: {detail}"), file=sys.stderr)
        return rc
    assert report is not None

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        verdict = report["verdict"]
        print_report(
            args.model, args.effort, audio_desc,
            report["probes"]["text"], report["probes"]["audio"], verdict, st,
        )

    return rc


if __name__ == "__main__":
    raise SystemExit(main())
