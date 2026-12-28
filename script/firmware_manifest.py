import json
import os
import re
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

try:
    import requests
except ModuleNotFoundError:
    requests = None


M5BURNER_FIRMWARE_BASE_URL = "https://m5burner.oss-cn-shenzhen.aliyuncs.com/firmware/"

LEGACY_VERSION_FIELDS = [
    "Fs",
    "as",
    "ao",
    "ss",
    "so",
    "s",
    "nb",
    "fs",
    "fo",
    "f",
    "fs2",
    "fo2",
    "f2",
    "invalid",
    "install",
    "analysis_error",
    "analysis_retry",
]

# Campos auxiliares declarados no upstream (3rd/database) que influenciam a
# análise/manifesto e cuja presença/alteração deve disparar reanálise.
AUX_INPUT_FIELDS = ("bootloader", "partitions", "data")

PARTITION_TYPE_APP = 0x00
PARTITION_TYPE_DATA = 0x01
PARTITION_SUBTYPE_SPIFFS = 0x82
PARTITION_SUBTYPE_FAT = 0x81
PARTITION_TABLE_SECTOR_SIZE = 0x1000
PARTITION_TABLE_SCAN_START = 0x8000
PARTITION_TABLE_SCAN_MAX_OFFSET = 0x10000
PARTITION_TABLE_SCAN_SIZE = PARTITION_TABLE_SCAN_MAX_OFFSET + PARTITION_TABLE_SECTOR_SIZE

ESP_IMAGE_MAGIC = 0xE9
ESP_IMAGE_HEADER_LEN = 24
ESP_IMAGE_MAX_SEGMENTS = 16
ESP_IMAGE_HASH_LEN = 32
PARTITION_MAGIC = b"\xAA\x50"
FULL_FLASH_DUMP_SIZES = {4 << 20, 8 << 20, 16 << 20, 32 << 20}


class FirmwareAnalysisError(Exception):
    pass


class TransientDownloadError(Exception):
    """Falha de download que pode não se repetir (rate limit, 5xx, rede)."""


# 403 entra aqui porque o GitHub responde 403 em downloads de release quando
# aplica rate limit; o arquivo existe e deve ser reanalisado depois.
TRANSIENT_HTTP_STATUS = {403, 408, 429, 500, 502, 503, 504}
DOWNLOAD_RETRY_DELAYS = (2, 5, 10)

_TRANSIENT_ERROR_RE = re.compile(
    r"HTTPError: (403|408|429|50[0234])\b|Timeout|ConnectionError|TransientDownloadError"
)


def needs_retry(version: Dict[str, Any]) -> bool:
    """Indica se uma versão marcada como inválida falhou por erro transitório
    e deve ser analisada novamente."""
    if version.get("analysis_retry"):
        return True
    if not version.get("invalid"):
        return False
    return bool(_TRANSIENT_ERROR_RE.search(str(version.get("analysis_error") or "")))


def _is_bot_challenge(response: Any) -> bool:
    """403 de desafio anti-bot (Cloudflare) não passa com novas tentativas."""
    headers = getattr(response, "headers", None) or {}
    return str(headers.get("cf-mitigated") or headers.get("Cf-Mitigated") or "").lower() == "challenge"


def get_with_retry(session: Any, url: str, **kwargs: Any) -> Any:
    """GET que repete em status/erros transitórios. Após esgotar as tentativas
    levanta TransientDownloadError; outros status são devolvidos ao chamador."""
    last_error = ""
    for attempt in range(len(DOWNLOAD_RETRY_DELAYS) + 1):
        if attempt:
            time.sleep(DOWNLOAD_RETRY_DELAYS[attempt - 1])
        try:
            response = session.get(url, **kwargs)
        except Exception as exc:
            if requests is not None and not isinstance(exc, requests.RequestException):
                raise
            last_error = f"{type(exc).__name__}: {exc}"
            continue
        if _is_bot_challenge(response):
            raise FirmwareAnalysisError(f"Blocked by anti-bot challenge (Cloudflare) for url: {url}")
        if response.status_code not in TRANSIENT_HTTP_STATUS:
            return response
        last_error = f"HTTP {response.status_code}"
        try:
            response.close()
        except Exception:
            pass
    raise TransientDownloadError(f"{last_error} for url: {url}")


def current_aux_inputs(version: Dict[str, Any]) -> Dict[str, Any]:
    """Campos auxiliares (bootloader/partitions/data) presentes na versão do
    upstream, isto é, os que deveriam ter sido considerados na análise."""
    return {field: version[field] for field in AUX_INPUT_FIELDS if version.get(field)}


def recorded_aux_inputs(version: Dict[str, Any]) -> Dict[str, Any]:
    """Campos auxiliares que foram efetivamente usados na última análise,
    carimbados dentro de ``install.analysis.aux_inputs`` no downstream."""
    install = version.get("install") or {}
    return install.get("analysis", {}).get("aux_inputs") or {}


def stamp_aux_inputs(version: Dict[str, Any]) -> None:
    """Registra no manifesto quais campos auxiliares foram considerados.

    Só grava quando há campos auxiliares, para não poluir os manifestos dos
    firmwares comuns (sem esses campos) com um ``aux_inputs`` vazio."""
    install = version.get("install")
    if not install:
        return
    aux = current_aux_inputs(version)
    if aux:
        install.setdefault("analysis", {})["aux_inputs"] = aux


def aux_inputs_changed(version: Dict[str, Any]) -> bool:
    """True quando o upstream tem campos auxiliares ainda não refletidos no
    downstream (novos, alterados ou removidos)."""
    return current_aux_inputs(version) != recorded_aux_inputs(version)


def clear_derived_metadata(version: Dict[str, Any]) -> None:
    """Remove metadados derivados para forçar uma reanálise limpa, preservando
    os campos de origem (file/version/bootloader/partitions/data)."""
    for field in LEGACY_VERSION_FIELDS:
        version.pop(field, None)


class RangeReader:
    def __init__(self, url: str, session: Any = None, timeout: int = 20):
        if session is None:
            if requests is None:
                raise RuntimeError("requests is required for remote firmware analysis")
            session = requests
        self.url = url
        self.session = session
        self.timeout = timeout
        self.content_length: int = 0
        self.etag: Optional[str] = None
        self.last_modified: Optional[str] = None
        self.accept_ranges: bool = False
        self.bytes_downloaded: int = 0

    def head(self) -> None:
        try:
            response = self.session.head(self.url, allow_redirects=True, timeout=self.timeout)
            if response.status_code >= 400:
                return
            self._read_headers(response.headers)
        except Exception:
            return

    def _read_headers(self, headers: Dict[str, str]) -> None:
        content_length = headers.get("Content-Length") or headers.get("content-length")
        if content_length:
            try:
                self.content_length = int(content_length)
            except ValueError:
                self.content_length = 0
        self.etag = headers.get("ETag") or headers.get("etag")
        self.last_modified = headers.get("Last-Modified") or headers.get("last-modified")
        accept_ranges = headers.get("Accept-Ranges") or headers.get("accept-ranges") or ""
        self.accept_ranges = "bytes" in accept_ranges.lower()

    def read_header_chunk(self, size: int) -> bytes:
        """Read the first `size` bytes using a Range request.

        If the server ignores Range and returns 200, streams only up to `size`
        bytes and closes the connection early to avoid downloading the full file.
        Returns up to `size` bytes (may be less for small files).
        """
        if size <= 0:
            return b""
        headers = {"Range": f"bytes=0-{size - 1}"}
        response = get_with_retry(self.session, self.url, headers=headers, stream=True, timeout=self.timeout)
        if response.status_code == 206:
            data = response.content
        elif response.status_code == 200:
            self._read_headers(response.headers)
            chunks: List[bytes] = []
            collected = 0
            for chunk in response.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                remaining = size - collected
                chunks.append(chunk[:remaining])
                collected += min(len(chunk), remaining)
                if collected >= size:
                    response.close()
                    break
            data = b"".join(chunks)
        else:
            response.raise_for_status()
            data = b""
        self.bytes_downloaded += len(data)
        return data

    def read_full(self) -> bytes:
        """Download the complete file in a single GET request (no Range header)."""
        response = get_with_retry(self.session, self.url, stream=False, timeout=self.timeout)
        response.raise_for_status()
        if not self.content_length:
            self._read_headers(response.headers)
        data = response.content
        self.bytes_downloaded += len(data)
        return data


def firmware_url(file_value: str) -> str:
    if file_value.startswith("http://") or file_value.startswith("https://"):
        return file_value
    return M5BURNER_FIRMWARE_BASE_URL + file_value


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_target(item: Dict[str, Any]) -> str:
    source = item.get("category") or item.get("name") or item.get("fid") or "unknown"
    text = str(source).strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text or "unknown"


# esp_chip_id_t do ESP-IDF (components/bootloader_support/include/esp_app_format.h),
# gravado no header estendido de toda imagem ESP (bootloader e app).
ESP_CHIP_ID_TO_ESP = {
    0x0000: "32",
    0x0002: "s2",
    0x0005: "c3",
    0x0009: "s3",
    0x000C: "c2",
    0x000D: "c6",
    0x0010: "h2",
    0x0012: "p4",
    0x0014: "c61",
    0x0017: "c5",
}
# Onde uma imagem ESP pode começar: app/bootloader isolado (0x0), bootloader
# em binário merged do ESP32/S2 (0x1000) e do P4/C5 (0x2000).
ESP_IMAGE_PROBE_OFFSETS = (0x0, 0x1000, 0x2000)


def detect_esp_from_image(data: bytes) -> Optional[str]:
    """Lê o chip_id do header estendido de uma imagem ESP. None se não achar."""
    for offset in ESP_IMAGE_PROBE_OFFSETS:
        header = data[offset:offset + ESP_IMAGE_HEADER_LEN]
        if len(header) < ESP_IMAGE_HEADER_LEN or header[0] != ESP_IMAGE_MAGIC:
            continue
        if not 1 <= header[1] <= ESP_IMAGE_MAX_SEGMENTS:
            continue
        chip_id = struct.unpack_from("<H", header, 12)[0]
        if chip_id in ESP_CHIP_ID_TO_ESP:
            return ESP_CHIP_ID_TO_ESP[chip_id]
    return None


def detect_esp_from_url(url: str, session: Any = None) -> Optional[str]:
    """Baixa só o início do binário (bootloader) e detecta o chip pelo header."""
    reader = RangeReader(url, session=session)
    data = reader.read_header_chunk(max(ESP_IMAGE_PROBE_OFFSETS) + ESP_IMAGE_HEADER_LEN)
    return detect_esp_from_image(data)


def detect_esp(first_bytes: bytes) -> str:
    detected = detect_esp_from_image(first_bytes)
    if detected:
        return detected
    return detect_esp_by_strings(first_bytes)


def detect_esp_by_strings(first_bytes: bytes) -> str:
    for token, value in (
        (b"esp32p4", "p4"),
        (b"esp32s2", "s2"),
        (b"esp32s3", "s3"),
        (b"esp32c3", "c3"),
        (b"esp32c5", "c5"),
        (b"esp32c61", "c61"),
        (b"esp32c6", "c6"),
        (b"esp32h2", "h2"),
        (b"esp32e22", "e22"),
    ):
        if token in first_bytes:
            return value
    return "32"


def align_up(value: int, alignment: int) -> int:
    return (value + alignment - 1) // alignment * alignment


def parse_esp_image_size(read_at, source_offset: int, file_size: int = 0) -> int:
    header = read_at(source_offset, ESP_IMAGE_HEADER_LEN)
    if len(header) < ESP_IMAGE_HEADER_LEN or header[0] != ESP_IMAGE_MAGIC:
        raise FirmwareAnalysisError(f"ESP image not found at 0x{source_offset:X}")

    segment_count = header[1]
    if segment_count == 0 or segment_count > ESP_IMAGE_MAX_SEGMENTS:
        raise FirmwareAnalysisError(f"Invalid ESP segment count: {segment_count}")

    hash_appended = bool(header[23])
    cursor = source_offset + ESP_IMAGE_HEADER_LEN
    if file_size and cursor > file_size:
        raise FirmwareAnalysisError("Truncated ESP image header")

    for _ in range(segment_count):
        segment_header = read_at(cursor, 8)
        if len(segment_header) < 8:
            raise FirmwareAnalysisError("Truncated ESP segment header")
        _, data_len = struct.unpack("<II", segment_header)
        cursor += 8
        if file_size and (data_len > file_size or cursor > file_size - data_len):
            raise FirmwareAnalysisError("ESP segment exceeds file size")
        cursor += data_len

    image_end = align_up(cursor, 16) + 1
    if hash_appended:
        image_end += ESP_IMAGE_HASH_LEN
    image_end = align_up(image_end, 16)

    if image_end <= source_offset:
        raise FirmwareAnalysisError("Invalid ESP image size")
    if file_size and image_end > file_size:
        raise FirmwareAnalysisError("ESP image exceeds file size")
    return image_end - source_offset


def parse_partition_table(data: bytes, table_offset: int = 0x8000) -> List[Dict[str, Any]]:
    partitions: List[Dict[str, Any]] = []
    for offset in range(0, len(data) - 31, 32):
        entry = data[offset:offset + 32]
        if entry[:2] == b"\xFF\xFF":
            break
        if entry[:2] != PARTITION_MAGIC:
            if offset == 0:
                return []
            break

        part_type = entry[2]
        subtype = entry[3]
        part_offset, size = struct.unpack("<II", entry[4:12])
        label = entry[12:28].split(b"\x00", 1)[0].decode("ascii", errors="ignore")
        partitions.append(
            {
                "type_id": part_type,
                "subtype_id": subtype,
                "offset": part_offset,
                "size": size,
                "label": label,
                "table_offset": table_offset + offset,
            }
        )
    return partitions


def _is_valid_partition_table(partitions: List[Dict[str, Any]], content_length: int) -> bool:
    app_partitions = [p for p in partitions if p["type_id"] == PARTITION_TYPE_APP]
    if not app_partitions:
        return False

    table_offset = int(partitions[0]["table_offset"])
    min_partition_offset = table_offset + PARTITION_TABLE_SECTOR_SIZE
    for partition in partitions:
        offset = int(partition["offset"])
        size = int(partition["size"])
        if (
            size <= 0
            or offset < min_partition_offset
            or offset % PARTITION_TABLE_SECTOR_SIZE
            or size % PARTITION_TABLE_SECTOR_SIZE
            or offset + size > 0x100000000
        ):
            return False

    return not content_length or any(int(p["offset"]) < content_length for p in app_partitions)


def find_partition_table(data: bytes, content_length: int = 0) -> List[Dict[str, Any]]:
    """Find a plausible embedded table at sector-aligned offsets near the default."""
    last_offset = min(
        PARTITION_TABLE_SCAN_MAX_OFFSET,
        len(data) - PARTITION_TABLE_SECTOR_SIZE,
    )
    for table_offset in range(PARTITION_TABLE_SCAN_START, last_offset + 1, PARTITION_TABLE_SECTOR_SIZE):
        table_data = data[table_offset:table_offset + PARTITION_TABLE_SECTOR_SIZE]
        if len(table_data) < PARTITION_TABLE_SECTOR_SIZE:
            continue
        partitions = parse_partition_table(table_data, table_offset)
        if _is_valid_partition_table(partitions, content_length):
            return partitions
    return []


def partition_type_name(type_id: int) -> str:
    if type_id == PARTITION_TYPE_APP:
        return "app"
    if type_id == PARTITION_TYPE_DATA:
        return "data"
    return f"0x{type_id:02x}"


def partition_subtype_name(type_id: int, subtype_id: int) -> str:
    if type_id == PARTITION_TYPE_APP:
        if subtype_id == 0x00:
            return "factory"
        if 0x10 <= subtype_id <= 0x1F:
            return "ota"
        if subtype_id == 0x20:
            return "test"
    if type_id == PARTITION_TYPE_DATA:
        if subtype_id == PARTITION_SUBTYPE_FAT:
            return "fat"
        if subtype_id == PARTITION_SUBTYPE_SPIFFS:
            return "spiffs"
        if subtype_id == 0x00:
            return "ota"
        if subtype_id == 0x01:
            return "phy"
        if subtype_id == 0x02:
            return "nvs"
    return f"0x{subtype_id:02x}"


def _partition_payload_is_empty(read_at, offset: int, copy_size: int) -> bool:
    """Detecta se o trecho de uma partição de dados (spiffs/fat/littlefs) está
    vazio — apagado (0xFF) ou zerado — e portanto não precisa ser copiado.

    Filesystems recém-formatados sem arquivos ainda gravam metadados no início
    da partição; uma região totalmente uniforme em 0xFF/0x00 é o sinal de que
    a flash nunca foi escrita ali."""
    if copy_size <= 0:
        return True
    data = read_at(offset, copy_size)
    if not data:
        return True
    first = data[0]
    if first not in (0x00, 0xFF):
        return False
    return data.count(first) == len(data)


def build_app_partition(source_offset: int, image_size: int, partition_size: int) -> Dict[str, Any]:
    return {
        "type": "app",
        "subtype": "ota",
        "label": "auto",
        "role": "firmware",
        "size": partition_size,
        "source_offset": source_offset,
        "copy_size": image_size,
        "required": True,
    }


def data_partition_from_legacy(
    subtype: str,
    label: str,
    source_offset: Optional[int],
    size: Optional[int],
) -> Optional[Dict[str, Any]]:
    if not source_offset or not size:
        return None
    return {
        "type": "data",
        "subtype": subtype,
        "label": label,
        "role": subtype,
        "size": size,
        "source_offset": source_offset,
        "copy_size": size,
        "required": True,
    }


def build_install_from_legacy(version: Dict[str, Any], item: Dict[str, Any], warnings: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
    if version.get("invalid"):
        return None

    fs = int(version.get("Fs") or 0)
    source_offset = int(version.get("ao") or 0)
    app_size = int(version.get("as") or 0)
    if app_size <= 0 and fs > source_offset:
        app_size = fs - source_offset
    if app_size <= 0:
        return None

    file_format = "app" if version.get("nb") or source_offset == 0 else "merged"
    partitions = [build_app_partition(source_offset, app_size, app_size)]

    spiffs = data_partition_from_legacy("spiffs", "spiffs", version.get("so"), version.get("ss"))
    if version.get("s") and spiffs:
        partitions.append(spiffs)

    fat1 = data_partition_from_legacy("fat", "sys", version.get("fo"), version.get("fs"))
    if version.get("f") and fat1:
        partitions.append(fat1)

    fat2 = data_partition_from_legacy("fat", "vfs", version.get("fo2"), version.get("fs2"))
    if version.get("f2") and fat2:
        partitions.append(fat2)

    return {
        "schema": 1,
        "format": file_format,
        "target": normalize_target(item),
        "app": {
            "source_offset": source_offset,
            "image_size": app_size,
            "partition_size": app_size,
            "label_policy": "next_app",
            "subtype_policy": "next_ota",
        },
        "partitions": partitions,
        "analysis": {
            "method": "legacy_fields",
            "confidence": "legacy",
            "warnings": warnings or ["Manifest generated from legacy fields; app image_size may equal partition/file size."],
        },
    }


def apply_legacy_fields_from_partitions(version: Dict[str, Any], partitions: List[Dict[str, Any]], content_length: int) -> None:
    version["Fs"] = content_length
    version["s"] = 0
    version["f"] = 0
    version["f2"] = 0

    app_set = False
    fat_count = 0
    for part in partitions:
        type_id = part["type_id"]
        subtype_id = part["subtype_id"]
        offset = int(part["offset"])
        size = int(part["size"])
        if type_id == PARTITION_TYPE_APP and not app_set:
            version["ao"] = offset
            version["as"] = min(size, max(content_length - offset, 0)) if content_length else size
            app_set = True
        elif type_id == PARTITION_TYPE_DATA and subtype_id == PARTITION_SUBTYPE_SPIFFS:
            if not content_length or content_length >= offset + size:
                version["s"] = 1
                version["so"] = offset
                version["ss"] = size
        elif type_id == PARTITION_TYPE_DATA and subtype_id == PARTITION_SUBTYPE_FAT:
            if content_length and content_length < offset + size:
                continue
            fat_count += 1
            if fat_count == 1:
                version["f"] = 1
                version["fo"] = offset
                version["fs"] = size
            elif fat_count == 2:
                version["f2"] = 1
                version["fo2"] = offset
                version["fs2"] = size


def build_install_from_partition_table(
    version: Dict[str, Any],
    item: Dict[str, Any],
    partitions: List[Dict[str, Any]],
    read_at,
    content_length: int,
    warnings: List[str],
    image_size: int = 0,
    data_size: int = 0,
) -> Dict[str, Any]:
    app_parts = [p for p in partitions if p["type_id"] == PARTITION_TYPE_APP]
    if not app_parts:
        raise FirmwareAnalysisError("Partition table has no app partition")
    app_part = app_parts[0]
    source_offset = int(app_part["offset"])
    partition_size = int(app_part["size"])

    if not image_size:
        image_size = parse_esp_image_size(read_at, source_offset, content_length)
    if image_size > partition_size:
        warnings.append("ESP image is larger than declared app partition.")
        partition_size = image_size

    app_entry = build_app_partition(source_offset, image_size, partition_size)
    app_entry["source"] = "firmware"
    manifest_partitions = [app_entry]

    data_assigned = False
    for part in partitions:
        if part["type_id"] == PARTITION_TYPE_APP:
            continue
        subtype = partition_subtype_name(part["type_id"], part["subtype_id"])
        if subtype not in ("fat", "spiffs"):
            continue
        offset = int(part["offset"])
        size = int(part["size"])
        copy_size = size
        if content_length >= offset and content_length < offset + size:
            copy_size = content_length - offset
        has_payload = not content_length or content_length >= offset + copy_size
        if has_payload:
            if _partition_payload_is_empty(read_at, offset, copy_size):
                copy_size = 0
                warnings.append(
                    f"Data partition '{part.get('label') or subtype}' ({subtype}) has no content; copy_size set to 0."
                )
            entry = {
                "type": partition_type_name(part["type_id"]),
                "subtype": subtype,
                "label": part.get("label") or subtype,
                "role": subtype,
                "size": size,
                "source": "firmware",
                "source_offset": offset,
                "copy_size": copy_size,
                "required": True,
            }
        elif not data_assigned and data_size:
            # Payload não está embutido no binário merged; a partição de dados
            # veio de um arquivo externo (ex.: littlefs do Meshtastic).
            copy_size = min(data_size, size)
            if data_size > size:
                warnings.append("Data file is larger than declared data partition; truncating.")
            entry = {
                "type": partition_type_name(part["type_id"]),
                "subtype": subtype,
                "label": part.get("label") or subtype,
                "role": subtype,
                "size": size,
                "source": "data",
                "source_offset": 0,
                "copy_size": copy_size,
                "required": True,
            }
            data_assigned = True
        else:
            entry = {
                "type": partition_type_name(part["type_id"]),
                "subtype": subtype,
                "label": part.get("label") or subtype,
                "role": subtype,
                "size": size,
                "source": None,
                "source_offset": None,
                "copy_size": 0,
                "required": True,
            }
        manifest_partitions.append(entry)

    if version.get("data") and not data_assigned:
        warnings.append("Data file provided but no fat/spiffs partition found to receive it.")

    manifest = {
        "schema": 1,
        "format": "merged",
        "target": normalize_target(item),
        "app": {
            "source_offset": source_offset,
            "image_size": image_size,
            "partition_size": partition_size,
            "label_policy": "next_app",
            "subtype_policy": "next_ota",
        },
        "partitions": manifest_partitions,
        "analysis": {
            "method": "partition_table",
            "confidence": "exact",
            "partition_table_offset": int(partitions[0]["table_offset"]),
            "warnings": warnings,
        },
    }

    if version.get("data") or version.get("bootloader") or version.get("partitions"):
        manifest["sources"] = {
            "firmware": version.get("file"),
            "bootloader": version.get("bootloader"),
            "partitions": version.get("partitions"),
            "data": version.get("data"),
        }

    return manifest


def build_install_from_external_files(
    version: Dict[str, Any],
    item: Dict[str, Any],
    table_partitions: List[Dict[str, Any]],
    image_size: int,
    data_size: int,
    warnings: List[str],
) -> Dict[str, Any]:
    """Monta o manifesto de instalação quando o firmware é app-only e o layout
    de partições vem de um arquivo externo (``partitions``), com a partição de
    dados opcionalmente vinda de um arquivo externo (``data``).

    Diferente do caso ``merged`` (um único arquivo), aqui cada partição indica,
    através do campo ``source``, de qual arquivo os bytes devem ser lidos
    (``firmware``/``data``); ``flash_offset`` traz o offset de destino na flash
    obtido do arquivo de partições. Ausência de ``source`` mantém o significado
    antigo (arquivo único ``file``).
    """
    app_parts = [p for p in table_partitions if p["type_id"] == PARTITION_TYPE_APP]
    if not app_parts:
        raise FirmwareAnalysisError("External partition table has no app partition")
    app_part = app_parts[0]
    app_offset = int(app_part["offset"])
    partition_size = int(app_part["size"])
    if image_size and image_size > partition_size:
        warnings.append("Firmware image is larger than declared app partition.")
        partition_size = image_size

    app_entry = build_app_partition(0, image_size, partition_size)
    app_entry["source"] = "firmware"
    app_entry["flash_offset"] = app_offset
    manifest_partitions = [app_entry]

    data_assigned = False
    for part in table_partitions:
        if part["type_id"] == PARTITION_TYPE_APP:
            continue
        subtype = partition_subtype_name(part["type_id"], part["subtype_id"])
        if subtype not in ("fat", "spiffs"):
            continue
        offset = int(part["offset"])
        size = int(part["size"])
        entry = {
            "type": partition_type_name(part["type_id"]),
            "subtype": subtype,
            "label": part.get("label") or subtype,
            "role": subtype,
            "size": size,
            "flash_offset": offset,
            "required": True,
        }
        if not data_assigned and data_size:
            copy_size = min(data_size, size)
            if data_size > size:
                warnings.append("Data file is larger than declared data partition; truncating.")
            entry["source"] = "data"
            entry["source_offset"] = 0
            entry["copy_size"] = copy_size
            data_assigned = True
        else:
            # Sem arquivo de dados: a partição é apenas alocada/apagada.
            entry["source"] = None
            entry["source_offset"] = None
            entry["copy_size"] = 0
        manifest_partitions.append(entry)

    if version.get("data") and not data_assigned:
        warnings.append("Data file provided but no fat/spiffs partition found to receive it.")

    return {
        "schema": 1,
        "format": "split",
        "target": normalize_target(item),
        "app": {
            "source": "firmware",
            "source_offset": 0,
            "image_size": image_size,
            "partition_size": partition_size,
            "flash_offset": app_offset,
            "label_policy": "next_app",
            "subtype_policy": "next_ota",
        },
        "partitions": manifest_partitions,
        "sources": {
            "firmware": version.get("file"),
            "bootloader": version.get("bootloader"),
            "partitions": version.get("partitions"),
            "data": version.get("data"),
        },
        "analysis": {
            "method": "external_partition_table",
            "confidence": "exact",
            "warnings": warnings,
        },
    }


def _remote_content_length(url: str, session: Any, warnings: List[str], label: str) -> "RangeReader":
    """Obtém o tamanho de um binário remoto via HEAD, com fallback para Range."""
    reader = RangeReader(url, session=session)
    reader.head()
    if not reader.content_length:
        try:
            reader.read_header_chunk(1)
        except Exception as exc:
            warnings.append(f"Failed to read {label} size: {type(exc).__name__}: {exc}")
    return reader


def apply_external_partitions(
    version: Dict[str, Any],
    item: Dict[str, Any],
    header_chunk: bytes,
    fw_reader: "RangeReader",
    partitions_url: str,
    warnings: List[str],
    session: Any = None,
) -> None:
    """Analisa um firmware app-only cujo layout vem de um arquivo de partições
    externo. Baixa e parseia ``partitions``, mede o tamanho de ``data`` (quando
    presente) e escreve o manifesto em ``version['install']``.

    Pré-condição: o chamador já certificou que o firmware NÃO é ``merged``
    (não há tabela de partições embutida em 0x8000).
    """
    firmware_size = fw_reader.content_length or int(version.get("Fs") or 0)

    # Firmware app-only: o arquivo inteiro é a imagem do app.
    image_size = firmware_size
    if header_chunk[:1] == bytes([ESP_IMAGE_MAGIC]) and firmware_size:
        try:
            def _read_hdr(offset: int, size: int) -> bytes:
                return header_chunk[offset:offset + size]

            parsed = parse_esp_image_size(_read_hdr, 0, firmware_size)
            if parsed:
                image_size = parsed
        except FirmwareAnalysisError:
            image_size = firmware_size

    # Baixa e parseia o arquivo de partições externo (pequeno).
    pt_reader = RangeReader(partitions_url, session=session)
    pt_reader.head()
    pt_data = pt_reader.read_full()
    fw_reader.bytes_downloaded += pt_reader.bytes_downloaded
    table_partitions = parse_partition_table(pt_data, 0x8000)
    if not table_partitions:
        raise FirmwareAnalysisError("External partition table is empty or invalid")

    # Mede o tamanho da partição de dados a partir do arquivo externo.
    data_size = 0
    if version.get("data"):
        data_reader = _remote_content_length(version["data"], session, warnings, "data partition")
        data_size = data_reader.content_length
        fw_reader.bytes_downloaded += data_reader.bytes_downloaded

    # Campos legados: app-only começando em 0; dados ficam apenas no install.
    version["Fs"] = firmware_size
    version["ao"] = 0
    version["as"] = image_size
    version["nb"] = True
    version["s"] = int(version.get("s") or 0)
    version["f"] = int(version.get("f") or 0)
    version["f2"] = int(version.get("f2") or 0)

    version["install"] = build_install_from_external_files(
        version, item, table_partitions, image_size, data_size, warnings
    )


def analyze_remote_firmware(version: Dict[str, Any], item: Dict[str, Any], session: Any = None) -> Dict[str, Any]:
    if version.get("invalid"):
        return version

    url = firmware_url(str(version["file"]))
    reader = RangeReader(url, session=session)
    reader.head()
    warnings: List[str] = []
    version.pop("analysis_retry", None)
    version.pop("analysis_error", None)

    # O bootloader, quando declarado, é a fonte mais confiável do chip: é
    # pequeno e sempre começa com o header da imagem ESP.
    esp_from_image: Optional[str] = None
    bootloader_url = version.get("bootloader")
    if bootloader_url:
        try:
            esp_from_image = detect_esp_from_url(firmware_url(str(bootloader_url)), session=session)
        except Exception as exc:
            warnings.append(f"Bootloader chip detection failed: {type(exc).__name__}: {exc}")
        if esp_from_image:
            item["esp"] = esp_from_image

    # Read enough to scan sector-aligned partition-table offsets through 0x10000.
    try:
        header_chunk = reader.read_header_chunk(PARTITION_TABLE_SCAN_SIZE)
    except Exception as exc:
        version["invalid"] = True
        version["analysis_error"] = f"Failed to read firmware header: {type(exc).__name__}: {exc}"
        if isinstance(exc, TransientDownloadError):
            version["analysis_retry"] = True
        if reader.content_length:
            version["Fs"] = reader.content_length
        return version

    if not reader.content_length:
        reader.content_length = int(version.get("Fs") or 0)
    if reader.content_length:
        version["Fs"] = reader.content_length

    if len(header_chunk) < 4 and header_chunk[:1] != bytes([ESP_IMAGE_MAGIC]):
        version["invalid"] = True
        return version

    if not esp_from_image:
        esp_from_image = detect_esp_from_image(header_chunk)
        if esp_from_image:
            item["esp"] = esp_from_image
    if "esp" not in item:
        item["esp"] = detect_esp_by_strings(header_chunk)

    partitions = find_partition_table(header_chunk, reader.content_length)
    # Discard garbage: if app partition offset >= file size, there's no real table here.
    if partitions and reader.content_length:
        app_parts = [p for p in partitions if p["type_id"] == PARTITION_TYPE_APP]
        if app_parts and int(app_parts[0]["offset"]) >= reader.content_length:
            partitions = []

    # Layout de partições vindo de arquivo externo (firmware app-only + partitions.bin).
    external_partitions_url = version.get("partitions")
    if external_partitions_url:
        if partitions:
            # Certifica que NÃO é um binário "merged": há tabela embutida, então
            # o arquivo de partições externo é ignorado e seguimos o fluxo normal.
            warnings.append(
                "External partitions provided but firmware contains an embedded "
                "partition table (merged); using the embedded table."
            )
        else:
            try:
                apply_external_partitions(
                    version, item, header_chunk, reader,
                    external_partitions_url, warnings, session=session,
                )
                if version.get("install"):
                    version["install"]["analysis"]["bytes_downloaded_for_analysis"] = reader.bytes_downloaded
                    version["install"]["analysis"]["analyzed_at"] = now_iso()
                    if reader.etag:
                        version["install"]["analysis"]["etag"] = reader.etag
                    if reader.last_modified:
                        version["install"]["analysis"]["last_modified"] = reader.last_modified
                    stamp_aux_inputs(version)
                return version
            except Exception as exc:
                # Falhou a via externa: registra e cai no fluxo padrão abaixo.
                warnings.append(f"External partitions analysis failed: {type(exc).__name__}: {exc}")

    try:
        if partitions:
            app_part = next(p for p in partitions if p["type_id"] == PARTITION_TYPE_APP)
            source_offset = int(app_part["offset"])
            partition_size = int(app_part["size"])
            declared_app_size = int(version.get("as") or partition_size)

            _is_full_flash = reader.content_length in FULL_FLASH_DUMP_SIZES
            _has_payload_after_app = bool(
                reader.content_length and reader.content_length > source_offset + declared_app_size
            )
            if _has_payload_after_app and not _is_full_flash:
                full_data = reader.read_full()
                def read_at(offset: int, size: int) -> bytes:
                    return full_data[offset:offset + size]
                try:
                    image_size = parse_esp_image_size(read_at, source_offset, len(full_data))
                except FirmwareAnalysisError as exc:
                    # Segment walk failed (e.g. full flash dump with fragmented data).
                    # Fall back to partition_size as a safe upper bound.
                    warnings.append(f"ESP segment parse failed, using partition_size: {exc}")
                    image_size = partition_size
            elif _is_full_flash:
                # Full flash dump: download the whole file and walk ESP image
                # segments to find the real firmware end.
                full_data = reader.read_full()
                def read_at(offset: int, size: int) -> bytes:  # type: ignore[no-redef]
                    return full_data[offset:offset + size]
                try:
                    image_size = parse_esp_image_size(read_at, source_offset, len(full_data))
                except FirmwareAnalysisError as exc:
                    warnings.append(f"ESP segment parse failed on full flash, using partition_size: {exc}")
                    image_size = partition_size
            else:
                # File fits within partition: image_size = bytes from app start to file end.
                image_size = max(reader.content_length - source_offset, 0) if reader.content_length else partition_size
                def read_at(offset: int, size: int) -> bytes:  # type: ignore[no-redef]
                    return header_chunk[offset:offset + size]

            apply_legacy_fields_from_partitions(version, partitions, reader.content_length)
            version["as"] = image_size

            data_size = 0
            if version.get("data"):
                data_reader = _remote_content_length(version["data"], session, warnings, "data partition")
                data_size = data_reader.content_length
                reader.bytes_downloaded += data_reader.bytes_downloaded

            version["install"] = build_install_from_partition_table(
                version,
                item,
                partitions,
                read_at,
                reader.content_length,
                warnings,
                image_size=image_size,
                data_size=data_size,
            )
        else:
            # No valid partition table found in the searched offsets.
            if header_chunk[:1] == bytes([ESP_IMAGE_MAGIC]):
                source_offset = 0
                version["nb"] = True
            else:
                source_offset = 0x10000

            image_size = max(reader.content_length - source_offset, 0) if reader.content_length else 0
            version["ao"] = source_offset
            version["as"] = image_size
            version["s"] = int(version.get("s") or 0)
            version["f"] = int(version.get("f") or 0)
            version["f2"] = int(version.get("f2") or 0)
            version["install"] = build_install_from_legacy(
                version,
                item,
                warnings=[
                    "No valid partition table found in searched offsets; "
                    "manifest generated from file size and detected app offset."
                ],
            )
            if version["install"]:
                version["install"]["app"]["image_size"] = image_size
                version["install"]["partitions"][0]["copy_size"] = image_size
                version["install"]["analysis"]["method"] = "file_size"
                version["install"]["analysis"]["confidence"] = "partial"
    except Exception as exc:
        warnings.append(str(exc))
        legacy_manifest = build_install_from_legacy(version, item, warnings=warnings)
        if legacy_manifest:
            version["install"] = legacy_manifest

    if version.get("install"):
        version["install"]["analysis"]["bytes_downloaded_for_analysis"] = reader.bytes_downloaded
        version["install"]["analysis"]["analyzed_at"] = now_iso()
        if reader.etag:
            version["install"]["analysis"]["etag"] = reader.etag
        if reader.last_modified:
            version["install"]["analysis"]["last_modified"] = reader.last_modified
        stamp_aux_inputs(version)

    return version


def ensure_install_manifest(version: Dict[str, Any], item: Dict[str, Any]) -> None:
    if version.get("invalid"):
        return
    if "install" in version:
        stamp_aux_inputs(version)
        return
    manifest = build_install_from_legacy(version, item)
    if manifest:
        version["install"] = manifest
        stamp_aux_inputs(version)


def copy_preserved_version_fields(new_version: Dict[str, Any], old_version: Dict[str, Any]) -> None:
    for field in LEGACY_VERSION_FIELDS:
        if field in old_version:
            new_version[field] = old_version[field]


def load_analysis_cache(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_thread_local = threading.local()


def _get_thread_session() -> Any:
    if not hasattr(_thread_local, "session") or _thread_local.session is None:
        if requests is None:
            raise RuntimeError("requests is required for remote firmware analysis")
        _thread_local.session = requests.Session()
    return _thread_local.session


def analyze_remote_firmware_batch(
    tasks: List[Tuple[Dict[str, Any], Dict[str, Any]]],
    max_workers: int = 4,
) -> Dict[str, Any]:
    """Analyze a list of (item, version) tuples in parallel using a thread pool.

    Each worker reuses a thread-local requests.Session for connection pooling.
    Returns a dict with keys: files_added (int), errors (list of dicts).
    """
    files_added = 0
    errors: List[Dict[str, Any]] = []
    done = 0
    total = len(tasks)
    counter_lock = threading.Lock()

    def _worker(item: Dict[str, Any], version: Dict[str, Any]) -> None:
        nonlocal files_added, done
        name = item.get("name", "?")
        ver = version.get("version", "?")
        print(f"[>>>] {name} - {ver}", flush=True)
        try:
            session = _get_thread_session()
            analyze_remote_firmware(version, item, session=session)
            with counter_lock:
                done += 1
                if not version.get("invalid"):
                    files_added += 1
            install = version.get("install") or {}
            method = install.get("analysis", {}).get("method", "?") if isinstance(install, dict) else "invalid"
            print(f"[{done}/{total}] {name} - {ver} - {method}", flush=True)
        except Exception as exc:
            with counter_lock:
                done += 1
            print(f"[{done}/{total}] {name} - {ver} - ERRO: {exc}", flush=True)
            errors.append({
                "item": name,
                "version": ver,
                "file": version.get("file", "?"),
                "error": str(exc),
            })

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_worker, item, version): (item, version) for item, version in tasks}
        for future in as_completed(futures):
            future.result()  # propagate unexpected exceptions from _worker

    return {"files_added": files_added, "errors": errors}
