# craft-server — Craft Anything الحقيقي على الويب

خادم Python stdlib فقط يشغّل `craft-anything-cli` الأصلي نفسه
(github.com/storytold/craft-anything، MIT OR Apache-2.0، العلامات مستبعدة).

## التشغيل محليًا
```sh
python3 server.py            # PORT=8787 افتراضيًا
curl localhost:8787/health
curl -X POST localhost:8787/study -H 'Content-Type: application/json' \
     -d '{"url":"https://example.com"}'
```

## النقاط
- `GET /health` — وجود CLI وإصداره
- `GET /doctor` و`GET /commands` — تشغيل CLI الأصلي
- `POST /study {url}` — جلب الرابط من الخادم (لا CORS) وتحليله:
  عنوان، وصف، عناوين، تنقّل، روابط، بنية، نص حقيقي
- `POST /rebuild {target, request, provider, apiKey, model, baseUrl, rounds}`
  — يشغّل `craft-anything-cli rebuild --unattended --clean-room`.
  المفتاح يصل في الطلب فقط، يمر للعملية عبر البيئة، يعيش في HOME
  معزول لكل مهمة يُحذف عند انتهائها، ولا يُسجَّل أبدًا.
- `GET /jobs/<id>` حالة وسجل، `GET /jobs/<id>/events` بث SSE
- `GET /result?job=<id>` قائمة ملفات الناتج،
  `/result/file?job=&path=` عرض/تنزيل ملف، `/result/zip?job=` الكل مضغوطًا

## Docker
```sh
# اختياري: ضع ثنائيًا جاهزًا باسم craft-anything-cli بجانب Dockerfile
docker build -t craft-server .
docker run -p 8787:8787 craft-server
```
بدون ثنائي جاهز تُبنى الصورة من مصدر المشروع الأصلي.

## الواجهة
في `toolforge-web/index.html` عيّن عنوان الخادم من الإعدادات
(يُحفظ في localStorage) أو `window.CRAFT_SERVER` قبل التحميل.
عندها تذهب الدراسة والبناء إلى الخادم بدل جلب المتصفح.
