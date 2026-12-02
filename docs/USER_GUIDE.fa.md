<div dir="rtl">

# راهنمای جامع کاربری Electronics AI (اسکیل واحد و جدول کامل دستورات)

[English User Guide](USER_GUIDE.md) · [README اصلی](../README.md)

**Electronics AI** یک موتور مهندسی قطعی (Deterministic) برای طراحی مدار، چیدمان و مسیریابی PCB و آماده‌سازی فایل‌های تولید در **KiCad 10** و **Altium Designer** است که روی **Claude Code**، **Codex** و **Antigravity** با **یک اسکیل واحد (`electronics-ai`)** و **۷ دستور کوتاه چت** کار می‌کند.

---

## ۱. شروع سریع (راه‌اندازی ۱ دقیقه‌ای برای KiCad 10 — بدون نیاز به Altium)

</div>

```powershell
# 1. راه‌اندازی بک‌اند KiCad + ثبت MCP + همگام‌سازی خودکار اسکیل واحد و ۷ دستور برای کلاد، کدکس و آنتی‌گرویتی
pixi run python scripts/plugin_runtime.py --client claude-code setup-kicad
pixi run python scripts/plugin_runtime.py --client codex setup-kicad
pixi run python scripts/plugin_runtime.py --client antigravity setup-kicad
# یا همه‌ی کلاینت‌ها به‌صورت یکجا:
pixi run python scripts/plugin_runtime.py --client all setup-kicad

# 2. بررسی آمادگی محیط (KiCad 10.0.8، Freerouting 2.5.0، Java، Rust placer_core و اسکیل‌های هر ۳ کلاینت)
pixi run python scripts/plugin_runtime.py doctor

# 3. (اختیاری) همگام‌سازی مجدد اسکیل واحد و ۷ دستور چت برای یک کلاینت خاص یا همه کلاینت‌ها
pixi run python configure_suite.py --client antigravity --apply
pixi run python configure_suite.py --client codex --apply
pixi run python configure_suite.py --client claude-code --apply
```

<div dir="rtl">

### نگاشت مسیرها در هر ۳ کلاینت (Claude Code، Codex و Antigravity)

| کلاینت | فایل MCP | مسیر اسکیل واحد (`electronics-ai`) | مسیر و نحوه فراخوانی ۷ دستور |
| :--- | :--- | :--- | :--- |
| **Claude Code** | `~/.claude.json` | `~/.claude/skills/electronics-ai/` | `~/.claude/commands/*.md` — اجرا با `/design-pcb` و ... |
| **Antigravity** | `~/.gemini/config/mcp_config.json` | `~/.gemini/config/skills/electronics-ai/` | `~/.gemini/config/skills/<cmd>/SKILL.md` — اجرای بومی با `/design-pcb` و ... |
| **Codex** | `~/.codex/config.toml` (+ کش پلاگین) | `~/.codex/skills/electronics-ai/` | `~/.codex/prompts/*.md` — اجرا با `/prompts:design-pcb` یا `$electronics-ai` |

> **نکته:** پس از اجرای دستور بالا، کلاینت هوش مصنوعی خود (Claude Code / Codex / Antigravity) را یک‌بار ریستارت کنید.
> برای جابه‌جایی بین KiCad و Altium در هر زمان:
> `pixi run python scripts/plugin_runtime.py set-backend --backend kicad`
> یا `pixi run python scripts/plugin_runtime.py set-backend --backend altium --altium-exe "C:\Program Files\Altium\AD26\X2.EXE"`

---

## ۲. جدول ۱: دستورات کوتاه چت (۷ دستور اصلی در `.claude/commands/` و اسکیل واحد `electronics-ai`)

کاربر در چت کافی است یکی از ۷ دستور زیر را بزند (یا همان درخواست را به فارسی/انگلیسی طبیعی بنویسد):

| دستور کاربر | کاربرد | مراحل و ابزارهای خودکار موتور |
| :--- | :--- | :--- |
| **`/design-pcb <path>`** | طراحی کامل PCB از چیدمان تا مسیریابی، اسمبلی `F.Fab`، مرکزچینی و QA بصری | `placer__inspect` -> `placer__intent_draft` -> `placer__intent_validate` -> `placer__place_board(floorplan=true, route=true, s6a=true, silkscreen_policy="assembly_only")` -> `placer__gallery(include_images=true)` -> `placer__diagnose` -> `center_board_on_sheet()` -> `placer__apply` |
| **`/audit-pcb <path>`** | ممیزیِ کاملاً فقط-خواندنی یک برد موجود (بدون هیچ تغییری در فایل اصلی) | `placer__inspect` + `placer__score(route=false)` + **۲۰ قانون فیزیک/EMC/HV/ابزار دقیق** + ممیزی Silkscreen/Assembly + بازرسی بصری `placer__gallery(include_images=true)` |
| **`/refine-pcb <path>`** | اصلاح موضعی کلاستری یا تک‌قطعه (Safe ECO) بدون خراب کردن بقیه برد | `placer__diagnose` -> `placer__place_cluster(preserve_routing="outside_cluster")` یا `placer__refine(preview=true/false)` با مقایسه برابر -> بازرسی بصری مجدد (`P9`) |
| **`/design-circuit`** | طراحی مدار از صفر: محاسبات، انتخاب قطعه، شبیه‌سازی SPICE، BOM و شماتیک سیم‌کشی‌شده (`wires-first`) | ماژول `circuit-design` + `scripts/generate_with_footprints.py` + `verify.py` + جستجوی قطعات (`supply__search_jlcpcb_lcsc`, `supply__search_isee_sisoog`) + `kicad_generate_schematic(style="wires")` |
| **`/new-part`** | ساخت سمبل `.kicad_sym` و فوت‌پرینت استاندارد `IPC-7351B` از دیتاشیت (شامل گرید خمیر ۵۰–۶۵٪ برای QFN) | `domains/new-part-ipc7351.md` + `tools/pcb_solver/generate_footprint.py` + تطبیق دوطرفه پایه‌ها با دیتاشیت |
| **`/fab-release <path>`** | بسته‌ی کامل تولید کارخانه‌ای و بازبینی مستقل ۴-مسیره | `kicad-cli sch erc` + `kicad-cli pcb drc --refill-zones --schematic-parity` + `center_board_on_sheet()` + Gerber X2، Excellon، BOM، CPL، PDF اسمبلی `F.Fab` و `WAIVERS.md` |
| **`/setup-eai`** | نصب، عیب‌یابی (`doctor`)، تغییر بک‌اند KiCad/Altium و اتصال به کلاینت‌ها | `scripts/plugin_runtime.py setup-kicad` / `set-backend` / `doctor` + `configure_suite.py` |

---

## ۳. جدول ۲: ۱۱ ابزار MCP موتور KiCad (`placer__*`)

| نام ابزار MCP | نوع | ورودی‌های کلیدی | توضیح ساده کاربرد |
| :--- | :---: | :--- | :--- |
| `placer__inspect` | فقط-خواندنی | `board_path`, `intent_path`, `mechanical_refs` | خواندن هندسه واقعی برد، لایه‌ها، سیاست Stackup، تعارض‌های HDI و ممیزی Silkscreen |
| `placer__score` | فقط-خواندنی | `board_path`, `intent_path`, `route`, `s6a`, `router_timeout_s` | امتیازدهی برد فعلی (Pro Score، ۲۰ قانون Lint، ازدحام PathFinder و DRC) برای خط مبنا |
| `placer__intent_draft` | سازنده Intent | `board_path`, `out_path`, `patches` | استخراج خودکار `design_intent.json` و فهرست ابهام‌ها (نقش قطعات، خازن‌های دکوپلینگ، زوج‌های تفاضلی) |
| `placer__intent_validate` | فقط-خواندنی | `board_path`, `intent_path` | اعتبارسنجی قطعی `design_intent.json` پیش از حل (قانون `P6`) و محاسبه `intent_sha256` |
| `placer__place_board` | سندباکس | `board_path`, `intent_path`, `floorplan`, `route`, `s6a`, `side_policy`, `silkscreen_policy`, `fab_profile`, `strategy`, `seed` | اجرای کامل پایپ‌لاین: چیدمان Rust SA دوفازی + ساخت اختیاری Planeهای داخلی (`stackup_policy="propose"`) + پیش‌روتینگ بحرانی (`s6a` با حفظ مس‌های قفل‌شده) + Freerouting + ترمیم حلقه بسته + مرکزکردن اثبات‌شده (`center_on_sheet`) + انتقال نوشته‌ها به `F.Fab`/`B.Fab` |
| `placer__place_cluster` | سندباکس | `board_path`, `refs`, `intent_path`, `preserve_routing`, `route`, `silkscreen_policy`, `seed` | بهینه‌سازی موضعی یک کلاستر با قفل بقیه قطعات، حفظ مس‌های سالم خارج کلاستر (`outside_cluster`) و امکان مسیریابی مجدد کلاستر |
| `placer__gallery` | فقط-خواندنی | `runs`, `include_images`, `title` | تولید و بازگرداندن تصاویر رندر **بالا، پایین و لایه اسمبلی (`F.Fab`/`B.Fab`)** برای بازرسی بصری |
| `placer__diagnose` | فقط-خواندنی | `run`, `include_images`, `kinds`, `limit`, `offset` | زوم موضعی و گزارش عددی خطاهای DRC، نت‌های وصل‌نشده، درصد اشغال برد، گره‌های ازدحام و نقض ۲۰ قانون Lint |
| `placer__refine` | سندباکس | `run`, `change` / `changes`, `preview`, `route_timeout_s` | تست A/B تغییرات تک‌قطعه یا دسته‌ای (۱ تا ۶ قطعه، تا ۱۲ دور) با بودجه برابر |
| `placer__apply` | تغییردهنده امن | `run`, `adapter`, `in_place`, `center_on_sheet`, `dry_run`, `target_path`, `use_routed` | اعمال تراکنشی خروجی تأییدشده (پیش‌فرض `in_place=false` فایل جدید کنار اصلی؛ پشتیبانی از مرکزکردن اثبات‌شده و بازگردانی سریع با `apply_id`) |
| `placer__revert` | بازگردانی | `apply_id`, `force` | بازگردانی فوری برد در کمتر از ۲ ثانیه به نسخه پشتیبان پیش از `apply` |

---

## ۴. جدول ۳: دستورات مستقیم ترمینال (`pixi run ...`)

| دستور ترمینال | کاربرد |
| :--- | :--- |
| `pixi run doctor` | اجرای عیب‌یاب کامل محیط Electronics AI 2.0 (KiCad، Freerouting، Java، Rust، اسکیل، MCP) |
| `pixi run build-core` | کامپایل و نصب شتاب‌دهنده Rust (`crates/placer-core`) با `maturin develop --release` |
| `pixi run test-core` | اجرای تست‌های واحد Rust (`cargo test --lib`) |
| `pixi run test-placer` | اجرای کامل تست‌های pytest موتور `placer` |
| `pixi run lint-placer` | بررسی کیفیت کد `ruff check` روی کد و تست‌های `placer` |
| `pixi run intent` | اجرای CLI تولید/بررسی `design_intent.json` |
| `pixi run place` | اجرای مستقیم چیدمان و مسیریابی از خط فرمان |
| `pixi run s6a` | اجرای مستقل مرحله پیش‌مسیریابی بحرانی (`S6a`: BGA، GND taps، diff pairs، HV mains) |
| `pixi run route-check` | تست سلامت پل Freerouting و چرخه DSN -> SES |
| `pixi run apply` | اعمال یا بازگردانی خروجی یک اجرای سندباکس از CLI |
| `pixi run placer-mcp` | اجرای مستقیم سرور MCP اختصاصی `electronics-ai-placer` |
| `pixi run bench` | اجرای بنچمارک مقایسه‌ای روی بردهای مرجع |
| `pixi run calibrate` | کالیبراسیون وزن‌های Pro Score و متریک‌ها |
| `pixi run impedance` | بررسی محاسبه‌گر امپدانس طلایی |
| `pixi run roundtrip` | تست خواندن/نوشتن بدون افت `.kicad_pcb` |
| `pixi run macro-proof` / `cypress` | اسکریپت‌های آزمون رگرسیون و اثبات ماکرو |
| `pixi run py` / `java-version` | اجرای Python با `PYTHONPATH` تنظیم‌شده / نمایش نسخه OpenJDK 25 |

---

## ۵. قوانین کلیدی و محافظت‌شده در اسکیل واحد (`electronics-ai`)

1. **قانون اولویت (`Precedence Law`):** برای KiCad همیشه `placer__*` موتور اصلی است؛ اسکریپت‌های جانبی (`trace_calc.py`, `generate_footprint.py`, `render_3d.py`, `verify_layout_physics.py`) فقط ابزار کمکی‌اند.
2. **انتقال نوشته‌های اسمبلی (`assembly_only`):** نام قطعات (`Reference`) به‌صورت پیش‌فرض روی `F.Fab`/`B.Fab` (فقط Ref، استاندارد `0.16–1.00 mm`، نسبت `1:7`) قرار می‌گیرند و هرگز مانع چیدمان یا مسیریابی نمی‌شوند.
3. **شماتیک سیم‌کشی‌شده (`wires-first`):** اتصالات روی هر صفحه با سیم واقعی و سمبل توان/زمین رسم می‌شوند و برچسب فقط برای اتصال بین صفحات یا گره‌های خاص به کار می‌رود.
4. **حفظ مس‌های قفل‌شده (`locked`) در `S6a`:** ترک‌ها و ویاهای توان سنگین یا دستی قفل‌شده طراح هنگام اجرای `S6a` و Freerouting حفظ می‌شوند (`strip="unlocked"`).
5. **۲۰ قانون فیزیک و ایمنی + بازرسی بصری:** شامل قوانین ۱ تا ۱۴ (Hartley SI/PI)، قوانین ۱۵ تا ۱۸ (IEC/EN 61010-1 ولتاژ بالا روی لایه‌های بیرونی و پیشگیری از همپوشانی Prepreg `< 0.40 mm`)، قوانین ۱۹ تا ۲۰ (ابزار دقیق: دافعه حرارتی `10 mm` Seebeck و کراس‌تاک AFE) همراه با `raw_score` بدون معافیت و بازرسی تصاویر بالا، پایین و لایه اسمبلی.

---

## ۶. پیشنهادها و بازخورد

پیشنهادها، ایده‌های جدید یا بردهای نمونه خود را در [GitHub Issues](https://github.com/M-R-Abedini/Electronics_AI/issues/new/choose) یا [GitHub Discussions](https://github.com/M-R-Abedini/Electronics_AI/discussions) با ما در میان بگذارید.

</div>
