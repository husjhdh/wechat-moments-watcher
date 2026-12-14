"""Build only the windowed program in a clean temporary workspace."""
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent


def main():
    with tempfile.TemporaryDirectory(prefix="moments-build-") as work:
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
            "--onefile", "--windowed", "--name", "MomentsWatcher",
            "--collect-all", "rapidocr_onnxruntime",
            "--workpath", work, "--specpath", work,
            "--paths", str(ROOT), "--distpath", str(ROOT / "dist"),
            str(ROOT / "moments_app.py")
        ], cwd=work, check=True)


if __name__ == "__main__":
    main()
