"""localgen-admin: library key backup / restore and maintenance.

  localgen-admin key status            is there a key in the Keychain, and does it open the libraries?
  localgen-admin key export            print the key (hex) so you can keep it in a password manager
  localgen-admin key import [HEX]      put a backed-up key into the Keychain (reads stdin when HEX is omitted)
  localgen-admin stats                 counts and sizes per library
  localgen-admin verify [--fix]        decrypt every blob and check hashes; --fix deletes orphaned blobs
  localgen-admin purge-trash (--older-than DAYS | --all)
"""

from __future__ import annotations

import argparse
import json
import sys

from . import config
from .crypto import CryptoError, LibraryKeys, keychain_key, store_keychain_key
from .store import Store


def stores() -> dict[str, Store]:
    key = keychain_key()
    if key is None:
        sys.exit("no library key in the Keychain (localgen-admin key import)")
    return {d: Store(root, LibraryKeys(key, d)) for d, root in config.LIBRARIES.items()}


def main() -> None:
    ap = argparse.ArgumentParser(prog="localgen-admin", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("key").add_subparsers(dest="action", required=True)
    k.add_parser("status")
    k.add_parser("export")
    imp = k.add_parser("import")
    imp.add_argument("hex", nargs="?")
    imp.add_argument("--force", action="store_true", help="replace a different existing key")
    sub.add_parser("stats")
    v = sub.add_parser("verify")
    v.add_argument("--fix", action="store_true")
    pt = sub.add_parser("purge-trash")
    g = pt.add_mutually_exclusive_group(required=True)
    g.add_argument("--older-than", type=float, metavar="DAYS")
    g.add_argument("--all", action="store_true")
    a = ap.parse_args()

    try:
        if a.cmd == "key":
            key = keychain_key()
            if a.action == "status":
                if key is None:
                    print("no key in the Keychain")
                    return
                print("key present in the Keychain (localgen / library-master-key)")
                for d, s in stores().items():
                    print(f"  {d}: opens, schema v{s.schema_version}")
            elif a.action == "export":
                if key is None:
                    sys.exit("no key in the Keychain")
                print("Keep this somewhere safe (password manager). Anyone with it and the library files can read "
                      "everything.", file=sys.stderr)
                print(key.hex())
            else:
                text = (a.hex or sys.stdin.readline()).strip()
                new = bytes.fromhex(text)
                if len(new) != 32:
                    sys.exit("expected 64 hex characters")
                if key is not None and key != new and not a.force:
                    sys.exit("a different key is already in the Keychain (use --force to replace it)")
                store_keychain_key(new, replace=key is not None)
                print("imported; restart the daemon: launchctl kickstart -k gui/$(id -u)/com.carbonitex.localgen")
        elif a.cmd == "stats":
            print(json.dumps({d: s.stats() for d, s in stores().items()}, indent=1))
        elif a.cmd == "verify":
            out = {d: s.verify(fix=a.fix) for d, s in stores().items()}
            print(json.dumps(out, indent=1))
            if not all(r["ok"] for r in out.values()):
                sys.exit(1)
        elif a.cmd == "purge-trash":
            print(json.dumps({d: s.purge(older_than_days=a.older_than, everything=a.all)
                              for d, s in stores().items()}, indent=1))
    except CryptoError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
