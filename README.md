# SaveK bot

Telegram kanalidagi (yopiq bo'lsa ham, a'zo bo'lgan) postlarni Saved Messages'ga
saqlab beradigan bot. Akkaunt ulash (QR), Telegram Stars orqali to'lov, admin panel.

## GitHub'ga joylash

```bash
git init
git add .
git commit -m "SaveK bot"
git branch -M main
git remote add origin https://github.com/<username>/<repo>.git
git push -u origin main
```

`.env` va `savek.db` ataylab `.gitignore`'da — ularni hech qachon GitHub'ga yubormang:
`.env` ichida bot tokeningiz va shifrlash kaliti bor, oshkor bo'lsa botingizni
boshqa birov boshqarib oladi.

## Bepul serverga joylash (Railway)

1. [railway.app](https://railway.app) da GitHub akkauntingiz bilan kiring.
2. **New Project → Deploy from GitHub repo** → shu repozitoriyani tanlang.
3. Railway loyihani avtomatik aniqlab, `Procfile`dagi `python bot.py` buyrug'ini
   ishga tushiradi (`railway.json` shuni ko'rsatib qo'yadi).
4. **Variables** bo'limiga `.env` dagi har bir qatorni alohida qo'shing:
   `BOT_TOKEN`, `API_ID`, `API_HASH`, `ADMIN_IDS`, `SESSION_KEY`, `MAX_MB`.
5. **Deploy** tugmasini bosing. Loglar panelida `Userbot started as ...`
   emas, aiogram pollingni boshlagani ko'rinishi kerak — xato bo'lmasa, tayyor.
6. `savek.db` konteyner ichida yaratiladi. Railway'ning bepul rejasi konteynerni
   qayta ishga tushirganda saqlanadigan disk berishi shart emas — baza
   o'chib ketmasligi uchun loyihaga **Volume** qo'shing (Settings → Volumes,
   mount path: `/app`), aks holda har deploy'da foydalanuvchilar ro'yxati
   boshidan boshlanadi.

## Bepul serverga joylash (Render)

1. [render.com](https://render.com) da **New → Background Worker** tanlang
   (Web Service emas — bu bot tashqi so'rov kutmaydi, Telegram'ga o'zi ulanadi).
2. GitHub repozitoriyangizni ulang, **Start Command**: `python bot.py`.
3. **Environment** bo'limida `.env` dagi o'zgaruvchilarni qo'shing.
4. Render'ning bepul Background Worker rejasi oyda cheklangan soat beradi —
   doimiy ishlashi kerak bo'lsa pullik rejaga o'tish kerak bo'lishi mumkin,
   narxini saytda tekshiring.

## Lokal ishga tushirish

```bash
pip install -r requirements.txt
cp env-namuna.txt .env   # to'ldiring
python bot.py
```
