#!/usr/bin/env python3
"""Extract and validate the caiman MP host board description.

Scope: the public DTS subset in
caimito/dts/zumapro-caiman-mp.dts at
38a058681d6cefbb95200dc8a5348939773eb9d6.  It intentionally does not try to
be a complete DTS compiler.  Unknown syntax and unverifiable runtime state are
rejected, never guessed.

Commands:
  caiman_host_board.py extract --source PATH --out PATH
  caiman_host_board.py validate --input PATH
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

SCHEMA = "ios-pixel.host-board.v1"
SOURCE_REVISION = "38a058681d6cefbb95200dc8a5348939773eb9d6"
SOURCE_SHA256 = "9e1fe3a113de8300e851cf1b3f7e824ea664e16a5dfddb92153f63e57188f433"
SOURCE_PATH = "dts/zumapro-caiman-mp.dts"

EXPECTED_TARGET = "caiman"
EXPECTED_VARIANT = "MP"
EXPECTED_BOARD_ID = "0x60906"
EXPECTED_BOARD_REV = "0x010000"
EXPECTED_MODEL = "ZUMA PRO CAIMAN MP board based on ZUMA PRO"
EXPECTED_COMPATIBLE = ["google,ZUMA PRO CAIMAN", "google,ZUMA PRO"]
RUNTIME_FIELDS = [
    "entry",
    "memory_map",
    "visible_output",
    "persistent_writes",
    "return_to_android",
]
RUNTIME_VALUE = "unknown"


class ParseError(Exception):
    pass


class ValidationError(Exception):
    pass


# ---------------------------------------------------------------------------
# DTS subset parser
# ---------------------------------------------------------------------------

def strip_comments(text: str) -> str:
    """Remove // and /* */ comments while preserving strings and newlines."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    while i < n:
        c = text[i]
        if in_string:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_string = False
            i += 1
            continue
        if c == '"':
            in_string = True
            out.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in "\r\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            out.append(" ")  # A comment must never join two tokens.
            closed = False
            while i < n:
                if text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    i += 2
                    closed = True
                    break
                if text[i] in "\r\n":
                    out.append(text[i])
                i += 1
            if not closed:
                raise ParseError("unterminated block comment")
            continue
        out.append(c)
        i += 1
    if in_string:
        raise ParseError("unterminated string literal")
    return "".join(out)


_PREPROCESSOR_RE = re.compile(
    r"^\s*#\s*(include|define|if|ifdef|ifndef|else|elif|endif|undef|pragma|line|error)\b"
)


def remove_preprocessor(text: str) -> str:
    """Ignore #include lines; reject other preprocessor directives."""
    kept: list[str] = []
    for line in text.splitlines(keepends=True):
        m = _PREPROCESSOR_RE.match(line)
        if not m:
            kept.append(line)
            continue
        if m.group(1) != "include":
            raise ParseError(f"unsupported preprocessor directive: # {m.group(1)}")
    return "".join(kept)


_TOKEN_RE = re.compile(
    r"""
      (?P<string>"(?:\\.|[^"\\])*")
    | (?P<number>0[xX][0-9a-fA-F]+|[0-9]+)
    | (?P<ident>[A-Za-z_#][A-Za-z0-9_@.,+\-#]*)
    | (?P<punct>[{};=<>,\[\]()&/])
    | (?P<ws>\s+)
    """,
    re.VERBOSE | re.DOTALL,
)


def tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    pos = 0
    for m in _TOKEN_RE.finditer(text):
        if m.start() != pos:
            raise ParseError(f"unsupported character near offset {pos}")
        tok = m.group(0)
        if m.lastgroup != "ws":
            tokens.append(tok)
        pos = m.end()
    if pos != len(text):
        raise ParseError(f"unsupported character near offset {pos}")
    return tokens


class Node:
    def __init__(self) -> None:
        self.props: dict[str, list[str]] = {}
        self.children: dict[str, "Node"] = {}


class DtsParser:
    def __init__(self, tokens: list[str]) -> None:
        self.tokens = tokens
        self.i = 0

    def eof(self) -> bool:
        return self.i >= len(self.tokens)

    def peek(self, n: int = 0) -> str | None:
        j = self.i + n
        return self.tokens[j] if j < len(self.tokens) else None

    def take(self) -> str:
        if self.eof():
            raise ParseError("unexpected end of file")
        tok = self.tokens[self.i]
        self.i += 1
        return tok

    def expect(self, wanted: str) -> None:
        got = self.take()
        if got != wanted:
            raise ParseError(f"expected {wanted!r}, got {got!r}")

    def take_ident(self) -> str:
        tok = self.take()
        if not re.fullmatch(r"[A-Za-z_#][A-Za-z0-9_@.,+\-#]*", tok):
            raise ParseError(f"expected node/property name, got {tok!r}")
        return tok

    def skip_until_semicolon(self) -> None:
        while not self.eof():
            tok = self.take()
            if tok == ";":
                return
            if tok in "{}":
                raise ParseError("unexpected brace while skipping a top-level statement")
        raise ParseError("missing ';' at top level")

    def parse_property_value(self) -> list[str]:
        values: list[str] = []
        while not self.eof():
            tok = self.peek()
            if tok == ";":
                self.i += 1
                return values
            if tok in "{}":
                raise ParseError("unterminated property value (missing ';')")
            values.append(self.take())
        raise ParseError("unterminated property value at end of file")

    def parse_node_body(self) -> Node:
        node = Node()
        while not self.eof():
            tok = self.peek()
            if tok == "}":
                self.i += 1
                return node
            if tok == ";":
                self.i += 1
                continue
            first = self.take_ident()
            name = first
            if self.peek() == ":":
                # label: actual node name follows; labels are ignored.
                self.i += 1
                name = self.take_ident()
            nxt = self.peek()
            if nxt == "=":
                self.i += 1
                value = self.parse_property_value()
                if name in node.props:
                    raise ParseError(f"duplicate property {name!r}")
                node.props[name] = value
            elif nxt == "{":
                self.i += 1
                child = self.parse_node_body()
                self.expect(";")
                if name in node.children:
                    raise ParseError(f"duplicate node {name!r}")
                node.children[name] = child
            elif nxt == ";":
                self.i += 1
                if name in node.props:
                    raise ParseError(f"duplicate property {name!r}")
                node.props[name] = []
            else:
                raise ParseError(
                    f"unsupported syntax after {name!r}: {nxt!r} (expected '=', '{{' or ';')"
                )
        raise ParseError("unterminated node body (missing '}')")

    def skip_labelled_or_reference_node(self) -> None:
        """Skip a top-level &label { ... }; or label: node { ... }; construct."""
        if self.peek() == "&":
            self.i += 1
            self.take_ident()
        else:
            self.take_ident()
        if self.peek() == ":":
            self.i += 1
            self.take_ident()
        if self.peek() == "{":
            self.i += 1
            self.parse_node_body()
            self.expect(";")
        else:
            raise ParseError("top-level reference/label node has no body")

    def parse_document(self) -> Node:
        root: Node | None = None
        while not self.eof():
            tok = self.peek()
            if tok == ";":
                self.i += 1
                continue
            if tok == "/":
                if self.peek(1) == "{":
                    self.i += 2
                    body = self.parse_node_body()
                    self.expect(";")
                    if root is None:
                        root = body
                    else:
                        # DTS permits multiple root fragments. Merge, but never
                        # silently overwrite a duplicate property or node.
                        for k, v in body.props.items():
                            if k in root.props:
                                raise ParseError(f"duplicate root property {k!r}")
                            root.props[k] = v
                        for k, v in body.children.items():
                            if k in root.children:
                                raise ParseError(f"duplicate root node {k!r}")
                            root.children[k] = v
                else:
                    # /dts-v1/;, /plugin/; and other top-level directive-like
                    # statements. The target file only uses these.
                    self.skip_until_semicolon()
                continue
            if tok == "&":
                self.skip_labelled_or_reference_node()
                continue
            # A top-level label: node { ... }; construct.
            if self.peek(1) == ":":
                self.skip_labelled_or_reference_node()
                continue
            raise ParseError(f"unsupported top-level token {tok!r}")
        if root is None:
            raise ParseError("no root node found")
        return root


# ---------------------------------------------------------------------------
# Value conversion
# ---------------------------------------------------------------------------

def decode_string(token: str) -> str:
    if not (len(token) >= 2 and token[0] == '"' and token[-1] == '"'):
        raise ParseError(f"expected string literal, got {token!r}")
    body = token[1:-1]
    out: list[str] = []
    i = 0
    escapes = {"\\": "\\", '"': '"', "n": "\n", "t": "\t", "r": "\r", "0": "\0"}
    while i < len(body):
        c = body[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        i += 1
        if i >= len(body):
            raise ParseError("unterminated escape in string")
        e = body[i]
        if e in escapes:
            out.append(escapes[e])
            i += 1
            continue
        if e == "x":
            if i + 2 >= len(body):
                raise ParseError("short hex escape in string")
            hexpart = body[i + 1:i + 3]
            if not re.fullmatch(r"[0-9a-fA-F]{2}", hexpart):
                raise ParseError("invalid hex escape in string")
            out.append(chr(int(hexpart, 16)))
            i += 3
            continue
        raise ParseError(f"unsupported string escape \\{e}")
    return "".join(out)


def single_cell(tokens: list[str], name: str) -> str:
    if len(tokens) != 3 or tokens[0] != "<" or tokens[2] != ">":
        raise ParseError(f"{name} must be a single <0x...> cell")
    raw = tokens[1]
    if not re.fullmatch(r"0[xX][0-9a-fA-F]+", raw):
        raise ParseError(f"{name} must be a hexadecimal cell, got {raw!r}")
    return "0x" + raw[2:].lower()


def single_string(tokens: list[str], name: str) -> str:
    if len(tokens) != 1:
        raise ParseError(f"{name} must be one string literal")
    return decode_string(tokens[0])


def string_list(tokens: list[str], name: str) -> list[str]:
    if not tokens:
        raise ParseError(f"{name} is empty")
    out: list[str] = []
    expect_string = True
    for tok in tokens:
        if expect_string:
            out.append(decode_string(tok))
            expect_string = False
        else:
            if tok != ",":
                raise ParseError(f"{name} has invalid token {tok!r}")
            expect_string = True
    if expect_string:
        raise ParseError(f"{name} ends with a comma")
    return out


def extract_description(root: Node) -> dict[str, Any]:
    # Only root-level properties are accepted as board identity.
    try:
        board_id_tokens = root.props["board_id"]
        board_rev_tokens = root.props["board_rev"]
    except KeyError as exc:
        raise ParseError(f"missing root property {exc.args[0]!r}") from None
    board_id = single_cell(board_id_tokens, "board_id")
    board_rev = single_cell(board_rev_tokens, "board_rev")

    fragment = root.children.get("fragment@boardbase")
    if fragment is None:
        raise ParseError("missing fragment@boardbase node")
    target_tokens = fragment.props.get("target-path")
    if target_tokens is None:
        raise ParseError("missing fragment@boardbase/target-path")
    target_path = single_string(target_tokens, "target-path")
    if target_path != "/":
        raise ParseError(f"fragment@boardbase target-path is not '/': {target_path!r}")

    overlay = fragment.children.get("__overlay__")
    if overlay is None:
        raise ParseError("missing fragment@boardbase/__overlay__ node")
    if "model" not in overlay.props:
        raise ParseError("missing fragment@boardbase/__overlay__/model")
    if "compatible" not in overlay.props:
        raise ParseError("missing fragment@boardbase/__overlay__/compatible")
    model = single_string(overlay.props["model"], "model")
    compatible = string_list(overlay.props["compatible"], "compatible")

    return {
        "schema": SCHEMA,
        "target": EXPECTED_TARGET,
        "variant": EXPECTED_VARIANT,
        "source": {
            "revision": SOURCE_REVISION,
            "path": SOURCE_PATH,
        },
        "board": {
            "board_id": board_id,
            "board_rev": board_rev,
            "model": model,
            "compatible": compatible,
        },
        "runtime": {name: RUNTIME_VALUE for name in RUNTIME_FIELDS},
        "host_only": True,
        "allow_pack": False,
    }


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _pairs_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def load_json_strict(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValidationError(f"cannot read {path}: {exc}") from None
    try:
        return json.loads(text, object_pairs_hook=_pairs_no_duplicates)
    except ValidationError:
        raise
    except json.JSONDecodeError as exc:
        raise ValidationError(f"invalid JSON: {exc}") from None


def _require_dict(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError(f"{field} must be an object")
    return value


def _require_keys(obj: dict[str, Any], keys: list[str], field: str) -> None:
    expected = set(keys)
    actual = set(obj)
    missing = [k for k in keys if k not in obj]
    extra = sorted(actual - expected)
    if missing or extra:
        parts = []
        if missing:
            parts.append("missing " + ", ".join(missing))
        if extra:
            parts.append("extra " + ", ".join(extra))
        raise ValidationError(f"{field}: " + "; ".join(parts))


def _require_string(value: Any, field: str) -> str:
    if type(value) is not str:
        raise ValidationError(f"{field} must be a string")
    return value


def validate_description(obj: Any) -> None:
    root = _require_dict(obj, "root")
    _require_keys(
        root,
        ["schema", "target", "variant", "source", "board", "runtime", "host_only", "allow_pack"],
        "root",
    )
    if _require_string(root["schema"], "schema") != SCHEMA:
        raise ValidationError(f"schema must be {SCHEMA!r}")
    if _require_string(root["target"], "target") != EXPECTED_TARGET:
        raise ValidationError(f"target must be {EXPECTED_TARGET!r}")
    if _require_string(root["variant"], "variant") != EXPECTED_VARIANT:
        raise ValidationError(f"variant must be {EXPECTED_VARIANT!r}")

    source = _require_dict(root["source"], "source")
    _require_keys(source, ["revision", "path"], "source")
    if _require_string(source["revision"], "source.revision") != SOURCE_REVISION:
        raise ValidationError(f"source.revision must be {SOURCE_REVISION!r}")
    if _require_string(source["path"], "source.path") != SOURCE_PATH:
        raise ValidationError(f"source.path must be {SOURCE_PATH!r}")

    board = _require_dict(root["board"], "board")
    _require_keys(board, ["board_id", "board_rev", "model", "compatible"], "board")
    if _require_string(board["board_id"], "board.board_id") != EXPECTED_BOARD_ID:
        raise ValidationError(f"board.board_id must be {EXPECTED_BOARD_ID!r}")
    if _require_string(board["board_rev"], "board.board_rev") != EXPECTED_BOARD_REV:
        raise ValidationError(f"board.board_rev must be {EXPECTED_BOARD_REV!r}")
    if _require_string(board["model"], "board.model") != EXPECTED_MODEL:
        raise ValidationError(f"board.model must be {EXPECTED_MODEL!r}")
    compat = board["compatible"]
    if type(compat) is not list or len(compat) != 2 or any(type(x) is not str for x in compat):
        raise ValidationError("board.compatible must be a list of two strings")
    if compat != EXPECTED_COMPATIBLE:
        raise ValidationError(
            "board.compatible must be exactly "
            + json.dumps(EXPECTED_COMPATIBLE, ensure_ascii=False)
            + " in this order"
        )

    runtime = _require_dict(root["runtime"], "runtime")
    _require_keys(runtime, RUNTIME_FIELDS, "runtime")
    for field in RUNTIME_FIELDS:
        if _require_string(runtime[field], f"runtime.{field}") != RUNTIME_VALUE:
            raise ValidationError(f"runtime.{field} must be {RUNTIME_VALUE!r}")

    if type(root["host_only"]) is not bool or root["host_only"] is not True:
        raise ValidationError("host_only must be the JSON boolean true")
    if type(root["allow_pack"]) is not bool or root["allow_pack"] is not False:
        raise ValidationError("allow_pack must be the JSON boolean false")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def parse_subset(text: str) -> dict[str, Any]:
    """Parse selected fields only. The CLI additionally checks source provenance."""
    text = strip_comments(text)
    text = remove_preprocessor(text)
    tokens = tokenize(text)
    root = DtsParser(tokens).parse_document()
    description = extract_description(root)
    # Extraction and validation are one operation: wrong boards or wrong
    # fields must never leave behind a file that looks like a success.
    validate_description(description)
    return description


def render_description(desc: dict[str, Any]) -> str:
    """Render with the example's compact compatible array and 2-space indent."""
    q = lambda v: json.dumps(v, ensure_ascii=False)
    lines = [
        "{",
        f'  "schema": {q(desc["schema"])},',
        f'  "target": {q(desc["target"])},',
        f'  "variant": {q(desc["variant"])},',
        '  "source": {',
        f'    "revision": {q(desc["source"]["revision"])},',
        f'    "path": {q(desc["source"]["path"])}',
        "  },",
        '  "board": {',
        f'    "board_id": {q(desc["board"]["board_id"])},',
        f'    "board_rev": {q(desc["board"]["board_rev"])},',
        f'    "model": {q(desc["board"]["model"])},',
        f'    "compatible": {q(desc["board"]["compatible"])}',
        "  },",
        '  "runtime": {',
    ]
    rt = desc["runtime"]
    for i, key in enumerate(RUNTIME_FIELDS):
        comma = "," if i < len(RUNTIME_FIELDS) - 1 else ""
        lines.append(f'    {q(key)}: {q(rt[key])}{comma}')
    lines.extend([
        "  },",
        f'  "host_only": {q(desc["host_only"])},',
        f'  "allow_pack": {q(desc["allow_pack"])}',
        "}",
    ])
    return "\n".join(lines) + "\n"


def write_json_atomic(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    os.close(fd)
    try:
        with open(tmp_name, "w", encoding="utf-8", newline="\n") as f:
            f.write(render_description(obj))
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def cmd_extract(source: Path, out: Path) -> int:
    try:
        if source.resolve() == out.resolve():
            raise ValidationError("source and output must be different files")
        raw = source.read_bytes().replace(b"\r\n", b"\n")
        description = parse_subset(raw.decode("utf-8"))
        if hashlib.sha256(raw).hexdigest() != SOURCE_SHA256:
            raise ValidationError("source bytes differ from the pinned DTS (LF or CRLF expected)")
        write_json_atomic(out, description)
    except (ParseError, ValidationError, UnicodeError) as exc:
        print(f"extract failed: {exc}", file=sys.stderr)
        return 1
    except (OSError, UnicodeError) as exc:
        print(f"extract failed: {exc}", file=sys.stderr)
        return 2
    print(f"wrote {out} (target={description['target']}, variant={description['variant']})")
    return 0


def cmd_validate(input_path: Path) -> int:
    try:
        obj = load_json_strict(input_path)
        validate_description(obj)
    except ValidationError as exc:
        print(f"validate failed: {exc}", file=sys.stderr)
        return 1
    print("OK: caiman MP host board description matches the expected schema and public board fields")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_extract = sub.add_parser("extract", help="extract JSON from the public DTS subset")
    p_extract.add_argument("--source", required=True, type=Path)
    p_extract.add_argument("--out", required=True, type=Path)

    p_validate = sub.add_parser("validate", help="validate a host board JSON document")
    p_validate.add_argument("--input", required=True, type=Path)

    args = parser.parse_args(argv)
    if args.command == "extract":
        return cmd_extract(args.source, args.out)
    if args.command == "validate":
        return cmd_validate(args.input)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
