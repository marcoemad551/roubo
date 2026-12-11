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
3. اللينك الحالي متحطوط بالفعل في `lib/main.dart`:

```dart
const String kBaseUrl = "https://roubo-api-m6hw.onrender.com";
```

لو عملت سيرفس جديد على Render، هات اللينك اللي بيطلع في آخر الـdeploy log
(مش الاسم اللي انت اختارته، لأن الأسماء بتتكرر فبيتضاف ليها لاحقة) وحدّث السطر ده.

## بناء الـAPK

أي push على `main` بيغيّر حاجة في التطبيق (`lib/`، `assets/`، `pubspec.yaml`،
`AndroidManifest.xml`، `tools/`، الـworkflow نفسه) بيبني الـAPK وينشره في Release
جديد. أي push تاني (README، `backend/`، `render.yaml`) مش بيبني ولا بيلمس
ملف التحميل. تقدر كمان تشغّله يدويًا من تبويب Actions.

لينك التحميل الثابت (دايمًا آخر إصدار):

`https://github.com/marcoemad551/roubo/releases/latest/download/ROUBO.apk`

### الترقيم والتوقيع

- `versionCode` = رقم تشغيل الـworkflow + 1000، و`versionName` = `1.0.<رقم التشغيل>`.
  الاتنين بيزيدوا مع كل بناء، فكل إصدار جديد بيتسطّب فوق القديم من غير مشاكل.
- الـAPK بيتوقّع بمفتاح إصدار ثابت (مش مفتاح الـdebug) من غير ما المفتاح يبقى في
  الريبو: المفتاح متخزّن في GitHub Actions secrets باسم `ANDROID_KEYSTORE_BASE64`
  (الملف نفسه base64) ومعاه `ANDROID_KEYSTORE_PASSWORD`، `ANDROID_KEY_PASSWORD`،
  `ANDROID_KEY_ALIAS`. الـworkflow بيفكّه، بيكتب `android/key.properties`،
  وسكريبت `tools/apply_signing.py` بيوصّل الإعدادات دي ببناء الـrelease.
- الـworkflow بيتحقق بـ`apksigner` إن البصمة بتاعة التوقيع هي بصمة مفتاح الإصدار،
  وإن `versionCode` اللي في الملف هو اللي متوقّع، وبيفشل لو حاجة منهم غلط.

**ملاحظة مهمة للمرة الواحدة:** الإصدار الأول (`v1.0.0`) كان متوقّع بمفتاح
الـdebug. الأندرويد مش بيسمح بتحديث تطبيق متوقّع بمفتاح مختلف، فأول مرة بس
لازم تمسح التطبيق القديم من التليفون وتسطّب الإصدار الجديد. من بعد كده كل
التحديثات بتتسطّب عادي وبياناتك بتفضل زي ما هي. الإصدار القديم لسه موجود في
Releases كمرجع لو احتجناه.

## ملاحظات

- السيرفر المجاني بينام بعد 15 دقيقة سكون، فأول طلب بعدها بياخد لحد ~50 ثانية.
- تيك توك وانستجرام بيغيّروا حاجاتهم كل فترة؛ حدّث `yt-dlp` في `backend/requirements.txt`
  وأعد النشر لو حاجة بقت بتفشل.
- فيديوهات يوتيوب محتاجة كوكيز حساب (يوتيوب بيطلب تسجيل دخول من IP السيرفرات)،
  عشان كده التطبيق مش بيوعد بيها.
- لو عايز انستجرام للحسابات اللي محتاجة تسجيل دخول، ضيف Environment Variable اسمه
  `COOKIES_TXT` فيه محتوى ملف كوكيز بصيغة Netscape.
