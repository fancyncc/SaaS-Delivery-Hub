"""Read-only repository grants; models never supply roots or access scope."""
import hashlib
import os
import re
import stat
from pathlib import Path, PurePosixPath

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from backend.agent_errors import reject
from backend.config import get_settings

SUFFIXES = {".py", ".ts", ".tsx", ".js", ".vue", ".css", ".html", ".md", ".toml", ".yml", ".yaml", ".sql", ".sh", ".ps1", ".json"}
EXCLUDED = {"node_modules", "vendor", "dist", "build", "__pycache__", "backups", "uploads"}
ALIASES = {"聊天": ("chat",), "引用": ("citation", "cited_sources", "answer_verification"),
    "记忆": ("memory", "recall"), "权限": ("access", "authorized", "permission"),
    "安全门": ("chat_actions", "capability_route"), "预算": ("budget",), "轨迹": ("trace",),
    "工作流": ("project_planning", "workflow"), "调用": ("tool", "call_tool"), "配置": ("config",),
    "响应时间": ("timeout",), "登录": ("auth", "security"), "检索": ("retrieval",),
    "文件": ("file",), "部署": ("docker",), "队列": ("worker",)}


class RepositoryGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    name: str = Field(min_length=1, max_length=120)
    root: str
    tenant_ids: list[str] = Field(min_length=1)
    user_ids: list[str] = Field(min_length=1)
    project_ids: list[str] = Field(default_factory=list)


def grants(user, project_id=None):
    values = [RepositoryGrant.model_validate(v) for v in get_settings().chat_repositories]
    return {v.id: v for v in values if user.tenant_id in v.tenant_ids and user.user_id in v.user_ids
        and (not v.project_ids or project_id in v.project_ids)}


def binding(row, user):
    identifier = (row.tool_state or {}).get("repository_id")
    grant = grants(user, row.project_id).get(identifier)
    if not grant:
        raise reject("REPOSITORY_UNBOUND", 403)
    return grant


def safe_path(root, relative):
    value = relative.replace("\\", "/")
    parts = PurePosixPath(value).parts
    if not parts or PurePosixPath(value).is_absolute() or any(p in {"..", "."} or p.startswith(".") or ":" in p or p in EXCLUDED for p in parts):
        raise reject("ACCESS_DENIED", 403)
    path = root.joinpath(*parts)
    # Reject every symlink/junction hop, including in-bound links: its target may change.
    current = root
    for part in parts:
        current = current / part
        if current.is_symlink() or (hasattr(current, "is_junction") and current.is_junction()):
            raise reject("ACCESS_DENIED", 403)
    if not path.resolve().is_relative_to(root) or path.suffix.lower() not in SUFFIXES:
        raise reject("ACCESS_DENIED", 403)
    if re.search(r"(?i)(?:^|[._-])(?:private|secret|credentials|password|id_rsa|token)(?:[._-]|$)", path.name):
        raise reject("ACCESS_DENIED", 403)
    return path


def read_text(root, path):
    """Open without following links; validate the opened handle, not just its name."""
    relative = path.relative_to(root)
    if os.name != "nt":
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in relative.parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                os.close(directory)
                directory = child
            descriptor = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
    else:
        descriptor = os.open(path, os.O_RDONLY | os.O_BINARY)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 256000:
            raise reject("EVIDENCE_MISSING", 404)
        if os.name == "nt":
            import ctypes
            import msvcrt
            from ctypes import wintypes
            get_path = ctypes.windll.kernel32.GetFinalPathNameByHandleW
            get_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
            get_path.restype = wintypes.DWORD
            buffer = ctypes.create_unicode_buffer(32768)
            length = get_path(msvcrt.get_osfhandle(stream.fileno()), buffer, len(buffer), 0)
            final = buffer.value.removeprefix("\\\\?\\")
            if not length or length >= len(buffer) or not Path(final).resolve().is_relative_to(root):
                raise reject("ACCESS_DENIED", 403)
        raw = stream.read(256001)
        if len(raw) > 256000:
            raise reject("EVIDENCE_MISSING", 404)
        return raw.decode("utf-8")


def read_source(grant, relative, start=1, lines=160):
    root = Path(grant.root).resolve(strict=True)
    path = safe_path(root, relative)
    if not path.is_file() or path.stat().st_size > 256000:
        raise reject("EVIDENCE_MISSING", 404)
    text = read_text(root, path)
    # Never publish embedded credentials even from an otherwise eligible source file.
    if (re.search(r"(?i)sk-[a-z0-9]{16,}|-----BEGIN .*PRIVATE KEY", text)
            or re.search(r'''(?i)["']?\b(?:[a-z_]*(?:password|api_key|secret|access_token|refresh_token)|authorization|token)\b["']?\s*[:=]\s*["'][^"'\r\n]+["']''', text)):
        raise reject("ACCESS_DENIED", 403)
    rows = text.splitlines()
    stop = min(len(rows), start + lines - 1)
    body = "\n".join(f"{i}: {rows[i-1]}" for i in range(start, stop + 1))
    if not body:
        raise reject("EVIDENCE_MISSING", 404)
    relative = path.relative_to(root).as_posix()
    version = hashlib.sha256(text.encode()).hexdigest()
    return {"id": f"code:{grant.id}:{relative}:{version[:12]}:{start}", "kind": "repository_source",
        "repository_id": grant.id, "title": f"{grant.name} · {relative}", "source": f"授权仓库原文件 · {relative}:L{start}-L{stop}",
        "text": body, "version": version, "location": {"path": relative, "line_start": start, "line_end": stop},
        "scope": "仅当前绑定仓库；文件片段，不代表通读整个仓库"}


def read_repository(row, user, query, path=None, start=1):
    grant = binding(row, user)
    if path:
        return [read_source(grant, path, start)]
    root = Path(grant.root).resolve(strict=True)
    terms = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", query.lower())) - {"code", "file", "source"}
    terms.update(term for word, values in ALIASES.items() if word in query for term in values)
    candidates, checked, scanned_bytes = [], 0, 0
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in EXCLUDED | {"_vendor", "evaluations", "tests"}
            and not Path(directory, d).is_symlink() and not (hasattr(Path(directory, d), "is_junction") and Path(directory, d).is_junction()))
        for filename in sorted(files):
            relative = Path(directory, filename).relative_to(root).as_posix()
            checked += 1
            if checked > 1800 or scanned_bytes > 8000000:
                break
            try:
                candidate = safe_path(root, relative)
                size = candidate.stat().st_size
                if size > 256000:
                    continue
                scanned_bytes += size
                body = read_text(root, candidate)
            except (OSError, UnicodeError, HTTPException):
                continue
            score = sum(4 if t in relative.lower() else 1 for t in terms if t in (relative + "\n" + body).lower())
            if score:
                first = next((i for i, line in enumerate(body.splitlines(), 1) if any(t in line.lower() for t in terms)), 1)
                candidates.append((score, relative, max(1, first - 8)))
        if checked > 1800 or scanned_bytes > 8000000:
            break
    output = []
    for _, relative, line in sorted(candidates, key=lambda v: (-v[0], v[1]))[:4]:
        try:
            output.append(read_source(grant, relative, line))
        except (HTTPException, OSError, UnicodeError):
            continue
    return output


def assert_current(row, user, sources):
    grant = binding(row, user)
    for source in sources:
        if source.get("kind") != "repository_source":
            continue
        current = read_source(grant, source["location"]["path"], source["location"]["line_start"])
        if source["repository_id"] != grant.id or current["version"] != source["version"]:
            raise HTTPException(409, "仓库文件已变化，请重新读取后提问")
