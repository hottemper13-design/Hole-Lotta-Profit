"""Double-click once (in the bot folder) to build Hole Lotta Profit.exe and put its icon on your desktop and Start menu.
Rerun it whenever you get a new btc5_signal.py. It takes a few minutes the first time."""
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
NAME = "Hole Lotta Profit"


def run(cmd):
    print(">", " ".join(cmd))
    return subprocess.run(cmd, cwd=HERE).returncode == 0


def shortcut(folder_ps, exe):
    q = lambda s: "'" + s.replace("'", "''") + "'"
    ps = ("$d=%s;$s=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $d %s));"
          "$s.TargetPath=%s;$s.WorkingDirectory=%s;$s.IconLocation=%s;$s.Description='BTC and gold signals';$s.Save()"
          % (folder_ps, q(NAME + ".lnk"), q(exe), q(HERE), q(exe + ",0")))
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps])


def main():
    missing = [n for n in ("btc5_signal.py", "hlp_app.py", "hlp_bot.ico") if not os.path.exists(os.path.join(HERE, n))]
    if missing:
        print("Put these in this folder first: " + ", ".join(missing))
        return
    print("1/3  Installing the build tools (PyInstaller and pywebview)...")
    run([sys.executable, "-m", "pip", "install", "--upgrade", "pyinstaller"])
    if not run([sys.executable, "-m", "pip", "install", "--upgrade", "pywebview"]):
        print("\nNote: pywebview didn't install on this Python version. The app will still work, but it will open")
        print("its window with Edge in app mode instead of a built-in window.\n")
    print("\n2/3  Building %s.exe (a few minutes)..." % NAME)
    work = os.path.join(HERE, ".build")
    ok = run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed", "--name", NAME,
              "--icon", os.path.join(HERE, "hlp_bot.ico"), "--paths", HERE, "--hidden-import", "btc5_signal", "--hidden-import", "webview",
              "--distpath", os.path.join(work, "dist"), "--workpath", os.path.join(work, "work"), "--specpath", work,
              os.path.join(HERE, "hlp_app.py")])
    exe_built = os.path.join(work, "dist", NAME + ".exe")
    if not ok or not os.path.exists(exe_built):
        print("\nThe build failed. Copy the messages above and send them to Claude.")
        return
    exe = os.path.join(HERE, NAME + ".exe")
    try:
        shutil.copy2(exe_built, exe)
    except PermissionError:
        print("\nClose Hole Lotta Profit first (it's running), then run this again.")
        return
    print("\n3/3  Adding icons to your desktop and Start menu...")
    shortcut("[Environment]::GetFolderPath('Desktop')", exe)
    shortcut("[Environment]::GetFolderPath('Programs')", exe)
    print("\nDone! Open \"%s\" from your desktop or Start menu." % NAME)
    print("Its logs are saved in this folder, as before.")


if __name__ == "__main__":
    try:
        main()
    finally:
        input("\nPress Enter to close.")
