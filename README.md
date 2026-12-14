# 微信朋友圈监控助手｜自动截图、好友动态追踪、评论监控

[English](README.en.md) · [版本说明与校验值](https://github.com/husjhdh/wechat-moments-watcher/releases/latest) · [MIT 许可证](LICENSE)

在 Windows 上自动保存微信朋友圈截图。把好友备注加入名单后，程序会在本机用 OCR 识别新动态和评论数的增加，按好友分文件夹保存。支持托盘运行，无需安装 Python。

<a href="https://github.com/husjhdh/wechat-moments-watcher/releases/latest/download/MomentsWatcher-windows-x64.zip"><img src="download.svg" width="244" height="46" alt="Download Windows x64 ZIP"/></a>

**[下载 Windows 64 位免安装版](https://github.com/husjhdh/wechat-moments-watcher/releases/latest/download/MomentsWatcher-windows-x64.zip)** · 适用于中文界面的电脑版微信

![截图列表按好友区分新动态和评论更新](gallery.png)

*图中昵称、动态、评论和路径均为演示数据。本项目与微信官方无关。*

## 第一次使用

1. **解压并打开。** 将 ZIP 解压到可写的空文件夹，运行 `MomentsWatcher.exe`。程序未签名，建议先核对[发布页](https://github.com/husjhdh/wechat-moments-watcher/releases/latest)的 SHA-256。
2. **设置好友。** 登录电脑版微信，打开朋友圈，优先使用独立窗口。在工具的「设置」中输入朋友圈显示的名字，有备注就填备注，然后点击「添加好友」。检查间隔可设为 1 到 60 分钟，默认 1 分钟。
3. **开始监控。** 点击「开始监控」。首次成功检查只登记已有动态，所以列表可能暂时为空。之后的新截图可按好友筛选，单击查看大图，右键定位文件。
4. **暂停或退出。** 点击「停止监控」暂停。默认关闭窗口会缩到托盘，需要结束程序时，请从托盘菜单退出。

<details>
<summary>查看设置界面和检查间隔示例</summary>

![好友名单、三分钟检查间隔与托盘选项示例](settings.png)

首次启动时名单为空，自动监控关闭。示例中已添加三位虚构好友，并将检查间隔设为 3 分钟。

</details>

## 工作方式与局限

- 程序截取微信窗口并发送窗口滚动和点击消息，使用 RapidOCR 在本机识别文字。窗口布局、缩放、加载延迟和相似昵称可能造成漏检或误识别。记录中“动态不见了”不能证明对方删除了动态。
- 日常 OCR 使用 2 个线程，全屏时使用 1 个线程。使用微信或检测到全屏抢焦点风险时可能跳过检查。微信仍可能自行激活。运行期间会阻止电脑自动睡眠。
- 常规检查与完整检查交替进行，完整检查默认回看约一小时。长时间停止后可能错过更早的更新。
- 微信主窗口内的刷新按钮位置可能需要校准。使用源码版时可以在停止监控后运行 `python wechat_moments_watcher.py --calibrate`，按提示操作。

## 数据与隐私

仅在有权查看和保存的范围内使用，并尊重他人隐私。截图可能包含其他人的昵称、头像或评论。此工具不提供云端同步。

| 本地路径 | 内容 |
| --- | --- |
| `设置.json` | 名单、检查间隔和窗口偏好 |
| `moments_shots/` | 按好友分组的截图 |
| `moments_state*.json` | 去重记录、正文特征、评论数及备份 |
| `watcher*.log`、`调试文件/` | 日志及排错信息，可能含姓名、路径和动态片段 |

以上文件保存在程序或源码所在目录。普通运行默认关闭调试截图。主动运行 `--test` 会保存窗口画面。分享程序时只转发原始发布包，不要压缩用过的目录。提交问题前请先清理日志和图片中的个人信息。

## 从源码运行

使用 64 位 Windows 和 Python 3.13，确保 Python 带有 Tkinter。在源码目录打开 PowerShell，运行以下命令。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe moments_app.py
```

在窗口版保存好友名单并退出后，可以用同一环境运行命令行版。加上 `--once` 仅检查一轮，省略时持续运行。

```powershell
.\.venv\Scripts\python.exe wechat_moments_watcher.py --once
```

## 离线测试与打包

在同一个虚拟环境中运行以下命令。测试使用模拟窗口，不会操作微信。构建结果为 `dist/MomentsWatcher.exe`。

```powershell
.\.venv\Scripts\python.exe -m unittest -v
.\.venv\Scripts\python.exe -m pip install pyinstaller==6.22.3
.\.venv\Scripts\python.exe build_exe.py
```

## 许可证

本项目源码采用 [MIT 许可证](LICENSE)。随 Windows 版附带的第三方库和 OCR 模型适用各自的许可条款。
