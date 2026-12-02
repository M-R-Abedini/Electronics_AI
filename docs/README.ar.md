<div dir="rtl">

# Electronics AI

[English](../README.md) · [User Guide](USER_GUIDE.md) · [فارسی](README.fa.md) · [简体中文](README.zh-CN.md) · [العربية](README.ar.md)

**Electronics AI** هي حزمة هندسة إلكترونيات محلية لبيئات **KiCad 10** و**Altium Designer** وتصميم الدوائر عبر **SPICE**. توحد الحزمة بوابة MCP محلية واحدة (`mcp-electronics-ai`) ومهارة هندسية موحدة ([`skills/electronics-ai/SKILL.md`](../skills/electronics-ai/SKILL.md)) و7 أوامر دردشة تعمل بالطريقة نفسها عبر **Claude Code** و**Codex** و**Antigravity**.

> **هل لديك اقتراح أو فكرة؟** نرحب بجميع اقتراحاتكم وأفكاركم ولوحات الاختبار عبر [GitHub Discussions](https://github.com/M-R-Abedini/Electronics_AI/discussions) أو [GitHub Issues](https://github.com/M-R-Abedini/Electronics_AI/issues/new/choose).

---

## الإمكانات الحالية

- **توضيع وتوجيه لوحات KiCad 10 متعددة الطبقات (`placer__`):** محرك توضيع مسرع بلغة Rust (`crates/placer-core`) مع التبريد المحاكى ثنائي المراحل وتخطيط الكتل (floorplanning)، ملف نية تصميم تصريحي (`design_intent.json` يشمل `edge_rails` و`arrays` وعزل المجالات و`net_layer_rules`)، توليد الطبقات الداخلية ومناطق حظر ثقوب التثبيت، التوجيه المسبق للنحاس الحرج، تشغيل Freerouting مع إسناد أخطاء DRC، التحسين الموضعي الآمن (Safe ECO)، التوسيط المثبت على الصفحة، والتطبيق/التراجع الآمن خلال أقل من ثانيتين (`apply` / `revert`).
- **التدقيق الفيزيائي وفحص DFM والمراجعة البصرية:** 20 قاعدة تدقيق لسلامة الإشارة والطاقة والتوافق الكهرومغناطيسي والجهد العالي والأجهزة الدقيقة (مع عرض النتيجة الخام غير المعفاة `raw_score`)، إدارة نصوص التجميع `F.Fab` / `B.Fab` وطبقة الطباعة، وتوليد صور PNG ومقتطفات تشخيصية محلية (`placer__gallery` و`placer__diagnose`).
- **تصميم الدوائر وSPICE والمخططات السلكية:** الحسابات الهندسية، محاكاة SPICE، البحث عن المكونات (`supply__`)، إنشاء رموز `.kicad_sym` وبصمات `IPC-7351B` (`.kicad_mod`) من أوراق البيانات، وتوليد مخططات KiCad المعتمدة على الأسلاك الحقيقية ([دليل رسم المخططات](SCHEMATIC_STYLE.md)).
- **أتمتة Altium Designer والمكتبات الأصلية:** تحرير المخططات وPCB (`eda__`)، تدقيق من 33 فحصا، لقطات التوصيل ومطابقة المخطط مع PCB، تحليل النحاس ثنائي الأبعاد (`si_pi__` و`layout__`)، إدارة متغيرات التجميع، 34 عملية أصلية لملفات `.SchLib` / `.PcbLib` عبر Python OLE2 (`libraries__`)، والبحث في المكتبات العامة (`cloud__`).
- **حزمة جاهزة للتصنيع:** فحوصات ERC وDRC وتصدير Gerber X2 وExcellon وBOM وCPL وملف تجميع PDF و`WAIVERS.md`.

---

## أوامر الدردشة السبعة

`/design-pcb` · `/audit-pcb` · `/refine-pcb` · `/design-circuit` · `/new-part` · `/fab-release` · `/setup-eai`

راجع [دليل المستخدم الكامل](USER_GUIDE.md) لجميع الأدوات والمعاملات.

---

## البدء السريع

</div>

```powershell
git clone https://github.com/M-R-Abedini/Electronics_AI.git
Set-Location Electronics_AI

# إعداد بيئة KiCad وتسجيل MCP ومزامنة المهارة والأوامر السبعة (claude-code / codex / antigravity / all)
pixi run python scripts/plugin_runtime.py --client all setup-kicad

# فحص جاهزية KiCad 10 وFreerouting 2.5.0 وJava وRust placer_core والعملاء
pixi run python scripts/plugin_runtime.py doctor
```

<div dir="rtl">

لإعداد **Altium Designer** أو حزمة إضافة Codex، راجع [README بالإنجليزية](../README.md) و[PLUGIN_PACKAGE.md](PLUGIN_PACKAGE.md) و[INSTALLER.md](INSTALLER.md).

---

## الاقتراحات والملاحظات

- **تقديم اقتراح أو فكرة جديدة:** عبر [GitHub Issues](https://github.com/M-R-Abedini/Electronics_AI/issues/new/choose).
- **الأسئلة والنقاشات:** عبر [GitHub Discussions (Q&A)](https://github.com/M-R-Abedini/Electronics_AI/discussions/categories/q-a).
- **المساهمة والتراخيص:** راجع [CONTRIBUTING.md](../CONTRIBUTING.md) و[THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md) (MIT / Apache-2.0).

</div>
