#!/bin/bash
# 纯命令行构建 APK（aapt2 -> javac -> d8 -> zipalign -> apksigner），无需 Gradle
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"                          # 项目根目录（本脚本位于 android/ 下）
SDK="${ANDROID_HOME:-$LOCALAPPDATA/Android/Sdk}"
BT="$SDK/build-tools/37.0.0"
PLATFORM="$SDK/platforms/android-36/android.jar"
PROJ="$ROOT/android"
OUT="$PROJ/build"
JAVAC="${JAVAC:-javac}"
KEYTOOL="${KEYTOOL:-keytool}"
mkdir -p "$OUT/res" "$OUT/gen" "$OUT/classes" "$OUT/dex"

echo "== 1. aapt2 compile =="
"$BT/aapt2.exe" compile --dir "$PROJ/res" -o "$OUT/res.zip"

echo "== 2. aapt2 link =="
"$BT/aapt2.exe" link \
  -I "$PLATFORM" \
  --manifest "$PROJ/AndroidManifest.xml" \
  --java "$OUT/gen" \
  --extra-packages com.phonehost.remote \
  -o "$OUT/base.apk" \
  "$OUT/res.zip"

echo "== 3. javac =="
"$JAVAC" --release 11 -encoding UTF-8 \
  -classpath "$PLATFORM" \
  -d "$OUT/classes" \
  $(find "$PROJ/src" "$OUT/gen" -name "*.java")

echo "== 4. d8 =="
java -cp "$BT/lib/d8.jar" com.android.tools.r8.D8 \
  --release --lib "$PLATFORM" \
  --output "$OUT/dex" \
  $(find "$OUT/classes" -name "*.class")

echo "== 5. add dex + zipalign =="
PY="${PYTHON:-python}"
"$PY" - "$OUT/base.apk" "$OUT/dex/classes.dex" "$OUT/unaligned.apk" <<'PYEOF'
import sys, zipfile, shutil
base, dex, out = sys.argv[1], sys.argv[2], sys.argv[3]
shutil.copyfile(base, out)
with zipfile.ZipFile(out, "a", zipfile.ZIP_DEFLATED) as z:
    z.write(dex, "classes.dex")
print("dex added")
PYEOF
"$BT/zipalign.exe" -f 4 "$OUT/unaligned.apk" "$OUT/aligned.apk"

echo "== 6. keystore =="
KS="${PHONEHOST_KEYSTORE:-$PROJ/phonehost.keystore}"
KS_ALIAS="${PHONEHOST_KS_ALIAS:-phonehost}"
KS_PASS="${PHONEHOST_KS_PASS:?请先设置环境变量 PHONEHOST_KS_PASS（密钥库口令，勿提交到仓库）}"
if [ ! -f "$KS" ]; then
  "$KEYTOOL" -genkeypair -v \
    -keystore "$KS" -alias phonehost -keyalg RSA -keysize 2048 -validity 10000 \
    -storepass "$KS_PASS" -keypass "$KS_PASS" \
    -dname "CN=PhoneHost, OU=Dev, O=PhoneHost, L=Local, ST=Local, C=CN" 2>&1 | tail -2
fi

echo "== 7. apksigner =="
"$BT/apksigner.bat" sign \
  --ks "$KS" --ks-pass pass:"$KS_PASS" --key-pass pass:"$KS_PASS" \
  --ks-key-alias "$KS_ALIAS" \
  --out "$ROOT/android/手机控制电脑.apk" \
  "$OUT/aligned.apk"

echo "== 8. verify =="
"$BT/apksigner.bat" verify --verbose "$ROOT/android/手机控制电脑.apk" 2>&1 | head -8
ls -la "$ROOT/android/手机控制电脑.apk"
