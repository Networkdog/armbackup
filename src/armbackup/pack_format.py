"""Indexed single-blob backup run package format (ARMBKP02).

Layout:
  [0 .. 64)                   Fixed 64-byte preamble:
                                magic (8B): b"ARMBKP02"
                                version (uint16 BE): 2
                                flags (uint16 BE): bit 0 = verified complete
                                header_length (uint32 BE): compressed header length
                                total_length (uint64 BE): exact total .pack size
                                header_sha256 (32B): SHA-256 of compressed header bytes
                                reserved (8B): zeros
  [64 .. 64 + header_length)  Deterministic gzip-compressed JSON header containing
                              manifest, completion marker (if verified), discovery record,
                              and per-resource byte-range chunk table.
  [64 + header_length .. EOF) Concatenated independent gzip frames, one per captured
                              resource envelope, addressable via single HTTP Range GET.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import struct
import zlib
from copy import deepcopy
from typing import Any

from armbackup.contracts import (
    Archive,
    BackupError,
    JsonObject,
    digest,
    encode_json,
    object_value,
)

PACK_MAGIC = b"ARMBKP02"
PACK_VERSION = 2
PREAMBLE_SIZE = 64
PREAMBLE_STRUCT = struct.Struct(">8sHHIQ32s8s")
FLAG_COMPLETE = 0x0001
INITIAL_HEADER_READ_BYTES = 65536
MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024

_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_PACK_BLOB_RE = re.compile(r"^runs/v2/\d{4}/\d{2}/([A-Za-z0-9_-]{1,80})\.pack$")


def pack_blob_name(run_id: str) -> str:
    if not isinstance(run_id, str) or not _SAFE_RUN_ID_RE.fullmatch(run_id):
        raise BackupError("Invalid backup run ID for pack path")
    if len(run_id) >= 8 and run_id[:8].isdigit():
        year, month = run_id[:4], run_id[4:6]
        if "01" <= month <= "12":
            return f"runs/v2/{year}/{month}/{run_id}.pack"
    return f"runs/v2/0000/00/{run_id}.pack"


def is_pack_blob(name: str) -> bool:
    return bool(_PACK_BLOB_RE.fullmatch(name))


def run_id_from_pack_blob(name: str) -> str:
    match = _PACK_BLOB_RE.fullmatch(name)
    if match is None:
        raise BackupError("Invalid v2 backup pack path")
    return match.group(1)


def compress_deterministic(raw: bytes) -> bytes:
    return gzip.compress(raw, compresslevel=6, mtime=0)


def decompress_bounded(
    compressed: bytes,
    label: str,
    *,
    max_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> bytes:
    if not compressed:
        raise BackupError(f"{label}: compressed stream is empty")
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        output = decompressor.decompress(compressed, max_bytes + 1)
        tail = decompressor.flush()
    except zlib.error as exc:
        raise BackupError(f"{label}: invalid gzip stream") from exc
    if len(output) + len(tail) > max_bytes or decompressor.unconsumed_tail:
        raise BackupError(f"{label}: decompressed stream exceeds safety limit")
    if not decompressor.eof or decompressor.unused_data:
        raise BackupError(f"{label}: truncated or trailing bytes in gzip stream")
    return output + tail


def _read_slice(archive: Archive, name: str, offset: int, length: int) -> bytes:
    if offset < 0 or length <= 0:
        raise BackupError("Pack slice requires offset >= 0 and length > 0")
    getter = getattr(archive, "get_range", None)
    if callable(getter):
        raw: Any = getter(name, offset, length)
        if not isinstance(raw, bytes):
            raise BackupError("Archive get_range must return bytes")
        return raw
    full = archive.get(name)
    sliced = full[offset: offset + length]
    if not sliced:
        raise BackupError("Pack slice offset is out of bounds")
    return sliced


def _unpack_preamble(raw: bytes, *, expected_total_length: int | None = None) -> tuple[int, int, int, bytes]:
    if len(raw) < PREAMBLE_SIZE:
        raise BackupError("Backup pack is truncated before 64-byte preamble")
    magic, version, flags, header_len, total_len, header_sha_bytes, reserved = PREAMBLE_STRUCT.unpack(
        raw[:PREAMBLE_SIZE],
    )
    if magic != PACK_MAGIC:
        raise BackupError("Invalid backup pack magic header")
    if version != PACK_VERSION:
        raise BackupError(f"Unsupported backup pack format version: {version}")
    if reserved != b"\x00" * 8:
        raise BackupError("Invalid backup pack reserved header bytes")
    if header_len == 0 or total_len < PREAMBLE_SIZE + header_len:
        raise BackupError("Invalid backup pack header or total byte length")
    if expected_total_length is not None and total_len != expected_total_length:
        raise BackupError("Backup pack size mismatch; snapshot hash mismatch or truncation detected")
    return flags, header_len, total_len, header_sha_bytes


def build_pack(
    run_id: str,
    manifest: JsonObject,
    envelopes: list[JsonObject],
    *,
    complete: JsonObject | None = None,
    discovery: JsonObject | None = None,
    chunk_summaries: dict[str, JsonObject] | None = None,
) -> tuple[str, bytes, JsonObject]:
    """Serializes one backup run into a single self-indexed .pack payload.

    Returns (pack_blob_name, pack_bytes, updated_manifest).
    """
    pack_name = pack_blob_name(run_id)
    ordered_envelopes = sorted(envelopes, key=lambda env: str(env.get("resourceId", "")).lower())

    chunk_blobs: list[bytes] = []
    chunks_meta: list[JsonObject] = []
    by_rid: dict[str, JsonObject] = {}
    running_rel_offset = 0

    for idx, envelope in enumerate(ordered_envelopes):
        rid = str(envelope.get("resourceId", ""))
        rtype = str(envelope.get("resourceType", ""))
        if not rid or not rtype:
            raise BackupError("Pack envelope is missing resourceId or resourceType")
        rid_key = rid.lower()
        if rid_key in by_rid:
            raise BackupError(f"Duplicate resource envelope in backup pack: {rid}")
        raw_bytes = encode_json(envelope)
        env_sha = digest(raw_bytes)
        comp_bytes = compress_deterministic(raw_bytes)
        comp_sha = digest(comp_bytes)
        extra = dict((chunk_summaries or {}).get(rid_key) or {})
        chunk_info: JsonObject = {
            "index": idx,
            "resourceId": rid,
            "resourceIdKey": rid_key,
            "resourceType": rtype,
            "captureApiVersion": str(envelope.get("captureApiVersion", "")),
            "capturedAt": str(envelope.get("capturedAt", "")),
            "chunkOffset": running_rel_offset,
            "length": len(comp_bytes),
            "compressedSha256": comp_sha,
            "envelopeSha256": env_sha,
            "uncompressedBytes": len(raw_bytes),
            **extra,
        }
        chunk_blobs.append(comp_bytes)
        chunks_meta.append(chunk_info)
        by_rid[rid_key] = chunk_info
        running_rel_offset += len(comp_bytes)

    updated_manifest = deepcopy(manifest)
    updated_manifest["formatVersion"] = PACK_VERSION
    updated_manifest["packBlob"] = pack_name
    updated_resources: list[JsonObject] = []
    for raw_entry in updated_manifest.get("resources", []):
        entry = dict(object_value(raw_entry, "manifest resource"))
        if entry.get("status") == "Captured":
            rid_key = str(entry.get("id", "")).lower()
            meta = by_rid.get(rid_key)
            if meta is None:
                raise BackupError(f"Captured manifest resource missing envelope: {entry.get('id')}")
            entry.update({
                "blob": pack_name,
                "pack": pack_name,
                "chunkIndex": meta["index"],
                "chunkOffset": meta["chunkOffset"],
                "length": meta["length"],
                "compressedSha256": meta["compressedSha256"],
                "sha256": meta["envelopeSha256"],
                "bytes": meta["uncompressedBytes"],
            })
        updated_resources.append(entry)
    updated_manifest["resources"] = updated_resources

    manifest_bytes = encode_json(updated_manifest)
    manifest_sha = digest(manifest_bytes)
    final_complete: JsonObject | None = None
    if complete is not None:
        final_complete = {
            **deepcopy(complete),
            "runId": run_id,
            "manifestSha256": manifest_sha,
            "formatVersion": PACK_VERSION,
        }

    header_doc: JsonObject = {
        "schemaVersion": PACK_VERSION,
        "runId": run_id,
        "manifest": updated_manifest,
        "manifestSha256": manifest_sha,
        "complete": final_complete,
        "discovery": deepcopy(discovery) if discovery is not None else None,
        "chunks": chunks_meta,
    }
    compressed_header = compress_deterministic(encode_json(header_doc))
    header_sha_bytes = hashlib.sha256(compressed_header).digest()
    body_bytes = b"".join(chunk_blobs)
    total_length = PREAMBLE_SIZE + len(compressed_header) + len(body_bytes)
    flags = FLAG_COMPLETE if final_complete is not None else 0
    preamble = PREAMBLE_STRUCT.pack(
        PACK_MAGIC,
        PACK_VERSION,
        flags,
        len(compressed_header),
        total_length,
        header_sha_bytes,
        b"\x00" * 8,
    )
    return pack_name, preamble + compressed_header + body_bytes, updated_manifest


def _parse_and_verify_header(
    compressed_header: bytes,
    expected_header_sha: bytes,
    flags: int,
    total_length: int,
    expected_run_id: str | None = None,
) -> JsonObject:
    if hashlib.sha256(compressed_header).digest() != expected_header_sha:
        raise BackupError("Backup pack header hash mismatch")
    raw_header = decompress_bounded(compressed_header, "backup pack header")
    try:
        header = object_value(json.loads(raw_header), "backup pack header")
    except (ValueError, UnicodeError) as exc:
        raise BackupError("Backup pack header contains invalid JSON") from exc
    if header.get("schemaVersion") != PACK_VERSION:
        raise BackupError("Unsupported backup pack header schemaVersion")
    run_id = header.get("runId")
    if not isinstance(run_id, str) or not _SAFE_RUN_ID_RE.fullmatch(run_id):
        raise BackupError("Backup pack header runId is invalid")
    if expected_run_id is not None and run_id != expected_run_id:
        raise BackupError("Backup pack runId does not match path")
    manifest = object_value(header.get("manifest"), "pack manifest")
    if manifest.get("runId") != run_id or manifest.get("schemaVersion") != 1:
        raise BackupError("Backup pack manifest schema or run ID mismatch")
    manifest_sha = digest(encode_json(manifest))
    if header.get("manifestSha256") != manifest_sha:
        raise BackupError("Backup pack manifest hash mismatch")

    complete_raw = header.get("complete")
    complete: JsonObject | None = None
    verified = False
    if complete_raw is not None:
        complete = object_value(complete_raw, "pack completion record")
        if (
            not (flags & FLAG_COMPLETE)
            or complete.get("runId") != run_id
            or complete.get("manifestSha256") != manifest_sha
            or manifest.get("status") != "Captured"
        ):
            raise BackupError("Backup pack completion marker or manifest integrity mismatch")
        verified = True
    elif flags & FLAG_COMPLETE:
        raise BackupError("Backup pack complete flag set without completion record")

    raw_chunks = header.get("chunks")
    if not isinstance(raw_chunks, list):
        raise BackupError("Backup pack chunks table is missing")
    body_offset = PREAMBLE_SIZE + len(compressed_header)
    resolved_chunks: list[JsonObject] = []
    cursor = 0
    for item in raw_chunks:
        chunk = dict(object_value(item, "pack chunk entry"))
        rel_off = chunk.get("chunkOffset")
        length = chunk.get("length")
        comp_sha = chunk.get("compressedSha256")
        env_sha = chunk.get("envelopeSha256")
        if (
            type(rel_off) is not int or rel_off != cursor
            or type(length) is not int or length <= 0
            or not isinstance(comp_sha, str) or len(comp_sha) != 64
            or not isinstance(env_sha, str) or len(env_sha) != 64
        ):
            raise BackupError("Backup pack chunk range metadata is invalid")
        chunk["offset"] = body_offset + rel_off
        resolved_chunks.append(chunk)
        cursor += length

    if body_offset + cursor != total_length:
        raise BackupError("Backup pack chunk table does not match total file length")

    return {
        "runId": run_id,
        "manifest": manifest,
        "complete": complete,
        "discovery": header.get("discovery"),
        "chunks": resolved_chunks,
        "verified": verified,
        "headerLength": len(compressed_header),
        "bodyOffset": body_offset,
        "totalLength": total_length,
    }


def read_pack_header(archive: Archive, pack_name: str, *, expected_run_id: str | None = None) -> JsonObject:
    """Reads and verifies only the preamble + compressed header via bounded Range GET."""
    if expected_run_id is None and is_pack_blob(pack_name):
        expected_run_id = run_id_from_pack_blob(pack_name)
    initial = _read_slice(archive, pack_name, 0, INITIAL_HEADER_READ_BYTES)
    flags, header_len, total_len, header_sha = _unpack_preamble(initial)
    if len(initial) < total_len and len(initial) < INITIAL_HEADER_READ_BYTES:
        raise BackupError("Backup pack is shorter than declared header/total size")
    if len(initial) == total_len or len(initial) > total_len:
        if len(initial) > total_len:
            raise BackupError("Backup pack size mismatch; snapshot hash mismatch or trailing bytes")
    needed = PREAMBLE_SIZE + header_len
    if len(initial) >= needed:
        compressed_header = initial[PREAMBLE_SIZE:needed]
    else:
        rest = _read_slice(archive, pack_name, len(initial), needed - len(initial))
        if len(initial) + len(rest) < needed:
            raise BackupError("Backup pack header is truncated")
        compressed_header = initial[PREAMBLE_SIZE:] + rest
    parsed = _parse_and_verify_header(
        compressed_header, header_sha, flags, total_len, expected_run_id=expected_run_id,
    )
    parsed["packBlob"] = pack_name
    return parsed


def decode_and_verify_chunk(
    chunk_bytes: bytes,
    *,
    expected_length: int,
    compressed_sha256: str,
    envelope_sha256: str,
    expected_resource_id: str = "",
    expected_resource_type: str = "",
) -> JsonObject:
    if len(chunk_bytes) != expected_length or digest(chunk_bytes) != compressed_sha256:
        raise BackupError("Snapshot hash mismatch in backup pack chunk")
    raw_bytes = decompress_bounded(chunk_bytes, "backup pack resource chunk")
    if digest(raw_bytes) != envelope_sha256:
        raise BackupError("Snapshot hash mismatch after decompressing backup pack chunk")
    try:
        envelope = object_value(json.loads(raw_bytes), "snapshot envelope")
    except (ValueError, UnicodeError) as exc:
        raise BackupError("Snapshot envelope contains invalid JSON") from exc
    if expected_resource_id and str(envelope.get("resourceId", "")).lower() != expected_resource_id.lower():
        raise BackupError("Snapshot resource identity mismatch")
    if expected_resource_type and str(envelope.get("resourceType", "")).lower() != expected_resource_type.lower():
        raise BackupError("Snapshot resource type mismatch")
    return envelope


def read_pack_chunk(
    archive: Archive,
    pack_name: str,
    *,
    offset: int,
    length: int,
    compressed_sha256: str,
    envelope_sha256: str,
    expected_resource_id: str = "",
    expected_resource_type: str = "",
) -> JsonObject:
    """Fetches and verifies a single resource envelope via 1 HTTP Range GET."""
    chunk_bytes = _read_slice(archive, pack_name, offset, length)
    return decode_and_verify_chunk(
        chunk_bytes,
        expected_length=length,
        compressed_sha256=compressed_sha256,
        envelope_sha256=envelope_sha256,
        expected_resource_id=expected_resource_id,
        expected_resource_type=expected_resource_type,
    )


def read_pack_resource(archive: Archive, pack_name: str, resource_id: str, *, require_verified: bool = True) -> JsonObject:
    """Reads header + single resource slice from a .pack archive without downloading other resources."""
    header = read_pack_header(archive, pack_name)
    if require_verified and not header["verified"]:
        raise BackupError("Backup completion marker or manifest integrity mismatch")
    target_key = resource_id.lower()
    manifest = header["manifest"]
    manifest_entry = next(
        (entry for entry in manifest.get("resources", []) if str(entry.get("id", "")).lower() == target_key),
        None,
    )
    if manifest_entry is None or manifest_entry.get("status") != "Captured":
        raise BackupError("Resource was not captured")
    chunk_meta = next(
        (chunk for chunk in header["chunks"] if str(chunk.get("resourceIdKey", "")).lower() == target_key),
        None,
    )
    if chunk_meta is None:
        raise BackupError("Captured resource chunk missing from pack index")
    return read_pack_chunk(
        archive,
        pack_name,
        offset=int(chunk_meta["offset"]),
        length=int(chunk_meta["length"]),
        compressed_sha256=str(chunk_meta["compressedSha256"]),
        envelope_sha256=str(chunk_meta["envelopeSha256"]),
        expected_resource_id=resource_id,
        expected_resource_type=str(chunk_meta.get("resourceType", "")),
    )


def verify_pack_bytes(raw: bytes, *, pack_name: str = "", expected_run_id: str | None = None) -> JsonObject:
    """Verifies an entire in-memory .pack byte buffer (header, manifest, completion, and all chunks)."""
    if expected_run_id is None and pack_name and is_pack_blob(pack_name):
        expected_run_id = run_id_from_pack_blob(pack_name)
    flags, header_len, total_len, header_sha = _unpack_preamble(raw, expected_total_length=len(raw))
    compressed_header = raw[PREAMBLE_SIZE: PREAMBLE_SIZE + header_len]
    header = _parse_and_verify_header(
        compressed_header, header_sha, flags, total_len, expected_run_id=expected_run_id,
    )
    manifest = header["manifest"]
    captured_manifest = {
        str(entry.get("id", "")).lower(): entry
        for entry in manifest.get("resources", [])
        if isinstance(entry, dict) and entry.get("status") == "Captured"
    }
    if len(captured_manifest) != len(header["chunks"]):
        raise BackupError("Manifest captured resource count differs from pack chunk count")
    envelopes: list[JsonObject] = []
    for chunk in header["chunks"]:
        offset = int(chunk["offset"])
        length = int(chunk["length"])
        rid = str(chunk["resourceId"])
        rtype = str(chunk["resourceType"])
        m_entry = captured_manifest.get(rid.lower())
        if m_entry is None or m_entry.get("sha256") != chunk["envelopeSha256"]:
            raise BackupError("Manifest resource sha256 mismatch against pack chunk")
        envelope = decode_and_verify_chunk(
            raw[offset: offset + length],
            expected_length=length,
            compressed_sha256=str(chunk["compressedSha256"]),
            envelope_sha256=str(chunk["envelopeSha256"]),
            expected_resource_id=rid,
            expected_resource_type=rtype,
        )
        envelopes.append(envelope)
    return {
        "runId": header["runId"],
        "manifest": manifest,
        "complete": header["complete"],
        "discovery": header["discovery"],
        "chunks": header["chunks"],
        "envelopes": envelopes,
        "verified": header["verified"],
        "packBlob": pack_name,
        "packSize": len(raw),
    }


def read_pack_full(archive: Archive, pack_name: str, *, expected_run_id: str | None = None) -> JsonObject:
    """Downloads and verifies an entire .pack blob in a single GET."""
    raw = archive.get(pack_name)
    return verify_pack_bytes(raw, pack_name=pack_name, expected_run_id=expected_run_id)
