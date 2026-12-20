"""Hole Lotta Profit: the desktop application.

Packaged by "Build app.py" into Hole Lotta Profit.exe. Starts the bot in the background and shows the dashboard in its own
native window (Windows WebView2, no browser). Closing the window stops the bot. The bot is signal-only: it never places orders.
"""
import os
import subprocess
import sys
import time
import urllib.request

if "--engine" in sys.argv:   # the same program, started again to run one of the bot's engines
    sys.argv.remove("--engine")
    import runpy
    _here = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
    _ext = os.path.join(_here, "btc5_signal.py")
    if getattr(sys, "frozen", False) and os.path.exists(_ext):   # the btc5_signal.py next to the program wins, so updates need no rebuild
        sys.argv[0] = _ext
        runpy.run_path(_ext, run_name="__main__")
    else:
        runpy.run_module("btc5_signal", run_name="__main__")
    sys.exit(0)

if False:   # never runs: makes the packager include the standard modules the bot (and future versions) may use
    import base64, csv, json, math, socket, ssl, struct, statistics, threading, urllib.error, shutil, re, random, hashlib, hmac  # noqa
    import zlib, gzip, io, queue, decimal, fractions, zoneinfo, email, http.client, http.server, concurrent.futures, atexit  # noqa
    import datetime, collections, itertools, functools, string, textwrap, uuid, wave, array, bisect, heapq, copy, glob  # noqa
    import btc5_signal  # noqa

FROZEN = getattr(sys, "frozen", False)
HERE = os.path.dirname(os.path.abspath(sys.executable if FROZEN else __file__))
PORT_FILE = os.path.join(HERE, "app_port.txt")
LOG = os.path.join(HERE, "bot_output.log")
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
TITLE = "Hole Lotta Profit"


def url():
    try:
        return "http://localhost:%d" % int(open(PORT_FILE).read().strip())
    except Exception:
        return "http://localhost:8777"


def is_up(u):
    try:
        urllib.request.urlopen(u + "/api/debug", timeout=1.5)
        return True
    except Exception:
        return False


def message(text):
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, TITLE, 0x40)
    except Exception:
        print(text)


def start_bot():
    try:
        os.remove(PORT_FILE)
    except Exception:
        pass
    cmd = [sys.executable, "--engine"] if FROZEN else [sys.executable, os.path.join(HERE, "btc5_signal.py")]
    log = open(LOG, "a", buffering=1)
    log.write("\n===== started %s =====\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
    return subprocess.Popen(cmd + ["--phone", "--quiet"], cwd=HERE, stdout=log, stderr=log, creationflags=NO_WINDOW)


def stop_bot(bot):
    try:   # ask the bot to stop (also works after it restarted itself to install an update)
        urllib.request.urlopen(url() + "/api/quit", timeout=2)
        time.sleep(1)
    except Exception:
        pass
    if bot is None or bot.poll() is not None:
        return
    if os.name == "nt":   # the bot and its 15-minute and gold engines
        subprocess.run(["taskkill", "/PID", str(bot.pid), "/T", "/F"], creationflags=NO_WINDOW,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        bot.terminate()


def edge_window(u):
    """Fallback if the native window can't start: Edge or Chrome in app mode (its own window, no address bar)."""
    pf, pf86, local = os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", ""), os.environ.get("LOCALAPPDATA", "")
    for b in (os.path.join(pf86, r"Microsoft\Edge\Application\msedge.exe"), os.path.join(pf, r"Microsoft\Edge\Application\msedge.exe"),
              os.path.join(pf, r"Google\Chrome\Application\chrome.exe"), os.path.join(local, r"Google\Chrome\Application\chrome.exe")):
        if b and os.path.exists(b):
            subprocess.Popen([b, "--app=" + u, "--user-data-dir=" + os.path.join(HERE, ".app_window"), "--window-size=1600,960",
                              "--no-first-run", "--no-default-browser-check", "--autoplay-policy=no-user-gesture-required"]).wait()
            return True
    return False


def main():
    bot, u = None, url()
    if not is_up(u):
        bot = start_bot()
        for _ in range(90):   # up to 45 s: the packaged program unpacks itself for each engine
            time.sleep(0.5)
            u = url()
            if is_up(u):
                break
            if bot.poll() is not None and not is_up(url()):
                message("The bot stopped while starting. Details are in bot_output.log next to the program.")
                return
        else:
            message("The bot is taking a long time to start. Details are in bot_output.log next to the program.")
    try:
        # let the call sounds and radio play without a click first
        os.environ.setdefault("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "--autoplay-policy=no-user-gesture-required")
        import webview
        webview.create_window(TITLE, u, width=1600, height=960, min_size=(900, 620), background_color="#2b1b17")
        webview.start(private_mode=False, storage_path=os.path.join(HERE, ".app_storage"))   # keeps your settings (radio, BTC/Gold) between runs
    except Exception as e:
        with open(LOG, "a") as f:
            f.write("native window unavailable (%s); using an Edge/Chrome app window\n" % e)
        if not edge_window(u):
            import webbrowser
            webbrowser.open(u)
            message("The dashboard opened in your browser. Click OK to stop the bot.")
    if bot is not None:   # only stop a bot this window started
        stop_bot(bot)


if __name__ == "__main__":
    main()
