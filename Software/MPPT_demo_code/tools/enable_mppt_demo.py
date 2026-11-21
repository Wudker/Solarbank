#!/usr/bin/env python3
"""Safely enable the Rev.A MPPT demo in an existing STM32CubeMX CMake project.

Run from Software/Solar_bank (or anywhere; script resolves its own parent).
The script refuses to edit unexpected versions of main.c.
"""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / 'Core' / 'Src' / 'main.c'
CMAKE = ROOT / 'CMakeLists.txt'


def patch_main(source: str) -> str:
    include = '#include "mcp401x.h"'
    demo_include = '#include "mppt_demo.h"'
    if '#if MPPT_DEMO_ENABLED' in source:
        return source
    if source.count(include) != 1:
        raise RuntimeError('Unexpected main.c includes; not modifying it')
    source = source.replace(include, include + '\n' + demo_include, 1)
    start_marker = '  if (Set_Resistance_I2C(MPPT_START_RESISTANCE_OHM) != HAL_OK)'
    end_marker = '\n}\n\nstatic void set_panel(bool enable)'
    first = source.find(start_marker)
    end = source.find(end_marker, first)
    if first < 0 or end < 0 or 'INA219_Init(&ina219, &hi2c1, INA219_ADDRESS)' not in source[first:end]:
        raise RuntimeError('Original main() does not match expected firmware')
    original_body = source[first:end]
    demo_body = '''#if MPPT_DEMO_ENABLED
  /* Demo replaces only the application loop; all CubeMX init stays intact. */
  uint8_t ina_ready = INA219_Init(&ina219, &hi2c1, INA219_ADDRESS);
  startup_sequence();
  MPPT_Demo_Init(ina_ready);
  while (1)
  {
    MPPT_Demo_Task();
  }
#else
'''
    source = source[:first] + demo_body + original_body + '\n#endif' + source[end:]
    return source


def patch_cmake(source: str) -> str:
    entry = '    Core/Src/mppt_demo.c\n'
    if entry in source:
        return source
    anchor = '    Core/Src/mcp401x.c\n'
    if source.count(anchor) != 1:
        raise RuntimeError('Unexpected CMakeLists.txt; not modifying it')
    return source.replace(anchor, anchor + entry, 1)


def main() -> int:
    if not MAIN.is_file() or not CMAKE.is_file():
        print('ERROR: unpack demo files into Software/Solar_bank first', file=sys.stderr)
        return 1
    if not (ROOT / 'Core/Src/mppt_demo.c').is_file():
        print('ERROR: Core/Src/mppt_demo.c missing', file=sys.stderr)
        return 1
    original_main = MAIN.read_text(encoding='utf-8')
    original_cmake = CMAKE.read_text(encoding='utf-8')
    try:
        updated_main = patch_main(original_main)
        updated_cmake = patch_cmake(original_cmake)
    except RuntimeError as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1
    for path, previous, updated in (
        (MAIN, original_main, updated_main),
        (CMAKE, original_cmake, updated_cmake),
    ):
        if previous == updated:
            print('Already patched:', path.relative_to(ROOT))
            continue
        backup = path.with_name(path.name + '.pre-mppt-demo')
        if not backup.exists():
            backup.write_text(previous, encoding='utf-8')
        path.write_text(updated, encoding='utf-8')
        print('Patched:', path.relative_to(ROOT))
    print('Ready. Build the Debug configuration; firmware not hardware-tested.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
