#!/usr/bin/env python3
"""Offline checker for little-endian ARM64 COFF relocatable objects.

This tool only inspects file structure. It does not link, load, or execute input.
"""
from __future__ import print_function

import argparse
import json
import struct
import sys
from pathlib import Path

MACHINE_ARM64 = 0xAA64
FILE_HEADER_SIZE = 20
SECTION_HEADER_SIZE = 40
SYMBOL_SIZE = 18
RELOC_SIZE = 10
MAX_SECTIONS = 96
MAX_SYMBOLS = 65535
MAX_RELOCS_PER_SECTION = 65535
IMAGE_SCN_CNT_CODE = 0x00000020
IMAGE_SCN_MEM_EXECUTE = 0x20000000
IMAGE_SYM_CLASS_EXTERNAL = 2
IMAGE_SYM_UNDEFINED = 0


class CoffError(Exception):
    pass


def u16(data, off):
    if off < 0 or off + 2 > len(data):
        raise CoffError("truncated u16 at %d" % off)
    return struct.unpack_from("<H", data, off)[0]


def u32(data, off):
    if off < 0 or off + 4 > len(data):
        raise CoffError("truncated u32 at %d" % off)
    return struct.unpack_from("<I", data, off)[0]


def i16(data, off):
    if off < 0 or off + 2 > len(data):
        raise CoffError("truncated i16 at %d" % off)
    return struct.unpack_from("<h", data, off)[0]


def in_range(off, size, limit):
    return off >= 0 and size >= 0 and off + size <= limit


def read_c_string(buf, off, limit):
    if off < 4 or off >= limit:
        raise CoffError("string offset out of range")
    end = buf.find(b"\x00", off, limit)
    if end < 0:
        raise CoffError("unterminated string")
    try:
        return buf[off:end].decode("ascii")
    except UnicodeDecodeError:
        raise CoffError("non-ascii string")


def section_name(raw, strtab):
    if raw.startswith(b"/"):
        text = raw.split(b"\x00", 1)[0][1:]
        if not text.isdigit():
            raise CoffError("invalid long section name")
        return read_c_string(strtab, int(text), len(strtab))
    name = raw.split(b"\x00", 1)[0]
    try:
        return name.decode("ascii")
    except UnicodeDecodeError:
        raise CoffError("non-ascii section name")


def symbol_name(raw, strtab):
    zeros, offset = struct.unpack_from("<II", raw, 0)
    if zeros == 0:
        return read_c_string(strtab, offset, len(strtab))
    name = raw.split(b"\x00", 1)[0]
    try:
        return name.decode("ascii")
    except UnicodeDecodeError:
        raise CoffError("non-ascii symbol name")


def empty_result():
    return {
        "status": "fail",
        "machine": None,
        "sections": [],
        "defined_symbols": [],
        "undefined_symbols": [],
        "relocation_count": 0,
        "errors": [],
    }


def parse_coff(data, wanted):
    result = empty_result()
    errors = result["errors"]

    if len(data) < 4:
        raise CoffError("file too small")
    if data.startswith(b"\x7fELF"):
        raise CoffError("ELF input is not supported")
    if data.startswith(b"MZ"):
        raise CoffError("PE or executable input is not supported")
    if len(data) < FILE_HEADER_SIZE:
        raise CoffError("truncated COFF header")

    machine = u16(data, 0)
    nsec = u16(data, 2)
    symptr = u32(data, 8)
    nsym = u32(data, 12)
    opt = u16(data, 16)
    result["machine"] = "0x%04X" % machine

    if machine != MACHINE_ARM64:
        errors.append("machine is 0x%04X, expected 0xAA64" % machine)
    if opt != 0:
        raise CoffError("optional header present; not a relocatable object")
    if nsec == 0 or nsec > MAX_SECTIONS:
        raise CoffError("section count out of range")
    if nsym > MAX_SYMBOLS:
        raise CoffError("symbol count out of range")

    sect_off = FILE_HEADER_SIZE
    if not in_range(sect_off, nsec * SECTION_HEADER_SIZE, len(data)):
        raise CoffError("section table exceeds file")

    header_end = sect_off + nsec * SECTION_HEADER_SIZE
    if nsym:
        if symptr < header_end:
            raise CoffError("symbol table overlaps headers")
        if not in_range(symptr, nsym * SYMBOL_SIZE, len(data)):
            raise CoffError("symbol table exceeds file")
        str_off = symptr + nsym * SYMBOL_SIZE
    else:
        str_off = len(data)

    if str_off == len(data) and nsym:
        raise CoffError("missing string table")
    if str_off == len(data):
        strtab = b"\x04\x00\x00\x00"
    else:
        if not in_range(str_off, 4, len(data)):
            raise CoffError("truncated string table size")
        str_size = u32(data, str_off)
        if str_size < 4:
            raise CoffError("string table size too small")
        if not in_range(str_off, str_size, len(data)):
            raise CoffError("string table exceeds file")
        strtab = data[str_off:str_off + str_size]

    sections = []
    ranges = []
    references = set()
    def interval(start, size):
        if (start < header_end or start + size > symptr or
                any(start < hi and lo < start + size for lo, hi in ranges)):
            raise CoffError("section or relocation data overlaps another region")
        ranges.append((start, start + size))
    reloc_total = 0
    for i in range(nsec):
        off = sect_off + i * SECTION_HEADER_SIZE
        raw_name = data[off:off + 8]
        raw_size = u32(data, off + 16)
        raw_ptr = u32(data, off + 20)
        rel_ptr = u32(data, off + 24)
        nrel = u16(data, off + 32)
        chars = u32(data, off + 36)
        name = section_name(raw_name, strtab)
        if chars & 0x01000000:
            raise CoffError("extended relocation counts are unsupported")
        if raw_size and not (raw_ptr == 0 and chars & 0x80 and not chars & IMAGE_SCN_CNT_CODE):
            interval(raw_ptr, raw_size)
        if nrel:
            interval(rel_ptr, nrel * RELOC_SIZE)
        if raw_size and not in_range(raw_ptr, raw_size, len(data)):
            raise CoffError("section %s raw data exceeds file" % name)
        if nrel > MAX_RELOCS_PER_SECTION:
            raise CoffError("relocation count out of range")
        if nrel and not in_range(rel_ptr, nrel * RELOC_SIZE, len(data)):
            raise CoffError("section %s relocation table exceeds file" % name)
        for r in range(nrel):
            roff = rel_ptr + r * RELOC_SIZE
            sym_index = u32(data, roff + 4)
            if u32(data, roff) >= raw_size:
                raise CoffError("relocation outside section")
            references.add(sym_index)
            if nsym == 0 or sym_index >= nsym:
                raise CoffError("relocation symbol index out of range")
        reloc_total += nrel
        sections.append({
            "name": name,
            "raw_size": raw_size,
            "characteristics": chars,
            "code": bool(chars & IMAGE_SCN_CNT_CODE),
            "execute": bool(chars & IMAGE_SCN_MEM_EXECUTE),
        })
    result["sections"] = [s["name"] for s in sections]
    result["relocation_count"] = reloc_total

    defined = []
    undefined = []
    found = None
    primary = set()
    i = 0
    while i < nsym:
        primary.add(i)
        off = symptr + i * SYMBOL_SIZE
        raw = data[off:off + 8]
        value = u32(data, off + 8)
        section = i16(data, off + 12)
        storage = data[off + 16]
        naux = data[off + 17]
        name = symbol_name(raw, strtab)
        if section > nsec:
            raise CoffError("symbol section does not exist")
        if storage == IMAGE_SYM_CLASS_EXTERNAL:
            if section == IMAGE_SYM_UNDEFINED:
                if name not in undefined:
                    undefined.append(name)
            elif section > 0:
                if name not in defined:
                    defined.append(name)
                if name == wanted:
                    if found is not None:
                        raise CoffError("duplicate symbol definition")
                    found = {
                        "section": section,
                        "value": value,
                    }
            else:
                errors.append("external symbol %s has invalid section %d" % (name, section))
        i += 1 + naux
        if i > nsym:
            raise CoffError("auxiliary symbol records exceed table")

    if references - primary:
        raise CoffError("relocation references auxiliary record")
    if found and wanted in undefined:
        raise CoffError("conflicting declaration")
    result["defined_symbols"] = defined
    result["undefined_symbols"] = undefined

    if found is None:
        if wanted in undefined:
            errors.append("symbol %s is only an undefined declaration" % wanted)
        else:
            errors.append("symbol %s not found as a defined external" % wanted)
    else:
        sec_index = found["section"] - 1
        if sec_index < 0 or sec_index >= len(sections):
            errors.append("symbol %s section index out of range" % wanted)
        else:
            sec = sections[sec_index]
            if not (sec["code"] and sec["execute"]):
                errors.append("symbol %s is not in an executable code section" % wanted)
            elif sec["raw_size"] <= 0:
                errors.append("symbol %s is in an empty code section" % wanted)
            elif found["value"] >= sec["raw_size"]:
                errors.append("symbol %s offset exceeds section size" % wanted)

    if machine != MACHINE_ARM64:
        result["status"] = "fail"
    elif errors:
        result["status"] = "fail"
    else:
        result["status"] = "pass"
    return result


def write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Check an ARM64 COFF object")
    parser.add_argument("--obj", required=True)
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--json", required=True)
    return parser.parse_args(argv)


def main(argv=None):
    try:
        args = parse_args(argv if argv is not None else sys.argv[1:])
    except SystemExit as exc:
        return 2 if exc.code else 0

    obj = Path(args.obj)
    try:
        data = obj.read_bytes()
    except Exception as exc:
        payload = empty_result()
        payload["errors"] = ["cannot read object: %s" % exc]
        try:
            write_json(args.json, payload)
        except Exception:
            pass
        return 2

    try:
        payload = parse_coff(data, args.symbol)
    except CoffError as exc:
        payload = empty_result()
        payload["errors"] = [str(exc)]
        write_json(args.json, payload)
        return 1
    except Exception as exc:
        payload = empty_result()
        payload["errors"] = ["parse failed: %s" % exc]
        write_json(args.json, payload)
        return 1

    write_json(args.json, payload)
    return 0 if payload["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
