"""Send desktop notifications off the UI thread, without activating windows."""
import shutil
import subprocess
import sys
import threading


MAC_NOTIFICATION_SCRIPT = '''on run argv
    display notification (item 2 of argv) with title (item 1 of argv)
end run'''


def send_system_notification(title, message, *, on_error):
    def deliver():
        try:
            if sys.platform == 'darwin':
                command = ['/usr/bin/osascript', '-e', MAC_NOTIFICATION_SCRIPT, title, message]
            elif sys.platform.startswith('linux') and shutil.which('notify-send'):
                command = ['notify-send', '--', title, message]
            else:
                raise RuntimeError('当前系统暂不支持此通知方式，请查看窗口中的任务状态。')
            subprocess.run(command, check=True, timeout=10, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            on_error(str(exc))

    worker = threading.Thread(target=deliver, daemon=True)
    worker.start()
    return worker
