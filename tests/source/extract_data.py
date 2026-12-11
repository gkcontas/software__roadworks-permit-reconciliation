#!/usr/bin/env python3
"""
Extrai notificações de permits e section_58 dos ZIPs da DfT Street Manager.

- Download com HTTP Range (206 Partial Content) e Content-Range confirmado.
- Streaming ZIP sem diretório central: localiza PK\x03\x04, descomprime cada
  DEFLATE com chunk window pequena (wbits=-15, sem buscar fim de buffer).
- Verifica CRC-32 após cada stream DEFLATE consumido.
- Trunca a entrada exatamente no fim do stream comprimido — não ressecciona
  o resto do buffer para cada registro (O(n) total, não O(n²) por registro).

Fontes:
  https://opendata.manage-roadworks.service.gov.uk/permit/YYYY/MM.zip
  https://opendata.manage-roadworks.service.gov.uk/section_58/YYYY/MM.zip

Licença: Open Government Licence v3.0
"""

import struct
import zlib
import json
import sys
import os
import urllib.request
import hashlib
from io import BytesIO

PROJ = os.path.dirname(os.path.abspath(__file__))
TARGET_SWA = {'2500', '2600', '20'}
TARGET_LABELS = {'2500': 'Lincolnshire', '2600': 'Norfolk', '20': 'Transport for London'}

PERMIT_SOURCES = {
    '2024_12': {
        'url': 'https://opendata.manage-roadworks.service.gov.uk/permit/2024/12.zip',
        'range': (0, 33_554_431),
    },
    '2025_01': {
        'url': 'https://opendata.manage-roadworks.service.gov.uk/permit/2025/01.zip',
        'range': (0, 33_554_431),
    },
}

S58_SOURCES = {
    '2024_12': {
        'url': 'https://opendata.manage-roadworks.service.gov.uk/section_58/2024/12.zip',
        'range': None,
    },
    '2025_01': {
        'url': 'https://opendata.manage-roadworks.service.gov.uk/section_58/2025/01.zip',
        'range': None,
    },
}


def validate_local_header(data, idx):
    """Return (valid: bool, method, usize, crc32_raw, fname_len, extra_len, comp_size)
    or (False, ...) if header at idx is not a valid ZIP local file entry."""
    if idx + 30 > len(data):
        return (False, 0, 0, 0, 0, 0, 0)
    method = struct.unpack_from('<H', data, idx + 8)[0]
    if method not in (0, 8):
        return (False, 0, 0, 0, 0, 0, 0)
    fname_len = struct.unpack_from('<H', data, idx + 26)[0]
    extra_len = struct.unpack_from('<H', data, idx + 28)[0]
    if fname_len < 10 or fname_len > 250:
        return (False, 0, 0, 0, 0, 0, 0)
    if extra_len > 100:
        return (False, 0, 0, 0, 0, 0, 0)
    if idx + 30 + fname_len > len(data):
        return (False, 0, 0, 0, 0, 0, 0)
    fname = data[idx + 30:idx + 30 + fname_len]
    if not fname.endswith(b'.json'):
        return (False, 0, 0, 0, 0, 0, 0)
    crc32_raw = struct.unpack_from('<I', data, idx + 14)[0]
    comp_size = struct.unpack_from('<I', data, idx + 18)[0]
    usize = struct.unpack_from('<I', data, idx + 22)[0]
    return (True, method, usize, crc32_raw, fname_len, extra_len, comp_size)


def decompress_entry(data, data_start, usize, crc32_raw, comp_size):
    """Decompress a single DEFLATE entry starting at data_start.
    
    Uses wbits=-15 (raw DEFLATE, no zlib/gzip wrapper) with a
    small-chunk decompressor. Reads exactly one ZIP member — stops at
    end-of-DEFLATE-stream, not at buffer exhaustion.
    
    Returns (json_obj, consumed_bytes) or (None, 0) on failure.
    """
    if data_start >= len(data):
        return None, 0

    buf = memoryview(data)[data_start:]
    d = zlib.decompressobj(-15)

    try:
        # Feed in 64 KiB chunks so we don't overshoot the DEFLATE boundary
        result_chunks = []
        offset = 0
        buf_len = len(buf)

        while offset < buf_len:
            chunk_size = min(65536, buf_len - offset)
            chunk = buf[offset:offset + chunk_size]
            offset += chunk_size

            try:
                decompressed = d.decompress(chunk.tobytes())
            except zlib.error:
                # Truncated or corrupt — the stream ended before we expected
                return None, 0

            if decompressed:
                result_chunks.append(decompressed)
            if d.eof:
                break

        # If we didn't reach EOF but method=8 said there's data, we may be at
        # a truncated entry (our range ended mid-entry). Skip it.
        if not d.eof:
            return None, 0

        unused = d.unused_data
        consumed = offset - len(unused)

        # Verify length
        raw = b''.join(result_chunks)
        if len(raw) != usize:
            return None, 0

        # Verify CRC-32
        if crc32_raw != 0:
            computed = zlib.crc32(raw) & 0xFFFFFFFF
            if computed != crc32_raw:
                return None, 0

        obj = json.loads(raw)
        return obj, consumed

    except (zlib.error, json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return None, 0


def extract_entries(data):
    """Yield JSON objects from a ZIP buffer (or prefix, for ranged downloads).
    
    Walks through local file headers, decompresses each, verifies CRC and
    size, then advances past the consumed DEFLATE stream.  O(n) total across
    the buffer, not O(n*m) per record.
    """
    offset = 0
    n = len(data)
    while offset < n:
        idx = data.find(b'PK\x03\x04', offset)
        if idx == -1:
            break

        valid, method, usize, crc32_raw, fname_len, extra_len, comp_size = validate_local_header(data, idx)
        if not valid:
            offset = idx + 1
            continue

        data_start = idx + 30 + fname_len + extra_len
        if data_start >= n:
            offset = idx + 1
            continue

        if method == 8:
            obj, consumed = decompress_entry(data, data_start, usize, crc32_raw, comp_size)
            if obj is not None:
                yield obj
                # Advance past this entry's compressed stream
                offset = data_start + consumed
            else:
                offset = idx + 1
        elif method == 0:
            # Stored (uncompressed) — rare, handle directly
            if data_start + usize <= n:
                try:
                    raw = data[data_start:data_start + usize]
                    if crc32_raw != 0:
                        computed = zlib.crc32(raw) & 0xFFFFFFFF
                        if computed != crc32_raw:
                            offset = idx + 1
                            continue
                    obj = json.loads(raw)
                    yield obj
                    offset = data_start + usize
                except (json.JSONDecodeError, UnicodeDecodeError):
                    offset = idx + 1
            else:
                offset = idx + 1
        else:
            offset = idx + 1

    # Drain any leftover data that might contain partial records
    return


def download_range(url, start, end, label):
    """Download a byte range with HTTP 206 verification and cache-busting."""
    cb = os.urandom(4).hex()
    req_url = f'{url}?cb={label}-{start}-{end}-{cb}'
    headers = {'Range': f'bytes={start}-{end}'}
    req = urllib.request.Request(req_url, headers=headers)

    size_mb = (end + 1 - start) / (1024 * 1024)
    print(f'  Baixando range {start}-{end} ({size_mb:.1f} MB) ...')
    with urllib.request.urlopen(req) as resp:
        status = resp.getcode()
        content_range = resp.getheader('Content-Range', '')
        content_length = resp.getheader('Content-Length', '')

        if status != 206:
            print(f'  ERRO: HTTP {status} — esperado 206 Partial Content', file=sys.stderr)
            print(f'         Content-Range: {content_range}', file=sys.stderr)
            raise RuntimeError(f'HTTP {status}: servidor não suportou Range request')

        if not content_range:
            print(f'  AVISO: sem header Content-Range, mas HTTP 206 recebido', file=sys.stderr)
        else:
            print(f'  HTTP 206  Content-Range: {content_range}  Content-Length: {content_length}')

        data = resp.read()

    expected = end + 1 - start
    if len(data) > expected:
        print(f'  AVISO: recebido {len(data)} bytes, esperado até {expected}', file=sys.stderr)
        data = data[:expected]

    print(f'  Recebido {len(data):,} bytes')
    return data


def download_full(url, label):
    """Download a complete file."""
    cb = os.urandom(4).hex()
    req_url = f'{url}?cb={label}-full-{cb}'
    req = urllib.request.Request(req_url)

    print(f'  Baixando arquivo completo ...')
    with urllib.request.urlopen(req) as resp:
        status = resp.getcode()
        cl = resp.getheader('Content-Length', '')
        print(f'  HTTP {status}  Content-Length: {cl}')
        data = resp.read()
    print(f'  Recebido {len(data):,} bytes')
    return data


def main():
    os.makedirs(PROJ, exist_ok=True)

    provenance = {
        'source': 'UK Department for Transport Street Manager Open Data',
        'license': 'Open Government Licence v3.0',
        'license_url': 'https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/',
        'target_authorities': {k: TARGET_LABELS[k] for k in sorted(TARGET_SWA)},
        'extraction_method': 'HTTP Range (206 Partial Content), raw-DEFLATE (wbits=-15), CRC-32 verified, chunk-window 64 KiB',
        'data_sets': {}
    }

    print('=== Section 58 Data ===')
    for label, info in sorted(S58_SOURCES.items()):
        print(f'\nS58 {label}: {info["url"]}')
        if info['range'] is None:
            data = download_full(info['url'], f's58-{label}')
        else:
            data = download_range(info['url'], info['range'][0], info['range'][1], f's58-{label}')

        entries = list(extract_entries(data))
        print(f'  Total de entradas no arquivo: {len(entries)}')

        kept = []
        for obj in entries:
            try:
                ha = obj['object_data']['highway_authority_swa_code']
                if ha in TARGET_SWA:
                    kept.append(obj)
            except KeyError:
                pass

        out_path = os.path.join(PROJ, f'section58_{label}.jsonl')
        with open(out_path, 'w', encoding='utf-8') as f:
            for obj in kept:
                f.write(json.dumps(obj, ensure_ascii=False) + '\n')

        print(f'  Mantidas {len(kept)} para autoridades alvo')

        auth_counts = {}
        type_counts = {}
        for obj in kept:
            ha = obj['object_data']['highway_authority_swa_code']
            et = obj.get('event_type', '?')
            auth_counts[ha] = auth_counts.get(ha, 0) + 1
            type_counts[et] = type_counts.get(et, 0) + 1
        print(f'  Por autoridade: {auth_counts}')
        print(f'  Por tipo: {type_counts}')

        provenance['data_sets'][f'section58_{label}'] = {
            'url': info['url'],
            'range': info['range'],
            'total_entries': len(entries),
            'kept_entries': len(kept),
            'size_bytes': len(data),
            'sha256': hashlib.sha256(data).hexdigest(),
            'authority_counts': auth_counts,
            'event_type_counts': type_counts,
        }

    print('\n=== Permit Data ===')
    for label, info in sorted(PERMIT_SOURCES.items()):
        print(f'\nPermit {label}: {info["url"]}')
        if info['range'] is None:
            data = download_full(info['url'], f'permit-{label}')
        else:
            data = download_range(info['url'], info['range'][0], info['range'][1], f'permit-{label}')

        entries = list(extract_entries(data))
        print(f'  Total de entradas no range: {len(entries)}')

        kept = []
        for obj in entries:
            try:
                ha = obj['object_data']['highway_authority_swa_code']
                if ha in TARGET_SWA:
                    kept.append(obj)
            except KeyError:
                pass

        out_path = os.path.join(PROJ, f'permits_{label}.jsonl')
        with open(out_path, 'w', encoding='utf-8') as f:
            for obj in kept:
                f.write(json.dumps(obj, ensure_ascii=False) + '\n')

        print(f'  Mantidas {len(kept)} para autoridades alvo')

        auth_counts = {}
        type_counts = {}
        for obj in kept:
            ha = obj['object_data']['highway_authority_swa_code']
            et = obj.get('event_type', '?')
            auth_counts[ha] = auth_counts.get(ha, 0) + 1
            type_counts[et] = type_counts.get(et, 0) + 1
        print(f'  Por autoridade: {auth_counts}')
        print(f'  Por tipo: {type_counts}')

        global_types = {}
        for obj in entries:
            et = obj.get('event_type', '?')
            global_types[et] = global_types.get(et, 0) + 1
        print(f'  Tipos no range (todos): {global_types}')

        provenance['data_sets'][f'permits_{label}'] = {
            'url': info['url'],
            'range': info['range'],
            'total_entries': len(entries),
            'kept_entries': len(kept),
            'size_bytes': len(data),
            'sha256': hashlib.sha256(data).hexdigest(),
            'authority_counts': auth_counts,
            'event_type_counts': type_counts,
            'global_event_type_counts': global_types,
        }

    prov_path = os.path.join(PROJ, 'provenance.json')
    with open(prov_path, 'w', encoding='utf-8') as f:
        json.dump(provenance, f, indent=2, ensure_ascii=False)

    print(f'\n=== RESUMO ===')
    for ds, info in provenance['data_sets'].items():
        print(f'{ds}: {info["kept_entries"]} entradas mantidas, {info["size_bytes"]:,} bytes baixados')
    print(f'\nProveniência salva em: {prov_path}')


if __name__ == '__main__':
    main()
