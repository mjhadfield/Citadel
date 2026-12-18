#!/usr/bin/env python3
"""Citadel Project Board CLI (Python 3 stdlib only — shared by Mike, Claude Code, and Gemini).

Usage:
  board login <enrol-url>                              Enrol this CLI as a Citadel owner device
  board status [--project overland]                    Show live Overland lease, locks, and counts
  board ls [--stage spec] [--for gemini] [--needs-mike] [--json]
  board show <id> [--json]                             Print full spec, status, and comments
  board add "Title" [--stage idea] [--for claude] [--body-file spec.md] [--as claude|gemini|codex|mike]
  board edit <id> [--stage spec] [--for claude] [--files "Source/Overland"] [--body-file spec.md]
  board move <id> <stage>                              Move a Citadel card to another stage
  board check <id> <line-index>                        Toggle a Markdown checkbox on a Citadel card
  board comment <id> "Message" [--as claude|gemini|codex|mike] [--needs-mike]
  board scratch ls [--status review] [--section audio|visual] [--kind options|progress|reference] [--card <id>]
  board scratch show <round-id> [--json]               Show options, metadata, verdicts, and Mike's feedback
  board scratch new "Title" [--section audio|visual] [--kind options|progress|reference] [--card <id>] [--prompt "..."]
  board scratch add-option <round-id> "Label" [--file path] [--note "..."] [--meta-json <json-or-file>] [--as ...]
  board scratch upload-batch <round-id> <manifest.json> [--as claude|gemini|codex|mike] [--ready]
  board scratch ready <round-id>                       Mark options ready for Mike (triggers alert)
  board scratch status <round-id> <status>             Update round status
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


def api_upload(
    cfg: dict[str, str],
    path: str,
    file_path: Path,
    *,
    label: str = "",
    notes: str = "",
    author: str = "mike",
    meta_json: str = "",
) -> Any:
    if not file_path.is_file():
        _die(f"file not found: {file_path}")
    raw_bytes = file_path.read_bytes()
    url = f"{cfg['url'].rstrip('/')}{path}"
    headers = {
        "Cookie": f"hub_device={cfg['cookie']}",
        "X-Hub": "1",
        "User-Agent": f"citadel-board-cli/1.0 ({socket.gethostname()})",
        "X-Filename": urllib.parse.quote(file_path.name),
        "X-Label": urllib.parse.quote(label),
        "X-Notes": urllib.parse.quote(notes),
        "X-Author": urllib.parse.quote(author),
        "Content-Type": "application/octet-stream",
    }
    if meta_json:
        headers["X-Meta-Json"] = urllib.parse.quote(meta_json)
    req = urllib.request.Request(url, data=raw_bytes, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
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


def _read_meta_json_arg(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw.strip()
    if not s:
        return ""
    if s.startswith("@"):
        p = Path(s[1:])
        try:
            s = p.read_text(encoding="utf-8")
        except OSError as exc:
            _die(f"could not read metadata file {p}: {exc}")
    elif not s.startswith("{") and Path(s).is_file():
        try:
            s = Path(s).read_text(encoding="utf-8")
        except OSError as exc:
            _die(f"could not read metadata file {s}: {exc}")
    try:
        parsed = json.loads(s)
    except ValueError as exc:
        _die(f"invalid --meta-json: {exc}")
    if not isinstance(parsed, dict):
        _die("--meta-json must be a JSON object")
    return json.dumps(parsed, separators=(",", ":"), ensure_ascii=False)


def cmd_scratch_ls(args: argparse.Namespace) -> None:
    cfg = load_config()
    qs = [f"project={urllib.parse.quote(args.project)}"]
    if args.all:
        qs.append("archived=true")
    if args.status:
        qs.append(f"status={urllib.parse.quote(args.status)}")
    if args.section:
        qs.append(f"section={urllib.parse.quote(args.section)}")
    if args.kind:
        qs.append(f"round_kind={urllib.parse.quote(args.kind)}")
    if args.card:
        qs.append(f"item_id={urllib.parse.quote(args.card)}")
    data = api_request(cfg, "GET", f"/api/owner/board/scratch?{'&'.join(qs)}")
    rounds = data.get("rounds", [])
    if args.json:
        print(json.dumps(rounds, indent=2))
        return
    if not rounds:
        print("No matching scratchpad rounds.")
        return
    for r in rounds:
        card_s = f" [{r['item_task_id'] or r['item_id']}]" if r.get("item_id") else ""
        picks = f" ({r['pick_count']} picked)" if r.get("pick_count") else ""
        sec = f"{r.get('section', 'visual')}/{r.get('round_kind', 'options')}"
        print(f"{r['id']:<12} {r['status']:<10} {sec:<16} {r['assignee']:<10} {r['option_count']:>2} opts  {r['title']}{card_s}{picks}")


def cmd_scratch_show(args: argparse.Namespace) -> None:
    cfg = load_config()
    q = urllib.parse.quote(args.round_id)
    r = api_request(cfg, "GET", f"/api/owner/board/scratch/{q}")["round"]
    if args.json:
        print(json.dumps(r, indent=2))
        return
    print(f"# {r['title']}")
    print(
        f"ID: {r['id']} | Status: {r['status']} | Section: {r.get('section', 'visual')} | "
        f"Kind: {r.get('round_kind', 'options')} | Pick mode: {r.get('pick_mode', 'single')} | "
        f"Assignee: {r['assignee']} | Created by: {r['created_by']}"
    )
    if r.get("item_id"):
        print(f"Linked card: {r.get('item_title') or r['item_id']} ({r.get('item_task_id') or r['item_id']})")
    if r.get("prompt"):
        print("\n--- Prompt ---")
        print(r["prompt"])
    print("\n--- Options ---")
    opts = r.get("options") or []
    if not opts:
        print("(none yet)")
    for idx, o in enumerate(opts):
        v = o["verdict"].upper() if o["verdict"] != "none" else "    "
        fname = f" [{o['file_name']}]" if o.get("file_name") else ""
        print(f"  {idx + 1}. [{v:<6}] {o['label']}{fname} ({o['kind']}, id={o['id']})")
        meta = o.get("meta") or {}
        if meta:
            summary_bits = []
            for k in ("engine", "preset", "seed", "duration_s", "sample_rate", "channels", "loop", "step_label", "before_after"):
                if k in meta and meta[k] not in (None, ""):
                    summary_bits.append(f"{k}={meta[k]}")
            if summary_bits:
                print(f"       Meta:     {', '.join(summary_bits)}")
            if meta.get("prompt"):
                print(f"       Prompt:   {meta['prompt']}")
        if o.get("notes"):
            print(f"       Notes:    {o['notes']}")
        if o.get("feedback"):
            print(f"       Feedback: {o['feedback']}")
    if r.get("feedback"):
        print("\n--- Overall Feedback ---")
        print(r["feedback"])


def cmd_scratch_new(args: argparse.Namespace) -> None:
    cfg = load_config()
    prompt = _read_body_arg(args.prompt, args.prompt_file) or ""
    payload = {
        "project_slug": args.project,
        "title": args.title,
        "item_id": args.card or "",
        "prompt": prompt,
        "status": args.status,
        "section": args.section,
        "round_kind": args.kind,
        "pick_mode": args.pick_mode,
        "assignee": args.assignee,
        "created_by": args.author,
    }
    res = api_request(cfg, "POST", "/api/owner/board/scratch", payload)
    r = res["round"]
    print(f"Created scratchpad {r['id']} ({r['section']}/{r['round_kind']}, {r['status']}): {r['title']}")


def cmd_scratch_add_option(args: argparse.Namespace) -> None:
    cfg = load_config()
    q = urllib.parse.quote(args.round_id)
    meta_json = _read_meta_json_arg(args.meta_json)
    if args.file:
        res = api_upload(
            cfg,
            f"/api/owner/board/scratch/{q}/options/upload",
            Path(args.file),
            label=args.label,
            notes=args.note or "",
            author=args.author,
            meta_json=meta_json,
        )
    else:
        payload: dict[str, Any] = {"label": args.label, "notes": args.note or "", "added_by": args.author}
        if meta_json:
            payload["meta_json"] = meta_json
        res = api_request(cfg, "POST", f"/api/owner/board/scratch/{q}/options", payload)
    o = res["option"]
    extra = f" ({o['file_name']})" if o.get("file_name") else ""
    print(f"Added option {o['id']} to {o['round_id']}: {o['label']}{extra}")


def cmd_scratch_upload_batch(args: argparse.Namespace) -> None:
    """Upload every audio clip listed in a gen_sfx.py (b-0984abfb) manifest.json into a Scratchpad round."""
    cfg = load_config()
    manifest_path = Path(args.manifest).expanduser().resolve()
    if not manifest_path.is_file():
        _die(f"manifest not found: {manifest_path}")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        _die(f"could not parse {manifest_path}: {exc}")

    entries = raw["clips"] if isinstance(raw, dict) and isinstance(raw.get("clips"), list) else raw
    if not isinstance(entries, list) or not entries:
        _die(f"{manifest_path} has no clip entries")

    q = urllib.parse.quote(args.round_id)
    uploaded = 0
    for idx, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict) or not entry.get("file"):
            _die(f"manifest entry #{idx} is missing 'file'")
        file_ref = Path(str(entry["file"]))
        clip_path = file_ref if file_ref.is_absolute() else (manifest_path.parent / file_ref)
        if not clip_path.is_file():
            _die(f"clip file not found: {clip_path}")
        label = str(entry.get("name") or clip_path.stem)
        meta = {
            k: entry[k]
            for k in ("engine", "prompt", "seed", "preset", "duration_s", "sample_rate", "channels", "loop", "steps")
            if k in entry and entry[k] is not None
        }
        note_bits = []
        if meta.get("engine"):
            note_bits.append(str(meta["engine"]))
        if meta.get("preset"):
            note_bits.append(str(meta["preset"]))
        if meta.get("seed") is not None:
            note_bits.append(f"seed {meta['seed']}")
        notes = " · ".join(note_bits)
        res = api_upload(
            cfg,
            f"/api/owner/board/scratch/{q}/options/upload",
            clip_path,
            label=label,
            notes=notes,
            author=args.author,
            meta_json=json.dumps(meta, separators=(",", ":"), ensure_ascii=False),
        )
        o = res["option"]
        uploaded += 1
        print(f"  [{uploaded}/{len(entries)}] {o['id']}  {o['label']} ({o['file_name']})")

    if args.ready:
        api_request(cfg, "PATCH", f"/api/owner/board/scratch/{q}", {"status": "review"})
        print(f"Uploaded {uploaded} clips to {args.round_id} and marked ready for Mike.")
    else:
        print(f"Uploaded {uploaded} clips to {args.round_id}.")


def cmd_scratch_ready(args: argparse.Namespace) -> None:
    cfg = load_config()
    q = urllib.parse.quote(args.round_id)
    r = api_request(cfg, "PATCH", f"/api/owner/board/scratch/{q}", {"status": "review"})["round"]
    print(f"Scratchpad {r['id']} marked ready for Mike ({r['option_count']} options)")


def cmd_scratch_status(args: argparse.Namespace) -> None:
    cfg = load_config()
    q = urllib.parse.quote(args.round_id)
    r = api_request(cfg, "PATCH", f"/api/owner/board/scratch/{q}", {"status": args.status})["round"]
    print(f"Scratchpad {r['id']} -> {r['status']}")


def cmd_promote(args: argparse.Namespace) -> None:
    cfg = load_config()
    q = urllib.parse.quote(args.id)
    item = api_request(cfg, "GET", f"/api/owner/board/items/{q}")["item"]
    task_id = (args.task_id or item.get("suggested_task_id") or "").strip().lower()
    owner = args.owner or (item.get("assignee") if item.get("assignee") in ("claude", "gemini", "codex", "mike") else "claude")
    raw_files = args.files if args.files is not None else (item.get("files_hint") or "")
    files = [f.strip() for f in raw_files.replace(",", " ").split() if f.strip()]
    if not files:
        die("Promote requires at least one file scope (--files or files_hint on the card).")
    payload: dict[str, Any] = {"task_id": task_id, "owner": owner, "files": files}
    if args.title:
        payload["title"] = args.title
    res = api_request(cfg, "POST", f"/api/owner/board/items/{q}/promote", payload)
    prom = res["promoted"]
    print(f"Promoted {args.id} -> Overland task '{prom['task_id']}' for {prom['owner']} ({', '.join(prom['files'])})")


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
    p_ls.add_argument("--for", dest="assignee", choices=("unassigned", "mike", "claude", "gemini", "codex"))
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
    p_add.add_argument("--for", dest="assignee", default="unassigned", choices=("unassigned", "mike", "claude", "gemini", "codex"))
    p_add.add_argument("--priority", default="normal", choices=("low", "normal", "high", "urgent"))
    p_add.add_argument("--tags", default="")
    p_add.add_argument("--files", default="")
    p_add.add_argument("--body", default=None)
    p_add.add_argument("--body-file", default=None)
    p_add.add_argument("--as", dest="author", default="mike", choices=("mike", "claude", "gemini", "codex"))
    p_add.add_argument("--needs-mike", action="store_true")
    p_add.set_defaults(func=cmd_add)

    p_edit = sub.add_parser("edit", help="Edit an existing Citadel card/spec")
    p_edit.add_argument("id")
    p_edit.add_argument("--title", default=None)
    p_edit.add_argument("--stage", default=None, choices=("idea", "spec", "ready", "in_progress", "review", "done"))
    p_edit.add_argument("--for", dest="assignee", default=None, choices=("unassigned", "mike", "claude", "gemini", "codex"))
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
    p_cm.add_argument("--as", dest="author", default="mike", choices=("mike", "claude", "gemini", "codex"))
    p_cm.add_argument("--needs-mike", action="store_true")
    p_cm.add_argument("--clear-needs-mike", action="store_true")
    p_cm.set_defaults(func=cmd_comment)

    p_pr = sub.add_parser("promote", help="Promote a Citadel spec into an Overland tools/studio task")
    p_pr.add_argument("id")
    p_pr.add_argument("--task-id", default=None, help="Overland task slug (defaults to card's suggested slug)")
    p_pr.add_argument("--for", dest="owner", default=None, choices=("claude", "gemini", "codex", "mike", "unassigned"))
    p_pr.add_argument("--files", default=None, help="Comma- or space-separated file/folder scope")
    p_pr.add_argument("--title", default=None)
    p_pr.set_defaults(func=cmd_promote)

    p_sc = sub.add_parser("scratch", help="Design scratchpad: upload options, inspect picks & feedback")
    sc_sub = p_sc.add_subparsers(dest="scratch_cmd", required=True)

    p_scls = sc_sub.add_parser("ls", help="List scratchpad review rounds")
    p_scls.add_argument("--project", default="overland")
    p_scls.add_argument("--status", choices=("request", "review", "revisions", "decided", "archived"))
    p_scls.add_argument("--section", choices=("audio", "visual", "mixed"))
    p_scls.add_argument("--kind", choices=("options", "progress", "reference"))
    p_scls.add_argument("--card", default=None, help="Filter by linked card or studio task id")
    p_scls.add_argument("--all", action="store_true", help="Include archived rounds")
    p_scls.add_argument("--json", action="store_true")
    p_scls.set_defaults(func=cmd_scratch_ls)

    p_scsh = sc_sub.add_parser("show", help="Show options, verdicts, and Mike's feedback for a round")
    p_scsh.add_argument("round_id")
    p_scsh.add_argument("--json", action="store_true")
    p_scsh.set_defaults(func=cmd_scratch_show)

    p_scnew = sc_sub.add_parser("new", help="Create a new scratchpad round")
    p_scnew.add_argument("title")
    p_scnew.add_argument("--project", default="overland")
    p_scnew.add_argument("--section", default="visual", choices=("audio", "visual", "mixed"))
    p_scnew.add_argument("--kind", default="options", choices=("options", "progress", "reference"))
    p_scnew.add_argument("--pick-mode", default="single", choices=("single", "multi", "combine"))
    p_scnew.add_argument("--card", default="", help="Linked card or studio task id")
    p_scnew.add_argument("--prompt", default=None)
    p_scnew.add_argument("--prompt-file", default=None)
    p_scnew.add_argument("--for", dest="assignee", default="unassigned", choices=("unassigned", "mike", "claude", "gemini", "codex"))
    p_scnew.add_argument("--status", default="request", choices=("request", "review", "revisions", "decided"))
    p_scnew.add_argument("--as", dest="author", default="mike", choices=("mike", "claude", "gemini", "codex"))
    p_scnew.set_defaults(func=cmd_scratch_new)

    p_scopt = sc_sub.add_parser("add-option", aliases=["add"], help="Add a text or media file option to a scratchpad round")
    p_scopt.add_argument("round_id")
    p_scopt.add_argument("label")
    p_scopt.add_argument("--file", default=None, help="Local audio, image, video, or attachment file to upload")
    p_scopt.add_argument("--note", default="", help="Short description or CC0 attribution")
    p_scopt.add_argument("--meta-json", default=None, help="Structured JSON object or path to JSON file")
    p_scopt.add_argument("--as", dest="author", default="mike", choices=("mike", "claude", "gemini", "codex"))
    p_scopt.set_defaults(func=cmd_scratch_add_option)

    p_scbat = sc_sub.add_parser("upload-batch", help="Upload all WAV clips from a gen_sfx.py manifest.json into a round")
    p_scbat.add_argument("round_id")
    p_scbat.add_argument("manifest", help="Path to manifest.json produced by tools/audio/gen_sfx.py")
    p_scbat.add_argument("--as", dest="author", default="claude", choices=("mike", "claude", "gemini", "codex"))
    p_scbat.add_argument("--ready", action="store_true", help="Mark the round ready for Mike after uploading")
    p_scbat.set_defaults(func=cmd_scratch_upload_batch)

    p_scrdy = sc_sub.add_parser("ready", help="Mark a scratchpad round ready for Mike's review")
    p_scrdy.add_argument("round_id")
    p_scrdy.set_defaults(func=cmd_scratch_ready)

    p_scst = sc_sub.add_parser("status", help="Change a scratchpad round's status")
    p_scst.add_argument("round_id")
    p_scst.add_argument("status", choices=("request", "review", "revisions", "decided", "archived"))
    p_scst.set_defaults(func=cmd_scratch_status)

    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
