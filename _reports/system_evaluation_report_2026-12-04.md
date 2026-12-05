# 大模型三人博弈系统 —— 全方位系统评估报告

**评估时间**：2026-12-04 17:50
**评估对象**：`D:\MobileWork\大模型三人博弈系统`（Tri-LLM Arena v2.9.0 / 管理器 v1.4.0）
**评估维度**：架构、代码质量、健壮性、运行态、风险、改进建议

---

## 一、项目总览

| 维度 | 数据 |
|---|---|
| **项目形态** | 单 EXE 一体化（管理器 + 博弈模块合体，entry.py 角色分派） |
| **交付物** | `dist/大模型三人博弈系统.exe`（48.8 MB，含资产内嵌） |
| **主程序版本** | v2.9.0（博弈模块） |
| **管理器版本** | v1.4.0 |
| **Python 代码量** | 21 模块 / **11,148 行**（不含 venv/build） |
| **测试代码量** | 9 个测试文件 / **3,163 行** |
| **第三方依赖** | PySide6 6.12、psutil、PyInstaller 6.22、Pillow、pylnk3（无 requirements.txt） |
| **数据根** | `get_data_root()` = exe 所在目录（源码模式 = 代码目录） |
| **运行态** | 新项目当前未运行；旧项目 debate-arena-v2 有 18 个独立会话进程在跑（无耦合） |

---

## 二、架构评估

### 2.1 分层架构

```
┌─────────────────────────────────────────────────────┐
│  入口层  entry.py（角色分派）                         │
│    无参 → 管理器     --role game → 博弈模块           │
├─────────────────────────────────────────────────────┤
│  控制平面  manager_gui.py（GUI）+ task_runner.py（调度）│
│    单实例互斥 · 任务五态机 · 并发闸 · control.json 通道 │
│    断点纳管（adopted/resumable）· 进程生命周期治理      │
├─────────────────────────────────────────────────────┤
│  博弈平面  gui.py（主界面）+ cli.py（headless 入口）    │
│    流式渲染 · 深色主题 · 设置/三角色配置                │
├─────────────────────────────────────────────────────┤
│  编排核心  orchestrator.py + orchestrator_threads/    │
│    persist · 轮次循环 · 暂停/恢复/断点续跑 · C评估异步   │
├─────────────────────────────────────────────────────┤
│  能力层  llm_client / context / memory / journal /    │
│    judicator / stats / config / models（纯领域模型）   │
└─────────────────────────────────────────────────────┘
```

**架构评分：8.5 / 10**
- ✅ 层次清晰，控制平面与博弈平面解耦，领域模型（models.py）无 UI 依赖
- ✅ 单 exe 一体化后模块仍分离，维护点独立
- ✅ 数据根重定向（frozen/源码双态）设计正确

### 2.2 关键机制评估

| 机制 | 实现 | 评估 |
|---|---|---|
| **单实例互斥** | `CreateMutexW` + `use_last_error` + `SetLastError(0)` 清零 + 项目唯一名 `GM3_1_0` | ✅ 已验证，双实例拦截正确 |
| **子任务拉起** | `sys.executable --role game` + `LLMA_TASK_ARGS` 环境变量传参 | ✅ 已验证端到端 |
| **worker 多开** | game 角色不做互斥检查 | ✅ 可并发多个子任务 |
| **进程脱离** | CREATE_BREAKAWAY_FROM_JOB + WinError5 降级重试 | ✅ 已实测降级路径 |
| **数据隔离** | 每子任务独立 `runner_logs/<id>/config.json` + 独立日志目录 | ✅ 多任务不互踩 |
| **控制通道** | `control.json` 外部写入 → 管理器轮询消费 | ✅ 桌面父链拉起的解 |
| **崩溃防护** | llm_client 错误分类（连接类可重试/参数类立即抛）+ 指数退避 | ✅ 设计合理 |

---

## 三、代码质量评估

### 3.1 统计指标

| 指标 | 结果 | 评价 |
|---|---|---|
| 异常处理 | 183 处 except，**0 裸 except**，98 处 `except Exception` | ✅ 规范 |
| TODO/FIXME/HACK | 0 处 | ✅ 无技术债标注 |
| 调试 print | 0 处残留 | ✅ 干净 |
| 类型注解 | `from __future__ import annotations` + 全面类型标注 | ✅ 良好 |
| 事件循环阻塞 | gui/manager_gui 无 `time.sleep` 阻塞 UI 线程 | ✅ |
| 测试 | 核心套件通过（task_runner 23 通过 / v2_core 8 / brainstorm 4 / e2e_loop 2） | ✅ |

### 3.2 测试执行结果（本次实测）

| 测试文件 | 结果 |
|---|---|
| `tests/test_task_runner_plus.py` | 🟢 **23 passed**（5.7s） |
| `tests/test_v2_core.py` | 🟢 **8 passed** |
| `tests/test_v2_brainstorm.py` | 🟢 **4 passed** |
| `tests/test_e2e_loop.py` | 🟢 **2 passed**（46s） |
| `tests/test_resume_restore.py` | 🟡 3 passed + **3 错误（fixture `tmp` 未定义，测试文件自身缺陷，非产品 bug）** |

### 3.3 发现的问题

| # | 严重度 | 问题 | 影响 |
|---|---|---|---|
| Q1 | 🟡 中 | `tests/test_resume_restore.py` 用了未注册的 fixture `tmp` | 恢复路径测试无法运行，断点恢复回归保护缺失 |
| Q2 | 🟢 低 | 根目录 `大模型三人博弈系统.spec` 是旧的（入口指向 `gui.py`） | 若有人用根目录 spec 打包会得到错误产物（实际正确 spec 在 `build/`） |
| Q3 | 🟢 低 | README 管理器章节仍描述旧架构（debate-arena-v2 / start_manager.bat） | 文档与单 exe 新架构脱节 |
| Q4 | 🟢 低 | 无 `requirements.txt`，依赖靠 venv 存在 | 环境重建无清单 |
| Q5 | 🟢 低 | `watchdog.py` 已废弃但保留（头注释已声明） | 纯噪音，可归档 |

---

## 四、健壮性与风险矩阵

### 4.1 高风险项（已缓解）

| 风险 | 缓解措施 | 当前状态 |
|---|---|---|
| 模型目录漂移（moma-vip-dsv4-flash 曾移除） | B/C 已改 `moma-coding-auto`，网关现注册 8 条模型（含恢复的 dsv4） | ✅ 网关在线（8788 + 7820 均探测通过） |
| 502 网关超时（180s 硬断） | B 角色 max_context_chars=24000 + timeout 165s + 自动降级 auto | ✅ 已实施 |
| 上下文溢出 | 压缩线 0.8×窗口 + 预检 + context_overflow 精确匹配 | ✅ 端到端闭环 |
| 线程死锁（调度） | stdout 落文件而非管道 + 两阶段提交 | ✅ 已根治 |
| 单实例互斥失效 | 项目唯一名 + last_error 清零 | ✅ 本轮已修复并验证 |

### 4.2 遗留风险（未缓解）

| # | 风险 | 潜在影响 | 建议 |
|---|---|---|---|
| R1 | 🔴 **环境变量传参是「变通方案」**：onefile bootloader ≥3 命令行参数 bug 属 PyInstaller 平台限制；若未来升级 PyInstaller 或改打包方式需回归验证 | 子任务拉起失效 | 记录该约束到 README + 打包脚本注释；升级 PyInstaller 后重跑端到端 |
| R2 | 🟠 **无自动化验收脚本**：单 exe 双角色 + env 传参 + 互斥 + 多开 + 端到端唤醒全链路目前靠手工验证 | 回归风险高 | 把 `_verify_*` 沉淀为 `tools/verify_single_exe.py`（已删除，需重建） |
| R3 | 🟠 **断点恢复测试不可运行**（fixture bug） | 恢复路径无回归保护 | 修 `test_resume_restore.py` 的 `tmp→tmp_path` |
| R4 | 🟡 **旧 v2 会话无统一管护**：18 个 debate-arena-v2 进程独立运行、无管理器接管的迁移说明 | 数据孤岛 | 评估是否纳入新管理器 adopt |
| R5 | 🟡 **tasks.json 曾残留测试任务**（e2e_test_01，本次已清理） | 测试脚本身份闯入生产状态 | 验收脚本必须自清理 |

---

## 五、运行态评估

| 检查项 | 状态 |
|---|---|
| 网关 8788（模型代理） | ✅ 在线，8 条模型注册（mw-auto/auto、moma-coding-auto、moma-vip-dsv4-flash 等） |
| 引擎代理 7820 | ✅ 可连接 |
| 新项目进程 | 未运行（干净） |
| 旧 v2 会话 | 18 个 pythonw 独立运行（不受新项目影响，符合"不影响现有运行态"） |
| 数据完整性 | `dist/runner_logs/tasks.json` 已清理为 0 任务（干净起点） |

---

## 六、改进路线图（按优先级）

### P0（建议尽快）
1. **重建单 exe 验收脚本** `tools/verify_single_exe.py`：自动化 = 单实例互斥 + game 多开 + env 传参拉起子任务 + 图标一致性，防回归
2. **修复 `test_resume_restore.py`**：`tmp` fixture → `tmp_path`（3 行改动，恢复断点回归保护）

### P1（下次迭代）
3. **沉淀 `requirements.txt`**（PySide6==6.12.0、psutil、PyInstaller、Pillow、pylnk3）—— venv 可重建
4. **更新 README**：单 exe 架构（entry.py 角色分派、LLMA_TASK_ARGS 约束、启动方式）、删除旧 debate-arena-v2 引用
5. **删除/归档根目录旧 spec 与 watchdog.py**（避免误用与噪音）

### P2（远期）
6. **断点恢复合规化**：把旧 v2 会话迁移/纳管到新管理器（数据孤岛治理）
7. **打包流程脚本化**：把当前命令行打包固化进 `build/build.ps1`（含注释记录 PyInstaller 多参数约束）

---

## 七、总体结论

**评级：B+（良好，具备生产可用性，存在可管理的中低风险）**

- **架构**：单 exe 一体化设计正确落地，模块仍分离，控制/博弈双平面解耦
- **质量**：异常处理规范、无调试残留、核心测试通过率高（本次实测 37 项通过）
- **稳定性**：历史高危问题（互斥、502、线程死锁、上下文溢出）均已有缓解且本轮验证
- **主要短板**：① 环境变量传参属平台变通方案（升级 PyInstaller 需回归）；② 验收自动化缺失；③ 文档滞后于新架构

如果按 P0+P1 落地（验收脚本 + fixture 修复 + requirements + README 更新），项目可达到 **A 级**。

---

*报告基于代码静态分析 + 本次实测（测试执行、进程/窗口枚举、网关探测）+ 项目历史记忆三重交叉验证。*
