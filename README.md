# H2D Print Prep

`h2d_prepare.py` converts an STL or an unsliced model/project 3MF into a
verified Bambu Lab H2D project or sliced G-code 3MF. It uses Bambu Studio's
installed official profiles rather than maintaining separate temperature or
printer-limit tables. Standard 3MF material groups, Bambu logical filament
slots, painted faces, multi-part models, and multi-plate projects are supported.

The default `quality` mode is the official **0.16 mm Balanced Quality** profile
for the stock 0.4 mm nozzle. That profile uses 0.16 mm layers, 60 mm/s outer
walls, 150 mm/s inner walls, 2000 mm/s2 outer-wall acceleration, and gyroid
infill. Material temperatures, cooling, flow ratio, and volumetric limits come
from the exact filament profile selected at runtime.

## Quick start

No Python packages are required. Python 3 and Bambu Studio must be installed;
the script will find a matching Bambu Studio AppImage in `~/Downloads`, or you
can provide `--bambu-studio PATH`. It has been integration-tested with Bambu
Studio 2.7.1.62. Bambu Studio is still the slicing engine: this program safely
selects and flattens its profiles, invokes its documented CLI, and verifies the
result. The command structure follows Bambu Lab's
[official CLI manual](https://github.com/bambulab/BambuStudio/wiki/Command-Line-Usage).

```bash
cd /home/bhanu/h2d-print-prep

# Generic PLA, better-quality H2D defaults
./h2d_prepare.py model.stl --material pla

# Generic PETG
./h2d_prepare.py model.3mf --material petg

# Bambu PLA Matte and two copies on an existing Bambu-project plate 1
./h2d_prepare.py model.3mf --material bambu-pla-matte --copies 2 --plate 1

# Official strength profile; reset an imported 3MF's old walls/infill first
./h2d_prepare.py model.3mf --material pla --quality strength \
  --no-preserve-structure

# Explicit manual structural overrides
./h2d_prepare.py model.stl --material petg --wall-loops 3 --infill 22

# Validate the selection without creating or slicing anything
./h2d_prepare.py model.3mf --material pla --dry-run
```

By default the output is written beside the input and ends in
`.gcode.3mf`. The script refuses to overwrite an existing output unless
`--force` is supplied.

## Profiles and materials

List every current official choice installed by Bambu Studio:

```bash
./h2d_prepare.py --list-qualities --nozzle 0.4
./h2d_prepare.py --list-materials --nozzle 0.4
./h2d_prepare.py --list-materials --nozzle 0.4 --filter PETG
```

Common aliases include `pla`, `petg`, `petg-hf`, `abs`, `asa`, `pc`, `tpu`,
`tpu-ams`, `pa`, `pla-cf`, `petg-cf`, `pa-cf`, `bambu-pla`,
`bambu-pla-matte`, and `bambu-petg-hf`. An exact profile name from the listing
also works.

Build-plate aliases are `textured` (default), `smooth`/`high-temp`,
`engineering`, and `supertack`. The script rejects `Cool Plate`, which the
installed official H2D model profile marks as unsupported. It also rejects a
material/plate pairing when the selected official filament profile has no
positive temperature for that plate.

Quality aliases by nozzle:

| Nozzle | Useful aliases |
|---|---|
| 0.2 mm | `quality`, `extra-fine`, `standard`, `balanced` |
| 0.4 mm | `extra-fine`, `fine`, `quality`, `strength`, `standard`, `draft` |
| 0.6 mm | `quality`, `strength`, `standard` |
| 0.8 mm | `quality`, `strength`, `standard` |

For a multi-material 3MF, repeat `--material` once per logical filament slot.
Supplying one material deliberately applies that material profile to all slots
while preserving the model's colour assignments. Slot count and order are
verified exactly in both the project and sliced G-code.

## Geometry-dependent controls

A slicer cannot safely infer every model's intended face, loads, clearances, or
support strategy. The defaults therefore behave conservatively:

- STL files are placed on the bed and arranged, but are not auto-oriented.
- Project 3MF placement is preserved.
- Normal 3MF quality conversions preserve the designer's walls, infill, brim,
  and support settings while replacing printer, material, layer-height, speed,
  and acceleration settings.
- A strength process uses its official structural defaults unless
  `--preserve-structure` is explicitly supplied.
- Support handling is independent of structural preservation. Imported support
  choices remain in place by default, including in strength mode; use
  `--supports off` or `--supports auto` to replace them.
- `--no-preserve-structure` and explicit wall/infill/shell options remove
  conflicting object- and part-level overrides from a temporary copy before
  slicing. `--supports off/auto` does the same for embedded support overrides.
- Supports stay off for STL unless `--supports auto` is requested.
- `--arrange` is an opt-in control for changing model placement. CLI
  auto-orientation is deliberately blocked because Bambu Studio 2.7 can export
  malformed 3MF XML after that operation; orient safely in the Studio GUI.
- `--copies N` arranges and verifies copies on one selected plate, but Bambu
  Studio's CLI only handles this reliably for an existing Bambu Studio project
  that already has populated plate metadata and explicit object-extruder
  assignments. Raw STL, generic 3MF, and project-only output made from them are
  rejected for this mode. Copies are unavailable together with `--project-only`.
- Empty project plates are detected. If exactly one plate is populated it is
  selected automatically; otherwise use `--plate N` so Studio is never asked
  to slice an empty plate.

Open and inspect the output in Bambu Studio before printing, especially the
first layer, support coverage, clearances, and selected build plate.

## Safety and verification

The script:

1. Rejects corrupt archives, traversal/ambiguous ZIP paths, encrypted or linked
   entries, unsupported compression and XML DTDs, expansion hazards,
   unsupported input types, and already-sliced G-code 3MF files.
2. Recursively flattens Bambu's `inherits` and `include` chains. The installed
   profile JSON files are fragments and are unsafe to pass directly to the CLI.
3. Requires the material to be explicit; a filename cannot prove what spool is
   loaded.
4. Requires confirmation via `--allow-custom-gcode` when an imported project
   contains custom/per-layer G-code metadata.
5. Slices through Bambu Studio without using a shell.
6. Requires Studio's `result.json` to report success.
7. Reopens the output and verifies the OPC/3MF model and build item, H2D model,
   exact 325 mm geometry, both nozzle entries, physical/logical extruder maps,
   process, ordered material slots, plate, temperatures, and critical quality
   and strength settings.
8. For sliced output, cross-checks every plate's G-code, JSON, MD5, slice-info,
   model-settings and relationship entries. It streams each toolpath and
   requires Bambu header/config/executable blocks, exact H2D configuration,
   bounded heating and wait commands, layer counts, real XY deposition, ordered
   H2D start/end phases, and shutdown commands. Requested project-copy counts
   are also checked against the resulting plate instances.
9. Slices a private, re-inspected, hash-checked snapshot; hashes the original
   again before installation; and atomically installs the verified result
   without a late overwrite race.

High-temperature or filled materials still require the correct physical plate,
nozzle, dry filament, ventilation, and printer setup. A compatible slicer
profile is not a substitute for those checks.

## Project-only output

Use `--project-only` to create an H2D-compatible project 3MF without embedded
G-code:

```bash
./h2d_prepare.py model.stl --material pla --project-only
```

The tool intentionally does not send files to the printer. AMS tray selection
(for example, A2) is done in Bambu Studio's print dialog after slicing; it is
not the same as H2D nozzle/extruder mapping.

An already-sliced `.gcode.3mf` is intentionally rejected because changing its
JSON metadata would not change its existing toolpath. Start from the STL or
unsliced model/project 3MF so Bambu Studio can generate new H2D G-code.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The 57-test suite covers profile flattening, material-slot discovery, unsafe
archives, object-override sanitization, exact H2D geometry/mapping, output OPC
structure, real-toolpath checks, and atomic no-overwrite behavior. Integration
checks also sliced a PLA STL, a PETG multi-plate project with explicit strength
overrides, and arranged copies from an existing Bambu project, then verified
their internal G-code and MD5 entries. Painted-face annotations were counted
before and after a project conversion to confirm preservation.
