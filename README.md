# 微信朋友圈监控助手｜自动截图、好友动态追踪、评论监控

在 Windows 上使用本地 OCR 识别微信朋友圈窗口中的动态。可以按好友保存新动态和评论更新的截图，在窗口中浏览记录或从托盘停止监控。本项目与微信官方无关。

## Windows 快速开始

1. 在仓库右侧的 **Releases** 下载 `MomentsWatcher-windows-x64.zip`，解压到有写入权限的空文件夹。程序未做代码签名，运行前可核对发布页的 SHA-256，或按下方步骤自行构建。
2. 登录 Windows 桌面版微信，打开中文界面的“朋友圈”，优先使用独立窗口。请先确保页面能正常刷新。
3. 双击 `MomentsWatcher.exe`，在“设置”中按朋友圈实际显示的名字或备注逐个添加好友。首次启动名单为空，自动监控关闭，默认每分钟检查一次。
4. 点击“开始监控”，在“运行日志”中查看结果。首次成功检查只登记已有动态。从下一轮开始，程序按好友保存新动态或评论增加时的截图。
5. 点击“停止监控”可暂停。默认关闭窗口会缩到系统托盘，需要结束进程时请从托盘菜单退出。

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
