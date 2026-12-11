# ROUBO

تطبيق أندرويد لتحميل فيديوهات تيك توك وانستجرام بالجودة الأصلية (فيديو + صوت في ملف واحد).

- `backend/` سيرفر FastAPI + yt-dlp، هو اللي بينزّل الفيديو وبيبعته للتليفون.
- `lib/main.dart` تطبيق Flutter.
- `.github/workflows/build.yml` بيبني ملف APK على GitHub Actions وينشره في Releases.
- `render.yaml` إعداد نشر السيرفر على Render (خطة مجانية).

## نشر السيرفر (Render)

1. Render → New → Blueprint → اختار الريبو ده.
2. هيقرا `render.yaml` ويظبط: root dir = `backend`، build = `pip install -r requirements.txt`،
   start = `uvicorn main:app --host 0.0.0.0 --port $PORT`.
3. بعد النشر هات اللينك (شكله `https://roubo-api.onrender.com`) وحطه في `lib/main.dart`:

```dart
const String kBaseUrl = "https://roubo-api.onrender.com";
```

## بناء الـAPK

أي push على `main` (أو تشغيل الـworkflow يدويًا من تبويب Actions) بيبني الـAPK
وينشره في Releases. لينك التحميل:

`https://github.com/<user>/<repo>/releases/latest/download/ROUBO.apk`

## ملاحظات

- السيرفر المجاني بينام بعد 15 دقيقة سكون، فأول طلب بعدها بياخد لحد ~50 ثانية.
- تيك توك وانستجرام بيغيّروا حاجاتهم كل فترة؛ حدّث `yt-dlp` في `backend/requirements.txt`
  وأعد النشر لو حاجة بقت بتفشل.
- فيديوهات يوتيوب محتاجة كوكيز حساب (يوتيوب بيطلب تسجيل دخول من IP السيرفرات)،
  عشان كده التطبيق مش بيوعد بيها.
- لو عايز انستجرام للحسابات اللي محتاجة تسجيل دخول، ضيف Environment Variable اسمه
  `COOKIES_TXT` فيه محتوى ملف كوكيز بصيغة Netscape.
