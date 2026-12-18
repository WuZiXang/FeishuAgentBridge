"""重启本目录的飞书桥：py -3.14 <飞书桥目录>\\restart_app.py。做法见 bridge/system/restart.py。"""

from __future__ import annotations

from bridge.system.restart import main

if __name__ == "__main__":
    raise SystemExit(main())
