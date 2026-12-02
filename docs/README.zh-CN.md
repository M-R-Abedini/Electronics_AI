# Electronics AI

[English](../README.md) · [User Guide](USER_GUIDE.md) · [فارسی](README.fa.md) · [简体中文](README.zh-CN.md) · [العربية](README.ar.md)

**Electronics AI** 是一套面向 **KiCad 10**、**Altium Designer** 与 **SPICE 电路设计**的本地硬件工程工具集。它通过单一本地 MCP 网关（`mcp-electronics-ai`）、统一工程技能（[`skills/electronics-ai/SKILL.md`](../skills/electronics-ai/SKILL.md)）和 7 个斜杠命令，在 **Claude Code**、**Codex** 与 **Antigravity** 中提供一致的 PCB 布局布线、物理与 DFM 审查、原理图生成及原生 EDA 自动化能力。

> **欢迎提出建议：** 欢迎在 [GitHub Discussions](https://github.com/M-R-Abedini/Electronics_AI/discussions) 或 [GitHub Issues](https://github.com/M-R-Abedini/Electronics_AI/issues/new/choose) 中分享你的功能建议、使用场景或测试板卡。

---

## 核心功能

- **KiCad 10 布局与多层布线（`placer__`）：** Rust 加速的两阶段模拟退火布局引擎（`crates/placer-core`）、分层 floorplanning、声明式设计意图（`design_intent.json`，支持 `edge_rails`、`arrays`、域隔离与 `net_layer_rules`）、多层内电层与安装孔禁布区生成、关键铜皮预布线、Freerouting 自动布线与 DRC 归因、Safe ECO 局部优化、批量 A/B 微调、经 DRC 验证的图纸居中，以及支持 2 秒内回滚的事务式 `apply` / `revert`。
- **物理审查、DFM 与视觉质检：** 20 条 EMC / SI / PI / 高压 / 精密仪表规则检查（含原始未豁免分数 `raw_score`）、IPC-7351 丝印与 `F.Fab` / `B.Fab` 装配层标注管理，以及顶层/底层/装配图 PNG 渲染与局部诊断裁剪。
- **电路设计、SPICE 与优先连线原理图：** 需求计算、SPICE 仿真验证、元器件检索（`supply__`，支持 JLCPCB/LCSC 等数据源）、基于数据手册的 `.kicad_sym` 符号与 IPC-7351B `.kicad_mod` 封装生成，以及单页/多页优先真实连线的 KiCad 原理图生成（[规则说明](SCHEMATIC_STYLE.md)）。
- **Altium Designer 自动化与原生库操作：** 实时原理图与 PCB 编辑（`eda__`）、33 项设计审查、只读连接快照与原理图/PCB 双向核对、二维铜几何 SI/PI 检查（`si_pi__`）、布局方案审查（`layout__`）、装配变体管理、34 项原生 Python OLE2 `.SchLib`/`.PcbLib` 操作（`libraries__`）及公共库哈希校验暂存（`cloud__`）。
- **生产发布包：** KiCad ERC 与 DRC（含铺铜重填与原理图一致性校验）、Gerber X2、Excellon 钻孔、BOM、CPL 坐标、装配 PDF 与 `WAIVERS.md`。

---

## 7 个斜杠命令

`/design-pcb` · `/audit-pcb` · `/refine-pcb` · `/design-circuit` · `/new-part` · `/fab-release` · `/setup-eai`

完整命令与工具参数说明见 [docs/USER_GUIDE.md](USER_GUIDE.md)。

---

## 快速开始

```powershell
git clone https://github.com/M-R-Abedini/Electronics_AI.git
Set-Location Electronics_AI

# 配置 KiCad 后端、注册 MCP 并同步统一技能与 7 个命令（支持 claude-code / codex / antigravity / all）
pixi run python scripts/plugin_runtime.py --client all setup-kicad

# 检查 KiCad 10、Freerouting 2.5.0、Java、Rust placer_core 与客户端配置
pixi run python scripts/plugin_runtime.py doctor
```

Altium Designer 与 Codex 插件安装步骤见 [英文 README](../README.md)、[PLUGIN_PACKAGE.md](PLUGIN_PACKAGE.md) 和 [INSTALLER.md](INSTALLER.md)。

---

## 反馈与建议

- **功能建议与想法：** 通过 [GitHub Issues](https://github.com/M-R-Abedini/Electronics_AI/issues/new/choose) 提交。
- **使用交流与问答：** 前往 [GitHub Discussions (Q&A)](https://github.com/M-R-Abedini/Electronics_AI/discussions/categories/q-a)。
- **贡献与许可：** 参见 [CONTRIBUTING.md](../CONTRIBUTING.md) 与 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)（MIT / Apache-2.0）。
