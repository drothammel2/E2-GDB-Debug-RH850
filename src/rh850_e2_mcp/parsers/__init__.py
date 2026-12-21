"""Parsers for launch configs, FSP configuration.xml, ELF/MAP binaries, and SVD/SFRX registers."""

from .elf_map_parser import (
    ElfReport,
    MapReport,
    inspect_elf_binary,
    lookup_address_in_elf,
    parse_ccrh_map_file,
)
from .fsp_parser import FspProjectSummary, parse_fsp_configuration_xml
from .launch_parser import (
    parse_e2studio_launch_xml,
    parse_raw_server_options,
    parse_vscode_launch_json,
)
from .register_db import BitFieldDef, PeripheralDef, RegisterDatabase, RegisterDef

__all__ = [
    "BitFieldDef",
    "ElfReport",
    "FspProjectSummary",
    "MapReport",
    "PeripheralDef",
    "RegisterDatabase",
    "RegisterDef",
    "inspect_elf_binary",
    "lookup_address_in_elf",
    "parse_ccrh_map_file",
    "parse_e2studio_launch_xml",
    "parse_fsp_configuration_xml",
    "parse_raw_server_options",
    "parse_vscode_launch_json",
]
