"""OpenAI 兼容的文本接口。算力在对方服务器上，这里只发请求。"""
from __future__ import annotations

import sqlite3

import httpx

from app.db import save_setting, setting


def profile(conn: sqlite3.Connection) -> dict:
    return {
        "base_url": setting(conn, "base_url", "https://api.openai.com/v1").rstrip("/"),
        "api_key": setting(conn, "api_key", ""),
        "model": setting(conn, "model", ""),
    }


def save_profile(conn: sqlite3.Connection, base_url: str, api_key: str, model: str) -> dict:
    save_setting(conn, "base_url", base_url.strip().rstrip("/"))
    if api_key.strip():
        save_setting(conn, "api_key", api_key.strip())
    save_setting(conn, "model", model.strip())
    conn.commit()
    data = profile(conn)
    data["has_key"] = bool(data["api_key"])
    data["api_key"] = ""
    return data


def public_profile(conn: sqlite3.Connection) -> dict:
    data = profile(conn)
    data["has_key"] = bool(data["api_key"])
    data["api_key"] = ""
    return data


def chat(conn: sqlite3.Connection, system: str, user: str, timeout: float = 180) -> str:
    cfg = profile(conn)
    if not cfg["api_key"] or not cfg["model"]:
        raise RuntimeError("先在「设置」里填写接口地址、密钥和模型名")
    url = cfg["base_url"] + "/chat/completions"
    payload = {
        "model": cfg["model"],
        "temperature": 0.4,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user[:120000]},
        ],
    }
    try:
        response = httpx.post(
            url,
            headers={"Authorization": f"Bearer {cfg['api_key']}"},
            json=payload,
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"接口连不上：{exc}") from exc
    if response.status_code >= 400:
        raise RuntimeError(f"接口返回 {response.status_code}：{response.text[:400]}")
    body = response.json()
    try:
        return (body["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("接口没有返回正文") from exc


def test_connection(conn: sqlite3.Connection) -> str:
    cfg = profile(conn)
    if not cfg["api_key"]:
        raise RuntimeError("还没有填写密钥")
    url = cfg["base_url"] + "/models"
    try:
        response = httpx.get(
            url,
            headers={"Authorization": f"Bearer {cfg['api_key']}"},
            timeout=20,
        )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"接口连不上：{exc}") from exc
    if response.status_code >= 400:
        raise RuntimeError(f"接口返回 {response.status_code}：{response.text[:240]}")
    data = response.json()
    names = []
    for item in data.get("data") or []:
        name = item.get("id") or item.get("name")
        if name:
            names.append(name)
    if not names:
        return "连通，但没有模型列表"
    return "连通，可用模型：" + "、".join(names[:8])
