"""Elapsed-time formatting shared by capture logs and the desktop UI."""


def format_elapsed(seconds):
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f'{hours}小时{minutes}分{seconds}秒'
    return f'{minutes}分{seconds}秒'
