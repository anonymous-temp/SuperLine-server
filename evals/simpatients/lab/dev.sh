#!/bin/bash
# Device side of the simulated-patient evaluation: drives the SuperLine app on the lab's Android (user side).
# The app's token is used inside this script only (account deletion, account digest); it is never printed.
A="/opt/android-sdk/platform-tools/adb -s 127.0.0.1:5555"
P=com.superline.mobile
D=/data/data/$P
BASE=${SUPERLINE_BASE:-https://82.156.128.153:9334}
bearer() { $A exec-out su 0 cat $D/shared_prefs/superline-device.xml 2>/dev/null | sed -n 's/.*name="bearer">\([^<]*\)<.*/\1/p'; }
case "$1" in
  store)   # the personal chat's stored state (JSON)
    $A exec-out su 0 cat $D/files/personal/main-v1.json ;;
  digest)  # sha256 of the token: the server's lookup key for this account, not a credential
    T=$(bearer); [ -n "$T" ] && printf '%s' "$T" | sha256sum | cut -d' ' -f1 ;;
  delete)  # delete this account through the product's own route
    T=$(bearer); [ -z "$T" ] && { echo no-account; exit 0; }
    curl -sS -m 30 -o /dev/null -w '%{http_code}\n' -X POST "$BASE/app/v1/account/delete" \
      -H "Authorization: Bearer $T" -H 'Content-Type: application/json' -d '{"confirm": true}' ;;
  fresh)   # a new account: clear the app, walk the first-run pages, start the phone helper
    $A shell pm clear $P >/dev/null
    # Conversations share no state: the alarms, contacts and calendar an earlier one left on the phone are removed.
    for other in com.android.deskclock com.android.providers.contacts com.android.providers.calendar; do
      $A shell pm clear $other >/dev/null
    done
    $A shell pm grant $P android.permission.POST_NOTIFICATIONS 2>/dev/null
    $A shell settings put secure enabled_accessibility_services $P/com.wangzan101.mika.a11y.MikaAccessibilityService
    $A shell settings put secure accessibility_enabled 1
    $A shell am start -n $P/com.wangzan101.mika.ui.MainActivity >/dev/null; sleep 6
    $A shell input tap 190 1800; sleep 1; $A shell input tap 540 1960; sleep 8   # agree, 开始使用
    $A shell sh /sdcard/Android/data/$P/files/usb-start.sh >/dev/null 2>&1; sleep 5
    $A shell input tap 540 2024; sleep 4                                            # 手机操作 › 开始使用
    $A exec-out su 0 cat $D/files/personal/main-v1.json 2>/dev/null | grep -q '"greetingShown":true' && echo ready || echo not-ready ;;
  send)    # type $2 (base64 of the text) into the chat and send it; prints sent | not-typed
    $A shell input tap 540 2114; sleep 1.2          # the composer, collapsed
    $A shell input tap 300 1860; sleep 0.8          # its text field once it has opened
    $A shell am broadcast -a ADB_CLEAR_TEXT >/dev/null
    $A shell am broadcast -a ADB_INPUT_B64 --es msg "$2" >/dev/null; sleep 1.5
    # The send button (a blue disc) exists only when the field holds text, and moves with the keyboard bar: find it.
    $A exec-out screencap -p > /tmp/simeval-send.png
    XY=$(python3 - <<'PY'
from PIL import Image
im = Image.open('/tmp/simeval-send.png').convert('RGB')
xs, ys = [], []
for y in range(1700, min(im.height, 2260), 4):
    for x in range(860, 1060, 4):
        r, g, b = im.getpixel((x, y))
        if b > 215 and r < 70 and 80 < g < 170:
            xs.append(x); ys.append(y)
print(f"{sum(xs)//len(xs)} {sum(ys)//len(ys)}" if len(xs) > 40 else "")
PY
)
    if [ -z "$XY" ]; then
      mkdir -p /root/superline/simeval/shots; cp /tmp/simeval-send.png /root/superline/simeval/shots/not-typed-$(date +%H%M%S).png
      # The app may have opened a task's own page (a task that needs the person): go back to the chat for the retry.
      $A shell input keyevent 4; sleep 1
      $A shell am start -n $P/com.wangzan101.mika.ui.MainActivity >/dev/null
      echo not-typed
    else $A shell input tap $XY; echo sent; fi ;;
  shot)    # screenshot to $2 (jpg, half size)
    $A exec-out screencap -p > /tmp/simeval-shot.png
    python3 -c "import sys; from PIL import Image; im=Image.open('/tmp/simeval-shot.png').convert('RGB'); im.thumbnail((540,1170)); im.save(sys.argv[1], quality=60)" "$2" ;;
  contacts)        # phone numbers in the phone's address book, digits only
    $A shell content query --uri content://com.android.contacts/data/phones --projection data1 2>/dev/null | tr -cd '0-9\n' ;;
  contacts-clear)  # empty the address book (the lab phone holds test contacts only)
    $A shell pm clear com.android.providers.contacts >/dev/null ;;
  version) # the installed app's version name
    $A shell dumpsys package $P | sed -n 's/.*versionName=\([^ ]*\).*/\1/p' | head -1 ;;
  front)   # bring the app back to the front
    $A shell am start -n $P/com.wangzan101.mika.ui.MainActivity >/dev/null ;;
  restore) # put the saved bench account back (tar made before the evaluation)
    $A shell am force-stop $P; $A push "$2" /data/local/tmp/sl-restore.tgz >/dev/null
    $A shell "su 0 sh -c 'cd /data/data && U=\$(stat -c %U $P) && rm -rf $P/files $P/shared_prefs $P/databases && tar -xzf /data/local/tmp/sl-restore.tgz && chown -R \$U:\$U $P && restorecon -R $P && rm -f /data/local/tmp/sl-restore.tgz && echo restored'" ;;
  *) echo "usage: dev.sh store|digest|delete|fresh|send B64|shot FILE|contacts|contacts-clear|version|front|restore TGZ"; exit 2 ;;
esac
