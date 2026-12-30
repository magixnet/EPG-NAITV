#!/usr/bin/env python3
"""Genera un XMLTV personalizado a partir de fuentes EPG online.

- Descarga las fuentes configuradas en config.json (se actualizan en cada ejecución).
- Filtra y (opcionalmente) renombra canales para que coincidan con los tvg-id de tu M3U.
- Recorta la programación a una ventana de días para reducir el tamaño final.
- Escribe guide.xml, guide.xml.gz, manifest.json y .nojekyll en --out-dir.

Solo dependencias de la biblioteca estándar de Python 3.10+.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sys
import time
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATE_RE = re.compile(r"^(\d{14})(?:\s*([+-]\d{4}))?$")


def log(msg: str) -> None:
    print(msg, flush=True)


def parse_xmltv_date(value: str | None) -> datetime | None:
    if not value:
        return None
    m = DATE_RE.match(value.strip())
    if not m:
        return None
    dt = datetime.strptime(m.group(1), "%Y%m%d%H%M%S")
    offset = m.group(2)
    if offset:
        sign = 1 if offset[0] == "+" else -1
        tz = timezone(sign * timedelta(hours=int(offset[1:3]), minutes=int(offset[3:5])))
    else:
        tz = timezone.utc
    return dt.replace(tzinfo=tz)


def download(url: str, dest: Path, retries: int = 3, timeout: int = 120) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "epg-personalizado/1.0 (+XMLTV)",
                    "Accept-Encoding": "identity",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp, part.open("wb") as out:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
            part.replace(dest)
            return dest
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            log(f"  intento {attempt}/{retries} fallido para {url}: {exc}")
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"No se pudo descargar {url}: {last_error}")


def open_xmltv(path: Path):
    with path.open("rb") as raw:
        magic = raw.read(2)
    return gzip.open(path, "rb") if magic == b"\x1f\x8b" else path.open("rb")


def clone(elem: ET.Element) -> ET.Element:
    """Copia un elemento antes de que iterparse lo libere."""
    return ET.fromstring(ET.tostring(elem, encoding="utf-8"))


def norm_key(value: str) -> str:
    """Clave de comparación tolerante a tildes, mayúsculas y puntuación."""
    plain = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "", plain)


def json_labels(cfg: dict) -> tuple[set[str], dict[str, str]]:
    """Lee las etiquetas `epg` de un JSON de canales (formato NAITV) y sus iconos."""
    ref = cfg.get("json_file")
    if not ref:
        return set(), {}
    p = Path(ref)
    if not p.is_absolute():
        p = ROOT / p
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    field = cfg.get("json_epg_field", "epg")
    labels: set[str] = set()
    icons: dict[str, str] = {}
    for category in data if isinstance(data, list) else [data]:
        for sample in category.get("samples", []):
            label = (sample.get(field) or "").strip()
            if label:
                labels.add(label)
                if label not in icons and sample.get("icon"):
                    icons[label] = sample["icon"]
    log(f"  JSON {p.name}: {len(labels)} etiquetas '{field}' distintas")
    return labels, icons


def target_ids_from_config(cfg: dict) -> set[str]:
    ids: set[str] = set()
    json_ids, _icons = json_labels(cfg)
    ids.update(json_ids)
    canales_file = cfg.get("canales_file")
    if canales_file:
        p = Path(canales_file)
        if not p.is_absolute():
            p = ROOT / p
        if p.exists():
            for line in p.read_text(encoding="utf-8-sig").splitlines():
                val = line.strip()
                if val:
                    # No se ignoran líneas que empiecen por '#': '#Vamos.es' es un tvg-id válido.
                    ids.add(val)
        else:
            log(f"AVISO: no existe {p}")
    ids.update(cfg.get("extra_ids", []))

    playlist = cfg.get("playlist")
    if playlist:
        if re.match(r"^https?://", playlist):
            p = download(playlist, ROOT / ".cache" / "playlist.m3u")
        else:
            p = Path(playlist)
            if not p.is_absolute():
                p = ROOT / p
        text = p.read_text(encoding="utf-8-sig", errors="replace")
        found = set(re.findall(r'tvg-id="([^"]+)"', text))
        found.discard("")
        log(f"  playlist {p.name}: {len(found)} tvg-id")
        ids.update(found)
    return ids


def apply_overrides(channel: ET.Element, override: dict) -> None:
    if "display-name" in override:
        for old in channel.findall("display-name"):
            channel.remove(old)
        names = override["display-name"]
        if isinstance(names, str):
            names = [names]
        for name in names:
            node = ET.Element("display-name")
            node.text = name
            channel.insert(0, node)
    if "icon" in override:
        for old in channel.findall("icon"):
            channel.remove(old)
        icons = override["icon"]
        if isinstance(icons, str):
            icons = [icons]
        for src in icons:
            ET.SubElement(channel, "icon", {"src": src})


def build(args: argparse.Namespace) -> int:
    cfg = json.loads((ROOT / args.config).read_text(encoding="utf-8"))
    sources: list[str] = cfg["sources"]
    target_ids = target_ids_from_config(cfg)
    _json_ids, json_icons = json_labels(cfg)
    channel_map: dict[str, str] = cfg.get("channel_map", {})
    auto_map = bool(cfg.get("auto_map", False))
    auto_groups: dict[str, list[str]] = {}
    for tid in sorted(target_ids):
        auto_groups.setdefault(norm_key(tid), []).append(tid)

    def resolve_ids(source_id: str) -> list[str]:
        if source_id in channel_map:
            mapped = channel_map[source_id]
            return mapped if isinstance(mapped, list) else [mapped]
        if auto_map:
            # epgshare01 usa IDs con sufijo .es ("DAZN.1.es"); el JSON usa "DAZN 1"
            if source_id.lower().endswith(".es") and "." in source_id:
                stripped = auto_groups.get(norm_key(source_id[:-3]))
                if stripped:
                    return stripped
            return auto_groups.get(norm_key(source_id), [source_id])
        return [source_id]

    overrides: dict[str, dict] = cfg.get("overrides", {})
    days = int(cfg.get("days", 4))
    past_hours = int(cfg.get("past_hours", 6))

    now = datetime.now(timezone.utc)
    start_min = now - timedelta(hours=past_hours)
    start_max = now + timedelta(days=days)
    log(f"Objetivo: {len(target_ids)} canales | ventana {start_min:%Y-%m-%d %H:%M} UTC -> {start_max:%Y-%m-%d %H:%M} UTC")

    channels: dict[str, ET.Element] = {}
    programmes: list[ET.Element] = []
    seen_programmes: set[tuple[str, str, str, str]] = set()
    cache_dir = ROOT / ".cache"

    for idx, url in enumerate(sources, 1):
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        suffix = ".gz" if url.lower().endswith(".gz") or ".xml.gz" in url.lower() else ".xml"
        dest = cache_dir / f"{key}{suffix}"
        if args.cache and dest.exists() and time.time() - dest.stat().st_mtime < args.cache_hours * 3600:
            log(f"[{idx}/{len(sources)}] caché: {url}")
        else:
            log(f"[{idx}/{len(sources)}] descargando: {url}")
            download(url, dest)

        ch_before, pr_before = len(channels), len(programmes)
        with open_xmltv(dest) as stream:
            for _event, elem in ET.iterparse(stream, events=("end",)):
                if elem.tag == "channel":
                    cid = elem.attrib.get("id", "")
                    for final_id in resolve_ids(cid):
                        if final_id in target_ids and final_id not in channels:
                            cp = clone(elem)
                            cp.set("id", final_id)
                            channels[final_id] = cp
                    elem.clear()
                elif elem.tag == "programme":
                    cid = elem.attrib.get("channel", "")
                    final_ids = [f for f in resolve_ids(cid) if f in target_ids]
                    if final_ids:
                        start = parse_xmltv_date(elem.attrib.get("start"))
                        if start and start_min <= start <= start_max:
                            title = elem.findtext("title") or ""
                            for final_id in final_ids:
                                dedup = (
                                    final_id,
                                    elem.attrib.get("start", ""),
                                    elem.attrib.get("stop", ""),
                                    title,
                                )
                                if dedup not in seen_programmes:
                                    seen_programmes.add(dedup)
                                    cp = clone(elem)
                                    cp.set("channel", final_id)
                                    programmes.append(cp)
                    elem.clear()
        log(f"  +{len(channels) - ch_before} canales, +{len(programmes) - pr_before} programas")

    for cid, override in overrides.items():
        if cid in channels:
            apply_overrides(channels[cid], override)
        elif cid in target_ids:
            node = ET.Element("channel", {"id": cid})
            apply_overrides(node, override)
            channels[cid] = node

    for item in cfg.get("custom_channels", []):
        cid = item["id"]
        if cid not in channels:
            node = ET.Element("channel", {"id": cid})
            apply_overrides(node, item)
            channels[cid] = node

    for item in cfg.get("custom_programmes", []):
        node = ET.Element(
            "programme",
            {
                "start": item["start"],
                "stop": item["stop"],
                "channel": item["channel"],
            },
        )
        title = ET.SubElement(node, "title", {"lang": item.get("lang", "es")})
        title.text = item["title"]
        if item.get("category"):
            cat = ET.SubElement(node, "category", {"lang": item.get("lang", "es")})
            cat.text = item["category"]
        programmes.append(node)

    # Declarar los canales objetivo sin programa como <channel> vacío,
    # para que el XMLTV cubra todas las etiquetas del JSON.
    if cfg.get("declare_empty", True):
        for cid in sorted(target_ids - set(channels)):
            node = ET.Element("channel", {"id": cid})
            name = ET.SubElement(node, "display-name")
            name.text = cid
            if cid in json_icons:
                ET.SubElement(node, "icon", {"src": json_icons[cid]})
            channels[cid] = node

    root = ET.Element(
        "tv",
        {
            "generator-info-name": cfg.get("generator_info_name", "EPG personalizado"),
            "source-info-name": ", ".join(sources),
        },
    )
    for cid in sorted(channels):
        root.append(channels[cid])
    programmes.sort(key=lambda p: (p.attrib.get("start", ""), p.attrib.get("channel", ""), p.findtext("title") or ""))
    for prog in programmes:
        root.append(prog)

    body = ET.tostring(root, encoding="utf-8", xml_declaration=False)
    xml = b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE tv SYSTEM "xmltv.dtd">\n' + body + b"\n"
    gz = gzip.compress(xml, compresslevel=9, mtime=0)

    out_dir = Path(args.out_dir)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "guide.xml").write_bytes(xml)
    (out_dir / "guide.xml.gz").write_bytes(gz)
    (out_dir / ".nojekyll").write_bytes(b"")
    manifest = {
        "generated_at": now.isoformat(),
        "sources": sources,
        "days": days,
        "target_channels": len(target_ids),
        "channels": len(channels),
        "channels_with_programmes": len({p.attrib.get("channel", "") for p in programmes}),
        "programmes": len(programmes),
        "window_start": start_min.isoformat(),
        "window_end": start_max.isoformat(),
        "xml_bytes": len(xml),
        "gz_bytes": len(gz),
        "sha256_xml": hashlib.sha256(xml).hexdigest(),
        "sha256_gz": hashlib.sha256(gz).hexdigest(),
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    log(
        f"Listo: {len(channels)} canales, {len(programmes)} programas | "
        f"{len(xml)/1024/1024:.2f} MB XML / {len(gz)/1024:.1f} KB GZ -> {out_dir}"
    )
    missing = sorted(target_ids - set(channels))
    if missing:
        log(f"Sin datos en las fuentes ({len(missing)}): {', '.join(missing[:10])}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default="config.json", help="fichero de configuración")
    ap.add_argument("--out-dir", default="site", help="directorio de salida")
    ap.add_argument("--cache", action="store_true", help="reutilizar descargas recientes")
    ap.add_argument("--cache-hours", type=int, default=12, help="TTL de la caché en horas")
    return build(ap.parse_args())


if __name__ == "__main__":
    sys.exit(main())
