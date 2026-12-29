# -*- coding: utf-8 -*-
"""极简 Redis 客户端（纯标准库，RESP 协议），只用于保存页面筛选条件。

配置优先级：环境变量 > 项目根目录 .env 文件。
  REDIS_HOST / REDIS_PORT / REDIS_USER / REDIS_PASSWORD / REDIS_DB / FILTER_REDIS_KEY
"""
import json
import os
import socket

DEFAULT_KEY = "new-select-stock:filters"
DEFAULT_TIMEOUT = 3.0


class RedisError(RuntimeError):
    pass


def load_dotenv(path):
    """读取简单的 KEY=VALUE .env 文件；已存在的环境变量不覆盖。"""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _config():
    host = os.environ.get("REDIS_HOST", "127.0.0.1").strip()
    try:
        port = int(os.environ.get("REDIS_PORT", "6379"))
    except ValueError:
        port = 6379
    user = os.environ.get("REDIS_USER", "").strip()
    password = os.environ.get("REDIS_PASSWORD", "")
    try:
        db = int(os.environ.get("REDIS_DB", "0"))
    except ValueError:
        db = 0
    key = os.environ.get("FILTER_REDIS_KEY", DEFAULT_KEY).strip() or DEFAULT_KEY
    try:
        timeout = float(os.environ.get("REDIS_TIMEOUT", str(DEFAULT_TIMEOUT)))
    except ValueError:
        timeout = DEFAULT_TIMEOUT
    return host, port, user, password, db, key, timeout


def _encode(parts):
    chunks = [b"*%d\r\n" % len(parts)]
    for part in parts:
        data = part if isinstance(part, bytes) else str(part).encode("utf-8")
        chunks.append(b"$%d\r\n" % len(data))
        chunks.append(data)
        chunks.append(b"\r\n")
    return b"".join(chunks)


def _read_reply(fh):
    line = fh.readline()
    if not line:
        raise RedisError("Redis 连接已关闭")
    if not line.endswith(b"\r\n"):
        raise RedisError("Redis 响应格式错误")
    kind, payload = line[:1], line[1:-2]
    if kind == b"+":
        return payload.decode("utf-8", "replace")
    if kind == b"-":
        raise RedisError(payload.decode("utf-8", "replace"))
    if kind == b":":
        try:
            return int(payload)
        except ValueError as exc:
            raise RedisError("Redis 整数响应格式错误") from exc
    if kind == b"$":
        try:
            n = int(payload)
        except ValueError as exc:
            raise RedisError("Redis 批量响应格式错误") from exc
        if n < 0:
            return None
        data = fh.read(n)
        tail = fh.read(2)
        if len(data) != n or tail != b"\r\n":
            raise RedisError("Redis 批量响应长度不匹配")
        return data.decode("utf-8", "replace")
    if kind == b"*":
        try:
            n = int(payload)
        except ValueError as exc:
            raise RedisError("Redis 数组响应格式错误") from exc
        if n < 0:
            return None
        return [_read_reply(fh) for _ in range(n)]
    raise RedisError("未知 Redis 响应类型")


def _command(*parts):
    host, port, user, password, db, _key, timeout = _config()
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except OSError as exc:
        raise RedisError(f"无法连接 Redis {host}:{port}（{exc}）") from exc
    try:
        sock.settimeout(timeout)
        fh = sock.makefile("rwb")
        try:
            if password:
                fh.write(_encode(("AUTH", user, password) if user else ("AUTH", password)))
                fh.flush()
                _read_reply(fh)
            if db:
                fh.write(_encode(("SELECT", db)))
                fh.flush()
                _read_reply(fh)
            fh.write(_encode(parts))
            fh.flush()
            return _read_reply(fh)
        finally:
            try:
                fh.close()
            except OSError:
                pass
    except OSError as exc:
        raise RedisError(f"Redis 通信失败（{exc}）") from exc
    finally:
        try:
            sock.close()
        except OSError:
            pass


def key():
    return _config()[5]


def get_json(redis_key=None):
    raw = _command("GET", redis_key or key())
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RedisError("Redis 中保存的数据不是合法 JSON") from exc


def set_json(value, redis_key=None):
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    reply = _command("SET", redis_key or key(), text)
    if reply != "OK":
        raise RedisError(f"Redis SET 失败：{reply!r}")


def delete(redis_key=None):
    return int(_command("DEL", redis_key or key()) or 0)
