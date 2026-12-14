# WeChat Moments Watcher for Windows

[简体中文](README.md) · [Release notes and checksums](https://github.com/husjhdh/wechat-moments-watcher/releases/latest) · [MIT license](LICENSE)

Save screenshots of new WeChat Moments posts and increases in comment counts for selected contacts. RapidOCR reads the desktop window locally. The app groups captures by contact and can run in the system tray.

<a href="https://github.com/husjhdh/wechat-moments-watcher/releases/latest/download/MomentsWatcher-windows-x64.zip"><img src="download.svg" width="244" height="46" alt="Download Windows x64 ZIP"/></a>

**[Download the Windows x64 ZIP](https://github.com/husjhdh/wechat-moments-watcher/releases/latest/download/MomentsWatcher-windows-x64.zip)** · No Python installation required. The app and the supported WeChat interface are in Chinese.

![Gallery showing two new posts and one comment update](gallery.png)

*The names, posts, comments and paths in these screenshots are fictional. This project is independent of WeChat.*

## Get started

1. Check the ZIP against the SHA-256 on the [release page](https://github.com/husjhdh/wechat-moments-watcher/releases/latest). The executable is unsigned. Extract it to an empty, writable folder and open `MomentsWatcher.exe`.
2. Sign in to WeChat for Windows and open Moments (朋友圈), preferably in a separate window. In **设置** (Settings), enter a contact's displayed name or alias and click **添加好友** (Add contact). The list starts empty and monitoring does not start automatically.
3. Choose an interval of 1–60 minutes. The default is one minute. Select **开始监控** (Start). The first successful scan records existing posts without saving screenshots. Later scans save new posts and comment updates.
4. Filter by contact under **新截图** (Gallery). Click a thumbnail to open the image or right-click to locate the file. Click **停止监控** (Stop) to pause. Closing the window minimizes it to the tray by default. Exit from the tray menu.

<details>
<summary>Settings example with three fictional contacts and a three-minute interval</summary>

![Contact list, scan interval and tray settings](settings.png)

</details>

## Privacy and limitations

Only capture content you have permission to view and save. Screenshots may include other people's names, avatars and comments. There is no cloud sync. Share the original ZIP and remove personal data from bug reports.

The application writes `设置.json` (preferences), `moments_shots/` (screenshots), `moments_state*.json` (deduplication records and backups), `watcher*.log` and `调试文件/` (diagnostics) next to the program. Debug screenshots are off by default. Running `--test` saves window images.

The tool scrolls and clicks inside the WeChat window. It can skip checks while you use WeChat or a full-screen program. WeChat may take focus. Monitoring prevents automatic system sleep. Full scans look back about one hour. Similar names, display scaling and loading delays can cause missed or incorrect matches. A missing post does not prove deletion.

## Build from source

Use Python 3.13 with Tkinter on 64-bit Windows. Run these commands in PowerShell from the repository root.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe moments_app.py
```

Save your contacts and exit the GUI before using the command line. Run `wechat_moments_watcher.py --once` with the same interpreter for a single scan. Use `--calibrate` if the refresh button in the main window needs adjustment.

```powershell
.\.venv\Scripts\python.exe -m unittest -v
.\.venv\Scripts\python.exe -m pip install pyinstaller==6.22.3
.\.venv\Scripts\python.exe build_exe.py
```

The tests use simulated windows. The build produces `dist/MomentsWatcher.exe`.

## License

The project source is available under the [MIT license](LICENSE). Third-party libraries and OCR models retain their own licenses.
