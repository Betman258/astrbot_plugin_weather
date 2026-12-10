"""保存每位用户的默认天气城市。"""

import asyncio
import json
import tempfile
from pathlib import Path


class CityStore:
    def __init__(self, path: Path):
        self._path = path
        self._lock = asyncio.Lock()

    def _read(self) -> dict:
        try:
            users = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(users, dict):
            raise ValueError("个人默认城市文件格式无效")
        return users

    async def get(self, sender_id: str) -> str | dict | None:
        async with self._lock:
            city = self._read().get(sender_id)
        if isinstance(city, str) or (isinstance(city, dict) and city.get("name")):
            return city
        return None

    async def set(self, sender_id: str, city: dict) -> None:
        async with self._lock:
            users = self._read()
            users[sender_id] = city
            self._write(users)

    async def clear(self, sender_id: str) -> None:
        async with self._lock:
            users = self._read()
            if sender_id in users:
                del users[sender_id]
                self._write(users)

    def _write(self, users: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self._path.parent, delete=False
        )
        temporary = Path(handle.name)
        try:
            with handle:
                json.dump(users, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            temporary.replace(self._path)
        finally:
            temporary.unlink(missing_ok=True)
