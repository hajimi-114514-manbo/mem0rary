# Bonsai Agent

本地编码代理 Harness，围绕 **Bonsai 27B**（三元量化 27B 模型）在 Windows + RTX 4060 Laptop（8188 MiB）上运行。

## 特点

- **9 个工具**：run_cmd / read_file / write_file / read_long_text /
  update_narrative / web_search / web_fetch / ask_user / final_answer
- **四层记忆架构**：状态卡、决策事实、事件流、三层强度
- **会话隔离**：每个会话独立的记忆目录 + RLock 并发保护
- **两层上下文预算**：Tier（机器压力）× Profile（任务类型）
- **Markdown 渲染**：WebEngine + Pygments 高亮，代码块带复制按钮
- **磨砂背景**：桌面壁纸高斯模糊 + 拖动渐隐

## 结构

```
src/
  core/       model_manager  session  pruner  profiles
  memory/     memory_store  strength  write_guard  dream  narrative  reader
  tools/      tool_registry  ocr  web
  ui/         app  run-ui  chatview  markdown  theme  icons
              darktitle  glassbackdrop  wallpaper  appmode  blurbackdrop
  control_api.py
docs/         架构与实现文档
tests/
```

## 文档

| 文件 | 内容 |
|---|---|
| [memory-architecture.md](docs/memory-architecture.md) | 记忆架构完整设计 |
| [translucent-backdrop.md](docs/translucent-backdrop.md) | 半透明背景实现与被证伪的方案 |
| [ui-theme.md](docs/ui-theme.md) | 配色与字体基线 |
| [control-api.md](docs/control-api.md) | HTTP 控制接口 |
| [HANDOFF.md](docs/HANDOFF.md) | 交接记录与技术决策 |

## 运行要求

- Windows 11（部分功能依赖 DWM / Win32 API）
- Python 3.12
- 模型文件：`Ternary-Bonsai-2.5-27B-PTQ1_0.gguf`（需 PrismML llama.cpp fork，
  Ollama 无法加载此量化格式）
- 显存 8 GB 以上

## 启动

```powershell
# 加载模型
python src\core\model_manager.py switch bonsai

# 启动界面
pythonw src\ui\run-ui.py
```

## 说明

本仓库只包含代码与文档。`data/` 目录（会话记录、记忆数据）和 `logs/`
不入库，`.gitignore` 已排除。