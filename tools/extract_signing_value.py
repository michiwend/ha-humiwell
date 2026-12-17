#!/usr/bin/env python3
"""Print the Air+ cloud signing value from your own copy of the Philips Air+ Android app.

The Air+ cloud signs every request with a value built into the app (the same for every
user of an app version). Download the app's APK (or .apkm/.xapk bundle) for
com.philips.ph.homecare, then:

    python3 tools/extract_signing_value.py Philips_Air.apk

and paste the printed value into the integration's setup. Standard library only.

Adapted from https://github.com/Yooork/HA_Philips_Air_Plus (MIT); its license is in
custom_components/humiwell/airplus.py.
"""

import io
import re
import sys
import zipfile

PATTERN = re.compile(rb"a_[0-9a-f]{32}")


def extract(path: str) -> str:
    hits: set[str] = set()

    def scan(zf: zipfile.ZipFile):
        for name in zf.namelist():
            if name.endswith(".dex"):
                hits.update(m.decode() for m in PATTERN.findall(zf.read(name)))
            elif name.endswith(".apk"):
                try:
                    with zipfile.ZipFile(io.BytesIO(zf.read(name))) as inner:
                        scan(inner)
                except zipfile.BadZipFile:
                    pass

    with zipfile.ZipFile(path) as zf:
        scan(zf)
    if len(hits) != 1:
        sys.exit(f"Expected exactly one signing value, found {len(hits)}. "
                 "Use the Philips Air+ app (com.philips.ph.homecare).")
    return hits.pop()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    print(extract(sys.argv[1]))
