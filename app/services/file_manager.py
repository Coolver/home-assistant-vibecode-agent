"""File management service"""
import asyncio
import os
import hashlib
import stat
import secrets
import shutil
from contextlib import contextmanager, nullcontext
from weakref import WeakValueDictionary
import aiofiles
import yaml
from pathlib import Path
from typing import List, Dict, Optional
import logging

logger = logging.getLogger('ha_cursor_agent')

_BLOCKED_FILENAMES = {"secrets.yaml", ".secrets.yaml"}
_BLOCKED_SUFFIXES = (".key", ".pem", ".crt")
_BLOCKED_STORAGE_EXACT = {"core.config_entries", "cloud", "application_credentials"}
_BLOCKED_STORAGE_PREFIXES = ("auth", "http")


class FileConflictError(Exception):
    """The content changed since the caller read it."""


def revision(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _identity(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Expected a regular file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def atomic_output(path, identity):
    """Publish one complete file in place. New files follow the process umask."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(".ha-write-" + secrets.token_hex(16))
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if identity else 0o666)
    try:
        with os.fdopen(fd, "wb") as stream:
            yield stream
            stream.flush()
            if identity is not None:
                old = path.stat()
                current = os.fstat(fd)
                if (old.st_uid, old.st_gid) != (current.st_uid, current.st_gid):
                    os.fchown(fd, old.st_uid, old.st_gid)
                os.fchmod(fd, stat.S_IMODE(old.st_mode))
            os.fsync(fd)
        if _identity(path) != identity:
            raise FileConflictError("File changed during save. Read it again.")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _replace(path, content, identity):
    with atomic_output(path, identity) as stream:
        stream.write(content.encode("utf-8"))


def restore_file(source, target):
    identity = _identity(target)
    with source.open("rb") as src, atomic_output(target, identity) as dst:
        shutil.copyfileobj(src, dst)
        if identity is None:
            os.fchmod(dst.fileno(), stat.S_IMODE(source.stat().st_mode))


class SensitivePathError(ValueError):
    """Raised when a file API call targets credentials or key material."""


def allow_sensitive_files() -> bool:
    return os.getenv("ALLOW_SENSITIVE_FILES", "false").strip().lower() in ("1", "true", "yes")


def is_sensitive_relative_path(relative_path: str) -> bool:
    """True for files that usually hold credentials.

    Dashboards and the rest of `.storage` (registries, lovelace) stay readable.
    `ALLOW_SENSITIVE_FILES=true` turns the block off.
    """
    if Path(relative_path).name.startswith((".ha_cursor_agent_key", ".ha-write-")):
        return True
    if allow_sensitive_files():
        return False
    rel = relative_path.replace("\\", "/").strip("/")
    if not rel or rel == ".":
        return False
    parts = [part for part in rel.split("/") if part not in ("", ".")]
    collapsed = []
    for part in parts:
        if part == "..":
            if not collapsed:
                return False
            collapsed.pop()
        else:
            collapsed.append(part)
    if not collapsed:
        return False
    name = collapsed[-1]
    if name in _BLOCKED_FILENAMES or name.lower().endswith(_BLOCKED_SUFFIXES):
        return True
    if len(collapsed) >= 2 and collapsed[0] == ".storage":
        storage_name = collapsed[1]
        if storage_name in _BLOCKED_STORAGE_EXACT or storage_name.startswith(_BLOCKED_STORAGE_PREFIXES):
            return True
    return False


class FileManager:
    """Manages Home Assistant configuration files"""
    
    def __init__(self):
        self._locks = WeakValueDictionary()
        self.config_path = Path(os.getenv('CONFIG_PATH', '/config'))
    
    def _get_full_path(self, relative_path: str) -> Path:
        """Get full path from relative path"""
        # Handle "/" as root config directory
        if relative_path == "/" or relative_path == "":
            return self.config_path
        
        # Remove leading slash if present (treat as relative)
        if relative_path.startswith("/"):
            relative_path = relative_path[1:]
        
        full_path = self.config_path / relative_path
        
        # Security: ensure path is within config directory
        if not str(full_path.resolve()).startswith(str(self.config_path.resolve())):
            raise ValueError(f"Path outside config directory: {relative_path}")

        try:
            rel = full_path.resolve().relative_to(self.config_path.resolve()).as_posix()
        except ValueError:
            raise ValueError(f"Path outside config directory: {relative_path}")
        if is_sensitive_relative_path(rel):
            logger.warning(f"Blocked sensitive file: {rel}")
            raise SensitivePathError(
                "This file is blocked because it can contain credentials "
                "(secrets, keys, or Home Assistant auth and config entries). "
                "Set the add-on option allow_sensitive_files to true to allow it."
            )
        
        return full_path
    
    async def list_files(self, directory: str = "", pattern: str = "*") -> List[Dict]:
        """Run recursive traversal and sorting outside the API event loop."""
        return await asyncio.to_thread(self._list_files, directory, pattern)

    def _list_files(self, directory: str, pattern: str) -> List[Dict]:
        try:
            dir_path = self._get_full_path(directory)
            
            if not dir_path.exists():
                return []
            
            files = []
            for item in dir_path.rglob(pattern):
                if item.is_file():
                    rel_path = item.relative_to(self.config_path)
                    if is_sensitive_relative_path(rel_path.as_posix()):
                        continue
                    stat = item.stat()
                    files.append({
                        "path": str(rel_path),
                        "name": item.name,
                        "size": stat.st_size,
                        "modified": stat.st_mtime,
                        "is_yaml": item.suffix in ['.yaml', '.yml']
                    })
            
            return sorted(files, key=lambda x: x['path'])
        except Exception as e:
            logger.error(f"Error listing files: {e}")
            raise
    
    async def read_file(self, file_path: str, suppress_not_found_logging: bool = False) -> str:
        """Read file contents
        
        Args:
            file_path: Relative path to file
            suppress_not_found_logging: If True, FileNotFoundError will be logged as DEBUG instead of ERROR
        """
        try:
            full_path = self._get_full_path(file_path)
            
            if not full_path.exists():
                raise FileNotFoundError(f"File not found: {file_path}")
            
            async with aiofiles.open(full_path, 'r', encoding='utf-8', newline='') as f:
                content = await f.read()
            
            logger.info(f"Read file: {file_path} ({len(content)} bytes)")
            return content
        except FileNotFoundError as e:
            if suppress_not_found_logging:
                logger.debug(f"File not found (expected): {file_path}")
            else:
                logger.error(f"Error reading file {file_path}: {e}")
            raise
        except Exception as e:
            logger.error(f"Error reading file {file_path}: {e}")
            raise
    
    async def write_file(self, file_path: str, content: str, create_backup: bool = True,
                         commit_message: Optional[str] = None, *, expected_revision=None) -> Dict:
        return await self._change(file_path, "write", content, create_backup, commit_message,
                                  expected_revision=expected_revision)

    async def append_file(self, file_path: str, content: str, commit_message: Optional[str] = None,
                          *, validate=None, expected_revision=None) -> Dict:
        return await self._change(file_path, "append", content, True, commit_message,
                                  validate=validate, expected_revision=expected_revision)

    async def delete_file(self, file_path: str, *, create_backup=True) -> Dict:
        return await self._change(file_path, "delete", "", create_backup, None)

    async def _change(self, file_path, action, content, backup, message, **options):
        # Keep locks until the worker actually stops, including on client disconnect.
        task = asyncio.create_task(self._change_locked(file_path, action, content, backup,
                                                       message, **options))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def _change_locked(self, file_path, action, content, backup, message,
                             validate=None, expected_revision=None):
        from app.services.git_manager import git_manager

        requested = self._get_full_path(file_path)
        if action == "delete" and requested.is_symlink():
            raise ValueError("Refusing to delete a symbolic link or its target")
        path = requested.resolve()
        lock = self._locks.setdefault(path, asyncio.Lock())
        # Appends deliberately read the latest value. Replacements/deletes
        # queued behind another mutation must not silently overwrite its result.
        if action != "append" and lock.locked():
            raise FileConflictError("Another edit is in progress. Read the file again.")
        async with lock:
            identity = _identity(path)
            if action == "delete" and identity is None:
                raise FileNotFoundError(file_path)
            previous = ""
            if identity is not None and (action == "append" or expected_revision is not None):
                previous = await self.read_file(file_path)
            if expected_revision is not None:
                actual = revision(previous) if identity else "missing"
                if actual != expected_revision:
                    raise FileConflictError("File changed. Read it again and merge your edits.")
            updated = previous + "\n" + content if action == "append" and previous else content
            if validate:
                await asyncio.to_thread(validate, file_path, updated)

            versioned = git_manager.git_versioning_auto and git_manager.repo is not None
            result = {"success": True, "path": file_path, "backup": None, "commit": None}
            async with git_manager._git_lock if versioned else nullcontext():
                if versioned and identity and backup and not git_manager.processing_request:
                    result["backup"] = await git_manager.commit_file_locked(
                        path, f"Backup before {action}: {file_path}")
                if action == "delete":
                    if _identity(path) != identity:
                        raise FileConflictError("File changed before deletion.")
                    path.unlink()
                else:
                    await asyncio.to_thread(_replace, path, updated, identity)
                    result.update(size=len(updated), revision=revision(updated))
                if versioned:
                    try:
                        result["commit"] = await git_manager.commit_file_locked(
                            path, message or f"{action.title()} file: {file_path}")
                    except Exception:
                        # The edit is already visible. Retrying an append would duplicate it.
                        result["warning"] = "File changed but Git commit failed. Check pending changes."
            if action == "append":
                result.update(added_bytes=len(content.encode()), total_size=len(updated),
                              git_commit=result["commit"])
            return result

    async def parse_yaml(self, file_path: str) -> Dict:
        """Parse YAML file"""
        try:
            content = await self.read_file(file_path)
            data = yaml.safe_load(content)
            return data or {}
        except yaml.YAMLError as e:
            logger.error(f"YAML parse error in {file_path}: {e}")
            raise ValueError(f"Invalid YAML: {e}")
        except Exception as e:
            logger.error(f"Error parsing YAML {file_path}: {e}")
            raise

# Global instance
file_manager = FileManager()

