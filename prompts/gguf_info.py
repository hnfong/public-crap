"""Read metadata from GGUF model files (header / key-value section only).

This is a tiny, dependency-free (standard library only) module for extracting
the metadata stored in the header of a ``.gguf`` file -- the same information
llama.cpp reads via ``gguf_find_key`` / ``gguf_get_val_*`` -- without loading
the (potentially multi-gigabyte) tensor data.

It is designed to be imported by other Python programs::

    import gguf_info

    ctx = gguf_info.context_length("model.gguf")   # e.g. 262144
    tmpl = gguf_info.chat_template("model.gguf")          # Jinja2 string
    arch = gguf_info.general_architecture("model.gguf")  # e.g. "qwen35"
    header = gguf_info.read_header("model.gguf")          # full header object
    header.metadata["qwen35.rope.freq_base"]              # raw KV access

The module also works as a command-line tool::

    python3 gguf_info.py model.gguf
    python3 gguf_info.py model.gguf --chat-template
    python3 gguf_info.py model.gguf --list --verbose

Conventions used by llama.cpp / the GGUF format (see
``src/llama-arch.cpp`` in llama.cpp):

* ``<arch>.context_length`` (``uint32``) -- the context size the model was
  trained on (``hparams.n_ctx_train`` in llama.cpp).  ``<arch>`` is taken
  from ``general.architecture``.
* ``tokenizer.chat_template`` (``string``) -- the default chat template.
* ``tokenizer.chat_template.<name>`` (``string``) and
  ``tokenizer.chat_templates`` (``array`` of ``string``) -- named templates.
* ``<arch>.rope.scaling.original_context_length`` (``uint32``) -- the
  pre-scaling context length, only present when RoPE scaling was applied.

Error handling
--------------
All malformed-input problems raise :class:`GGUFError` (a ``ValueError``
subclass): missing files raise ``FileNotFoundError`` as usual, while a bad
magic number, unsupported version, truncated data, unknown value type, or
implausible lengths raise ``GGUFError``.  A missing metadata key raises
:class:`MetadataKeyError` (subclass of both ``GGUFError`` and ``KeyError``)
unless a ``default`` is supplied.

No output is produced by default.  Pass ``verbose=True`` to any function
(or ``-v`` on the command line) to get progress messages on stderr.
"""

from __future__ import annotations

import argparse
import logging
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Union

__all__ = [
    "GGUFError",
    "MetadataKeyError",
    "GGUFHeader",
    "read_header",
    "load_metadata",
    "get_metadata",
    "general_architecture",
    "context_length",
    "rope_scaling_original_context_length",
    "chat_template",
    "chat_templates",
    "tokenizer_chat_templates",
    "main",
]

__version__ = "1.0.0"

PathLike = Union[str, Path]

_MAGIC = b"GGUF"
# Header layout: magic(4s) version(u32) tensor_count(u64) kv_count(u64)
_HEADER_STRUCT = struct.Struct("<4sIQQ")
_HEADER_SIZE = _HEADER_STRUCT.size

# GGUF metadata value types (see https://github.com/ggml-org/ggml/blob/master/docs/gguf.md)
_TYPE_UINT8 = 0
_TYPE_INT8 = 1
_TYPE_UINT16 = 2
_TYPE_INT16 = 3
_TYPE_UINT32 = 4
_TYPE_INT32 = 5
_TYPE_FLOAT32 = 6
_TYPE_BOOL = 7
_TYPE_STRING = 8
_TYPE_ARRAY = 9
_TYPE_UINT64 = 10
_TYPE_INT64 = 11
_TYPE_FLOAT64 = 12

_TYPE_NAMES = {
    _TYPE_UINT8: "UINT8", _TYPE_INT8: "INT8",
    _TYPE_UINT16: "UINT16", _TYPE_INT16: "INT16",
    _TYPE_UINT32: "UINT32", _TYPE_INT32: "INT32",
    _TYPE_FLOAT32: "FLOAT32", _TYPE_BOOL: "BOOL",
    _TYPE_STRING: "STRING", _TYPE_ARRAY: "ARRAY",
    _TYPE_UINT64: "UINT64", _TYPE_INT64: "INT64",
    _TYPE_FLOAT64: "FLOAT64",
}

# Scalar types: type id -> struct format.
_SCALAR_FORMATS = {
    _TYPE_UINT8: "<B", _TYPE_INT8: "<b",
    _TYPE_UINT16: "<H", _TYPE_INT16: "<h",
    _TYPE_UINT32: "<I", _TYPE_INT32: "<i",
    _TYPE_FLOAT32: "<f", _TYPE_BOOL: "<?",
    _TYPE_UINT64: "<Q", _TYPE_INT64: "<q",
    _TYPE_FLOAT64: "<d",
}

_MAX_SUPPORTED_VERSION = 3


class GGUFError(ValueError):
    """Raised when a file is not a valid (supported) GGUF file."""


class MetadataKeyError(GGUFError, KeyError):
    """Raised when a requested GGUF metadata key is absent.

    Subclasses both :class:`GGUFError` and :class:`KeyError`, so either
    ``except GGUFError`` or ``except KeyError`` catches it.
    """


def _debug(verbose: bool, message: str) -> None:
    """Emit a diagnostic on stderr, but only when ``verbose`` is true."""
    if verbose:
        print(f"[gguf_info] {message}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Low-level parsing
# ---------------------------------------------------------------------------

def _read_exact(f, nbytes: int, what: str) -> bytes:
    data = f.read(nbytes)
    if len(data) != nbytes:
        raise GGUFError(
            f"unexpected end of file while reading {what}: "
            f"wanted {nbytes} bytes, got {len(data)}"
        )
    return data


def _read_uint(f, fmt: str, what: str) -> Any:
    size = struct.calcsize(fmt)
    return struct.unpack(fmt, _read_exact(f, size, what))[0]


def _read_length(f, file_size: int, what: str) -> int:
    """Read a u64 length/count, rejecting values that cannot fit in the file."""
    length = _read_uint(f, "<Q", what)
    remaining = file_size - f.tell()
    if length > remaining:
        raise GGUFError(
            f"implausible {what}: {length} exceeds the {remaining} bytes "
            f"remaining in the file (truncated or corrupt GGUF)"
        )
    return length


def _read_string(f, file_size: int) -> str:
    length = _read_length(f, file_size, "string length")
    raw = _read_exact(f, length, "string value")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GGUFError(f"metadata string is not valid UTF-8: {exc}") from exc


def _read_value(f, type_id: int, file_size: int) -> Any:
    if type_id in _SCALAR_FORMATS:
        fmt = _SCALAR_FORMATS[type_id]
        return struct.unpack(fmt, _read_exact(f, struct.calcsize(fmt),
                                               _TYPE_NAMES[type_id] + " value"))[0]
    if type_id == _TYPE_STRING:
        return _read_string(f, file_size)
    if type_id == _TYPE_ARRAY:
        elem_type = _read_uint(f, "<I", "array element type")
        if elem_type not in _TYPE_NAMES:
            raise GGUFError(f"unknown array element type {elem_type}")
        count = _read_length(f, file_size, "array length")
        return [_read_value(f, elem_type, file_size) for _ in range(count)]
    raise GGUFError(f"unknown metadata value type {type_id}")


def _parse_header(f, path: PathLike, verbose: bool) -> "GGUFHeader":
    file_size = f.seek(0, 2)
    f.seek(0)
    if file_size < _HEADER_SIZE:
        raise GGUFError(
            f"{path!r} is only {file_size} bytes; too small for a GGUF header "
            f"(need at least {_HEADER_SIZE})"
        )

    magic, version, tensor_count, kv_count = _HEADER_STRUCT.unpack(
        _read_exact(f, _HEADER_SIZE, "GGUF header")
    )
    if magic != _MAGIC:
        raise GGUFError(
            f"{path!r} is not a GGUF file (magic {magic!r}, expected {_MAGIC!r})"
        )
    if version < 1 or version > _MAX_SUPPORTED_VERSION:
        raise GGUFError(
            f"unsupported GGUF version {version} in {path!r} "
            f"(supported: 1..{_MAX_SUPPORTED_VERSION})"
        )
    _debug(verbose, f"{path}: GGUF v{version}, {tensor_count} tensors, "
                    f"{kv_count} metadata keys")

    metadata: Dict[str, Any] = {}
    for index in range(kv_count):
        key = _read_string(f, file_size)
        if not key:
            raise GGUFError(f"{path!r}: empty metadata key at index {index}")
        type_id = _read_uint(f, "<I", f"type of metadata key {key!r}")
        if type_id not in _TYPE_NAMES:
            raise GGUFError(
                f"{path!r}: metadata key {key!r} has unknown type {type_id}"
            )
        metadata[key] = _read_value(f, type_id, file_size)
        _debug(verbose, f"  {key} ({_TYPE_NAMES[type_id]})")

    header = GGUFHeader(
        path=Path(path),
        version=version,
        tensor_count=tensor_count,
        kv_count=kv_count,
        metadata=metadata,
        header_end_offset=f.tell(),
    )
    _debug(verbose, f"header ends at offset {header.header_end_offset}; "
                    f"tensor info follows (not parsed)")
    return header


# ---------------------------------------------------------------------------
# Header object
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GGUFHeader:
    """Parsed GGUF header: file-level info plus the metadata (KV) mapping."""

    path: Path
    version: int
    tensor_count: int
    kv_count: int
    metadata: Mapping[str, Any] = field(repr=False)
    #: Offset of the first tensor-info record (i.e. just past the KVs).
    header_end_offset: int = 0

    # -- generic access -----------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        return self.metadata.get(key, default)

    def require(self, key: str) -> Any:
        """Return ``metadata[key]``, raising :class:`MetadataKeyError` if absent."""
        try:
            return self.metadata[key]
        except KeyError:
            raise MetadataKeyError(
                f"metadata key {key!r} not found in {self.path}"
            ) from None

    # -- derived info -------------------------------------------------------
    @property
    def general_architecture(self) -> Optional[str]:
        """Value of ``general.architecture`` (e.g. ``"qwen35"``), or ``None``."""
        value = self.metadata.get("general.architecture")
        return value if isinstance(value, str) else None

    def _arch_key(self, suffix: str) -> str:
        arch = self.general_architecture
        if arch is None:
            raise MetadataKeyError(
                f"cannot build key {suffix!r}: 'general.architecture' is missing "
                f"in {self.path}"
            )
        return f"{arch}.{suffix}"

    @property
    def context_length(self) -> int:
        """``<arch>.context_length`` -- context size the model was trained on.

        Raises :class:`MetadataKeyError` if the key is absent (some
        architectures / hand-made files omit it).
        """
        key = self._arch_key("context_length")
        value = self.require(key)
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise GGUFError(
                f"metadata key {key!r} in {self.path} is not a positive "
                f"integer: {value!r}"
            )
        return int(value)

    @property
    def rope_scaling_original_context_length(self) -> Optional[int]:
        """``<arch>.rope.scaling.original_context_length`` or ``None`` if absent."""
        if self.general_architecture is None:
            return None
        value = self.metadata.get(self._arch_key("rope.scaling.original_context_length"))
        return int(value) if isinstance(value, int) and not isinstance(value, bool) else None

    @property
    def chat_template(self) -> Optional[str]:
        """Default template from ``tokenizer.chat_template``, or ``None``."""
        value = self.metadata.get("tokenizer.chat_template")
        return value if isinstance(value, str) else None

    def named_chat_template(self, name: str) -> Optional[str]:
        """Template from ``tokenizer.chat_template.<name>``, or ``None``."""
        value = self.metadata.get(f"tokenizer.chat_template.{name}")
        return value if isinstance(value, str) else None

    @property
    def tokenizer_chat_templates(self) -> list:
        """Raw ``tokenizer.chat_templates`` value: list of named-template names."""
        value = self.metadata.get("tokenizer.chat_templates")
        return list(value) if isinstance(value, list) else []

    def chat_templates(self) -> Dict[str, str]:
        """All templates: ``{"default": ..., "<name>": ...}`` (present ones only)."""
        result: Dict[str, str] = {}
        if self.chat_template is not None:
            result["default"] = self.chat_template
        for name in self.tokenizer_chat_templates:
            template = self.named_chat_template(name)
            if template is not None:
                result[name] = template
        return result

    def summary(self) -> str:
        lines = [
            f"path: {self.path}",
            f"gguf_version: {self.version}",
            f"tensors: {self.tensor_count}",
            f"metadata_keys: {self.kv_count}",
            f"general.architecture: {self.general_architecture}",
        ]
        try:
            lines.append(f"context_length: {self.context_length}")
        except GGUFError:
            lines.append("context_length: (not present)")
        templates = self.chat_templates()
        lines.append(f"chat_templates: {', '.join(templates) or '(none)'}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Convenience functions (one-shot: parse header, answer, done)
# ---------------------------------------------------------------------------

def read_header(path: PathLike, *, verbose: bool = False) -> GGUFHeader:
    """Parse only the header (magic + metadata) of the GGUF file at ``path``.

    Tensor data is never touched, so this is fast even for multi-GB models.
    Raises ``FileNotFoundError`` / ``IsADirectoryError`` for bad paths and
    :class:`GGUFError` for non-GGUF or corrupt input.
    """
    _debug(verbose, f"reading header of {path}")
    with open(path, "rb") as f:  # raises OSError subclasses for bad paths
        return _parse_header(f, path, verbose)


def load_metadata(path: PathLike, *, verbose: bool = False) -> Dict[str, Any]:
    """Return the raw metadata mapping (a plain ``dict`` copy)."""
    return dict(read_header(path, verbose=verbose).metadata)


def get_metadata(path: PathLike, key: str, default: Any = None,
                 *, verbose: bool = False) -> Any:
    """Return ``metadata[key]``, or ``default`` if the key is absent."""
    return read_header(path, verbose=verbose).get(key, default)


def general_architecture(path: PathLike, *, verbose: bool = False) -> Optional[str]:
    """Return ``general.architecture`` (e.g. ``"qwen35"``), or ``None``."""
    return read_header(path, verbose=verbose).general_architecture


def context_length(path: PathLike, *, verbose: bool = False) -> int:
    """Return ``<arch>.context_length`` -- the context size the model was trained on.

    Raises :class:`MetadataKeyError` if the key is absent.
    """
    return read_header(path, verbose=verbose).context_length


def rope_scaling_original_context_length(
    path: PathLike, *, verbose: bool = False
) -> Optional[int]:
    """Return ``<arch>.rope.scaling.original_context_length``, or ``None``."""
    return read_header(path, verbose=verbose).rope_scaling_original_context_length


def chat_template(path: PathLike, name: Optional[str] = None,
                  *, verbose: bool = False) -> Optional[str]:
    """Return a chat template (Jinja2 string), or ``None`` if absent.

    With ``name=None`` (default) returns ``tokenizer.chat_template``;
    with a name, returns ``tokenizer.chat_template.<name>``.
    """
    header = read_header(path, verbose=verbose)
    return header.chat_template if name is None else header.named_chat_template(name)


def chat_templates(path: PathLike, *, verbose: bool = False) -> Dict[str, str]:
    """Return all chat templates as ``{"default": ..., "<name>": ...}``."""
    return read_header(path, verbose=verbose).chat_templates()


def tokenizer_chat_templates(path: PathLike, *, verbose: bool = False) -> list:
    """Return the raw ``tokenizer.chat_templates`` value (list of names)."""
    return read_header(path, verbose=verbose).tokenizer_chat_templates


# ---------------------------------------------------------------------------
# Command-line interface
# ---------------------------------------------------------------------------

def _cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gguf_info.py",
        description="Extract metadata (training context, chat template, ...) "
                    "from a GGUF file without loading its tensors.",
    )
    parser.add_argument("path", help="path to a .gguf file")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="print parsing details to stderr")
    parser.add_argument("-l", "--list", action="store_true",
                        help="dump all metadata keys (long string values truncated)")
    parser.add_argument("-c", "--context-length", action="store_true",
                        help="print only <arch>.context_length")
    parser.add_argument("-t", "--chat-template", action="store_true",
                        help="print the (default) chat template")
    parser.add_argument("--chat-template-name", metavar="NAME",
                        help="print the named chat template 'tokenizer.chat_template.NAME'")
    parser.add_argument("--key", metavar="KEY",
                        help="print the raw value of metadata key KEY")
    return parser


def main(argv: Optional[list] = None) -> int:
    args = _cli().parse_args(argv)
    try:
        header = read_header(args.path, verbose=args.verbose)
    except (OSError, GGUFError) as exc:
        print(f"gguf_info: error: {exc}", file=sys.stderr)
        return 1

    try:
        if args.list:
            for key, value in header.metadata.items():
                shown = repr(value)
                if len(shown) > 200:
                    shown = shown[:197] + "..."
                print(f"{key} = {shown}")
        elif args.context_length:
            print(header.context_length)
        elif args.chat_template or args.chat_template_name:
            template = (header.chat_template if not args.chat_template_name
                        else header.named_chat_template(args.chat_template_name))
            if template is None:
                print(f"gguf_info: no chat template "
                      f"{'default' if not args.chat_template_name else args.chat_template_name!r} "
                      f"in {args.path}", file=sys.stderr)
                return 1
            print(template, end="")
        elif args.key:
            try:
                print(header.require(args.key))
            except MetadataKeyError as exc:
                print(f"gguf_info: error: {exc}", file=sys.stderr)
                return 1
        else:
            print(header.summary())
    except GGUFError as exc:
        print(f"gguf_info: error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""
# gguf_info.py

Dependency-free (Python standard library only, Python ≥ 3.8) module for
extracting metadata from the **header** of a `.gguf` model file — without
loading any tensor data, so it is fast even on multi-GB models.

It reads the same key-value metadata llama.cpp reads via
`gguf_find_key` / `gguf_get_val_*`:

| GGUF key | Meaning |
|---|---|
| `<arch>.context_length` (`uint32`) | Training context size (`hparams.n_ctx_train` in llama.cpp). `<arch>` comes from `general.architecture`. |
| `tokenizer.chat_template` (`string`) | Default chat template (Jinja2). |
| `tokenizer.chat_template.<name>` (`string`) | Named chat template. |
| `tokenizer.chat_templates` (`array` of `string`) | List of named-template names. |
| `<arch>.rope.scaling.original_context_length` (`uint32`) | Pre-RoPE-scaling context length, if present. |

## Importing it

Put `gguf_info.py` next to your program (or on `PYTHONPATH`) and:

```python
import gguf_info

# One-shot helpers (parse the header, answer, done):
ctx  = gguf_info.context_length("model.gguf")          # -> 262144
tmpl = gguf_info.chat_template("model.gguf")          # -> Jinja2 string
arch = gguf_info.general_architecture("model.gguf")  # -> "qwen35"

# Named chat template, all templates, RoPE-scaling base:
tmpl = gguf_info.chat_template("model.gguf", name="chatml")
all_t = gguf_info.chat_templates("model.gguf")        # {"default": ..., "chatml": ...}
names = gguf_info.tokenizer_chat_templates("model.gguf")  # raw tokenizer.chat_templates -> ["chatml"]
orig = gguf_info.rope_scaling_original_context_length("model.gguf")  # int or None

# Raw metadata access:
meta = gguf_info.load_metadata("model.gguf")          # plain dict
print(meta["qwen35.rope.freq_base"])
print(gguf_info.get_metadata("model.gguf", "general.name"))          # value or None
print(gguf_info.get_metadata("model.gguf", "nope", default="?"))     # default

# Or keep a parsed header object around:
header = gguf_info.read_header("model.gguf")
header.version            # GGUF version (1..3)
header.tensor_count       # number of tensors (data not read)
header.metadata           # full KV mapping (read-only)
header.general_architecture  # general.architecture
header.context_length
header.chat_template
header.chat_templates()
header.require("qwen35.rope.freq_base")   # raises if absent
print(header.summary())
```

## Error handling

* `FileNotFoundError` / `IsADirectoryError` — path problems (normal `OSError`s).
* `gguf_info.GGUFError` (`ValueError`) — not a GGUF file (bad `GGUF` magic),
  unsupported version, truncated/corrupt header, unknown value type, or a
  key whose value is the wrong type.
* `gguf_info.MetadataKeyError` (`GGUFError` + `KeyError`) — a requested key
  (e.g. `<arch>.context_length`) is absent. Pass `default=` to `get_metadata()` to
  avoid the exception.

## Verbosity

Nothing is printed by default. Pass `verbose=True` to any function
(e.g. `gguf_info.read_header(p, verbose=True)`) to get a trace of the
keys being parsed on **stderr**.

## Command line

```bash
python3 gguf_info.py model.gguf                 # summary
python3 gguf_info.py model.gguf -v              # summary + parse trace
python3 gguf_info.py model.gguf -c              # <arch>.context_length only
python3 gguf_info.py model.gguf -t              # default chat template
python3 gguf_info.py model.gguf --chat-template-name chatml
python3 gguf_info.py model.gguf --key qwen35.rope.freq_base
python3 gguf_info.py model.gguf -l              # all metadata (long values truncated)
```

Exit status is `0` on success, `1` on any error.

## Tests

```bash
python3 -m pytest test_gguf_info.py      # if pytest is available
python3 test_gguf_info.py                # stdlib unittest fallback
```

The tests build synthetic GGUF headers in memory (no model files needed)
and cover the real Qwen3.5-2B file when present.
"""
