"""
Reader
------

This module contains the reading functionality of ``sdds``.
It provides a high-level function to read SDDS files in different formats, and a series of helpers.
"""

from __future__ import annotations  # For type hints in Python < 3.10

import gzip
import os
import pathlib
import struct
import sys
from collections.abc import Callable, Generator, Iterator
from contextlib import AbstractContextManager
from functools import partial
from typing import IO, Any

import numpy as np

from sdds.classes import (
    ENCODING,
    NUMTYPES_CAST,
    NUMTYPES_SIZES,
    Array,
    Column,
    Data,
    Definition,
    Description,
    Parameter,
    SddsFile,
    get_dtype_str,
)

# ----- Providing Opener Abstractions for the Reader ----- #

OpenerType = Callable[[os.PathLike], AbstractContextManager[IO]]

binary_open = partial(open, mode="rb")  # default opening mode, simple sdds files
gzip_open = partial(gzip.open, mode="rb")  # for gzip-compressed sdds files


# ----- Reader Function ----- #


def read_sdds(
    file_path: pathlib.Path | str,
    endianness: str | None = None,
    opener: OpenerType = binary_open,
) -> SddsFile:
    """
    Reads an SDDS file from the specified ``file_path``.

    Args:
        file_path (Union[pathlib.Path, str]): `Path` object to the input SDDS file. Can be a
            `string`, in which case it will be cast to a `Path` object.
        endianness (str): Endianness of the file, either 'big' or 'little'. If not given,
            the endianness is either extracted from the comments in the header of the file
            (if present) or determined by the machine you are running on. Binary files
            written by this package are all big-endian, and contain a comment in the file.
        opener (OpenerType): Callable to open the SDDS file. Uses `open(file, mode="rb")` by
            default. One can use provided openers for specific format or bring their own, see
            the examples below.

    Returns:
        An `SddsFile` object containing the loaded data.

    Examples:

        To read a typical file, one can use the default options:

        .. code-block:: python

            import sdds

            data = sdds.read("some/location/to/file.sdds")


        To read a ``gzip``-compressed file, use the provided opener function:

        .. code-block:: python

            import sdds
            from sdds.reader import gzip_open

            data = sdds.read("some/location/to/file.sdds.gz", opener=gzip_open)

        To read another specific compression format, bring your own opener abstraction.
        It should take a single parameter for the path-like object pointing to the file,
        and return a context manager providing byte-data of the file. For instance the
        `gzip_opener` from the example above is built as `functools.partial(gzip.open, mode="rb")`.

        .. code-block:: python

            import sdds
            from functools import partial
            from relevant_module import opening_function

            your_opener = partial(opening_function, some_option)
            data = sdds.read("some/location/to/file.sdds.extension", opener=your_opener)
    """
    file_path = pathlib.Path(file_path)
    with opener(file_path) as inbytes:
        if endianness is None:
            endianness = _get_endianness(inbytes)
        version, definition_list, description, data = _read_header(inbytes)
        data_list = _read_data(data, definition_list, inbytes, endianness)

        return SddsFile(version, description, definition_list, data_list)


##############################################################################
# Common reading of header and data.
##############################################################################


def _read_header(
    inbytes: IO[bytes],
) -> tuple[str, list[Definition], Description | None, Data]:
    word_gen = _gen_words(inbytes)
    version = next(word_gen)  # First token is the SDDS version
    assert version == "SDDS1", (
        "This module is compatible with SDDS v1 only... are there really other versions?"
    )
    definitions: list[Definition] = []
    description: Description | None = None
    data: Data | None = None
    for word in word_gen:
        def_dict: dict[str, str] = _get_def_as_dict(word_gen)
        if word in (Column.TAG, Parameter.TAG, Array.TAG):
            definitions.append(
                {Column.TAG: Column, Parameter.TAG: Parameter, Array.TAG: Array}[word](
                    name=def_dict.pop("name"), type=def_dict.pop("type"), **def_dict
                )
            )
            continue
        if word == Description.TAG:
            if description is not None:
                raise ValueError("Two &description tags found.")
            description = Description(**def_dict)
            continue
        if word == "&include":
            # TODO: This should be easy but I will not support it for now.
            raise NotImplementedError
        if word == Data.TAG:
            data = Data(mode=def_dict.pop("mode"))
            break
        raise ValueError(f"Unknown token: {word} encountered.")
    if data is None:
        raise ValueError("Found end of file while looking for &data tag.")
    definitions = _sort_definitions(definitions)
    return version, definitions, description, data


def _sort_definitions(orig_defs: list[Definition]) -> list[Definition]:
    """
    Sorts the definitions in the parameter, array, column order.
    According to the specification, parameters appear first in data pages then arrays
    and then columns. Inside each group they follow the order of appearance in the header.
    """
    definitions: list[Definition] = [
        definition for definition in orig_defs if isinstance(definition, Parameter)
    ]
    definitions.extend([definition for definition in orig_defs if isinstance(definition, Array)])
    definitions.extend([definition for definition in orig_defs if isinstance(definition, Column)])
    return definitions


def _read_data(
    data: Data, definitions: list[Definition], inbytes: IO[bytes], endianness: str
) -> list[Any]:
    if data.mode == "binary":
        return _read_data_binary(definitions, inbytes, endianness)
    if data.mode == "ascii":
        return _read_data_ascii(definitions, inbytes)

    raise ValueError(f"Unsupported data mode {data.mode}.")


##############################################################################
# Binary data reading
##############################################################################


def _read_data_binary(
    definitions: list[Definition], inbytes: IO[bytes], endianness: str
) -> list[Any]:
    row_count: int = _read_bin_int(inbytes, endianness)  # First int in bin data
    functs_dict: dict[type[Definition], Callable] = {
        Parameter: _read_bin_param,
        Column: lambda x, y, z: _read_bin_column(x, y, z, row_count),
        Array: _read_bin_array,
    }
    return [
        functs_dict[definition.__class__](inbytes, definition, endianness)
        for definition in definitions
    ]


def _read_bin_param(
    inbytes: IO[bytes], definition: Parameter, endianness: str
) -> int | float | str:
    try:
        if definition.fixed_value is not None:
            if definition.type == "string":
                return definition.fixed_value
            return NUMTYPES_CAST[definition.type](definition.fixed_value)
    except AttributeError:
        pass
    if definition.type == "string":
        str_len: int = _read_bin_int(inbytes, endianness)
        return _read_string(inbytes, str_len, endianness)
    return NUMTYPES_CAST[definition.type](
        _read_bin_numeric(inbytes, definition.type, 1, endianness)[0]
    )


def _read_bin_column(inbytes: IO[bytes], definition: Column, endianness: str, row_count: int):
    # TODO: This columns things might be interesting to implement.
    raise NotImplementedError("")


def _read_bin_array(inbytes: IO[bytes], definition: Array, endianness: str) -> Any:
    dims, total_len = _read_bin_array_len(inbytes, definition.dimensions, endianness)

    if definition.type == "string":
        len_type = {"u1": "char", "i2": "short"}.get(getattr(definition, "modifier", ""), "long")
        str_array = []
        for _ in range(total_len):
            str_len = int(_read_bin_numeric(inbytes, len_type, 1, endianness)[0])
            str_array.append(_read_string(inbytes, str_len, endianness))
        return str_array

    data = _read_bin_numeric(inbytes, definition.type, total_len, endianness)
    return data.reshape(dims)


def _read_bin_array_len(
    inbytes: IO[bytes], num_dims: int | None, endianness: str
) -> tuple[list[int], int]:
    if num_dims is None:
        num_dims = 1

    dims = [_read_bin_int(inbytes, endianness) for _ in range(num_dims)]
    return dims, int(np.prod(dims))


def _read_bin_numeric(inbytes: IO[bytes], type_: str, count: int, endianness: str) -> Any:
    return np.frombuffer(
        inbytes.read(count * NUMTYPES_SIZES[type_]),
        dtype=np.dtype(get_dtype_str(type_, endianness)),
    )


def _read_bin_int(inbytes: IO[bytes], endianness: str) -> int:
    return int(_read_bin_numeric(inbytes, "long", 1, endianness)[0])


def _read_string(inbytes: IO[bytes], str_len: int, endianness: str) -> str:
    str_dtype = get_dtype_str("string", endianness, length=str_len)
    packed_str = inbytes.read(str_len)
    return struct.unpack(str_dtype, packed_str)[0].decode(ENCODING)


##############################################################################
# ASCII data reading
##############################################################################


def _read_data_ascii(definitions: list[Definition], inbytes: IO[bytes]) -> list[Any]:
    # Decode text using the package encoding, split lines across LF/CRLF, and strip comments
    ascii_text = [
        line
        for line in inbytes.read().decode(ENCODING).splitlines()
        if not line.lstrip().startswith("!")
    ]

    ascii_gen = iter(ascii_text)

    # Iterate through every parameters and arrays in the file
    data: list[Any] = []
    for definition in definitions:
        # Call the function handling the tag we're on
        # Change the current line according to the tag and dimensions
        if isinstance(definition, Parameter):
            data.append(_read_ascii_parameter(ascii_gen, definition))
        elif isinstance(definition, Array):
            data.append(_read_ascii_array(ascii_gen, definition))

    return data


def _next_nonempty_line(ascii_gen: Iterator[str], context: str) -> str:
    for line in ascii_gen:
        if line.strip():
            return line
    raise ValueError(f"Unexpected end of file while reading {context}.")


def _read_ascii_parameter(
    ascii_gen: Iterator[str], definition: Parameter
) -> str | int | float:
    # Check if we got fixed values, no need to read a line if that's the case
    if definition.fixed_value is not None:
        if definition.type == "string":
            return definition.fixed_value
        if definition.type in NUMTYPES_CAST:
            return NUMTYPES_CAST[definition.type](definition.fixed_value)

    # No fixed value -> read a line
    # Strings can be returned without cast (an empty line is an empty string)
    if definition.type == "string":
        try:
            return next(ascii_gen)
        except StopIteration as err:
            raise ValueError(
                f"Unexpected end of file while reading ASCII parameter '{definition.name}'."
            ) from err

    # For other types, skip blank separator lines and cast
    if definition.type in NUMTYPES_CAST:
        return NUMTYPES_CAST[definition.type](
            _next_nonempty_line(ascii_gen, f"ASCII parameter '{definition.name}'").strip()
        )

    raise TypeError(f"Type {definition.type} for Parameter unsupported")


def _read_ascii_array(ascii_gen: Iterator[str], definition: Array) -> np.ndarray:
    # Get the number of elements per dimension
    expected_dims = 1 if definition.dimensions is None else definition.dimensions
    dimensions = np.array(
        _next_nonempty_line(ascii_gen, f"ASCII array '{definition.name}' dimensions").split(),
        dtype="int",
    )
    if len(dimensions) != expected_dims:
        raise ValueError(
            f"ASCII array '{definition.name}' expects {expected_dims} dimension(s), "
            f"got {len(dimensions)}."
        )
    if np.any(dimensions < 0):
        raise ValueError(
            f"ASCII array '{definition.name}' has negative dimension(s): {dimensions.tolist()}."
        )

    expected_len = int(np.prod(dimensions))

    # Get all the data given by the dimensions
    data: list[str] = []
    while len(data) < expected_len:
        try:
            line = next(ascii_gen)
        except StopIteration as err:
            raise ValueError(
                f"Unexpected end of file while reading ASCII array '{definition.name}': "
                f"expected {expected_len} element(s), got {len(data)}."
            ) from err
        data.extend(line.split())

    if len(data) != expected_len:
        raise ValueError(
            f"ASCII array '{definition.name}' has {len(data)} element(s), "
            f"expected {expected_len}."
        )

    # Cast every object to the correct type
    if definition.type != "string":
        data = list(map(NUMTYPES_CAST[definition.type], data))

    # Convert to np.array so that it can be reshaped to reflect the dimensions
    dtype = str if definition.type == "string" else NUMTYPES_CAST[definition.type]
    npdata = np.array(data, dtype=dtype) if not data else np.array(data)
    return npdata.reshape(dimensions)


##############################################################################
# Helper generators to consume the input bytes
##############################################################################


def _get_endianness(inbytes: IO[bytes]) -> str:
    """Tries to determine endianness from file-comments.
    If nothing found, uses machine endianness."""
    endianness = sys.byteorder
    while True:
        line = inbytes.readline().decode(ENCODING)
        if not line:
            break  # break at beginning of binary part
        if line.strip() == "!# big-endian":
            endianness = "big"
            break
        if line.strip() == "!# little-endian":
            endianness = "little"
            break
    inbytes.seek(0)  # return back to beginning of file
    return endianness


def _gen_real_lines(inbytes: IO[bytes]) -> Generator[str, None, None]:
    """No comments and stripped lines."""
    while True:
        line = inbytes.readline().decode(ENCODING)
        if not line:
            return
        if line != "\n" and not line.strip().startswith("!"):
            yield line.strip()


def _gen_words(inbytes: IO[bytes]) -> Generator[str, None, None]:
    for line in _gen_real_lines(inbytes):
        yield from line.split()
    return


def _get_def_as_dict(word_gen: Generator[str, None, None]) -> dict[str, str]:
    raw_str: list[str] = []
    for word in word_gen:
        if word.strip() == "&end":
            recomposed: str = " ".join(raw_str)
            parts = [assign for assign in recomposed.split(",") if assign]
            return {
                key.strip(): value.strip()
                for (key, value) in [assign.split("=") for assign in parts]
            }
        raw_str.append(word.strip())
    raise ValueError("EOF found while looking for &end tag.")
