#!/system/bin/sh
# SuperLine executor keepalive on a Wuying cloud phone. Run as root by the cloud phone's remote command channel.
# Restores what is missing (the app, its accessibility service, its phone helper) and says what it did.
P=com.superline.mobile
A=$P/com.wangzan101.mika.a11y.MikaAccessibilityService
did=""
case "$(settings get secure enabled_accessibility_services)" in
  *"$A"*) ;;
  *) settings put secure enabled_accessibility_services $A; settings put secure accessibility_enabled 1; did="$did a11y" ;;
esac
if ! pidof $P >/dev/null; then
  am start -n $P/com.wangzan101.mika.ui.MainActivity >/dev/null 2>&1; sleep 10; did="$did app"
fi
if ! pidof $P:helper >/dev/null; then
  # The app rewrites usb-start.sh with a fresh one-time code whenever its helper is gone; shell (uid 2000) must run it.
  F=/sdcard/Android/data/$P/files/usb-start.sh
  T=/data/local/tmp/sl-start.sh
  i=0; while [ $i -lt 15 ] && ! grep -q '^n=' "$F" 2>/dev/null; do sleep 2; i=$((i+1)); done
  cp "$F" $T && chmod 644 $T && CLASSPATH=/data/local/tmp/drop.dex app_process /system/bin Drop 2000 "sh $T" >/dev/null 2>&1
  rm -f $T
  sleep 3
  if pidof $P:helper >/dev/null; then did="$did helper"; else did="$did helper-failed"; fi
fi
# The executor works from its screen: SuperLine belongs in front. A person signing in to apps by hand holds this off
# with `touch /data/local/tmp/sl-hold` (it expires by itself after four hours).
H=/data/local/tmp/sl-hold
if [ -f $H ] && [ $(( $(date +%s) - $(stat -c %Y $H) )) -lt 14400 ]; then held=1; else rm -f $H; fi
if [ -z "$held" ] && ! dumpsys window displays 2>/dev/null | grep mCurrentFocus | grep -q "$P/"; then
  am start -n $P/com.wangzan101.mika.ui.MainActivity >/dev/null 2>&1; did="$did front"
fi
echo "keepalive:${did:- nothing to do}"
