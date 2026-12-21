# Builds bnglink_blender.zip for Blender's Add-ons > Install from Disk.
# The shared bnglink and bngusd packages are bundled next to the add-on modules.

import sys
import zipfile
from pathlib import Path

# Must not be 'bnglink', which would shadow the shared package
ADDON_NAME = 'bnglink_blender'
SHARED_PACKAGES = ('bnglink', 'bngusd')
# Development scripts that only run from the source tree
EXCLUDED = {'bench.py', 'package_addon.py'}

blender_dir = Path(__file__).resolve().parent
root_dir = blender_dir.parent
sys.path.insert(0, str(root_dir / 'packaging'))
from build import parse_version, run_packager_cli, stamp_settings, stamp_text


def stamped_init(version):
    tuple_version = repr(parse_version(version, 'bl_info'))
    return stamp_text(blender_dir / '__init__.py', r"'version':\s*\([^)]*\)", f"'version': {tuple_version}")


def build(version=None, out_dir=None):
    files = {path: path.name for path in blender_dir.glob('*.py') if path.name not in EXCLUDED}
    for package in SHARED_PACKAGES:
        files.update({path: path.relative_to(root_dir).as_posix() for path in (root_dir / package).glob('*.py')})
    out = (Path(out_dir) if out_dir else Path.cwd()) / f'{ADDON_NAME}.zip'
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as archive:
        for path, name in sorted(files.items()):
            if version and name == '__init__.py':
                archive.writestr(f'{ADDON_NAME}/{name}', stamped_init(version))
            elif version and name == 'bnglink/settings.py':
                archive.writestr(f'{ADDON_NAME}/{name}', stamp_settings(path, version))
            else:
                archive.write(path, f'{ADDON_NAME}/{name}')
    print(f'Wrote {out}' + (f' (v{version})' if version else ''))
    return out


if __name__ == '__main__':
    run_packager_cli(
        'Package the BNGLink Blender add-on zip.',
        'Version stamped into bl_info (default: value in the source file)',
        build,
    )
