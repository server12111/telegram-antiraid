import sys

if __name__ == "__main__":
    if not (3, 12) <= sys.version_info[:2] < (3, 15):
        raise SystemExit("AntiRaid требует Python 3.12–3.14.")

    from app.__main__ import main

    main()
