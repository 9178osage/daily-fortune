# 今日运势 · Daily Fortune CLI

在 macOS 或 Windows 终端里，每天抽一张中文娱乐短签（包含财运、桃花运、事业运、符卡和点评），还可以看详卦、领一件今日小事，或让程序帮你二选一。完全离线运行，只用 Python 标准库，不联网、不装第三方依赖。

[macOS 安装](#macos-安装) · [Windows 安装](#windows-安装) · [怎么玩](#怎么玩) · [更新与卸载](#更新与卸载) · [下载最新源码 ZIP](https://github.com/9178osage/daily-fortune/archive/refs/heads/main.zip)

```text
穷观阵推演已毕，本座取艮势 (｡･ω･｡)（仅供娱乐）
财运：43
桃花运：23
事业运：20
符卡：旧物符「旧藏可用」
点评：末吉。今势转慢，宜候反馈，不宜催成。
★★☆☆☆☆☆
```

> 仅供娱乐：分数、签文和宜忌均由程序本地生成，不预测现实结果；文案为原创太卜式风格。[查看短签与详卦完整示例](docs/example.txt)

---

## 准备工作

1. **安装 Python 3.11 或更高版本**：[下载 Python](https://www.python.org/downloads/)（安装后可在终端输入 `python3 --version` 或 `py -3 --version` 确认）。
2. **获取代码（任选一种方式）**：
   - **直接下载 ZIP（推荐）**：下载[最新源码 ZIP](https://github.com/9178osage/daily-fortune/archive/refs/heads/main.zip) 并解压。如果 [GitHub Releases](https://github.com/9178osage/daily-fortune/releases) 已有带版本号的 `daily-fortune-vX.Y.Z.zip`，优先用它，还可以[校验完整性](#更多说明)。
   - **用 Git 克隆**：
     ```sh
     git clone https://github.com/9178osage/daily-fortune.git
     cd daily-fortune
     ```

---

## macOS 安装

打开「终端」，进入解压（或克隆）后的项目文件夹，按下面 3 步操作：

**第 1 步：运行安装脚本**（只安装到当前用户目录，不需要 `sudo`）

```sh
sh install.sh
```

**第 2 步：把命令目录加入终端路径**

```sh
export PATH="$HOME/.local/bin:$PATH"
```

> 如果想以后每次新开终端都能直接输入命令，把上面这行加入 `~/.zshrc` 即可。

**第 3 步：开始抽签**

```sh
今日运势
```

不想安装、只想先试用一次？在项目目录里直接运行：

```sh
python3 main.py --date 2026-11-08
```

---

## Windows 安装

打开 **PowerShell**，进入解压（或克隆）后的项目文件夹，按下面 3 步操作：

**第 1 步：运行安装脚本**（只安装到当前用户目录，不需要管理员权限）

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

**第 2 步：把命令目录加入当前窗口路径**

```powershell
$env:Path = "$env:LOCALAPPDATA\daily-fortune\bin;$env:Path"
```

> 不想改路径也可以直接用完整命令运行：`& "$env:LOCALAPPDATA\daily-fortune\bin\daily-fortune.cmd"`。

**第 3 步：开始抽签**

```powershell
daily-fortune
```

不想安装、只想先试用一次？在项目目录里直接运行（如果系统命令是 `python`，把 `py -3` 换成 `python`）：

```powershell
py -3 .\main.py --date 2026-11-08
```

<details>
<summary>Windows 进阶说明（中文显示异常 / 自动化脚本调用）</summary>

- `-ExecutionPolicy Bypass` 只对当前运行安装脚本的这一次 PowerShell 进程生效，不会改动系统安全策略。
- 在 Windows PowerShell 5.1 中通过管道读取输出时，如果中文乱码，先在当前窗口运行：
  ```powershell
  [Console]::OutputEncoding = [Text.Encoding]::UTF8
  ```
- 已安装的 `daily-fortune.cmd` 供日常交互终端使用（通过 `%*` 透传参数）。若在自动化脚本中调用，或需要传入含特殊符号/不可信的参数，建议直接调用 Python 与 `main.py`，避免 `cmd.exe` 二次解析参数：
  ```powershell
  $env:DAILY_FORTUNE_HOME = "$env:LOCALAPPDATA\daily-fortune\state"
  & python -I -B "$env:LOCALAPPDATA\daily-fortune\app\main.py" --date 2026-11-08 --plain
  ```

</details>

---

## 怎么玩

直接运行 `今日运势`（macOS）或 `daily-fortune`（Windows），按系统本地日期每天抽 1 张短签。抽完后在交互终端里可以继续按键：

- 按 `1`：展开完整详卦
- 按 `2`：领一件今日可行小事
- 按 `3`：输入两个日常选项，让程序随机择一
- 按回车：退出

### 常用参数

| 参数 | 作用 |
| --- | --- |
| `--full` | 直接查看完整详卦（七项卦势、今日兆象、赛博黄历、太卜寄语） |
| `--date 2026-11-08` | 预览指定日期的短签 |
| `--full --date 2026-11-08` | 预览指定日期的详卦 |
| `--plain` | 纯文本模式（关闭颜色、Emoji 和菜单，星级用数字显示） |
| `--help` | 查看帮助说明 |
| `--version` | 查看当前版本 |

> `--date` 和 `--full` 可随时使用，不占当天的抽签次数；单独使用 `--plain` 会计入当天次数。

---

## 更新与卸载

先获取新版源码（Git 仓库里运行 `git pull --ff-only`，或下载新版 ZIP 解压并进入该目录），再执行对应命令：

### macOS

```sh
# 更新
sh update.sh

# 卸载
sh uninstall.sh
```

### Windows（PowerShell）

```powershell
# 更新
powershell -NoProfile -ExecutionPolicy Bypass -File .\update.ps1

# 卸载
powershell -NoProfile -ExecutionPolicy Bypass -File .\uninstall.ps1
```

### 修复安装

如果更新或卸载提示程序文件缺失、已改动，或含有未知文件，在源码目录运行：

```sh
# macOS
sh update.sh --repair
```

```powershell
# Windows
powershell -NoProfile -ExecutionPolicy Bypass -File .\update.ps1 -Repair
```

脚本会先尝试常规更新。无法继续时，它把现有程序文件整体移到归档目录并打印路径，再重新安装；如果重装失败，会把文件原样放回。

> **数据不会丢**：更新、修复和卸载都会保留你的本地匿名标识和抽签记录（macOS 位于 `~/.local/share/daily-fortune/state/`，Windows 位于 `%LOCALAPPDATA%\daily-fortune\state`）。

<details>
<summary>升级机制、自定义目录与异常恢复说明</summary>

- **自定义安装目录**：macOS 支持 `--prefix <目录>`，Windows 支持 `-Prefix <目录>`；安装、更新、卸载三次操作需传入同一个目录。
- **macOS 指定 Python**：可用 `PYTHON=/绝对路径/python3 sh install.sh` 指定解释器。启动器保留可更新的符号链接入口；若当前绑定的 Python 失效，直接运行 `sh update.sh` 会自动用当前 Python 重写启动器，也可显式运行 `PYTHON=/新路径/python3 sh update.sh`。在虚拟环境中安装或更新时，启动器会绑定创建该环境的基础 Python，之后删除虚拟环境不影响使用。
- **更新期间连续可用**：使用本版更新脚本时，旧版迁移和更换 Python 解释器都无需暂停抽签。更新会先校验文件并准备好新版本，再原子切换启动器和 `app/main.py`；回滚时会先恢复旧入口再恢复旧启动器。
  - 从旧平铺布局迁移时，新命令会切换到 `app/releases`，原有的 `app/daily_fortune` 会保留至卸载并由新版清单逐文件校验，请勿手动删除，后续维护请使用本版或更新的脚本；全新安装只保存版本目录。
  - macOS 优先交换文件名（在支持内容交换的 HFS+ 上同样可连续切换），Windows 使用系统带备份文件替换操作；若文件系统不支持所需操作，更新会中止并提示原因，保留原安装目录供核对后重试。
  - 连续可用的前提是原命令和所需解释器正常运行，且没有其他程序改写或锁定受管文件；升级期间已启动的旧进程仍受其 Python 版本兼容性限制。
- **中断恢复与冲突保护**：如果更新或卸载在中途被终止，直接用当前或更新版本的维护脚本重试即可，脚本会自动先恢复上次未完成的切换。遇到手动修改过受管文件或未知文件时，维护脚本会停止并保留备份，不会静默覆盖（Finder 或资源管理器生成的 `.DS_Store`、`Thumbs.db`、`desktop.ini` 会自动清理）；若恢复清理涉及启动器最后一份保护名，会在当前卷保留目录下建立 `daily-fortune-unlink-preserved-*` 持久副本并记录路径，若提示前中断会在下次维护重新提示。旧版备份保存在安装目录的 `backups` 下（Windows）或更新完成时打印的备份目录（macOS），只保留最近 3 份；你改动过的备份不会自动删除。卸载时会列出仍保留的备份和归档。

</details>

---

## 更多说明

<details>
<summary>下载校验（SHA-256）与断点续传</summary>

以下步骤适用于 [GitHub Releases](https://github.com/9178osage/daily-fortune/releases) 上带版本号的发布包，源码 ZIP 没有校验文件。同时下载 `daily-fortune-vX.Y.Z.zip` 和 `SHA256SUMS.txt` 后，可核对文件完整性：

- **macOS / Linux**：
  ```sh
  shasum -a 256 -c SHA256SUMS.txt
  ```
- **Windows（PowerShell）**：
  ```powershell
  Get-FileHash .\daily-fortune-vX.Y.Z.zip -Algorithm SHA256
  ```
  将输出的哈希值与 `SHA256SUMS.txt` 对照即可。
- **网络中断续传**：可使用维护脚本继续下载并校验（会保留 `.part` 临时文件，校验失败不会覆盖已有目标文件）：
  ```sh
  python3 scripts/download_release.py "发布包 URL" "daily-fortune-vX.Y.Z.zip" \
    --sha256 "校验和文件中的 64 位 SHA-256"
  ```

</details>

<details>
<summary>签文是如何生成的（算法与内容轮换）</summary>

首次运行会在本机生成一个随机匿名标识；同一个标识在同一天、同一版本下会抽到相同的签。所有数据仅保存在本机。

算法版本为 `daily-fortune-v1`，基本序列为：

```text
SHA256(UTF8(JSON([算法版本, 匿名标识, ISO日期, 字段标签, 计数器])))
```

JSON 使用紧凑分隔符与原始 Unicode；摘要按大端整数读取并用拒绝采样映射范围，不依赖内置 `hash()` 或跨版本 `random.choice()`。每个评分、颜色、意象和寄语字段都有独立标签，新增无关字段不影响已有字段序列。

1. 先生成公共节奏值与专注、秩序、联结、活力四个偏移，六个领域分别叠加对应偏移和独立小扰动并限制在 1–5 星（娱乐设计，并非对人的测量）。
2. 综合星级为六项算术平均四舍五入；签等级按未取整的六项总分决定，短签与详卦共用同一总分，因此展开详卦不会改变签级：

| 总分 | 等级 | 本项目含义 |
| --- | --- | --- |
| 6–9 | 凶 | 缓行、核对，不预示灾祸 |
| 10–13 | 末吉 | 留白、整理 |
| 14–17 | 平 | 平常节奏 |
| 18–21 | 小吉 | 积累小进展 |
| 22–25 | 中吉 | 选准重点 |
| 26–30 | 大吉 | 舒展、小步尝试 |

3. 最高分领域决定当日主题，最低分领域提供提醒；“宜”覆盖三个不同领域并匹配各自星级，“忌”始终是明确负面行为；寄语引用实际选中的行动与提醒。
4. 句段与幸运元素采用“日历洗牌”，按匿名标识、字段与日期块排序（每 N 天遍历 N 个候选，块交界首尾重复时交换新块前两项）。内容库含 108 条领域建议、90 条宜、36 条忌、36 组双句意象、36 条等级解签等；有限文案会再次出现，不承诺每天每句完全不同。固定候选池轮换避免该池连续日期直接重复，但不保证主题或分数切换后子池重入时不重复；详卦寄语开场为避免与当日总览句相同，命中重复时会顺延一句，因此跨日不重复保证仅适用于原始轮换结果，不涵盖顺延后的展示句。
5. `state/` 只保留最近 400 天的 `drawn-YYYY-MM-DD` 标记，`user-id`、近期记录和未知文件不会被自动删除。直接运行源码时，可通过绝对路径环境变量 `DAILY_FORTUNE_HOME` 指定隔离状态目录；已安装启动器固定使用安装目录内的状态。

</details>

<details>
<summary>开发、测试与发布</summary>

**运行测试**

- macOS：
  ```sh
  python3 -B -m unittest discover -s tests -v
  ```
- Windows（PowerShell）：
  ```powershell
  py -3 -B -m unittest -v tests.test_engine tests.test_cli tests.test_windows
  ```

**类型检查与代码规范**

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --require-hashes -r requirements-dev.txt
python -m mypy --no-incremental --platform darwin --exclude 'daily_fortune/_windows\.py$'
python -m mypy --no-incremental --platform win32
python -m ruff check .
shellcheck --norc -s sh install.sh update.sh uninstall.sh 今日运势
```

开发依赖写在 `requirements-dev.in` 里。修改后用 [pip-tools](https://pip-tools.readthedocs.io/) 重新生成带哈希的 `requirements-dev.txt`：

```sh
pip-compile --generate-hashes --strip-extras requirements-dev.in
```

**打包发布**

推送与 `daily_fortune/__init__.py` 版本号一致的 `vX.Y.Z` 标签会自动触发 CI 打包、校验、试装并发布至 GitHub Releases。本地也可对已有标签复核：

```sh
python3 scripts/build_release.py vX.Y.Z
python3 scripts/verify_release.py dist/daily-fortune-vX.Y.Z.zip \
  --checksum dist/SHA256SUMS.txt
```

构建脚本只读取指定标签的 Git tree，未提交的工作区改动不会进入发布包。

**更多文档**

- [设计调研与来源](docs/RESEARCH.md)
- [历史测试记录与环境](docs/TESTING.md)
- [Windows 与 macOS 自动化测试](https://github.com/9178osage/daily-fortune/actions/workflows/tests.yml)

</details>
