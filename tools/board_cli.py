#!/usr/bin/env python3
"""Citadel Project Board CLI (Python 3 stdlib only — shared by Mike, Claude Code, and Gemini).

Usage:
  board login <enrol-url>                              Enrol this CLI as a Citadel owner device
  board status [--project overland]                    Show live Overland lease, locks, and counts
  board ls [--stage spec] [--for gemini] [--needs-mike] [--json]
  board show <id> [--json]                             Print full spec, status, and comments
  board add "Title" [--stage idea] [--for claude] [--body-file spec.md] [--as claude|gemini|mike]
  board edit <id> [--stage spec] [--for claude] [--files "Source/Overland"] [--body-file spec.md]
  board move <id> <stage>                              Move a Citadel card to another stage
  board check <id> <line-index>                        Toggle a Markdown checkbox on a Citadel card
  board comment <id> "Message" [--as claude|gemini|mike] [--needs-mike]
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

XDG_CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
CONFIG_DIR = XDG_CONFIG / "citadel-board"
CONFIG_FILE = CONFIG_DIR / "config.json"
FALLBACK_PADD_CONFIG = XDG_CONFIG / "citadel-padd" / "config.json"


def _die(msg: str, code: int = 1) -> None:
    print(f"board: {msg}", file=sys.stderr)
    raise SystemExit(code)


def load_config() -> dict[str, str]:
    path = CONFIG_FILE if CONFIG_FILE.is_file() else (FALLBACK_PADD_CONFIG if FALLBACK_PADD_CONFIG.is_file() else None)
    if path is None:
        _die("not logged in yet. Run: board login <enrol-link-from-Settings-Screens>")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        _die(f"couldn't read {path}: {exc}")
    if not cfg.get("url") or not cfg.get("cookie"):
        _die(f"incomplete config in {path}; re-run board login <enrol-link>")
    return cfg


def save_config(url: str, cookie: str, device_name: str = "") -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(CONFIG_DIR, 0o700)
    CONFIG_FILE.write_text(
        json.dumps({"url": url.rstrip("/"), "cookie": cookie, "device": device_name}, indent=2) + "\n",
        encoding="utf-8",
    )
    os.chmod(CONFIG_FILE, 0o600)


def api_request(cfg: dict[str, str], method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    url = f"{cfg['url'].rstrip('/')}{path}"
    headers = {
        "Cookie": f"hub_device={cfg['cookie']}",
        "X-Hub": "1",
        "User-Agent": f"citadel-board-cli/1.0 ({socket.gethostname()})",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        detail = raw
        try:
            detail = json.loads(raw).get("detail", raw)
        except ValueError:
            pass
        _die(f"HTTP {exc.code}: {detail}")
    except urllib.error.URLError as exc:
        _die(f"could not reach Citadel at {cfg['url']}: {exc.reason}")


def cmd_login(args: argparse.Namespace) -> None:
    raw = args.enrol_url.strip()
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc or "/enrol/" not in parts.path:
        _die("expected a Citadel enrolment URL like http://127.0.0.1:8080/enrol/<token>")
    base_url = f"{parts.scheme}://{parts.netloc}"
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    req = urllib.request.Request(raw, data=b"", method="POST", headers={"User-Agent": "citadel-board-cli/1.0"})
    try:
        opener.open(req, timeout=15)
    except urllib.error.HTTPError as exc:
        _die(f"enrolment failed (HTTP {exc.code}). Generate a fresh owner link in Settings → Screens.")
    except urllib.error.URLError as exc:
        _die(f"could not reach {base_url}: {exc.reason}")
    cookie_val = next((c.value for c in jar if c.name == "hub_device"), "")
    if not cookie_val:
        _die("enrolment succeeded without a hub_device cookie — link may have expired.")
    save_config(base_url, cookie_val, socket.gethostname())
    print(f"Logged in to {base_url}. Credentials saved to {CONFIG_FILE}")


def _fmt_ts(ts: int | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _read_body_arg(body: str | None, body_file: str | None) -> str | None:
    if body_file:
        if body_file == "-":
            return sys.stdin.read()
        try:
            return Path(body_file).read_text(encoding="utf-8")
        except OSError as exc:
            _die(f"could not read {body_file}: {exc}")
    return body


def cmd_status(args: argparse.Namespace) -> None:
    cfg = load_config()
    data = api_request(cfg, "GET", f"/api/owner/board?project={urllib.parse.quote(args.project)}")
    if args.json:
        print(json.dumps(data, indent=2))
        return
    counts = data.get("counts", {})
    print(f"Project: {data['project']['name']} ({data['project']['slug']})")
    print(
        "Stages:  "
        + "  ".join(f"{k}={counts.get(k, 0)}" for k in ("idea", "spec", "ready", "in_progress", "review", "done"))
        + f"  needs_mike={data.get('needs_mike', 0)}"
    )
    st = data.get("studio") or {}
    if st.get("available"):
        lease = st.get("lease")
        print(f"Lease:   {lease['agent']} ({lease['what']})" if lease else "Lease:   free")
        locks = st.get("locks") or []
        if locks:
            print("Locks:")
            for k in locks:
                print(f"  - {k['path']} ({k['task']})")
        else:
            print("Locks:   none")


def cmd_ls(args: argparse.Namespace) -> None:
    cfg = load_config()
    data = api_request(cfg, "GET", f"/api/owner/board?project={urllib.parse.quote(args.project)}")
    items = data.get("items", [])
    if args.stage:
        items = [i for i in items if i["stage"] == args.stage]
    if args.assignee:
        items = [i for i in items if i["assignee"] == args.assignee]
    if args.needs_mike:
        items = [i for i in items if i["needs_mike"] and i["stage"] != "done"]
    if not args.all and not args.stage:
        items = [i for i in items if i["stage"] != "done"]

    if args.json:
        print(json.dumps(items, indent=2))
        return
    if not items:
        print("No matching cards.")
        return
    for item in items:
        id_col = item.get("linked_task_id") or item["id"]
        flags = []
        if item.get("source") != "board":
            flags.append("studio")
        if (item.get("studio") or {}).get("status") == "landed" and item["stage"] == "review":
            flags.append("landed")
        if (item.get("studio") or {}).get("sent_back"):
            flags.append("sent back")
        if item.get("needs_mike") and item["stage"] != "done":
            flags.append("NEEDS-MIKE")
        flag_s = f" [{', '.join(flags)}]" if flags else ""
        print(f"{id_col:<24} {item['stage']:<11} {item['assignee']:<10} {item['title']}{flag_s}")


def cmd_show(args: argparse.Namespace) -> None:
    cfg = load_config()
    q = urllib.parse.quote(args.id, safe=":")
    data = api_request(cfg, "GET", f"/api/owner/board/items/{q}?project={urllib.parse.quote(args.project)}")
    item = data["item"]
    if args.json:
        print(json.dumps(item, indent=2))
        return
    print(f"# {item['title']}")
    print(
        f"ID: {item['id']} | Stage: {item['stage']} | Assignee: {item['assignee']} | "
        f"Priority: {item['priority']} | Source: {item['source']}"
    )
    if item.get("files_hint"):
        print(f"Files: {item['files_hint']}")
    if item.get("tags"):
        print(f"Tags: {', '.join(item['tags'])}")
    if item.get("needs_mike"):
        print("Flag: NEEDS MIKE")
    st = item.get("studio")
    if st:
        print(f"Studio: status={st['status']} branch={st.get('branch') or '-'} sha={(st.get('sha') or '-')[:8]}")
        if st.get("questions"):
            print(f"Question for Mike: {st['questions']}")
    print("\n--- Spec ---")
    print(item.get("body") or "(empty)")
    comments = item.get("comments") or []
    if comments:
        print("\n--- Notes & Comments ---")
        for c in comments:
            print(f"[{_fmt_ts(c['created_at'])}] {c['author']}: {c['body']}")


def cmd_add(args: argparse.Namespace) -> None:
    cfg = load_config()
    body = _read_body_arg(args.body, args.body_file) or ""
    tags = [t.strip() for t in (args.tags or "").split(",") if t.strip()]
    payload = {
        "project_slug": args.project,
        "title": args.title,
        "stage": args.stage,
        "assignee": args.assignee,
        "priority": args.priority,
        "tags": tags,
        "files_hint": args.files or "",
        "body": body,
        "needs_mike": bool(args.needs_mike),
        "created_by": args.author,
    }
    res = api_request(cfg, "POST", "/api/owner/board/items", payload)
    item = res["item"]
    print(f"Created {item['id']} ({item['stage']}): {item['title']}")


def cmd_edit(args: argparse.Namespace) -> None:
    cfg = load_config()
    payload: dict[str, Any] = {}
    if args.title is not None:
        payload["title"] = args.title
    if args.stage is not None:
        payload["stage"] = args.stage
    if args.assignee is not None:
        payload["assignee"] = args.assignee
    if args.priority is not None:
        payload["priority"] = args.priority
    if args.files is not None:
        payload["files_hint"] = args.files
    if args.tags is not None:
        payload["tags"] = [t.strip() for t in args.tags.split(",") if t.strip()]
    body = _read_body_arg(args.body, args.body_file)
    if body is not None:
        payload["body"] = body
    if args.needs_mike:
        payload["needs_mike"] = True
    elif args.clear_needs_mike:
        payload["needs_mike"] = False
    if not payload:
        _die("nothing to update")
    q = urllib.parse.quote(args.id, safe=":")
    res = api_request(cfg, "PATCH", f"/api/owner/board/items/{q}", payload)
    item = res["item"]
    print(f"Updated {item['id']} ({item['stage']}): {item['title']}")


def cmd_move(args: argparse.Namespace) -> None:
    cfg = load_config()
    q = urllib.parse.quote(args.id, safe=":")
    res = api_request(cfg, "PATCH", f"/api/owner/board/items/{q}", {"stage": args.stage})
    item = res["item"]
    print(f"Moved {item['id']} -> {item['stage']}")


def cmd_check(args: argparse.Namespace) -> None:
    cfg = load_config()
    q = urllib.parse.quote(args.id, safe=":")
    res = api_request(cfg, "POST", f"/api/owner/board/items/{q}/toggle-check", {"line_index": args.line_index})
    item = res["item"]
    print(f"Checklist {item['id']}: {item['check_done']}/{item['check_total']} done")


def cmd_comment(args: argparse.Namespace) -> None:
    cfg = load_config()
    payload: dict[str, Any] = {"body": args.message, "author": args.author}
    if args.needs_mike:
        payload["needs_mike"] = True
    elif args.clear_needs_mike:
        payload["needs_mike"] = False
    q = urllib.parse.quote(args.id, safe=":")
    res = api_request(cfg, "POST", f"/api/owner/board/items/{q}/comments", payload)
    print(f"Posted comment {res['comment']['id']} on {res['comment']['item_id']} as {res['comment']['author']}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="board", description="Citadel Project Board CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_login = sub.add_parser("login", help="Enrol this CLI with a Citadel owner link")
    p_login.add_argument("enrol_url")
    p_login.set_defaults(func=cmd_login)

    p_st = sub.add_parser("status", help="Show live project status, lease, and locks")
    p_st.add_argument("--project", default="overland")
    p_st.add_argument("--json", action="store_true")
    p_st.set_defaults(func=cmd_status)

    p_ls = sub.add_parser("ls", help="List cards on the board")
    p_ls.add_argument("--project", default="overland")
    p_ls.add_argument("--stage", choices=("idea", "spec", "ready", "in_progress", "review", "done"))
    p_ls.add_argument("--for", dest="assignee", choices=("unassigned", "mike", "claude", "gemini"))
    p_ls.add_argument("--needs-mike", action="store_true")
    p_ls.add_argument("--all", action="store_true", help="Include completed cards")
    p_ls.add_argument("--json", action="store_true")
    p_ls.set_defaults(func=cmd_ls)

    p_show = sub.add_parser("show", help="Show full spec and comments for a card or studio task")
    p_show.add_argument("id")
    p_show.add_argument("--project", default="overland")
    p_show.add_argument("--json", action="store_true")
    p_show.set_defaults(func=cmd_show)

    p_add = sub.add_parser("add", help="Add a new idea or feature spec")
    p_add.add_argument("title")
    p_add.add_argument("--project", default="overland")
    p_add.add_argument("--stage", default="idea", choices=("idea", "spec", "ready", "in_progress", "review", "done"))
    p_add.add_argument("--for", dest="assignee", default="unassigned", choices=("unassigned", "mike", "claude", "gemini"))
    p_add.add_argument("--priority", default="normal", choices=("low", "normal", "high", "urgent"))
    p_add.add_argument("--tags", default="")
    p_add.add_argument("--files", default="")
    p_add.add_argument("--body", default=None)
    p_add.add_argument("--body-file", default=None)
    p_add.add_argument("--as", dest="author", default="mike", choices=("mike", "claude", "gemini"))
    p_add.add_argument("--needs-mike", action="store_true")
    p_add.set_defaults(func=cmd_add)

    p_edit = sub.add_parser("edit", help="Edit an existing Citadel card/spec")
    p_edit.add_argument("id")
    p_edit.add_argument("--title", default=None)
    p_edit.add_argument("--stage", default=None, choices=("idea", "spec", "ready", "in_progress", "review", "done"))
    p_edit.add_argument("--for", dest="assignee", default=None, choices=("unassigned", "mike", "claude", "gemini"))
    p_edit.add_argument("--priority", default=None, choices=("low", "normal", "high", "urgent"))
    p_edit.add_argument("--tags", default=None)
    p_edit.add_argument("--files", default=None)
    p_edit.add_argument("--body", default=None)
    p_edit.add_argument("--body-file", default=None)
    p_edit.add_argument("--needs-mike", action="store_true")
    p_edit.add_argument("--clear-needs-mike", action="store_true")
    p_edit.set_defaults(func=cmd_edit)

    p_mv = sub.add_parser("move", help="Move a Citadel card to another stage")
    p_mv.add_argument("id")
    p_mv.add_argument("stage", choices=("idea", "spec", "ready", "in_progress", "review", "done"))
    p_mv.set_defaults(func=cmd_move)

    p_chk = sub.add_parser("check", help="Toggle a checklist checkbox by 0-based line index")
    p_chk.add_argument("id")
    p_chk.add_argument("line_index", type=int)
    p_chk.set_defaults(func=cmd_check)

    p_cm = sub.add_parser("comment", help="Add a comment or handoff note to a card or studio task")
    p_cm.add_argument("id")
    p_cm.add_argument("message")
    p_cm.add_argument("--as", dest="author", default="mike", choices=("mike", "claude", "gemini"))
    p_cm.add_argument("--needs-mike", action="store_true")
    p_cm.add_argument("--clear-needs-mike", action="store_true")
    p_cm.set_defaults(func=cmd_comment)

    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
