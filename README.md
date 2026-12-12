# neat-keeper 0.3.0

[![CI](https://github.com/YIQIULiam/neat-keeper/actions/workflows/ci.yml/badge.svg)](https://github.com/YIQIULiam/neat-keeper/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/YIQIULiam/neat-keeper?color=18825b)](https://github.com/YIQIULiam/neat-keeper/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-slate.svg)](LICENSE)
[![Platform: Windows | macOS](https://img.shields.io/badge/Platform-Windows_%7C_macOS-0078d4)](https://github.com/YIQIULiam/neat-keeper/releases)

简体中文 | [English](README.en.md)

适用于 Windows 和 macOS 的本地文件整理工具。可通过桌面窗口、终端面板或命令行预览分类归档、重复文件和过期缓存。清理操作送入系统回收站，归档和重命名支持按批次撤销。

![neat-keeper 桌面工作台总览（演示数据）](docs/overview.png)

![大文件雷达勾选与回收站预览浮栏（演示数据）](docs/review.png)

## Windows 30 秒上手指南

**方式一：下载免安装版（推荐普通用户）**

1. 前往 [**GitHub Releases**](https://github.com/YIQIULiam/neat-keeper/releases) 下载 `neat-keeper-v*-windows-x64.zip`，完整解压到任意目录（保留 `neat-keeper` 文件夹结构）。
2. 双击 **`neat-keeper-gui.exe`** 直接打开桌面控制面板；需要后台常驻时双击 **`neat-keeper-tray.exe`**，全程无需安装 Python。

**方式二：从源码安装**

1. 安装 Python **3.10 或更高版本**。克隆本仓库，或在 GitHub 选择 **Code → Download ZIP**，完整解压到准备长期使用的文件夹。
2. 双击 **`install.bat`**。看到安装成功的提示后，按任意键关闭。首次安装需要联网下载依赖，耗时取决于网络。
3. 双击 **`启动控制面板.bat`** 打开桌面窗口。选择侧栏的「大文件雷达」，选一个目录并扫描。勾选文件后，底部浮栏会显示数量和总大小，可继续预览并确认回收。

需要常驻时，双击 **`启动托盘守护.bat`**。托盘程序在后台运行，默认预览。若要从启动瞬间就没有批处理窗口闪现，也可直接双击 `.venv\Scripts\neat-keeper-tray.exe`。安装与启动均使用当前用户权限。

**从 v0.1 升级**：先执行 `neat-keeper watch --stop`，再运行新版安装脚本。新版直接读取已有的 YAML 和 SQLite 历史，沿用自定义分类、忽略项和旧批次。原配置缺少的新增设置使用本版默认值。可将下文的配置块补入旧文件。

## macOS 或命令行安装

在项目根目录运行：

~~~sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
neat-keeper gui
~~~

Windows 的 PowerShell 用户可用 `.\.venv\Scripts\neat-keeper.exe` 运行下文的命令。桌面入口为 `neat-keeper gui` 或 `neat-keeper-gui`，Windows 也可直接双击 `.venv\Scripts\neat-keeper-gui.exe`。在交互式终端中，无参数运行和 `neat-keeper ui` 都会打开 Textual 终端面板。向文件或管道输出无参数命令时会显示帮助。`python -m neat_keeper` 提供相同入口。

## 桌面面板

桌面窗口默认浅色，切换深色后会记住选择。侧栏提供总览、大文件雷达、重复文件、深度清理和规则配置。总览显示本机的磁盘用量、监听状态及最近操作。扫描、勾选和打开预览都不会更改文件。只有在确认框中明确执行，才会将通过安全复查的条目移入系统回收站。归档撤销沿用 SQLite 批次历史。

界面资源随 Python 包提供，Windows 使用 Microsoft Edge WebView2 Runtime，macOS 使用系统 WKWebView。如需首次引导选择监听目录及微信、QQ 接收目录，可在首次打开桌面窗口前运行 `neat-keeper init`。已有配置会直接复用。

## 终端面板

| 标签页 | 操作 |
| --- | --- |
| F1 总览 & 守护状态 | 查看后台监听状态、今天归档的文件数和最近日志。可启动预览或执行监听、停止监听、预览并撤销上一批归档 |
| F2 大文件雷达 | 指定目录，按大小展示 Top 50 文件及空子目录。按空格选择文件或空目录 |
| F3 重复文件清理 | 按内容分组，保留每组最后修改时间最新的文件。按 A 勾选当前结果中的可回收旧副本 |
| F4 深度清理 | 扫描指定项目的构建缓存，同时检查已配置的全局缓存、Windows 临时目录及聊天接收文件。选择类别后按 A 可批量勾选，可跨类别累积选择 |
| F5 规则配置 | 查看配置路径、监听目录、清理白名单及归档规则。点击“打开配置文件”编辑，重启面板和监听加载新设置 |

**键盘操作**：F1–F5 切换页面，Tab / Shift+Tab 在控件间切换。在表格内用 ↑ / ↓ 浏览、空格逐项勾选，A 选中当前筛选结果中的可回收项，Enter 打开回收预览。确认框初始焦点在“取消”，Esc 可返回。选择执行按钮才会送入系统回收站。Q 退出面板。退出面板后，后台监听仍可继续运行。

空间数字为逻辑字节数。移入回收站后，实际腾出的空间还取决于回收站清空时间、稀疏文件、压缩和硬链接。

## 托盘与自启

绿色图标代表监听运行中，包括预览模式，灰色代表已暂停。将鼠标移到图标上可查看模式。在 Windows 上右键打开菜单，在 macOS 上点击菜单栏图标。

- **暂停 / 恢复自动整理**会保留上一次监听模式。新的托盘实例默认启动预览监听。
- **打开交互面板**会打开图形窗口。选择 **打开终端面板** 可启动独立终端。
- **立即整理一次（执行）**会归档监听目录中的稳定文件。若已有监听，操作期间先暂停，再恢复先前模式。这次归档不会触发安装包过期清理。
- **撤销最近一次归档（执行并暂停）**会停止监听并回滚最近的归档批次，方便检查恢复的文件。
- **打开配置文件夹**会打开 `~/.neat-keeper`。**退出**会停止监听并关闭托盘。

~~~sh
neat-keeper tray                      # 预览监听
neat-keeper tray --execute            # 托盘使用执行监听
neat-keeper autostart --status        # 查看登录启动项
neat-keeper autostart --enable        # 下次登录时启动预览托盘
neat-keeper autostart --enable --execute
neat-keeper autostart --disable
~~~

Windows 使用 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 下的 `neat-keeper-tray` 值。macOS 使用 `~/Library/LaunchAgents/com.neat-keeper.tray.plist`。注册在用户下次登录时生效。若迁移虚拟环境或安装目录，请从新位置重新启用。

## CLI 命令

| 示例 | 作用 |
| --- | --- |
| `neat-keeper init` | 首次确认检测到的目录并生成配置，已有配置可以复用 |
| `neat-keeper organize` / `neat-keeper organize --execute` | 对监听目录作一次预览 / 归档。CLI 单次整理前请先停止持续监听 |
| `neat-keeper watch` | 前台持续预览，Ctrl+C 结束 |
| `neat-keeper watch --background` / `neat-keeper watch --background --execute` | 启动后台预览 / 执行监听，就绪后打印 PID 和日志路径 |
| `neat-keeper watch --stop` | 正常停止当前用户的监听器 |
| `neat-keeper clean-dev ./project --days 45` | 预览超过 45 天的项目缓存，添加 `--execute` 后交互确认回收 |
| `neat-keeper dedup ./photos` | 按大小、前 4 KiB 哈希及完整 SHA-256 分组，添加 `--execute` 后确认处理副本 |
| `neat-keeper large ./data` | CLI 只读列出最大的 30 个文件及空子目录，面板提供 Top 50 勾选清理 |
| `neat-keeper undo` / `neat-keeper undo --batch ID --execute` | 预览最近可撤销批次 / 还原指定批次的归档移动和重命名 |

所有整理和清理命令默认 dry-run。`watch --execute` 会持续自动整理与回收过期安装包。核心目录和 `.git` 均受保护，路径上的符号链接、Windows 联接点和重解析点会跳过。项目缓存要求整棵子树过期且可完整检查。回收前会重验目标，重复文件还会重验保留副本。归档目标重名时自动避让。

## 配置

默认文件为 `~/.neat-keeper/config.yaml`。Windows 的 `~` 指用户配置文件目录。也可用 `neat-keeper --config ./config.yaml ui` 选择配置。后台状态、`watch.log` 和 `history.sqlite` 仍位于用户状态目录。

`watch_dirs` 默认使用 `"@Desktop"` 与 `"@Downloads"`，Windows 会跟随已知文件夹重定向。`categories` 映射分类目录及后缀，`installers` 指定按上次访问时间过期的安装包，`cache_names` 指定项目缓存名。`expiry_days` 默认为 30，`stable_seconds` 为 5，`sweep_seconds` 为 3600。`ignore_paths` 排除指定路径及子树，`ignore_names` 按单个路径名匹配通配符。某些卷会延后更新访问时间，读取文件参与去重也可能更新该时间。

### 智能命名

~~~yaml
smart_rename:
  enabled: true
  ai:
    base_url: ""          # 如 https://your-provider.example/v1
    api_key: ""           # 留空时从 OPENAI_API_KEY 读取
    model: ""
    timeout_seconds: 2.0
~~~

默认在本机识别截图、发票 / 合同 PDF、重复下载后缀和可修复的乱码。优先从原名、PDF 首页或元数据取得日期，其次采用文件修改日期，生成 `YYYY-MM-DD_原标题.ext`。普通有意义的名称继续沿用。扫描版或损坏的 PDF 可使用文件名及文件时间降级处理。归档和改名合并成一次有日志的移动，Undo 可恢复原名。

**AI 默认关闭。** 填入兼容 OpenAI Chat Completions 的 `base_url`、`model` 和 API 密钥后，执行整理时才会为无意义名称的 PDF、DOCX 或文本向该地址发送最多 **500 个字符**。预览只使用离线规则。程序保留原扩展名，对响应中的路径及无效标题降级处理。请求在后台并发执行，超时、服务不可用或并发已满时使用本地名称。使用环境变量可以让密钥不落入 YAML。

### 深度清理

~~~yaml
system_clean:
  global_cache_dirs: auto
  temp_dirs: auto
  messenger_dirs: []                # 如 ["D:/ChatFiles/FileRecv"]
  messenger_min_bytes: 104857600    # 100 MiB
~~~

- **全局缓存**自动定位 pip、npm、uv、Yarn。可用映射覆盖路径，如 `global_cache_dirs: {pip: ["D:/Caches/pip"], npm: ["D:/Caches/npm"]}`。候选包括可识别的 pip HTTP 缓存和 wheels、npm 内容缓存和日志、Yarn 包缓存，以及 uv 可重建的过期索引元数据。uv 清理会核验其缓存锁，跳过运行环境和链接来源。Yarn Berry 只检查全局缓存顶层的过期 ZIP。使用 PnP 的项目可能需要重新运行 yarn install 恢复依赖。
- **Windows 临时文件**从 `%TEMP%` 扫描，同时检查最后修改和访问时间。**微信 / QQ**只扫描确认或手工配置的接收目录，还需达到大小阈值。指定实际接收文件夹，例如 `FileStorage/File`、`msg/file` 或 `FileRecv`。空列表可关闭该类扫描。已有 v0.1 白名单中的 `*.tmp` 仍会生效。
- **macOS** 的普通扫描继续保护系统与用户资源库。深度清理可直接检查已配置并识别出的用户级工具缓存目录，保留白名单、链接检查和回收前复核。

## 历史、恢复与测试

`~/.neat-keeper/history.sqlite` 记录归档、重命名和回收结果。CLI 和日志会显示批次 ID。撤销时会核对原目标及文件身份，遇到冲突会逐项报告。CLI 撤销前可先执行 `watch --stop`。面板和托盘的撤销会暂停监听。由 `send2trash` 回收的文件，请在 Windows 回收站选择“还原”，或在 Finder 废纸篓中选择“放回”。

在已激活的开发虚拟环境中运行：

~~~sh
python -m pip install -e ".[test]"
python -m pytest -q
~~~

保留 v0.1 的回归用例。新增测试覆盖 Textual 无界面交互、勾选与重验、安全回收、托盘菜单、模拟注册表和 LaunchAgent、首次引导、离线 / AI 命名及失败降级。运行测试无需桌面会话、AI 密钥或网络。

提交问题报告时，请注明操作系统、Python 版本、使用的命令和预期结果。日志片段中的个人目录和文件名可替换为示例路径；涉及 AI 命名时，请将密钥替换为占位符。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。
