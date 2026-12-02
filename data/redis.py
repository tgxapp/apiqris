"""Koneksi Redis — simpan invoice & callback webhook (pola sama dengan apisms).

Satu transaksi = satu key: ``apiqris:{ref_id}:{trx_reference}``.

- Saat create invoice : record awal disimpan dengan ``status: "pending"``.
- Saat callback webhook: record yang sama di-update dengan status pembayaran.

Klien (bot) membaca key tersebut untuk mengetahui status terkini.
TTL diatur ``DEPOSIT_TTL`` (2 jam) dan ``DEPOSIT_TTL_PAID`` (30 menit untuk
record lunas); TTL di-reset setiap kali key ditulis ulang.
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from redis.asyncio import Redis

from config.config import DEPOSIT_TTL, DEPOSIT_TTL_PAID, REDIS_URL

WIB = ZoneInfo("Asia/Jakarta")

_redis: Redis | None = None


def get_redis() -> Redis:
    global _redis
    if _redis is None:
        _redis = Redis.from_url(
            REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,
        )
    return _redis


async def close_redis() -> None:
    global _redis
    if _redis is not None:
        try:
            await _redis.aclose()
        except AttributeError:  # redis-py < 5 memakai close()
            await _redis.close()
    _redis = None


def deposit_ttl(record: dict[str, Any] | None = None) -> int:
    """Pilih TTL sesuai status: sudah lunas 30 menit, selain itu 2 jam.

    Status dianggap ``paid`` untuk nilai ``paid``/``success`` (kedua gateway
    memakai istilah berbeda di field ``status`` record).
    """
    status = str((record or {}).get("status") or "").strip().lower()
    return DEPOSIT_TTL_PAID if status in ("paid", "success") else DEPOSIT_TTL


def deposit_key(ref_id: str, trx_reference: str) -> str:
    """Key deposit: ``apiqris:{ref_id}:{trx_reference}``."""
    return f"apiqris:{str(ref_id or '').strip()}:{str(trx_reference or '').strip()}"


def _is_active_pending(record: dict[str, Any] | None) -> bool:
    """True bila record masih menunggu bayar (bukan paid/expired/cancelled).

    Record dikatakan ``pending`` bila status kosong atau ``pending``.
    Bila punya ``expired_at`` yang terparse, harus belum lewat.
    """
    data = record or {}
    status = str(data.get("status") or "").strip().lower()
    if status and status not in ("pending",):
        return False
    expired_at = str(data.get("expired_at") or "").strip()
    if expired_at:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                if datetime.strptime(expired_at[:19], fmt).replace(tzinfo=WIB) < datetime.now(WIB):
                    return False
            except ValueError:
                continue
    return True


async def active_totals() -> set[int]:
    """Kumpulan total_bayar semua record yang masih pending & belum expired.

    Dipakai create invoice agar total yang harus dibayar tidak kembar dengan
    invoice aktif lain. Record paid/expired/cancelled diabaikan — total
    kembar dengan itu tidak masalah.
    """
    totals: set[int] = set()
    try:
        async for key in get_redis().scan_iter(match="apiqris:*:*", count=100):
            raw = await get_redis().get(key)
            if not raw:
                continue
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(record, dict) or not _is_active_pending(record):
                continue
            total = record.get("total_bayar")
            try:
                total = int(total)
            except (TypeError, ValueError):
                continue
            if total > 0:
                totals.add(total)
    except Exception as exc:  # Redis down — jangan blokir create.
        print(f"[REDIS] active_totals gagal: {exc}", flush=True)
    return totals


async def is_total_taken(total: int) -> bool:
    """True bila ``total`` sudah dipakai invoice aktif lain (pending)."""
    return int(total or 0) in await active_totals()


async def save_deposit(ref_id: str, trx_reference: str, data: dict[str, Any]) -> None:
    """Simpan record awal invoice (dipanggil saat create sukses)."""
    key = deposit_key(ref_id, trx_reference)
    ttl = deposit_ttl(data)
    await get_redis().set(key, json.dumps(data), ex=ttl)
    print(f"[REDIS] set {key} ttl={ttl}", flush=True)


async def find_deposit(ref_id: str) -> tuple[str, dict] | None:
    """Cari record invoice untuk ref_id (pola key ``apiqris:{ref_id}:*``)."""
    async for key in get_redis().scan_iter(match=f"apiqris:{ref_id}:*", count=100):
        raw = await get_redis().get(key)
        if raw:
            try:
                return key, json.loads(raw)
            except ValueError:
                continue
    return None


async def get_deposit(ref_id: str, trx_reference: str = "") -> dict | None:
    """Baca record transaksi (``None`` bila tidak ada / sudah expired).

    Bila trx_reference diisi tapi key-nya tidak ketemu, dicari via pola
    ``apiqris:{ref_id}:*`` (trx_reference bisa salah ketik / berubah).
    """
    if trx_reference:
        raw = await get_redis().get(deposit_key(ref_id, trx_reference))
        if raw:
            try:
                return json.loads(raw)
            except ValueError:
                pass
    found = await find_deposit(ref_id)
    return found[1] if found else None


async def update_deposit(ref_id: str, trx_reference: str, fields: dict[str, Any]) -> None:
    """Update record dengan fields dari callback webhook.

    Bila record create sudah ada, fields di-merge ke record itu (field create
    seperti device/nominal/qris_string tetap terjaga). Bila belum ada (mis.
    Redis sempat flush), dibuat record baru dari fields callback saja.
    """
    found = await find_deposit(ref_id)
    if found:
        key, record = found
        record.update(fields)
        if not str(record.get("trx_reference") or "").strip() and trx_reference:
            record["trx_reference"] = trx_reference
    else:
        key = deposit_key(ref_id, trx_reference or "unknown")
        record = {"ref_id": ref_id, "trx_reference": trx_reference, **fields}
    ttl = deposit_ttl(record)
    await get_redis().set(key, json.dumps(record), ex=ttl)
    print(f"[REDIS] set {key} ttl={ttl}", flush=True)
