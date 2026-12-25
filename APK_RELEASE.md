# انتشار نسخه جدید اپ اندروید «کتابخانه یمانی»

اپ از نسخه ۱٫۳ به بعد خودش هنگام باز شدن از سرور می‌پرسد نسخه تازه‌ای هست یا نه
(`GET /api/app-version`) و اگر بود، به کاربر پیشنهاد به‌روزرسانی می‌دهد، فایل را
دانلود می‌کند و نصب‌کننده سیستم را باز می‌کند. تغییرات سایت نیازی به نسخه جدید
اپ ندارند؛ فقط وقتی خود اپ عوض می‌شود این چرخه لازم است.

## قدم‌های انتشار نسخه تازه

1. در `~/workspace/apk-build/app/AndroidManifest.xml` مقدار `versionCode` را
   یک واحد بیشتر و `versionName` را به‌روز کن.
2. اپ را بساز: `~/workspace/apk-build/build_apk.sh <versionName>`
   (کلید امضا در `hidden_files/apk-signing/` است و هرگز نباید عوض شود،
   وگرنه نصب روی نسخه قبلی انجام نمی‌شود.)
3. فایل ساخته‌شده را با نام `yamani-library.apk` در یک ریلیز گیت‌هاب تازه
   بگذار، مثلاً: `gh release create apk-v<versionName> yamani-library.apk`
4. در `app/web.py` مقادیر `APP_VERSION` (versionCode، versionName و apkUrl
   ریلیز تازه) را به‌روز کن و کامیت و پوش کن؛ Railway خودش منتشر می‌کند.
5. بررسی کن `https://telegram-library-bot-production.up.railway.app/api/app-version`
   عددهای تازه را برمی‌گرداند و لینک apkUrl دانلود می‌شود.

از آن لحظه، هر کس اپ را باز کند پیشنهاد به‌روزرسانی می‌بیند.
