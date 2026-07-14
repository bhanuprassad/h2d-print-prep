#!/usr/bin/env python3
"""Prepare STL or model/project 3MF files for a Bambu Lab H2D.

The program is a safety-oriented wrapper around Bambu Studio's official CLI.
It resolves Bambu's inherited preset fragments into the full configurations
required by the CLI, applies an H2D machine/process/filament combination, and
verifies that sliced output contains real G-code with a matching checksum.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence


PROGRAM = "h2d_prepare"
H2D_MODEL = "Bambu Lab H2D"
SUPPORTED_NOZZLES = ("0.2", "0.4", "0.6", "0.8")
H2D_PRINTABLE_AREA = ["0x0", "350x0", "350x320", "0x320"]
H2D_EXTRUDER_AREAS = [
    "0x0,325x0,325x320,0x320",
    "25x0,350x0,350x320,25x320",
]
H2D_EXTRUDER_HEIGHTS = ["320", "325"]
H2D_PHYSICAL_EXTRUDERS = ["1", "0"]
H2D_MAX_NOZZLE_TEMP = 350.0
H2D_MAX_BED_TEMP = 120.0
H2D_MAX_CHAMBER_TEMP = 65.0

MAX_ZIP_ENTRIES = 100_000
MAX_ZIP_TOTAL = 8 * 1024**3
MAX_ZIP_ENTRY = 4 * 1024**3
MAX_XML_ENTRY = 512 * 1024**2
MAX_SETTINGS_ENTRY = 64 * 1024**2
MAX_SMALL_METADATA = 4 * 1024**2
MAX_GCODE_LINE = 4 * 1024**2

QUALITY_PROFILES: dict[str, dict[str, str]] = {
    "0.2": {
        "quality": "0.08mm Extra Fine @BBL H2D 0.2 nozzle",
        "extra-fine": "0.08mm Extra Fine @BBL H2D 0.2 nozzle",
        "standard": "0.10mm Standard @BBL H2D 0.2 nozzle",
        "balanced": "0.12mm Balanced Quality @BBL H2D 0.2 nozzle",
    },
    "0.4": {
        "extra-fine": "0.08mm Extra Fine @BBL H2D",
        "fine": "0.12mm Fine @BBL H2D",
        "quality": "0.16mm Balanced Quality @BBL H2D",
        "balanced": "0.16mm Balanced Quality @BBL H2D",
        "standard-0.16": "0.16mm Standard @BBL H2D",
        "strength": "0.20mm Balanced Strength @BBL H2D",
        "standard": "0.20mm Standard @BBL H2D",
        "draft": "0.24mm Standard @BBL H2D",
    },
    "0.6": {
        "quality": "0.18mm Balanced Quality @BBL H2D 0.6 nozzle",
        "balanced": "0.18mm Balanced Quality @BBL H2D 0.6 nozzle",
        "strength": "0.24mm Balanced Strength @BBL H2D 0.6 nozzle",
        "standard": "0.30mm Standard @BBL H2D 0.6 nozzle",
    },
    "0.8": {
        "quality": "0.24mm Balanced Quality @BBL H2D 0.8 nozzle",
        "balanced": "0.24mm Balanced Quality @BBL H2D 0.8 nozzle",
        "strength": "0.32mm Balanced Strength @BBL H2D 0.8 nozzle",
        "standard": "0.40mm Standard @BBL H2D 0.8 nozzle",
    },
}

# Aliases identify a material family. Runtime discovery chooses the compatible
# H2D preset, since Bambu profile filenames are not consistent across nozzles.
MATERIAL_ALIASES: dict[str, str] = {
    "pla": "Generic PLA",
    "pla-high-speed": "Generic PLA High Speed",
    "pla-silk": "Generic PLA Silk",
    "pla-cf": "Generic PLA-CF",
    "bambu-pla": "Bambu PLA Basic",
    "bambu-pla-basic": "Bambu PLA Basic",
    "bambu-pla-matte": "Bambu PLA Matte",
    "bambu-pla-silk": "Bambu PLA Silk",
    "petg": "Generic PETG",
    "petg-hf": "Generic PETG HF",
    "petg-cf": "Generic PETG-CF",
    "bambu-petg": "Bambu PETG Basic",
    "bambu-petg-basic": "Bambu PETG Basic",
    "bambu-petg-hf": "Bambu PETG HF",
    "abs": "Generic ABS",
    "bambu-abs": "Bambu ABS",
    "asa": "Generic ASA",
    "bambu-asa": "Bambu ASA",
    "pc": "Generic PC",
    "bambu-pc": "Bambu PC",
    "pctg": "Generic PCTG",
    "tpu": "Generic TPU",
    "tpu-ams": "Generic TPU for AMS",
    "bambu-tpu": "Bambu TPU 95A",
    "bambu-tpu-ams": "Bambu TPU for AMS",
    "pa": "Generic PA",
    "nylon": "Generic PA",
    "pa-cf": "Generic PA-CF",
    "pp": "Generic PP",
    "pp-cf": "Generic PP-CF",
    "ppa-cf": "Generic PPA-CF",
    "pps-cf": "Generic PPS-CF",
}

BED_ALIASES = {
    "textured": "Textured PEI Plate",
    "textured-pei": "Textured PEI Plate",
    "smooth": "High Temp Plate",
    "smooth-pei": "High Temp Plate",
    "high-temp": "High Temp Plate",
    "cool": "Cool Plate",
    "supertack": "Supertack Plate",
    "engineering": "Engineering Plate",
}

H2D_BEDS = {
    "Textured PEI Plate",
    "High Temp Plate",
    "Engineering Plate",
    "Supertack Plate",
}

BED_TEMP_KEYS = {
    "Textured PEI Plate": "textured_plate_temp",
    "High Temp Plate": "hot_plate_temp",
    "Engineering Plate": "eng_plate_temp",
    "Supertack Plate": "supertack_plate_temp",
}

# Geometry-dependent choices from a project 3MF are worth preserving while
# machine limits, temperatures, speeds, acceleration and layer height are not.
STRUCTURE_KEYS = (
    "wall_loops",
    "top_shell_layers",
    "top_shell_thickness",
    "bottom_shell_layers",
    "bottom_shell_thickness",
    "sparse_infill_density",
    "skeleton_infill_density",
    "skin_infill_density",
    "sparse_infill_pattern",
    "infill_direction",
    "infill_wall_overlap",
    "wall_generator",
    "wall_infill_order",
    "only_one_wall_top",
    "spiral_mode",
    "ironing_type",
    "ironing_flow",
    "ironing_spacing",
    "ironing_speed",
    "seam_position",
    "print_sequence",
    "brim_type",
    "brim_width",
    "brim_object_gap",
    "skirt_loops",
    "skirt_height",
    "skirt_distance",
    "raft_layers",
)

SUPPORT_KEYS = (
    "enable_support",
    "support_type",
    "support_style",
    "support_threshold_angle",
    "support_on_build_plate_only",
    "support_object_xy_distance",
    "support_top_z_distance",
    "support_bottom_z_distance",
    "support_interface_top_layers",
    "support_interface_bottom_layers",
    "support_interface_pattern",
    "support_interface_spacing",
)

PROFILE_METADATA_KEYS = {
    "compatible_printers",
    "compatible_printers_condition",
    "description",
    "from",
    "include",
    "inherits",
    "instantiation",
    "name",
    "setting_id",
    "type",
    "version",
}

# Bambu Studio consumes these process options but does not serialize them back
# into project_settings.config, so they cannot be independently re-verified.
NON_EXPORTED_PROCESS_KEYS = {"wall_infill_order", "only_one_wall_top"}


class PrepError(RuntimeError):
    """A user-facing preparation or validation failure."""


@dataclass(frozen=True)
class Profile:
    kind: str
    name: str
    path: Path
    data: dict[str, Any]


@dataclass
class InputInfo:
    kind: str
    filament_slots: int = 1
    project_settings: dict[str, Any] | None = None
    custom_gcode_entries: tuple[str, ...] = ()
    stl_triangles: int | None = None
    plate_instances: dict[int, int] | None = None
    has_object_extruder: bool = False


@dataclass
class OutputInfo:
    plates: int
    gcode_bytes: int
    printer: str
    nozzle: str
    process: str
    filaments: list[str]


class ProfileCatalog:
    """Indexes and recursively flattens Bambu's system preset fragments."""

    KINDS = ("machine", "process", "filament")

    def __init__(self, root: Path):
        self.root = root
        self._profiles: dict[str, dict[str, Profile]] = {
            kind: {} for kind in self.KINDS
        }
        self._resolved: dict[tuple[str, str], dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.root.is_dir():
            raise PrepError(f"Bambu profile directory not found: {self.root}")
        for kind in self.KINDS:
            folder = self.root / kind
            if not folder.is_dir():
                raise PrepError(f"Missing Bambu profile folder: {folder}")
            for path in sorted(folder.rglob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(data, dict):
                    continue
                name = data.get("name")
                if not isinstance(name, str) or not name:
                    continue
                profile = Profile(kind, name, path, data)
                old = self._profiles[kind].get(name)
                if old is None:
                    self._profiles[kind][name] = profile
                elif old.data != data:
                    raise PrepError(
                        f"Duplicate {kind} profile name with different contents: {name}"
                    )

        for kind in self.KINDS:
            if not self._profiles[kind]:
                raise PrepError(f"No {kind} presets found under {self.root}")

    def names(self, kind: str) -> list[str]:
        return sorted(self._profiles[kind])

    def profile(self, kind: str, name: str) -> Profile:
        try:
            return self._profiles[kind][name]
        except KeyError as exc:
            raise PrepError(f"Official {kind} profile not found: {name}") from exc

    def resolve(self, kind: str, name: str) -> dict[str, Any]:
        return dict(self._resolve(kind, name, ()))

    def _resolve(
        self, kind: str, name: str, stack: tuple[str, ...]
    ) -> dict[str, Any]:
        cache_key = (kind, name)
        if cache_key in self._resolved:
            return self._resolved[cache_key]
        if name in stack:
            chain = " -> ".join((*stack, name))
            raise PrepError(f"Profile inheritance cycle: {chain}")

        profile = self.profile(kind, name)
        data = profile.data
        merged: dict[str, Any] = {}
        parent = data.get("inherits")
        if isinstance(parent, str) and parent:
            if parent not in self._profiles[kind]:
                raise PrepError(
                    f"Cannot flatten {name}: missing inherited preset {parent}"
                )
            merged.update(self._resolve(kind, parent, (*stack, name)))

        includes = data.get("include", [])
        if isinstance(includes, str):
            includes = [includes]
        if not isinstance(includes, list):
            raise PrepError(f"Invalid include list in preset: {name}")
        for include in includes:
            if not isinstance(include, str) or include not in self._profiles[kind]:
                raise PrepError(f"Cannot flatten {name}: missing include {include!r}")
            merged.update(self._resolve(kind, include, (*stack, name)))

        merged.update(data)
        self._resolved[cache_key] = merged
        return merged

    def compatible(self, kind: str, machine: str) -> list[Profile]:
        found: list[Profile] = []
        for name in self.names(kind):
            profile = self.profile(kind, name)
            if profile.data.get("instantiation") != "true":
                continue
            data = self.resolve(kind, name)
            compatible = data.get("compatible_printers", [])
            if machine in compatible:
                found.append(profile)
        return found


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def inspect_stl(path: Path) -> InputInfo:
    size = path.stat().st_size
    if size < 15:
        raise PrepError("STL is empty or too small to contain a model")
    triangles: int | None = None
    if size >= 84:
        with path.open("rb") as stream:
            stream.seek(80)
            raw = stream.read(4)
        if len(raw) == 4:
            candidate = struct.unpack("<I", raw)[0]
            if 84 + candidate * 50 == size:
                triangles = candidate
                if triangles == 0:
                    raise PrepError("Binary STL contains no triangles")
    if triangles is None:
        with path.open("rb") as stream:
            prefix = stream.read(64 * 1024).lower()
        if b"solid" not in prefix or b"facet" not in prefix:
            raise PrepError("File does not look like a valid binary or ASCII STL")
    return InputInfo(kind="stl", stl_triangles=triangles)


def _local_name(tag: Any) -> str:
    # ElementTree represents preserved comments with a function-valued tag.
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _attribute(element: ET.Element, name: str) -> str | None:
    for key, value in element.attrib.items():
        if _local_name(key) == name:
            return value
    return None


class _NoDoctypeReader:
    """Streaming XML reader which enforces the 3MF prohibition on DTDs."""

    def __init__(self, stream: Any):
        self.stream = stream
        self.tail = b""

    def read(self, size: int = -1) -> bytes:
        data = self.stream.read(size)
        probe = self.tail + data
        if re.search(br"<!DOCTYPE", probe, re.IGNORECASE):
            raise PrepError("3MF XML must not contain a DTD")
        self.tail = probe[-16:]
        return data


def _safe_zip_members(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    """Reject archive constructs which are unsafe or ambiguous to downstream parsers."""

    members = zf.infolist()
    if len(members) > MAX_ZIP_ENTRIES:
        raise PrepError("3MF contains an unreasonable number of ZIP entries")
    total = 0
    seen: set[str] = set()
    for member in members:
        name = member.filename
        if not name or "\x00" in name or "\\" in name:
            raise PrepError(f"Unsafe path inside 3MF: {name!r}")
        if name.startswith(("/", "//")) or re.match(r"^[A-Za-z]:", name):
            raise PrepError(f"Unsafe path inside 3MF: {name}")
        parts = name.split("/")
        if any(part in {"", ".", ".."} for part in parts[:-1]) or parts[-1] in {
            ".",
            "..",
        }:
            raise PrepError(f"Unsafe path inside 3MF: {name}")
        if name in seen:
            raise PrepError(f"Duplicate path inside 3MF: {name}")
        seen.add(name)
        if member.flag_bits & 0x1:
            raise PrepError(f"Encrypted ZIP entry is not allowed in 3MF: {name}")
        if member.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
            raise PrepError(f"Unsupported ZIP compression method in 3MF: {name}")

        mode = (member.external_attr >> 16) & 0xFFFF
        kind = stat.S_IFMT(mode)
        if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise PrepError(f"Special or linked ZIP entry is not allowed: {name}")
        if kind == stat.S_IFDIR and not member.is_dir():
            raise PrepError(f"Malformed directory entry inside 3MF: {name}")
        if member.is_dir() and (kind == stat.S_IFREG or member.file_size != 0):
            raise PrepError(f"Malformed directory entry inside 3MF: {name}")

        if member.file_size > MAX_ZIP_ENTRY:
            raise PrepError(f"3MF entry exceeds the 4 GiB safety limit: {name}")
        if member.file_size and member.compress_size == 0:
            raise PrepError(f"Invalid compressed size for 3MF entry: {name}")
        if (
            member.file_size > 100 * 1024**2
            and member.file_size / max(member.compress_size, 1) > 1000
        ):
            raise PrepError(f"Suspicious compression ratio inside 3MF: {name}")
        total += member.file_size
    if total > MAX_ZIP_TOTAL:
        raise PrepError("3MF expands beyond the 8 GiB safety limit")
    return members


def _plate_instances_from_root(root: ET.Element) -> dict[int, int]:
    plates: dict[int, int] = {}
    sequential = 0
    for plate in root:
        if _local_name(plate.tag) != "plate":
            continue
        sequential += 1
        plate_id = sequential
        for child in plate:
            if (
                _local_name(child.tag) == "metadata"
                and child.get("key") == "plater_id"
            ):
                try:
                    plate_id = int(child.get("value", ""))
                except ValueError as exc:
                    raise PrepError("Invalid plate ID in model_settings.config") from exc
                break
        if plate_id < 1 or plate_id in plates:
            raise PrepError("Duplicate or invalid plate ID in model_settings.config")
        plates[plate_id] = sum(
            1 for child in plate if _local_name(child.tag) == "model_instance"
        )
    return plates


def _model_settings_summary(
    zf: zipfile.ZipFile, names: set[str]
) -> tuple[int, dict[int, int], bool]:
    settings_name = "Metadata/model_settings.config"
    if settings_name not in names:
        return 1, {}, False
    if zf.getinfo(settings_name).file_size > MAX_SETTINGS_ENTRY:
        raise PrepError("model_settings.config is too large to inspect safely")
    maximum = 1
    root = _model_settings_tree(zf.read(settings_name), "model_settings.config")
    parents = {child: parent for parent in root.iter() for child in parent}
    has_object_extruder = False
    for element in root.iter():
        if (
            _local_name(element.tag) != "metadata"
            or element.get("key") != "extruder"
            or not _is_object_setting(element, parents)
        ):
            continue
        has_object_extruder = True
        raw = element.get("value", "")
        try:
            value = int(raw)
        except ValueError as exc:
            raise PrepError(f"Invalid object extruder assignment in 3MF: {raw!r}") from exc
        if value < 1 or value > 64:
            raise PrepError(f"Invalid object extruder assignment in 3MF: {value}")
        maximum = max(maximum, value)

    return maximum, _plate_instances_from_root(root), has_object_extruder


_MATERIAL_GROUP_CHILDREN = {
    "basematerials": "base",
    "colorgroup": "color",
    "compositematerials": "composite",
    "multiproperties": "multi",
}


def _standard_material_slots(zf: zipfile.ZipFile, names: set[str]) -> int:
    """Return the highest logical slot implied by standard 3MF material groups."""

    maximum = 1
    model_names = sorted(
        name
        for name in names
        if name.casefold().startswith("3d/") and name.casefold().endswith(".model")
    )
    for model_name in model_names:
        group_counts: dict[str, int] = {}
        group_kinds: dict[str, str] = {}
        group_colors: dict[str, list[str | None]] = {}
        used: dict[str, set[int]] = {}
        group_stack: list[tuple[str, str, int, list[str | None]]] = []
        object_stack: list[tuple[str | None, int | None]] = []

        def material_index(raw: str) -> int:
            try:
                value = int(raw)
            except ValueError as exc:
                raise PrepError(
                    f"Invalid material index in {model_name}: {raw!r}"
                ) from exc
            if value < 0:
                raise PrepError(
                    f"Negative material/property index in {model_name}"
                )
            return value

        try:
            with zf.open(model_name) as stream:
                reader = _NoDoctypeReader(stream)
                for event, element in ET.iterparse(reader, events=("start", "end")):
                    tag = _local_name(element.tag).casefold()
                    if event == "start":
                        if tag == "object":
                            object_pid = _attribute(element, "pid")
                            raw_index = _attribute(element, "pindex")
                            object_stack.append(
                                (
                                    object_pid,
                                    material_index(raw_index)
                                    if raw_index is not None
                                    else None,
                                )
                            )
                        if tag in _MATERIAL_GROUP_CHILDREN:
                            group_id = _attribute(element, "id")
                            if group_id:
                                group_stack.append((tag, group_id, 0, []))
                        elif group_stack and tag == _MATERIAL_GROUP_CHILDREN[group_stack[-1][0]]:
                            group_tag, group_id, count, colors = group_stack[-1]
                            if group_tag == "colorgroup":
                                colors.append(_attribute(element, "color"))
                            group_stack[-1] = (
                                group_tag,
                                group_id,
                                count + 1,
                                colors,
                            )

                        pid = _attribute(element, "pid")
                        if tag == "triangle" and pid is None and object_stack:
                            pid = object_stack[-1][0]
                        if pid:
                            indexes: list[int] = []
                            for key in ("pindex", "p1", "p2", "p3"):
                                raw = _attribute(element, key)
                                if raw is None:
                                    continue
                                indexes.append(material_index(raw))
                            if not indexes and tag == "triangle" and object_stack:
                                object_index = object_stack[-1][1]
                                if object_index is not None:
                                    indexes.append(object_index)
                            used.setdefault(pid, set()).update(indexes or (0,))
                    else:
                        if tag in _MATERIAL_GROUP_CHILDREN and group_stack:
                            group_tag, group_id, count, colors = group_stack.pop()
                            group_counts[group_id] = count
                            group_kinds[group_id] = group_tag
                            if group_tag == "colorgroup":
                                group_colors[group_id] = colors
                        if tag == "object" and object_stack:
                            object_stack.pop()
                        element.clear()
        except ET.ParseError as exc:
            raise PrepError(f"Invalid model XML in 3MF: {model_name}") from exc

        used_colors: set[str] = set()
        for pid, indexes in used.items():
            count = group_counts.get(pid)
            # Texture2D groups also use pid/p1/p2/p3, but those numbers are UV
            # coordinate indexes, not filament slots. Only groups explicitly
            # recognized above participate in logical material discovery.
            if count is None:
                continue
            slots = max(indexes) + 1
            if count == 0 or slots > count:
                raise PrepError(f"Material index exceeds its resource group in {model_name}")
            if group_kinds.get(pid) == "colorgroup":
                colors = group_colors.get(pid, [])
                for index in indexes:
                    color = colors[index] if index < len(colors) else None
                    if not color:
                        raise PrepError(
                            f"Color group contains an invalid color in {model_name}"
                        )
                    used_colors.add(color.casefold())
            else:
                maximum = max(maximum, slots)
        maximum = max(maximum, len(used_colors))
    return maximum


def inspect_3mf(path: Path) -> InputInfo:
    if not zipfile.is_zipfile(path):
        raise PrepError("3MF is not a valid ZIP/OPC package")
    try:
        with zipfile.ZipFile(path) as zf:
            members = _safe_zip_members(zf)
            bad = zf.testzip()
            if bad:
                raise PrepError(f"3MF checksum failure in entry: {bad}")
            names = {member.filename for member in members}
            gcode = tuple(
                sorted(name for name in names if name.lower().endswith(".gcode"))
            )
            if gcode:
                raise PrepError(
                    "Input is already a sliced G-code 3MF. Re-slice the original "
                    "model/project 3MF instead."
                )
            required = {"[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model"}
            missing = sorted(required - names)
            if missing:
                raise PrepError(f"3MF is missing required OPC entry: {missing[0]}")

            settings: dict[str, Any] | None = None
            if "Metadata/project_settings.config" in names:
                if (
                    zf.getinfo("Metadata/project_settings.config").file_size
                    > MAX_SETTINGS_ENTRY
                ):
                    raise PrepError("project_settings.config is too large to inspect safely")
                try:
                    settings = json.loads(
                        zf.read("Metadata/project_settings.config").decode("utf-8")
                    )
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise PrepError("Invalid project_settings.config in 3MF") from exc
                if not isinstance(settings, dict):
                    raise PrepError("project_settings.config must contain a JSON object")

            custom = tuple(
                sorted(name for name in names if "custom_gcode" in name.lower())
            )

            object_slots, plate_instances, has_object_extruder = (
                _model_settings_summary(zf, names)
            )
            slots = max(object_slots, _standard_material_slots(zf, names))
    except PrepError:
        raise
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError) as exc:
        raise PrepError(f"Invalid 3MF archive: {exc}") from exc

    if settings is not None and "filament_settings_id" in settings:
        ids = settings["filament_settings_id"]
        if not isinstance(ids, list):
            raise PrepError("filament_settings_id in 3MF must be a JSON list")
        if ids:
            if slots > len(ids):
                raise PrepError(
                    "3MF object/material assignments exceed its declared filament slots"
                )
            slots = max(slots, len(ids))
    if slots > 64:
        raise PrepError(f"3MF declares an unreasonable number of filament slots: {slots}")
    return InputInfo(
        kind="3mf",
        filament_slots=slots,
        project_settings=settings,
        custom_gcode_entries=custom,
        plate_instances=plate_instances,
        has_object_extruder=has_object_extruder,
    )


def inspect_input(path: Path) -> InputInfo:
    if not path.is_file():
        raise PrepError(f"Input file not found: {path}")
    suffix = path.suffix.casefold()
    if suffix == ".stl":
        return inspect_stl(path)
    if suffix == ".3mf":
        return inspect_3mf(path)
    raise PrepError("Input must be an STL or 3MF file")


def machine_name(nozzle: str) -> str:
    return f"Bambu Lab H2D {nozzle} nozzle"


def resolve_process(
    catalog: ProfileCatalog, token: str, nozzle: str
) -> Profile:
    machine = machine_name(nozzle)
    wanted = QUALITY_PROFILES[nozzle].get(token.casefold(), token)
    compatible = catalog.compatible("process", machine)
    exact = [p for p in compatible if p.name.casefold() == wanted.casefold()]
    if len(exact) == 1:
        return exact[0]
    partial = [p for p in compatible if wanted.casefold() in p.name.casefold()]
    if len(partial) == 1:
        return partial[0]
    if partial:
        choices = "\n  ".join(p.name for p in partial[:12])
        raise PrepError(f"Ambiguous process profile {token!r}. Matches:\n  {choices}")
    raise PrepError(
        f"Process {token!r} is not an official profile compatible with {machine}"
    )


def _material_base(name: str) -> str:
    return re.sub(r"\s+@BBL H2D(?:\s+[0-9.]+\s+nozzle)?$", "", name).strip()


def resolve_material(
    catalog: ProfileCatalog, token: str, nozzle: str
) -> Profile:
    machine = machine_name(nozzle)
    compatible = catalog.compatible("filament", machine)
    raw = token.strip()
    wanted = MATERIAL_ALIASES.get(raw.casefold(), raw)

    exact = [p for p in compatible if p.name.casefold() == wanted.casefold()]
    if len(exact) == 1:
        return exact[0]

    base_exact = [
        p for p in compatible if _material_base(p.name).casefold() == wanted.casefold()
    ]
    if len(base_exact) == 1:
        return base_exact[0]
    if len(base_exact) > 1:
        # Prefer the unsuffixed H2D profile if several nozzle variants overlap.
        unsuffixed = [p for p in base_exact if p.name.endswith("@BBL H2D")]
        if len(unsuffixed) == 1:
            return unsuffixed[0]

    partial = [
        p
        for p in compatible
        if wanted.casefold() in p.name.casefold()
        or wanted.casefold() in _material_base(p.name).casefold()
    ]
    if len(partial) == 1:
        return partial[0]
    if partial:
        choices = "\n  ".join(p.name for p in partial[:15])
        raise PrepError(f"Ambiguous material {token!r}. Matches:\n  {choices}")
    raise PrepError(
        f"Material {token!r} is not an official profile compatible with {machine}"
    )


def validate_flat_profiles(
    machine: dict[str, Any],
    process: dict[str, Any],
    filaments: Sequence[dict[str, Any]],
    nozzle: str,
) -> None:
    expected = machine_name(nozzle)
    if machine.get("printer_model") != H2D_MODEL:
        raise PrepError("Flattened machine profile is not for Bambu Lab H2D")
    if machine.get("name") != expected:
        raise PrepError(f"Unexpected flattened machine preset: {machine.get('name')}")
    try:
        height = float(machine["printable_height"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PrepError("Flattened H2D profile has no valid printable height") from exc
    if abs(height - 325.0) > 1e-6:
        raise PrepError(f"Unsafe H2D profile: printable height is {height:g} mm")
    start_gcode = machine.get("machine_start_gcode", "")
    if not isinstance(start_gcode, str) or "machine: H2D" not in start_gcode:
        raise PrepError("Unsafe/incomplete H2D profile: H2D startup G-code is missing")
    end_gcode = machine.get("machine_end_gcode", "")
    if not isinstance(end_gcode, str) or "H2D end" not in end_gcode:
        raise PrepError("Unsafe/incomplete H2D profile: H2D ending G-code is missing")
    diameters = machine.get("nozzle_diameter")
    if not isinstance(diameters, list) or [str(v) for v in diameters] != [
        nozzle,
        nozzle,
    ]:
        raise PrepError("H2D machine profile nozzle diameters do not match selection")
    if machine.get("physical_extruder_map") != H2D_PHYSICAL_EXTRUDERS:
        raise PrepError("H2D machine profile has an unexpected physical extruder map")
    if machine.get("printable_area") != H2D_PRINTABLE_AREA:
        raise PrepError("H2D machine profile has an unexpected printable area")
    if machine.get("extruder_printable_area") != H2D_EXTRUDER_AREAS:
        raise PrepError("H2D machine profile has unexpected per-extruder areas")
    if machine.get("extruder_printable_height") != H2D_EXTRUDER_HEIGHTS:
        raise PrepError("H2D machine profile has unexpected per-extruder heights")
    if machine.get("extruder_type") != ["Direct Drive", "Direct Drive"]:
        raise PrepError("H2D machine profile has unexpected extruder types")
    logical_map = ["1"] * len(filaments)
    for key in ("filament_map", "filament_map_2", "filament_nozzle_map"):
        if key in machine and machine.get(key) != logical_map:
            raise PrepError(f"H2D machine profile has an unsafe logical map: {key}")
    if expected not in process.get("compatible_printers", []):
        raise PrepError("Selected process is incompatible with the H2D/nozzle")
    try:
        layer_height = float(process["layer_height"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PrepError("Flattened process profile has no valid layer height") from exc
    if layer_height <= 0:
        raise PrepError("Flattened process profile has a non-positive layer height")
    for filament in filaments:
        if expected not in filament.get("compatible_printers", []):
            raise PrepError(
                f"Filament is incompatible with {expected}: {filament.get('name')}"
            )
        if not filament.get("filament_type"):
            raise PrepError(
                f"Incomplete flattened filament profile: {filament.get('name')}"
            )
        for key in (
            "filament_density",
            "filament_diameter",
            "filament_flow_ratio",
            "filament_max_volumetric_speed",
            "nozzle_temperature",
            "nozzle_temperature_initial_layer",
        ):
            raw_values = filament.get(key)
            values = raw_values if isinstance(raw_values, list) else [raw_values]
            try:
                valid = bool(values) and all(float(value) > 0 for value in values)
            except (TypeError, ValueError):
                valid = False
            if not valid:
                raise PrepError(
                    f"Filament {filament.get('name')!r} has invalid {key} values"
                )


def validate_filament_bed(
    filaments: Sequence[dict[str, Any]], bed: str
) -> None:
    bed_key = BED_TEMP_KEYS[bed]
    for filament in filaments:
        for key in (bed_key, f"{bed_key}_initial_layer"):
            values = filament.get(key)
            if not isinstance(values, list) or not values:
                raise PrepError(
                    f"Filament {filament.get('name')!r} has no temperature for {bed}"
                )
            try:
                temperatures = [float(value) for value in values]
            except (TypeError, ValueError) as exc:
                raise PrepError(
                    f"Filament {filament.get('name')!r} has an invalid {bed} temperature"
                ) from exc
            if any(value <= 0 for value in temperatures):
                raise PrepError(
                    f"Filament {filament.get('name')!r} is not printable on {bed}"
                )


def find_profile_root(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get("BAMBU_STUDIO_PROFILE_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    return Path.home() / ".config" / "BambuStudio" / "system" / "BBL"


def find_studio(explicit: str | None) -> list[str]:
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not path.is_file():
            raise PrepError(f"Bambu Studio executable not found: {path}")
        return [str(path)]
    env = os.environ.get("BAMBU_STUDIO_BIN")
    if env:
        path = Path(env).expanduser().resolve()
        if not path.is_file():
            raise PrepError(f"BAMBU_STUDIO_BIN does not exist: {path}")
        return [str(path)]
    command = shutil.which("bambu-studio")
    if command:
        return [command]
    appimages = [
        path
        for path in (Path.home() / "Downloads").glob("BambuStudio*.AppImage")
        if "PR-" not in path.name and path.is_file()
    ]
    if appimages:
        newest = max(appimages, key=lambda p: p.stat().st_mtime)
        return [str(newest)]
    raise PrepError(
        "Bambu Studio was not found. Use --bambu-studio PATH or set "
        "BAMBU_STUDIO_BIN."
    )


def cli_setting(key: str, value: Any) -> list[str]:
    if isinstance(value, (dict, list)) or value is None:
        return []
    if isinstance(value, bool):
        rendered = "1" if value else "0"
    else:
        rendered = str(value)
    return [f"--{key.replace('_', '-')}={rendered}"]


def preserved_setting_args(
    settings: dict[str, Any] | None, keys: Iterable[str]
) -> list[str]:
    if not settings:
        return []
    result: list[str] = []
    for key in keys:
        if key in settings:
            result.extend(cli_setting(key, settings[key]))
    return result


def preserved_structure_args(settings: dict[str, Any] | None) -> list[str]:
    return preserved_setting_args(settings, STRUCTURE_KEYS)


def preserved_support_args(settings: dict[str, Any] | None) -> list[str]:
    return preserved_setting_args(settings, SUPPORT_KEYS)


def object_override_keys_to_clear(
    preserve_structure: bool,
    supports: str,
    *,
    wall_loops: int | None = None,
    infill: float | None = None,
    top_layers: int | None = None,
    bottom_layers: int | None = None,
) -> set[str]:
    """Identify object/part settings which would otherwise beat CLI overrides."""

    keys: set[str] = set()
    if not preserve_structure:
        keys.update(STRUCTURE_KEYS)
    if wall_loops is not None:
        keys.add("wall_loops")
    if infill is not None:
        keys.update(
            {
                "sparse_infill_density",
                "skeleton_infill_density",
                "skin_infill_density",
            }
        )
    if top_layers is not None:
        keys.update({"top_shell_layers", "top_shell_thickness"})
    if bottom_layers is not None:
        keys.update({"bottom_shell_layers", "bottom_shell_thickness"})
    if supports != "preserve":
        keys.update(SUPPORT_KEYS)
    return keys


def enforced_process_object_keys(
    process: dict[str, Any], preserve_structure: bool, supports: str
) -> set[str]:
    """Settings the official process must control even if a 3MF embeds overrides."""

    keys = set(process) - PROFILE_METADATA_KEYS
    if preserve_structure:
        keys.difference_update(STRUCTURE_KEYS)
    if supports == "preserve":
        keys.difference_update(SUPPORT_KEYS)
    return keys


def _model_settings_tree(data: bytes, label: str) -> ET.Element:
    if len(data) > MAX_XML_ENTRY:
        raise PrepError(f"{label} is too large to inspect safely")
    if re.search(br"<!DOCTYPE", data, re.IGNORECASE):
        raise PrepError(f"{label} must not contain a DTD")
    try:
        parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
        return ET.fromstring(data, parser=parser)
    except ET.ParseError as exc:
        raise PrepError(f"Invalid {label} XML") from exc


def _is_object_setting(
    element: ET.Element, parents: dict[ET.Element, ET.Element]
) -> bool:
    """Return whether metadata belongs to a printable object/part/volume."""

    ancestor = parents.get(element)
    while ancestor is not None:
        tag = _local_name(ancestor.tag)
        if tag in {"object", "part", "volume"}:
            return True
        if tag in {"plate", "assemble"}:
            return False
        ancestor = parents.get(ancestor)
    return False


def sanitize_model_settings_xml(data: bytes, keys: set[str]) -> tuple[bytes, int]:
    """Remove selected overrides only when they live under an object or part."""

    if not keys:
        return data, 0
    root = _model_settings_tree(data, "model_settings.config")
    parents = {child: parent for parent in root.iter() for child in parent}
    removed = 0
    for metadata in list(root.iter()):
        if _local_name(metadata.tag) != "metadata":
            continue
        if metadata.get("key") not in keys:
            continue
        parent = parents.get(metadata)
        if _is_object_setting(metadata, parents) and parent is not None:
            parent.remove(metadata)
            removed += 1
    if not removed:
        return data, 0
    rendered = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return rendered, removed


def sanitize_3mf_overrides(source: Path, destination: Path, keys: set[str]) -> int:
    """Create a temporary 3MF copy with conflicting object overrides removed."""

    if not keys:
        shutil.copyfile(source, destination)
        return 0
    settings_name = "Metadata/model_settings.config"
    with zipfile.ZipFile(source) as incoming:
        members = _safe_zip_members(incoming)
        names = {member.filename for member in members}
        if settings_name not in names:
            shutil.copyfile(source, destination)
            return 0
        if incoming.getinfo(settings_name).file_size > MAX_SETTINGS_ENTRY:
            raise PrepError("model_settings.config is too large to sanitize safely")
        updated, removed = sanitize_model_settings_xml(
            incoming.read(settings_name), keys
        )
        if not removed:
            shutil.copyfile(source, destination)
            return 0
        with zipfile.ZipFile(destination, "w", allowZip64=True) as outgoing:
            for member in members:
                info = copy.copy(member)
                if member.is_dir():
                    outgoing.writestr(info, b"")
                    continue
                with outgoing.open(info, "w", force_zip64=True) as target:
                    if member.filename == settings_name:
                        target.write(updated)
                    else:
                        with incoming.open(member) as origin:
                            shutil.copyfileobj(origin, target, length=1024 * 1024)
    return removed


def model_settings_override_keys(data: bytes) -> set[str]:
    root = _model_settings_tree(data, "model_settings.config")
    parents = {child: parent for parent in root.iter() for child in parent}
    return {
        element.get("key", "")
        for element in root.iter()
        if _local_name(element.tag) == "metadata"
        and element.get("key")
        and _is_object_setting(element, parents)
    }


def output_path_for(
    input_path: Path,
    explicit: str | None,
    output_dir: str | None,
    nozzle: str,
    process: Profile,
    sliced: bool,
) -> Path:
    if explicit:
        result = Path(explicit).expanduser()
    else:
        folder = Path(output_dir).expanduser() if output_dir else input_path.parent
        quality = re.sub(r"[^a-z0-9]+", "-", process.name.casefold()).strip("-")
        suffix = ".gcode.3mf" if sliced else ".3mf"
        result = folder / f"{input_path.stem}_H2D_{nozzle}_{quality}{suffix}"
    if result.suffix.casefold() != ".3mf":
        result = result.with_name(result.name + ".3mf")
    return result.resolve()


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def expected_md5(zf: zipfile.ZipFile, gcode_name: str) -> tuple[str, str]:
    candidates = (f"{gcode_name}.md5", f"{gcode_name.rsplit('.', 1)[0]}.md5")
    names = set(zf.namelist())
    for candidate in candidates:
        if candidate in names:
            if zf.getinfo(candidate).file_size > 4096:
                raise PrepError(f"MD5 entry is unreasonably large: {candidate}")
            text = zf.read(candidate).decode("ascii", errors="replace")
            match = re.search(r"\b[0-9a-fA-F]{32}\b", text)
            if not match:
                raise PrepError(f"Invalid MD5 entry in output: {candidate}")
            return candidate, match.group(0).casefold()
    raise PrepError(f"Missing MD5 checksum for embedded G-code: {gcode_name}")


def _string_values(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]


def verify_profile_values(
    actual: dict[str, Any],
    expected: dict[str, Any],
    keys: Iterable[str],
    label: str,
) -> None:
    def equivalent(got: str, wanted: str) -> bool:
        if got == wanted:
            return True
        try:
            got_number = float(got)
            wanted_number = float(wanted)
        except ValueError:
            return False
        return abs(got_number - wanted_number) <= 1e-9

    for key in keys:
        if key not in expected:
            continue
        got = _string_values(actual.get(key))
        wanted = _string_values(expected[key])
        if len(got) != len(wanted) or any(
            not equivalent(got_value, wanted_value)
            for got_value, wanted_value in zip(got, wanted)
        ):
            raise PrepError(f"Output {label} setting does not match profile: {key}")


def verify_filament_values(
    actual: dict[str, Any], expected: Sequence[dict[str, Any]], bed: str
) -> None:
    bed_key = BED_TEMP_KEYS[bed]
    keys = (
        "filament_type",
        "filament_density",
        "filament_flow_ratio",
        "filament_max_volumetric_speed",
        "nozzle_temperature",
        "nozzle_temperature_initial_layer",
        bed_key,
        f"{bed_key}_initial_layer",
    )
    for key in keys:
        wanted: list[str] = []
        for filament in expected:
            if key not in filament:
                raise PrepError(f"Flattened filament profile is missing {key}")
            wanted.extend(_string_values(filament[key]))
        got = _string_values(actual.get(key))
        if len(got) != len(wanted):
            raise PrepError(f"Output filament setting has wrong length: {key}")
        for got_value, wanted_value in zip(got, wanted):
            # Studio safely repairs a few optional high-flow values represented
            # as nil in profile fragments; all explicit values must match.
            if wanted_value.casefold() in {"nil", "nan"}:
                continue
            if got_value != wanted_value:
                raise PrepError(
                    f"Output filament setting does not match profile: {key}"
                )


def _read_archive_xml(
    zf: zipfile.ZipFile, name: str, *, limit: int = MAX_XML_ENTRY
) -> ET.Element:
    info = zf.getinfo(name)
    if info.file_size > limit:
        raise PrepError(f"Output XML entry is too large to inspect: {name}")
    return _model_settings_tree(zf.read(name), name)


def _validate_opc_model(zf: zipfile.ZipFile, names: set[str]) -> None:
    required = {
        "[Content_Types].xml",
        "_rels/.rels",
        "3D/3dmodel.model",
        "Metadata/project_settings.config",
        "Metadata/model_settings.config",
        "Metadata/slice_info.config",
    }
    missing = sorted(required - names)
    if missing:
        raise PrepError(f"Output is missing required 3MF entry: {missing[0]}")

    types = _read_archive_xml(zf, "[Content_Types].xml", limit=4 * 1024**2)
    if _local_name(types.tag) != "Types":
        raise PrepError("Output has an invalid OPC content-types document")
    declarations = {
        (element.get("Extension", "").casefold(), element.get("ContentType", ""))
        for element in types
        if _local_name(element.tag) == "Default"
    }
    if not any(ext == "rels" for ext, _ in declarations) or not any(
        ext == "model" and "3dmanufacturing" in content.casefold()
        for ext, content in declarations
    ):
        raise PrepError("Output OPC types do not declare relationships and 3MF models")

    relationships = _read_archive_xml(zf, "_rels/.rels", limit=4 * 1024**2)
    if _local_name(relationships.tag) != "Relationships":
        raise PrepError("Output has an invalid root relationships document")
    if not any(
        element.get("Target", "").lstrip("/") == "3D/3dmodel.model"
        and element.get("Type", "").casefold().endswith("/3dmodel")
        for element in relationships
        if _local_name(element.tag) == "Relationship"
    ):
        raise PrepError("Output does not relate its package to 3D/3dmodel.model")

    object_ids: set[str] = set()
    build_ids: list[str] = []
    root_tag = ""
    unit = ""
    try:
        with zf.open("3D/3dmodel.model") as stream:
            reader = _NoDoctypeReader(stream)
            for event, element in ET.iterparse(reader, events=("start", "end")):
                if event == "start" and not root_tag:
                    root_tag = element.tag
                    unit = element.get("unit", "millimeter").casefold()
                if event == "end":
                    tag = _local_name(element.tag)
                    if tag == "object" and element.get("id"):
                        object_ids.add(element.get("id", ""))
                    elif tag == "item" and element.get("objectid"):
                        if element.get("printable", "1") != "0":
                            build_ids.append(element.get("objectid", ""))
                    element.clear()
    except ET.ParseError as exc:
        raise PrepError("Output 3D model XML is invalid") from exc
    if _local_name(root_tag) != "model" or "3dmanufacturing/core" not in root_tag:
        raise PrepError("Output 3D model does not use the 3MF core model schema")
    if unit not in {"micron", "millimeter", "centimeter", "inch", "foot", "meter"}:
        raise PrepError("Output 3D model declares an invalid unit")
    if not object_ids or not build_ids or any(item not in object_ids for item in build_ids):
        raise PrepError("Output 3D model has no valid printable build item")


def _plate_number(name: str, suffix: str) -> int | None:
    match = re.fullmatch(rf"Metadata/plate_(\d+)\.{re.escape(suffix)}", name)
    return int(match.group(1)) if match else None


def _validate_plate_metadata(
    zf: zipfile.ZipFile,
    names: set[str],
    gcode_names: Sequence[str],
    nozzle: str,
    sliced: bool,
    expected_plate_instances: tuple[int, int] | None = None,
) -> None:
    gcode_ids = {
        value
        for name in gcode_names
        if (value := _plate_number(name, "gcode")) is not None
    }
    json_ids = {
        value
        for name in names
        if (value := _plate_number(name, "json")) is not None
    }
    md5_ids = {
        int(match.group(1))
        for name in names
        if (match := re.fullmatch(r"Metadata/plate_(\d+)\.gcode\.md5", name))
    }

    model_settings = _read_archive_xml(zf, "Metadata/model_settings.config")
    model_plate_instances = _plate_instances_from_root(model_settings)
    model_gcodes = {
        element.get("value", "")
        for element in model_settings.iter()
        if _local_name(element.tag) == "metadata"
        and element.get("key") == "gcode_file"
        and element.get("value")
    }

    slice_info = _read_archive_xml(zf, "Metadata/slice_info.config")
    slice_ids: set[int] = set()
    for plate in slice_info.iter():
        if _local_name(plate.tag) != "plate":
            continue
        metadata = {
            child.get("key", ""): child.get("value", "")
            for child in plate
            if _local_name(child.tag) == "metadata"
        }
        try:
            index = int(metadata.get("index", ""))
        except ValueError as exc:
            raise PrepError("Output slice metadata has an invalid plate index") from exc
        if metadata.get("nozzle_diameters") != f"{nozzle},{nozzle}":
            raise PrepError("Output slice metadata has the wrong H2D nozzles")
        slice_ids.add(index)

    if sliced:
        expected_paths = {f"Metadata/plate_{index}.gcode" for index in gcode_ids}
        if not gcode_ids or json_ids != gcode_ids or md5_ids != gcode_ids:
            raise PrepError("Output plate G-code, JSON and MD5 entry sets do not match")
        if model_gcodes != expected_paths or slice_ids != gcode_ids:
            raise PrepError("Output plate metadata does not match its G-code entries")
        rel_name = "Metadata/_rels/model_settings.config.rels"
        if rel_name not in names:
            raise PrepError("Output has no G-code relationships document")
        relationships = _read_archive_xml(zf, rel_name, limit=4 * 1024**2)
        targets = {
            element.get("Target", "").lstrip("/")
            for element in relationships
            if _local_name(element.tag) == "Relationship"
            and element.get("Type", "").casefold().endswith("/gcode")
        }
        if targets != expected_paths:
            raise PrepError("Output G-code relationships do not match its plates")
        if expected_plate_instances is not None:
            expected_plate, expected_instances = expected_plate_instances
            if gcode_ids != {expected_plate}:
                raise PrepError("Output sliced a different plate than requested")
            if model_plate_instances.get(expected_plate) != expected_instances:
                raise PrepError(
                    "Output copy count does not match the requested repetitions"
                )
        for index in json_ids:
            name = f"Metadata/plate_{index}.json"
            if zf.getinfo(name).file_size > MAX_SMALL_METADATA:
                raise PrepError(f"Output plate metadata JSON is too large: {name}")
            try:
                plate_data = json.loads(zf.read(name).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise PrepError(f"Output plate metadata JSON is invalid: {name}") from exc
            if not isinstance(plate_data, dict):
                raise PrepError(f"Output plate metadata JSON is not an object: {name}")
    elif gcode_ids or json_ids or md5_ids or model_gcodes or slice_ids:
        raise PrepError("Project-only output unexpectedly contains sliced plate metadata")


_GCODE_EXTRUSION = re.compile(
    r"^G[0-3]\b[^;\r\n]*\bE([+-]?(?:\d+(?:\.\d*)?|\.\d+))", re.IGNORECASE
)
_GCODE_XY = re.compile(
    r"\b[XY]([+-]?(?:\d+(?:\.\d*)?|\.\d+))", re.IGNORECASE
)
_GCODE_TEMPERATURE = re.compile(
    r"^M(104|109|140|141|190|191)\b[^;\r\n]*?\bS([+-]?(?:\d+(?:\.\d*)?|\.\d+))\b",
    re.IGNORECASE,
)


def _verify_gcode(
    zf: zipfile.ZipFile,
    name: str,
    nozzle: str,
    process: str,
    filaments: Sequence[str],
    bed: str,
) -> int:
    entry = zf.getinfo(name)
    if entry.file_size == 0:
        raise PrepError(f"Embedded G-code is empty: {name}")
    _, recorded = expected_md5(zf, name)
    digest = hashlib.md5()  # nosec: archive integrity only
    pending = b""
    markers: list[str] = []
    config: dict[str, str] = {}
    in_config = False
    in_executable = False
    line_number = 0
    layer_changes = 0
    header_layers: int | None = None
    studio_header = False
    first_layer_position: int | None = None
    last_layer_position: int | None = None
    deposition_position: int | None = None
    h2d_start_position: int | None = None
    machine_start_end_position: int | None = None
    machine_end_start_position: int | None = None
    h2d_end_position: int | None = None
    hotend_set_position: int | None = None
    hotend_wait_position: int | None = None
    bed_set_position: int | None = None
    bed_wait_position: int | None = None
    bed_shutdown_position: int | None = None
    hotend_shutdown_position: int | None = None
    motors_off_position: int | None = None
    executable_start_position: int | None = None
    executable_end_position: int | None = None

    def consume(raw_line: bytes) -> None:
        nonlocal in_config, in_executable, line_number, layer_changes, header_layers
        nonlocal studio_header, first_layer_position, last_layer_position
        nonlocal deposition_position, h2d_start_position
        nonlocal machine_start_end_position, machine_end_start_position
        nonlocal h2d_end_position, hotend_set_position, hotend_wait_position
        nonlocal bed_set_position, bed_wait_position, bed_shutdown_position
        nonlocal hotend_shutdown_position, motors_off_position
        nonlocal executable_start_position, executable_end_position
        line_number += 1
        line = raw_line.decode("utf-8", errors="replace").strip()
        if line in {
            "; HEADER_BLOCK_START",
            "; HEADER_BLOCK_END",
            "; CONFIG_BLOCK_START",
            "; CONFIG_BLOCK_END",
            "; EXECUTABLE_BLOCK_START",
            "; EXECUTABLE_BLOCK_END",
        }:
            markers.append(line)
            in_config = line == "; CONFIG_BLOCK_START"
            if line == "; CONFIG_BLOCK_END":
                in_config = False
            if line == "; EXECUTABLE_BLOCK_START":
                in_executable = True
                executable_start_position = line_number
            if line == "; EXECUTABLE_BLOCK_END":
                in_executable = False
                executable_end_position = line_number
        if line.startswith("; total layer number:"):
            try:
                header_layers = int(line.split(":", 1)[1].strip())
            except ValueError as exc:
                raise PrepError(f"G-code has an invalid layer count: {name}") from exc
        if re.fullmatch(r"; BambuStudio \d+(?:\.\d+)+", line):
            studio_header = True
        if in_config and line.startswith("; ") and " = " in line:
            key, value = line[2:].split(" = ", 1)
            config[key] = value
        if not in_executable:
            return
        if line.startswith(";===== machine: H2D"):
            h2d_start_position = h2d_start_position or line_number
        if line == "; MACHINE_START_GCODE_END":
            machine_start_end_position = machine_start_end_position or line_number
        if line == "; CHANGE_LAYER":
            layer_changes += 1
            first_layer_position = first_layer_position or line_number
            last_layer_position = line_number
        extrusion = _GCODE_EXTRUSION.match(line)
        if (
            first_layer_position is not None
            and deposition_position is None
            and extrusion
            and _GCODE_XY.search(line.split(";", 1)[0])
            and float(extrusion.group(1)) > 0
        ):
            deposition_position = line_number
        temperature = _GCODE_TEMPERATURE.match(line)
        if temperature:
            code = temperature.group(1)
            value = float(temperature.group(2))
            if code in {"104", "109"}:
                ceiling = H2D_MAX_NOZZLE_TEMP
            elif code in {"140", "190"}:
                ceiling = H2D_MAX_BED_TEMP
            else:
                ceiling = H2D_MAX_CHAMBER_TEMP
            if value < 0 or value > ceiling:
                raise PrepError(
                    f"G-code temperature exceeds H2D limits in {name}: M{code} S{value:g}"
                )
            if value > 0:
                if code == "104":
                    hotend_set_position = hotend_set_position or line_number
                elif code == "109":
                    hotend_wait_position = hotend_wait_position or line_number
                elif code == "140":
                    bed_set_position = bed_set_position or line_number
                elif code == "190":
                    bed_wait_position = bed_wait_position or line_number
        if line.startswith(";========== H2D end"):
            h2d_end_position = h2d_end_position or line_number
        if line == "; MACHINE_END_GCODE_START":
            machine_end_start_position = machine_end_start_position or line_number
        if re.match(r"^M140\s+S0(?:\s|$)", line):
            bed_shutdown_position = line_number
        if re.match(r"^M104\s+S0(?:\s|$)", line):
            hotend_shutdown_position = line_number
        if re.match(r"^M18(?:\s|$)", line):
            motors_off_position = line_number

    with zf.open(name) as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
            pending += block
            lines = pending.split(b"\n")
            pending = lines.pop()
            if len(pending) > MAX_GCODE_LINE:
                raise PrepError(f"G-code contains an unreasonable line: {name}")
            for line in lines:
                if len(line) > MAX_GCODE_LINE:
                    raise PrepError(f"G-code contains an unreasonable line: {name}")
                consume(line)
        if pending:
            if len(pending) > MAX_GCODE_LINE:
                raise PrepError(f"G-code contains an unreasonable line: {name}")
            consume(pending)
    if digest.hexdigest() != recorded:
        raise PrepError(f"G-code MD5 mismatch: {name}")

    expected_markers = [
        "; HEADER_BLOCK_START",
        "; HEADER_BLOCK_END",
        "; CONFIG_BLOCK_START",
        "; CONFIG_BLOCK_END",
        "; EXECUTABLE_BLOCK_START",
        "; EXECUTABLE_BLOCK_END",
    ]
    if markers != expected_markers:
        raise PrepError(f"G-code has incomplete or misordered blocks: {name}")
    if header_layers is None or header_layers < 1 or layer_changes != header_layers:
        raise PrepError(f"G-code layer count does not match its toolpath: {name}")
    expected_config = {
        "printer_model": H2D_MODEL,
        "printer_variant": nozzle,
        "printer_settings_id": machine_name(nozzle),
        "nozzle_diameter": f"{nozzle},{nozzle}",
        "printable_height": "325",
        "print_settings_id": process,
        "curr_bed_type": bed,
    }
    for key, expected in expected_config.items():
        if config.get(key) != expected:
            raise PrepError(f"G-code configuration does not match H2D selection: {key}")
    gcode_filaments = [
        value.strip().strip('"')
        for value in config.get("filament_settings_id", "").split(";")
        if value.strip()
    ]
    if gcode_filaments != list(filaments):
        raise PrepError("G-code filament slots do not match the requested materials")
    phase_positions = (
        executable_start_position,
        h2d_start_position,
        hotend_set_position,
        hotend_wait_position,
        bed_set_position,
        bed_wait_position,
        machine_start_end_position,
        first_layer_position,
        deposition_position,
        last_layer_position,
        machine_end_start_position,
        h2d_end_position,
        bed_shutdown_position,
        hotend_shutdown_position,
        motors_off_position,
        executable_end_position,
    )
    if not studio_header or any(position is None for position in phase_positions):
        raise PrepError(f"G-code does not contain a complete printable H2D toolpath: {name}")
    (
        executable_start,
        h2d_start,
        hotend_set,
        hotend_wait,
        bed_set,
        bed_wait,
        machine_start_end,
        first_layer,
        deposition,
        last_layer,
        machine_end_start,
        h2d_end,
        bed_shutdown,
        hotend_shutdown,
        motors_off,
        executable_end,
    ) = (int(position) for position in phase_positions)
    heat_positions = (hotend_set, hotend_wait, bed_set, bed_wait)
    shutdown_positions = (bed_shutdown, hotend_shutdown, motors_off)
    if not (
        executable_start < h2d_start < machine_start_end
        and all(h2d_start < position < machine_start_end for position in heat_positions)
        and machine_start_end < first_layer <= last_layer < machine_end_start
        and first_layer < deposition < machine_end_start
        and machine_end_start < h2d_end < executable_end
        and all(h2d_end < position < executable_end for position in shutdown_positions)
    ):
        raise PrepError(f"G-code does not contain a complete printable H2D toolpath: {name}")
    return entry.file_size


def verify_output(
    path: Path,
    sliced: bool,
    nozzle: str,
    expected_process: str,
    expected_filaments: Iterable[str],
    expected_bed: str,
    expected_process_config: dict[str, Any],
    expected_filament_configs: Sequence[dict[str, Any]],
    forbidden_object_keys: Iterable[str] = (),
    expected_plate_instances: tuple[int, int] | None = None,
) -> OutputInfo:
    filament_names = [str(value) for value in expected_filaments]
    if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
        raise PrepError("Bambu Studio did not create the requested output file")
    if not zipfile.is_zipfile(path):
        raise PrepError("Bambu Studio output is not a valid 3MF package")
    with zipfile.ZipFile(path) as zf:
        _safe_zip_members(zf)
        bad = zf.testzip()
        if bad:
            raise PrepError(f"Output 3MF checksum failure in entry: {bad}")
        names = set(zf.namelist())
        _validate_opc_model(zf, names)
        settings_name = "Metadata/project_settings.config"
        if zf.getinfo(settings_name).file_size > MAX_SETTINGS_ENTRY:
            raise PrepError("Output project settings are too large to inspect")
        try:
            settings = json.loads(zf.read(settings_name).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PrepError("Output project settings are invalid") from exc
        if not isinstance(settings, dict):
            raise PrepError("Output project settings must contain a JSON object")

        printer = str(settings.get("printer_model", ""))
        variant = str(settings.get("printer_variant", ""))
        if printer != H2D_MODEL or variant != nozzle:
            raise PrepError(
                f"Output verification failed: printer is {printer!r} {variant!r}"
            )
        diameters = settings.get("nozzle_diameter")
        if not isinstance(diameters, list) or [str(v) for v in diameters] != [
            nozzle,
            nozzle,
        ]:
            raise PrepError("Output nozzle configuration does not match selection")
        if settings.get("printer_settings_id") != machine_name(nozzle):
            raise PrepError("Output printer preset ID does not match the H2D selection")
        try:
            printable_height = float(settings.get("printable_height", 0))
        except (TypeError, ValueError) as exc:
            raise PrepError("Output has an invalid printable height") from exc
        if abs(printable_height - 325.0) > 1e-6:
            raise PrepError("Output does not contain the exact H2D build height")
        if settings.get("physical_extruder_map") != H2D_PHYSICAL_EXTRUDERS:
            raise PrepError("Output physical extruder map does not match H2D")
        if settings.get("printable_area") != H2D_PRINTABLE_AREA:
            raise PrepError("Output printable area does not match H2D")
        if settings.get("extruder_printable_area") != H2D_EXTRUDER_AREAS:
            raise PrepError("Output per-extruder printable areas do not match H2D")
        if settings.get("extruder_printable_height") != H2D_EXTRUDER_HEIGHTS:
            raise PrepError("Output per-extruder heights do not match H2D")
        if settings.get("extruder_type") != ["Direct Drive", "Direct Drive"]:
            raise PrepError("Output extruder types do not match H2D")
        if "machine: H2D" not in str(settings.get("machine_start_gcode", "")):
            raise PrepError("Output does not contain H2D startup G-code")
        if "H2D end" not in str(settings.get("machine_end_gcode", "")):
            raise PrepError("Output does not contain H2D ending G-code")
        if settings.get("curr_bed_type") != expected_bed:
            raise PrepError("Output bed type does not match the selected plate")
        process_keys = tuple(
            key
            for key in dict.fromkeys(
                (
                    "layer_height",
                    "initial_layer_print_height",
                    "line_width",
                    "outer_wall_speed",
                    "inner_wall_speed",
                    "default_acceleration",
                    "outer_wall_acceleration",
                    *STRUCTURE_KEYS,
                    *SUPPORT_KEYS,
                )
            )
            if key not in NON_EXPORTED_PROCESS_KEYS
        )
        verify_profile_values(
            settings,
            expected_process_config,
            process_keys,
            "process",
        )
        verify_filament_values(
            settings, expected_filament_configs, expected_bed
        )

        process = str(
            settings.get("print_settings_id")
            or settings.get("default_print_profile")
            or ""
        )
        if process != expected_process:
            raise PrepError(
                f"Output process is {process!r}, expected {expected_process!r}"
            )
        filaments = settings.get("filament_settings_id")
        if not isinstance(filaments, list):
            raise PrepError("Output has no valid filament preset ID list")
        actual_filaments = [str(value) for value in filaments]
        if actual_filaments != filament_names:
            raise PrepError(
                "Output filament preset IDs do not match requested slot order/count"
            )
        logical_map = ["1"] * len(filament_names)
        for key in ("filament_map", "filament_map_2", "filament_nozzle_map"):
            if settings.get(key) != logical_map:
                raise PrepError(f"Output logical filament map is unsafe: {key}")

        forbidden = set(forbidden_object_keys)
        if forbidden:
            model_settings = zf.read("Metadata/model_settings.config")
            conflicts = sorted(forbidden & model_settings_override_keys(model_settings))
            if conflicts:
                raise PrepError(
                    "Output retained conflicting per-object overrides: "
                    + ", ".join(conflicts)
                )

        gcodes = sorted(
            name
            for name in names
            if re.fullmatch(r"Metadata/plate_\d+\.gcode", name)
        )
        _validate_plate_metadata(
            zf,
            names,
            gcodes,
            nozzle,
            sliced,
            expected_plate_instances,
        )
        total = 0
        if sliced:
            for gcode_name in gcodes:
                total += _verify_gcode(
                    zf,
                    gcode_name,
                    nozzle,
                    expected_process,
                    filament_names,
                    expected_bed,
                )
        return OutputInfo(
            plates=len(gcodes),
            gcode_bytes=total,
            printer=printer,
            nozzle=variant,
            process=process,
            filaments=actual_filaments,
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROGRAM,
        description=(
            "Apply official Bambu Lab H2D machine, quality and material profiles "
            "to an STL or model/project 3MF using Bambu Studio."
        ),
    )
    parser.add_argument("input", nargs="?", help="input .stl or model/project .3mf")
    parser.add_argument(
        "-m",
        "--material",
        action="append",
        help=(
            "material alias or exact official profile; repeat for multi-material "
            "projects (examples: pla, petg, bambu-pla-matte, tpu-ams)"
        ),
    )
    parser.add_argument(
        "-q",
        "--quality",
        default="quality",
        help="quality alias or exact official process profile (default: quality)",
    )
    parser.add_argument(
        "--nozzle", choices=SUPPORTED_NOZZLES, default="0.4", help="nozzle diameter"
    )
    parser.add_argument(
        "--bed",
        default="textured",
        help="bed alias or exact Bambu plate name (default: textured)",
    )
    parser.add_argument(
        "--supports",
        choices=("preserve", "off", "auto"),
        default="preserve",
        help="preserve 3MF support choices, turn supports off, or enable tree(auto)",
    )
    parser.add_argument(
        "--preserve-structure",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "preserve 3MF walls, infill and adhesion settings; defaults "
            "on except for a strength process"
        ),
    )
    parser.add_argument("--wall-loops", type=int, help="explicit wall loop override")
    parser.add_argument("--infill", type=float, help="explicit global infill percent")
    parser.add_argument("--top-layers", type=int, help="explicit top shell layers")
    parser.add_argument("--bottom-layers", type=int, help="explicit bottom shell layers")
    parser.add_argument(
        "--orient",
        action="store_true",
        help="disabled safety guard; auto-orient in the Studio GUI",
    )
    parser.add_argument(
        "--arrange",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="arrange models; defaults on for STL and off for project 3MF",
    )
    parser.add_argument(
        "--copies",
        type=int,
        default=1,
        help="copies of a selected existing Bambu-project plate",
    )
    parser.add_argument("--scale", type=float, default=1.0, help="uniform scale factor")
    parser.add_argument(
        "--plate", type=int, default=0, help="plate to slice; 0 means all plates"
    )
    parser.add_argument("-o", "--output", help="output .3mf path")
    parser.add_argument("--output-dir", help="default output directory")
    parser.add_argument(
        "--project-only",
        action="store_true",
        help="export an H2D project without slicing/embedded G-code",
    )
    parser.add_argument(
        "--allow-custom-gcode",
        action="store_true",
        help="allow imported per-layer/custom G-code entries from a project 3MF",
    )
    parser.add_argument("--force", action="store_true", help="replace existing output")
    parser.add_argument("--dry-run", action="store_true", help="validate and show selection")
    parser.add_argument("--verbose", action="store_true", help="show slicer command/output")
    parser.add_argument("--timeout", type=int, default=1800, help="slicer timeout seconds")
    parser.add_argument("--bambu-studio", help="path to Bambu Studio/AppImage")
    parser.add_argument("--profiles-root", help="path to system/BBL profile directory")
    parser.add_argument(
        "--list-materials", action="store_true", help="list compatible material profiles"
    )
    parser.add_argument(
        "--list-qualities", action="store_true", help="list H2D process profiles"
    )
    parser.add_argument("--filter", help="filter profile listing text")
    return parser


def validate_numeric_args(args: argparse.Namespace) -> None:
    if args.copies < 1:
        raise PrepError("--copies must be at least 1")
    if args.copies > 100:
        raise PrepError("--copies cannot exceed 100")
    if not (0.01 <= args.scale <= 100):
        raise PrepError("--scale must be between 0.01 and 100")
    if args.plate < 0:
        raise PrepError("--plate cannot be negative")
    if args.timeout < 1:
        raise PrepError("--timeout must be positive")
    for key in ("wall_loops", "top_layers", "bottom_layers"):
        value = getattr(args, key)
        if value is not None and not (0 <= value <= 100):
            raise PrepError(f"--{key.replace('_', '-')} must be between 0 and 100")
    if args.infill is not None and not (0 <= args.infill <= 100):
        raise PrepError("--infill must be between 0 and 100")


def list_profiles(args: argparse.Namespace, catalog: ProfileCatalog) -> bool:
    machine = machine_name(args.nozzle)
    pattern = args.filter.casefold() if args.filter else None
    printed = False
    if args.list_qualities:
        print(f"Official processes compatible with {machine}:")
        for profile in catalog.compatible("process", machine):
            if pattern and pattern not in profile.name.casefold():
                continue
            data = catalog.resolve("process", profile.name)
            print(f"  {profile.name}  (layer {data.get('layer_height', '?')} mm)")
        printed = True
    if args.list_materials:
        print(f"Official filaments compatible with {machine}:")
        for profile in catalog.compatible("filament", machine):
            if pattern and pattern not in profile.name.casefold():
                continue
            data = catalog.resolve("filament", profile.name)
            kinds = ",".join(str(v) for v in data.get("filament_type", []))
            print(f"  {profile.name}  ({kinds or 'unknown'})")
        printed = True
    return printed


def print_selection(
    input_path: Path,
    output_path: Path,
    machine: Profile,
    process: Profile,
    filaments: Sequence[Profile],
    bed: str,
    sliced: bool,
    preserve: bool,
) -> None:
    unique_filaments = list(dict.fromkeys(profile.name for profile in filaments))
    print(f"Input:     {input_path}")
    print(f"Output:    {output_path}")
    print(f"Printer:   {machine.name}")
    print(f"Process:   {process.name}")
    print(f"Material:  {', '.join(unique_filaments)}")
    print(f"Bed:       {bed}")
    print(f"Structure: {'preserved from 3MF' if preserve else 'official process defaults'}")
    print(f"Mode:      {'sliced G-code 3MF' if sliced else 'project-only 3MF'}")


def install_output(source: Path, destination: Path, force: bool) -> None:
    """Install output atomically, retaining no-clobber semantics through the end."""

    try:
        source_mode = os.lstat(source).st_mode
    except OSError as exc:
        raise PrepError(f"Could not inspect temporary output: {exc}") from exc
    if not stat.S_ISREG(source_mode):
        raise PrepError("Temporary output is not a regular file")
    if force:
        try:
            os.replace(source, destination)
        except OSError as exc:
            raise PrepError(f"Could not install output: {exc}") from exc
        return
    try:
        # The temporary directory lives under destination.parent, so this is an
        # atomic same-filesystem claim that cannot overwrite a racing creator.
        os.link(source, destination, follow_symlinks=False)
    except FileExistsError as exc:
        raise PrepError(f"Output already exists (use --force): {destination}") from exc
    except OSError as exc:
        raise PrepError(f"Could not install output without overwriting: {exc}") from exc


def effective_process_settings(
    base: dict[str, Any],
    project: dict[str, Any] | None,
    preserve_structure: bool,
    supports: str,
    *,
    input_kind: str,
    wall_loops: int | None,
    infill: float | None,
    top_layers: int | None,
    bottom_layers: int | None,
) -> dict[str, Any]:
    result = dict(base)
    if preserve_structure and project:
        for key in STRUCTURE_KEYS:
            if key in project:
                result[key] = project[key]
    if supports == "off":
        result["enable_support"] = "0"
    elif supports == "auto":
        result["enable_support"] = "1"
        result["support_type"] = "tree(auto)"
    elif project and input_kind == "3mf":
        for key in SUPPORT_KEYS:
            if key in project:
                result[key] = project[key]
    elif input_kind == "stl":
        result["enable_support"] = "0"
    if wall_loops is not None:
        result["wall_loops"] = str(wall_loops)
    if infill is not None:
        for key in (
            "sparse_infill_density",
            "skeleton_infill_density",
            "skin_infill_density",
        ):
            result[key] = f"{infill:g}%"
    if top_layers is not None:
        result["top_shell_layers"] = str(top_layers)
    if bottom_layers is not None:
        result["bottom_shell_layers"] = str(bottom_layers)
    return result


def slice_plate_for(args: argparse.Namespace, input_info: InputInfo) -> int:
    if args.orient:
        raise PrepError(
            "--orient is disabled: Bambu Studio 2.7 exports malformed 3MF XML "
            "after CLI auto-orientation; orient safely in the Studio GUI"
        )
    if input_info.kind == "stl" and args.plate > 1:
        raise PrepError("STL input has only plate 1; use --plate 0 or --plate 1")
    if args.copies > 1:
        if args.project_only:
            raise PrepError("--copies requires sliced output; it cannot use --project-only")
        if input_info.kind == "stl":
            raise PrepError(
                "Bambu Studio cannot safely repeat raw STL input from its CLI. "
                "Use --copies only with an existing Bambu Studio project 3MF."
            )
        if args.arrange is False:
            raise PrepError("--copies requires arrangement; remove --no-arrange")
        if not input_info.plate_instances:
            raise PrepError(
                "--copies requires an existing Bambu Studio project 3MF with "
                "populated plate metadata"
            )
        if not input_info.has_object_extruder:
            raise PrepError(
                "--copies requires an existing Bambu Studio project with explicit "
                "object extruder assignments"
            )

    plates = input_info.plate_instances or {}
    if args.plate > 0 and plates:
        if args.plate not in plates:
            raise PrepError(f"Project does not contain plate {args.plate}")
        if not args.project_only and plates[args.plate] == 0:
            raise PrepError(f"Project plate {args.plate} is empty")
    if not args.project_only and args.plate == 0 and plates:
        nonempty = [plate for plate, count in plates.items() if count > 0]
        empty = [plate for plate, count in plates.items() if count == 0]
        if not nonempty:
            raise PrepError("Project has no printable objects on any plate")
        if args.copies > 1 or empty:
            if len(nonempty) == 1:
                return nonempty[0]
            raise PrepError(
                "Bambu Studio cannot slice all while the project has empty plates or "
                "uses --copies; select one populated plate with --plate N"
            )
    return args.plate


def prepare(args: argparse.Namespace, catalog: ProfileCatalog) -> Path:
    validate_numeric_args(args)
    if not args.input:
        raise PrepError("an input STL or 3MF is required")
    if not args.material:
        raise PrepError(
            "--material is required; STL/3MF labels cannot prove which spool is loaded"
        )

    input_path = Path(args.input).expanduser().resolve()
    input_info = inspect_input(input_path)
    slice_plate = slice_plate_for(args, input_info)
    if input_info.custom_gcode_entries and not args.allow_custom_gcode:
        entries = ", ".join(input_info.custom_gcode_entries)
        raise PrepError(
            "Project contains custom/per-layer G-code metadata. Review it, then rerun "
            f"with --allow-custom-gcode if trusted. Entries: {entries}"
        )

    machine_profile = catalog.profile("machine", machine_name(args.nozzle))
    process_profile = resolve_process(catalog, args.quality, args.nozzle)
    selected_materials = [
        resolve_material(catalog, token, args.nozzle) for token in args.material
    ]
    slots = input_info.filament_slots
    if input_info.kind == "stl" and len(selected_materials) != 1:
        raise PrepError("STL input accepts exactly one --material")
    if len(selected_materials) == 1:
        material_profiles = selected_materials * slots
    elif len(selected_materials) == slots:
        material_profiles = selected_materials
    else:
        raise PrepError(
            f"Project has {slots} filament slots; provide one material for all slots "
            f"or exactly {slots} --material values"
        )

    flat_machine = catalog.resolve("machine", machine_profile.name)
    flat_process = catalog.resolve("process", process_profile.name)
    flat_filaments = [
        catalog.resolve("filament", profile.name) for profile in material_profiles
    ]
    # A foreign-printer 3MF may carry a stale single-extruder nozzle map. Reset
    # every logical filament to H2D's standard single-nozzle mapping; this is a
    # nozzle/extruder choice only and deliberately does not encode an AMS slot.
    flat_machine["filament_map"] = ["1"] * slots
    flat_machine["filament_map_2"] = ["1"] * slots
    flat_machine["filament_nozzle_map"] = ["1"] * slots

    bed = BED_ALIASES.get(args.bed.casefold(), args.bed)
    if bed not in H2D_BEDS:
        choices = ", ".join(sorted(H2D_BEDS))
        raise PrepError(
            f"Unsupported H2D bed type {bed!r}. Supported choices: {choices}"
        )
    validate_flat_profiles(flat_machine, flat_process, flat_filaments, args.nozzle)
    validate_filament_bed(flat_filaments, bed)

    is_strength = "strength" in process_profile.name.casefold()
    preserve = args.preserve_structure
    if preserve is None:
        preserve = input_info.kind == "3mf" and not is_strength
    cleared_object_keys = object_override_keys_to_clear(
        bool(preserve),
        args.supports,
        wall_loops=args.wall_loops,
        infill=args.infill,
        top_layers=args.top_layers,
        bottom_layers=args.bottom_layers,
    )
    cleared_object_keys.update(
        enforced_process_object_keys(flat_process, bool(preserve), args.supports)
    )
    effective_process = effective_process_settings(
        flat_process,
        input_info.project_settings,
        bool(preserve),
        args.supports,
        input_kind=input_info.kind,
        wall_loops=args.wall_loops,
        infill=args.infill,
        top_layers=args.top_layers,
        bottom_layers=args.bottom_layers,
    )
    sliced = not args.project_only
    output_path = output_path_for(
        input_path,
        args.output,
        args.output_dir,
        args.nozzle,
        process_profile,
        sliced,
    )
    if output_path == input_path:
        raise PrepError("Output must not overwrite the input file")
    if output_path.exists() and not args.force and not args.dry_run:
        raise PrepError(f"Output already exists (use --force): {output_path}")

    print_selection(
        input_path,
        output_path,
        machine_profile,
        process_profile,
        material_profiles,
        bed,
        sliced,
        bool(preserve),
    )
    if args.dry_run:
        return output_path

    output_path.parent.mkdir(parents=True, exist_ok=True)
    studio = find_studio(args.bambu_studio)
    original_hash = sha256_file(input_path)
    with tempfile.TemporaryDirectory(prefix=".h2d-prep-", dir=output_path.parent) as raw:
        temp_dir = Path(raw)
        source_dir = temp_dir / "source"
        source_dir.mkdir(mode=0o700)
        snapshot = source_dir / input_path.name
        try:
            shutil.copy2(input_path, snapshot)
        except OSError as exc:
            raise PrepError(f"Could not snapshot input file: {exc}") from exc
        if (
            sha256_file(snapshot) != original_hash
            or sha256_file(input_path) != original_hash
        ):
            raise PrepError("Input file changed while it was being snapshotted")
        if inspect_input(snapshot) != input_info:
            raise PrepError("Input metadata changed while it was being snapshotted")

        machine_json = temp_dir / "machine_full.json"
        process_json = temp_dir / "process_full.json"
        write_json(machine_json, flat_machine)
        write_json(process_json, flat_process)
        filament_files: list[Path] = []
        for index, data in enumerate(flat_filaments, start=1):
            path = temp_dir / f"filament_{index}_full.json"
            write_json(path, data)
            filament_files.append(path)
        temp_output = temp_dir / "prepared.3mf"
        slicer_input = snapshot
        if input_info.kind == "3mf" and cleared_object_keys:
            slicer_input = temp_dir / "sanitized_input.3mf"
            sanitize_3mf_overrides(snapshot, slicer_input, cleared_object_keys)

        command = [
            *studio,
            "--debug",
            "2",
            "--load-settings",
            f"{machine_json};{process_json}",
            "--load-filaments",
            ";".join(str(path) for path in filament_files),
            f"--curr-bed-type={bed}",
            "--ensure-on-bed",
        ]
        arrange = args.arrange
        if arrange is None:
            arrange = input_info.kind == "stl" or args.copies > 1
        command.extend(("--arrange", "1" if arrange else "0"))
        if args.orient:
            command.extend(("--orient", "1"))
        if args.copies > 1:
            command.extend(("--repetitions", str(args.copies)))
        if args.scale != 1.0:
            command.extend(("--scale", str(args.scale)))

        if preserve:
            command.extend(preserved_structure_args(input_info.project_settings))
        if args.supports == "off":
            command.append("--enable-support=0")
        elif args.supports == "auto":
            command.extend(("--enable-support=1", "--support-type=tree(auto)"))
        elif input_info.kind == "3mf":
            command.extend(preserved_support_args(input_info.project_settings))
        elif input_info.kind == "stl":
            command.append("--enable-support=0")
        if args.wall_loops is not None:
            command.append(f"--wall-loops={args.wall_loops}")
        if args.infill is not None:
            for key in (
                "sparse-infill-density",
                "skeleton-infill-density",
                "skin-infill-density",
            ):
                command.append(f"--{key}={args.infill:g}%")
        if args.top_layers is not None:
            command.append(f"--top-shell-layers={args.top_layers}")
        if args.bottom_layers is not None:
            command.append(f"--bottom-shell-layers={args.bottom_layers}")

        if sliced:
            command.extend(("--slice", str(slice_plate)))
        command.extend(("--export-3mf", str(temp_output), str(slicer_input)))

        env = os.environ.copy()
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["LIBGL_ALWAYS_SOFTWARE"] = "1"
        if studio[0].casefold().endswith(".appimage"):
            env["APPIMAGE_EXTRACT_AND_RUN"] = "1"
        if args.verbose:
            print("Command:")
            print("  " + " ".join(repr(part) for part in command))
        try:
            completed = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                cwd=temp_dir,
                timeout=args.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise PrepError(f"Bambu Studio timed out after {args.timeout} seconds") from exc
        except OSError as exc:
            raise PrepError(f"Could not start Bambu Studio: {exc}") from exc
        if args.verbose and completed.stdout:
            print(completed.stdout, end="" if completed.stdout.endswith("\n") else "\n")
        if completed.returncode != 0:
            tail = "\n".join(completed.stdout.splitlines()[-40:])
            raise PrepError(
                f"Bambu Studio failed with exit code {completed.returncode}.\n{tail}"
            )

        result_path = temp_dir / "result.json"
        if not result_path.is_file():
            raise PrepError("Bambu Studio did not create result.json")
        if result_path.is_symlink() or result_path.stat().st_size > MAX_SMALL_METADATA:
            raise PrepError("Bambu Studio result.json is unsafe or unreasonably large")
        try:
            result_data = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise PrepError("Bambu Studio result.json is invalid") from exc
        if not isinstance(result_data, dict):
            raise PrepError("Bambu Studio result.json must contain a JSON object")
        result_error = result_data.get("error_string", "")
        if result_data.get("return_code") != 0 or result_error not in {
            "",
            "Success",
            "Success.",
        }:
            raise PrepError(
                "Bambu Studio reported slicing failure: "
                f"{result_error or 'unknown error'}"
            )

        expected_plate_instances = None
        if args.copies > 1:
            assert input_info.plate_instances is not None
            expected_plate_instances = (
                slice_plate,
                input_info.plate_instances[slice_plate] * args.copies,
            )
        info = verify_output(
            temp_output,
            sliced,
            args.nozzle,
            process_profile.name,
            (profile.name for profile in material_profiles),
            bed,
            effective_process,
            flat_filaments,
            cleared_object_keys,
            expected_plate_instances,
        )
        if sha256_file(input_path) != original_hash:
            raise PrepError("Input file changed during preparation; output was not installed")
        install_output(temp_output, output_path, args.force)

    print("Verified:")
    print(f"  H2D {info.nozzle} mm profile embedded")
    if sliced:
        print(
            f"  {info.plates} sliced plate(s), {info.gcode_bytes / 1024**2:.1f} MiB G-code"
        )
        print("  embedded G-code MD5 checksum(s) match")
    print(f"Created: {output_path}")
    return output_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        root = find_profile_root(args.profiles_root)
        catalog = ProfileCatalog(root)
        if list_profiles(args, catalog):
            return 0
        prepare(args, catalog)
        return 0
    except PrepError as exc:
        print(f"{PROGRAM}: error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"{PROGRAM}: error: operating-system failure: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(f"{PROGRAM}: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
