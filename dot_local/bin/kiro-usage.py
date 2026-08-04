#!/usr/bin/python3
"""Report Kiro credits, local execution activity, and observed context pressure.

Current balance comes from CodeWhisperer Runtime GetUsageLimits. Local activity
comes from Kiro CLI session JSON and JSONL files. The JSONL cache stores only
safe derived aggregates; it never stores prompts, tool inputs, or tool results.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

DB = os.path.expanduser("~/.local/share/kiro-cli/data.sqlite3")
ENDPOINT = "https://codewhisperer.us-east-1.amazonaws.com/"
SESSION_DIR = Path.home() / ".kiro" / "sessions" / "cli"
CACHE_PATH = Path.home() / ".kiro" / ".agents" / "usage-advanced" / "usage-forecast-tool-cache.json"
CACHE_VERSION = 2
LOCAL_TZ = ZoneInfo("America/Sao_Paulo")


def _fetch(now: datetime | None = None) -> tuple[dict, datetime]:
    now = now or datetime.now(timezone.utc)
    token_row = sqlite3.connect(DB).execute(
        "select value from auth_kv where key='kirocli:odic:token'"
    ).fetchone()
    if not token_row:
        sys.exit("Kiro session not found; run 'kiro-cli login'.")
    token = json.loads(token_row[0])
    who = subprocess.run(["kiro-cli", "whoami"], capture_output=True, text=True).stdout
    match = re.search(r"arn:aws:codewhisperer:[^\s]+:profile/\S+", who)
    if not match:
        sys.exit("profileArn not found; run 'kiro-cli login'.")
    request = urllib.request.Request(
        ENDPOINT,
        data=json.dumps({"profileArn": match.group(0), "isEmailRequired": False}).encode(),
        headers={
            "Authorization": f"Bearer {token['access_token']}",
            "Content-Type": "application/x-amz-json-1.0",
            "X-Amz-Target": "AmazonCodeWhispererService.GetUsageLimits",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read()), now
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            sys.exit("Kiro token expired or invalid. Open kiro-cli once to refresh it, then retry.")
        sys.exit(f"HTTP {error.code}: {error.read().decode()[:300]}")


def project(used: float, limit: float, reset_epoch: float, now: datetime) -> dict:
    reset = datetime.fromtimestamp(reset_epoch, timezone.utc)
    month = reset.month - 1 or 12
    year = reset.year - (1 if reset.month == 1 else 0)
    start = reset.replace(year=year, month=month)
    total_days = (reset - start).total_seconds() / 86400
    elapsed_days = max((now - start).total_seconds() / 86400, 1e-9)
    remaining_days = (reset - now).total_seconds() / 86400
    pct = used / limit * 100 if limit else 0.0
    rate = used / elapsed_days
    projected = rate * total_days
    projected_pct = projected / limit * 100 if limit else 0.0
    max_daily_until_reset = max(limit - used, 0.0) / remaining_days if remaining_days > 0 else 0.0
    cycle_daily_budget = limit / total_days if total_days else 0.0
    exhaust_date = None
    if rate > 0 and used < limit:
        exhaust_date = start.timestamp() + (limit / rate) * 86400
    return {"pct": pct, "rate": rate, "projected": projected, "projected_pct": projected_pct, "max_daily_until_reset": max_daily_until_reset, "cycle_daily_budget": cycle_daily_budget, "start": start, "reset": reset, "remaining_days": remaining_days, "exhaust_date": exhaust_date, "total_days": total_days}


def _fmt_date(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d")


def _fmt_number(value: float, decimals: int = 2) -> str:
    return f"{value:,.{decimals}f}".replace(",", "_").replace(".", ",").replace("_", ".")


def _fmt_credits(value: float) -> str:
    return _fmt_number(value, 2)


def _context_label(value: float | None) -> str:
    if value is None:
        return "—"
    marker = " 🔴" if value >= 90 else " ⚠️" if value >= 80 else ""
    return f"{_fmt_number(value, 1)}%{marker}"


def _markdown_cell(value: object, limit: int = 96) -> str:
    if not isinstance(value, str):
        return "—"
    text = " ".join(value.split())
    if not text:
        return "—"
    if len(text) > limit:
        text = f"{text[:limit - 1]}…"
    text = text.replace("|", "\\|")
    delimiter = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    return f"{delimiter}{text}{delimiter}"


def _turn_outcome(turn: dict) -> dict:
    result = turn.get("result", {})
    if not isinstance(result, dict):
        return {}
    outcome = result.get("Ok") or result.get("ok") or result
    return outcome if isinstance(outcome, dict) else {}


def _turn_timestamp(turn: dict) -> float | None:
    timestamp = _turn_outcome(turn).get("meta", {}).get("timestamp")
    return float(timestamp) if isinstance(timestamp, (int, float)) else None


def _turn_credits(turn: dict) -> float:
    return sum(float(metric["value"]) for metric in turn.get("metering_usage", []) if metric.get("unit") == "credit" and isinstance(metric.get("value"), (int, float)))


def _turn_context(turn: dict) -> float | None:
    value = turn.get("context_usage_percentage")
    return float(value) if isinstance(value, (int, float)) else None


def _project_name(cwd: object) -> str:
    return Path(cwd).name if isinstance(cwd, str) and cwd else "?"


def _load_session(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _session_turns(session: dict, fallback_id: str) -> list[dict]:
    session_id = str(session.get("session_id") or fallback_id)
    project = _project_name(session.get("cwd"))
    title = session.get("title")
    turns = []
    metadata = session.get("session_state", {}).get("conversation_metadata", {})
    for turn in metadata.get("user_turn_metadatas", []):
        timestamp = _turn_timestamp(turn)
        if timestamp is None:
            continue
        local_time = datetime.fromtimestamp(timestamp, timezone.utc).astimezone(LOCAL_TZ)
        turns.append({"timestamp": local_time, "day": local_time.date().isoformat(), "session_id": session_id, "project": project, "title": title, "credits": _turn_credits(turn), "context": _turn_context(turn), "message_ids": [item for item in turn.get("message_ids", []) if isinstance(item, str)]})
    return turns


def collect_local_usage(session_dir: Path = SESSION_DIR) -> list[dict]:
    events = []
    for path in sorted(session_dir.glob("*.json")):
        session = _load_session(path)
        if session:
            events.extend(turn for turn in _session_turns(session, path.stem) if turn["credits"] > 0)
    return events


def collect_context_usage(session_dir: Path = SESSION_DIR) -> list[dict]:
    events = []
    for path in sorted(session_dir.glob("*.json")):
        session = _load_session(path)
        if session:
            events.extend(turn for turn in _session_turns(session, path.stem) if turn["context"] is not None)
    return events


def _period(now: datetime, days: int) -> tuple[date, date]:
    end = now.astimezone(LOCAL_TZ).date()
    return end - timedelta(days=days - 1), end


def _cache_fingerprint(jsonl_path: Path, json_path: Path) -> dict:
    jsonl_stat = jsonl_path.stat()
    try:
        json_stat = json_path.stat()
        json_size, json_mtime = json_stat.st_size, json_stat.st_mtime_ns
    except OSError:
        json_size, json_mtime = -1, -1
    return {"jsonl_size": jsonl_stat.st_size, "jsonl_mtime_ns": jsonl_stat.st_mtime_ns, "json_size": json_size, "json_mtime_ns": json_mtime}


def _load_cache(cache_path: Path) -> dict:
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": CACHE_VERSION, "files": {}}
    return cache if cache.get("version") == CACHE_VERSION and isinstance(cache.get("files"), dict) else {"version": CACHE_VERSION, "files": {}}


def _write_cache(cache_path: Path, cache: dict) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = cache_path.with_name(f"{cache_path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(cache, separators=(",", ":")), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, cache_path)


def _tool_origin(descriptor: object) -> str:
    kind = descriptor.get("kind", {}) if isinstance(descriptor, dict) else {}
    mcp = kind.get("Mcp") if isinstance(kind, dict) else None
    if isinstance(mcp, dict):
        return f"MCP · {mcp.get('serverName') or '?'}"
    if isinstance(kind, dict) and "BuiltIn" in kind:
        return "Built-in"
    return "Outro"


def _parse_tool_log(jsonl_path: Path, json_path: Path) -> list[dict]:
    session = _load_session(json_path) or {}
    turns = _session_turns(session, jsonl_path.stem)
    turn_by_message = {message_id: turn for turn in turns for message_id in turn["message_ids"]}
    session_id = str(session.get("session_id") or jsonl_path.stem)
    latest_turn = max(turns, key=lambda turn: turn["timestamp"], default=None)
    fallback_day = datetime.fromtimestamp(jsonl_path.stat().st_mtime, LOCAL_TZ).date().isoformat()
    calls, descriptors, statuses = {}, {}, {}
    try:
        source = jsonl_path.open(encoding="utf-8")
    except OSError:
        return []
    with source:
        for line in source:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            data = record.get("data", {})
            if not isinstance(data, dict):
                continue
            message_turn = turn_by_message.get(data.get("message_id"))
            contents = data.get("content", [])
            for content in contents if isinstance(contents, list) else []:
                if not isinstance(content, dict) or not isinstance(content.get("data"), dict):
                    continue
                payload = content["data"]
                call_id = payload.get("toolUseId")
                if not isinstance(call_id, str):
                    continue
                if content.get("kind") == "toolUse" and isinstance(payload.get("name"), str):
                    calls.setdefault(call_id, {"tool": payload["name"], "turn": message_turn})
                elif content.get("kind") == "toolResult" and isinstance(payload.get("status"), str):
                    statuses[call_id] = payload["status"]
            results = data.get("results", {})
            for call_id, result in results.items() if isinstance(results, dict) else []:
                if isinstance(call_id, str) and isinstance(result, dict):
                    descriptors[call_id] = (result.get("tool"), message_turn)
    events = []
    for call_id, call in calls.items():
        descriptor, result_turn = descriptors.get(call_id, (None, None))
        turn = call["turn"] or result_turn
        if turn:
            day, event_session_id, date_source = turn["day"], turn["session_id"], "turn"
        elif latest_turn:
            day, event_session_id, date_source = latest_turn["day"], session_id, "session"
        else:
            day, event_session_id, date_source = fallback_day, session_id, "mtime"
        events.append({"day": day, "session_id": event_session_id, "origin": _tool_origin(descriptor), "tool": call["tool"], "status": statuses.get(call_id, "pending").casefold(), "date_source": date_source})
    return events


def collect_tool_usage(start: date, session_dir: Path = SESSION_DIR, cache_path: Path = CACHE_PATH) -> tuple[list[dict], dict]:
    cache, files, events = _load_cache(cache_path), {}, []
    reparsed = cached = 0
    for jsonl_path in sorted(session_dir.glob("*.jsonl")):
        if datetime.fromtimestamp(jsonl_path.stat().st_mtime, LOCAL_TZ).date() < start:
            continue
        json_path = jsonl_path.with_suffix(".json")
        fingerprint = _cache_fingerprint(jsonl_path, json_path)
        previous = cache["files"].get(jsonl_path.name)
        if isinstance(previous, dict) and previous.get("fingerprint") == fingerprint:
            entry_events, cached = previous.get("events", []), cached + 1
        else:
            entry_events, reparsed = _parse_tool_log(jsonl_path, json_path), reparsed + 1
        safe_events = [item for item in entry_events if isinstance(item, dict) and all(isinstance(item.get(key), str) for key in ("day", "session_id", "origin", "tool", "status", "date_source")) and item["date_source"] in {"turn", "session", "mtime"}]
        files[jsonl_path.name] = {"fingerprint": fingerprint, "events": safe_events}
        events.extend(item for item in safe_events if date.fromisoformat(item["day"]) >= start)
    if files != cache.get("files"):
        _write_cache(cache_path, {"version": CACHE_VERSION, "files": files})
    return events, {"reparsed": reparsed, "cached": cached}


def daily_usage(events: list[dict], start: date, end: date) -> dict[date, dict]:
    daily = defaultdict(lambda: {"credits": 0.0, "turns": 0, "sessions": set()})
    for event in events:
        day = event["timestamp"].date()
        if start <= day <= end:
            daily[day]["credits"] += event["credits"]
            daily[day]["turns"] += 1
            daily[day]["sessions"].add(event["session_id"])
    return daily


def _status_bucket(status: str) -> str:
    return "ok" if status in {"success", "ok", "completed"} else "pending" if status in {"pending", "running"} else "error"


def aggregate_tools(events: list[dict], start: date, end: date) -> dict:
    daily, estimated_daily, session_calls, estimated_session_calls, source_counts, rows = Counter(), Counter(), Counter(), Counter(), Counter(), {}
    for event in events:
        day = date.fromisoformat(event["day"])
        if not start <= day <= end:
            continue
        estimated = event["date_source"] != "turn"
        daily[day] += 1; session_calls[event["session_id"]] += 1; source_counts[event["date_source"]] += 1
        if estimated:
            estimated_daily[day] += 1; estimated_session_calls[event["session_id"]] += 1
        key = (event["origin"], event["tool"])
        row = rows.setdefault(key, {"origin": key[0], "tool": key[1], "calls": 0, "estimated": 0, "sessions": set(), "ok": 0, "error": 0, "pending": 0})
        row["calls"] += 1; row["estimated"] += int(estimated); row["sessions"].add(event["session_id"]); row[_status_bucket(event["status"])] += 1
    return {"daily": daily, "estimated_daily": estimated_daily, "session_calls": session_calls, "estimated_session_calls": estimated_session_calls, "estimated": source_counts["session"] + source_counts["mtime"], "session_estimated": source_counts["session"], "mtime_estimated": source_counts["mtime"], "rows": sorted(rows.values(), key=lambda row: (-row["calls"], row["origin"], row["tool"]))}


def aggregate_context(events: list[dict], start: date, end: date) -> dict:
    selected = [event for event in events if start <= event["timestamp"].date() <= end]
    values, per_session = sorted(event["context"] for event in selected), {}
    for event in selected:
        per_session[event["session_id"]] = max(per_session.get(event["session_id"], 0.0), event["context"])
    if not values:
        return {"per_session": per_session, "current": None, "peak": None, "p95": None, "high": 0, "critical": 0}
    return {"per_session": per_session, "current": max(selected, key=lambda event: event["timestamp"])["context"], "peak": values[-1], "p95": values[min(len(values) - 1, int(len(values) * .95))], "high": sum(value >= 80 for value in values), "critical": sum(value >= 90 for value in values)}


def session_usage(events: list[dict], start: date, end: date, tool_calls: Counter | None = None, estimated_tool_calls: Counter | None = None, context_by_session: dict[str, float] | None = None) -> list[dict]:
    sessions = {}
    for event in events:
        day = event["timestamp"].date()
        if not start <= day <= end:
            continue
        item = sessions.setdefault(event["session_id"], {"session_id": event["session_id"], "project": event["project"], "title": event["title"], "started": event["timestamp"], "credits": 0.0, "turns": 0})
        item["credits"] += event["credits"]; item["turns"] += 1; item["started"] = min(item["started"], event["timestamp"])
    for session_id, item in sessions.items():
        item["calls"] = (tool_calls or Counter()).get(session_id, 0); item["estimated_calls"] = (estimated_tool_calls or Counter()).get(session_id, 0); item["context"] = (context_by_session or {}).get(session_id)
    return sorted(sessions.values(), key=lambda item: (-item["credits"], item["started"]))


def render_local_header(now: datetime, days: int, level: str) -> None:
    start, end = _period(now, days)
    print(f"{level} Telemetria local — últimos {days} dias")
    print(f"Fuso: America/Sao_Paulo · Período: {start.isoformat()}–{end.isoformat()}")


def render_history(events: list[dict], tools: dict, now: datetime, days: int) -> None:
    start, end = _period(now, days); daily = daily_usage(events, start, end); rows = [start + timedelta(days=offset) for offset in range(days)]
    total, peak, calls, estimated = sum(daily[day]["credits"] for day in rows), max(rows, key=lambda day: daily[day]["credits"]), sum(tools["daily"].values()), tools["estimated"]
    print("### Créditos e execução"); print(f"- Créditos CLI observados: {_fmt_credits(total)} · calls tools/MCP: {calls}{f' ({estimated} com data estimada)' if estimated else ''}"); print(f"- Maior uso: {peak.isoformat()} — {_fmt_credits(daily[peak]['credits'])} créditos\n")
    print("| Data | Créditos CLI | Turnos | Sessões | Calls | Est. | Calls / 100 cr. | Uso |\n| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |")
    maximum = max((daily[row]["credits"] for row in rows), default=0)
    for day in rows:
        item, credits, calls, estimated_calls = daily[day], daily[day]["credits"], tools["daily"].get(day, 0), tools["estimated_daily"].get(day, 0)
        ratio = _fmt_number(calls / credits * 100, 1) if credits else "—"; bar = "█" * max(1, round(credits / maximum * 30)) if credits and maximum else ""
        print(f"| {day.isoformat()} | {_fmt_credits(credits)} | {item['turns']} | {len(item['sessions'])} | {calls} | {estimated_calls} | {ratio} | {bar} |")
    print("\n> `Est.` são calls com data estimada pela sessão; Calls/100 créditos mede intensidade operacional, não créditos por ferramenta.")


def render_tools(tools: dict, stats: dict, days: int) -> None:
    print("### Tools e MCPs mais usados")
    if not tools["rows"]: print("Nenhuma chamada de tool/MCP no período."); return
    print("| Origem | Tool | Calls | Est. | Sessões | OK | Erros | Pendentes |\n| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for row in tools["rows"][:10]: print(f"| {row['origin']} | {row['tool']} | {row['calls']} | {row['estimated']} | {len(row['sessions'])} | {row['ok']} | {row['error']} | {row['pending']} |")
    if tools["estimated"]: print(f"\n> {tools['estimated']} calls usam data estimada: {tools['session_estimated']} pelo último turno datado da sessão e {tools['mtime_estimated']} pelo mtime do log.")


def render_context(context: dict) -> None:
    print("### Pressão de contexto observada")
    if context["peak"] is None: print("Nenhuma medição de contexto observada no período."); return
    print("| Atual | P95 | Pico | Turnos ≥ 80% | Turnos ≥ 90% |\n| ---: | ---: | ---: | ---: | ---: |")
    print(f"| {_context_label(context['current'])} | {_context_label(context['p95'])} | {_context_label(context['peak'])} | {context['high']} | {context['critical']} |\n\n> Contexto é percentual observado nos metadados persistidos; `⚠️` começa em 80% e `🔴` em 90%.")


def render_sessions(events: list[dict], tools: dict, context: dict, now: datetime, days: int) -> None:
    start, end = _period(now, days); sessions = session_usage(events, start, end, tools["session_calls"], tools["estimated_session_calls"], context["per_session"])
    print("### Top 10 sessões locais por consumo")
    if not sessions: print("Nenhuma telemetria local de crédito no período."); return
    print("| Créditos | Calls | Est. | Contexto máx. | Título | Projeto | Sessão |\n| ---: | ---: | ---: | ---: | --- | --- | --- |")
    for item in sessions[:10]: print(f"| {_fmt_credits(item['credits'])} | {item['calls']} | {item['estimated_calls']} | {_context_label(item['context'])} | {_markdown_cell(item['title'])} | {item['project']} | `{item['session_id'][:8]}` |")
    print("\n> Títulos vêm do metadado local da sessão; prompts, argumentos e resultados de tools não são exibidos.")


def render_official(data: dict, now: datetime) -> None:
    plan, breakdowns, rows = data.get("subscriptionInfo", {}).get("subscriptionTitle", "?"), data.get("usageBreakdownList") or data.get("usageBreakdown") or [], []
    for breakdown in breakdowns:
        name, used, limit, reset_epoch = breakdown.get("displayName", breakdown.get("resourceType", "?")), float(breakdown.get("currentUsageWithPrecision", breakdown.get("currentUsage", 0)) or 0), float(breakdown.get("usageLimitWithPrecision", breakdown.get("usageLimit", 0)) or 0), breakdown.get("nextDateReset") or data.get("nextDateReset")
        projection = project(used, limit, float(reset_epoch), now) if reset_epoch else None
        status = "não deve esgotar" if projection and projection["projected_pct"] < 100 else f"100% ~{_fmt_date(projection['exhaust_date'])}" if projection and projection["exhaust_date"] else "—"
        rows.append({"name": name, "used": used, "limit": limit, "projection": projection, "status": status})
    print(f"# Kiro usage\nPlano: {plan} · consulta: {now.astimezone(LOCAL_TZ).strftime('%Y-%m-%d %H:%M BRT')}\n\n## Saldo oficial\n| Recurso | Usado / limite | % usado | Reset UTC | Restante | Situação |\n| --- | ---: | ---: | --- | ---: | --- |")
    for row in rows:
        projection = row["projection"]
        print(f"| {row['name']} | {_fmt_credits(row['used'])} / {_fmt_credits(row['limit'])} | {projection['pct']:.1f}% | {_fmt_date(projection['reset'].timestamp())} | {projection['remaining_days']:.1f} dias | {row['status']} |" if projection else f"| {row['name']} | {_fmt_credits(row['used'])} / {_fmt_credits(row['limit'])} | — | — | — | {row['status']} |")
    print("\n## Ritmos e forecast oficiais\n| Recurso | Ritmo atual/dia | Máx./dia até reset | Orçamento/dia do ciclo | Projeção no reset |\n| --- | ---: | ---: | ---: | ---: |")
    for row in rows:
        p = row["projection"]
        print(f"| {row['name']} | {_fmt_credits(p['rate'])} | {_fmt_credits(p['max_daily_until_reset'])} | {_fmt_credits(p['cycle_daily_budget'])} | {_fmt_credits(p['projected'])} ({p['projected_pct']:.0f}%) |" if p else f"| {row['name']} | — | — | — | — |")
    print("\n> `Máx./dia até reset` divide o saldo restante pelos dias restantes; `Orçamento/dia do ciclo` divide o limite por todos os dias do ciclo. O forecast é linear e assume consumo uniforme.")


class _MarkdownBuffer:
    def __init__(self): self.parts = []
    def write(self, text): self.parts.append(text); return len(text)
    def flush(self): pass


def _emit_markdown(markdown: str, force_markdown: bool) -> None:
    glow = next((str(Path(directory) / "glow") for directory in os.get_exec_path() if (Path(directory) / "glow").is_file() and os.access(Path(directory) / "glow", os.X_OK)), None)
    if force_markdown or not sys.stdout.isatty() or not glow: sys.stdout.write(markdown); return
    try: width = os.get_terminal_size(sys.stdout.fileno()).columns
    except OSError: width = 100
    try: subprocess.run([glow, "--width", str(width), "-"], input=markdown, text=True, check=True)
    except (OSError, subprocess.CalledProcessError): sys.stdout.write(markdown)


def _positive_int(value: str) -> int:
    days = int(value)
    if days < 1: raise argparse.ArgumentTypeError("must be at least 1")
    return days


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__); mode = parser.add_mutually_exclusive_group(); mode.add_argument("--history", action="store_true", help="show local history without account lookup"); mode.add_argument("--sessions", action="store_true", help="show local sessions without account lookup")
    window = parser.add_mutually_exclusive_group(); window.add_argument("--days", type=_positive_int, help="local-day window (default: 30)"); window.add_argument("--last-7-days", dest="days", action="store_const", const=7, help="use the last seven local days"); window.add_argument("--today", dest="days", action="store_const", const=1, help="use only today in the local timezone")
    parser.set_defaults(days=30); parser.add_argument("--markdown", action="store_true", help="force raw Markdown, even in an interactive terminal"); parser.add_argument("--selftest", action="store_true", help="run offline checks")
    return parser.parse_args(argv)


def _selftest() -> None:
    now, reset = datetime(2026, 6, 16, 0, 0, tzinfo=timezone.utc), datetime(2026, 7, 1, 0, 0, tzinfo=timezone.utc).timestamp()
    forecast = project(2500, 5000, reset, now)
    assert abs(forecast["projected"] - 5000) < 1 and abs(forecast["max_daily_until_reset"] - 5000 / 30) < 1 and abs(forecast["cycle_daily_budget"] - 5000 / 30) < 1
    assert parse_args([]).days == 30 and parse_args(["--last-7-days"]).days == 7 and parse_args(["--today"]).days == 1
    assert _markdown_cell("mise WARN missing: python@3.14.2") == "`mise WARN missing: python@3.14.2`"
    print("selftest OK")


def _local_report(args) -> None:
    now = datetime.now(timezone.utc); start, end = _period(now, args.days); credits, contexts = collect_local_usage(), collect_context_usage(); tool_events, cache_stats = collect_tool_usage(start); tools, pressure = aggregate_tools(tool_events, start, end), aggregate_context(contexts, start, end)
    render_local_header(now, args.days, "#"); print()
    if args.sessions: render_sessions(credits, tools, pressure, now, args.days); return
    render_history(credits, tools, now, args.days); print(); render_tools(tools, cache_stats, args.days); print(); render_context(pressure)
    if not args.history: print(); render_sessions(credits, tools, pressure, now, args.days)


def _run_report(args) -> None:
    if args.history or args.sessions: _local_report(args); return
    now = datetime.now(timezone.utc); start, end = _period(now, args.days); credits, contexts = collect_local_usage(), collect_context_usage(); tool_events, cache_stats = collect_tool_usage(start); tools, pressure = aggregate_tools(tool_events, start, end), aggregate_context(contexts, start, end); data, now = _fetch(now)
    render_official(data, now); print(); render_local_header(now, args.days, "##"); print(); render_history(credits, tools, now, args.days); print(); render_tools(tools, cache_stats, args.days); print(); render_context(pressure); print(); render_sessions(credits, tools, pressure, now, args.days)


def main() -> None:
    args = parse_args()
    if args.selftest: _selftest(); return
    original_stdout, buffer = sys.stdout, _MarkdownBuffer()
    try: sys.stdout = buffer; _run_report(args)
    finally: sys.stdout = original_stdout
    _emit_markdown("".join(buffer.parts), args.markdown)


if __name__ == "__main__":
    main()
