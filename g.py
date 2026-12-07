#!/usr/bin/env python3
"""Generate an Obsidian-style galaxy map with three.js r68.

Point it at an Obsidian vault or any directory. Vaults become notes and
wikilinks. Directories become a folder map cut off by --depth so a large
tree does not become an unreadable galaxy. Writes index.html that loads
three.js/build/three.js. Open that file directly.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TEXT_EXTS = {
    ".txt", ".md", ".py", ".js", ".json", ".html", ".css", ".sh",
    ".bat", ".c", ".cpp", ".h", ".rs", ".go", ".yaml", ".yml",
    ".xml", ".ini", ".cfg", ".log", ".csv", ".glsl",
}

PALETTE = [
    "#5ec8ff", "#ffb020", "#c084fc", "#3dd68c",
    "#ff5d73", "#7aa2ff", "#f4f7ff", "#ff8ad4",
    "#e6c07b", "#56d6c2",
]

REVISION_RE = re.compile(r"""REVISION:\s*['"]68['"]""")
WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]")
TAG_RE = re.compile(r"(#[A-Za-z][A-Za-z0-9_\-/]*)")
URL_RE = re.compile(r"(https?://[^\s\)\]>]+)")

DEFAULT_DEPTH = 2
PREVIEW_CHARS = 1000
TEXT_LIMIT = 80_000
BRIDGE_PORT = 8765


def script_dir() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def unit_hash(seed: str) -> float:
    digest = hashlib.md5(seed.encode("utf-8")).hexdigest()
    return int(digest[:8], 16) / 0xFFFFFFFF


def assert_r68(three_dir: str) -> None:
    """Refuse anything that is not the three.js r68 tag and r68 sources."""
    three_dir = os.path.abspath(three_dir)
    src_three = os.path.join(three_dir, "src", "Three.js")
    build_three = os.path.join(three_dir, "build", "three.js")
    if not os.path.isdir(three_dir):
        raise SystemExit(f"three.js directory not found: {three_dir}")
    if not os.path.isfile(src_three) or not os.path.isfile(build_three):
        raise SystemExit(
            "three.js is missing src/Three.js or build/three.js; "
            "expected the r68 tag checkout."
        )

    src_text = open(src_three, encoding="utf-8", errors="replace").read()
    build_text = open(build_three, encoding="utf-8", errors="replace").read(4000)
    if not REVISION_RE.search(src_text) or not REVISION_RE.search(build_text):
        raise SystemExit(
            "three.js sources are not revision 68. This generator only supports the r68 tag."
        )

    git_meta = os.path.join(three_dir, ".git")
    if not os.path.exists(git_meta):
        raise SystemExit(
            "three.js has no .git metadata. Check out tag r68 and run again."
        )
    try:
        tag = subprocess.check_output(
            ["git", "describe", "--tags", "--exact-match", "HEAD"],
            cwd=three_dir,
            stderr=subprocess.STDOUT,
            text=True,
        ).strip()
    except subprocess.CalledProcessError as exc:
        detail = (exc.output or "").strip()
        raise SystemExit(
            "three.js must be checked out exactly at tag r68 "
            f"({detail or 'git describe failed'})."
        ) from exc
    if tag != "r68":
        raise SystemExit(
            f"three.js is at tag {tag}. This generator only supports tag r68."
        )


def int_to_hex(rgb_int: int) -> str:
    if not isinstance(rgb_int, int):
        return "#5ec8ff"
    return f"#{rgb_int & 0xFFFFFF:06x}"


def make_preview(full: str) -> str:
    ext = os.path.splitext(full)[1].lower()
    if ext not in TEXT_EXTS:
        return "[No text preview]"
    try:
        size = os.path.getsize(full)
    except OSError as exc:
        return f"[unreadable: {exc}]"
    if size > 1_500_000 and ext != ".md":
        return "[File too large to preview]"
    try:
        with open(full, encoding="utf-8", errors="replace") as handle:
            chunk = handle.read(6000)
    except OSError as exc:
        return f"[unreadable: {exc}]"
    if ext == ".js" and full.endswith(".min.js"):
        return chunk[:180] + ("…" if len(chunk) > 180 else "")
    lines = chunk.splitlines()
    if len(lines) <= 2 and len(chunk) > 240:
        return chunk[:180] + "…"
    text = "\n".join(lines[:36])
    if len(text) > PREVIEW_CHARS:
        return text[:PREVIEW_CHARS] + "…"
    return text


def area_palette(names: list[str]) -> dict[str, str]:
    ordered = sorted(names, key=lambda name: (name != "root", name == "unresolved", name))
    return {name: PALETTE[index % len(PALETTE)] for index, name in enumerate(ordered)}


def parse_directory(target: str, max_depth: int) -> tuple[list[dict], list[tuple[str, str]]]:
    """Folder and file stars. Links follow the tree, and walk stops at max_depth.

    The target itself is depth 0. A folder at max_depth is included, along
    with the files inside it, and its subfolders are not.
    """
    root_name = os.path.basename(os.path.abspath(target)) or target
    nodes: dict[str, dict] = {}
    links: list[tuple[str, str]] = []

    for dirpath, dirnames, filenames in os.walk(target):
        dirnames[:] = sorted(name for name in dirnames if not name.startswith("."))
        rel = os.path.relpath(dirpath, target).replace("\\", "/")
        depth = 0 if rel == "." else rel.count("/") + 1
        if depth > max_depth:
            dirnames[:] = []
            continue
        if depth == max_depth:
            dirnames[:] = []

        folder_id = "." if rel == "." else rel
        area = "root" if folder_id == "." else rel.split("/", 1)[0]
        parent_id = None
        if rel != ".":
            parent_rel = os.path.dirname(rel).replace("\\", "/")
            parent_id = "." if parent_rel in ("", ".") else parent_rel
        nodes[folder_id] = {
            "id": folder_id,
            "label": root_name if folder_id == "." else os.path.basename(rel),
            "area": area,
            "kind": "folder",
            "path": os.path.abspath(dirpath),
            "url": "",
            "tags": ["#folder", f"#{area}"],
            "preview": "Folder " + (root_name if rel == "." else rel),
        }
        if parent_id:
            links.append((parent_id, folder_id))

        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            file_rel = fname if rel == "." else f"{rel}/{fname}"
            ext = os.path.splitext(fname)[1].lower()
            label = os.path.splitext(fname)[0] if ext == ".md" else fname
            tag_ext = ext.lstrip(".") or "file"
            nodes[file_rel] = {
                "id": file_rel,
                "label": label,
                "area": area,
                "kind": "file",
                "path": os.path.abspath(os.path.join(dirpath, fname)),
                "url": "",
                "tags": [f"#{area}", f"#{tag_ext}"],
                "preview": make_preview(os.path.join(dirpath, fname)),
            }
            links.append((folder_id, file_rel))

    return list(nodes.values()), links


def load_graph_json(vault: str) -> tuple[dict, list[tuple[str, str]]]:
    config = {
        "centerStrength": 0.52,
        "repelStrength": 10.0,
        "linkStrength": 1.0,
        "linkDistance": 140.0,
        "nodeSizeMultiplier": 1.0,
    }
    groups: list[tuple[str, str]] = []
    path = os.path.join(vault, ".obsidian", "graph.json")
    if not os.path.isfile(path):
        return config, groups
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[warn] Could not parse graph.json: {exc}")
        return config, groups
    for key in config:
        if key in data and isinstance(data[key], (int, float)):
            config[key] = float(data[key])
    for group in data.get("colorGroups", []):
        query = str(group.get("query", "")).strip()
        rgb = group.get("color", {}).get("rgb", 14701138)
        if query:
            groups.append((query, int_to_hex(rgb if isinstance(rgb, int) else 14701138)))
    return config, groups


def first_url(content: str) -> str:
    match = URL_RE.search(content)
    if not match:
        return ""
    return match.group(1).rstrip(".,;:\"'")


def group_matches(query: str, node: dict) -> bool:
    text = query.strip()
    if not text:
        return False
    lowered = text.lower()
    if lowered.startswith("path:"):
        return lowered[5:].strip() in node["id"].lower()
    if lowered.startswith("tag:"):
        lowered = lowered[4:].strip()
    token = lowered.lstrip("#")
    if any(token and token in tag.lstrip("#").lower() for tag in node["tags"]):
        return True
    if token and (token in node["id"].lower() or token in node["label"].lower()):
        return True
    return lowered in node["preview"].lower()


def resolve_wikilink(raw: str, ids: set[str], stems: dict[str, list[str]]) -> str | None:
    norm = raw.strip().replace("\\", "/").strip("/")
    if not norm:
        return None
    if norm.lower().endswith(".md"):
        norm = norm[:-3]
    if norm in ids:
        return norm
    matches = stems.get(norm.split("/")[-1], [])
    if len(matches) == 1 and "/" not in norm:
        return matches[0]
    for cand in matches:
        if cand == norm or cand.endswith("/" + norm):
            return cand
    return None


def parse_obsidian(vault: str) -> tuple[list[dict], list[tuple[str, str]], dict]:
    """Markdown notes, [[wikilinks]], tags, and .obsidian/graph.json colors."""
    config, color_groups = load_graph_json(vault)
    found: dict[str, dict] = {}

    for dirpath, dirnames, filenames in os.walk(vault):
        dirnames[:] = sorted(name for name in dirnames if not name.startswith("."))
        for fname in sorted(filenames):
            if not fname.lower().endswith(".md"):
                continue
            full = os.path.join(dirpath, fname)
            rel = os.path.relpath(full, vault).replace("\\", "/")
            note_id = rel[:-3]
            try:
                with open(full, encoding="utf-8", errors="replace") as handle:
                    content = handle.read()
            except OSError:
                content = ""
            tags = TAG_RE.findall(content)
            url = first_url(content)
            preview = make_preview(full)
            if url:
                preview = url + "\n\n" + preview
            area = "notes" if "/" not in note_id else note_id.split("/", 1)[0]
            found[note_id] = {
                "id": note_id,
                "label": os.path.basename(note_id),
                "area": area,
                "kind": "note",
                "path": os.path.abspath(full),
                "url": url,
                "tags": tags,
                "preview": preview,
                "out_raw": [link.strip() for link in WIKILINK_RE.findall(content)],
                "color": None,
            }

    stems: dict[str, list[str]] = {}
    for note_id in found:
        stems.setdefault(os.path.basename(note_id), []).append(note_id)

    links: list[tuple[str, str]] = []
    unresolved: dict[str, dict] = {}
    known = set(found)
    for note in list(found.values()):
        for raw in note["out_raw"]:
            dest = resolve_wikilink(raw, known, stems)
            if dest is None:
                dest = raw.strip().replace("\\", "/").strip("/")
                if dest.lower().endswith(".md"):
                    dest = dest[:-3]
                base = dest.split("/")[-1] if dest else ""
                if not dest or dest == note["id"]:
                    continue
                if "/" not in dest and len(stems.get(base, [])) > 1:
                    continue
                if dest not in known and dest not in unresolved:
                    unresolved[dest] = {
                        "id": dest,
                        "label": os.path.basename(dest),
                        "area": "unresolved",
                        "kind": "note",
                        "path": "",
                        "url": first_url(dest) if "://" in dest else "",
                        "tags": ["#unresolved"],
                        "preview": f"# {os.path.basename(dest)}\n\nUnresolved link target.",
                        "out_raw": [],
                        "color": "#666688",
                    }
            if dest != note["id"]:
                links.append((note["id"], dest))
    found.update(unresolved)

    for note in found.values():
        if note["area"] == "unresolved":
            continue
        for query, hex_color in color_groups:
            if group_matches(query, note):
                note["color"] = hex_color
                token = query.strip()
                for prefix in ("tag:", "path:"):
                    if token.lower().startswith(prefix):
                        token = token[len(prefix):].strip()
                token = token.lstrip("#").split("/")[0].split()[0] if token else ""
                if token:
                    note["area"] = token[:40]
                break
        if f"#{note['area']}" not in note["tags"]:
            note["tags"] = [f"#{note['area']}"] + list(note["tags"])

    nodes = []
    for note in found.values():
        nodes.append({
            "id": note["id"],
            "label": note["label"],
            "area": note["area"],
            "kind": note.get("kind", "note"),
            "path": note.get("path", ""),
            "url": note.get("url", ""),
            "tags": note["tags"],
            "preview": note["preview"],
            "color": note["color"],
        })
    return nodes, links, config


def directory_config() -> dict:
    return {
        "centerStrength": 0.52,
        "repelStrength": 10.0,
        "linkStrength": 1.0,
        "linkDistance": 86.0,
        "nodeSizeMultiplier": 1.0,
    }


def assign_positions(nodes: list[dict]) -> None:
    """Lay notes on the XZ plane, one spiral arm per top-level area.

    y stays 0. The highest-degree note sits at the origin. Angles here are
    layout angles on the ground plane, not object yaw.
    """
    groups: dict[str, list[dict]] = {}
    for node in nodes:
        groups.setdefault(node["area"], []).append(node)
    for members in groups.values():
        members.sort(key=lambda node: node["id"])

    hub = max(nodes, key=lambda node: (node["degree"], -len(node["id"])))
    hub["x"] = 0.0
    hub["z"] = 0.0

    areas = sorted(groups, key=lambda name: (name != "root", name == "unresolved", name))
    arm_count = max(1, len(areas))
    for arm_index, area in enumerate(areas):
        arm = (math.pi * 2 * arm_index) / arm_count
        members = [node for node in groups[area] if node is not hub]
        count = max(1, len(members))
        spread = (math.pi / arm_count) * 0.92
        for index, node in enumerate(members):
            along = (index + 0.5) / count
            radius = 160.0 + 1080.0 * math.sqrt(along)
            jitter = unit_hash(node["id"]) - 0.5
            angle = arm + jitter * spread
            node["x"] = math.cos(angle) * radius
            node["z"] = math.sin(angle) * radius


def resolve_mode(target: str, mode: str) -> str:
    has_vault = os.path.isdir(os.path.join(target, ".obsidian"))
    if mode == "auto":
        return "obsidian" if has_vault else "directory"
    return mode


def build_payload(target: str, mode: str, depth: int | None) -> dict:
    source_name = os.path.basename(os.path.abspath(target)) or target
    if mode == "obsidian":
        raw_nodes, directed, config = parse_obsidian(target)
        if not raw_nodes:
            raise SystemExit(f"No markdown notes found in {target}")
        blurb = (
            f"{source_name} is an Obsidian vault. Stars are notes and lines are wikilinks. "
            "Double-click a note to open the first web link in it, such as https://google.com."
        )
    else:
        raw_nodes, directed = parse_directory(target, depth if depth is not None else DEFAULT_DEPTH)
        config = directory_config()
        if not raw_nodes:
            raise SystemExit(f"No files found in {target}")
        blurb = (
            f"{source_name} is a directory map through depth {depth} "
            "(the root folder is depth 0). Deeper folders are left out so the galaxy stays small. "
            "Double-click a folder to open a terminal there. Double-click a file to show its text."
        )

    ordered = sorted(raw_nodes, key=lambda node: node["id"])
    index_of = {node["id"]: index for index, node in enumerate(ordered)}
    outgoing: dict[str, list[str]] = {node["id"]: [] for node in ordered}
    neighbors: dict[str, set[str]] = {node["id"]: set() for node in ordered}
    edges: list[list[int]] = []
    seen_edge: set[tuple[str, str]] = set()
    for src, dest in directed:
        if src not in index_of or dest not in index_of or src == dest:
            continue
        outgoing[src].append(dest)
        neighbors[src].add(dest)
        neighbors[dest].add(src)
        key = (src, dest) if src < dest else (dest, src)
        if key not in seen_edge:
            seen_edge.add(key)
            edges.append([index_of[key[0]], index_of[key[1]]])

    palette = area_palette(sorted({node["area"] for node in ordered}))
    nodes = []
    for node in ordered:
        degree = len(neighbors[node["id"]])
        nodes.append({
            "id": node["id"],
            "label": node["label"],
            "area": node["area"],
            "color": node.get("color") or palette[node["area"]],
            "kind": node.get("kind", "note"),
            "path": node.get("path", ""),
            "url": node.get("url", ""),
            "tags": node["tags"],
            "degree": degree,
            "out": [index_of[dest] for dest in sorted(set(outgoing[node["id"]]))],
            "preview": node["preview"],
            "x": 0.0,
            "z": 0.0,
        })
    assign_positions(nodes)

    counts: dict[str, int] = {}
    colors: dict[str, str] = {}
    for node in nodes:
        counts[node["area"]] = counts.get(node["area"], 0) + 1
        colors.setdefault(node["area"], node["color"])
    area_names = sorted(counts, key=lambda name: (name != "root", name == "unresolved", name))
    areas = [
        {"name": name, "color": colors[name], "count": counts[name]}
        for name in area_names
    ]
    camera = int(640 + 38 * math.sqrt(max(1, len(nodes))))

    return {
        "tag": "r68",
        "revision": "68",
        "mode": mode,
        "sourceName": source_name,
        "depth": depth,
        "blurb": blurb,
        "bridge": f"http://127.0.0.1:{BRIDGE_PORT}",
        "bridgeToken": "",
        "config": config,
        "cameraRadius": camera,
        "areas": areas,
        "nodes": nodes,
        "edges": edges,
    }


def bridge_dir() -> str:
    path = os.path.join(script_dir(), ".galaxy-bridge")
    os.makedirs(path, exist_ok=True)
    return path


def bridge_state_path() -> str:
    return os.path.join(bridge_dir(), "state.json")


def save_bridge_state(state: dict) -> None:
    path = bridge_state_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    os.replace(tmp, path)


def load_bridge_state() -> dict:
    path = bridge_state_path()
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict) and isinstance(data.get("token"), str):
                roots = data.get("roots", [])
                data["roots"] = [item for item in roots if isinstance(item, str)]
                return data
        except (OSError, json.JSONDecodeError):
            pass
    state = {"token": secrets.token_hex(16), "roots": []}
    save_bridge_state(state)
    return state


def register_bridge_root(root: str) -> str:
    state = load_bridge_state()
    real = os.path.realpath(root)
    if real not in state["roots"]:
        state["roots"].append(real)
        save_bridge_state(state)
    return state["token"]


def path_is_inside(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([os.path.realpath(path), os.path.realpath(root)]) == os.path.realpath(root)
    except ValueError:
        return False


def allowed_real_path(raw_path: str) -> str | None:
    if not raw_path:
        return None
    state = load_bridge_state()
    candidate = os.path.realpath(raw_path)
    for root in state["roots"]:
        if path_is_inside(candidate, root):
            return candidate
    return None


def read_file_text(path: str) -> tuple[str, bool]:
    with open(path, "rb") as handle:
        data = handle.read(TEXT_LIMIT + 1)
    truncated = len(data) > TEXT_LIMIT
    text = data[:TEXT_LIMIT].decode("utf-8", errors="replace")
    return text, truncated


def open_terminal(folder: str) -> subprocess.Popen:
    """Open an interactive terminal with folder as its working directory."""
    quoted = shlex.quote(folder)
    commands = []
    if shutil_which("gnome-terminal"):
        commands.append(["gnome-terminal", f"--working-directory={folder}"])
    if shutil_which("xfce4-terminal"):
        commands.append(["xfce4-terminal", f"--working-directory={folder}"])
    if shutil_which("x-terminal-emulator"):
        commands.append(["x-terminal-emulator", f"--working-directory={folder}"])
    if shutil_which("xterm"):
        commands.append(["xterm", "-e", "bash", "-lc", f"cd {quoted} && exec bash"])
    if not commands:
        raise RuntimeError("no terminal emulator is installed")
    errors = []
    for command in commands:
        try:
            return subprocess.Popen(
                command,
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            errors.append(str(exc))
    raise RuntimeError("; ".join(errors) or "could not start a terminal")


def shutil_which(name: str) -> str | None:
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


class ActionHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return

    def end_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            self._send_json({"ok": True, "service": "galaxy-map-bridge"})
            return
        query = urllib.parse.parse_qs(parsed.query)
        token = query.get("token", [""])[0]
        state = load_bridge_state()
        if not token or token != state.get("token"):
            self._send_json({"ok": False, "error": "bridge token rejected"}, status=403)
            return
        raw_path = query.get("path", [""])[0]
        real = allowed_real_path(raw_path)
        if real is None:
            self._send_json({"ok": False, "error": "path is outside the mapped directories"}, status=403)
            return
        if parsed.path == "/terminal":
            if not os.path.isdir(real):
                self._send_json({"ok": False, "error": "not a folder"}, status=400)
                return
            try:
                open_terminal(real)
            except RuntimeError as exc:
                self._send_html(f"Could not open a terminal: {exc}", status=500)
                return
            self._send_html(f"Opening a terminal in {real}.")
            return
        if parsed.path == "/text":
            if not os.path.isfile(real):
                self._send_json({"ok": False, "error": "not a file"}, status=400)
                return
            try:
                text, truncated = read_file_text(real)
            except OSError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=500)
                return
            if query.get("format", ["json"])[0] == "html":
                body = text if text else "(empty file)"
                if truncated:
                    body += "\n\n[truncated]"
                self._send_html_pre(body)
                return
            self._send_json({"ok": True, "text": text, "truncated": truncated})
            return
        self._send_json({"ok": False, "error": "unknown action"}, status=404)

    def _send_json(self, payload: dict, status: int = 200) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, message: str, status: int = 200) -> None:
        body = (
            "<!DOCTYPE html><meta charset='utf-8'><title>Galaxy map</title>"
            f"<p>{html_escape(message)}</p><script>window.close();</script>"
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html_pre(self, text: str) -> None:
        body = (
            "<!DOCTYPE html><meta charset='utf-8'><title>File text</title>"
            "<pre style='white-space:pre-wrap'>"
            f"{html_escape(text)}</pre>"
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def html_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def run_bridge() -> None:
    load_bridge_state()
    server = ThreadingHTTPServer(("127.0.0.1", BRIDGE_PORT), ActionHandler)
    print(f"[ok] action bridge on http://127.0.0.1:{BRIDGE_PORT}")
    server.serve_forever()


def bridge_healthy() -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{BRIDGE_PORT}/health", timeout=0.4) as response:
            return response.status == 200
    except OSError:
        return False


def ensure_bridge() -> bool:
    if bridge_healthy():
        return True
    log_path = os.path.join(bridge_dir(), "bridge.log")
    log_handle = open(log_path, "a", encoding="utf-8")
    try:
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--bridge"],
            start_new_session=True,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            cwd=script_dir(),
        )
    finally:
        log_handle.close()
    for _ in range(25):
        if bridge_healthy():
            return True
        time.sleep(0.1)
    return False


def render_html(payload: dict, three_src: str) -> str:
    blob = json.dumps(payload, ensure_ascii=True).replace("<", "\\u003c")
    html = HTML_TEMPLATE.replace("__THREE_SRC__", three_src)
    html = html.replace("__GRAPH_JSON__", blob)
    return html


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <title>Galaxy map</title>
    <meta name="viewport" content="width=device-width, user-scalable=no, minimum-scale=1.0, maximum-scale=1.0">
    <style>
        html, body {
            margin: 0;
            height: 100%;
            background: #07080d;
            color: #d5dbe8;
            font-family: "Segoe UI", sans-serif;
            overflow: hidden;
        }
        #sidebar {
            position: absolute;
            top: 0;
            left: 0;
            width: 340px;
            height: 100%;
            box-sizing: border-box;
            padding: 16px 16px 12px;
            background: rgba(12, 13, 18, 0.92);
            border-right: 1px solid rgba(192, 132, 252, 0.28);
            display: flex;
            flex-direction: column;
            z-index: 2;
        }
        h1 {
            margin: 0;
            font-size: 15px;
            letter-spacing: 0.14em;
            text-transform: uppercase;
            color: #c084fc;
            font-weight: 600;
        }
        #subtitle {
            margin: 4px 0 12px;
            color: #8b93a7;
            font-size: 12px;
        }
        #search {
            width: 100%;
            box-sizing: border-box;
            padding: 8px 10px;
            border-radius: 4px;
            border: 1px solid rgba(192, 132, 252, 0.45);
            background: #14161f;
            color: #f4f7ff;
            font-size: 13px;
            outline: none;
        }
        #legend {
            display: flex;
            flex-wrap: wrap;
            gap: 6px;
            margin: 10px 0;
        }
        #legend button {
            border: 1px solid rgba(255, 255, 255, 0.12);
            background: #181a24;
            color: #d5dbe8;
            border-radius: 99px;
            padding: 3px 8px;
            font-size: 11px;
            cursor: pointer;
        }
        #legend i {
            display: inline-block;
            width: 8px;
            height: 8px;
            border-radius: 50%;
            margin-right: 5px;
        }
        #results {
            max-height: 160px;
            overflow: auto;
            margin-bottom: 8px;
        }
        #results button {
            display: block;
            width: 100%;
            text-align: left;
            background: transparent;
            color: #c9d2e6;
            border: 0;
            border-bottom: 1px solid rgba(255, 255, 255, 0.05);
            padding: 5px 2px;
            font-size: 12px;
            cursor: pointer;
        }
        #results button:hover { color: #fff; }
        #preview-header {
            font-size: 14px;
            color: #f4f7ff;
            margin-top: 4px;
        }
        #preview-meta {
            color: #8b93a7;
            font-size: 11px;
            margin: 4px 0 8px;
            word-break: break-all;
        }
        #preview-links {
            max-height: 120px;
            overflow: auto;
            margin-bottom: 8px;
        }
        #preview-links button {
            background: transparent;
            border: 0;
            color: #c084fc;
            cursor: pointer;
            font-size: 12px;
            padding: 1px 0;
            display: block;
            text-align: left;
        }
        #preview-content {
            flex: 1;
            overflow: auto;
            margin: 0;
            padding: 8px;
            background: rgba(0, 0, 0, 0.28);
            border-radius: 4px;
            white-space: pre-wrap;
            word-break: break-word;
            font-family: Consolas, monospace;
            font-size: 11px;
            line-height: 1.45;
            color: #c5cedf;
        }
        #help {
            position: absolute;
            right: 16px;
            bottom: 12px;
            z-index: 2;
            color: #9aa4b8;
            font-size: 12px;
            text-shadow: 0 1px 2px #000;
            pointer-events: none;
        }
        #labels {
            position: absolute;
            left: 0;
            top: 0;
            width: 100%;
            height: 100%;
            overflow: hidden;
            pointer-events: none;
            z-index: 1;
        }
        .label {
            position: absolute;
            transform: translate(-50%, -140%);
            color: #eef2fb;
            font-size: 11px;
            white-space: nowrap;
            text-shadow: 0 1px 2px #000, 0 0 6px #000;
        }
    </style>
</head>
<body>
    <div id="sidebar">
        <h1>Galaxy map</h1>
        <div id="subtitle">Galaxy map</div>
        <input id="search" type="text" placeholder="Search notes, paths, or #tags" autocomplete="off">
        <div id="legend"></div>
        <div id="results"></div>
        <div id="preview-header">Select a star</div>
        <div id="preview-meta"></div>
        <div id="preview-links"></div>
        <pre id="preview-content">Click a star to read the note. Search filters the map to matching notes. Drag a star to pin it. Drag empty space to orbit. Middle-drag to pan. Scroll to zoom.</pre>
    </div>
    <div id="help">Double-click a star for its action · left-drag orbit · middle-drag pan · scroll zoom</div>
    <div id="labels"></div>
    <div id="boot" style="display:none">loading</div>

    <script src="__THREE_SRC__" onerror="document.getElementById('boot').textContent='missing three.js'"></script>
    <script>
        var GRAPH = __GRAPH_JSON__;

        if (!window.THREE || String(THREE.REVISION) !== "68") {
            document.getElementById("boot").textContent = "three.js revision is not 68";
            throw new Error("three.js r68 required");
        }

        var nodes = GRAPH.nodes;
        var edges = GRAPH.edges;
        var cfg = GRAPH.config;

        var scene, camera, renderer, projector;
        var sprites = [];
        var textureByColor = {};
        var lineObj = null;
        var lineGeom = null;
        var hiObj = null;
        var hiGeom = null;

        var camTarget = new THREE.Vector3(0, 0, 0);
        var camPanTarget = new THREE.Vector3(0, 0, 0);
        var camRadius = GRAPH.cameraRadius || 1900;
        var camTheta = 0.9;
        var camPhi = 0.72;

        var draggedSprite = null;
        var dragOffset = new THREE.Vector3();
        var lastPanHit = null;
        var orbiting = false;
        var panning = false;
        var pointerMoved = false;
        var prevMouse = { x: 0, y: 0 };
        var selected = -1;
        var hovered = -1;
        var focusIndex = -1;
        var labelScratch = new THREE.Vector3();
        var labelNodes = [];
        var frameCount = 0;

        init();
        animate();

        function init() {
            scene = new THREE.Scene();
            camera = new THREE.PerspectiveCamera(55, window.innerWidth / window.innerHeight, 1, 20000);
            projector = new THREE.Projector();

            for (var i = 0; i < nodes.length; i++) {
                var node = nodes[i];
                node.visible = true;
                node.vx = 0;
                node.vz = 0;
                node.fx = 0;
                node.fz = 0;
                var sizeMult = cfg.nodeSizeMultiplier || 1;
                node.baseScale = Math.min(64, (12 + Math.log(node.degree + 1) * 8) * sizeMult);

                var material = new THREE.SpriteMaterial({
                    map: textureFor(node.color),
                    blending: THREE.AdditiveBlending,
                    transparent: true,
                    depthWrite: false,
                    opacity: 0.95
                });
                var sprite = new THREE.Sprite(material);
                sprite.position.set(node.x, 0, node.z);
                sprite.scale.set(node.baseScale, node.baseScale, 1);
                sprite.userData = { index: i };
                scene.add(sprite);
                sprites.push(sprite);
            }

            rebuildLines();
            buildLegend();

            try {
                renderer = new THREE.WebGLRenderer({ antialias: true });
            } catch (err) {
                renderer = new THREE.CanvasRenderer();
            }
            renderer.setClearColor(0x07080d, 1);
            renderer.setSize(window.innerWidth, window.innerHeight);
            renderer.domElement.style.position = "absolute";
            renderer.domElement.style.top = "0";
            renderer.domElement.style.left = "0";
            renderer.domElement.style.zIndex = "0";
            document.body.appendChild(renderer.domElement);

            var dom = renderer.domElement;
            dom.addEventListener("mousedown", onMouseDown, false);
            window.addEventListener("mousemove", onMouseMove, false);
            window.addEventListener("mouseup", onMouseUp, false);
            dom.addEventListener("wheel", onWheel, false);
            dom.addEventListener("mousewheel", onWheel, false);
            dom.addEventListener("DOMMouseScroll", onWheel, false);
            dom.addEventListener("dblclick", onDoubleClick, false);
            dom.addEventListener("contextmenu", function (event) {
                event.preventDefault();
            }, false);
            window.addEventListener("resize", onResize, false);
            document.getElementById("search").addEventListener("input", applySearch, false);

            var labels = document.getElementById("labels");
            for (var n = 0; n < 48; n++) {
                var el = document.createElement("div");
                el.className = "label";
                el.style.display = "none";
                labels.appendChild(el);
                labelNodes.push(el);
            }

            var frameReport = runFrameChecks();
            var depthLabel = (GRAPH.depth === null || GRAPH.depth === undefined)
                ? ""
                : " · depth " + GRAPH.depth;
            document.title = "Galaxy map — " + GRAPH.sourceName;
            document.getElementById("subtitle").textContent =
                GRAPH.sourceName + " · " + GRAPH.mode + depthLabel +
                " · " + nodes.length + " notes · " + edges.length + " links";
            document.getElementById("boot").textContent =
                "ready " + nodes.length + " " + frameReport;
            document.getElementById("preview-content").textContent = GRAPH.blurb;
            var help = document.getElementById("help");
            if (GRAPH.mode === "obsidian") {
                help.textContent = "Double-click a note to open its first web link · left-drag orbit · middle-drag pan · scroll zoom";
            } else {
                help.textContent = "Double-click a folder for a terminal · double-click a file to show its text · left-drag orbit · middle-drag pan · scroll zoom";
            }
        }

        function textureFor(color) {
            if (!textureByColor[color]) {
                var canvas = particleCanvas(color);
                var tex = new THREE.Texture(canvas);
                tex.needsUpdate = true;
                textureByColor[color] = tex;
            }
            return textureByColor[color];
        }

        function particleCanvas(hexColor) {
            var canvas = document.createElement("canvas");
            canvas.width = 64;
            canvas.height = 64;
            var context = canvas.getContext("2d");
            var rgb = hexToRgb(hexColor);
            var gradient = context.createRadialGradient(32, 32, 0, 32, 32, 32);
            gradient.addColorStop(0, "rgba(255,255,255,1)");
            gradient.addColorStop(0.22, "rgba(" + rgb.r + "," + rgb.g + "," + rgb.b + ",1)");
            gradient.addColorStop(0.55, "rgba(" + Math.floor(rgb.r * 0.35) + "," + Math.floor(rgb.g * 0.35) + "," + Math.floor(rgb.b * 0.45) + ",0.55)");
            gradient.addColorStop(1, "rgba(0,0,0,0)");
            context.fillStyle = gradient;
            context.fillRect(0, 0, 64, 64);
            return canvas;
        }

        function hexToRgb(hex) {
            var num = parseInt(String(hex).replace("#", ""), 16);
            return {
                r: (num >> 16) & 255,
                g: (num >> 8) & 255,
                b: num & 255
            };
        }

        function rebuildLines() {
            if (lineObj) {
                scene.remove(lineObj);
                lineGeom.dispose();
            }
            lineGeom = new THREE.Geometry();
            for (var i = 0; i < edges.length; i++) {
                var a = edges[i][0];
                var b = edges[i][1];
                if (!nodes[a].visible || !nodes[b].visible) {
                    continue;
                }
                lineGeom.vertices.push(sprites[a].position, sprites[b].position);
            }
            if (lineGeom.vertices.length === 0) {
                lineGeom.vertices.push(new THREE.Vector3(), new THREE.Vector3());
            }
            var material = new THREE.LineBasicMaterial({
                color: 0x9bb4d0,
                transparent: true,
                opacity: 0.28,
                depthWrite: false
            });
            lineObj = new THREE.Line(lineGeom, material, THREE.LinePieces);
            lineObj.frustumCulled = false;
            scene.add(lineObj);
            setHighlight(hovered);
        }

        function setHighlight(index) {
            if (hiObj) {
                scene.remove(hiObj);
                hiGeom.dispose();
                hiObj = null;
                hiGeom = null;
            }
            if (index < 0 || !nodes[index].visible) {
                return;
            }
            hiGeom = new THREE.Geometry();
            var seen = {};
            var outs = nodes[index].out;
            for (var i = 0; i < outs.length; i++) {
                var other = outs[i];
                if (!nodes[other].visible || seen[other]) {
                    continue;
                }
                seen[other] = true;
                hiGeom.vertices.push(sprites[index].position, sprites[other].position);
            }
            for (var j = 0; j < edges.length; j++) {
                var a = edges[j][0];
                var b = edges[j][1];
                var otherIndex = a === index ? b : b === index ? a : -1;
                if (otherIndex < 0 || seen[otherIndex] || !nodes[otherIndex].visible) {
                    continue;
                }
                seen[otherIndex] = true;
                hiGeom.vertices.push(sprites[index].position, sprites[otherIndex].position);
            }
            if (hiGeom.vertices.length === 0) {
                return;
            }
            var material = new THREE.LineBasicMaterial({
                color: 0xf4f7ff,
                transparent: true,
                opacity: 0.9,
                depthWrite: false
            });
            hiObj = new THREE.Line(hiGeom, material, THREE.LinePieces);
            hiObj.frustumCulled = false;
            scene.add(hiObj);
        }

        function buildLegend() {
            var legend = document.getElementById("legend");
            for (var i = 0; i < GRAPH.areas.length; i++) {
                (function (area) {
                    var button = document.createElement("button");
                    button.type = "button";
                    button.innerHTML = '<i style="background:' + area.color + '"></i>' + area.name + " " + area.count;
                    button.onclick = function () {
                        document.getElementById("search").value = "#" + area.name;
                        applySearch();
                    };
                    legend.appendChild(button);
                })(GRAPH.areas[i]);
            }
        }

        function applySearch() {
            var query = document.getElementById("search").value.replace(/^\s+|\s+$/g, "").toLowerCase();
            var results = document.getElementById("results");
            results.innerHTML = "";
            var shown = 0;
            for (var i = 0; i < nodes.length; i++) {
                var node = nodes[i];
                var haystack = (node.id + " " + node.label + " " + (node.url || "") + " " + node.tags.join(" ") + " " + node.preview).toLowerCase();
                var match = !query || haystack.indexOf(query) !== -1;
                node.visible = match;
                sprites[i].visible = match;
                if (match && shown < 30) {
                    shown += 1;
                    (function (index) {
                        var button = document.createElement("button");
                        button.type = "button";
                        button.textContent = nodes[index].id;
                        button.onclick = function () {
                            selectNode(index, true);
                        };
                        results.appendChild(button);
                    })(i);
                }
            }
            if (selected >= 0 && !nodes[selected].visible) {
                selected = -1;
            }
            rebuildLines();
            paintPreview();
        }

        function stepPhysics() {
            var cell = cfg.linkDistance * 1.35;
            var repelCut = cell * 1.15;
            var repelCutSq = repelCut * repelCut;
            var buckets = {};
            var i;

            for (i = 0; i < nodes.length; i++) {
                nodes[i].fx = 0;
                nodes[i].fz = 0;
                if (!nodes[i].visible) {
                    continue;
                }
                var gx = Math.floor(sprites[i].position.x / cell);
                var gz = Math.floor(sprites[i].position.z / cell);
                var key = gx + "," + gz;
                if (!buckets[key]) {
                    buckets[key] = [];
                }
                buckets[key].push(i);
            }

            for (i = 0; i < nodes.length; i++) {
                if (!nodes[i].visible) {
                    continue;
                }
                var sp = sprites[i];
                nodes[i].fx += -sp.position.x * cfg.centerStrength * 0.0035;
                nodes[i].fz += -sp.position.z * cfg.centerStrength * 0.0035;
                var gx2 = Math.floor(sp.position.x / cell);
                var gz2 = Math.floor(sp.position.z / cell);
                var ox, oz, k;
                for (ox = -1; ox <= 1; ox++) {
                    for (oz = -1; oz <= 1; oz++) {
                        var bucket = buckets[(gx2 + ox) + "," + (gz2 + oz)];
                        if (!bucket) {
                            continue;
                        }
                        for (k = 0; k < bucket.length; k++) {
                            var j = bucket[k];
                            if (j <= i) {
                                continue;
                            }
                            var dx = sprites[j].position.x - sp.position.x;
                            var dz = sprites[j].position.z - sp.position.z;
                            var distSq = dx * dx + dz * dz;
                            if (distSq < 0.25) {
                                dx = 0.5;
                                dz = 0.0;
                                distSq = 0.25;
                            } else if (distSq > repelCutSq) {
                                continue;
                            }
                            var dist = Math.sqrt(distSq);
                            var force = (cfg.repelStrength * 140.0) / distSq;
                            var fx = (dx / dist) * force;
                            var fz = (dz / dist) * force;
                            nodes[i].fx -= fx;
                            nodes[i].fz -= fz;
                            nodes[j].fx += fx;
                            nodes[j].fz += fz;
                        }
                    }
                }
            }

            var springK = cfg.linkStrength * 0.018;
            for (i = 0; i < edges.length; i++) {
                var a = edges[i][0];
                var b = edges[i][1];
                if (!nodes[a].visible || !nodes[b].visible) {
                    continue;
                }
                var dx2 = sprites[b].position.x - sprites[a].position.x;
                var dz2 = sprites[b].position.z - sprites[a].position.z;
                var dist2 = Math.sqrt(dx2 * dx2 + dz2 * dz2) || 1;
                var pull = (dist2 - cfg.linkDistance) * springK;
                var fx2 = (dx2 / dist2) * pull;
                var fz2 = (dz2 / dist2) * pull;
                nodes[a].fx += fx2;
                nodes[a].fz += fz2;
                nodes[b].fx -= fx2;
                nodes[b].fz -= fz2;
            }

            var damping = 0.82;
            var maxSpeed = 22;
            for (i = 0; i < nodes.length; i++) {
                if (!nodes[i].visible || sprites[i] === draggedSprite) {
                    nodes[i].vx = 0;
                    nodes[i].vz = 0;
                    continue;
                }
                nodes[i].vx = (nodes[i].vx + nodes[i].fx) * damping;
                nodes[i].vz = (nodes[i].vz + nodes[i].fz) * damping;
                var speed = Math.sqrt(nodes[i].vx * nodes[i].vx + nodes[i].vz * nodes[i].vz);
                if (speed > maxSpeed) {
                    nodes[i].vx = (nodes[i].vx / speed) * maxSpeed;
                    nodes[i].vz = (nodes[i].vz / speed) * maxSpeed;
                }
                sprites[i].position.x += nodes[i].vx;
                sprites[i].position.z += nodes[i].vz;
                sprites[i].position.y = 0;
            }
        }

        function placeCamera() {
            // Single placement for the orbit camera. y is up.
            // theta = 0, phi = pi/2, target at the origin puts the camera at
            // (radius, 0, 0), looking toward -X.
            var sinPhi = Math.sin(camPhi);
            var cosPhi = Math.cos(camPhi);
            camera.position.set(
                camTarget.x + camRadius * sinPhi * Math.cos(camTheta),
                camTarget.y + camRadius * cosPhi,
                camTarget.z + camRadius * sinPhi * Math.sin(camTheta)
            );
            camera.up.set(0, 1, 0);
            camera.lookAt(camTarget);
            camera.updateMatrixWorld();
        }

        function runFrameChecks() {
            var savedTheta = camTheta;
            var savedPhi = camPhi;
            var savedRadius = camRadius;
            camTarget.set(0, 0, 0);
            camPanTarget.set(0, 0, 0);
            camTheta = 0;
            camPhi = Math.PI / 2;
            camRadius = 1000;
            placeCamera();

            var elements = camera.matrixWorld.elements;
            var right = new THREE.Vector3(elements[0], elements[1], elements[2]);
            var back = new THREE.Vector3(elements[8], elements[9], elements[10]);
            var forward = back.clone().negate();
            var viewDot = forward.dot(new THREE.Vector3(-1, 0, 0));
            var expectedRight = new THREE.Vector3().crossVectors(forward, new THREE.Vector3(0, 1, 0));
            right.y = 0;
            expectedRight.y = 0;
            if (right.length() > 0) {
                right.normalize();
            }
            if (expectedRight.length() > 0) {
                expectedRight.normalize();
            }
            var rightDot = right.dot(expectedRight);

            camPhi = 0.7;
            placeCamera();
            var throughCenter = new THREE.Vector3(0, 0, 0.5);
            projector.unprojectVector(throughCenter, camera);
            var direction = throughCenter.sub(camera.position).normalize();
            var planeT = Math.abs(direction.y) < 1e-5 ? 0 : -camera.position.y / direction.y;
            var hitX = camera.position.x + direction.x * planeT;
            var hitZ = camera.position.z + direction.z * planeT;
            var hitOk = Math.abs(hitX) < 1.5 && Math.abs(hitZ) < 1.5 && planeT > 0;

            camTheta = savedTheta;
            camPhi = savedPhi;
            camRadius = savedRadius;
            camTarget.set(0, 0, 0);
            camPanTarget.set(0, 0, 0);

            if (viewDot < 0.9 || rightDot < 0.9 || !hitOk) {
                return "frame-fail view=" + viewDot.toFixed(2) + " right=" + rightDot.toFixed(2);
            }
            return "frame-ok";
        }

        function screenRay(event) {
            var rect = renderer.domElement.getBoundingClientRect();
            var x = ((event.clientX - rect.left) / rect.width) * 2 - 1;
            var y = -((event.clientY - rect.top) / rect.height) * 2 + 1;
            var vector = new THREE.Vector3(x, y, 0.5);
            projector.unprojectVector(vector, camera);
            var direction = vector.sub(camera.position).normalize();
            return new THREE.Raycaster(camera.position, direction);
        }

        function pickSprite(event) {
            var raycaster = screenRay(event);
            var hits = raycaster.intersectObjects(sprites);
            for (var i = 0; i < hits.length; i++) {
                if (hits[i].object.visible) {
                    return hits[i].object;
                }
            }
            return null;
        }

        function intersectPlaneY0(event) {
            var rect = renderer.domElement.getBoundingClientRect();
            var x = ((event.clientX - rect.left) / rect.width) * 2 - 1;
            var y = -((event.clientY - rect.top) / rect.height) * 2 + 1;
            var vector = new THREE.Vector3(x, y, 0.5);
            projector.unprojectVector(vector, camera);
            var direction = vector.sub(camera.position).normalize();
            if (Math.abs(direction.y) < 1e-5) {
                return null;
            }
            var t = -camera.position.y / direction.y;
            if (t < 0) {
                return null;
            }
            return new THREE.Vector3(
                camera.position.x + direction.x * t,
                0,
                camera.position.z + direction.z * t
            );
        }

        function onMouseDown(event) {
            pointerMoved = false;
            prevMouse.x = event.clientX;
            prevMouse.y = event.clientY;
            focusIndex = -1;
            if (event.button === 0) {
                var hit = pickSprite(event);
                if (hit) {
                    draggedSprite = hit;
                    var planePoint = intersectPlaneY0(event);
                    if (planePoint) {
                        dragOffset.set(
                            hit.position.x - planePoint.x,
                            0,
                            hit.position.z - planePoint.z
                        );
                    } else {
                        dragOffset.set(0, 0, 0);
                    }
                    var index = hit.userData.index;
                    nodes[index].vx = 0;
                    nodes[index].vz = 0;
                } else {
                    orbiting = true;
                }
            } else if (event.button === 1 || event.button === 2) {
                panning = true;
                lastPanHit = intersectPlaneY0(event);
                event.preventDefault();
            }
        }

        function onMouseMove(event) {
            var dx = event.clientX - prevMouse.x;
            var dy = event.clientY - prevMouse.y;
            if (dx * dx + dy * dy > 9) {
                pointerMoved = true;
            }
            prevMouse.x = event.clientX;
            prevMouse.y = event.clientY;

            if (draggedSprite) {
                var planePoint = intersectPlaneY0(event);
                if (planePoint) {
                    draggedSprite.position.x = planePoint.x + dragOffset.x;
                    draggedSprite.position.y = 0;
                    draggedSprite.position.z = planePoint.z + dragOffset.z;
                }
                return;
            }
            if (orbiting) {
                camTheta -= dx * 0.005;
                camPhi += dy * 0.005;
                camPhi = Math.max(0.12, Math.min(1.35, camPhi));
                placeCamera();
                return;
            }
            if (panning) {
                var hit = intersectPlaneY0(event);
                if (hit && lastPanHit) {
                    camPanTarget.x += lastPanHit.x - hit.x;
                    camPanTarget.z += lastPanHit.z - hit.z;
                    camTarget.x = camPanTarget.x;
                    camTarget.z = camPanTarget.z;
                    placeCamera();
                    lastPanHit = intersectPlaneY0(event);
                }
                return;
            }

            var hover = pickSprite(event);
            var next = hover ? hover.userData.index : -1;
            if (next !== hovered) {
                hovered = next;
                setHighlight(hovered);
                dimForHover();
            }
        }

        function onMouseUp(event) {
            if (event.button === 0 && !pointerMoved) {
                var hit = pickSprite(event);
                if (hit) {
                    selectNode(hit.userData.index, false);
                }
            }
            if (panning) {
                placeCamera();
            }
            draggedSprite = null;
            orbiting = false;
            panning = false;
            lastPanHit = null;
        }

        function onDoubleClick(event) {
            if (pointerMoved) {
                return;
            }
            var hit = pickSprite(event);
            if (!hit) {
                return;
            }
            var index = hit.userData.index;
            selectNode(index, false);
            activateNode(index);
        }

        function bridgeUrl(action, path, format) {
            var url = GRAPH.bridge + "/" + action +
                "?token=" + encodeURIComponent(GRAPH.bridgeToken || "") +
                "&path=" + encodeURIComponent(path || "");
            if (format) {
                url += "&format=" + encodeURIComponent(format);
            }
            return url;
        }

        function activateNode(index) {
            var node = nodes[index];
            var meta = document.getElementById("preview-meta");
            var content = document.getElementById("preview-content");
            if (GRAPH.mode === "obsidian") {
                if (node.url) {
                    window.open(node.url, "_blank");
                    meta.textContent = "Opened " + node.url;
                    return "url";
                }
                meta.textContent = "No web link in this note.";
                return "no-url";
            }
            if (node.kind === "folder") {
                window.open(bridgeUrl("terminal", node.path), "_blank");
                meta.textContent = "Opening a terminal in " + node.path;
                return "terminal";
            }
            meta.textContent = "Text of " + (node.path || node.id);
            content.textContent = "Reading " + node.label + "…";
            fetch(bridgeUrl("text", node.path))
                .then(function (res) { return res.json(); })
                .then(function (body) {
                    if (!body.ok) {
                        content.textContent = body.error || "Could not read the file.";
                        return;
                    }
                    content.textContent = body.text ? body.text : "(empty file)";
                    if (body.truncated) {
                        content.textContent += "\n\n[truncated]";
                    }
                })
                .catch(function () {
                    window.open(bridgeUrl("text", node.path, "html"), "_blank");
                    content.textContent = "Could not read the file in this page. If the action bridge is running, the text opens in a new tab. Start it with: python3 g.py --bridge";
                });
            return "text";
        }

        function onWheel(event) {
            event.preventDefault();
            var dy = 0;
            if (event.deltaY !== undefined) {
                dy = event.deltaY;
            } else if (event.wheelDelta !== undefined) {
                dy = -event.wheelDelta;
            } else if (event.detail !== undefined) {
                dy = event.detail * 40;
            }
            camRadius *= 1 + Math.max(-0.35, Math.min(0.35, dy * 0.001));
            camRadius = Math.max(90, Math.min(8000, camRadius));
        }

        function onResize() {
            camera.aspect = window.innerWidth / window.innerHeight;
            camera.updateProjectionMatrix();
            renderer.setSize(window.innerWidth, window.innerHeight);
        }

        function dimForHover() {
            for (var i = 0; i < sprites.length; i++) {
                var hot = hovered < 0 || i === hovered || isNeighbor(hovered, i);
                sprites[i].material.opacity = hot ? 0.95 : 0.16;
                var scale = nodes[i].baseScale * ((i === selected || i === hovered) ? 1.28 : 1);
                sprites[i].scale.set(scale, scale, 1);
            }
        }

        function isNeighbor(a, b) {
            if (a < 0 || b < 0) {
                return false;
            }
            var outs = nodes[a].out;
            var k;
            for (k = 0; k < outs.length; k++) {
                if (outs[k] === b) {
                    return true;
                }
            }
            outs = nodes[b].out;
            for (k = 0; k < outs.length; k++) {
                if (outs[k] === a) {
                    return true;
                }
            }
            return false;
        }

        function selectNode(index, focus) {
            selected = index;
            if (focus) {
                focusIndex = index;
            }
            dimForHover();
            setHighlight(index);
            hovered = index;
            paintPreview();
        }

        function paintPreview() {
            var header = document.getElementById("preview-header");
            var meta = document.getElementById("preview-meta");
            var links = document.getElementById("preview-links");
            var content = document.getElementById("preview-content");
            links.innerHTML = "";
            if (selected < 0) {
                header.textContent = "Select a star";
                meta.textContent = "";
                return;
            }
            var node = nodes[selected];
            header.textContent = node.label;
            meta.textContent = node.id + " · " + node.degree + " links · " + node.tags.join(" ");
            if (node.url) {
                meta.textContent += " · " + node.url;
            }
            content.textContent = node.preview || "";

            var seen = {};
            var list = neighborIndexes(selected);
            for (var i = 0; i < list.length; i++) {
                (function (other) {
                    if (seen[other]) {
                        return;
                    }
                    seen[other] = true;
                    var button = document.createElement("button");
                    button.type = "button";
                    button.textContent = "[[" + nodes[other].id + "]]";
                    button.onclick = function () {
                        if (!nodes[other].visible) {
                            document.getElementById("search").value = "";
                            applySearch();
                        }
                        selectNode(other, true);
                    };
                    links.appendChild(button);
                })(list[i]);
            }
        }

        function neighborIndexes(index) {
            var found = [];
            var seen = {};
            var outs = nodes[index].out;
            var i;
            for (i = 0; i < outs.length; i++) {
                seen[outs[i]] = true;
                found.push(outs[i]);
            }
            for (i = 0; i < nodes.length; i++) {
                var incoming = nodes[i].out;
                for (var k = 0; k < incoming.length; k++) {
                    if (incoming[k] === index && !seen[i]) {
                        seen[i] = true;
                        found.push(i);
                    }
                }
            }
            found.sort(function (a, b) {
                if (nodes[a].id < nodes[b].id) {
                    return -1;
                }
                if (nodes[a].id > nodes[b].id) {
                    return 1;
                }
                return 0;
            });
            return found;
        }

        function updateLabels() {
            var minDegree = 999;
            if (camRadius < 2400) {
                minDegree = 18;
            }
            if (camRadius < 1400) {
                minDegree = 8;
            }
            if (camRadius < 800) {
                minDegree = 2;
            }
            if (camRadius < 420) {
                minDegree = 0;
            }
            var wanted = [];
            var i;
            for (i = 0; i < nodes.length; i++) {
                if (!nodes[i].visible) {
                    continue;
                }
                if (i === selected || i === hovered || nodes[i].degree >= minDegree) {
                    wanted.push(i);
                }
            }
            wanted.sort(function (a, b) {
                return nodes[b].degree - nodes[a].degree;
            });
            if (wanted.length > labelNodes.length) {
                wanted = wanted.slice(0, labelNodes.length);
            }
            var width = window.innerWidth;
            var height = window.innerHeight;
            for (i = 0; i < labelNodes.length; i++) {
                if (i >= wanted.length) {
                    labelNodes[i].style.display = "none";
                    continue;
                }
                var index = wanted[i];
                labelScratch.copy(sprites[index].position);
                projector.projectVector(labelScratch, camera);
                if (labelScratch.z < -1 || labelScratch.z > 1) {
                    labelNodes[i].style.display = "none";
                    continue;
                }
                var sx = (labelScratch.x * 0.5 + 0.5) * width;
                var sy = (-labelScratch.y * 0.5 + 0.5) * height;
                if (sx < -40 || sy < -20 || sx > width + 40 || sy > height + 20) {
                    labelNodes[i].style.display = "none";
                    continue;
                }
                labelNodes[i].style.display = "block";
                labelNodes[i].style.left = sx + "px";
                labelNodes[i].style.top = sy + "px";
                labelNodes[i].textContent = nodes[index].label;
            }
        }

        function animate() {
            requestAnimationFrame(animate);
            stepPhysics();
            if (focusIndex >= 0) {
                camPanTarget.x += (sprites[focusIndex].position.x - camPanTarget.x) * 0.08;
                camPanTarget.z += (sprites[focusIndex].position.z - camPanTarget.z) * 0.08;
                if (camRadius > 640) {
                    camRadius += (640 - camRadius) * 0.04;
                }
            }
            camTarget.x += (camPanTarget.x - camTarget.x) * 0.14;
            camTarget.z += (camPanTarget.z - camTarget.z) * 0.14;
            placeCamera();
            if (lineGeom) {
                lineGeom.verticesNeedUpdate = true;
            }
            if (hiGeom) {
                hiGeom.verticesNeedUpdate = true;
            }
            updateLabels();
            renderer.render(scene, camera);
            frameCount += 1;
        }
    </script>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate an Obsidian-style galaxy map of a vault or a directory."
    )
    parser.add_argument(
        "--bridge",
        action="store_true",
        help="Run the local helper that opens a terminal or returns file text. The map page stays a file you open directly.",
    )
    parser.add_argument(
        "target",
        nargs="?",
        help="Obsidian vault or directory to map",
    )
    parser.add_argument(
        "--mode",
        choices=["auto", "directory", "obsidian"],
        default="auto",
        help=(
            "auto uses obsidian when the target contains .obsidian, "
            "otherwise directory (default: auto)"
        ),
    )
    parser.add_argument(
        "--depth",
        type=int,
        default=None,
        help=(
            "Directory mode only. Deepest folder included, counting the root as 0 "
            f"(default: {DEFAULT_DEPTH}). Deeper folders are omitted."
        ),
    )
    parser.add_argument(
        "--three-dir",
        default=os.path.join(script_dir(), "three.js"),
        help="Path to the three.js checkout used to render the map (must be tag r68). Default: ./three.js",
    )
    parser.add_argument(
        "--output",
        default=os.path.join(script_dir(), "index.html"),
        help="HTML file to write. Default: ./index.html",
    )
    args = parser.parse_args()

    if args.bridge:
        run_bridge()
        return

    if not args.target:
        parser.error("target is required")

    target = os.path.abspath(args.target)
    if not os.path.isdir(target):
        parser.error(f"target directory not found: {target}")
    mode = resolve_mode(target, args.mode)
    if mode == "directory":
        depth = DEFAULT_DEPTH if args.depth is None else args.depth
        if depth < 0:
            parser.error("--depth must be 0 or greater")
    else:
        if args.depth is not None:
            print("[warn] --depth is ignored in obsidian mode")
        depth = None

    three_dir = os.path.abspath(args.three_dir)
    assert_r68(three_dir)
    payload = build_payload(target, mode, depth)
    if mode == "directory":
        payload["bridgeToken"] = register_bridge_root(target)
        if ensure_bridge():
            print(f"[ok] action bridge on {payload['bridge']} (terminal and file text)")
        else:
            print("[warn] Action bridge did not start. Directory double-click needs: python3 g.py --bridge")

    out_abs = os.path.abspath(args.output)
    out_dir = os.path.dirname(out_abs) or "."
    os.makedirs(out_dir, exist_ok=True)
    three_src = os.path.relpath(
        os.path.join(three_dir, "build", "three.js"),
        out_dir,
    ).replace("\\", "/")

    html = render_html(payload, three_src)
    with open(out_abs, "w", encoding="utf-8") as handle:
        handle.write(html)

    depth_note = f", depth {depth}" if depth is not None else ""
    print(
        f"[ok] {target} mode {mode}{depth_note}: "
        f"{len(payload['nodes'])} notes, {len(payload['edges'])} links"
    )
    print(f"[ok] wrote {out_abs}")
    print(f"[ok] loads {three_src} (open the HTML file directly)")


if __name__ == "__main__":
    main()
