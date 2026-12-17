# LectureMate 文档导航

第一次了解项目，从[项目概览](PROJECT_OVERVIEW.md)开始。启动、配置和打包见[根 README](../README.md)。

## 使用

- [功能清单](project-guide/01_FEATURES.md)涵盖功能入口、可用范围和[自定义模型 API 配置](project-guide/01_FEATURES.md#配置自定义模型-api)。
- [整学期复习提纲](PROJECT_OVERVIEW.md#生成整学期复习提纲)说明如何从课程页选择课次、查看进度和重试。

## 技术参考与维护

| 文档 | 维护范围 |
| --- | --- |
| [01 功能清单](project-guide/01_FEATURES.md) | 用户可见能力、入口、限制和用例索引 |
| [02 测试流程](project-guide/02_TEST_WORKFLOW.md) | 测试隔离、运行命令、Chromium 与真实服务验收边界 |
| [03 测试用例](project-guide/03_TEST_CASES.md) | 功能前置条件、预期、测试定义和验证缺口 |
| [04 系统架构](project-guide/04_ARCHITECTURE.md) | 模块职责、依赖、主流程和设计取舍 |
| [05 技术机制](project-guide/05_TECHNICAL_DETAILS.md) | 数据和存储、Look 与生成、工具和会话、确认、权限及恢复 |

Look、课程提纲、音频流水线、后台任务、笔记存储与 Agent 的实现边界见 05。Agent 工具名称与提案类型由 [05 §2](project-guide/05_TECHNICAL_DETAILS.md#2-voice-agent-工具循环和执行边界) 维护，参数查 `services/voice_agent_service.py` 的 `TOOLS` 和 `_validate`，执行查 `services/agent_action_service.py` 的 `action_store`。入口变化同步检查 01 和 03，模块边界或流程变化检查 04，启动、构建和运行命令变化检查根 README 和 02。

维护范围按实际 diff 和调用关系确定。实现说明以可达源码、配置和相关断言核对，执行结果以注明日期及基线的记录为准。详见[项目开发规范](../AGENTS.md)第 9 节。

## 人工测试

- [Agent 日常回归](voice_agent/DAILY_TEST_GUIDE.md)提供 3 个连续场景，共 20 轮。
- [Agent 完整测试脚本](voice_agent/TEST_GUIDE.md)覆盖特殊分支，包括[原始转写检索](voice_agent/TEST_GUIDE.md#s11-用原始转写核实课堂细节)和[全校课程搜索与关注状态](voice_agent/TEST_GUIDE.md#s13-全校课程搜索与关注课程)。

## 发布验收

- [LectureMate 正式版路线图](plans/release-roadmap.md)记录当前发布范围、开发顺序和验收条件。
