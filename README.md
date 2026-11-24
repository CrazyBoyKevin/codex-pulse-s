# Codex Pulse 单机版

macOS 菜单栏应用。打开后，菜单栏显示当前 Codex 账号的周剩余额度。点击可查看邮箱、套餐、各额度窗口的剩余百分比和重置时间。官方只返回一个窗口时只显示该窗口，没有周窗口时菜单栏显示实际返回的窗口。

## 使用

解压对应架构的 ZIP，将「Codex Pulse 单机版.app」拖入应用程序并打开。使用本机 Codex 的 ChatGPT 文件登录（默认目录 `~/.codex`）。应用启动时读取一次，随后每 60 秒更新额度，也可以选择「刷新额度与账号」。

「切换账号」列出本机保存的账号，当前项带勾。选择另一个账号并确认后，会中断当前系统用户运行中的 Codex 桌面和命令行任务，保存退出时的最新凭证，原子替换登录文件，重新打开 Codex。选择「登录新账号」会保存现有登录，随后打开 Codex 的登录界面。切换中断时，菜单提供恢复操作。有可识别登录时也可以选择保留当前账号。

## 数据范围

- 额度优先来自已安装的 Codex 的 `account/rateLimits/read`。接口不可用时，用当前账号向官方固定 HTTPS 端点查询一次，拒绝重定向。网络失败时标出上次更新时间，超过窗口重置时间后用「—%」表示待更新。
- 应用不读取会话正文，不统计 Token，不上传会话或账号库，不运行 Pulse 服务端。额度只保存在内存中。
- 原版和单机版共用本机账号库及文件锁。账号保存在 `~/Library/Application Support/Codex Pulse/local-accounts/<目录标识>/accounts.json`。凭证文件权限为 0600，所在目录为 0700。请按密码文件保护其备份。
- 用户在 Codex 中重新登录或凭证轮换时，运行中的应用会记录有效登录。使用 API Key、钥匙串或被策略限定工作区时会在菜单提示限制。

## 本机构建

需要 Xcode Command Line Tools、原生架构的 Python 3.11 或更新版本及 PyInstaller。运行时随应用打包，使用者无需另装 Python。当前构建脚本生成本机架构的本地签名应用和 ZIP，输出到 `dist/`。

```sh
python3 -m venv .build/venv
.build/venv/bin/python -m pip install 'pyinstaller==6.22.3'
PULSE_BUILD_PYTHON=.build/venv/bin/python ./build.sh
python3 -m unittest discover -s tests -v
```
