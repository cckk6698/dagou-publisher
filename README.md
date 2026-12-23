# 大o狗分发版

Windows 上的多账号视频分发软件：一条视频，发到视频号、抖音、快手、小红书的多个账号。账号登录和记录都只存在本机。

只想用、不想看代码：到本仓库的 **Releases** 下载「全新版」压缩包，整个解压后双击「大o狗分发版.exe」。用法见包里的「功能介绍.html」。

## 使用前请知道

- 软件用程序打开平台网页，替你上传和填写。**自动操作网页可能不符合平台规则，账号有被限流、要求验证、封号的风险**，请先用不重要的账号试。
- 不隐藏自动化，不绕过平台验证。遇到扫码、验证码、平台声明会停下来等本人处理。
- 不收集密码，登录都是本人扫码。

## 功能

| | 视频号 | 抖音 | 快手 | 小红书 |
|---|---|---|---|---|
| 扫码登录、在软件里看账号后台 | ✓ | ✓ | ✓ | ✓ |
| 自动上传、填标题 / 描述 / 话题 / 封面 | ✓ | ✓ | ✓ | ✓ |
| 含 AI 生成内容声明 | ✓ | ✓ | ✓ | ✓ |
| 最后点「发布」 | 确认后自动 | 确认后自动 | 确认后自动 | 本人在页面里点 |
| 定时、存草稿、首条评论、原创声明 | ✓ | | | |
| 读取作品数据 | ✓ | | | |

另有：账号分组、发布进度百分比、失败原因说明、任务队列与间隔、防止重复发、每个账号单独的代理、飞书 / 企业微信 / QQ 机器人提醒、换电脑时导出导入记录。

### 还没有验证过的

- 四个平台的真实页面都试过上传和填写。抖音、快手、视频号自动点「发布」及之后的结果识别，只在模拟页面上测过。
- 只在一台 Windows 11 电脑上测过。
- 平台随时会改页面，改了以后某一步可能填不上，通常改 `selectors.json` 就行。

## 从源码运行

需要：Windows 10 / 11（64 位）、Python 3.13、Google Chrome。可选 ffmpeg（用于适配竖屏画面和视频检查）。

```powershell
pip install -r requirements.txt
```

抖音要用自带的窗口（官方 Electron 45.8.2）。从 [Electron 发布页](https://github.com/electron/electron/releases/tag/v45.8.2) 下载 `electron-v45.8.2-win32-x64.zip`，然后：

```powershell
python tools/get_shell.py 下载好的压缩包路径
```

启动：

```powershell
python run.py
```

数据默认放在本文件夹的 `大o狗数据` 里，里面有账号登录和加密后的机器人密钥，**不要发给别人，也不要提交到仓库**（`.gitignore` 已排除）。

## 打包成免安装版

```powershell
python tools/make_portable.py
```

结果在 `dist/`。打包时会检查里面有没有本机的用户名、数据库、登录资料和日志，有就停下。

## 测试

```powershell
pip install -r requirements-dev.txt
python -m pytest -q
```

测试用临时目录和模拟页面，不连外网，不碰正式数据。需要装好 Chrome。

## 目录

| 位置 | 内容 |
|---|---|
| `run.py` | 启动入口、主窗口 |
| `app/server.py` | 本机服务（只监听 127.0.0.1） |
| `app/publisher.py` | 队列，视频号发布 |
| `app/creator.py` | 抖音、快手、小红书发布 |
| `app/progress.py` | 发布进度、失败说明 |
| `app/session.py`、`app/shellwin.py`、`app/dock.py` | 浏览器窗口、抖音窗口、放进主界面 |
| `app/notify.py`、`app/wecombot.py` | 机器人提醒 |
| `app/transfer.py` | 换电脑的导出导入 |
| `selectors.json` | 各平台页面元素的定位，页面改版先改这里 |
| `web/` | 界面 |
| `shell/` | 抖音窗口的程序 |

第三方许可见 `docs/第三方许可.txt`。
