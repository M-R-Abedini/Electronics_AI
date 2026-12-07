<div dir="rtl">

# Electronics AI

[English](../README.md) · [راهنمای کاربری فارسی](USER_GUIDE.fa.md) · [User Guide](USER_GUIDE.md) · [فارسی](README.fa.md) · [简体中文](README.zh-CN.md) · [العربية](README.ar.md)

**Electronics AI** یک مجموعه مهندسی سخت‌افزار محلی برای **KiCad 10**، **Altium Designer** و **طراحی مدار با SPICE** است. این پروژه چیدمان قطعی PCB، مسیریابی چندلایه، ممیزی فیزیک و DFM، تولید شماتیک سیم‌کشی‌شده (`wires-first`)، هاب جست‌وجوی قطعات (ایران و جهانی) و اتوماسیون بومی EDA را از طریق یک درگاه MCP (`mcp-electronics-ai`)، یک اسکیل مهندسی واحد ([`skills/electronics-ai/SKILL.md`](../skills/electronics-ai/SKILL.md)) و ۷ دستور چت در اختیار کلاینت‌های **Claude Code**، **Codex** و **Antigravity** قرار می‌دهد.

<p align="center">
  <img src="media/showcase_hero_3d.png" alt="نمایش رندرهای واقعی سه‌بعدی بردهای مسیریابی‌شده با Electronics AI v2.0.0" width="100%">
</p>

## نمایش زنده مراحل کار موتور (۵ مرحله تا برد آماده تولید)

<p align="center">
  <img src="media/showcase_pipeline_demo.gif" alt="انیمیشن ۵ مرحله چیدمان، پیش‌مسیریابی، مسیریابی کامل و رندر سه‌بعدی Electronics AI" width="96%">
</p>

## نتایج بنچمارک روی ۱۲ برد واقعی ناشناخته

آزمون روی ۱۲ برد متن‌باز ناشناخته در KiCad 10: **۱۲ از ۱۲ برد بدون خطای DRC جدید (`0 DRC`)**، **۱۲ از ۱۲ چیدمان قانونی**، **۰ حذف ویا**، **میانه پوشش `87.95%`** و **میانگین `84.18%`** در گیت ۵ پاس (و در پایلوت ۴۰ پاس تا `93.5%` روی `antmicro_usbc_pd` با امتیاز لنت بالاتر از طراح انسان و `78.2%` با اتصال کامل `2/2` جفت دیفرانسیل USB روی برد ۲۲۷ فوت‌پرینتی `Bus Pirate 6`).

<p align="center">
  <img src="media/showcase_benchmark_12boards.png" alt="نمودار بنچمارک ۱۲ برد واقعی Electronics AI v2.0.0" width="96%">
</p>

> **پیشنهاد یا ایده‌ای دارید؟** خوشحال می‌شویم پیشنهادها، ایده‌های جدید، نیازهای کاری و بردهای نمونه خود را در [GitHub Discussions](https://github.com/M-R-Abedini/Electronics_AI/discussions) یا از طریق [GitHub Issues](https://github.com/M-R-Abedini/Electronics_AI/issues/new/choose) با ما به اشتراک بگذارید.

---

## قابلیت‌ها و امکانات فعلی

### ۱. چیدمان و مسیریابی چندلایه KiCad 10 (`placer__`)
- **هسته چیدمان با شتاب‌دهنده Rust (`crates/placer-core`):** شبیه‌سازی تبرید دوفازی با soft-overlap tunneling، شروع تحلیلی و SA، رعایت کامل قواعد قانونی (courtyard، ابعاد برد، keepout)، ترازسازی ریل‌ها، بهینه‌سازی منظم‌بودن چیدمان و floorplanning سلسله‌مراتبی.
- **بیان صریح هدف طراحی (`design_intent.json`):** استخراج خودکار و اعتبارسنجی اسکیما برای نقش قطعات (دکوپلینگ، کریستال، منابع تغذیه، ESD)، زوج‌های تفاضلی، بلوک‌های عملکردی، ایزولاسیون دامنه‌ها، `edge_rails`، آرایه‌های منظم (`arrays`)، جاذبه/دافعه‌های سفارشی و قواعد لایه/عرض هر نت (`net_layer_rules`).
- **ساخت Planeهای داخلی و پیش‌مسیریابی بحرانی:** ایجاد اختیاری Planeهای داخلی و Keepout سوراخ‌های نصب (`stackup_policy="propose"`)، پیش‌مسیریابی مسیرهای بحرانی (خروج BGA، ویاهای اتصال به Plane، زوج‌های تفاضلی و مسیرهای توان/ولتاژ بالا) با حفظ مس‌های قفل‌شده طراح، اجرای Freerouting با تفکیک دقیق خطای DRC و ترمیم حلقه بسته.
- **اصلاح موضعی ایمن (Safe ECO) و بهینه‌سازی دقیق:** بهینه‌سازی یک کلاستر مشخص (`placer__place_cluster`) با حفظ مس‌های سالم بیرون کلاستر (`preserve_routing="outside_cluster"`) و امکان مسیریابی مجدد، به همراه تست A/B تک‌قطعه یا دسته‌ای (`placer__refine`، ۱ تا ۶ قطعه).
- **مرکزکردن اثبات‌شده روی شیت و اعمال/بازگردانی تراکنشی:** انتقال صلب روی شیت با اثبات جابه‌جایی دقیق UUID قطعات، برابری مس پرشده و DRC کی‌کد؛ اعمال امن روی فایل جداگانه یا درجا با بررسی SHA-256، بکاپ خودکار و بازگردانی زیر ۲ ثانیه (`placer__revert`).

### ۲. ممیزی فیزیک، DFM و بازرسی بصری
- **۲۰ قانون ممیزی EMC / SI / PI / HV / ابزار دقیق:** پوشش قواعد SI/PI (Hartley)، ایمنی ولتاژ بالا (IEC/EN 61010-1 شامل لایه‌های بیرونی و همپوشانی Prepreg) و ابزار دقیق (اثرات حرارتی Seebeck و کراس‌تاک AFE)، با گزارش همزمان امتیاز کل و `raw_score` بدون معافیت و فهرست سفید سخت‌گیرانه قوانین غیرقابل‌معافیت.
- **DFM لایه Silkscreen و Assembly:** ممیزی IPC-7351 و انتقال خودکار نام قطعات به `F.Fab` / `B.Fab` (`assembly_only`).
- **بازرسی بصری و عیب‌یابی محلی:** تولید گالری HTML و تصاویر PNG بالا، پایین و `assembly_fab` (`placer__gallery`) به همراه برش‌های موضعی و علت عددی خطاها، ازدحام و درصد اشغال برد (`placer__diagnose`).

### ۳. طراحی مدار، SPICE و شماتیک سیم‌کشی‌شده
- طراحی مدار مبتنی بر محاسبات و شبیه‌سازی SPICE، تولید BOM و **هاب جست‌وجوی قطعات ایران و جهانی** (`part_hub_*` شامل لیون الکترونیک، جوان الکترونیک، آی‌سی/سیسوگ با ممیزی دوارزی ریال/تومان/دلار و ۱۲۱ قانون جایگزین + `part_search`/`supply__` برای PartReel، JLCPCB/LCSC، Digi-Key، Mouser، Nexar و کتابخانه‌های محلی).
- تولید شماتیک کی‌کد به‌صورت سیم‌کشی‌شده (`wires-first`) در حالت تک‌صفحه‌ای و چندصفحه‌ای سلسله‌مراتبی ([قواعد رسم شماتیک](SCHEMATIC_STYLE.md)).
- ساخت سمبل `.kicad_sym` و فوت‌پرینت استاندارد `IPC-7351B` (`.kicad_mod` شامل گرید خمیر لحیم QFN) مطابق دیتاشیت.

### ۴. اتوماسیون Altium Designer، تحلیل مس SI/PI و کتابخانه‌های بومی
- خواندن و ویرایش زنده شماتیک و PCB (`eda__`)، ممیزی ۳۳ موردی، چک‌کردن اتصالات و تطابق دوطرفه شماتیک/PCB با اسنپ‌شات SHA-256، مدیریت Assembly Variantها و صف FIFO برای کلاینت‌های همزمان.
- تحلیل دوبعدی هندسه مس و پوشش مرجع (`si_pi__`، راهنما: [COPPER_SI_PI.md](COPPER_SI_PI.md)) و برنامه‌ریزی/بازبینی چیدمان (`layout__`).
- ۳۴ عملیات خواندن و نوشتن فایل‌های `.SchLib` و `.PcbLib` با کدک‌های بومی پایتون (`libraries__`) و جست‌وجو/دریافت کتابخانه‌های عمومی با ثبت هش (`cloud__`).

### ۵. بسته آماده تولید (Fabrication Release)
- بررسی ERC و DRC کی‌کد (`--refill-zones --schematic-parity`) و خروجی کامل Gerber X2، فایل دریل Excellon، BOM، CPL، PDF اسمبلی `F.Fab` و فایل `WAIVERS.md`.

---

## ۷ دستور کوتاه چت

هر ۷ دستور در **Claude Code**، **Codex** و **Antigravity** به‌صورت یکسان در دسترس‌اند:

| دستور | کاربرد |
| :--- | :--- |
| `/design-pcb <path>` | طراحی کامل PCB: چیدمان، floorplan، پیش‌مسیریابی، Freerouting، اسمبلی، مرکزکردن و QA بصری |
| `/audit-pcb <path>` | ممیزی فقط-خواندنی برد (Pro Score، ۲۰ قانون فیزیک/EMC/HV/ابزار دقیق، DFM و گالری بصری) |
| `/refine-pcb <path>` | بهینه‌سازی موضعی کلاستری (Safe ECO) یا تست A/B تک‌قطعه و دسته‌ای با حفظ مس سالم |
| `/design-circuit` | طراحی مدار از نیازسنجی و محاسبات تا شبیه‌سازی SPICE، انتخاب قطعه، BOM و شماتیک |
| `/new-part` | ساخت سمبل `.kicad_sym` و فوت‌پرینت `IPC-7351B` از روی دیتاشیت |
| `/fab-release <path>` | تأیید ERC/DRC، مرکزکردن، خروجی کامل Gerber/Drill/BOM/CPL/PDF و `WAIVERS.md` |
| `/setup-eai` | نصب، جابه‌جایی بین KiCad و Altium، ثبت کلاینت‌ها و اجرای عیب‌یاب `doctor` |

جزئیات کامل ۱۱ ابزار MCP موتور `placer__*` و دستورات `pixi run` در [راهنمای کاربری فارسی](USER_GUIDE.fa.md) آمده است.

---

## شروع سریع

### راه‌اندازی KiCad (Claude Code، Codex و Antigravity)

</div>

```powershell
git clone https://github.com/M-R-Abedini/Electronics_AI.git
Set-Location Electronics_AI

# پیکربندی KiCad، ثبت MCP و همگام‌سازی اسکیل واحد و ۷ دستور (برای یک کلاینت خاص: claude-code / codex / antigravity)
pixi run python scripts/plugin_runtime.py --client all setup-kicad

# بررسی سلامت محیط (KiCad 10، Freerouting 2.5.0، Java، Rust placer_core و کلاینت‌ها)
pixi run python scripts/plugin_runtime.py doctor

# بررسی نسخه جدید و بروزرسانی ایمن (پشتیبانی از --check، --dry-run، --rollback و --prune-duplicates)
pixi run python scripts/plugin_runtime.py update --check
pixi run python scripts/plugin_runtime.py --client all update --prune-duplicates
```

<div dir="rtl">

برای راه‌اندازی همراه با **Altium Designer** یا ساخت پلاگین Codex، بخش Setup در [README انگلیسی](../README.md) و راهنمای [PLUGIN_PACKAGE.md](PLUGIN_PACKAGE.md) و [INSTALLER.md](INSTALLER.md) را ببینید.

---

## پیشنهادها و بازخورد

نظرات، ایده‌ها و پیشنهادهای شما برای ما بسیار ارزشمند است:

- **ثبت پیشنهاد یا ایده جدید:** در [GitHub Issues](https://github.com/M-R-Abedini/Electronics_AI/issues/new/choose) پیشنهاد خود را بنویسید.
- **پرسش و گفت‌وگو:** در [GitHub Discussions (Q&A)](https://github.com/M-R-Abedini/Electronics_AI/discussions/categories/q-a) مطرح کنید.
- **گزارش خطا و مشارکت:** راهنمای مشارکت در [CONTRIBUTING.md](../CONTRIBUTING.md) و جزئیات مجوزها (MIT / Apache-2.0) در [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md) قرار دارد.

</div>
