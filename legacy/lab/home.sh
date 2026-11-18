#!/bin/sh
# Return to Mika's personal-assistant screen from anywhere inside the app (sidebar > settings > personal assistant).
cd /root/superline-legacy
python3 ui.py tap "打开侧栏" >/dev/null 2>&1 || python3 ui.py tap "菜单" >/dev/null 2>&1
sleep 1.2
python3 ui.py tap "设置" >/dev/null; sleep 1.5
python3 ui.py tap "个人助手" >/dev/null; sleep 2
python3 ui.py texts | grep -c "打开侧栏"
