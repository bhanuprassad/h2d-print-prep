import copy
import hashlib
import importlib.util
import json
import stat
import sys
import tempfile
import types
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "h2d_prepare.py"
SPEC = importlib.util.spec_from_file_location("h2d_prepare", MODULE_PATH)
assert SPEC and SPEC.loader
h2d = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = h2d
SPEC.loader.exec_module(h2d)


PROFILE_ROOT = Path.home() / ".config" / "BambuStudio" / "system" / "BBL"

CONTENT_TYPES = b"""<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>
</Types>
"""

ROOT_RELS = b"""<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Target="/3D/3dmodel.model" Id="rel0"
    Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
</Relationships>
"""

MODEL_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter"
  xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <resources>
    <object id="1" type="model"><mesh>
      <vertices><vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/>
        <vertex x="0" y="1" z="0"/></vertices>
      <triangles><triangle v1="0" v2="1" v3="2"/></triangles>
    </mesh></object>
  </resources>
  <build><item objectid="1"/></build>
</model>
"""

MODEL_SETTINGS = b"""<?xml version="1.0" encoding="UTF-8"?>
<config><object id="1"><metadata key="name" value="fixture"/></object></config>
"""

EMPTY_SLICE_INFO = b"<?xml version='1.0' encoding='UTF-8'?><config/>"

PROCESS_NAME = "Fixture Quality @BBL H2D"
BED = "Textured PEI Plate"
FILAMENT_NAMES = ["Fixture PLA @BBL H2D", "Fixture PETG @BBL H2D"]
PROCESS_CONFIG = {"layer_height": "0.16"}
FILAMENT_CONFIGS = [
    {
        "filament_type": ["PLA"],
        "filament_density": ["1.24"],
        "filament_flow_ratio": ["0.98"],
        "filament_max_volumetric_speed": ["18"],
        "nozzle_temperature": ["220"],
        "nozzle_temperature_initial_layer": ["220"],
        "textured_plate_temp": ["55"],
        "textured_plate_temp_initial_layer": ["55"],
    },
    {
        "filament_type": ["PETG"],
        "filament_density": ["1.27"],
        "filament_flow_ratio": ["0.95"],
        "filament_max_volumetric_speed": ["13"],
        "nozzle_temperature": ["250"],
        "nozzle_temperature_initial_layer": ["255"],
        "textured_plate_temp": ["70"],
        "textured_plate_temp_initial_layer": ["75"],
    },
]


def write_zip(path: Path, entries: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)


def model_with_material_slots(slots: int) -> bytes:
    bases = "".join(f'<base name="material {index}" displaycolor="#ffffff"/>' for index in range(slots))
    indexes = [str(index) for index in range(min(slots, 3))]
    while len(indexes) < 3:
        indexes.append(indexes[-1] if indexes else "0")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter"
 xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
 xmlns:m="http://schemas.microsoft.com/3dmanufacturing/material/2015/02">
 <resources>
  <m:basematerials id="5">{bases}</m:basematerials>
  <object id="1" type="model"><mesh>
   <vertices><vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/></vertices>
   <triangles><triangle v1="0" v2="1" v3="2" pid="5" p1="{indexes[0]}" p2="{indexes[1]}" p3="{indexes[2]}"/></triangles>
  </mesh></object>
 </resources><build><item objectid="1"/></build>
</model>""".encode()


def input_entries(
    *,
    project_slots: int = 1,
    model: bytes = MODEL_XML,
    model_settings: bytes = MODEL_SETTINGS,
) -> dict[str, bytes]:
    return {
        "[Content_Types].xml": CONTENT_TYPES,
        "_rels/.rels": ROOT_RELS,
        "3D/3dmodel.model": model,
        "Metadata/model_settings.config": model_settings,
        "Metadata/project_settings.config": json.dumps(
            {"filament_settings_id": [f"slot {index}" for index in range(project_slots)]}
        ).encode(),
    }


def combined_filament_settings() -> dict[str, list[str]]:
    keys = FILAMENT_CONFIGS[0]
    return {
        key: [str(value) for filament in FILAMENT_CONFIGS for value in filament[key]]
        for key in keys
    }


def valid_gcode() -> bytes:
    return f"""; HEADER_BLOCK_START
; BambuStudio 2.7.1.62
; total layer number: 1
; HEADER_BLOCK_END
; CONFIG_BLOCK_START
; printer_model = Bambu Lab H2D
; printer_variant = 0.4
; printer_settings_id = Bambu Lab H2D 0.4 nozzle
; nozzle_diameter = 0.4,0.4
; printable_height = 325
; print_settings_id = {PROCESS_NAME}
; curr_bed_type = {BED}
; filament_settings_id = {FILAMENT_NAMES[0]};{FILAMENT_NAMES[1]}
; CONFIG_BLOCK_END
; EXECUTABLE_BLOCK_START
;===== machine: H2D fixture =====
M104 S220
M140 S55
M109 S220
M190 S55
; MACHINE_START_GCODE_END
; CHANGE_LAYER
G1 X1 Y1 E0.5
; MACHINE_END_GCODE_START
;========== H2D end fixture ==========
M140 S0
M104 S0
M18
; EXECUTABLE_BLOCK_END
""".encode()


def output_entries(
    *,
    settings_update: dict | None = None,
    sliced: bool = False,
    gcode: bytes | None = None,
    model_settings: bytes = MODEL_SETTINGS,
) -> dict[str, bytes]:
    settings = {
        "printer_model": h2d.H2D_MODEL,
        "printer_variant": "0.4",
        "printer_settings_id": h2d.machine_name("0.4"),
        "print_settings_id": PROCESS_NAME,
        "nozzle_diameter": ["0.4", "0.4"],
        "printable_height": "325",
        "printable_area": h2d.H2D_PRINTABLE_AREA,
        "physical_extruder_map": h2d.H2D_PHYSICAL_EXTRUDERS,
        "extruder_printable_area": h2d.H2D_EXTRUDER_AREAS,
        "extruder_printable_height": h2d.H2D_EXTRUDER_HEIGHTS,
        "extruder_type": ["Direct Drive", "Direct Drive"],
        "machine_start_gcode": ";===== machine: H2D fixture =====",
        "machine_end_gcode": ";========== H2D end fixture ==========",
        "curr_bed_type": BED,
        "layer_height": "0.16",
        "filament_settings_id": list(FILAMENT_NAMES),
        "filament_map": ["1", "1"],
        "filament_map_2": ["1", "1"],
        "filament_nozzle_map": ["1", "1"],
        **combined_filament_settings(),
    }
    if settings_update:
        settings.update(settings_update)
    entries = {
        "[Content_Types].xml": CONTENT_TYPES,
        "_rels/.rels": ROOT_RELS,
        "3D/3dmodel.model": MODEL_XML,
        "Metadata/project_settings.config": json.dumps(settings).encode(),
        "Metadata/model_settings.config": model_settings,
        "Metadata/slice_info.config": EMPTY_SLICE_INFO,
    }
    if sliced:
        payload = valid_gcode() if gcode is None else gcode
        entries.update(
            {
                "Metadata/plate_1.gcode": payload,
                "Metadata/plate_1.gcode.md5": hashlib.md5(payload).hexdigest().encode(),
                "Metadata/plate_1.json": b"{}",
                "Metadata/model_settings.config": b"""<?xml version="1.0"?>
<config><plate><metadata key="gcode_file" value="Metadata/plate_1.gcode"/></plate>
<object id="1"><metadata key="name" value="fixture"/></object></config>""",
                "Metadata/slice_info.config": b"""<?xml version="1.0"?>
<config><plate><metadata key="index" value="1"/>
<metadata key="nozzle_diameters" value="0.4,0.4"/></plate></config>""",
                "Metadata/_rels/model_settings.config.rels": b"""<?xml version="1.0"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="gcode1" Target="/Metadata/plate_1.gcode"
 Type="http://schemas.bambulab.com/package/2021/relationships/gcode"/>
</Relationships>""",
            }
        )
    return entries


def verify_fixture(path: Path, *, sliced: bool = False, forbidden=()):
    return h2d.verify_output(
        path,
        sliced,
        "0.4",
        PROCESS_NAME,
        FILAMENT_NAMES,
        BED,
        PROCESS_CONFIG,
        FILAMENT_CONFIGS,
        forbidden,
    )


class CatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = h2d.ProfileCatalog(PROFILE_ROOT)

    def test_h2d_machine_is_fully_flattened(self):
        profile = self.catalog.resolve("machine", "Bambu Lab H2D 0.4 nozzle")
        self.assertEqual(profile["printer_model"], "Bambu Lab H2D")
        self.assertEqual(profile["printable_height"], "325")
        self.assertIn("machine: H2D", profile["machine_start_gcode"])
        self.assertEqual(profile["physical_extruder_map"], ["1", "0"])

    def test_quality_alias_uses_balanced_quality(self):
        profile = h2d.resolve_process(self.catalog, "quality", "0.4")
        self.assertEqual(profile.name, "0.16mm Balanced Quality @BBL H2D")
        flat = self.catalog.resolve("process", profile.name)
        self.assertEqual(flat["layer_height"], "0.16")
        self.assertEqual(flat["outer_wall_speed"], ["60"] * 5)

    def test_material_alias_uses_compatible_generic_profile(self):
        profile = h2d.resolve_material(self.catalog, "petg", "0.4")
        self.assertEqual(profile.name, "Generic PETG @BBL H2D")
        flat = self.catalog.resolve("filament", profile.name)
        self.assertIn("Bambu Lab H2D 0.4 nozzle", flat["compatible_printers"])
        self.assertEqual(flat["filament_type"], ["PETG"])

    def test_every_listed_h2d_process_flattens(self):
        machine = "Bambu Lab H2D 0.4 nozzle"
        profiles = self.catalog.compatible("process", machine)
        names = {profile.name for profile in profiles}
        self.assertGreaterEqual(len(profiles), 7)
        self.assertIn("0.16mm Balanced Quality @BBL H2D", names)
        self.assertIn("0.20mm Balanced Strength @BBL H2D", names)
        for profile in profiles:
            flat = self.catalog.resolve("process", profile.name)
            self.assertEqual(flat["type"], "process")
            self.assertIn(machine, flat["compatible_printers"])
            self.assertIn("layer_height", flat)

    def test_all_h2d_nozzles_and_compatible_filaments_flatten(self):
        for nozzle in h2d.SUPPORTED_NOZZLES:
            machine_name = h2d.machine_name(nozzle)
            machine = self.catalog.resolve("machine", machine_name)
            process_profile = h2d.resolve_process(self.catalog, "quality", nozzle)
            process = self.catalog.resolve("process", process_profile.name)
            filaments = self.catalog.compatible("filament", machine_name)
            self.assertGreater(len(filaments), 10)
            for filament_profile in filaments:
                filament = self.catalog.resolve("filament", filament_profile.name)
                h2d.validate_flat_profiles(machine, process, [filament], nozzle)

    def test_machine_profile_requires_exact_two_nozzles(self):
        machine = self.catalog.resolve("machine", h2d.machine_name("0.4"))
        process = self.catalog.resolve(
            "process", h2d.resolve_process(self.catalog, "quality", "0.4").name
        )
        filament = self.catalog.resolve(
            "filament", h2d.resolve_material(self.catalog, "pla", "0.4").name
        )
        for diameters in ([], ["0.4"], ["0.4", "0.6"], ["0.4"] * 3):
            with self.subTest(diameters=diameters):
                changed = copy.deepcopy(machine)
                changed["nozzle_diameter"] = diameters
                with self.assertRaisesRegex(h2d.PrepError, "nozzle diameters"):
                    h2d.validate_flat_profiles(changed, process, [filament], "0.4")


class InputTests(unittest.TestCase):
    def _make_3mf(self, path: Path, extra=None, **kwargs):
        entries = input_entries(**kwargs)
        if extra:
            entries.update(extra)
        write_zip(path, entries)

    def test_model_3mf_is_accepted_and_slots_detected(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "model.3mf"
            self._make_3mf(path, project_slots=2)
            info = h2d.inspect_3mf(path)
            self.assertEqual(info.kind, "3mf")
            self.assertEqual(info.filament_slots, 2)

    def test_generic_material_groups_and_object_extruders_detect_slots(self):
        cases = (
            (model_with_material_slots(3), MODEL_SETTINGS, 3),
            (
                MODEL_XML,
                b"<config><object id='1'><metadata key='extruder' value='4'/></object></config>",
                4,
            ),
        )
        with tempfile.TemporaryDirectory() as raw:
            for index, (model, settings, expected) in enumerate(cases):
                with self.subTest(expected=expected):
                    path = Path(raw) / f"generic-{index}.3mf"
                    self._make_3mf(
                        path,
                        project_slots=expected,
                        model=model,
                        model_settings=settings,
                    )
                    self.assertEqual(h2d.inspect_3mf(path).filament_slots, expected)

    def test_generic_material_index_must_exist_in_resource_group(self):
        model = model_with_material_slots(3).replace(b'p3="2"', b'p3="3"')
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "bad-material.3mf"
            self._make_3mf(path, model=model)
            with self.assertRaisesRegex(h2d.PrepError, "Material index exceeds"):
                h2d.inspect_3mf(path)

    def test_triangle_inherits_material_group_from_object(self):
        model = model_with_material_slots(3)
        model = model.replace(
            b'<object id="1" type="model">',
            b'<object id="1" type="model" pid="5" pindex="0">',
        ).replace(b' pid="5" p1="0"', b' p1="0"')
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "inherited-material.3mf"
            self._make_3mf(path, model=model, project_slots=3)
            self.assertEqual(h2d.inspect_3mf(path).filament_slots, 3)

    def test_color_groups_count_distinct_used_colors_across_groups(self):
        model = b"""<?xml version='1.0'?>
<model unit='millimeter'
 xmlns='http://schemas.microsoft.com/3dmanufacturing/core/2015/02'
 xmlns:m='http://schemas.microsoft.com/3dmanufacturing/material/2015/02'>
<resources>
 <m:colorgroup id='5'><m:color color='#FF0000'/><m:color color='#00FF00'/></m:colorgroup>
 <m:colorgroup id='6'><m:color color='#00ff00'/><m:color color='#0000FF'/></m:colorgroup>
 <object id='1' type='model' pid='5'><mesh>
  <vertices><vertex x='0' y='0' z='0'/><vertex x='1' y='0' z='0'/><vertex x='0' y='1' z='0'/></vertices>
  <triangles><triangle v1='0' v2='1' v3='2' p1='0' p2='1' p3='1'/></triangles>
 </mesh></object>
 <object id='2' type='model' pid='6'><mesh>
  <vertices><vertex x='0' y='0' z='0'/><vertex x='1' y='0' z='0'/><vertex x='0' y='1' z='0'/></vertices>
  <triangles><triangle v1='0' v2='1' v3='2' p1='0' p2='1' p3='1'/></triangles>
 </mesh></object>
</resources><build><item objectid='1'/><item objectid='2'/></build></model>"""
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "colors.3mf"
            self._make_3mf(path, model=model, project_slots=3)
            self.assertEqual(h2d.inspect_3mf(path).filament_slots, 3)

    def test_project_settings_must_be_a_json_object(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "bad-settings.3mf"
            entries = input_entries()
            entries["Metadata/project_settings.config"] = b"[]"
            write_zip(path, entries)
            with self.assertRaisesRegex(h2d.PrepError, "JSON object"):
                h2d.inspect_3mf(path)

    def test_declared_filament_slots_must_cover_object_assignments(self):
        settings = b"""<config><object id='1'>
<metadata key='extruder' value='4'/></object></config>"""
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "slot-conflict.3mf"
            self._make_3mf(path, model_settings=settings, project_slots=2)
            with self.assertRaisesRegex(h2d.PrepError, "exceed"):
                h2d.inspect_3mf(path)

    def test_model_xml_with_dtd_is_rejected(self):
        model = MODEL_XML.replace(
            b"<model ", b"<!DOCTYPE model [<!ENTITY x 'bad'>]><model ", 1
        )
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "dtd.3mf"
            self._make_3mf(path, model=model)
            with self.assertRaisesRegex(h2d.PrepError, "DTD"):
                h2d.inspect_3mf(path)

    def test_texture_coordinate_indices_are_not_filament_slots(self):
        coordinates = "".join(
            f'<m:tex2coord u="{index / 100:g}" v="0"/>' for index in range(70)
        )
        model = f"""<?xml version="1.0"?>
<model unit="millimeter"
 xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
 xmlns:m="http://schemas.microsoft.com/3dmanufacturing/material/2015/02">
 <resources>
  <m:texture2d id="4" path="/3D/Texture/a.png" contenttype="image/png"/>
  <m:texture2dgroup id="5" texid="4">{coordinates}</m:texture2dgroup>
  <object id="1" type="model"><mesh>
   <vertices><vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/></vertices>
   <triangles><triangle v1="0" v2="1" v3="2" pid="5" p1="67" p2="68" p3="69"/></triangles>
  </mesh></object>
 </resources><build><item objectid="1"/></build>
</model>""".encode()
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "textured.3mf"
            self._make_3mf(path, model=model)
            self.assertEqual(h2d.inspect_3mf(path).filament_slots, 1)

    def test_required_opc_entries_are_enforced(self):
        with tempfile.TemporaryDirectory() as raw:
            for missing in ("[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model"):
                with self.subTest(missing=missing):
                    path = Path(raw) / (missing.replace("/", "-") + ".3mf")
                    entries = input_entries()
                    entries.pop(missing)
                    write_zip(path, entries)
                    with self.assertRaisesRegex(h2d.PrepError, "missing required OPC"):
                        h2d.inspect_3mf(path)

    def test_sliced_3mf_is_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "sliced.gcode.3mf"
            self._make_3mf(path, {"Metadata/plate_1.gcode": b"G28\n"})
            with self.assertRaisesRegex(h2d.PrepError, "already a sliced"):
                h2d.inspect_3mf(path)

    def test_custom_gcode_is_detected(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "custom.3mf"
            self._make_3mf(
                path, {"Metadata/custom_gcode_per_layer.xml": b"<custom_gcodes/>"}
            )
            info = h2d.inspect_3mf(path)
            self.assertEqual(
                info.custom_gcode_entries,
                ("Metadata/custom_gcode_per_layer.xml",),
            )

    def test_structure_overrides_use_key_value_form(self):
        args = h2d.preserved_structure_args(
            {"wall_loops": "3", "sparse_infill_density": "22%"}
        )
        self.assertIn("--wall-loops=3", args)
        self.assertIn("--sparse-infill-density=22%", args)


class _ZipMembers:
    def __init__(self, *members):
        self.members = list(members)

    def infolist(self):
        return self.members


def zip_info(name: str, *, size: int = 1, compressed: int = 1) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    # ZipInfo's constructor truncates at NUL; restore it so the validator sees
    # the adversarial metadata a non-stdlib ZIP producer could place there.
    info.filename = name
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | 0o644) << 16
    info.file_size = size
    info.compress_size = compressed
    return info


class ZipSafetyTests(unittest.TestCase):
    def test_normal_regular_file_and_directory_are_accepted(self):
        directory = zip_info("Metadata/", size=0, compressed=0)
        directory.external_attr = (stat.S_IFDIR | 0o755) << 16
        members = h2d._safe_zip_members(
            _ZipMembers(zip_info("3D/3dmodel.model"), directory)
        )
        self.assertEqual(len(members), 2)

    def test_unsafe_and_ambiguous_paths_are_rejected(self):
        names = (
            "../escape",
            r"..\escape",
            "C:/escape",
            "//server/share",
            "/absolute",
            "a/../b",
            "a//b",
            "a/./b",
            "bad\x00name",
        )
        for name in names:
            with self.subTest(name=name):
                with self.assertRaises(h2d.PrepError):
                    h2d._safe_zip_members(_ZipMembers(zip_info(name)))

    def test_duplicate_paths_are_rejected(self):
        member = zip_info("Metadata/settings.config")
        with self.assertRaisesRegex(h2d.PrepError, "Duplicate path"):
            h2d._safe_zip_members(_ZipMembers(member, copy.copy(member)))

    def test_encrypted_linked_special_oversized_and_ratio_entries_are_rejected(self):
        encrypted = zip_info("encrypted")
        encrypted.flag_bits |= 1
        symlink = zip_info("link")
        symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
        device = zip_info("device")
        device.external_attr = (stat.S_IFCHR | 0o600) << 16
        oversized = zip_info(
            "oversized", size=h2d.MAX_ZIP_ENTRY + 1, compressed=h2d.MAX_ZIP_ENTRY + 1
        )
        suspicious = zip_info(
            "bomb", size=101 * 1024**2, compressed=1
        )
        for label, member in (
            ("encrypted", encrypted),
            ("symlink", symlink),
            ("device", device),
            ("oversized", oversized),
            ("ratio", suspicious),
        ):
            with self.subTest(label=label):
                with self.assertRaises(h2d.PrepError):
                    h2d._safe_zip_members(_ZipMembers(member))

    def test_unsupported_compression_and_malformed_directory_are_rejected(self):
        compressed = zip_info("compressed")
        compressed.compress_type = zipfile.ZIP_BZIP2
        malformed_directory = zip_info("Metadata/", size=1, compressed=1)
        for member in (compressed, malformed_directory):
            with self.subTest(member=member.filename):
                with self.assertRaises(h2d.PrepError):
                    h2d._safe_zip_members(_ZipMembers(member))

    def test_archive_with_backslash_path_is_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "unsafe.3mf"
            entries = input_entries()
            entries[r"Metadata\escape"] = b"bad"
            write_zip(path, entries)
            with self.assertRaisesRegex(h2d.PrepError, "Unsafe path"):
                h2d.inspect_3mf(path)


class SanitizerTests(unittest.TestCase):
    XML = b"""<?xml version="1.0"?>
<config>
 <metadata key="wall_loops" value="99"/>
 <plate><metadata key="wall_loops" value="77"/></plate>
 <object id="1">
  <metadata key="name" value="ball"/>
  <metadata key="wall_loops" value="3"/>
  <metadata key="enable_support" value="1"/>
  <metadata key="support_type" value="normal(manual)"/>
  <part id="2">
   <metadata key="extruder" value="2"/>
   <metadata key="sparse_infill_density" value="8%"/>
   <metadata key="top_shell_layers" value="2"/>
   <metadata key="paint_color" value="preserve-me"/>
  </part>
 </object>
</config>"""

    def test_key_selection_matches_explicit_reset_semantics(self):
        explicit = h2d.object_override_keys_to_clear(
            True, "preserve", wall_loops=5
        )
        self.assertEqual(explicit, {"wall_loops"})
        reset = h2d.object_override_keys_to_clear(False, "off")
        self.assertTrue(set(h2d.STRUCTURE_KEYS).issubset(reset))
        self.assertTrue(set(h2d.SUPPORT_KEYS).issubset(reset))

    def test_official_process_controls_nonstructural_object_overrides(self):
        keys = h2d.enforced_process_object_keys(
            {
                "name": "profile",
                "layer_height": "0.16",
                "outer_wall_speed": "60",
                "wall_loops": "2",
                "enable_support": "0",
            },
            True,
            "preserve",
        )
        self.assertEqual(keys, {"layer_height", "outer_wall_speed"})

    def test_xml_sanitizer_only_removes_object_and_part_overrides(self):
        keys = {
            "wall_loops",
            "enable_support",
            "support_type",
            "sparse_infill_density",
            "top_shell_layers",
        }
        rendered, removed = h2d.sanitize_model_settings_xml(self.XML, keys)
        self.assertEqual(removed, 5)
        root = ET.fromstring(rendered)
        top = [child for child in root if child.tag == "metadata"]
        plate = root.find("plate")
        self.assertEqual(top[0].get("key"), "wall_loops")
        self.assertIsNotNone(plate)
        self.assertEqual(plate[0].get("key"), "wall_loops")
        remaining = h2d.model_settings_override_keys(rendered)
        self.assertTrue({"name", "extruder", "paint_color"}.issubset(remaining))
        object_node = root.find("object")
        object_keys = {
            element.get("key")
            for element in object_node.iter("metadata")
            if element.get("key")
        }
        self.assertTrue(keys.isdisjoint(object_keys))

    def test_xml_sanitizer_preserves_comments(self):
        data = b"<config><!--keep--><object id='1'><metadata key='wall_loops' value='3'/></object></config>"
        rendered, removed = h2d.sanitize_model_settings_xml(data, {"wall_loops"})
        self.assertEqual(removed, 1)
        self.assertIn(b"<!--keep-->", rendered)

    def test_legacy_volume_is_sanitized_and_plate_scope_is_not_an_override(self):
        data = b"""<config>
<plate><metadata key='wall_loops' value='77'/></plate>
<object id='1'><volume id='2'><metadata key='wall_loops' value='3'/>
<metadata key='extruder' value='1'/></volume></object></config>"""
        rendered, removed = h2d.sanitize_model_settings_xml(data, {"wall_loops"})
        self.assertEqual(removed, 1)
        self.assertEqual(h2d.model_settings_override_keys(rendered), {"extruder"})

    def test_model_settings_with_dtd_is_rejected(self):
        data = b"<!DOCTYPE config [<!ENTITY x 'bad'>]><config/>"
        with self.assertRaisesRegex(h2d.PrepError, "DTD"):
            h2d.sanitize_model_settings_xml(data, {"wall_loops"})

    def test_3mf_sanitizer_preserves_input_and_unrelated_members(self):
        with tempfile.TemporaryDirectory() as raw:
            source = Path(raw) / "source.3mf"
            destination = Path(raw) / "sanitized.3mf"
            entries = input_entries(model_settings=self.XML)
            entries["Metadata/thumbnail.png"] = b"unchanged-bitmap"
            write_zip(source, entries)
            original_hash = h2d.sha256_file(source)
            removed = h2d.sanitize_3mf_overrides(
                source,
                destination,
                {"wall_loops", "sparse_infill_density"},
            )
            self.assertEqual(removed, 2)
            self.assertEqual(h2d.sha256_file(source), original_hash)
            with zipfile.ZipFile(source) as before, zipfile.ZipFile(destination) as after:
                self.assertEqual(
                    before.read("Metadata/thumbnail.png"),
                    after.read("Metadata/thumbnail.png"),
                )
                sanitized = after.read("Metadata/model_settings.config")
            root = ET.fromstring(sanitized)
            object_node = root.find("object")
            object_keys = {
                element.get("key") for element in object_node.iter("metadata")
            }
            self.assertNotIn("wall_loops", object_keys)
            self.assertNotIn("sparse_infill_density", object_keys)
            self.assertIn("paint_color", object_keys)

    def test_empty_sanitizer_key_set_copies_byte_for_byte(self):
        with tempfile.TemporaryDirectory() as raw:
            source = Path(raw) / "source.3mf"
            destination = Path(raw) / "copy.3mf"
            write_zip(source, input_entries(model_settings=self.XML))
            self.assertEqual(h2d.sanitize_3mf_overrides(source, destination, set()), 0)
            self.assertEqual(source.read_bytes(), destination.read_bytes())


class CopyModeTests(unittest.TestCase):
    @staticmethod
    def args(**updates):
        values = {
            "plate": 0,
            "copies": 1,
            "project_only": False,
            "arrange": None,
            "orient": False,
        }
        values.update(updates)
        return types.SimpleNamespace(**values)

    def test_stl_repetitions_require_project_conversion(self):
        with self.assertRaisesRegex(h2d.PrepError, "cannot safely repeat raw STL"):
            h2d.slice_plate_for(self.args(copies=2), h2d.InputInfo(kind="stl"))

    def test_3mf_repetitions_require_specific_plate(self):
        info = h2d.InputInfo(
            kind="3mf", plate_instances={1: 1, 2: 1}, has_object_extruder=True
        )
        with self.assertRaisesRegex(h2d.PrepError, "select one populated plate"):
            h2d.slice_plate_for(self.args(copies=2), info)
        self.assertEqual(
            h2d.slice_plate_for(self.args(copies=2, plate=2), info),
            2,
        )

    def test_repetitions_reject_project_only_and_no_arrange(self):
        with self.assertRaisesRegex(h2d.PrepError, "project-only"):
            h2d.slice_plate_for(
                self.args(copies=2, project_only=True), h2d.InputInfo(kind="stl")
            )
        with self.assertRaisesRegex(h2d.PrepError, "requires arrangement"):
            h2d.slice_plate_for(
                self.args(copies=2, arrange=False),
                h2d.InputInfo(
                    kind="3mf", plate_instances={1: 1}, has_object_extruder=True
                ),
            )

    def test_empty_plate_handling(self):
        info = h2d.InputInfo(kind="3mf", plate_instances={1: 2, 2: 0})
        self.assertEqual(h2d.slice_plate_for(self.args(), info), 1)
        with self.assertRaisesRegex(h2d.PrepError, "empty"):
            h2d.slice_plate_for(self.args(plate=2), info)

    def test_cli_orient_is_safely_blocked(self):
        with self.assertRaisesRegex(h2d.PrepError, "malformed 3MF XML"):
            h2d.slice_plate_for(
                self.args(orient=True), h2d.InputInfo(kind="stl")
            )


class OutputVerificationTests(unittest.TestCase):
    def _write(self, path: Path, **kwargs) -> None:
        write_zip(path, output_entries(**kwargs))

    def test_valid_project_and_sliced_opc_fixtures_pass(self):
        with tempfile.TemporaryDirectory() as raw:
            project = Path(raw) / "project.3mf"
            sliced = Path(raw) / "sliced.gcode.3mf"
            self._write(project)
            self._write(sliced, sliced=True)
            project_info = verify_fixture(project)
            sliced_info = verify_fixture(sliced, sliced=True)
            self.assertEqual(project_info.plates, 0)
            self.assertEqual(sliced_info.plates, 1)
            self.assertGreater(sliced_info.gcode_bytes, 0)

    def test_exact_filament_slot_order_count_and_multiplicity_are_required(self):
        bad_ids = (
            [FILAMENT_NAMES[0], FILAMENT_NAMES[0]],
            list(reversed(FILAMENT_NAMES)),
            [FILAMENT_NAMES[0]],
        )
        with tempfile.TemporaryDirectory() as raw:
            for index, ids in enumerate(bad_ids):
                with self.subTest(ids=ids):
                    path = Path(raw) / f"materials-{index}.3mf"
                    self._write(path, settings_update={"filament_settings_id": ids})
                    with self.assertRaisesRegex(h2d.PrepError, "slot order/count"):
                        verify_fixture(path)

    def test_logical_maps_require_exact_slot_count_and_values(self):
        for key in ("filament_map", "filament_map_2", "filament_nozzle_map"):
            for value in (["1"], ["1", "0"], ["1", "1", "1"]):
                with self.subTest(key=key, value=value), tempfile.TemporaryDirectory() as raw:
                    path = Path(raw) / "map.3mf"
                    self._write(path, settings_update={key: value})
                    with self.assertRaisesRegex(h2d.PrepError, "logical filament map"):
                        verify_fixture(path)

    def test_nozzle_array_must_be_exactly_two_selected_nozzles(self):
        values = ([], ["0.4"], ["0.4", "0.6"], ["0.4"] * 3)
        with tempfile.TemporaryDirectory() as raw:
            for index, value in enumerate(values):
                with self.subTest(value=value):
                    path = Path(raw) / f"nozzle-{index}.3mf"
                    self._write(path, settings_update={"nozzle_diameter": value})
                    with self.assertRaisesRegex(h2d.PrepError, "nozzle configuration"):
                        verify_fixture(path)

    def test_h2d_geometry_and_physical_mapping_are_exact(self):
        mutations = (
            {"printable_height": "326"},
            {"physical_extruder_map": ["0", "1"]},
            {"printable_area": ["0x0", "1x1"]},
            {"extruder_printable_area": ["0x0,1x1"]},
            {"extruder_printable_height": ["325"]},
        )
        with tempfile.TemporaryDirectory() as raw:
            for index, update in enumerate(mutations):
                with self.subTest(update=update):
                    path = Path(raw) / f"geometry-{index}.3mf"
                    self._write(path, settings_update=update)
                    with self.assertRaises(h2d.PrepError):
                        verify_fixture(path)

    def test_missing_or_invalid_core_opc_entries_are_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            for index, missing in enumerate(
                ("[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model")
            ):
                with self.subTest(missing=missing):
                    path = Path(raw) / f"missing-{index}.3mf"
                    entries = output_entries()
                    entries.pop(missing)
                    write_zip(path, entries)
                    with self.assertRaisesRegex(h2d.PrepError, "missing required 3MF"):
                        verify_fixture(path)

            invalid_cases = (
                ("[Content_Types].xml", b"<Types/>"),
                ("_rels/.rels", b"<Relationships/>"),
                (
                    "3D/3dmodel.model",
                    b"<model xmlns='urn:not-3mf'><resources/></model>",
                ),
            )
            for index, (name, bad_data) in enumerate(invalid_cases):
                with self.subTest(invalid=name):
                    path = Path(raw) / f"invalid-{index}.3mf"
                    entries = output_entries()
                    entries[name] = bad_data
                    write_zip(path, entries)
                    with self.assertRaises(h2d.PrepError):
                        verify_fixture(path)

    def test_matching_md5_and_h2d_text_do_not_make_fake_gcode_printable(self):
        fake = b"""; HEADER_BLOCK_START
; BambuStudio 2.7.1.62
; total layer number: 1
; HEADER_BLOCK_END
; CONFIG_BLOCK_START
; printer_model = Bambu Lab H2D
; CONFIG_BLOCK_END
; EXECUTABLE_BLOCK_START
;===== machine: H2D fake =====
; EXECUTABLE_BLOCK_END
"""
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "fake.gcode.3mf"
            self._write(path, sliced=True, gcode=fake)
            with self.assertRaises(h2d.PrepError):
                verify_fixture(path, sliced=True)

    def test_gcode_requires_xy_deposition_after_layer_start(self):
        fake = valid_gcode().replace(b"G1 X1 Y1 E0.5", b"G1 E0.5")
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "extrusion-only.gcode.3mf"
            self._write(path, sliced=True, gcode=fake)
            with self.assertRaisesRegex(h2d.PrepError, "complete printable"):
                verify_fixture(path, sliced=True)

    def test_gcode_machine_phases_must_be_ordered(self):
        normal = b""";===== machine: H2D fixture =====
M104 S220
M140 S55
M109 S220
M190 S55
; MACHINE_START_GCODE_END
; CHANGE_LAYER
G1 X1 Y1 E0.5
; MACHINE_END_GCODE_START
;========== H2D end fixture ==========
M140 S0
M104 S0
M18"""
        reversed_phases = b"""; MACHINE_END_GCODE_START
;========== H2D end fixture ==========
M140 S0
M104 S0
M18
; CHANGE_LAYER
G1 X1 Y1 E0.5
; MACHINE_START_GCODE_END
;===== machine: H2D fixture =====
M104 S220
M140 S55
M109 S220
M190 S55"""
        fake = valid_gcode().replace(normal, reversed_phases)
        self.assertNotEqual(fake, valid_gcode())
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "reversed.gcode.3mf"
            self._write(path, sliced=True, gcode=fake)
            with self.assertRaisesRegex(h2d.PrepError, "complete printable"):
                verify_fixture(path, sliced=True)

    def test_gcode_temperatures_cannot_exceed_h2d_hardware_limits(self):
        cases = (
            (b"M104 S220", b"M104 S351", b""),
            (b"M140 S55", b"M140 S121", b""),
            (b"M190 S55", b"M190 S55", b"\nM141 S66"),
        )
        with tempfile.TemporaryDirectory() as raw:
            for index, (old, unsafe, addition) in enumerate(cases):
                with self.subTest(command=unsafe):
                    payload = valid_gcode().replace(old, unsafe + addition, 1)
                    path = Path(raw) / f"temperature-{index}.gcode.3mf"
                    self._write(path, sliced=True, gcode=payload)
                    with self.assertRaisesRegex(h2d.PrepError, "temperature exceeds"):
                        verify_fixture(path, sliced=True)

    def test_gcode_rejects_oversized_complete_line(self):
        oversized = b";" + b"x" * h2d.MAX_GCODE_LINE + b"\n"
        payload = valid_gcode().replace(
            b"; CONFIG_BLOCK_END\n", oversized + b"; CONFIG_BLOCK_END\n"
        )
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "oversized-line.gcode.3mf"
            self._write(path, sliced=True, gcode=payload)
            with self.assertRaisesRegex(h2d.PrepError, "unreasonable line"):
                verify_fixture(path, sliced=True)

    def test_forbidden_object_override_is_rejected(self):
        model_settings = b"""<config><object id='1'>
<metadata key='wall_loops' value='3'/></object></config>"""
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "override.3mf"
            self._write(path, model_settings=model_settings)
            with self.assertRaisesRegex(h2d.PrepError, "per-object overrides"):
                verify_fixture(path, forbidden={"wall_loops"})

    def test_same_key_at_plate_scope_is_not_an_object_override(self):
        model_settings = b"""<config>
<plate><metadata key='wall_loops' value='77'/></plate>
<object id='1'><metadata key='name' value='fixture'/></object></config>"""
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "plate-setting.3mf"
            self._write(path, model_settings=model_settings)
            verify_fixture(path, forbidden={"wall_loops"})

    def test_requested_copy_count_is_verified(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "copies.gcode.3mf"
            self._write(path, sliced=True)
            with self.assertRaisesRegex(h2d.PrepError, "copy count"):
                h2d.verify_output(
                    path,
                    True,
                    "0.4",
                    PROCESS_NAME,
                    FILAMENT_NAMES,
                    BED,
                    PROCESS_CONFIG,
                    FILAMENT_CONFIGS,
                    (),
                    (1, 2),
                )


class InstallOutputTests(unittest.TestCase):
    def test_symlink_source_is_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            target = Path(raw) / "target"
            source = Path(raw) / "source"
            destination = Path(raw) / "destination"
            target.write_bytes(b"new")
            source.symlink_to(target)
            with self.assertRaisesRegex(h2d.PrepError, "regular file"):
                h2d.install_output(source, destination, False)
            self.assertFalse(destination.exists())

    def test_no_clobber_leaves_existing_destination_unchanged(self):
        with tempfile.TemporaryDirectory() as raw:
            source = Path(raw) / "source"
            destination = Path(raw) / "destination"
            source.write_bytes(b"new")
            destination.write_bytes(b"old")
            with self.assertRaisesRegex(h2d.PrepError, "already exists"):
                h2d.install_output(source, destination, False)
            self.assertEqual(destination.read_bytes(), b"old")
            self.assertEqual(source.read_bytes(), b"new")

    def test_no_clobber_installs_when_destination_is_absent(self):
        with tempfile.TemporaryDirectory() as raw:
            source = Path(raw) / "source"
            destination = Path(raw) / "destination"
            source.write_bytes(b"new")
            h2d.install_output(source, destination, False)
            self.assertEqual(destination.read_bytes(), b"new")

    def test_force_replaces_existing_destination(self):
        with tempfile.TemporaryDirectory() as raw:
            source = Path(raw) / "source"
            destination = Path(raw) / "destination"
            source.write_bytes(b"new")
            destination.write_bytes(b"old")
            h2d.install_output(source, destination, True)
            self.assertEqual(destination.read_bytes(), b"new")
            self.assertFalse(source.exists())

    def test_racing_creator_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as raw:
            source = Path(raw) / "source"
            destination = Path(raw) / "destination"
            source.write_bytes(b"new")

            def race(*_args, **_kwargs):
                destination.write_bytes(b"racer")
                raise FileExistsError(destination)

            with mock.patch.object(h2d.os, "link", side_effect=race):
                with self.assertRaisesRegex(h2d.PrepError, "already exists"):
                    h2d.install_output(source, destination, False)
            self.assertEqual(destination.read_bytes(), b"racer")


if __name__ == "__main__":
    unittest.main()
